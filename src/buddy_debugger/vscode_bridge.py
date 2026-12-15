"""Client for the VS Code Buddy Debugger Bridge extension.

Talks DAP to the debug session VS Code already owns.  This is the only way to
inspect a session started with F5: Linux allows one ptrace tracer per process,
so once cppdbg is attached, a second gdb cannot join it.

Transport is HTTP over a Unix domain socket (loopback TCP on Windows), with a
bearer token.  Stdlib only -- a small HTTP/1.1 client using
`Connection: close`, which keeps framing trivial and long polls honest.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import functools
import glob
import json
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import quote

from .guard import bounded_float, bounded_int, check_console_command, single_line
from .tools import (
    MAX_MEMORY_WORDS,
    MAX_TIMEOUT,
    MAX_TRIAGE_FRAMES,
    MAX_TRIAGE_THREADS,
    WORD_SIZES,
    build_word_rows,
    describe_fault,
    diff_locals,
    hex_bytes,
    parse_registers,
    require_writes,
    render_rows,
    source_context,
    truncate,
)

#: `info variables` lines look like: "42:\tstatic int g_count;"
_INFO_VARIABLE_RE = re.compile(r"^\s*(?:(\d+):\s*)?(.+?;)\s*$")
_DECL_NAME_RE = re.compile(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\])*\s*;")


def _parse_info_variables(text: str) -> list[dict[str, Any]]:
    """Pull names and declarations out of GDB's `info variables` output."""
    found: list[dict[str, Any]] = []
    current_file: str | None = None
    seen: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("File "):
            current_file = stripped[5:].rstrip(":")
            continue
        if stripped.startswith(("All variables", "Non-debugging symbols")):
            current_file = None
            continue
        match = _INFO_VARIABLE_RE.match(line)
        if not match:
            continue
        declaration = match.group(2)
        name_match = _DECL_NAME_RE.search(declaration)
        if not name_match:
            continue
        name = name_match.group(1)
        if name in seen:
            continue
        seen.add(name)
        entry: dict[str, Any] = {"name": name, "declaration": declaration}
        if current_file:
            entry["file"] = current_file
        if match.group(1):
            entry["line"] = int(match.group(1))
        found.append(entry)
    return found

BRIDGE_DIR = os.path.join(os.path.expanduser("~"), ".buddy-debugger", "bridges")

#: DAP request per step kind.
RESUME_COMMANDS = {
    "continue": "continue",
    "next": "next",
    "step": "stepIn",
    "stepIn": "stepIn",
    "stepOut": "stepOut",
    "finish": "stepOut",
    "pause": "pause",
}

STOP_EVENTS = ("stopped", "terminated", "exited")

#: How long to let trailing `output` events land after the program exits.
TRAILING_OUTPUT_GRACE = 0.35

#: Adapter types whose REPL understands GDB's `-exec` escape. Everything else
#: (cppvsdbg on Windows, debugpy, delve, ...) is DAP-only.
GDB_BACKED_TYPES = {"cppdbg"}

#: Optional DAP requests and the `initialize` capability that advertises each.
#: Sending one the adapter did not advertise is undefined behaviour: the .NET
#: adapters (cppdbg's OpenDebugAD7, vsdbg) answer with NotImplementedException
#: at best and can take the debug session down with them. Requests not listed
#: here are mandatory in DAP and always allowed.
OPTIONAL_REQUESTS = {
    "breakpointLocations": "supportsBreakpointLocationsRequest",
    "cancel": "supportsCancelRequest",
    "completions": "supportsCompletionsRequest",
    "configurationDone": "supportsConfigurationDoneRequest",
    "dataBreakpointInfo": "supportsDataBreakpoints",
    "disassemble": "supportsDisassembleRequest",
    "exceptionInfo": "supportsExceptionInfoRequest",
    "goto": "supportsGotoTargetsRequest",
    "gotoTargets": "supportsGotoTargetsRequest",
    "loadedSources": "supportsLoadedSourcesRequest",
    "modules": "supportsModulesRequest",
    "readMemory": "supportsReadMemoryRequest",
    "restart": "supportsRestartRequest",
    "restartFrame": "supportsRestartFrame",
    "reverseContinue": "supportsStepBack",
    "setDataBreakpoints": "supportsDataBreakpoints",
    "setExpression": "supportsSetExpression",
    "setFunctionBreakpoints": "supportsFunctionBreakpoints",
    "setInstructionBreakpoints": "supportsInstructionBreakpoints",
    "setVariable": "supportsSetVariable",
    "stepBack": "supportsStepBack",
    "stepInTargets": "supportsStepInTargetsRequest",
    "terminate": "supportsTerminateRequest",
    "terminateThreads": "supportsTerminateThreadsRequest",
    "writeMemory": "supportsWriteMemoryRequest",
}

#: How adapters word "I don't do that" -- .NET's NotImplementedException,
#: vscode-debugadapter's "unrecognized request", and friends.
_UNSUPPORTED_MARKERS = (
    "notimplemented",
    "not implemented",
    "not supported",
    "unsupported",
    "unrecognized request",
    "unknown request",
    "unknown command",
)

#: Raw gdb commands (and gdb's abbreviations) that vsc_exec does instead.
_RAW_RESUMES = {
    **dict.fromkeys(("continue", "c", "cont", "fg"), "continue"),
    **dict.fromkeys(("next", "n"), "next"),
    **dict.fromkeys(("step", "s"), "step"),
    **dict.fromkeys(("finish", "fin"), "finish"),
}

#: The newest thing the extension advertises; without it, it is out of date.
_CURRENT_FEATURE = "editorContext"

#: Largest HTTP answer the client will buffer from the bridge.
MAX_RESPONSE = 64 * 1024 * 1024

MAX_EXPAND_DEPTH = 5
MAX_CHILDREN = 1_000
MAX_FRAMES = 10_000
MAX_INSTRUCTIONS = 5_000


MAX_EDITOR_CONTEXT = 100
MAX_PROBLEMS = 200
#: Longest path to filter problems by; it travels in the request's URL, and
#: Node refuses request headers over 16 KiB (a character can take 12 bytes).
MAX_FILE_FILTER = 1_000

#: Problem severities, worst first.
SEVERITIES = ("error", "warning", "info", "hint")

#: Problem sources that analyse code as it is edited. What they report did not
#: necessarily break the build, so a failed launch lists compiler output first.
_EDITOR_ANALYSERS = {"C/C++", "clangd", "clang", "Pylance", "Pyright", "rust-analyzer"}

#: Most problems quoted with a failed launch.
_LAUNCH_PROBLEMS = 10


class BridgeError(RuntimeError):
    """The bridge refused a request, or is unreachable."""


class BridgeNotFound(BridgeError):
    """No live VS Code window is running the bridge extension."""


def _pid_alive_windows(pid: int) -> bool:
    """Liveness through the Win32 API.

    Deliberately *not* os.kill(pid, 0): on Windows CPython routes non-console
    signals to TerminateProcess, and whether signal 0 is special-cased has
    varied between versions. Since the PIDs here are VS Code windows, guessing
    wrong would kill the user's editor. OpenProcess is unambiguous everywhere.
    """
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    ERROR_ACCESS_DENIED = 5
    STILL_ACTIVE = 259

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        )
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            # Access denied means it exists but belongs to another user.
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError):
        # If we cannot tell, assume alive: a stale entry merely fails to
        # connect, whereas wrongly pruning a live one loses the session.
        return True


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid < 2**31:
        return False  # not a pid any OS hands out; os.kill would overflow
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def discover(workspace: str | None = None) -> dict[str, Any]:
    """Find a live bridge, preferring one whose workspace matches `workspace`."""
    candidates: list[dict[str, Any]] = []
    for path in glob.glob(os.path.join(BRIDGE_DIR, "*.json")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                info = json.load(fh)
        except (OSError, ValueError, RecursionError):
            continue  # unreadable, not JSON, or nested past the parser's depth
        if not _valid_descriptor(info):
            # Half-written, hand-edited or from an incompatible version: skip
            # it rather than let one bad file make every bridge unreachable.
            continue
        pid = int(info["pid"])
        if not _pid_alive(pid):
            # VS Code went away without cleaning up.
            with contextlib.suppress(OSError):
                os.unlink(path)
            continue
        info["_file"] = path
        candidates.append(info)

    if not candidates:
        raise BridgeNotFound(
            "No VS Code window is running the Buddy Debugger Bridge extension. "
            "Open the project in VS Code and check that the extension is "
            "installed and enabled (command: 'Buddy Debugger Bridge: Show Status')."
        )

    if workspace:
        target = os.path.abspath(workspace)
        for info in candidates:
            folders = [os.path.abspath(f) for f in _folders(info)]
            if any(target == f or target.startswith(f + os.sep) for f in folders):
                return info

    candidates.sort(key=_started_at, reverse=True)
    return candidates[0]


def _valid_descriptor(info: Any) -> bool:
    """A discovery file we can actually connect with."""
    if not isinstance(info, dict):
        return False
    pid = info.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, (int, str)):
        return False
    if isinstance(pid, str) and not pid.strip().isdigit():
        return False
    token = info.get("token")
    if not isinstance(token, str) or not token or any(c in token for c in "\r\n"):
        return False
    socket_path, port = info.get("socketPath"), info.get("port")
    if socket_path is not None and not isinstance(socket_path, str):
        return False
    if not socket_path:
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            return False
    host = info.get("host", "127.0.0.1")
    return isinstance(host, str) and bool(host)


def _folders(info: dict[str, Any]) -> list[str]:
    folders = info.get("workspaceFolders")
    if not isinstance(folders, list):
        return []
    return [f for f in folders if isinstance(f, str) and f]


def _started_at(info: dict[str, Any]) -> float:
    value = info.get("startedAt", 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _sessions_from(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Every session in a /status answer."""
    sessions = raw.get("sessions")
    return [s for s in (sessions if isinstance(sessions, list) else []) if isinstance(s, dict)]


def _by_id(sessions: list[dict[str, Any]], session_id: Any) -> dict[str, Any] | None:
    return next((s for s in sessions if s.get("id") == session_id), None)


def _find_session(sessions: list[dict[str, Any]], wanted: str) -> dict[str, Any]:
    """The one session `wanted` names: by id, then pid, then name."""
    text = wanted.strip()
    lowered = text.lower()
    for matches in (
        [s for s in sessions if s.get("id") == text],
        [s for s in sessions if s.get("pid") is not None and str(s["pid"]) == text],
        [s for s in sessions if s.get("name") == text],
        [s for s in sessions if lowered in str(s.get("name") or "").lower()],
    ):
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise BridgeError(
                f"{wanted!r} matches {len(matches)} debug sessions; pass an id: "
                + _list_sessions(matches)
            )
    raise BridgeError(
        f"no debug session matches {wanted!r}. Running: "
        + (_list_sessions(sessions) or "none")
    )


def _list_sessions(sessions: list[dict[str, Any]]) -> str:
    return "; ".join(
        f"{s.get('name')} (id {s.get('id')}"
        + (f", pid {s['pid']}" if s.get("pid") is not None else "")
        + (", stopped)" if s.get("stopped") else ", running)")
        for s in sessions
    )


def _brief(session: dict[str, Any]) -> dict[str, Any]:
    return {"id": session.get("id"), "name": session.get("name")}


@dataclass
class _Call:
    """What one tool call has settled on, shared by everything it does.

    VS Code moves its selection to whichever process stopped last, so a call
    that looked the selection up again at each step could start on one process
    and finish on another.
    """

    #: The session this call works on, once looked up.
    session_id: str | None = None
    #: That session's {id, name} if others are live too, to label the result.
    label: dict[str, Any] | None = None
    #: Other sessions seen stopping while this call waited, by id.
    others: dict[str, dict[str, Any]] = field(default_factory=dict)


_CALL: ContextVar[_Call | None] = ContextVar("buddy_debugger_vsc_call", default=None)


def _one_session(
    method: Callable[..., Awaitable[dict[str, Any]]],
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Keep a tool call on one debug session, and say which if several are live."""

    @functools.wraps(method)
    async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if _CALL.get() is not None:  # called by another tool method
            return await method(*args, **kwargs)
        call = _Call()
        token = _CALL.set(call)
        try:
            result = await method(*args, **kwargs)
        finally:
            _CALL.reset(token)
        if call.label is not None:
            result.setdefault("session", call.label)
        if call.others:
            result["other_sessions_stopped"] = list(call.others.values())
        return result

    return wrapper


def _seq_of(value: Any, default: int = 0) -> int:
    """An event sequence number from the bridge, tolerating junk."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value == value and abs(value) != float("inf"):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return default


class BridgeClient:
    """Minimal async HTTP client for one bridge endpoint."""

    def __init__(self, info: dict[str, Any]) -> None:
        self.info = info
        self.token = info["token"]
        self.socket_path = info.get("socketPath")
        self.host = info.get("host", "127.0.0.1")
        self.port = info.get("port")
        self.workspace_folders = _folders(info)

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self.socket_path:
            if not hasattr(asyncio, "open_unix_connection"):
                raise BridgeError("Unix sockets are unavailable on this platform")
            return await asyncio.open_unix_connection(self.socket_path)
        return await asyncio.open_connection(self.host, self.port)

    async def call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(
                self._call(method, path, body), timeout=timeout
            )
        except asyncio.TimeoutError as exc:
            raise BridgeError(f"bridge did not answer {path} within {timeout}s") from exc
        except (ConnectionError, FileNotFoundError, OSError) as exc:
            raise BridgeError(
                f"cannot reach the VS Code bridge ({exc}). Is that window still open?"
            ) from exc

    async def _call(
        self, method: str, path: str, body: dict[str, Any] | None
    ) -> dict[str, Any]:
        reader, writer = await self._open()
        try:
            payload = b"" if body is None else json.dumps(body).encode("utf-8")
            lines = [
                f"{method} {path} HTTP/1.1",
                "Host: localhost",
                f"Authorization: Bearer {self.token}",
                "Connection: close",
                "Accept: application/json",
            ]
            if body is not None:
                lines.append("Content-Type: application/json")
                lines.append(f"Content-Length: {len(payload)}")
            head = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
            writer.write(head + payload)
            await writer.drain()

            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await reader.read(1 << 16)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_RESPONSE:
                    raise BridgeError(
                        f"bridge answer exceeded {MAX_RESPONSE // (1024 * 1024)} MiB; "
                        "ask for less (a smaller count or depth)."
                    )
                chunks.append(chunk)
            raw = b"".join(chunks)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

        head_sep = raw.find(b"\r\n\r\n")
        if head_sep < 0:
            raise BridgeError("malformed response from bridge")
        header_text = raw[:head_sep].decode("utf-8", "replace")
        content = raw[head_sep + 4 :]

        status_line = header_text.splitlines()[0] if header_text else ""
        parts = status_line.split(" ", 2)
        status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

        try:
            parsed = json.loads(content.decode("utf-8", "replace") or "{}")
        except ValueError as exc:
            raise BridgeError(f"bridge returned non-JSON ({status})") from exc

        if status == 401:
            raise BridgeError("bridge rejected the token; restart VS Code's bridge")
        if not isinstance(parsed, dict):
            raise BridgeError(f"bridge returned a non-object answer (HTTP {status})")
        if status >= 400 or not parsed.get("ok", False):
            raise BridgeError(str(parsed.get("error") or f"bridge error (HTTP {status})"))
        return parsed

    # -- convenience --------------------------------------------------------

    async def status(self) -> dict[str, Any]:
        return await self.call("GET", "/status")

    async def dap(
        self,
        command: str,
        args: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 30.0,
    ) -> Any:
        payload: dict[str, Any] = {"command": command, "args": args or {}}
        if session_id:
            payload["sessionId"] = session_id
        payload["timeoutMs"] = int(timeout * 1000)
        result = await self.call("POST", "/request", payload, timeout=timeout + 5)
        return result.get("body")

    async def events(self, since: int, wait: float) -> dict[str, Any]:
        # Rounded up: a sub-second remainder truncated to wait=0 would turn the
        # caller's poll loop into a busy loop against the bridge.
        wait_s = max(0, min(60, int(wait + 0.999)))
        return await self.call(
            "GET",
            f"/events?since={int(since)}&wait={wait_s}",
            timeout=wait_s + 15,
        )


#: Why a failed build can come with no errors to show.
_NO_MATCHER = (
    "VS Code lists no errors for it. Its output is only parsed if the task in "
    "tasks.json has a problemMatcher (for example \"$gcc\"); otherwise see the "
    "Terminal panel."
)


def _task_text(task: dict[str, Any]) -> str:
    return f"{task.get('name')} (exit code {task.get('exitCode')})"


def _problem_text(problem: dict[str, Any]) -> str:
    source = f" [{problem['source']}]" if problem.get("source") else ""
    return (
        f"{problem.get('file')}:{problem.get('line')}:{problem.get('column')}: "
        f"{problem.get('severity')}: {problem.get('message')}{source}"
    )


class VSCodeDebugger:
    """Tool surface over the debug sessions of a VS Code window.

    Calls act on one session at a time: the one picked with select() (or
    started alongside others by launch()), else whichever VS Code has selected.
    """

    def __init__(
        self, workspace: str | None = None, *, hex_output: bool = True
    ) -> None:
        self.workspace = workspace
        #: Match the gdb_* backend's `set output-radix 16`, so the same
        #: variable does not read 0x11 through one backend and 17 through the
        #: other. This is the user's own session, so it also changes what the
        #: Variables pane and hover tooltips show -- hence the opt-out.
        self.hex_output = hex_output
        self._hex_configured: set[str] = set()
        self._client: BridgeClient | None = None
        #: The session select() picked; None follows VS Code's own selection.
        self._bound: dict[str, Any] | None = None
        # Locals snapshot from the previous stop, keyed by (session id, frame
        # name) so a scope change or a different session starts fresh. The
        # DAP-side twin of the gdb_* backend's locals diffing.
        self._locals_baseline: dict[str, Any] | None = None
        self._locals_baseline_key: tuple[Any, Any] | None = None

    def client(self, *, refresh: bool = False) -> BridgeClient:
        if self._client is None or refresh:
            self._client = BridgeClient(discover(self.workspace))
        return self._client

    async def _dap(self, command: str, args: dict[str, Any] | None = None, **kw) -> Any:
        if command in OPTIONAL_REQUESTS:
            await self._require_capability(command)
        if "session_id" not in kw:
            kw["session_id"] = await self._target_id()
        try:
            return await self.client().dap(command, args, **kw)
        except BridgeError as exc:
            if any(marker in str(exc).lower() for marker in _UNSUPPORTED_MARKERS):
                raise BridgeError(
                    f"the debug adapter does not implement the {command!r} "
                    f"request ({exc}). Nothing was changed; the debug session "
                    "is still usable for other operations."
                ) from exc
            # A debug adapter that is shutting down rejects in-flight requests
            # with a bare "Canceled", which tells the caller nothing. This is
            # the common case of inspecting state after the program exited.
            lowered = str(exc).lower()
            if "cancel" not in lowered and "no debugger" not in lowered:
                raise
            with contextlib.suppress(BridgeError):
                if await self._active_session() is None:
                    raise BridgeError(
                        f"the debug session ended before {command!r} could run, "
                        "so there is no state left to inspect. Check "
                        "vsc_session(operation='status'), or start a new session "
                        "with vsc_session(operation='launch')."
                    ) from exc
            raise BridgeError(
                f"the debug adapter canceled {command!r} -- the session is "
                "shutting down. Check vsc_session(operation='status')."
            ) from exc

    async def _require_capability(self, command: str) -> None:
        """Refuse an optional request the adapter never advertised.

        Unknown capabilities (an older bridge, or a session that started
        before the bridge saw its `initialize`) let the request through; the
        unsupported-request handling in _dap still catches a refusal.
        """
        session = await self._active_session()
        capabilities = (session or {}).get("capabilities")
        if not isinstance(capabilities, dict):
            return
        flag = OPTIONAL_REQUESTS[command]
        if capabilities.get(flag):
            return
        kind = (session or {}).get("type") or "this"
        raise BridgeError(
            f"the {kind!r} debug adapter does not support the {command!r} "
            f"request (it did not advertise {flag}), so it was not sent. "
            "The debug session is unaffected."
        )

    # -- session ------------------------------------------------------------

    def _target(self, raw: dict[str, Any]) -> dict[str, Any] | None:
        """The session this call acts on, out of a /status answer."""
        sessions = _sessions_from(raw)
        call = _CALL.get()
        if call is not None and call.session_id is not None:
            return _by_id(sessions, call.session_id)
        if self._bound is not None:
            target = _by_id(sessions, self._bound["id"])
            if target is None:
                ended, self._bound = self._bound, None
                if sessions:
                    # Say so instead of quietly moving on to another process.
                    raise BridgeError(
                        f"the selected debug session {ended['name']!r} has ended. "
                        f"Still live: {_list_sessions(sessions)}. Pick one with "
                        "vsc_session(operation='select', session=...); without "
                        "that, calls now follow VS Code's own selection."
                    )
        else:
            target = _by_id(sessions, raw.get("activeSessionId"))
            if target is None and len(sessions) == 1:
                target = sessions[0]
        if target is not None and call is not None:
            self._settle(target, several=len(sessions) > 1)
        return target

    @staticmethod
    def _settle(session: dict[str, Any], *, several: bool) -> None:
        """Fix the current tool call to `session`."""
        call = _CALL.get()
        if call is not None:
            call.session_id = session.get("id")
            call.label = _brief(session) if several else None

    async def _target_id(self) -> str | None:
        call = _CALL.get()
        if call is not None and call.session_id is not None:
            return call.session_id
        return (await self._active_session() or {}).get("id")

    @_one_session
    async def select(self, session: str | None = None) -> dict[str, Any]:
        """Point later calls at one debug session, or back at VS Code's selection."""
        if session is not None and (not isinstance(session, str) or not session.strip()):
            raise ValueError("session must be a session id, pid or name")
        if session is None:
            self._bound = None
        else:
            raw = await self.client(refresh=True).status()
            self._bound = _brief(_find_session(_sessions_from(raw), session))
        return await self.status()

    def _session_list(self, raw: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for s in _sessions_from(raw):
            entry: dict[str, Any] = {
                "id": s.get("id"),
                "name": s.get("name"),
                "type": s.get("type"),
                "state": "stopped" if s.get("stopped") else "running",
            }
            if s.get("stopped"):
                entry["reason"] = (s.get("lastStop") or {}).get("reason")
            for key in ("program", "pid", "parentId"):
                if s.get(key) is not None:
                    entry[key] = s[key]
            if s.get("id") == raw.get("activeSessionId"):
                entry["selected_in_vscode"] = True
            if self._bound is not None and s.get("id") == self._bound["id"]:
                entry["selected_by_agent"] = True
            out.append(entry)
        return out

    @_one_session
    async def status(self, *, with_frame: bool = True) -> dict[str, Any]:
        raw = await self.client(refresh=True).status()
        note = None
        try:
            active = self._target(raw)
        except BridgeError as exc:  # the selected session ended; show what is left
            note = str(exc)
            active = self._target(raw)
        out: dict[str, Any] = {
            "bridge": "connected",
            "extension_version": raw.get("version", "older than 0.2.0"),
            "workspace_folders": raw.get("workspaceFolders", []),
            "last_seq": raw.get("lastSeq"),
            "session_count": len(_sessions_from(raw)),
        }
        if _CURRENT_FEATURE not in (raw.get("features") or ()):
            out["warning"] = (
                "The VS Code extension in this window is older than this server, so "
                "known bugs (such as VS Code showing a running program as paused) may "
                "remain. Re-run the installer, then reload the VS Code window."
            )
        if note:
            out["note"] = note
        if out["session_count"] > 1:
            out["sessions"] = self._session_list(raw)
        if active is None and out["session_count"]:
            out["state"] = "no debug session selected"
            out["hint"] = "Pick one with vsc_session(operation='select', session=<id>)."
            return out
        if active is None:
            out["state"] = "no active debug session"
            out["hint"] = (
                "Start one with F5, or call vsc_session(operation='launch') "
                "with a launch.json configuration name "
                "(vsc_session(operation='configs') lists them)."
            )
            return out

        out["session"] = {
            "id": active.get("id"),
            "name": active.get("name"),
            "type": active.get("type"),
        }
        if not active.get("stopped"):
            out["state"] = "running"
            out["hint"] = (
                "Call vsc_exec(operation='pause') to halt it, or "
                "vsc_exec(operation='wait_stop')."
            )
            return out

        out["state"] = "stopped"
        last_stop = active.get("lastStop") or {}
        out["reason"] = last_stop.get("reason")
        for key in ("description", "text"):
            if last_stop.get(key):
                out[key] = last_stop[key]
        thread_id = last_stop.get("threadId") or active.get("threadId")
        if with_frame and thread_id is not None:
            out.update(await self._frame_summary(thread_id))
        return out

    async def configs(self) -> dict[str, Any]:
        return await self.client(refresh=True).call("GET", "/configs")

    @_one_session
    async def launch(
        self,
        name: str | None = None,
        *,
        folder: str | None = None,
        config: dict[str, Any] | None = None,
        wait_for_stop: bool = True,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Start a launch.json configuration -- the same path as pressing F5,
        including its preLaunchTask and envFile."""
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        if name is not None and not isinstance(name, str):
            raise ValueError(f"name must be a string, got {type(name).__name__}")
        if config is not None and not isinstance(config, dict):
            raise ValueError(f"config must be an object, got {type(config).__name__}")
        if folder is not None and not isinstance(folder, str):
            raise ValueError(f"folder must be a string, got {type(folder).__name__}")
        client = self.client(refresh=True)
        raw = await client.status()
        before = _seq_of(raw.get("lastSeq", 0))
        running = {s.get("id") for s in _sessions_from(raw)}
        body: dict[str, Any] = {}
        if name:
            body["name"] = name
        if config:
            body["config"] = config
        if folder:
            body["folder"] = folder
        # VS Code's own start (preLaunchTask build included) gets the budget,
        # but never less than a short floor: timeout=0 means "don't wait for
        # a stop", not "fail the launch instantly".
        try:
            result = await client.call("POST", "/launch", body, timeout=max(timeout, 30.0))
        except BridgeError as exc:
            why = await self._why_launch_failed(before)
            if not why:
                raise
            raise BridgeError(f"{exc}\n{why}") from exc

        out: dict[str, Any] = {
            "started": True,
            "session": result.get("session"),
        }
        failed = result.get("failedTasks")
        if isinstance(failed, list) and failed:
            out["build"] = {
                "warning": (
                    "A build task failed, but VS Code started the program anyway: "
                    "it may be an older build that lacks the latest changes."
                ),
                "failed_tasks": [_task_text(t) for t in failed if isinstance(t, dict)],
                "problems": self._error_lines(await self._errors()),
            }
        started = result.get("session")
        started = started if isinstance(started, dict) and started.get("id") else None
        # VS Code does not reliably select a new session while another one is
        # stopped, so with others around the new one is selected here.
        several = bool(running) or self._bound is not None
        if started is not None:
            self._settle(started, several=False)
            if several:
                self._bound = _brief(started)
        if not wait_for_stop:
            return out
        # Any session this launch started: a compound configuration has several.
        event, _seq = await self._await_stop(before, timeout, ignore=running)
        stopped_id = (event or {}).get("sessionId")
        if stopped_id and started is not None and stopped_id != started["id"]:
            sibling = _by_id(_sessions_from(await client.status()), stopped_id)
            if sibling is not None:
                out["session"] = sibling
                self._settle(sibling, several=False)
                self._bound = _brief(sibling)
        if event is not None and event.get("type") == "stopped":
            with contextlib.suppress(BridgeError):
                await self._ensure_hex_output()
        out["stop"] = await self._describe_event(event)
        return out

    async def _errors(self) -> dict[str, Any]:
        """The bridge's errors and tasks; empty from an extension without them."""
        try:
            return await self.client().call("GET", "/problems?severity=error")
        except BridgeError:
            return {}

    @staticmethod
    def _error_lines(raw: dict[str, Any], *, compiler_only: bool = False) -> list[str]:
        """The first few errors as text, the compiler's own before the editor's."""
        problems = [p for p in raw.get("problems") or [] if isinstance(p, dict)]
        problems.sort(key=lambda p: p.get("source") in _EDITOR_ANALYSERS)
        if compiler_only:
            problems = [p for p in problems if p.get("source") not in _EDITOR_ANALYSERS]
        lines = [_problem_text(p) for p in problems[:_LAUNCH_PROBLEMS]]
        if len(problems) > len(lines):
            lines.append(
                f"... {len(problems) - len(lines)} more: vsc_inspect(operation='problems')"
            )
        return lines

    async def _why_launch_failed(self, since: int) -> str:
        """The failed tasks and compiler errors behind a refused launch, if any."""
        raw = await self._errors()
        failed = [
            _task_text(t)
            for t in raw.get("tasks") or []
            if isinstance(t, dict) and _seq_of(t.get("startedAt")) > since and t.get("exitCode")
        ]
        # With no failed task, the editor's own findings say nothing about why.
        problems = self._error_lines(raw, compiler_only=not failed)
        parts = []
        if failed:
            parts.append("Failed tasks: " + "; ".join(failed))
        if problems:
            parts.append("Problems VS Code lists:\n  " + "\n  ".join(problems))
        elif failed:
            parts.append(_NO_MATCHER)
        return "\n".join(parts)

    @_one_session
    async def terminate(self) -> dict[str, Any]:
        raw = await self.client().status()
        target = self._target(raw)
        body = {} if target is None else {"sessionId": target["id"]}
        result = await self.client().call("POST", "/stop", body)
        if target is not None and self._bound is not None and self._bound["id"] == target["id"]:
            self._bound = None
        return result

    # -- editor ---------------------------------------------------------------

    async def _editor_side(self, path: str) -> dict[str, Any]:
        """GET a route that older extensions don't have."""
        try:
            return await self.client(refresh=True).call("GET", path)
        except BridgeError as exc:
            if "unknown route" not in str(exc):
                raise
            raise BridgeError(
                "The VS Code extension in this window is too old for this operation. "
                "Re-run the installer, then reload the VS Code window."
            ) from exc

    async def editor(self, *, context_lines: int = 10) -> dict[str, Any]:
        """What the user is looking at. Needs no debug session."""
        context_lines = bounded_int(context_lines, "context_lines", 0, MAX_EDITOR_CONTEXT)
        raw = await self._editor_side(f"/editor?context={context_lines}")
        current = raw.get("editor")
        out: dict[str, Any] = dict(current) if isinstance(current, dict) else {}
        if not out:
            out["note"] = "No file is open in an editor in this window."
        selection = out.get("selection")
        if isinstance(selection, dict):
            out["selection"] = {
                "start_line": selection.get("startLine"),
                "end_line": selection.get("endLine"),
                "text": selection.get("text"),
            }
        out["open_files"] = raw.get("openFiles", [])
        return out

    async def problems(
        self,
        *,
        min_severity: str = "error",
        file: str | None = None,
        max_problems: int = 20,
    ) -> dict[str, Any]:
        """The Problems panel, and how recent tasks ended. Needs no debug session."""
        if min_severity not in SEVERITIES:
            raise ValueError(f"min_severity must be one of {', '.join(SEVERITIES)}")
        if file is not None and (not isinstance(file, str) or not file.strip()):
            raise ValueError("file must be a non-empty string")
        if file is not None and len(file) > MAX_FILE_FILTER:
            raise ValueError(f"file must be at most {MAX_FILE_FILTER} characters")
        max_problems = bounded_int(max_problems, "max_problems", 1, MAX_PROBLEMS)
        path = f"/problems?severity={min_severity}"
        if file:
            path += f"&file={quote(single_line(file, 'file'), safe='')}"
        raw = await self._editor_side(path)
        listed = [p for p in raw.get("problems") or [] if isinstance(p, dict)]
        tasks = [t for t in raw.get("tasks") or [] if isinstance(t, dict)]
        out: dict[str, Any] = {
            "counts": raw.get("counts", {}),
            "problems": listed[:max_problems],
            "recent_tasks": [
                {"name": t.get("name"), "exit_code": t.get("exitCode")} for t in tasks[-5:]
            ],
        }
        omitted = _seq_of(raw.get("matching"), len(listed)) - len(out["problems"])
        if omitted > 0:
            out["omitted"] = omitted
        if not listed and not file and tasks and tasks[-1].get("exitCode"):
            out["note"] = f"The last task, {_task_text(tasks[-1])}, failed. {_NO_MATCHER}"
        return out

    # -- execution ----------------------------------------------------------

    @_one_session
    async def resume(
        self,
        kind: str = "continue",
        *,
        thread_id: int | None = None,
        timeout: float = 30.0,
        wait_for_stop: bool = True,
    ) -> dict[str, Any]:
        if kind not in RESUME_COMMANDS:
            raise ValueError(
                f"unknown kind {kind!r}; use one of: {', '.join(sorted(RESUME_COMMANDS))}"
            )
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        if thread_id is not None:
            thread_id = bounded_int(thread_id, "thread_id", 0, 2**31 - 1)
        client = self.client()
        raw = await client.status()
        before = _seq_of(raw.get("lastSeq", 0))
        active = self._target(raw)
        command = RESUME_COMMANDS[kind]
        if command == "pause":
            if self._known_stopped(raw, active):
                # DAP pause on a halted program does nothing, and waiting for
                # a `stopped` event that never comes would sit out the timeout.
                out = await self.status()
                out["note"] = "The program was already stopped; nothing was paused."
                return out
        if thread_id is None:
            thread_id = await self._current_thread_id()
        await self._dap(command, {"threadId": thread_id})
        if not wait_for_stop and command != "pause":
            return {
                "state": "running",
                "note": (
                    "Resumed without waiting. Call vsc_exec(operation='wait_stop') "
                    "to wait for the next stop, or vsc_exec(operation='pause') to halt it."
                ),
            }
        event, _seq = await self._await_stop(before, timeout, only=(active or {}).get("id"))
        return await self._describe_event(event, running_hint=True)

    @staticmethod
    def _known_stopped(raw: dict[str, Any], session: dict[str, Any] | None) -> bool:
        """Whether the bridge is sure `session` is halted.

        Only a bridge that tracks resumes keeps `stopped` accurate; an older
        one leaves it true after any continue it did not see.
        """
        features = raw.get("features")
        tracks_resumes = isinstance(features, list) and "resumeTracking" in features
        return tracks_resumes and session is not None and bool(session.get("stopped"))

    @_one_session
    async def wait_stop(self, *, timeout: float = 60.0) -> dict[str, Any]:
        timeout = bounded_float(timeout, "timeout", 0, MAX_TIMEOUT)
        client = self.client()
        raw = await client.status()
        before = _seq_of(raw.get("lastSeq", 0))
        target = self._target(raw)
        if self._known_stopped(raw, target):
            # It stopped earlier, e.g. while the agent was on another process;
            # no further stop can come until it is resumed.
            out = await self.status()
            out["note"] = "The program was already stopped."
            return out
        event, _seq = await self._await_stop(before, timeout, only=(target or {}).get("id"))
        return await self._describe_event(event, running_hint=True)

    async def _await_stop(
        self,
        since: int,
        timeout: float,
        *,
        only: str | None = None,
        ignore: set[Any] | frozenset[Any] = frozenset(),
    ) -> tuple[dict[str, Any] | None, int]:
        """Poll the event stream until the program actually stops.

        DAP `continue` returns immediately; the `stopped` event arrives later.
        Returning on the request's own response would hand back a stale view.

        Events of sessions other than `only`, or in `ignore`, do not end the
        wait; those sessions' stops are noted on the call instead.
        """
        call = _CALL.get()
        others = call.others if call is not None else {}
        deadline = time.monotonic() + timeout
        cursor = since
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, cursor
            batch = await self.client().events(cursor, min(remaining, 20))
            events = batch.get("events")
            for event in events if isinstance(events, list) else []:
                if not isinstance(event, dict):
                    continue
                cursor = max(cursor, _seq_of(event.get("seq"), cursor))
                origin = event.get("sessionId")
                if origin is not None and ((only and origin != only) or origin in ignore):
                    if event.get("type") == "stopped":
                        others[origin] = {
                            "id": origin,
                            "name": event.get("sessionName"),
                            "reason": event.get("reason"),
                        }
                    elif event.get("type") in ("continued", *STOP_EVENTS):
                        others.pop(origin, None)
                    continue
                if event.get("type") in STOP_EVENTS:
                    return event, cursor
            cursor = max(cursor, _seq_of(batch.get("lastSeq"), cursor))

    async def _fold_in_output(self, out: dict[str, Any]) -> None:
        """Attach pending program output; never let it cost us the report."""
        with contextlib.suppress(BridgeError):
            output = await self.program_output()
            if output.get("output"):
                out["program_output"] = output["output"]

    async def _describe_event(
        self, event: dict[str, Any] | None, *, running_hint: bool = False
    ) -> dict[str, Any]:
        if event is None:
            out: dict[str, Any] = {"state": "running"}
            if running_hint:
                out["note"] = (
                    "The program did not stop within the timeout. It is still "
                    "running -- call vsc_exec(operation='pause') to halt it, or "
                    "vsc_exec(operation='wait_stop') with a longer timeout."
                )
            return out

        kind = event.get("type")
        if kind in ("exited", "terminated"):
            self._locals_baseline = None
            self._locals_baseline_key = None
            out = {"state": kind}
            if kind == "exited":
                out["exit_code"] = event.get("exitCode")
            else:
                out["note"] = "The debug session ended."
            # The adapter emits trailing `output` events just after the exit
            # event, so draining immediately loses the program's last words --
            # exactly what you want when it died.
            await asyncio.sleep(TRAILING_OUTPUT_GRACE)
            await self._fold_in_output(out)
            return out

        out = {"state": "stopped", "reason": event.get("reason")}
        for key in ("description", "text", "hitBreakpointIds"):
            if event.get(key):
                out[key] = event[key]
        thread_id = event.get("threadId")
        if thread_id is not None:
            out["thread_id"] = thread_id
            out.update(await self._frame_summary(thread_id))
            frame = out.get("frame") or {}
            diff = await self._diff_locals(frame.get("id"), frame.get("name"))
            if diff:
                out.update(diff)
        await self._fold_in_output(out)
        return out

    async def _diff_locals(
        self, frame_id: int | None, scope_key: Any
    ) -> dict[str, Any] | None:
        """Report only the Locals-scope variables that changed since the
        previous stop -- the DAP-side twin of the gdb_* backend's diffing.

        Best-effort: any DAP failure here (no `scopes` support, no Locals
        scope, an adapter that rejects the request) must not cost the caller
        the rest of the stop report, so failures return None rather than
        raise.
        """
        if frame_id is None:
            return None
        try:
            scopes_result = await self._dap("scopes", {"frameId": frame_id})
            locals_scope = next(
                (
                    s
                    for s in (scopes_result or {}).get("scopes", [])
                    if not s.get("expensive")
                    and (s.get("name") or "").lower() == "locals"
                ),
                None,
            )
            if locals_scope is None:
                return None
            variables = await self._variables(
                locals_scope.get("variablesReference", 0), depth=0, max_children=200
            )
            session = await self._active_session()
        except BridgeError:
            return None

        current = {v["name"]: v.get("value") for v in variables if v.get("name")}
        key = ((session or {}).get("id"), scope_key)
        baseline, same_scope = self._locals_baseline, self._locals_baseline_key == key
        self._locals_baseline, self._locals_baseline_key = current, key

        if baseline is None or not same_scope:
            return {"variables": variables}

        return diff_locals(baseline, current)

    # -- inspection ---------------------------------------------------------

    async def _current_thread_id(self) -> int:
        active = await self._active_session()
        if active:
            last_stop = active.get("lastStop") or {}
            for value in (last_stop.get("threadId"), active.get("threadId")):
                if isinstance(value, int):
                    return value
        threads = await self._dap("threads")
        listing = (threads or {}).get("threads") or []
        if not listing:
            raise BridgeError("no threads reported by the debug adapter")
        return listing[0]["id"]

    async def _frame_summary(self, thread_id: int) -> dict[str, Any]:
        """Top frame plus source context -- the 'where am I' answer."""
        try:
            trace = await self._dap(
                "stackTrace", {"threadId": thread_id, "startFrame": 0, "levels": 1}
            )
        except BridgeError:
            return {}
        frames = (trace or {}).get("stackFrames") or []
        if not frames:
            return {}
        top = frames[0]
        source = (top.get("source") or {}).get("path")
        out: dict[str, Any] = {
            "frame": {
                "id": top.get("id"),
                "name": top.get("name"),
                "file": source,
                "line": top.get("line"),
            }
        }
        ctx = await asyncio.to_thread(source_context, source, top.get("line"))
        if ctx:
            out["source"] = ctx
        return out

    @_one_session
    async def threads(self) -> dict[str, Any]:
        result = await self._dap("threads")
        return {"threads": (result or {}).get("threads", [])}

    @_one_session
    async def backtrace(
        self, *, thread_id: int | None = None, limit: int = 30
    ) -> dict[str, Any]:
        limit = bounded_int(limit, "limit", 1, MAX_FRAMES)
        if thread_id is None:
            thread_id = await self._current_thread_id()
        else:
            thread_id = bounded_int(thread_id, "thread_id", 0, 2**31 - 1)
        result = await self._dap(
            "stackTrace",
            {"threadId": thread_id, "startFrame": 0, "levels": limit},
        )
        frames = []
        for frame in (result or {}).get("stackFrames", []):
            frames.append(
                {
                    "id": frame.get("id"),
                    "name": frame.get("name"),
                    "file": (frame.get("source") or {}).get("path"),
                    "line": frame.get("line"),
                    "column": frame.get("column"),
                    "pc": frame.get("instructionPointerReference"),
                }
            )
        return {
            "thread_id": thread_id,
            "frames": frames,
            "total_frames": (result or {}).get("totalFrames", len(frames)),
        }

    @_one_session
    async def frame(
        self, frame_id: int, *, expand_depth: int = 1, max_children: int = 60
    ) -> dict[str, Any]:
        """Scopes and variables for a frame, with children expanded one level."""
        frame_id = bounded_int(frame_id, "frame_id", 0, 2**53)
        expand_depth = bounded_int(expand_depth, "expand_depth", 0, MAX_EXPAND_DEPTH)
        max_children = bounded_int(max_children, "max_children", 1, MAX_CHILDREN)
        await self._ensure_hex_output()
        scopes_result = await self._dap("scopes", {"frameId": frame_id})
        out: dict[str, Any] = {"frame_id": frame_id, "scopes": []}
        for scope in (scopes_result or {}).get("scopes", []):
            if scope.get("expensive"):
                out["scopes"].append(
                    {"name": scope.get("name"), "skipped": "marked expensive"}
                )
                continue
            variables = await self._variables(
                scope.get("variablesReference", 0),
                depth=expand_depth,
                max_children=max_children,
            )
            out["scopes"].append({"name": scope.get("name"), "variables": variables})
        return out

    async def _variables(
        self, reference: int, *, depth: int, max_children: int
    ) -> list[dict[str, Any]]:
        if not reference or depth < 0:
            return []
        result = await self._dap("variables", {"variablesReference": reference})
        out: list[dict[str, Any]] = []
        for var in (result or {}).get("variables", [])[:max_children]:
            entry: dict[str, Any] = {
                "name": var.get("name"),
                "value": truncate(str(var.get("value", "")), 2000),
            }
            if var.get("type"):
                entry["type"] = var["type"]
            child_ref = var.get("variablesReference") or 0
            if child_ref and depth > 0:
                children = await self._variables(
                    child_ref, depth=depth - 1, max_children=max_children
                )
                if children:
                    entry["children"] = children
            elif child_ref:
                entry["expandable"] = True
                if var.get("evaluateName"):
                    entry["expand_with"] = var["evaluateName"]
            out.append(entry)
        return out

    @_one_session
    async def evaluate(
        self,
        expression: str,
        *,
        frame_id: int | None = None,
        context: str = "watch",
    ) -> dict[str, Any]:
        if not isinstance(expression, str) or not expression.strip():
            raise ValueError("expression must be a non-empty string")
        if context not in ("watch", "repl", "hover", "clipboard", "variables"):
            raise ValueError(
                f"context must be one of watch, repl, hover, clipboard, variables; got {context!r}"
            )
        if context == "repl" and expression.lstrip().startswith("-exec"):
            # The REPL hands -exec straight to gdb; same block-command hazard.
            check_console_command(expression.lstrip()[len("-exec"):].strip(), "expression")
        if frame_id is not None:
            frame_id = bounded_int(frame_id, "frame_id", 0, 2**53)
        await self._ensure_hex_output()
        if frame_id is None:
            frame_id = await self._top_frame_id()
        args: dict[str, Any] = {"expression": expression, "context": context}
        if frame_id is not None:
            args["frameId"] = frame_id
        result = await self._dap("evaluate", args)
        out: dict[str, Any] = {
            "expression": expression,
            "value": truncate(str((result or {}).get("result", "")), 8000),
            "type": (result or {}).get("type"),
        }
        # cppdbg renders an aggregate as a bare summary -- a char[32] evaluates
        # to "[32]" -- and puts the contents in children. Without expanding,
        # asking for an array or struct returns nothing usable.
        reference = (result or {}).get("variablesReference") or 0
        if reference:
            children = await self._variables(reference, depth=0, max_children=64)
            if children:
                out["children"] = children
        return out

    @_one_session
    async def triage(self, *, frames: int = 5, max_threads: int = 20) -> dict[str, Any]:
        """Why and where the session stopped, in one answer; see Debugger.triage()."""
        frames = bounded_int(frames, "frames", 0, MAX_TRIAGE_FRAMES)
        max_threads = bounded_int(max_threads, "max_threads", 0, MAX_TRIAGE_THREADS)
        out = await self.status()
        if out.get("state") != "stopped":
            raise BridgeError(
                f"nothing to triage: {out.get('state')}. "
                + str(out.get("hint") or "The program must be stopped.")
            )
        for key in ("bridge", "extension_version", "workspace_folders", "last_seq", "session_count"):
            out.pop(key, None)
        session = await self._active_session() or {}
        unavailable: dict[str, str] = {}

        if (session.get("capabilities") or {}).get("supportsExceptionInfoRequest"):
            # Adapters refuse this for a stop that is not an exception.
            with contextlib.suppress(BridgeError):
                info = await self._dap("exceptionInfo", {"threadId": await self._current_thread_id()})
                if info:
                    out["exception"] = info

        trace = await self.backtrace(limit=30)
        out["backtrace"] = trace["frames"]
        out["total_frames"] = trace["total_frames"]
        wanted = [f for f in trace["frames"] if f.get("file")][:frames]
        for frame in wanted:
            try:
                scopes = (await self.frame(frame["id"]))["scopes"]
            except BridgeError as exc:
                unavailable.setdefault("locals", str(exc))
                break
            frame["variables"] = [
                v
                for scope in scopes
                if (scope.get("name") or "").lower() not in ("registers", "globals")
                for v in scope.get("variables", [])
            ]
        if wanted and not out.get("source"):
            # The top frame is in a library; show the user's own code instead.
            ctx = await asyncio.to_thread(source_context, wanted[0]["file"], wanted[0]["line"])
            if ctx:
                out["source"] = ctx

        if session.get("type") in GDB_BACKED_TYPES:
            await self._triage_gdb(out, unavailable)

        try:
            threads = (await self.threads())["threads"]
            others = [t for t in threads if t.get("id") != trace["thread_id"]]
            listed = []
            for thread in others[:max_threads]:
                entry = {"id": thread.get("id"), "name": thread.get("name")}
                with contextlib.suppress(BridgeError):
                    top = (await self.backtrace(thread_id=thread["id"], limit=1))["frames"]
                    if top:
                        entry.update(func=top[0]["name"], file=top[0]["file"], line=top[0]["line"])
                listed.append(entry)
            out["thread_count"] = len(threads)
            if listed:
                out["other_threads"] = listed
        except BridgeError as exc:
            unavailable["threads"] = str(exc)
        if unavailable:
            out["unavailable"] = unavailable
        return out

    async def _triage_gdb(self, out: dict[str, Any], unavailable: dict[str, str]) -> None:
        """The parts of triage only gdb itself can answer."""

        async def number(expression: str) -> int | None:
            shown = (await self.exec_gdb(f"p/x {expression}"))["output"]
            found = re.search(r"=\s*(0x[0-9a-fA-F]+)", shown)
            return int(found.group(1), 16) if found else None

        with contextlib.suppress(BridgeError):  # no siginfo on this target
            fault = describe_fault(
                await number("$_siginfo.si_signo"),
                await number("$_siginfo.si_code"),
                await number("$_siginfo._sifields._sigfault.si_addr"),
            )
            if fault:
                out["fault"] = fault
        try:
            registers = parse_registers((await self.exec_gdb("info registers general"))["output"])
            if registers:
                out["registers"] = registers
            else:
                unavailable["registers"] = "gdb returned none"
        except BridgeError as exc:
            unavailable["registers"] = str(exc)

    async def _active_session(self) -> dict[str, Any] | None:
        """The session this call acts on; see _target()."""
        return self._target(await self.client().status())

    async def _require_gdb_backend(self, tool: str) -> None:
        """Fail clearly when the adapter has no GDB underneath.

        On Windows, a C/C++ launch config commonly uses `cppvsdbg` (the Visual
        Studio debugger), which has no `-exec` escape at all. Without this the
        user just gets a confusing empty result.
        """
        session = await self._active_session()
        kind = (session or {}).get("type")
        if kind is None or kind in GDB_BACKED_TYPES:
            return
        detail = (
            "the Visual Studio debugger, which has no GDB underneath"
            if kind == "cppvsdbg"
            else f"a '{kind}' adapter"
        )
        raise BridgeError(
            f"{tool} needs a GDB-backed debug session, but this one is {detail}. "
            "vsc_inspect's eval / frame / backtrace operations are plain DAP "
            "and work with any adapter. For GDB features on Windows, set the "
            "launch.json type to 'cppdbg' with a MinGW or WSL gdb."
        )

    async def _ensure_hex_output(self) -> None:
        """Put a GDB-backed session into hex, once, before reading values.

        Applied lazily rather than on connect because scenario one is the user
        pressing F5 themselves -- there is no launch call to hook.
        """
        if not self.hex_output:
            return
        session = await self._active_session()
        if session is None:
            return
        session_id = session.get("id")
        if not session_id or session_id in self._hex_configured:
            return
        # Record first: a non-GDB adapter can never be configured, and a
        # failure should not be retried on every single evaluation.
        self._hex_configured.add(session_id)
        if session.get("type") not in GDB_BACKED_TYPES:
            return
        with contextlib.suppress(BridgeError):
            await self.exec_gdb(
                "set output-radix 16", tool_name="vsc_inspect(operation='eval')"
            )

    @_one_session
    async def exec_gdb(
        self, command: str, *, tool_name: str = "vsc_inspect(operation='raw')"
    ) -> dict[str, Any]:
        """Run a raw GDB command through cppdbg's `-exec` REPL escape."""
        # This is the user's own F5 session: a command that opens a block
        # (python, define, commands, ...) would leave cppdbg's gdb waiting for
        # an `end` that never arrives, wedging the session they are using --
        # and unlike gdb_inspect(operation='raw') there is no MI channel to
        # send that `end` on.
        check_console_command(command)
        instead = _RAW_RESUMES.get(command.strip())
        if instead:
            raise ValueError(
                f"use vsc_exec(operation={instead!r}) instead of raw {command.strip()!r}: "
                "resumed behind VS Code's back, its UI would keep showing the program paused."
            )
        await self._require_gdb_backend(tool_name)
        frame_id = await self._top_frame_id()
        args: dict[str, Any] = {
            "expression": f"-exec {command}",
            "context": "repl",
        }
        if frame_id is not None:
            args["frameId"] = frame_id
        result = await self._dap("evaluate", args, timeout=60)
        text = str((result or {}).get("result", "") or "")
        # cppdbg often streams -exec output to the Debug Console rather than
        # returning it, so fold in anything that showed up there.
        return {"command": command, "output": truncate(text, 12000)}

    async def _top_frame_id(self) -> int | None:
        try:
            thread_id = await self._current_thread_id()
            trace = await self._dap(
                "stackTrace", {"threadId": thread_id, "startFrame": 0, "levels": 1}
            )
        except BridgeError:
            return None
        frames = (trace or {}).get("stackFrames") or []
        return frames[0].get("id") if frames else None

    async def set_breakpoints(
        self, breakpoints: list[dict[str, Any]], *, action: str = "add"
    ) -> dict[str, Any]:
        return await self.client().call(
            "POST", "/breakpoints", {"action": action, "breakpoints": breakpoints}
        )

    async def list_breakpoints(self) -> dict[str, Any]:
        return await self.client().call("GET", "/breakpoints")

    @_one_session
    async def program_output(self) -> dict[str, Any]:
        call = _CALL.get()
        session_id = call.session_id if call is not None else None
        if session_id is None and self._bound is not None:
            # Not looked up first: output outlives the session that wrote it.
            session_id = self._bound["id"]
        if session_id is None:
            session_id = await self._target_id()
        path = "/output" + (f"?sessionId={quote(session_id, safe='')}" if session_id else "")
        result = await self.client().call("GET", path)
        text = truncate(result.get("output", ""), 8000)
        out: dict[str, Any] = {"output": text}
        if not text:
            # Reads drain the buffer, and every stop report folds pending
            # output into itself. Empty here means "nothing new", which is not
            # the same as "the program printed nothing".
            out["note"] = (
                "No output since it was last reported. Output is delivered "
                "once: anything the program printed earlier was included in "
                "the preceding stop or step result."
            )
        return out

    @_one_session
    async def disassemble(
        self, memory_reference: str, *, count: int = 20, offset: int = 0
    ) -> dict[str, Any]:
        memory_reference = single_line(memory_reference, "address")
        count = bounded_int(count, "instruction_count", 1, MAX_INSTRUCTIONS)
        offset = bounded_int(offset, "offset", -MAX_INSTRUCTIONS, MAX_INSTRUCTIONS)
        result = await self._dap(
            "disassemble",
            {
                "memoryReference": memory_reference,
                "instructionCount": count,
                "instructionOffset": offset,
                "resolveSymbols": True,
            },
        )
        return {"instructions": (result or {}).get("instructions", [])}

    async def _resolve_address(self, expression: str) -> str:
        """Turn an expression into a memoryReference DAP will accept.

        DAP wants an opaque memory reference, but an agent naturally reaches for
        `&buf` or `packet->payload`, so evaluate anything that is not already
        a bare address.
        """
        text = single_line(expression, "address").strip()
        if not text:
            raise ValueError("address must not be empty")
        if text.startswith("0x") or text.isdigit():
            return text
        frame_id = await self._top_frame_id()
        args: dict[str, Any] = {"expression": text, "context": "watch"}
        if frame_id is not None:
            args["frameId"] = frame_id
        result = await self._dap("evaluate", args)
        reference = (result or {}).get("memoryReference")
        if reference:
            return str(reference)
        # cppdbg often returns pointers as "0x55… <symbol>"; take the address.
        value = str((result or {}).get("result", "")).strip()
        token = value.split()[0] if value else ""
        if token.startswith("0x"):
            return token
        raise BridgeError(
            f"could not resolve {expression!r} to an address (evaluated to "
            f"{value!r}). Pass a hex address, or an expression like '&buf'."
        )

    @_one_session
    async def read_memory(
        self,
        memory_reference: str,
        *,
        count: int = 16,
        offset: int = 0,
        word_size: int = 8,
        per_row: int | None = None,
    ) -> dict[str, Any]:
        """Dump a range of memory in hex, rendered as a hex + ASCII dump
        rather than the raw base64 DAP actually carries."""
        if word_size not in WORD_SIZES:
            raise ValueError(
                f"word_size must be one of {WORD_SIZES} "
                "(4 = word, 8 = giant word, as in GDB's x/ sizes)"
            )
        count = bounded_int(count, "count", 1, MAX_MEMORY_WORDS)
        offset = bounded_int(offset, "offset", -(2**31), 2**31 - 1)
        if per_row is not None:
            per_row = bounded_int(per_row, "per_row", 1, 64)
        # Before resolving the address: that evaluates an expression, and an
        # adapter without readMemory should be refused without side effects.
        await self._require_capability("readMemory")
        reference = await self._resolve_address(memory_reference)
        byte_count = count * word_size
        result = await self._dap(
            "readMemory",
            {
                "memoryReference": reference,
                "count": byte_count,
                "offset": offset,
            },
        )
        encoded = (result or {}).get("data") or ""
        address = (result or {}).get("address") or reference
        try:
            data = base64.b64decode(encoded)
        except (ValueError, binascii.Error) as exc:
            raise BridgeError(f"bridge returned undecodable memory: {exc}") from exc

        try:
            base = int(str(address), 16)
        except ValueError:
            base = 0

        rows = build_word_rows(data, base, word_size, per_row)
        return {
            "expression": memory_reference,
            "address": address,
            "word_size": word_size,
            "bytes_read": len(data),
            "unreadable_bytes": (result or {}).get("unreadableBytes"),
            "rows": rows,
            "dump": truncate(render_rows(rows), 8000),
        }

    @_one_session
    async def write_memory(
        self, memory_reference: str, data: str, *, allow_writes: bool = False
    ) -> dict[str, Any]:
        """Write raw bytes through DAP writeMemory."""
        require_writes(allow_writes, "write_memory")
        raw = hex_bytes(data)
        # Before resolving the address: that evaluates an expression, and an
        # adapter without writeMemory should be refused without side effects.
        await self._require_capability("writeMemory")
        reference = await self._resolve_address(memory_reference)
        result = await self._dap(
            "writeMemory",
            {
                "memoryReference": reference,
                "offset": 0,
                "data": base64.b64encode(raw).decode("ascii"),
                "allowPartial": False,
            },
        )
        written = (result or {}).get("bytesWritten")
        return {
            "address": reference,
            "bytes_written": len(raw) if written is None else written,
        }

    @_one_session
    async def set_variable(
        self,
        expression: str,
        value: str,
        *,
        allow_writes: bool = False,
        frame_id: int | None = None,
    ) -> dict[str, Any]:
        """Assign `value` to `expression` in the stopped frame.

        DAP setExpression where the adapter offers it; on cppdbg, which does
        not, gdb's own `set var` through the -exec escape.
        """
        require_writes(allow_writes, "set_var")
        for text, field in ((expression, "expression"), (value, "value")):
            if not single_line(text, field).strip():
                raise ValueError(f"{field} must be a non-empty expression")
        if frame_id is not None:
            frame_id = bounded_int(frame_id, "frame_id", 0, 2**53)
        session = await self._active_session()
        capabilities = (session or {}).get("capabilities")
        if isinstance(capabilities, dict) and capabilities.get("supportsSetExpression"):
            if frame_id is None:
                frame_id = await self._top_frame_id()
            args: dict[str, Any] = {"expression": expression, "value": value}
            if frame_id is not None:
                args["frameId"] = frame_id
            result = await self._dap("setExpression", args)
            return {
                "expression": expression,
                "value": truncate(str((result or {}).get("value", "")), 8000),
            }
        if (session or {}).get("type") in GDB_BACKED_TYPES:
            await self.exec_gdb(
                f"set var ({expression}) = ({value})",
                tool_name="vsc_inspect(operation='set_var')",
            )
            after = await self.evaluate(expression)
            return {"expression": expression, "value": after["value"]}
        kind = (session or {}).get("type") or "this"
        raise BridgeError(
            f"the {kind!r} debug adapter supports neither setExpression nor a "
            "GDB console, so set_var cannot assign here."
        )

    @_one_session
    async def list_globals(
        self, *, pattern: str | None = None, include_values: bool = False
    ) -> dict[str, Any]:
        """Enumerate globals via GDB's own symbol table, through `-exec`.

        DAP has no request for this -- cppdbg exposes only Locals and Registers
        scopes -- so it goes through the raw GDB escape.
        """
        if pattern is not None:
            pattern = single_line(pattern, "pattern")
        listing = await self.exec_gdb(
            f"info variables {pattern or ''}".strip(),
            tool_name="vsc_inspect(operation='globals')",
        )
        text = listing.get("output", "")
        names = _parse_info_variables(text)
        # `info variables` matches anywhere in the name, so a search for "g_"
        # also returns glibc's "__evoke_link_warning_sigreturn". Those carry
        # source files too, so "has debug info" does not separate them -- but a
        # name that *starts* with the pattern is almost always what was meant.
        if pattern:
            try:
                prefix = re.compile(pattern.lstrip("^"))
            except re.error:
                prefix = None
            if prefix is not None:
                names.sort(  # stable, so ties keep GDB's ordering
                    key=lambda entry: 0
                    if prefix.match(entry.get("name", ""))
                    else 1
                )

        out: dict[str, Any] = {
            "pattern": pattern,
            "count": len(names),
            "globals": names,
            "listing": truncate(text, 8000),
        }
        if pattern and len(names) > 25:
            out["note"] = (
                f"{len(names)} matches: `info variables` takes an *unanchored* "
                f"regex, so {pattern!r} also matches mid-name (e.g. 'g_' hits "
                "'__evoke_link_warning_sigreturn' inside glibc). Anchor it "
                f"-- '^{pattern.lstrip('^')}' -- to see only your own globals."
            )
        if include_values:
            for entry in names[:100]:
                try:
                    value = await self.evaluate(entry["name"])
                    entry["value"] = value["value"]
                except BridgeError as exc:
                    entry["value_error"] = str(exc)
        if not names and not text.strip():
            out["note"] = (
                "No output. cppdbg routes some -exec output to the Debug "
                "Console; check it there, or use gdb_inspect(operation='globals') "
                "against a core dump."
            )
        return out
