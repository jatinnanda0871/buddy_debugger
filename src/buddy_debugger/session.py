"""Async driver for a `gdb --interpreter=mi` subprocess.

Responsibilities:

* spawn GDB and negotiate a sane, non-interactive configuration
* correlate commands with their result records via MI tokens
* surface execution stops (`*stopped`) as awaitable events, so a caller can
  issue `-exec-continue` and block until the inferior actually halts
* keep the inferior's own stdout/stderr off the MI stream by giving it a
  dedicated pty
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from . import mi
from .guard import check_console_command
from .mi import MIRecord

IS_POSIX = os.name == "posix"

#: Longest single MI line held in full. asyncio's own readline() stops at 64
#: KiB and *throws the line away*, which loses the result record of a large
#: memory dump or symbol listing -- the command then just never answers.
MAX_MI_LINE = 64 * 1024 * 1024

#: Stop events kept for waiters that registered a cursor before they arrived.
_STOP_HISTORY = 64
#: How much of gdb's stderr to keep for diagnostics.
STDERR_TAIL = 16 * 1024

#: What gdb itself says about a stop or a thread. It can follow a dprintf's
#: text with no MI record in between, and is not part of that text.
_GDB_BANNER = re.compile(
    r"^\n?(?:Program (?:received|terminated with) signal |Thread \d+ [^\n]*received signal "
    r"|\[(?:New |Thread |Switching to |Inferior \d|Detaching |Attaching )).*\Z",
    re.M | re.S,
)

#: Settings applied to every session.  `pagination off` is not optional: with
#: it on, GDB blocks forever on "---Type <return> to continue---".
_STARTUP_COMMANDS = (
    "-gdb-set confirm off",
    "-gdb-set pagination off",
    "-gdb-set height 0",
    "-gdb-set width 0",
    "-gdb-set print pretty on",
    "-gdb-set backtrace past-main on",
    # All integer output in hex, so evaluated values, locals and memory dumps
    # agree with each other rather than mixing radices.
    "-gdb-set output-radix 16",
    # Safety default: block inferior function calls during expression
    # evaluation.  Debugger.evaluate() lifts this per-call when explicitly asked.
    "-gdb-set may-call-functions off",
    # Needed for -exec-interrupt to work on a running inferior.
    "-gdb-set mi-async on",
    "-enable-pretty-printing",
)


class GdbError(RuntimeError):
    """A GDB command returned `^error`."""

    def __init__(self, message: str, command: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.command = command


class GdbStartupError(RuntimeError):
    """GDB could not be started or did not become ready."""


@dataclass
class CommandResult:
    """The outcome of a single MI command."""

    record: MIRecord
    #: `~` console output emitted while the command was in flight
    console: str = ""
    #: `&` log output emitted while the command was in flight
    log: str = ""

    @property
    def payload(self) -> dict[str, Any]:
        return self.record.payload

    @property
    def message(self) -> str | None:
        return self.record.message


@dataclass
class StopEvent:
    """A parsed `*stopped` async record."""

    reason: str
    payload: dict[str, Any] = field(default_factory=dict)
    console: str = ""

    @property
    def exited(self) -> bool:
        return self.reason.startswith("exited")


class GdbSession:
    """One GDB subprocess."""

    def __init__(
        self,
        gdb_path: str = "gdb",
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        mi_version: str = "mi3",
        use_init_file: bool = False,
        program_output_limit: int = 256 * 1024,
    ) -> None:
        self.gdb_path = gdb_path
        self.cwd = cwd
        self.env = env
        self.mi_version = mi_version
        self.use_init_file = use_init_file

        self.proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        #: The last few KiB gdb wrote to stderr, kept for error messages.
        self._stderr_tail: deque[bytes] = deque()
        self._stderr_tail_len = 0
        self._token = 0
        self._pending: dict[int, asyncio.Future[MIRecord]] = {}
        self._cmd_lock = asyncio.Lock()
        #: The command currently holding _cmd_lock, for "busy" errors.
        self._busy_with: str | None = None
        #: Held across `may-call-functions on` / evaluate / `off` so a
        #: concurrent evaluate never runs inside another's window.
        self.eval_lock = asyncio.Lock()
        self._stream: list[MIRecord] = []
        self._ready = asyncio.Event()
        self._exited = asyncio.Event()

        # Stops are broadcast, not queued: every waiter remembers the sequence
        # number it started from and takes the first stop after it. With a
        # queue, a `continue` the client already gave up on would still be
        # waiting and would *steal* the stop a later `interrupt` or `step`
        # produced, leaving that call to time out on a halted program.
        self._stop_seq = 0
        self._stop_cursor = 0
        self._stop_history: deque[tuple[int, StopEvent]] = deque(maxlen=_STOP_HISTORY)
        self._stop_signal = asyncio.Event()
        self._eof = False
        self.running = False
        self.last_stop: StopEvent | None = None

        # Inferior tty
        self._pty_master: int | None = None
        self._pty_slave: int | None = None
        self.inferior_tty: str | None = None
        self._program_output: deque[bytes] = deque()
        self._program_output_len = 0
        self._program_output_limit = program_output_limit

        # What dprintf breakpoints printed. gdb writes it to its own console,
        # between stops, where the next command would throw it away.
        self._dprintf_output: deque[str] = deque()
        self._dprintf_output_len = 0
        #: Hit count of each dprintf, by breakpoint number.
        self._dprintf_times: dict[str, int] = {}
        #: True from a dprintf hit until the next MI record that isn't its text.
        self._dprintf_printing = False

        # Session bookkeeping surfaced to the caller.
        self.binary: str | None = None
        self.attached_pid: int | None = None
        self.core_file: str | None = None
        #: `host:port` (or any other `target remote` argument) while connected
        #: to a gdbserver, an OpenOCD/J-Link stub, QEMU's gdbstub, ...
        self.remote_target: str | None = None
        #: True for `target extended-remote`, where `run` starts a program.
        self.remote_extended = False
        #: The inferior's pid as gdb reports it (=thread-group-started). For a
        #: local program this is a real process here; for a remote target it
        #: belongs to another machine and must never be signalled locally.
        self.inferior_pid: int | None = None

        # Locals snapshot from the innermost frame at the previous stop, used
        # to diff against the current one. Reset whenever the scope changes
        # (a different function) or the inferior exits.
        self.locals_baseline: dict[str, Any] | None = None
        self.locals_baseline_scope: str | None = None

    # -- lifecycle ----------------------------------------------------------

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and not self._eof

    async def start(self) -> None:
        if shutil.which(self.gdb_path) is None and not os.path.isabs(self.gdb_path):
            raise GdbStartupError(
                f"{self.gdb_path!r} not found on PATH. Install gdb or pass gdb_path."
            )
        # mi3 needs GDB >= 8.1; fall back so older workplace toolchains work.
        versions = [self.mi_version] + (
            ["mi2"] if self.mi_version != "mi2" else []
        )
        last: Exception | None = None
        for version in versions:
            try:
                await self._spawn(version)
                self.mi_version = version
                return
            except GdbStartupError as exc:
                last = exc
                await self._teardown_process()
        raise last or GdbStartupError("could not start gdb")

    async def _spawn(self, mi_version: str) -> None:
        argv = [self.gdb_path, f"--interpreter={mi_version}", "-q"]
        if not self.use_init_file:
            argv.append("-nx")

        # A retry (mi3 -> mi2) reuses this object after tearing the first
        # process down; start it from a clean slate.
        self._eof = False
        self._ready.clear()
        self._exited.clear()
        self._open_pty()
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd,
                env=self.env,
            )
        except OSError as exc:
            # e.g. an absolute gdb_path that does not exist, or is not
            # executable; without this the caller sees a raw FileNotFoundError.
            raise GdbStartupError(f"could not launch {self.gdb_path!r}: {exc}") from exc
        self._reader_task = asyncio.create_task(self._read_loop())

        try:
            await asyncio.wait_for(self._ready.wait(), timeout=20)
        except asyncio.TimeoutError as exc:
            raise GdbStartupError(
                f"gdb did not produce an MI prompt (interpreter={mi_version})"
            ) from exc
        if not self.alive:
            raise GdbStartupError(
                f"gdb exited immediately (interpreter={mi_version})"
            )

        for command in _STARTUP_COMMANDS:
            # Older GDBs reject a few of these; none are fatal on their own.
            with contextlib.suppress(GdbError, asyncio.TimeoutError):
                await self.send(command, timeout=10)

        if self.inferior_tty:
            with contextlib.suppress(GdbError, asyncio.TimeoutError):
                await self.send(
                    f"-gdb-set inferior-tty {self.inferior_tty}", timeout=10
                )

    def _open_pty(self) -> None:
        """Give the inferior its own tty so its output never corrupts MI."""
        if not IS_POSIX:
            return
        import pty

        try:
            master, slave = pty.openpty()
        except OSError:
            return
        self._pty_master, self._pty_slave = master, slave
        self.inferior_tty = os.ttyname(slave)
        os.set_blocking(master, False)
        loop = asyncio.get_running_loop()
        try:
            loop.add_reader(master, self._drain_pty)
        except (NotImplementedError, OSError):
            # Event loop can't watch this fd; fall back to GDB's own tty.
            self._close_pty()
            self.inferior_tty = None

    def _drain_pty(self) -> None:
        assert self._pty_master is not None
        try:
            data = os.read(self._pty_master, 65536)
        except BlockingIOError:
            return
        except OSError:
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_reader(self._pty_master)
            return
        if not data:
            return
        self._program_output.append(data)
        self._program_output_len += len(data)
        while self._program_output_len > self._program_output_limit:
            self._program_output_len -= len(self._program_output.popleft())

    def _close_pty(self) -> None:
        if self._pty_master is not None:
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_reader(self._pty_master)
            with contextlib.suppress(OSError):
                os.close(self._pty_master)
        if self._pty_slave is not None:
            with contextlib.suppress(OSError):
                os.close(self._pty_slave)
        self._pty_master = self._pty_slave = None

    def read_program_output(self, *, clear: bool = True) -> str:
        data = b"".join(self._program_output)
        if clear:
            self._program_output.clear()
            self._program_output_len = 0
        # The tty turns every "\n" into "\r\n"; that is an artefact of how we
        # capture the output, not something the program wrote.
        return data.decode("utf-8", "replace").replace("\r\n", "\n")

    def read_dprintf_output(self) -> str:
        """Take what dprintf breakpoints printed since the last call."""
        text = "".join(_GDB_BANNER.sub("", hit) for hit in self._dprintf_output)
        self._dprintf_output.clear()
        self._dprintf_output_len = 0
        return text

    async def close(self, *, kill: bool = True, timeout: float = 5.0) -> None:
        """Shut down. When attached to a live process, `kill=False` detaches."""
        if self.alive:
            with contextlib.suppress(Exception):
                if self.running:
                    await self._raw_write("-exec-interrupt --all")
                    await asyncio.sleep(0.2)
            with contextlib.suppress(Exception):
                if (self.attached_pid is not None or self.remote_target) and not kill:
                    # Leaves an attached process, or a remote board, running.
                    await self.send("-target-detach", timeout=timeout)
                elif self.binary or self.attached_pid is not None or self.remote_target:
                    await self.send("-target-kill", timeout=timeout)
            with contextlib.suppress(Exception):
                await self._raw_write("-gdb-exit")
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.proc.wait(), timeout=timeout)  # type: ignore[union-attr]
        await self._teardown_process()

    async def _teardown_process(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            except PermissionError:
                # gdb running as another user (under sudo); it exits on EOF.
                if proc.stdin is not None:
                    proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    proc.kill()
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._stderr_task
            self._stderr_task = None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(GdbStartupError("gdb session closed"))
        self._pending.clear()
        self._close_pty()
        self._eof = True
        self._exited.set()
        self._wake_stop_waiters()

    # -- reader -------------------------------------------------------------

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        """Keep gdb's stderr pipe empty.

        Nothing else reads it, and once the OS pipe buffer (64 KiB on Linux,
        less on Windows) fills, gdb blocks in write() and never answers again.
        gdb's own warnings can fill it over a long session; on Windows, where
        the inferior has no pty, the program's stderr lands here too.
        """
        with contextlib.suppress(Exception):
            while True:
                chunk = await stream.read(1 << 16)
                if not chunk:
                    return
                self._stderr_tail.append(chunk)
                self._stderr_tail_len += len(chunk)
                while self._stderr_tail_len > STDERR_TAIL and len(self._stderr_tail) > 1:
                    self._stderr_tail_len -= len(self._stderr_tail.popleft())

    def stderr_tail(self) -> str:
        """What gdb last wrote to stderr, for diagnostics."""
        return b"".join(self._stderr_tail)[-STDERR_TAIL:].decode("utf-8", "replace")

    async def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        if self.proc.stderr is not None and self._stderr_task is None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(self.proc.stderr))
        stdout = self.proc.stdout
        buffer = bytearray()
        discarding = False
        try:
            while True:
                chunk = await stdout.read(1 << 16)
                if not chunk:
                    break
                buffer += chunk
                while True:
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        break
                    raw = bytes(buffer[: newline + 1])
                    del buffer[: newline + 1]
                    if discarding:
                        # Tail of an oversized line already reported.
                        discarding = False
                        continue
                    self._handle_line(raw)
                if len(buffer) > MAX_MI_LINE and not discarding:
                    self._fail_oversized(bytes(buffer[:64]))
                    buffer.clear()
                    discarding = True
                elif discarding:
                    buffer.clear()
        finally:
            self.running = False
            self._eof = True
            # gdb is gone: nothing will ever answer the commands in flight,
            # so fail them now instead of letting each sit out its timeout.
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(
                        GdbStartupError("gdb exited before answering this command")
                    )
            self._pending.clear()
            self._exited.set()
            self._ready.set()
            self._wake_stop_waiters()

    def _handle_line(self, raw: bytes) -> None:
        text = raw.decode("utf-8", "replace")
        record = mi.parse_line(text)
        if record is not None:
            self._dispatch(record)
        else:
            # Not valid MI. Usually stray inferior output, but if it is the
            # result record a command is waiting for, dropping it would leave
            # that command to sit out its whole timeout.
            self._fail_token(
                text,
                f"gdb answered with a record that could not be parsed: {text[:200]!r}",
            )

    def _fail_oversized(self, head: bytes) -> None:
        """A line beyond MAX_MI_LINE: fail the command it answers, if any."""
        self._fail_token(
            head.decode("utf-8", "replace"),
            f"gdb's answer was larger than {MAX_MI_LINE // (1024 * 1024)} MiB; "
            "ask for less (a smaller count, a narrower pattern).",
        )

    def _fail_token(self, text: str, message: str) -> None:
        """If text starts like `TOKEN^`, fail that pending command with message."""
        digits = len(text) - len(text.lstrip("0123456789"))
        if digits and text[digits : digits + 1] == "^":
            fut = self._pending.pop(int(text[:digits]), None)
            if fut is not None and not fut.done():
                fut.set_exception(GdbError(message))

    def _dispatch(self, record: MIRecord) -> None:
        kind = record.kind

        if kind == mi.PROMPT:
            self._ready.set()
            return

        if kind == mi.CONSOLE and self._dprintf_printing:
            text = record.text or ""
            self._dprintf_output[-1] += text
            self._dprintf_output_len += len(text)
            while (
                self._dprintf_output_len > self._program_output_limit
                and len(self._dprintf_output) > 1
            ):
                self._dprintf_output_len -= len(self._dprintf_output.popleft())
            return
        self._dprintf_printing = False

        if kind in mi.STREAM_KINDS:
            self._stream.append(record)
            if kind == mi.TARGET and record.text:
                # Some targets route inferior output through MI instead of the tty.
                data = record.text.encode("utf-8", "replace")
                self._program_output.append(data)
                self._program_output_len += len(data)
            return

        if kind == mi.RESULT:
            if record.message == "running":
                self.running = True
            elif record.message in ("done", "error", "exit", "connected"):
                pass
            if record.token is not None:
                fut = self._pending.pop(record.token, None)
                if fut is not None and not fut.done():
                    fut.set_result(record)
            return

        if kind == mi.EXEC:
            if record.message == "running":
                self.running = True
            elif record.message == "stopped":
                self.running = False
                payload = record.payload
                reason = payload.get("reason") or "unknown"
                if not isinstance(reason, str):
                    reason = str(reason)
                event = StopEvent(
                    reason=reason,
                    payload=payload,
                    console=self._peek_console(),
                )
                self.last_stop = event
                self._stop_seq += 1
                self._stop_history.append((self._stop_seq, event))
                self._wake_stop_waiters()
            return

        if kind == mi.NOTIFY:
            if record.message == "thread-group-started":
                pid = record.payload.get("pid")
                if isinstance(pid, str) and pid.isdigit() and 0 < int(pid) < 2**31:
                    self.inferior_pid = int(pid)
            elif record.message == "thread-group-exited":
                self.running = False
                self.inferior_pid = None
            elif record.message == "breakpoint-modified":
                self._note_dprintf_hit(record.payload.get("bkpt"))
            return

    def _note_dprintf_hit(self, bkpt: Any) -> None:
        """gdb announces a dprintf hit by its new hit count, then prints its text."""
        if not isinstance(bkpt, dict) or bkpt.get("type") != "dprintf":
            return
        number, times = str(bkpt.get("number")), str(bkpt.get("times"))
        if not times.isdigit():
            return
        hit = int(times) > self._dprintf_times.get(number, 0)
        self._dprintf_times[number] = int(times)
        if hit:
            self._dprintf_output.append("")
            self._dprintf_printing = True

    def _peek_console(self) -> str:
        return "".join(r.text or "" for r in self._stream if r.kind == mi.CONSOLE)

    def _take_stream(self) -> tuple[str, str]:
        console = "".join(r.text or "" for r in self._stream if r.kind == mi.CONSOLE)
        log = "".join(r.text or "" for r in self._stream if r.kind == mi.LOG)
        self._stream.clear()
        return console, log

    # -- commands -----------------------------------------------------------

    async def _raw_write(self, command: str) -> None:
        if self.proc is None or self.proc.stdin is None or self._eof:
            raise GdbStartupError("gdb is not running")
        try:
            self.proc.stdin.write((command + "\n").encode("utf-8"))
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise GdbStartupError(f"gdb is not running (its input is closed: {exc})") from exc

    async def _acquire_command_lock(self, timeout: float) -> bool:
        """Take _cmd_lock within `timeout` seconds; False if it stayed busy.

        Written out rather than wait_for(lock.acquire()): on older Pythons
        that can cancel an acquire that already succeeded and leak the lock,
        and a leaked lock is a session that never answers again.
        """
        if not self._cmd_lock.locked():
            await self._cmd_lock.acquire()
            return True
        acquire = asyncio.ensure_future(self._cmd_lock.acquire())
        try:
            done, _ = await asyncio.wait({acquire}, timeout=timeout)
        except BaseException:
            # Cancelled while waiting: never leave a stray acquire behind.
            if not acquire.cancel() and not acquire.cancelled() and acquire.exception() is None:
                self._cmd_lock.release()
            raise
        if done:
            return True
        if acquire.cancel():
            with contextlib.suppress(asyncio.CancelledError):
                await acquire
            if acquire.cancelled():
                return False
        # It won the race against the cancel: we hold the lock after all.
        return True

    async def send(
        self,
        command: str,
        *,
        timeout: float = 30.0,
        raise_on_error: bool = True,
    ) -> CommandResult:
        """Send one MI command and wait for its result record."""
        if not self.alive:
            raise GdbStartupError("gdb is not running")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        # The timeout covers waiting for the command lock too: otherwise one
        # slow command (a `shell sleep`, a huge `info`) would hold up every
        # later call -- status, interrupt, stop -- with no bound at all.
        if not await self._acquire_command_lock(timeout):
            raise asyncio.TimeoutError(
                f"gdb is still busy with {self._busy_with!r}, so {command!r} "
                f"was not sent within {timeout}s. Interrupt or stop the session "
                "if that command is stuck."
            )
        try:
            self._busy_with = command
            self._token += 1
            token = self._token
            fut: asyncio.Future[MIRecord] = loop.create_future()
            self._pending[token] = fut
            self._stream.clear()
            self._dprintf_printing = False  # console text from here on answers this command
            try:
                await self._raw_write(f"{token}{command}")
                record = await asyncio.wait_for(
                    fut, timeout=max(0.0, deadline - loop.time())
                )
            except asyncio.TimeoutError:
                self._pending.pop(token, None)
                raise asyncio.TimeoutError(
                    f"gdb did not answer {command!r} within {timeout}s"
                ) from None
            finally:
                self._pending.pop(token, None)
            console, log = self._take_stream()
        finally:
            self._busy_with = None
            self._cmd_lock.release()

        result = CommandResult(record=record, console=console, log=log)
        if raise_on_error and record.is_error:
            raise GdbError(record.error_message, command)
        return result

    async def console(self, command: str, *, timeout: float = 30.0) -> str:
        """Run a plain CLI command and return its console output.

        Commands that would leave GDB reading a multi-line block from stdin
        are refused up front (see guard.check_console_command). If one slips
        through anyway and the command times out, `end` is written to close
        any block GDB may be sitting in -- harmless at the top level, where
        GDB just reports that `end` is out of place.
        """
        check_console_command(command)
        escaped = command.replace("\\", "\\\\").replace('"', '\\"')
        try:
            result = await self.send(
                f'-interpreter-exec console "{escaped}"', timeout=timeout
            )
        except asyncio.TimeoutError as exc:
            with contextlib.suppress(GdbStartupError):
                for _ in range(3):
                    await self._raw_write("end")
            raise asyncio.TimeoutError(
                f"{exc}. If the command was waiting for more input, it has been "
                "closed with 'end'; if gdb stays unresponsive, stop and restart "
                "the session."
            ) from None
        return result.console

    # -- stops ----------------------------------------------------------------

    def _wake_stop_waiters(self) -> None:
        signal_, self._stop_signal = self._stop_signal, asyncio.Event()
        signal_.set()

    def stop_cursor(self) -> int:
        """The sequence number of the latest stop; pass it to wait_for_stop(after=...)."""
        return self._stop_seq

    def drain_stops(self) -> None:
        """Forget stops seen so far, so the next wait_for_stop() sees only new ones."""
        self._stop_cursor = self._stop_seq

    async def wait_for_stop(
        self, timeout: float, *, after: int | None = None
    ) -> StopEvent | None:
        """The first stop with a sequence number above `after`, or None.

        Without `after` this continues from the session's own cursor (as
        advanced by drain_stops() and by earlier waits), i.e. the next stop
        not yet handed out. Returns None on timeout or when gdb has exited.
        """
        shared = after is None
        cursor = self._stop_cursor if shared else after
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        while True:
            for seq, event in self._stop_history:
                if seq > cursor:
                    if shared:
                        self._stop_cursor = max(self._stop_cursor, seq)
                    return event
            if self._eof:
                return None
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            signal_ = self._stop_signal
            try:
                await asyncio.wait_for(signal_.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return None

    async def execute(
        self,
        command: str,
        *,
        stop_timeout: float = 30.0,
        command_timeout: float = 20.0,
    ) -> tuple[CommandResult, StopEvent | None]:
        """Run an execution command and wait for the inferior to halt.

        Returns `(result, stop)`. `stop` is None when the inferior is still
        running after `stop_timeout` -- the caller should report that and offer
        `interrupt`, not pretend the program stopped.
        """
        self.drain_stops()
        after = self.stop_cursor()
        result = await self.send(command, timeout=command_timeout)
        if result.message not in ("running", "done"):
            return result, None
        stop = await self.wait_for_stop(stop_timeout, after=after)
        self._stop_cursor = max(self._stop_cursor, self._stop_seq if stop else after)
        if stop is None and self._eof:
            raise GdbStartupError("gdb exited while waiting for the program to stop")
        return result, stop

    async def interrupt(self, *, timeout: float = 10.0) -> StopEvent | None:
        """Halt a running inferior.

        `-exec-interrupt` first. When gdb refuses it, cannot take it (a gdb
        without async support does not read its input while the program
        runs), or takes it without the program stopping, a local inferior is
        interrupted directly: SIGINT on POSIX, DebugBreakProcess on Windows --
        what gdb's own Ctrl-C does. A remote target is never signalled: its
        pid belongs to another machine.
        """
        if not self.running:
            return self.last_stop
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        after = self.stop_cursor()
        signalled = False
        try:
            await self.send("-exec-interrupt --all", timeout=min(max(timeout, 0.1), 5.0))
        except (GdbError, asyncio.TimeoutError):
            signalled = self._signal_inferior()
        # Most targets stop within milliseconds; give gdb's route a fair share
        # of the budget before falling back.
        first = (deadline - loop.time()) if signalled else min(deadline - loop.time(), 3.0)
        stop = await self.wait_for_stop(first, after=after)
        if stop is None and self.running and not signalled and self._signal_inferior():
            stop = await self.wait_for_stop(deadline - loop.time(), after=after)
        if stop is None and not self.running:
            # The stop raced ahead of us (e.g. a breakpoint hit just before
            # the interrupt landed): the program is halted all the same.
            return self.last_stop
        return stop

    def _signal_inferior(self) -> bool:
        """Interrupt the local inferior directly; False if there is none to signal."""
        if self.remote_target:
            return False
        pid = self.attached_pid or self.inferior_pid
        if not pid:
            return False
        if IS_POSIX:
            try:
                os.kill(pid, signal.SIGINT)
            except (ProcessLookupError, PermissionError, OSError):
                return False
            return True
        return _debug_break_process(pid)


def _debug_break_process(pid: int) -> bool:
    """Windows: raise a breakpoint in `pid`, which gdb reports as a stop."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.DebugBreakProcess.argtypes = (wintypes.HANDLE,)
        kernel32.DebugBreakProcess.restype = wintypes.BOOL
        process_all_access = 0x1F0FFF
        handle = kernel32.OpenProcess(process_all_access, False, int(pid))
        if not handle:
            return False
        try:
            return bool(kernel32.DebugBreakProcess(handle))
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError, ValueError):
        return False
