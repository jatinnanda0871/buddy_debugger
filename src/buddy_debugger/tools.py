"""The standalone-GDB tool surface, backing the `gdb_*` MCP tools.

Each method maps to one tool in `buddy_debugger.server` and returns JSON-serialisable
data, raising ``GdbError`` / ``ValueError`` on failure for the server to turn
into an error payload.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import re
import shlex
import subprocess
from typing import Any

from .guard import bounded_float, bounded_int, mi_quote, single_line
from .session import GdbError, GdbSession, GdbStartupError, StopEvent

#: Cap on any single blob of text handed back to the model.
MAX_TEXT = 12_000
#: Cap on one variable's value in a stop report.
MAX_LOCAL_TEXT = 1_000
DEFAULT_STOP_TIMEOUT = 30.0

# Upper bounds on caller-supplied sizes. Each one stops a single request from
# turning into an effectively endless operation -- a billion single-steps, a
# multi-gigabyte memory read, a wait that never times out.
MAX_TIMEOUT = 3600.0
MAX_STEP_COUNT = 10_000
MAX_MEMORY_WORDS = 65_536
MAX_PER_ROW = 64
MAX_FRAMES = 10_000
MAX_INSTRUCTIONS = 5_000
MAX_SOURCE_LINES = 2_000
MAX_GLOBALS = 10_000
#: Largest single memory write; a write is a deliberate patch, not a bulk copy.
MAX_WRITE_BYTES = 64 * 1024
#: Concurrent gdb processes per Debugger; each one is a real subprocess.
MAX_SESSIONS = 16

MAX_TRACE_HITS = 1_000
MAX_TRACE_EXPRESSIONS = 20
#: Cap on one traced value, and on all of a trace's values together.
MAX_TRACE_VALUE = 300
MAX_TRACE_TEXT = 40_000
MAX_TRIAGE_FRAMES = 30
MAX_TRIAGE_THREADS = 200

#: Signals raised by a faulting instruction, as Linux numbers them, and
#: whether `si_addr` is then the address of the bad access.
_FAULT_SIGNALS = {4: ("SIGILL", False), 7: ("SIGBUS", True), 8: ("SIGFPE", False), 11: ("SIGSEGV", True)}
#: Other signals a core dump commonly ends with.
_OTHER_SIGNALS = {3: "SIGQUIT", 5: "SIGTRAP", 6: "SIGABRT"}
#: x86 registers that `info registers general` lists but a crash rarely needs.
_DULL_REGISTERS = re.compile(r"^(k[0-7]|[c-gs]s|[fg]s_base)$")

#: What an optional part of a report may fail with without failing the report.
_SOFT_FAILURES = (GdbError, asyncio.TimeoutError)

#: `record` methods gdb accepts (`record full`, `record btrace pt`, ...).
_RECORD_METHOD = re.compile(r"^[a-z][a-z-]*( [a-z][a-z-]*)?$")

#: `set architecture` names: arm, armv7e-m, aarch64, i386:x86-64, riscv:rv32,
#: mips:isa32r2, powerpc:e500, ...
_ARCH_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:+-]{0,63}$")
ENDIANNESS = ("auto", "little", "big")
#: gdb's `set breakpoint condition-evaluation` modes.
CONDITION_EVALUATION = ("auto", "host", "target")
#: Longest `target remote` argument accepted (host:port, a serial device, a pipe).
MAX_TARGET_LEN = 1024

STEP_KINDS = {
    "step": "-exec-step",
    "next": "-exec-next",
    "finish": "-exec-finish",
    "stepi": "-exec-step-instruction",
    "nexti": "-exec-next-instruction",
    "return": "-exec-return",
    "until": "-exec-until",
}

#: `record` has no MI form (confirmed against gdb 15.1's `-list-features`);
#: it goes through the console route, like core-file loading.
RECORD_ACTIONS = {
    "start": "record",
    "stop": "record stop",
}

#: GDB's own `--reverse` flag on the exec commands, valid only while a
#: process record (gdb_session operation=record) is active.
REVERSE_KINDS = {
    "continue": "-exec-continue --reverse",
    "step": "-exec-step --reverse",
    "next": "-exec-next --reverse",
    "finish": "-exec-finish --reverse",
}


def truncate(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    keep = limit // 2
    dropped = len(text) - 2 * keep
    return (
        text[:keep]
        + f"\n\n... [{dropped} characters truncated] ...\n\n"
        + text[-keep:]
    )


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


#: Readable words-per-row, chosen so every row spans 16 bytes.
_COLS_BY_WORD_SIZE = {4: 4, 8: 2}

#: A word is the smallest unit a dump is grouped into. These follow GDB's own
#: `x` size letters, where w (word) is 4 bytes and g (giant word) is 8.
WORD_SIZES = (4, 8)


def to_int(value: Any) -> int | None:
    """Parse an integer GDB may have printed in decimal or (radix 16) hex."""
    if isinstance(value, int):
        return value
    if value is None:
        return None
    text = str(value).strip()
    for base in (10, 16):
        try:
            return int(text, base)
        except ValueError:
            continue
    return None


def decode_words(data: bytes, word_size: int) -> list[str]:
    """Group a byte range into little-endian hex words."""
    if word_size not in WORD_SIZES:
        return []
    usable = len(data) - (len(data) % word_size)
    return [
        "0x" + data[offset : offset + word_size][::-1].hex()
        for offset in range(0, usable, word_size)
    ]


def build_word_rows(
    data: bytes,
    base_address: int = 0,
    word_size: int = 8,
    per_row: int | None = None,
) -> list[dict[str, Any]]:
    """Lay a byte range out as rows of hex words with an ASCII gutter.

    Produces the same row shape GDB's -data-read-memory returns, so both
    backends render through render_rows() and look identical.
    """
    if word_size not in WORD_SIZES:
        return []
    cols = int(per_row or _COLS_BY_WORD_SIZE.get(word_size, 4))
    stride = word_size * cols
    rows: list[dict[str, Any]] = []
    limit = len(data) - (len(data) % word_size)
    for offset in range(0, limit, stride):
        chunk = data[offset : min(offset + stride, limit)]
        if not chunk:
            break
        rows.append(
            {
                "addr": f"0x{base_address + offset:012x}",
                "data": decode_words(chunk, word_size),
                "ascii": "".join(
                    chr(b) if 32 <= b < 127 else "." for b in chunk
                ),
            }
        )
    return rows


def render_rows(rows: list[dict[str, Any]]) -> str:
    """Render GDB's -data-read-memory rows as an aligned table."""
    # Widths must be computed across every row, not per row, or the columns
    # stagger and the dump becomes hard to read down a column.
    value_width = max(
        (len(str(v)) for row in rows for v in (row.get("data") or [])), default=0
    )
    addr_width = max((len(str(row.get("addr", ""))) for row in rows), default=0)
    columns = max((len(row.get("data") or []) for row in rows), default=0)

    lines = []
    for row in rows:
        values = [str(v) for v in (row.get("data") or [])]
        cells = " ".join(v.rjust(value_width) for v in values)
        # pad short trailing rows so the ASCII gutter stays in one column
        missing = columns - len(values)
        if missing > 0:
            cells += " " * (missing * (value_width + 1))
        line = f"{str(row.get('addr', '')).ljust(addr_width)}  {cells}"
        if row.get("ascii"):
            line += f"  |{row['ascii']}|"
        lines.append(line)
    return "\n".join(lines)


def source_context(
    fullname: str | None, line: Any, *, before: int = 6, after: int = 6
) -> list[dict[str, Any]] | None:
    """Read source lines around `line`, if the file is readable locally.

    This is blocking file I/O -- call it via `asyncio.to_thread` from async
    code, never directly, so a slow (e.g. network-mounted) source tree can't
    stall the whole event loop for every other concurrent session.
    """
    if not fullname or line in (None, ""):
        return None
    lineno = to_int(line)
    if lineno is None:
        return None
    if not os.path.isfile(fullname):
        return None
    lo = max(1, lineno - before)
    hi = lineno + after
    try:
        with open(fullname, "r", encoding="utf-8", errors="replace") as fh:
            # Only reads up to `hi` lines rather than the whole file -- the
            # difference matters when `fullname` is huge (a single generated
            # or vendored source file) and the requested line is near the top.
            window = list(itertools.islice(fh, lo - 1, hi))
    except OSError:
        return None
    return [
        {
            "line": lo + i,
            "current": lo + i == lineno,
            "text": text.rstrip("\n"),
        }
        for i, text in enumerate(window)
    ]


async def describe_stop(stop: StopEvent | None, *, running: bool) -> dict[str, Any]:
    """Compact 'where am I' summary, so the model needs one call, not four."""
    if stop is None:
        return {
            "state": "running" if running else "unknown",
            "note": (
                "The inferior is still running. Call gdb_exec(operation='interrupt') "
                "to halt it, or gdb_exec(operation='continue') again with a longer timeout."
            )
            if running
            else "No stop event was reported.",
        }

    payload = stop.payload
    out: dict[str, Any] = {"state": "stopped", "reason": stop.reason}

    if stop.exited:
        out["state"] = "exited"
        if "exit-code" in payload:
            out["exit_code"] = payload["exit-code"]
        out["note"] = "The inferior has exited; re-run it before inspecting state."
        return out

    for key, name in (
        ("thread-id", "thread_id"),
        ("bkptno", "breakpoint"),
        ("signal-name", "signal"),
        ("signal-meaning", "signal_meaning"),
        ("disp", "breakpoint_disposition"),
    ):
        if key in payload:
            out[name] = payload[key]

    frame = payload.get("frame")
    if isinstance(frame, dict):
        out["frame"] = {
            k: frame.get(k)
            for k in ("level", "addr", "func", "file", "fullname", "line")
            if frame.get(k) is not None
        }
        args = frame.get("args")
        if args:
            out["frame"]["args"] = args
        ctx = await asyncio.to_thread(
            source_context, frame.get("fullname"), frame.get("line")
        )
        if ctx:
            out["source"] = ctx
    return out


#: Values that stand in for contents: gdb's elision (`{0x1, 0x2...}`) and
#: errors, and the debug adapters' summaries (`{...}`, `[16]`).
_PARTIAL_VALUE = re.compile(r"\.\.\.|^\[\d+\]$|^<error")
_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"')


def _excerpts(old: Any, new: Any, limit: int = MAX_LOCAL_TEXT) -> tuple[Any, Any]:
    """Both values cut to `limit`, around where they first differ."""
    if not (isinstance(old, str) and isinstance(new, str)) or max(len(old), len(new)) <= limit:
        return old, new
    same = len(os.path.commonprefix([old, new]))
    start = max(0, same - limit // 2)

    def cut(text: str) -> str:
        end = start + limit
        return ("[...]" if start else "") + text[start:end] + ("[...]" if len(text) > end else "")

    return cut(old), cut(new)


def diff_locals(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """What changed between two {name: value} snapshots of the same scope.

    A value that looks the same but was only partly shown (a long array, an
    adapter's `{...}`) is listed apart: calling it unchanged would be a guess.
    """
    changed, partly = [], []
    for name, value in current.items():
        if baseline.get(name) != value:
            old, new = _excerpts(baseline.get(name), value)
            changed.append({"name": name, "old": old, "new": new})
        elif value is None or _PARTIAL_VALUE.search(_QUOTED.sub('""', str(value))):
            partly.append(name)
    out: dict[str, Any] = {"changed_variables": changed}
    unchanged = len(current) - len(changed) - len(partly)
    if unchanged:
        out["unchanged_count"] = unchanged
    if partly:
        out["partly_compared"] = partly
    return out


def _clip_values(variables: list[Any], limit: int = MAX_LOCAL_TEXT) -> list[Any]:
    """Variables for a result, with over-long values cut."""
    return [
        {**v, "value": truncate(v["value"], limit)}
        if isinstance(v, dict) and isinstance(v.get("value"), str)
        else v
        for v in variables
    ]


async def _stack_variables(gdb: GdbSession, frame: str = "") -> list[Any]:
    """Locals and arguments with name, type and value.

    `frame` is an optional ` --thread N --frame M`. --simple-values gives the
    types but no value for structs, arrays and classes; --all-values gives
    every value but no types. So compound variables take both.
    """
    result = await gdb.send(f"-stack-list-variables{frame} --simple-values")
    variables = _as_list(result.payload.get("variables"))
    if all(not isinstance(v, dict) or "value" in v for v in variables):
        return variables
    try:
        result = await gdb.send(f"-stack-list-variables{frame} --all-values")
    except (GdbError, asyncio.TimeoutError):
        return variables
    full = _as_list(result.payload.get("variables"))
    names = [v.get("name") if isinstance(v, dict) else None for v in variables]
    if names != [v.get("name") if isinstance(v, dict) else None for v in full]:
        return variables
    return [
        {**v, "value": f["value"]} if isinstance(v, dict) and "value" in f else v
        for v, f in zip(variables, full)
    ]


def describe_fault(signo: int | None, code: int | None, addr: int | None) -> dict[str, Any] | None:
    """The signal and bad address out of a Linux siginfo, as far as they mean anything."""
    if signo in _OTHER_SIGNALS:
        return {"signal": _OTHER_SIGNALS[signo]}
    if signo not in _FAULT_SIGNALS:
        return None
    name, has_address = _FAULT_SIGNALS[signo]
    out: dict[str, Any] = {"signal": name}
    if code is None:
        return out
    if code <= 0 or code >= 0x80000000:
        out["note"] = "Sent by a process (kill/raise), not caused by a bad instruction."
    elif code == 0x80:
        out["note"] = (
            "The kernel recorded no address. On x86-64 this usually means a non-canonical "
            "(garbage) pointer: look for one in `registers`."
        )
    elif has_address and addr is not None:
        out["address"] = hex(addr)
        if addr < 0x1000:
            out["note"] = "Near zero: likely a member or element reached through a null pointer."
    return out


def parse_registers(text: str) -> dict[str, str]:
    """{name: hex value} out of `info registers general`."""
    found = re.findall(r"^\s*([A-Za-z]\w*)\s+(0x[0-9a-fA-F]+)\b", text, re.M)
    return {name: value for name, value in found if not _DULL_REGISTERS.match(name)}


def _add_output(gdb: GdbSession, out: dict[str, Any], limit: int = 4000) -> None:
    """Fold in whatever the program and dprintf breakpoints have printed."""
    for key, text in (
        ("program_output", gdb.read_program_output()),
        ("dprintf_output", gdb.read_dprintf_output()),
    ):
        if text:
            out[key] = truncate(text, limit)


def _join_args(args: list[str] | str) -> str:
    """Program arguments for -exec-arguments, as one line.

    A string is passed through as written (the caller chose its quoting). A
    list means "exactly these argv entries", so each one is quoted: gdb hands
    the line to a shell on POSIX, where an unquoted space splits an argument
    and a stray quote makes the program fail to start, and to the C runtime's
    command-line parser on Windows.
    """
    if isinstance(args, str):
        return single_line(args, "args")
    if not isinstance(args, (list, tuple)):
        raise ValueError(f"args must be a list of strings or one string, got {type(args).__name__}")
    items = [single_line(a, f"args[{i}]") for i, a in enumerate(args)]
    if os.name == "nt":
        return subprocess.list2cmdline(items)
    return " ".join(shlex.quote(a) for a in items)


def _trace_expressions(expressions: Any) -> list[str]:
    if not isinstance(expressions, (list, tuple)) or not expressions:
        raise ValueError("expressions must be a non-empty list of C/C++ expressions")
    if len(expressions) > MAX_TRACE_EXPRESSIONS:
        raise ValueError(f"at most {MAX_TRACE_EXPRESSIONS} expressions, got {len(expressions)}")
    quoted = []
    for i, expression in enumerate(expressions):
        if not isinstance(expression, str) or not expression.strip():
            raise ValueError(f"expressions[{i}] must be a non-empty string")
        quoted.append(mi_quote(expression, f"expressions[{i}]"))
    return quoted


async def _trace_value(gdb: GdbSession, quoted: str) -> str:
    """One expression's value on one line; a failure is that cell's, not the trace's."""
    try:
        async with gdb.eval_lock:
            result = await gdb.send(f"-data-evaluate-expression {quoted}")
    except GdbError as exc:
        return f"<error: {str(exc)[:MAX_TRACE_VALUE]}>"
    value = re.sub(r"\n\s*", " ", str(result.payload.get("value", "")))
    return value if len(value) <= MAX_TRACE_VALUE else value[:MAX_TRACE_VALUE] + "[...]"


def require_writes(allow_writes: Any, what: str) -> None:
    """Refuse a mutation unless the caller opted in, like allow_function_calls."""
    if allow_writes is not True:
        raise ValueError(
            f"{what} changes the live program's state. Re-run with "
            "allow_writes=true if that is intended."
        )


def hex_bytes(data: Any, field: str = "data") -> bytes:
    """Bytes from a hex string: 'deadbeef', '0xdeadbeef' or 'de ad be ef'."""
    if not isinstance(data, str):
        raise ValueError(f"{field} must be a hex string such as 'deadbeef'")
    text = "".join(data.split())
    if text[:2].lower() == "0x":
        text = text[2:]
    if not text or len(text) % 2 or any(c not in "0123456789abcdefABCDEF" for c in text):
        raise ValueError(
            f"{field} must be an even number of hex digits such as 'deadbeef' "
            "(bytes in memory order), optionally prefixed with 0x"
        )
    raw = bytes.fromhex(text)
    if len(raw) > MAX_WRITE_BYTES:
        raise ValueError(f"{field} is {len(raw)} bytes; the limit per write is {MAX_WRITE_BYTES}")
    return raw


def _note_evaluation(out: dict[str, Any], bkpt: dict[str, Any], asked: Any) -> None:
    """Say where a condition asked to run on the target will actually run.

    gdb downloads a condition when it inserts the breakpoint, which is at the
    next resume -- so right after `set` the breakpoint still reads
    evaluated-by="host" even on a target that will evaluate it.
    """
    unsupported = "condition_evaluation_warning" in out
    where = "host" if unsupported else bkpt.get("evaluated-by")
    if where:
        out["condition_evaluated_by"] = where
    if asked != "target" or where == "target":
        return
    if unsupported:
        out["note"] = (
            "This target cannot evaluate breakpoint conditions, so gdb evaluates "
            "them on the host (only remote stubs such as gdbserver can)."
        )
    else:
        out["note"] = (
            "The condition is sent to the target when gdb inserts the breakpoint, "
            "at the next continue or step; gdb_breakpoint(operation='list') then "
            "shows evaluated-by. If it still says host, the target could not "
            "evaluate this condition (convenience variables, complex types)."
        )


def _breakpoint_number(number: Any) -> int:
    if isinstance(number, str) and number.strip().isdigit():
        number = int(number.strip())
    return bounded_int(number, "number", 1, 2**31 - 1)


class Debugger:
    """A registry of named GDB sessions (one 'default' session is enough for
    most workflows; extra names let you hold a core dump and a live process at
    the same time)."""

    def __init__(self, *, gdb_path: str = "gdb") -> None:
        self.gdb_path = gdb_path
        self.sessions: dict[str, GdbSession] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}

    # -- session plumbing ---------------------------------------------------

    def get(self, name: str = "default") -> GdbSession:
        session = self.sessions.get(name)
        if session is None or not session.alive:
            raise ValueError(
                f"No active GDB session named {name!r}. Call "
                "gdb_session(operation='start') first."
            )
        return session

    def _lock_for(self, name: str) -> asyncio.Lock:
        """One lock per session name, so starting/replacing session 'a' never
        blocks concurrent work on session 'b'."""
        lock = self._session_locks.get(name)
        if lock is None:
            lock = self._session_locks[name] = asyncio.Lock()
        return lock

    async def _ensure_session(self, name: str, *, gdb_path: str | None = None) -> GdbSession:
        """Get the session, starting one if it does not exist yet.

        attach, load_core and connect read like complete operations -- they
        name the target themselves -- so requiring a separate start first is a
        trap. They open their own session instead.
        """
        existing = self.sessions.get(name)
        if existing is not None and existing.alive:
            return existing
        async with self._lock_for(name):
            # Re-check: a concurrent start/attach for this same name
            # may have already won the race while we waited for the lock.
            existing = self.sessions.get(name)
            if existing is not None and existing.alive:
                return existing
            self.sessions.pop(name, None)
            await self._start_locked(session=name, gdb_path=gdb_path)
        return self.get(name)

    async def _configure_target(
        self,
        gdb: GdbSession,
        *,
        architecture: str | None = None,
        endian: str | None = None,
        sysroot: str | None = None,
    ) -> dict[str, Any]:
        """Apply cross-debugging settings: architecture, byte order, sysroot.

        A gdb only knows the architectures it was built for. A distribution's
        plain `gdb` is usually host-only (x86), so an ARM, RISC-V, ... target
        needs `gdb-multiarch` or the toolchain's own gdb (`arm-none-eabi-gdb`,
        `aarch64-linux-gnu-gdb`) -- pass it as gdb_path or GDB_PATH.
        """
        out: dict[str, Any] = {}
        if sysroot is not None:
            path = single_line(sysroot, "sysroot").strip()
            if not path:
                raise ValueError("sysroot must be a non-empty path")
            # CLI form: `set sysroot` takes the rest of the line verbatim, so
            # a path with spaces needs no quoting.
            await gdb.console(f"set sysroot {path}")
            out["sysroot"] = path
        if endian is not None:
            if endian not in ENDIANNESS:
                raise ValueError(f"endian must be one of: {', '.join(ENDIANNESS)}; got {endian!r}"[:200])
            await gdb.send(f"-gdb-set endian {endian}")
            out["endian"] = endian
        if architecture is not None:
            if not isinstance(architecture, str) or not _ARCH_NAME.match(architecture):
                raise ValueError(
                    "architecture must be a gdb architecture name such as 'arm', "
                    f"'aarch64', 'riscv:rv64' or 'auto'; got {architecture!r}"[:200]
                )
            try:
                await gdb.send(f"-gdb-set architecture {architecture}")
            except GdbError as exc:
                known = ""
                with contextlib.suppress(GdbError, asyncio.TimeoutError):
                    # With no argument gdb lists every name it accepts.
                    result = await gdb.send("-gdb-set architecture", raise_on_error=False)
                    known = str(result.record.error_message or "")
                raise ValueError(
                    f"{gdb.gdb_path!r} does not support architecture {architecture!r} "
                    f"({exc}). A host-only gdb cannot debug other CPUs: use "
                    "gdb-multiarch or the toolchain's gdb (e.g. arm-none-eabi-gdb, "
                    "aarch64-linux-gnu-gdb) via gdb_path or the GDB_PATH variable."
                    + (f" This gdb knows: {truncate(known, 1500)}" if known else "")
                ) from exc
        if out or architecture is not None:
            with contextlib.suppress(GdbError, asyncio.TimeoutError):
                out["architecture"] = (await gdb.console("show architecture")).strip()
        return out

    async def start(
        self,
        *,
        session: str = "default",
        binary: str | None = None,
        args: list[str] | str | None = None,
        cwd: str | None = None,
        gdb_path: str | None = None,
        use_init_file: bool = False,
        architecture: str | None = None,
        endian: str | None = None,
        sysroot: str | None = None,
    ) -> dict[str, Any]:
        async with self._lock_for(session):
            return await self._start_locked(
                session=session,
                binary=binary,
                args=args,
                cwd=cwd,
                gdb_path=gdb_path,
                use_init_file=use_init_file,
                architecture=architecture,
                endian=endian,
                sysroot=sysroot,
            )

    async def _start_locked(
        self,
        *,
        session: str,
        binary: str | None = None,
        args: list[str] | str | None = None,
        cwd: str | None = None,
        gdb_path: str | None = None,
        use_init_file: bool = False,
        architecture: str | None = None,
        endian: str | None = None,
        sysroot: str | None = None,
    ) -> dict[str, Any]:
        """The body of `start`, run while holding `_lock_for(session)`.

        Without the lock, two concurrent start calls for the same session
        name can both pass the "not already running" check before either
        finishes spawning gdb (spawning is an `await`, so it yields control
        back to the loop) -- the second registration then silently overwrites
        the first, leaking an orphaned, untracked gdb subprocess.
        """
        existing = self.sessions.get(session)
        live = [name for name, s in self.sessions.items() if s.alive and name != session]
        if len(live) >= MAX_SESSIONS:
            raise ValueError(
                f"{len(live)} GDB sessions are already open (the limit is "
                f"{MAX_SESSIONS}); stop one with gdb_session(operation='stop') first."
            )
        if existing is not None and existing.alive:
            raise ValueError(
                f"Session {session!r} is already running. Call "
                "gdb_session(operation='stop') first, "
                "or use a different session name."
            )

        gdb = GdbSession(
            gdb_path or self.gdb_path, cwd=cwd, use_init_file=use_init_file
        )
        await gdb.start()
        self.sessions[session] = gdb

        out: dict[str, Any] = {
            "session": session,
            "mi_version": gdb.mi_version,
            "inferior_tty": gdb.inferior_tty,
        }
        with contextlib.suppress(GdbError):
            out["gdb_version"] = (await gdb.console("show version")).strip().splitlines()[0]

        try:
            out.update(
                await self._configure_target(
                    gdb, architecture=architecture, endian=endian, sysroot=sysroot
                )
            )
        except BaseException:
            # A session that could not be set up as asked is not left behind.
            self.sessions.pop(session, None)
            with contextlib.suppress(Exception):
                await gdb.close()
            raise
        if binary:
            out.update(await self.load_binary(binary, args=args, session=session))
        return out

    async def load_binary(
        self,
        binary: str,
        *,
        args: list[str] | str | None = None,
        session: str = "default",
    ) -> dict[str, Any]:
        gdb = self.get(session)
        path = os.path.abspath(os.path.expanduser(binary))
        if not os.path.exists(path):
            raise ValueError(f"Binary not found: {path}")
        await gdb.send(f"-file-exec-and-symbols {mi_quote(path, 'binary')}")
        gdb.binary = path
        out: dict[str, Any] = {"binary": path}
        if args:
            argstr = _join_args(args)
            await gdb.send(f"-exec-arguments {argstr}")
            out["args"] = argstr
        with contextlib.suppress(GdbError):
            info = await gdb.console("info functions ^main$")
            out["has_main"] = "main" in info
        return out

    async def attach(
        self, pid: int, *, binary: str | None = None, session: str = "default"
    ) -> dict[str, Any]:
        pid = bounded_int(pid, "pid", 1, 2**31 - 1)
        gdb = await self._ensure_session(session)
        if binary:
            await self.load_binary(binary, session=session)
        gdb.drain_stops()
        await gdb.send(f"-target-attach {pid}", timeout=60)
        gdb.attached_pid = pid
        # Attaching stops the process; report where it landed.
        stop = gdb.last_stop or await gdb.wait_for_stop(timeout=5)
        out = {
            "attached_pid": int(pid),
            "stop": await describe_stop(stop, running=gdb.running),
        }
        if stop is None:
            out["stop"] = await self.status(session=session)
        return out

    async def connect(
        self,
        target: str,
        *,
        session: str = "default",
        extended: bool = False,
        binary: str | None = None,
        download: bool = False,
        architecture: str | None = None,
        endian: str | None = None,
        sysroot: str | None = None,
        gdb_path: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Connect to a remote target: gdbserver, OpenOCD, J-Link, QEMU's gdbstub...

        This is how an embedded or cross target is debugged -- an ARM board
        behind OpenOCD, an aarch64 Linux box running gdbserver. `target` is
        whatever `target remote` takes: `host:port`, `/dev/ttyUSB0`, or a
        `| command` pipe. `download` flashes/loads the binary (gdb's `load`).
        """
        if not isinstance(target, str):
            raise ValueError(f"target must be a string such as 'localhost:3333', got {type(target).__name__}")
        target = single_line(target, "target").strip()
        if not target:
            raise ValueError("target must be non-empty, e.g. 'localhost:3333' or '/dev/ttyUSB0'")
        if len(target) > MAX_TARGET_LEN:
            raise ValueError(f"target is {len(target)} characters; the limit is {MAX_TARGET_LEN}")
        timeout = bounded_float(timeout, "timeout", 1, MAX_TIMEOUT)
        if download and not binary:
            existing = self.sessions.get(session)
            if existing is None or not existing.binary:
                raise ValueError("download=true needs a binary to load onto the target")
        gdb = await self._ensure_session(session, gdb_path=gdb_path)
        if gdb.remote_target:
            raise ValueError(
                f"Session {session!r} is already connected to {gdb.remote_target!r}. "
                "Call gdb_session(operation='stop') first, or use another session name."
            )
        out: dict[str, Any] = {"session": session}
        out.update(
            await self._configure_target(
                gdb, architecture=architecture, endian=endian, sysroot=sysroot
            )
        )
        if binary:
            out.update(await self.load_binary(binary, session=session))
        kind = "extended-remote" if extended else "remote"
        gdb.drain_stops()
        after = gdb.stop_cursor()
        # Not mi_quote()d: -target-select hands its arguments to `target`
        # verbatim, quotes included ("localhost:3333" would not resolve).
        await gdb.send(f"-target-select {kind} {target}", timeout=timeout)
        gdb.remote_target = target
        gdb.remote_extended = bool(extended)
        out.update({"target": target, "mode": kind})
        if download:
            loaded = await gdb.send("-target-download", timeout=max(timeout, 600.0))
            out["download"] = {
                k: v for k, v in loaded.payload.items() if isinstance(v, (str, int))
            } or "done"
        # Connecting halts the target; the stop usually lands before ^connected.
        stop = await gdb.wait_for_stop(2.0, after=after)
        gdb.drain_stops()
        if stop is not None or gdb.last_stop is not None:
            out["stop"] = await describe_stop(stop or gdb.last_stop, running=gdb.running)
        else:
            out["stop"] = {
                "state": "connected",
                "note": (
                    "No program is running on the target yet. With extended=true, "
                    "start one with gdb_exec(operation='run')."
                ),
            }
        if "architecture" not in out:
            with contextlib.suppress(GdbError, asyncio.TimeoutError):
                out["architecture"] = (await gdb.console("show architecture")).strip()
        return out

    async def load_core(
        self, binary: str, core: str, *, session: str = "default"
    ) -> dict[str, Any]:
        gdb = await self._ensure_session(session)
        await self.load_binary(binary, session=session)
        core_path = os.path.abspath(os.path.expanduser(single_line(core, "core")))
        if not os.path.exists(core_path):
            raise ValueError(f"Core file not found: {core_path}")
        gdb.last_stop = None
        # No MI command for core files; the CLI one is the supported route.
        output = await gdb.console(f"core-file {core_path}", timeout=120)
        gdb.core_file = core_path
        result = {
            "core": core_path,
            "binary": gdb.binary,
            "gdb_output": truncate(output, 4000),
        }
        with contextlib.suppress(GdbError, ValueError):
            result["backtrace"] = (await self.backtrace(limit=20, session=session))[
                "frames"
            ]
        return result

    async def stop(
        self, *, session: str = "default", kill: bool = False
    ) -> dict[str, Any]:
        gdb = self.sessions.pop(session, None)
        if gdb is None:
            return {"session": session, "status": "no such session"}
        was_attached = gdb.attached_pid is not None or bool(gdb.remote_target)
        await gdb.close(kill=kill)
        return {
            "session": session,
            "status": "closed",
            "action": "killed"
            if kill
            else ("detached" if was_attached else "terminated"),
        }

    async def status(self, *, session: str = "default") -> dict[str, Any]:
        gdb = self.get(session)
        out: dict[str, Any] = {
            "session": session,
            "running": gdb.running,
            "binary": gdb.binary,
            "attached_pid": gdb.attached_pid,
            "core_file": gdb.core_file,
        }
        if gdb.remote_target:
            out["remote_target"] = gdb.remote_target
        if gdb.running:
            out["state"] = "running"
            out["note"] = "Call gdb_exec(operation='interrupt') to halt and inspect."
            return out
        with contextlib.suppress(GdbError):
            frame = (await gdb.send("-stack-info-frame")).payload.get("frame")
            if isinstance(frame, dict):
                out["frame"] = frame
                ctx = await asyncio.to_thread(
                    source_context, frame.get("fullname"), frame.get("line")
                )
                if ctx:
                    out["source"] = ctx
        if gdb.last_stop is not None:
            out["last_stop_reason"] = gdb.last_stop.reason
        return out

    # -- execution ----------------------------------------------------------

    async def run(
        self,
        *,
        session: str = "default",
        args: list[str] | str | None = None,
        stop_at_main: bool = True,
        timeout: float = DEFAULT_STOP_TIMEOUT,
        wait_for_stop: bool = True,
    ) -> dict[str, Any]:
        gdb = self.get(session)
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        if gdb.remote_target and not gdb.remote_extended:
            raise ValueError(
                f"This session is connected to {gdb.remote_target!r} with `target "
                "remote`, where the program is already loaded and halted: use "
                "gdb_exec(operation='continue'). To start programs on the target, "
                "connect with extended=true (gdbserver --multi)."
            )
        if not gdb.binary:
            raise ValueError(
                "No binary loaded. Call gdb_session(operation='start') with a binary first."
            )
        if args:
            await gdb.send(f"-exec-arguments {_join_args(args)}")
        command = "-exec-run --start" if stop_at_main else "-exec-run"
        try:
            if not wait_for_stop:
                return await self._resume_nowait(gdb, command)
            _result, stop = await gdb.execute(command, stop_timeout=timeout)
        except GdbError:
            if not stop_at_main:
                raise
            # --start needs a `main`; retry plainly for stripped/odd binaries.
            if not wait_for_stop:
                return await self._resume_nowait(gdb, "-exec-run")
            _result, stop = await gdb.execute("-exec-run", stop_timeout=timeout)
        return await self._exec_result(gdb, stop)

    async def cont(
        self,
        *,
        session: str = "default",
        timeout: float = DEFAULT_STOP_TIMEOUT,
        wait_for_stop: bool = True,
    ) -> dict[str, Any]:
        gdb = self.get(session)
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        if not wait_for_stop:
            return await self._resume_nowait(gdb, "-exec-continue")
        _result, stop = await gdb.execute("-exec-continue", stop_timeout=timeout)
        return await self._exec_result(gdb, stop)

    async def _resume_nowait(self, gdb: GdbSession, command: str) -> dict[str, Any]:
        """Start the program moving and return at once, without waiting for a stop.

        The stop is not lost: wait_stop() picks it up later, and interrupt()
        halts the program in the meantime.
        """
        gdb.drain_stops()
        await gdb.send(command, timeout=20)
        out: dict[str, Any] = {
            "state": "running",
            "note": (
                "Resumed without waiting. Call gdb_exec(operation='wait_stop') to wait "
                "for the next stop, or gdb_exec(operation='interrupt') to halt it now."
            ),
        }
        _add_output(gdb, out)
        return out

    async def wait_stop(
        self, *, session: str = "default", timeout: float = 60.0
    ) -> dict[str, Any]:
        """Wait for the next stop of a program resumed without waiting."""
        gdb = self.get(session)
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        # A stop that already happened since the resume is returned at once.
        stop = await gdb.wait_for_stop(0)
        if stop is None:
            if not gdb.running:
                out = await self.status(session=session)
                out["note"] = "The program is not running, so there is no stop to wait for."
                return out
            stop = await gdb.wait_for_stop(timeout)
        return await self._exec_result(gdb, stop)

    async def step(
        self,
        kind: str = "step",
        *,
        count: int = 1,
        session: str = "default",
        timeout: float = DEFAULT_STOP_TIMEOUT,
    ) -> dict[str, Any]:
        gdb = self.get(session)
        if kind not in STEP_KINDS:
            raise ValueError(
                f"Unknown step kind {kind!r}. Use one of: {', '.join(sorted(STEP_KINDS))}"
            )
        command = STEP_KINDS[kind]
        count = bounded_int(count, "count", 1, MAX_STEP_COUNT)
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        stop: StopEvent | None = None
        for _ in range(count):
            _result, stop = await gdb.execute(command, stop_timeout=timeout)
            if stop is None or stop.exited:
                break
        return await self._exec_result(gdb, stop)

    async def interrupt(
        self, *, session: str = "default", timeout: float = 10.0
    ) -> dict[str, Any]:
        gdb = self.get(session)
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        was_running = gdb.running
        stop = await gdb.interrupt(timeout=timeout)
        # This stop has now been reported: a later wait_stop must not return it again.
        gdb.drain_stops()
        out = await self._exec_result(gdb, stop)
        if not was_running:
            out["note"] = "The program was not running; nothing was interrupted."
        elif stop is None:
            out["note"] = (
                "The target did not stop within the timeout. Some remote stubs ignore "
                "interrupts while busy; retry with a longer timeout, or stop the session."
            )
        return out

    async def trace(
        self,
        location: str,
        expressions: list[str],
        *,
        session: str = "default",
        max_hits: int = 20,
        condition: str | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Record `expressions` at each of the next `max_hits` hits of `location`.

        Runs the stop / evaluate / continue loop here rather than one tool
        call per stop. The program is left stopped -- at the last recorded
        hit, at whatever else stopped it, or halted when time ran out -- and
        the breakpoint used is removed.
        """
        gdb = self.get(session)
        quoted = _trace_expressions(expressions)
        max_hits = bounded_int(max_hits, "max_hits", 1, MAX_TRACE_HITS)
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        if gdb.running:
            raise ValueError("The program is running; gdb_exec(operation='interrupt') it before tracing.")
        condition_arg = f"-c {mi_quote(condition, 'condition')} " if condition else ""
        inserted = await gdb.send(f"-break-insert {condition_arg}{mi_quote(location, 'location')}")
        bkpt = inserted.payload.get("bkpt")
        number = str(bkpt.get("number")) if isinstance(bkpt, dict) else ""

        rows: list[list[Any]] = []
        size = 0
        ended = "max_hits"
        stop: StopEvent | None = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        left_behind = False
        try:
            while len(rows) < max_hits:
                remaining = deadline - loop.time()
                if size > MAX_TRACE_TEXT:
                    ended = "size_limit"
                    break
                if rows and remaining <= 0:
                    ended = "timeout"
                    break
                _result, stop = await gdb.execute("-exec-continue", stop_timeout=max(0.0, remaining))
                if stop is None:
                    ended = "timeout"
                    stop = await gdb.interrupt()
                    gdb.drain_stops()
                if stop is None or not await self._is_trace_hit(gdb, stop, number, len(rows)):
                    if ended != "timeout":
                        ended = "exited" if stop is not None and stop.exited else "other_stop"
                    break
                row = [stop.payload.get("thread-id"), *[await _trace_value(gdb, q) for q in quoted]]
                size += sum(len(str(cell)) for cell in row)
                rows.append(row)
                if ended == "timeout":
                    break
        except GdbError as exc:
            if "not being run" in str(exc):
                raise GdbError(
                    f"{exc} -- start it first, e.g. gdb_exec(operation='run'), then trace."
                ) from exc
            raise
        finally:
            # Its own task, so a cancelled call still leaves no breakpoint behind.
            left_behind = not await asyncio.shield(
                asyncio.ensure_future(self._end_trace(gdb, number))
            )

        out: dict[str, Any] = {
            "location": location,
            "columns": ["thread", *expressions],
            "rows": rows,
            "hits": len(rows),
            "ended": ended,
        }
        if left_behind:
            out["warning"] = f"Breakpoint {number} could not be removed; delete it once the program stops."
        out["stop"] = await self._exec_result(gdb, stop)
        return out

    async def _is_trace_hit(
        self, gdb: GdbSession, stop: StopEvent, number: str, hits: int
    ) -> bool:
        if stop.exited or stop.reason != "breakpoint-hit":
            return False
        if str(stop.payload.get("bkptno")) == number:
            return True
        # With several breakpoints at one address gdb names only the first,
        # but counts the hit on each of them.
        result = await gdb.send("-break-list")
        for entry in _as_list(result.payload.get("BreakpointTable", {}).get("body")):
            if isinstance(entry, dict) and str(entry.get("number")) == number:
                times = str(entry.get("times"))
                return times.isdigit() and int(times) > hits
        return False

    async def _end_trace(self, gdb: GdbSession, number: str) -> bool:
        """Remove a trace's breakpoint, halting the program first if need be."""
        with contextlib.suppress(GdbError, GdbStartupError, asyncio.TimeoutError):
            if gdb.running:
                await gdb.interrupt(timeout=5)
            await gdb.send(f"-break-delete {number}", timeout=10)
            return True
        return not gdb.alive

    async def record(
        self,
        *,
        session: str = "default",
        action: str = "start",
        method: str | None = None,
    ) -> dict[str, Any]:
        """Start or stop recording execution history, needed for `reverse`.

        Recording has real overhead and a memory cost that grows with how long
        it runs, so it is opt-in rather than always-on.

        No MI command exists for this -- like core-file loading, `record` is
        CLI-only, so this goes through the console route.
        """
        gdb = self.get(session)
        if action not in RECORD_ACTIONS:
            raise ValueError(f"action must be one of: {', '.join(sorted(RECORD_ACTIONS))}")
        command = RECORD_ACTIONS[action]
        if action == "start" and method:
            if not isinstance(method, str) or len(method) > 32 or not _RECORD_METHOD.match(method):
                raise ValueError(
                    f"method must be a record method such as 'full' or 'btrace pt', got {method!r}"
                )
            command += f" {method}"
        await gdb.console(command, timeout=30)
        return {"recording": action == "start", "method": method if action == "start" else None}

    async def reverse(
        self,
        kind: str = "continue",
        *,
        session: str = "default",
        count: int = 1,
        timeout: float = DEFAULT_STOP_TIMEOUT,
    ) -> dict[str, Any]:
        """Run the program backward. Requires record(action="start") first.

        Reuses the same stop machinery as step/cont -- frame,
        source context, and the locals diff all just work, except now "new"
        is where execution is heading (backward) and "old" is where it just
        was.
        """
        gdb = self.get(session)
        if kind not in REVERSE_KINDS:
            raise ValueError(
                f"Unknown reverse kind {kind!r}. Use one of: {', '.join(sorted(REVERSE_KINDS))}"
            )
        command = REVERSE_KINDS[kind]
        count = bounded_int(count, "count", 1, MAX_STEP_COUNT)
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        stop: StopEvent | None = None
        for _ in range(count):
            try:
                _result, stop = await gdb.execute(command, stop_timeout=timeout)
            except GdbError as exc:
                raise GdbError(
                    f"{exc} -- reverse execution needs a process record. Call "
                    "gdb_session(operation='record', action='start') first.",
                    command,
                ) from exc
            if stop is None or stop.exited:
                break
        return await self._exec_result(gdb, stop)

    async def _exec_result(self, gdb: GdbSession, stop: StopEvent | None) -> dict[str, Any]:
        out = await describe_stop(stop, running=gdb.running)
        diff = await self._diff_locals(gdb, stop)
        if diff:
            out.update(diff)
        _add_output(gdb, out)
        return out

    async def _diff_locals(
        self, gdb: GdbSession, stop: StopEvent | None
    ) -> dict[str, Any] | None:
        """Report only the locals that changed since the previous stop.

        The frame already answers "where am I" on every stop; the full locals
        list on top of that answers "what does everything look like" -- which
        is mostly unchanged values on every iteration of a tight step loop.
        Diffing against the previous stop's snapshot keeps that answer small
        without losing it: the first stop in a scope (or after a scope change)
        still returns everything, since there is nothing to diff against yet.
        """
        if stop is None or stop.exited:
            gdb.locals_baseline = None
            gdb.locals_baseline_scope = None
            return None

        frame = stop.payload.get("frame")
        scope = frame.get("func") if isinstance(frame, dict) else None
        try:
            variables = await _stack_variables(gdb)
        except GdbError:
            return None
        current = {
            v.get("name"): v.get("value")
            for v in variables
            if isinstance(v, dict) and v.get("name")
        }

        baseline = gdb.locals_baseline
        same_scope = gdb.locals_baseline_scope == scope
        gdb.locals_baseline = current
        gdb.locals_baseline_scope = scope

        if baseline is None or not same_scope:
            return {"variables": _clip_values(variables)}
        return diff_locals(baseline, current)

    # -- breakpoints --------------------------------------------------------

    async def set_breakpoint(
        self,
        location: str,
        *,
        session: str = "default",
        condition: str | None = None,
        temporary: bool = False,
        pending: bool = True,
        ignore_count: int | None = None,
        condition_evaluation: str | None = None,
    ) -> dict[str, Any]:
        gdb = self.get(session)
        mode: dict[str, Any] = {}
        if condition_evaluation is not None:
            mode = await self._set_condition_evaluation(gdb, condition_evaluation)
        parts = ["-break-insert"]
        if temporary:
            parts.append("-t")
        if pending:
            parts.append("-f")
        if condition:
            parts.append(f"-c {mi_quote(condition, 'condition')}")
        if ignore_count:
            parts.append(f"-i {bounded_int(ignore_count, 'ignore_count', 0, 2**31 - 1)}")
        parts.append(mi_quote(location, "location"))
        result = await gdb.send(" ".join(parts))
        bkpt = result.payload.get("bkpt", {})
        out: dict[str, Any] = {"breakpoint": bkpt}
        out.update(mode)
        warning = (result.log or "").strip()
        if warning:
            out["warning"] = truncate(warning, 2000)
        if mode and condition and isinstance(bkpt, dict):
            _note_evaluation(out, bkpt, condition_evaluation)
        return out

    async def _set_condition_evaluation(self, gdb: GdbSession, mode: Any) -> dict[str, Any]:
        """`set breakpoint condition-evaluation`: who evaluates breakpoint conditions.

        `target` downloads each condition to the remote stub (gdbserver and
        others that support it), so a breakpoint whose condition is false
        never round-trips to gdb -- much faster on a hot path or a slow link.
        gdb falls back to host evaluation, with a warning, when the target
        cannot do it. The setting is session-wide and also re-applies to
        breakpoints that already exist.
        """
        if mode not in CONDITION_EVALUATION:
            raise ValueError(
                f"condition_evaluation must be one of: {', '.join(CONDITION_EVALUATION)}; got {mode!r}"[:200]
            )
        result = await gdb.send(f"-gdb-set breakpoint condition-evaluation {mode}")
        out: dict[str, Any] = {"condition_evaluation": mode}
        warning = (result.log or "").strip()
        if warning:
            out["condition_evaluation_warning"] = truncate(warning, 2000)
        return out

    async def set_watchpoint(
        self, expression: str, *, session: str = "default", kind: str = "write"
    ) -> dict[str, Any]:
        gdb = self.get(session)
        flag = {"write": "", "read": "-r", "access": "-a"}.get(kind)
        if flag is None:
            raise ValueError("kind must be one of: write, read, access")
        quoted = mi_quote(expression, "expression")
        result = await gdb.send(f"-break-watch {flag} {quoted}".replace("  ", " "))
        return {"watchpoint": result.payload}

    async def list_breakpoints(self, *, session: str = "default") -> dict[str, Any]:
        gdb = self.get(session)
        result = await gdb.send("-break-list")
        table = result.payload.get("BreakpointTable", {})
        out: dict[str, Any] = {"breakpoints": _as_list(table.get("body"))}
        with contextlib.suppress(GdbError, asyncio.TimeoutError):
            shown = await gdb.send("-gdb-show breakpoint condition-evaluation")
            if shown.payload.get("value"):
                out["condition_evaluation"] = shown.payload["value"]
        return out

    async def delete_breakpoint(
        self, number: int | str, *, session: str = "default"
    ) -> dict[str, Any]:
        gdb = self.get(session)
        number = _breakpoint_number(number)
        await gdb.send(f"-break-delete {number}")
        return {"deleted": number}

    async def enable_breakpoint(
        self, number: int | str, *, enabled: bool = True, session: str = "default"
    ) -> dict[str, Any]:
        gdb = self.get(session)
        number = _breakpoint_number(number)
        verb = "-break-enable" if enabled else "-break-disable"
        await gdb.send(f"{verb} {number}")
        return {"breakpoint": number, "enabled": enabled}

    async def modify_breakpoint(
        self,
        number: int | str,
        *,
        session: str = "default",
        condition: str | None = None,
        ignore_count: int | None = None,
        condition_evaluation: str | None = None,
    ) -> dict[str, Any]:
        """Change an existing breakpoint's condition or ignore count in place.

        Deleting and recreating it to change one field would lose its number
        and accumulated hit count. `condition=""` clears the condition (MI's
        `-break-condition NUMBER` with no expression does exactly that);
        `ignore_count=0` clears the ignore count the same way.
        """
        gdb = self.get(session)
        if condition is None and ignore_count is None and condition_evaluation is None:
            raise ValueError(
                "Pass condition, ignore_count and/or condition_evaluation -- "
                "nothing to change otherwise."
            )
        number = _breakpoint_number(number)
        mode: dict[str, Any] = {}
        if condition_evaluation is not None:
            mode = await self._set_condition_evaluation(gdb, condition_evaluation)
        if condition is not None:
            # Quoted, so a string literal in the condition survives MI's
            # argument parsing; an empty condition clears it instead.
            condition = single_line(condition, "condition")
            quoted = mi_quote(condition, "condition") if condition.strip() else ""
            await gdb.send(f"-break-condition {number} {quoted}".rstrip())
        if ignore_count is not None:
            ignore_count = bounded_int(ignore_count, "ignore_count", 0, 2**31 - 1)
            await gdb.send(f"-break-after {number} {ignore_count}")

        result = await gdb.send("-break-list")
        table = result.payload.get("BreakpointTable", {})
        for entry in _as_list(table.get("body")):
            if isinstance(entry, dict) and str(entry.get("number")) == str(number):
                out: dict[str, Any] = {"breakpoint": entry, **mode}
                if mode and entry.get("cond"):
                    _note_evaluation(out, entry, condition_evaluation)
                return out
        return {"breakpoint": None, "note": f"breakpoint {number} not found after modification", **mode}

    # -- inspection ---------------------------------------------------------

    async def backtrace(
        self,
        *,
        session: str = "default",
        limit: int = 30,
        full: bool = False,
        thread: int | None = None,
    ) -> dict[str, Any]:
        gdb = self.get(session)
        limit = bounded_int(limit, "limit", 1, MAX_FRAMES)
        thread_arg = (
            f" --thread {bounded_int(thread, 'thread_id', 0, 2**31 - 1)}"
            if thread is not None
            else ""
        )
        result = await gdb.send(f"-stack-list-frames{thread_arg} 0 {limit - 1}")
        frames = _as_list(result.payload.get("stack"))
        out: dict[str, Any] = {"frames": frames, "frame_count": len(frames)}
        if full:
            out["variables"] = _clip_values(await _stack_variables(gdb, thread_arg))
        return out

    async def triage(
        self, *, session: str = "default", frames: int = 5, max_threads: int = 20
    ) -> dict[str, Any]:
        """Why and where the program stopped, in one answer.

        The stack and locals are required; every other part is best effort
        and, when the target cannot provide it, named under `unavailable`.
        """
        gdb = self.get(session)
        frames = bounded_int(frames, "frames", 0, MAX_TRIAGE_FRAMES)
        max_threads = bounded_int(max_threads, "max_threads", 0, MAX_TRIAGE_THREADS)
        if gdb.running:
            raise ValueError(
                "The program is running; gdb_exec(operation='interrupt') it before triage."
            )
        out: dict[str, Any] = {}
        unavailable: dict[str, str] = {}

        stop = gdb.last_stop  # load_core clears it, so one here is the live program's
        thread = None
        if stop is not None and not stop.exited:
            out["reason"] = stop.reason
            for key, name in (("signal-name", "signal"), ("signal-meaning", "signal_meaning")):
                if key in stop.payload:
                    out[name] = stop.payload[key]
            thread = to_int(stop.payload.get("thread-id"))
        elif gdb.core_file:
            out["core_file"] = gdb.core_file
        listing: dict[str, Any] = {}
        try:
            listing = await self.list_threads(session=session)
        except _SOFT_FAILURES as exc:
            unavailable["threads"] = str(exc)
        if thread is None:
            thread = to_int(listing.get("current_thread_id"))
        at = f" --thread {thread}" if thread is not None else ""

        try:
            stack = await self.backtrace(session=session, limit=30, thread=thread)
        except GdbError as exc:
            raise GdbError(
                f"nothing to triage: {exc} Run or attach to a program, or load a core, first."
            ) from exc
        if thread is not None:
            out["thread_id"] = thread

        if "core_file" in out or "signal" in out:
            # Only Linux targets have $_siginfo, hence the suppress.
            with contextlib.suppress(*_SOFT_FAILURES):
                parts = []
                for field in ("si_signo", "si_code", "_sifields._sigfault.si_addr"):
                    result = await gdb.send(
                        f'-data-evaluate-expression{at} "$_siginfo.{field}"'
                    )
                    parts.append(to_int(str(result.payload.get("value")).split(" ")[0]))
                fault = describe_fault(*parts)
                if fault:
                    out["fault"] = fault

        listed = [f for f in stack["frames"] if isinstance(f, dict)]
        with_source = [f for f in listed if to_int(f.get("line")) is not None]
        for frame in with_source[:frames]:
            try:
                variables = await _stack_variables(gdb, f"{at} --frame {frame.get('level')}")
            except _SOFT_FAILURES as exc:
                unavailable.setdefault("locals", str(exc))
                continue
            frame["variables"] = _clip_values(variables)
        for frame in with_source:
            ctx = await asyncio.to_thread(source_context, frame.get("fullname"), frame.get("line"))
            if ctx:
                out["source"] = {"frame": frame.get("level"), "lines": ctx}
                break
        out["backtrace"] = listed

        try:
            result = await gdb.send(
                f'-data-disassemble{at} --frame 0 -s "$pc" -e "$pc + 1" -- 0'
            )
            instructions = _as_list(result.payload.get("asm_insns"))
            if instructions and isinstance(instructions[0], dict):
                out["instruction"] = instructions[0].get("inst")
        except _SOFT_FAILURES as exc:
            unavailable["instruction"] = str(exc)
        try:
            result = await gdb.send(
                f'-interpreter-exec{at} --frame 0 console "info registers general"'
            )
            out["registers"] = parse_registers(result.console)
        except _SOFT_FAILURES as exc:
            unavailable["registers"] = str(exc)

        threads = [t for t in listing.get("threads", []) if isinstance(t, dict)]
        others = []
        for entry in threads:
            if to_int(entry.get("id")) == thread:
                continue
            top = entry.get("frame") if isinstance(entry.get("frame"), dict) else {}
            others.append(
                {
                    key: value
                    for key, value in (
                        ("id", entry.get("id")),
                        ("name", entry.get("name") or entry.get("target-id")),
                        ("func", top.get("func")),
                        ("file", top.get("file")),
                        ("line", top.get("line")),
                    )
                    if value is not None
                }
            )
        if threads:
            out["thread_count"] = len(threads)
        if others and max_threads:
            out["other_threads"] = others[:max_threads]
        if unavailable:
            out["unavailable"] = unavailable
        return out

    async def select_frame(
        self, level: int, *, session: str = "default"
    ) -> dict[str, Any]:
        gdb = self.get(session)
        level = bounded_int(level, "level", 0, 2**31 - 1)
        await gdb.send(f"-stack-select-frame {level}")
        info = await gdb.send("-stack-info-frame")
        frame = info.payload.get("frame", {})
        out: dict[str, Any] = {
            "frame": frame,
            "variables": _clip_values(await _stack_variables(gdb), 4000),
        }
        if isinstance(frame, dict):
            ctx = await asyncio.to_thread(
                source_context, frame.get("fullname"), frame.get("line")
            )
            if ctx:
                out["source"] = ctx
        return out

    async def evaluate(
        self,
        expression: str,
        *,
        session: str = "default",
        allow_function_calls: bool = False,
    ) -> dict[str, Any]:
        """Evaluate an expression in the selected frame.

        Inferior function calls are blocked by default: on a process you have
        attached to in production, `print some_func()` really does run that
        code inside the live process.
        """
        gdb = self.get(session)
        quoted = mi_quote(expression, "expression")
        if allow_function_calls:
            # The on/evaluate/off sequence must not interleave with another
            # evaluate, or that one would run with function calls allowed
            # without having asked for it.
            async with gdb.eval_lock:
                return await self._evaluate_with_calls(gdb, expression, quoted)
        try:
            # Plain evaluates take the lock too -- they are exactly the ones
            # that must never land inside another call's "on" window.
            async with gdb.eval_lock:
                result = await gdb.send(f"-data-evaluate-expression {quoted}")
        except GdbError as exc:
            if "may-call-functions" in str(exc) or "not allowed" in str(exc).lower():
                raise GdbError(
                    f"{exc} -- this expression calls a function in the inferior. "
                    "Re-run with allow_function_calls=true if that side effect "
                    "is acceptable on this target."
                ) from exc
            raise
        return {
            "expression": expression,
            "value": truncate(str(result.payload.get("value", "")), 8000),
        }

    async def _evaluate_with_calls(
        self, gdb: GdbSession, expression: str, quoted: str
    ) -> dict[str, Any]:
        """evaluate() with inferior calls allowed; caller holds gdb.eval_lock."""
        await gdb.send("-gdb-set may-call-functions on", raise_on_error=False)
        try:
            result = await gdb.send(f"-data-evaluate-expression {quoted}")
        finally:
            await gdb.send("-gdb-set may-call-functions off", raise_on_error=False)
        return {
            "expression": expression,
            "value": truncate(str(result.payload.get("value", "")), 8000),
        }

    async def list_threads(self, *, session: str = "default") -> dict[str, Any]:
        gdb = self.get(session)
        result = await gdb.send("-thread-info")
        return {
            "threads": _as_list(result.payload.get("threads")),
            "current_thread_id": result.payload.get("current-thread-id"),
        }

    async def select_thread(
        self, thread_id: int, *, session: str = "default"
    ) -> dict[str, Any]:
        gdb = self.get(session)
        thread_id = bounded_int(thread_id, "thread_id", 0, 2**31 - 1)
        await gdb.send(f"-thread-select {thread_id}")
        return await self.status(session=session)

    async def registers(
        self, *, session: str = "default", names: list[str] | None = None
    ) -> dict[str, Any]:
        gdb = self.get(session)
        names_result = await gdb.send("-data-list-register-names")
        all_names = [n for n in _as_list(names_result.payload.get("register-names"))]
        values_result = await gdb.send("-data-list-register-values x")
        values = _as_list(values_result.payload.get("register-values"))

        table: dict[str, Any] = {}
        for entry in values:
            if not isinstance(entry, dict):
                continue
            try:
                idx = int(entry.get("number", -1))
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(all_names) and all_names[idx]:
                table[all_names[idx]] = entry.get("value")
        if names:
            table = {k: v for k, v in table.items() if k in set(names)}
        return {"registers": table}

    async def write_memory(
        self,
        address: str,
        data: str,
        *,
        session: str = "default",
        allow_writes: bool = False,
    ) -> dict[str, Any]:
        """Write raw bytes at an address, then read them back."""
        require_writes(allow_writes, "write_memory")
        raw = hex_bytes(data)
        gdb = self.get(session)
        quoted = mi_quote(address, "address")
        async with gdb.eval_lock:  # the address is an expression
            await gdb.send(f'-data-write-memory-bytes {quoted} "{raw.hex()}"')
            back = await gdb.send(f"-data-read-memory-bytes {quoted} {len(raw)}")
        blocks = _as_list(back.payload.get("memory"))
        readback = "".join(str(b.get("contents", "")) for b in blocks if isinstance(b, dict))
        return {
            "address": address,
            "bytes_written": len(raw),
            "readback": truncate(readback, 4000),
            "verified": readback.lower() == raw.hex(),
        }

    async def set_variable(
        self,
        expression: str,
        value: str,
        *,
        session: str = "default",
        allow_writes: bool = False,
    ) -> dict[str, Any]:
        """Assign `value` to the lvalue `expression` (a variable, field, element...).

        Inferior function calls stay blocked: a value like `f()` is refused,
        exactly as in evaluate() without allow_function_calls.
        """
        require_writes(allow_writes, "set_var")
        for text, field in ((expression, "expression"), (value, "value")):
            if not single_line(text, field).strip():
                raise ValueError(f"{field} must be a non-empty expression")
        gdb = self.get(session)
        quoted = mi_quote(f"({expression}) = ({value})", "expression")
        async with gdb.eval_lock:
            result = await gdb.send(f"-data-evaluate-expression {quoted}")
        return {
            "expression": expression,
            "value": truncate(str(result.payload.get("value", "")), 8000),
        }

    async def read_memory(
        self,
        address: str,
        *,
        session: str = "default",
        count: int = 16,
        word_size: int = 8,
        per_row: int | None = None,
        as_char: bool = True,
    ) -> dict[str, Any]:
        """Dump a range of memory in hex, as `count` words of `word_size` bytes.

        `address` may be any expression GDB accepts: `0x7ffd1234`, `&buf`,
        `$sp`, `packet->payload`.
        """
        gdb = self.get(session)
        if word_size not in WORD_SIZES:
            raise ValueError(
                f"word_size must be one of {WORD_SIZES} "
                "(4 = word, 8 = giant word, as in GDB's x/ sizes)"
            )
        count = bounded_int(count, "count", 1, MAX_MEMORY_WORDS)
        cols = (
            bounded_int(per_row, "per_row", 1, MAX_PER_ROW)
            if per_row is not None
            else _COLS_BY_WORD_SIZE.get(word_size, 4)
        )
        rows = (count + cols - 1) // cols

        quoted = mi_quote(address, "address")
        command = f"-data-read-memory {quoted} x {word_size} {rows} {cols}"
        if as_char:
            # GDB wants the literal replacement character here, not its ASCII
            # code: passing "46" makes every unprintable byte render as '4'.
            command += " ."
        async with gdb.eval_lock:  # the address is an expression, too
            result = await gdb.send(command)
        payload = result.payload

        parsed_rows = []
        for row in _as_list(payload.get("memory")):
            if isinstance(row, dict):
                parsed_rows.append(
                    {
                        "addr": row.get("addr"),
                        "data": _as_list(row.get("data")),
                        "ascii": row.get("ascii"),
                    }
                )

        out: dict[str, Any] = {
            "address": payload.get("addr", address),
            "requested": {
                "expression": address,
                "count": count,
                "word_size": word_size,
                "format": "hexadecimal",
            },
            "total_bytes": payload.get("total-bytes"),
            "rows": parsed_rows,
            "dump": truncate(render_rows(parsed_rows), 8000),
        }
        for key, name in (("next-page", "next_page"), ("prev-page", "prev_page")):
            if payload.get(key):
                out[name] = payload[key]
        return out

    async def list_globals(
        self,
        *,
        session: str = "default",
        pattern: str | None = None,
        include_values: bool = False,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Enumerate global and file-static variables.

        `pattern` is a regular expression matched against the name; without one
        this can return thousands of symbols from linked libraries, so it is
        strongly recommended.
        """
        gdb = self.get(session)
        limit = bounded_int(limit, "max_results", 1, MAX_GLOBALS)
        command = "-symbol-info-variables"
        if pattern:
            command += f" --name {mi_quote(pattern, 'pattern')}"
        command += f" --max-results {limit}"

        try:
            result = await gdb.send(command, timeout=120)
        except GdbError:
            # -symbol-info-variables needs GDB >= 10.1; fall back to the CLI.
            text = await gdb.console(f"info variables {pattern or ''}".strip(), timeout=120)
            return {
                "source": "info variables (text; GDB < 10.1)",
                "pattern": pattern,
                "listing": truncate(text, 12000),
            }

        found: list[dict[str, Any]] = []
        symbols = result.payload.get("symbols", {})
        for group_key in ("debug", "nondebug"):
            for group in _as_list(symbols.get(group_key)):
                if not isinstance(group, dict):
                    continue
                filename = group.get("filename") or group.get("fullname")
                for symbol in _as_list(group.get("symbols")):
                    if not isinstance(symbol, dict):
                        continue
                    entry = {
                        "name": symbol.get("name"),
                        "type": symbol.get("type"),
                        "file": filename,
                    }
                    if symbol.get("line"):
                        entry["line"] = symbol["line"]
                    found.append(entry)

        truncated = len(found) > limit
        found = found[:limit]

        if include_values:
            for entry in found:
                name = entry.get("name")
                if not name:
                    continue
                try:
                    value = await self.evaluate(name, session=session)
                    entry["value"] = value["value"]
                except (GdbError, ValueError) as exc:
                    entry["value_error"] = str(exc)

        out: dict[str, Any] = {
            "pattern": pattern,
            "count": len(found),
            "globals": found,
        }
        if truncated:
            out["note"] = (
                f"Result capped at {limit}. Narrow it with a `pattern` regex."
            )
        if not found:
            out["note"] = (
                "No globals matched. Note that statics are scoped to their file "
                "-- read one with gdb_inspect(operation='eval', "
                "expression=\"'file.c'::name\")."
            )
        return out

    async def disassemble(
        self,
        *,
        session: str = "default",
        location: str | None = None,
        count: int = 20,
        with_source: bool = True,
    ) -> dict[str, Any]:
        gdb = self.get(session)
        count = bounded_int(count, "instruction_count", 1, MAX_INSTRUCTIONS)
        mode = 5 if with_source else 0
        # GDB requires an explicit location: the bare `-data-disassemble -- N`
        # form is rejected outright ("Usage: -f | -s/-e | -a"). `-a` covers the
        # function containing an address, which is what a caller means by
        # "disassemble here".
        target = location or "$pc"
        quoted = mi_quote(target, "location")
        try:
            result = await gdb.send(f"-data-disassemble -a {quoted} -- {mode}")
        except GdbError:
            # mode 5 (source + opcodes) needs GDB >= 7.11; retry plainly.
            result = await gdb.send(f"-data-disassemble -a {quoted} -- 0")

        # With source interleaving GDB returns groups of instructions keyed by
        # source line, not a flat list. Flatten it: otherwise the shape changes
        # with `with_source`, and `count` would limit source lines rather than
        # instructions.
        instructions: list[dict[str, Any]] = []
        for entry in _as_list(result.payload.get("asm_insns")):
            if not isinstance(entry, dict):
                continue
            nested = entry.get("line_asm_insn")
            if nested is None:
                instructions.append(entry)
                continue
            for insn in _as_list(nested):
                if not isinstance(insn, dict):
                    continue
                annotated = dict(insn)
                annotated["source_line"] = entry.get("line")
                annotated["source_file"] = entry.get("fullname") or entry.get("file")
                instructions.append(annotated)

        return {"location": target, "instructions": instructions[:count]}

    async def list_source(
        self,
        *,
        session: str = "default",
        location: str | None = None,
        lines: int = 20,
    ) -> dict[str, Any]:
        gdb = self.get(session)
        lines = bounded_int(lines, "lines", 1, MAX_SOURCE_LINES)
        if location:
            output = await gdb.console(f"list {single_line(location, 'location')}")
        else:
            frame = (await gdb.send("-stack-info-frame")).payload.get("frame", {})
            ctx = await asyncio.to_thread(
                source_context,
                frame.get("fullname"),
                frame.get("line"),
                before=lines // 2,
                after=lines // 2,
            )
            if ctx:
                return {"file": frame.get("fullname"), "source": ctx}
            output = await gdb.console("list")
        return {"source_text": truncate(output, 8000)}

    async def program_output(self, *, session: str = "default") -> dict[str, Any]:
        gdb = self.get(session)
        text = truncate(gdb.read_program_output(), 8000)
        out: dict[str, Any] = {"output": text}
        printed = truncate(gdb.read_dprintf_output(), 8000)
        if printed:
            out["dprintf_output"] = printed
        if not text and not printed:
            # Reads drain the buffer, and every stop folds pending output into
            # its own result. Empty means "nothing new", not "printed nothing".
            out["note"] = (
                "No output since it was last reported. Output is delivered "
                "once: anything the program printed earlier was included in "
                "the preceding run, step or continue result."
            )
        return out

    async def raw(
        self, command: str, *, session: str = "default", timeout: float = 60.0
    ) -> dict[str, Any]:
        """Escape hatch: run an arbitrary GDB CLI command."""
        gdb = self.get(session)
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        output = await gdb.console(command, timeout=timeout)
        return {"command": command, "output": truncate(output)}

    async def shutdown_all(self) -> None:
        for name in list(self.sessions):
            with contextlib.suppress(Exception):
                await self.stop(session=name, kill=False)
