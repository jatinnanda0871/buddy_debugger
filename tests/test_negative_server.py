"""Negative tests at the MCP boundary: whatever a call does, the server lives.

Two families:

* An exception matrix. Every exception class a handler could plausibly raise
  -- including BaseException subclasses like a stray CancelledError,
  GeneratorExit and SystemExit, which the SDK does not catch and which used to
  end the whole MCP session -- must come back as an isError result for that
  one call, with the server still answering the next one.

* A schema-driven fuzz. For every tool, every operation and every field that
  operation declares, a set of wrong-typed and out-of-range values is sent
  through the real MCP client/server pair. Each call must finish within a
  deadline (no hang), fail -- if it fails -- through an explicit check rather
  than the catch-all, and leave the server and its gdb session usable.

The gdb side runs against tests/fake_gdb.py and the VS Code side against
tests/fake_bridge.py, so this runs anywhere, with no gdb or VS Code.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
from contextlib import asynccontextmanager
from typing import Any

import anyio
import pytest
import pytest_asyncio
from mcp.shared.memory import create_connected_server_and_client_session

import buddy_debugger.tools as tools_module
from buddy_debugger import server as server_module
from buddy_debugger import vscode_bridge
from buddy_debugger.server import build_server
from buddy_debugger.session import GdbError, GdbStartupError
from buddy_debugger.tools import Debugger
from buddy_debugger.vscode_bridge import BridgeError, BridgeNotFound, VSCodeDebugger
from fake_bridge import FakeBridge
from fake_session import FakeGdbSession

pytestmark = pytest.mark.asyncio(loop_scope="module")

#: Longest any single fuzzed call may take. Every value is bad, so the honest
#: answer is an immediate error; this only has to catch a hang.
DEADLINE = 20.0

FUZZ_SESSION = "fuzz"


# -- one backend for the whole module ------------------------------------------------


class Backend:
    def __init__(self) -> None:
        self.dbg: Debugger | None = None
        self.vsc: VSCodeDebugger | None = None
        self.bridge: FakeBridge | None = None


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def backend(tmp_path_factory):
    patch = pytest.MonkeyPatch()
    patch.delenv(server_module.ENV_TOOLS, raising=False)
    patch.setattr(tools_module, "GdbSession", FakeGdbSession)
    bridge_dir = tmp_path_factory.mktemp("bridges")
    patch.setattr(vscode_bridge, "BRIDGE_DIR", str(bridge_dir))

    bridge = FakeBridge()
    await bridge.start()
    (bridge_dir / "fake.json").write_text(json.dumps(bridge.discovery_info()))
    bridge.add_session(capabilities=None)
    bridge.set_stopped(thread_id=1)

    def resumed(args):
        # DAP resume returns at once; the stop arrives as an event.
        bridge.set_stopped(thread_id=1)
        return {}

    bridge.dap_responses.update(
        {
            "threads": {"threads": [{"id": 1, "name": "main"}]},
            "stackTrace": {"stackFrames": [{"id": 7, "name": "main", "line": 3}]},
            "scopes": {"scopes": [{"name": "Locals", "variablesReference": 5}]},
            "variables": {"variables": [{"name": "x", "value": "1"}]},
            "evaluate": {"result": "0x1000", "variablesReference": 0},
            "disassemble": {"instructions": []},
            "readMemory": {"address": "0x1000", "data": ""},
            **{c: resumed for c in ("continue", "next", "stepIn", "stepOut", "pause")},
        }
    )

    state = Backend()
    state.dbg = Debugger(gdb_path="gdb")
    state.vsc = VSCodeDebugger(hex_output=False)
    state.bridge = bridge
    await state.dbg.start(binary=__file__)
    try:
        yield state
    finally:
        await state.dbg.shutdown_all()
        await bridge.stop()
        patch.undo()


@asynccontextmanager
async def client_for(backend: Backend):
    server = build_server(backend.dbg, backend.vsc)
    async with create_connected_server_and_client_session(server) as client:
        yield client


def error_text(result) -> str:
    return result.content[0].text if result.content else ""


async def assert_server_and_session_alive(client, backend: Backend) -> None:
    result = await client.call_tool("gdb_session", {"operation": "status"})
    assert not result.isError, error_text(result)
    assert backend.dbg.sessions["default"].alive
    assert len((await client.list_tools()).tools) == 8


# -- the exception matrix -------------------------------------------------------------


class UnprintableError(Exception):
    def __str__(self) -> str:
        raise RuntimeError("cannot render this message")


def _exceptions() -> dict[str, BaseException]:
    found: dict[str, BaseException] = {
        "ValueError": ValueError("bad value"),
        "TypeError": TypeError("bad type"),
        "KeyError": KeyError("missing"),
        "IndexError": IndexError("out of range"),
        "AttributeError": AttributeError("no such attribute"),
        "RuntimeError": RuntimeError("runtime"),
        "NotImplementedError": NotImplementedError("this request is not implemented"),
        "NotImplementedError bare": NotImplementedError(),
        "RecursionError": RecursionError("too deep"),
        "OSError": OSError(5, "I/O error"),
        "ConnectionResetError": ConnectionResetError("reset"),
        "BrokenPipeError": BrokenPipeError("pipe"),
        "FileNotFoundError": FileNotFoundError("nope"),
        "PermissionError": PermissionError("denied"),
        "TimeoutError": TimeoutError("slow"),
        "asyncio.TimeoutError": asyncio.TimeoutError(),
        "UnicodeDecodeError": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        "ZeroDivisionError": ZeroDivisionError("division by zero"),
        "AssertionError": AssertionError("assert"),
        "OverflowError": OverflowError("overflow"),
        "MemoryError": MemoryError(),
        "JSONDecodeError": json.JSONDecodeError("Expecting value", "x", 0),
        "StopAsyncIteration": StopAsyncIteration(),
        "LookupError": LookupError("lookup"),
        "UnprintableError": UnprintableError(),
        "huge message": RuntimeError("x" * 5_000_000),
        "GdbError": GdbError("gdb said no", "-cmd"),
        "GdbStartupError": GdbStartupError("gdb went away"),
        "BridgeError": BridgeError("bridge said no"),
        "BridgeNotFound": BridgeNotFound("no bridge"),
        "anyio.ClosedResourceError": anyio.ClosedResourceError(),
        "anyio.BrokenResourceError": anyio.BrokenResourceError(),
        "anyio.EndOfStream": anyio.EndOfStream(),
        # BaseException, not Exception: these escape the SDK's handler.
        "stray CancelledError": asyncio.CancelledError(),
        "GeneratorExit": GeneratorExit(),
        "SystemExit": SystemExit(1),
        "SystemExit 0": SystemExit(0),
    }
    if sys.version_info >= (3, 11):
        found["ExceptionGroup"] = ExceptionGroup("several", [ValueError("a"), KeyError("b")])
        found["BaseExceptionGroup of cancellations"] = BaseExceptionGroup(
            "cancelled", [asyncio.CancelledError()]
        )
        found["BaseExceptionGroup mixed"] = BaseExceptionGroup(
            "mixed", [SystemExit(2), ValueError("v")]
        )
    return found


EXCEPTIONS = _exceptions()

#: (tool, operation, attribute patched on the backend to raise)
RAISE_POINTS = [
    ("gdb_session", "status", "dbg", "status"),
    ("gdb_inspect", "backtrace", "dbg", "backtrace"),
    ("vsc_session", "status", "vsc", "status"),
    ("vsc_inspect", "disassemble", "vsc", "disassemble"),
]


@pytest.mark.skipif(
    sys.version_info < (3, 11),
    reason="Python 3.10 cannot tell a stray CancelledError from a real one",
)
@pytest.mark.parametrize("point", RAISE_POINTS, ids=lambda p: f"{p[0]}.{p[1]}")
@pytest.mark.parametrize("label", list(EXCEPTIONS))
async def test_any_exception_from_a_handler_fails_only_that_call(backend, label, point):
    tool, operation, owner, attribute = point
    exc = EXCEPTIONS[label]
    target = getattr(backend, owner)

    async def raiser(*args: Any, **kwargs: Any):
        raise exc

    original = getattr(target, attribute)
    setattr(target, attribute, raiser)
    try:
        async with client_for(backend) as client:
            arguments = {"operation": operation}
            if operation == "disassemble":
                arguments["address"] = "0x1000"
            with anyio.fail_after(DEADLINE):
                result = await client.call_tool(tool, arguments)
            assert result.isError
            text = error_text(result)
            assert len(text) < 20_000, "an error message must not be megabytes"
            setattr(target, attribute, original)
            # The very next call on the same connection works.
            with anyio.fail_after(DEADLINE):
                after = await client.call_tool("gdb_session", {"operation": "status"})
            assert not after.isError, error_text(after)
    finally:
        setattr(target, attribute, original)


async def test_not_implemented_error_message_says_so(backend):
    async def raiser(*args: Any, **kwargs: Any):
        raise NotImplementedError("Request 'gotoTargets' is not implemented")

    original = backend.dbg.status
    backend.dbg.status = raiser
    try:
        async with client_for(backend) as client:
            result = await client.call_tool("gdb_session", {"operation": "status"})
        payload = json.loads(error_text(result))
        assert payload["type"] == "NotImplementedError"
        assert "not implemented" in payload["error"]
        assert "still running" in payload["hint"]
    finally:
        backend.dbg.status = original


# -- the reported issue, end to end ----------------------------------------------------


async def test_unsupported_dap_request_end_to_end_keeps_the_session(backend):
    """The original report: an unimplemented request ended the session."""
    bridge = backend.bridge
    session = bridge.sessions[0]
    session["capabilities"] = {"supportsReadMemoryRequest": True}
    try:
        async with client_for(backend) as client:
            result = await client.call_tool(
                "vsc_inspect", {"operation": "disassemble", "address": "0x1000"}
            )
            assert result.isError
            assert "does not support the 'disassemble' request" in error_text(result)
            # Neither the MCP session nor the debug session is gone.
            status = await client.call_tool("vsc_session", {"operation": "status"})
            assert not status.isError
            assert json.loads(error_text(status))["state"] == "stopped"
            threads = await client.call_tool("vsc_inspect", {"operation": "threads"})
            assert not threads.isError
    finally:
        session["capabilities"] = None


async def test_adapter_not_implemented_exception_end_to_end(backend):
    bridge = backend.bridge
    from fake_bridge import AdapterError

    original = bridge.dap_responses["stackTrace"]
    bridge.dap_responses["stackTrace"] = AdapterError(
        "System.NotImplementedException: The method or operation is not implemented."
    )
    try:
        async with client_for(backend) as client:
            result = await client.call_tool("vsc_inspect", {"operation": "backtrace"})
            assert result.isError
            assert "does not implement the 'stackTrace' request" in error_text(result)
            bridge.dap_responses["stackTrace"] = original
            again = await client.call_tool("vsc_inspect", {"operation": "backtrace"})
            assert not again.isError, error_text(again)
    finally:
        bridge.dap_responses["stackTrace"] = original


# -- protocol-level shapes -------------------------------------------------------------

BAD_TOOL_NAMES = ["", "nope", "gdb_", "GDB_SESSION", "gdb_session ", "vsc", "x" * 10_000, "gdb_session\n"]


@pytest.mark.parametrize("name", BAD_TOOL_NAMES, ids=lambda n: repr(n[:20]))
async def test_unknown_tool_names_are_refused_by_name(backend, name):
    async with client_for(backend) as client:
        with anyio.fail_after(DEADLINE):
            result = await client.call_tool(name, {"operation": "status"})
        assert result.isError
        assert "Unknown tool" in error_text(result)
        await assert_server_and_session_alive(client, backend)


async def test_tool_hidden_by_tool_selection_is_unknown(backend, monkeypatch):
    monkeypatch.setenv(server_module.ENV_TOOLS, "vscode")
    async with client_for(backend) as client:
        result = await client.call_tool("gdb_session", {"operation": "status"})
        assert result.isError and "Unknown tool" in error_text(result)


TOOLS = ["gdb_session", "gdb_exec", "gdb_breakpoint", "gdb_inspect",
         "vsc_session", "vsc_exec", "vsc_breakpoint", "vsc_inspect"]
BAD_OPERATIONS = ["", "bogus", "STATUS", " status", "status ", 1, True, [], {}, "x" * 10_000]


@pytest.mark.parametrize("operation", BAD_OPERATIONS, ids=lambda o: repr(o)[:20])
@pytest.mark.parametrize("tool", TOOLS)
async def test_bad_operation_values_are_refused(backend, tool, operation):
    async with client_for(backend) as client:
        with anyio.fail_after(DEADLINE):
            result = await client.call_tool(tool, {"operation": operation})
        assert result.isError
        assert_explicit(error_text(result))
        await assert_server_and_session_alive(client, backend)


@pytest.mark.parametrize("tool", TOOLS)
async def test_missing_operation_is_refused(backend, tool):
    async with client_for(backend) as client:
        result = await client.call_tool(tool, {})
        assert result.isError
        assert "operation" in error_text(result)


@pytest.mark.parametrize("tool", TOOLS)
async def test_null_arguments_are_refused(backend, tool):
    async with client_for(backend) as client:
        result = await client.call_tool(tool, None)
        assert result.isError
        await assert_server_and_session_alive(client, backend)


# -- the schema-driven fuzz -------------------------------------------------------------

BAD_BY_TYPE: dict[str, list[Any]] = {
    "string": [
        123, 1.5, True, [], {}, ["x"],
        "", "   ", "a\nb", "a\rb", "\x00", "a\x1bb", " ",
        "x" * 100_000, '"', "\\", '\\"', "end", "python", "commands 1", "define f",
        "-gdb-exit", "λ😀‮", "$(touch /tmp/pwned)",
    ],
    "integer": ["1", 1.5, True, False, [], {}, -1, -(2**63), 2**63, 2**200, math.inf, math.nan],
    "number": ["30", True, [], {}, -1, -1e308, 1e308, 10**9, math.inf, -math.inf, math.nan],
    "boolean": ["true", "false", 1, 0, [], {}, "yes"],
    "array": ["a", 1, {}, True, [1], [None], [{}], [["x"]], ["a\nb"], [""] * 2_000],
}
BAD_ENUM = ["bogus", "", 1, True, [], "WRITE"]

#: Extra arguments per operation so a call that slips through validation
#: cannot legitimately wait a long time (e.g. a launch waiting for a stop).
BASE_ARGS = {
    ("vsc_session", "launch"): {"wait_for_stop": False, "timeout": 1},
    ("vsc_exec", "wait_stop"): {"timeout": 0.2},
    ("gdb_exec", "run"): {"timeout": 5},
}

#: Operations that would replace the shared gdb session if they succeeded.
OWN_SESSION = {("gdb_session", "start"), ("gdb_session", "attach"), ("gdb_session", "load_core")}

#: Fields whose "bad" values are acceptable for that particular field.
SKIP = {
    # Any session name is valid if it is a sane string; covered separately.
    "session",
}


def _ops_table() -> dict[str, dict[str, dict[str, Any]]]:
    return {
        "gdb_session": server_module.GDB_SESSION_OPS,
        "gdb_exec": server_module.GDB_EXEC_OPS,
        "gdb_breakpoint": server_module.GDB_BREAKPOINT_OPS,
        "gdb_inspect": server_module.GDB_INSPECT_OPS,
        "vsc_session": server_module.VSC_SESSION_OPS,
        "vsc_exec": server_module.VSC_EXEC_OPS,
        "vsc_breakpoint": server_module.VSC_BREAKPOINT_OPS,
        "vsc_inspect": server_module.VSC_INSPECT_OPS,
    }


def _required_defaults(spec: dict[str, Any]) -> dict[str, Any]:
    """Plausible values for an operation's other required fields."""
    filler = {
        "string": "main", "integer": 1, "number": 1, "boolean": False,
        "array": [], "object": {},
    }
    out = {}
    for field in spec.get("required", []):
        prop = spec["properties"].get(field, {})
        out[field] = prop.get("enum", [None])[0] or filler.get(prop.get("type"), "main")
    return out


def _fuzz_cases() -> list[tuple[str, str, str, Any]]:
    cases = []
    for tool, ops in _ops_table().items():
        for operation, spec in ops.items():
            for field, prop in spec.get("properties", {}).items():
                if field in SKIP:
                    continue
                values = BAD_ENUM if "enum" in prop else BAD_BY_TYPE.get(prop.get("type"), [])
                for value in values:
                    cases.append((tool, operation, field, value))
    return cases


FUZZ = _fuzz_cases()


def _case_id(case) -> str:
    tool, operation, field, value = case
    text = repr(value)
    return f"{tool}.{operation}.{field}={text[:24]}"


def assert_explicit(text: str) -> None:
    """An error from an explicit check -- not the catch-all, not a traceback."""
    assert "Traceback" not in text, text[:500]
    try:
        payload = json.loads(text)
    except ValueError:
        # mcp>=1.11 validates against the schema itself; its message is text.
        assert text.startswith("Input validation error"), text[:500]
        return
    assert "failed unexpectedly" not in payload.get("error", ""), payload
    assert len(text) < 20_000


@pytest.mark.parametrize("case", FUZZ, ids=[_case_id(c) for c in FUZZ])
async def test_fuzzed_argument_is_handled_gracefully(backend, case):
    tool, operation, field, value = case
    spec = _ops_table()[tool][operation]
    arguments = {"operation": operation, **_required_defaults(spec)}
    arguments.update(BASE_ARGS.get((tool, operation), {}))
    arguments[field] = value
    if (tool, operation) in OWN_SESSION:
        arguments["session"] = FUZZ_SESSION

    async with client_for(backend) as client:
        try:
            with anyio.fail_after(DEADLINE):
                result = await client.call_tool(tool, arguments)
        finally:
            if FUZZ_SESSION in backend.dbg.sessions:
                await backend.dbg.stop(session=FUZZ_SESSION, kill=True)
        if result.isError:
            assert_explicit(error_text(result))
        else:
            json.loads(error_text(result))  # a success is well-formed JSON
        await assert_server_and_session_alive(client, backend)


def test_the_fuzz_covers_every_tool_and_many_fields():
    """Guard the generator itself: an empty table would pass vacuously."""
    assert {c[0] for c in FUZZ} == set(TOOLS)
    assert len({(c[0], c[1], c[2]) for c in FUZZ}) >= 80
    assert len(FUZZ) >= 800


BAD_SESSIONS = ["", "   ", "a\nb", "\x00", "x" * 129, 5, True, [], {}]


@pytest.mark.parametrize("name", BAD_SESSIONS, ids=lambda n: repr(n)[:20])
@pytest.mark.parametrize("tool", ["gdb_session", "gdb_inspect"])
async def test_bad_session_names_are_refused(backend, tool, name):
    operation = "status" if tool == "gdb_session" else "threads"
    async with client_for(backend) as client:
        result = await client.call_tool(tool, {"operation": operation, "session": name})
        assert result.isError
        assert_explicit(error_text(result))
        await assert_server_and_session_alive(client, backend)


async def test_null_optional_field_means_omitted(backend):
    """Many clients spell 'not given' as null.

    mcp>=1.11 validates against the schema before calling the tool, so there
    a null is the SDK's own (graceful) validation error. Where the SDK does
    not validate (mcp 1.10, the production pin), the server treats it as
    omitted.
    """
    async with client_for(backend) as client:
        result = await client.call_tool(
            "gdb_inspect", {"operation": "backtrace", "limit": None, "thread_id": None}
        )
        if result.isError:
            assert error_text(result).startswith("Input validation error"), error_text(result)
        await assert_server_and_session_alive(client, backend)


async def test_many_bad_calls_in_parallel_leave_everything_working(backend):
    async with client_for(backend) as client:
        calls = [
            client.call_tool(tool, {"operation": operation, field: value})
            for tool, operation, field, value in FUZZ[:: max(1, len(FUZZ) // 150)]
            if (tool, operation) not in OWN_SESSION and (tool, operation) not in BASE_ARGS
        ]
        with anyio.fail_after(DEADLINE * 3):
            results = await asyncio.gather(*calls, return_exceptions=True)
        assert not [r for r in results if isinstance(r, BaseException)]
        await assert_server_and_session_alive(client, backend)
