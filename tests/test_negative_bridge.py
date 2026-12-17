"""Negative tests for the VS Code bridge client.

Covers the report that started this round of hardening: a request the debug
adapter does not implement came back as a .NET NotImplementedException and
the debug session was lost. Optional DAP requests are now gated on the
capabilities the adapter advertised, refused cleanly when it did not, and an
adapter that rejects a request anyway yields a plain "does not implement"
error after which everything else keeps working.

Also covered: malformed discovery files, a bridge that answers with junk, too
much, or not at all, junk in the event stream, block-opening `-exec`
commands, and out-of-range sizes and timeouts.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time

import pytest

from buddy_debugger import vscode_bridge
from buddy_debugger.vscode_bridge import (
    OPTIONAL_REQUESTS,
    BridgeClient,
    BridgeError,
    BridgeNotFound,
    VSCodeDebugger,
    _pid_alive,
    discover,
)
from fake_bridge import HANG, AdapterError, FakeBridge
from fake_bridge import OPTIONAL_REQUESTS as FAKE_OPTIONAL_REQUESTS

PROMPT = 5.0


@pytest.fixture
def bridge_dir(tmp_path, monkeypatch):
    path = tmp_path / "bridges"
    path.mkdir()
    monkeypatch.setattr(vscode_bridge, "BRIDGE_DIR", str(path))
    return path


@pytest.fixture
async def bridge(bridge_dir):
    fake = FakeBridge()
    await fake.start()
    (bridge_dir / "good.json").write_text(json.dumps(fake.discovery_info()))
    try:
        yield fake
    finally:
        await fake.stop()


def stopped_session(bridge: FakeBridge, capabilities=None, type="cppdbg"):
    bridge.add_session(type=type, capabilities=capabilities)
    bridge.set_stopped(thread_id=1)
    bridge.dap_responses.update(
        {
            "threads": {"threads": [{"id": 1, "name": "main"}]},
            "stackTrace": {"stackFrames": [{"id": 7, "name": "main", "line": 3}]},
            "scopes": {"scopes": []},
            "variables": {"variables": []},
            "evaluate": {"result": "0x1000", "variablesReference": 0},
        }
    )


# -- discovery: malformed descriptors -----------------------------------------------

GOOD = {"pid": os.getpid(), "token": "t", "port": 1, "startedAt": 1}

MALFORMED = {
    "json list": [GOOD],
    "json null": None,
    "json number": 42,
    "json string": "pid",
    "pid missing": {k: v for k, v in GOOD.items() if k != "pid"},
    "pid null": {**GOOD, "pid": None},
    "pid text": {**GOOD, "pid": "abc"},
    "pid negative": {**GOOD, "pid": -1},
    "pid zero": {**GOOD, "pid": 0},
    "pid bool": {**GOOD, "pid": True},
    "pid float": {**GOOD, "pid": 1.5},
    "pid list": {**GOOD, "pid": [os.getpid()]},
    "token missing": {k: v for k, v in GOOD.items() if k != "token"},
    "token null": {**GOOD, "token": None},
    "token number": {**GOOD, "token": 123},
    "token empty": {**GOOD, "token": ""},
    "token header injection": {**GOOD, "token": "t\r\nX-Evil: 1"},
    "port missing": {k: v for k, v in GOOD.items() if k != "port"},
    "port null": {**GOOD, "port": None},
    "port text": {**GOOD, "port": "1"},
    "port zero": {**GOOD, "port": 0},
    "port too big": {**GOOD, "port": 70000},
    "port bool": {**GOOD, "port": True},
    "socketPath number": {**GOOD, "socketPath": 5},
    "host null": {**GOOD, "host": None},
    "host empty": {**GOOD, "host": ""},
}

#: Junk in optional fields: still a usable descriptor, and must not crash.
TOLERATED = {
    "workspaceFolders string": {**GOOD, "workspaceFolders": "/x"},
    "workspaceFolders mixed": {**GOOD, "workspaceFolders": [1, None, {}, "/x"]},
    "workspaceFolders null": {**GOOD, "workspaceFolders": None},
    "startedAt text": {**GOOD, "startedAt": "yesterday"},
    "startedAt null": {**GOOD, "startedAt": None},
    "startedAt bool": {**GOOD, "startedAt": True},
    "pid as digit string": {**GOOD, "pid": str(os.getpid())},
    "extra fields": {**GOOD, "surprise": {"nested": [1, 2, 3]}},
}


def write(bridge_dir, name, content):
    path = bridge_dir / name
    if isinstance(content, (bytes, bytearray)):
        path.write_bytes(content)
    else:
        path.write_text(json.dumps(content))
    return path


@pytest.mark.parametrize("label", list(MALFORMED))
def test_malformed_descriptor_alone_means_no_bridge(bridge_dir, label):
    write(bridge_dir, "bad.json", MALFORMED[label])
    with pytest.raises(BridgeNotFound):
        discover()


@pytest.mark.parametrize("label", list(MALFORMED))
def test_malformed_descriptor_does_not_hide_a_good_one(bridge_dir, label):
    write(bridge_dir, "bad.json", MALFORMED[label])
    write(bridge_dir, "good.json", {**GOOD, "token": "the-good-one"})
    assert discover()["token"] == "the-good-one"


@pytest.mark.parametrize("label", list(TOLERATED))
def test_junk_in_optional_descriptor_fields_is_tolerated(bridge_dir, label):
    write(bridge_dir, "odd.json", TOLERATED[label])
    info = discover(workspace=os.getcwd())
    assert info["token"] == "t"
    BridgeClient(info)  # constructing a client from it must not crash either


UNREADABLE = {
    "empty": b"",
    "truncated": b'{"pid": 1, "tok',
    "binary": bytes(range(256)),
    "utf16": json.dumps(GOOD).encode("utf-16"),
    "deep nesting": b"[" * 100_000 + b"]" * 100_000,
    "nan": b'{"pid": NaN, "token": "t", "port": 1}',
}


@pytest.mark.parametrize("label", list(UNREADABLE))
def test_unreadable_descriptor_files_are_skipped(bridge_dir, label):
    write(bridge_dir, "junk.json", UNREADABLE[label])
    write(bridge_dir, "good.json", {**GOOD, "token": "the-good-one"})
    assert discover()["token"] == "the-good-one"


@pytest.mark.parametrize(
    "pid", [0, -1, -(2**31), None, "1", 1.0, True, False, [], 2**70], ids=repr
)
def test_pid_alive_rejects_non_pids_without_signalling_anything(pid):
    assert _pid_alive(pid) is False


# -- the reported issue: requests the adapter does not implement ---------------------


def test_optional_request_tables_match_between_client_fake_and_extension():
    import re
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / "vscode-extension" / "extension.js").read_text(
        encoding="utf-8"
    )
    block = source[source.index("const OPTIONAL_REQUESTS = {") :]
    block = block[: block.index("};")]
    extension = dict(re.findall(r"(\w+): '(\w+)'", block))
    assert extension == OPTIONAL_REQUESTS == FAKE_OPTIONAL_REQUESTS


@pytest.mark.parametrize("command", sorted(OPTIONAL_REQUESTS))
async def test_unadvertised_optional_request_is_refused_without_sending(bridge, command):
    stopped_session(bridge, capabilities={"supportsConfigurationDoneRequest": False})
    bridge.dap_responses[command] = {}
    with pytest.raises(BridgeError, match="does not support"):
        await VSCodeDebugger()._dap(command, {})
    assert command not in [c for c, _ in bridge.dap_calls]


@pytest.mark.parametrize("command", sorted(OPTIONAL_REQUESTS))
async def test_advertised_optional_request_is_sent(bridge, command):
    stopped_session(bridge, capabilities={OPTIONAL_REQUESTS[command]: True})
    bridge.dap_responses[command] = {"ok": 1}
    assert await VSCodeDebugger()._dap(command, {}) == {"ok": 1}


@pytest.mark.parametrize("command", ["disassemble", "readMemory", "stepBack", "goto"])
async def test_unknown_capabilities_let_the_request_through(bridge, command):
    """An older bridge reports no capabilities; don't block what may work."""
    stopped_session(bridge, capabilities=None)
    bridge.dap_responses[command] = {"ok": 1}
    assert await VSCodeDebugger()._dap(command, {}) == {"ok": 1}


async def test_disassemble_tool_on_adapter_without_it_fails_gracefully(bridge):
    stopped_session(bridge, capabilities={"supportsReadMemoryRequest": True})
    with pytest.raises(BridgeError, match="does not support the 'disassemble'"):
        await VSCodeDebugger().disassemble("0x1000")
    assert "disassemble" not in [c for c, _ in bridge.dap_calls]


async def test_memory_tool_on_adapter_without_it_evaluates_nothing(bridge):
    stopped_session(bridge, capabilities={"supportsDisassembleRequest": True})
    with pytest.raises(BridgeError, match="does not support the 'readMemory'"):
        await VSCodeDebugger().read_memory("&buf")
    sent = [c for c, _ in bridge.dap_calls]
    assert "readMemory" not in sent and "evaluate" not in sent


NOT_IMPLEMENTED = [
    "System.NotImplementedException: The method or operation is not implemented.",
    "NotImplementedException",
    "Request 'gotoTargets' is not implemented",
    "unrecognized request",
    "Unknown request: disassemble",
    "command not supported",
    "Unsupported command: stepBack",
]


@pytest.mark.parametrize("message", NOT_IMPLEMENTED)
async def test_adapter_rejecting_a_request_is_reported_plainly(bridge, message):
    stopped_session(bridge, capabilities=None)
    bridge.dap_responses["threads"] = AdapterError(message)
    debugger = VSCodeDebugger()
    with pytest.raises(BridgeError, match="does not implement the 'threads' request"):
        await debugger.threads()
    # ...and the session is still there for everything else.
    bridge.dap_responses["threads"] = {"threads": [{"id": 1, "name": "main"}]}
    assert (await debugger.threads())["threads"][0]["id"] == 1
    assert (await debugger.status(with_frame=False))["state"] == "stopped"


@pytest.mark.parametrize("message", NOT_IMPLEMENTED)
async def test_not_implemented_from_any_dap_call_stays_a_bridge_error(bridge, message):
    stopped_session(bridge, capabilities=None)
    for command in ("evaluate", "stackTrace", "scopes", "variables"):
        bridge.dap_responses[command] = AdapterError(message)
    debugger = VSCodeDebugger()
    with pytest.raises(BridgeError):
        await debugger.evaluate("x")
    with pytest.raises(BridgeError):
        await debugger.backtrace()


async def test_wedged_adapter_times_out_instead_of_hanging(bridge):
    stopped_session(bridge)
    bridge.dap_responses["threads"] = HANG
    started = time.monotonic()
    with pytest.raises(BridgeError, match="did not answer"):
        await VSCodeDebugger().client().dap("threads", timeout=0.5)
    assert time.monotonic() - started < PROMPT


# -- -exec into the user's own gdb ------------------------------------------------

BLOCKING = ["python", "pi", "commands", "commands 2", "define f", "if 1", "while 1", "end x\npython"]


@pytest.mark.parametrize("command", BLOCKING)
async def test_raw_block_command_never_reaches_the_users_session(bridge, command):
    stopped_session(bridge)
    with pytest.raises(ValueError):
        await VSCodeDebugger(hex_output=False).exec_gdb(command)
    assert not any(c == "evaluate" for c, _ in bridge.dap_calls)


@pytest.mark.parametrize("command", BLOCKING)
async def test_repl_eval_of_exec_block_command_is_refused(bridge, command):
    stopped_session(bridge)
    with pytest.raises(ValueError):
        await VSCodeDebugger(hex_output=False).evaluate(f"-exec {command}", context="repl")
    assert not any(c == "evaluate" for c, _ in bridge.dap_calls)


@pytest.mark.parametrize("pattern", ["g_\n", "a\rb", "\x00"], ids=repr)
async def test_globals_pattern_with_control_characters_is_refused(bridge, pattern):
    stopped_session(bridge)
    with pytest.raises(ValueError):
        await VSCodeDebugger(hex_output=False).list_globals(pattern=pattern)
    assert bridge.dap_calls == []


# -- bounds --------------------------------------------------------------------

BAD_SIZES = [-1, 2**70, 1.5, "3", math.nan, math.inf]
BAD_TIMEOUTS = [-1, 10**9, "30", math.nan, math.inf, -math.inf]

SIZED_CALLS = {
    "backtrace limit": lambda d, v: d.backtrace(limit=v),
    "backtrace thread": lambda d, v: d.backtrace(thread_id=v),
    "frame id": lambda d, v: d.frame(v),
    "frame expand_depth": lambda d, v: d.frame(7, expand_depth=v),
    "frame max_children": lambda d, v: d.frame(7, max_children=v),
    "memory count": lambda d, v: d.read_memory("0x10", count=v),
    "memory per_row": lambda d, v: d.read_memory("0x10", per_row=v),
    "disassemble count": lambda d, v: d.disassemble("0x10", count=v),
    "disassemble offset": lambda d, v: d.disassemble("0x10", offset=v * 10**6 if isinstance(v, int) else v),
}
TIMED_CALLS = {
    "resume": lambda d, v: d.resume("next", timeout=v),
    "wait_stop": lambda d, v: d.wait_stop(timeout=v),
    "launch": lambda d, v: d.launch("cfg", timeout=v),
}


@pytest.mark.parametrize("value", BAD_SIZES, ids=repr)
@pytest.mark.parametrize("call", list(SIZED_CALLS))
async def test_out_of_range_sizes_are_refused_before_any_request(bridge, call, value):
    stopped_session(bridge, capabilities=None)
    with pytest.raises(ValueError):
        await SIZED_CALLS[call](VSCodeDebugger(hex_output=False), value)
    assert bridge.dap_calls == []


@pytest.mark.parametrize("value", BAD_TIMEOUTS, ids=repr)
@pytest.mark.parametrize("call", list(TIMED_CALLS))
async def test_out_of_range_timeouts_are_refused_before_any_request(bridge, call, value):
    stopped_session(bridge, capabilities=None)
    with pytest.raises(ValueError, match="timeout"):
        await TIMED_CALLS[call](VSCodeDebugger(hex_output=False), value)
    assert bridge.dap_calls == []
    assert "POST /launch" not in bridge.requests


@pytest.mark.parametrize("expression", ["", "   ", None, 5, ["x"]], ids=repr)
async def test_eval_needs_a_real_expression(bridge, expression):
    stopped_session(bridge)
    with pytest.raises(ValueError, match="expression"):
        await VSCodeDebugger(hex_output=False).evaluate(expression)


@pytest.mark.parametrize("context", ["", "WATCH", "debug", None, 1], ids=repr)
async def test_eval_context_must_be_a_dap_context(bridge, context):
    stopped_session(bridge)
    with pytest.raises(ValueError, match="context"):
        await VSCodeDebugger(hex_output=False).evaluate("x", context=context)


@pytest.mark.parametrize(
    "kwargs",
    [{"name": 5}, {"name": ["a"]}, {"config": "x"}, {"config": [1]}, {"folder": 3}],
    ids=repr,
)
async def test_launch_argument_types_are_checked(bridge, kwargs):
    with pytest.raises(ValueError):
        await VSCodeDebugger().launch(**kwargs, wait_for_stop=False)
    assert "POST /launch" not in bridge.requests


# -- junk in the event stream ------------------------------------------------------

JUNK_EVENTS = {
    "seq text": {"seq": "abc", "type": "output"},
    "seq null": {"seq": None, "type": "output"},
    "seq missing": {"type": "output"},
    "seq float": {"seq": 1.5, "type": "output"},
    "seq nan": {"seq": math.nan, "type": "output"},
    "type missing": {"seq": 999},
    "event not object": "stopped",
    "event list": ["stopped"],
}


@pytest.mark.parametrize("label", list(JUNK_EVENTS))
async def test_junk_events_do_not_break_waiting_for_a_stop(bridge, label):
    bridge.add_session()  # running: waiting on a stopped one returns at once
    bridge.extra_events.append(JUNK_EVENTS[label])
    debugger = VSCodeDebugger(hex_output=False)
    started = time.monotonic()
    result = await debugger.wait_stop(timeout=0.5)
    assert result["state"] == "running"
    assert time.monotonic() - started < PROMPT


# -- a bridge that answers with junk -----------------------------------------------


async def serve_canned(response: bytes, *, close: bool = True, delay: float = 0.0):
    async def handle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        if delay:
            await asyncio.sleep(delay)
        writer.write(response)
        await writer.drain()
        if close:
            writer.close()
        else:
            await asyncio.sleep(60)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def http(status: int, body: bytes) -> bytes:
    return (
        f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode() + body


CANNED = {
    "empty": b"",
    "no header end": b"HTTP/1.1 200 OK\r\nContent-Length: 2",
    "not http": b"garbage garbage garbage\r\n\r\n{}",
    "non json body": http(200, b"<html>hi</html>"),
    "json list": http(200, b"[1, 2]"),
    "json null": http(200, b"null"),
    "json string": http(200, b'"ok"'),
    "ok false": http(200, b'{"ok": false}'),
    "ok false error object": http(200, b'{"ok": false, "error": {"code": 1}}'),
    "500": http(500, b'{"ok": true}'),
    "401": http(401, b'{"ok": false}'),
    "binary body": http(200, bytes(range(256))),
    "status not a number": b"HTTP/1.1 abc X\r\n\r\n{}",
}


@pytest.mark.parametrize("label", list(CANNED))
async def test_junk_bridge_answers_become_bridge_errors(label):
    server, port = await serve_canned(CANNED[label])
    try:
        client = BridgeClient({"token": "t", "port": port})
        with pytest.raises(BridgeError):
            await client.call("GET", "/status", timeout=PROMPT)
    finally:
        server.close()
        await server.wait_closed()


async def test_bridge_that_never_finishes_answering_times_out():
    server, port = await serve_canned(b"HTTP/1.1 200 OK\r\n", close=False)
    try:
        started = time.monotonic()
        with pytest.raises(BridgeError, match="did not answer"):
            await BridgeClient({"token": "t", "port": port}).call("GET", "/status", timeout=0.5)
        assert time.monotonic() - started < PROMPT
    finally:
        server.close()


async def test_oversized_bridge_answer_is_refused(monkeypatch):
    monkeypatch.setattr(vscode_bridge, "MAX_RESPONSE", 1024 * 1024)
    server, port = await serve_canned(http(200, b'{"ok": true, "x": "' + b"A" * (2 * 1024 * 1024) + b'"}'))
    try:
        with pytest.raises(BridgeError, match="exceeded"):
            await BridgeClient({"token": "t", "port": port}).call("GET", "/status", timeout=PROMPT)
    finally:
        server.close()
        await server.wait_closed()


async def test_unreachable_bridge_is_a_bridge_error():
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    with pytest.raises(BridgeError, match="cannot reach"):
        await BridgeClient({"token": "t", "port": port}).call("GET", "/status", timeout=PROMPT)


# -- writes: write_memory / set_var -----------------------------------------------


@pytest.mark.parametrize("allow", [False, None, "true", 1], ids=repr)
async def test_vsc_writes_need_explicit_opt_in(bridge, allow):
    stopped_session(bridge, capabilities=None)
    debugger = VSCodeDebugger(hex_output=False)
    with pytest.raises(ValueError, match="allow_writes=true"):
        await debugger.write_memory("0x1000", "00", allow_writes=allow)
    with pytest.raises(ValueError, match="allow_writes=true"):
        await debugger.set_variable("x", "1", allow_writes=allow)
    assert bridge.dap_calls == []


async def test_vsc_write_memory_sends_base64_bytes(bridge):
    import base64

    stopped_session(bridge, capabilities={"supportsWriteMemoryRequest": True})
    bridge.dap_responses["writeMemory"] = {"bytesWritten": 4}
    result = await VSCodeDebugger(hex_output=False).write_memory(
        "0x1000", "de ad be ef", allow_writes=True
    )
    command, args = bridge.dap_calls[-1]
    assert command == "writeMemory"
    assert base64.b64decode(args["data"]) == bytes.fromhex("deadbeef")
    assert args["memoryReference"] == "0x1000" and args["allowPartial"] is False
    assert result["bytes_written"] == 4


async def test_vsc_write_memory_on_adapter_without_it_evaluates_nothing(bridge):
    stopped_session(bridge, capabilities={"supportsReadMemoryRequest": True})
    with pytest.raises(BridgeError, match="does not support the 'writeMemory'"):
        await VSCodeDebugger(hex_output=False).write_memory("&buf", "00", allow_writes=True)
    assert bridge.dap_calls == []


@pytest.mark.parametrize("data", ["", "abc", "zz", 5, None, "00" * (64 * 1024 + 1)], ids=lambda d: repr(d)[:16])
async def test_vsc_write_memory_bad_data_sends_nothing(bridge, data):
    stopped_session(bridge, capabilities=None)
    with pytest.raises(ValueError, match="data"):
        await VSCodeDebugger(hex_output=False).write_memory("0x1000", data, allow_writes=True)
    assert bridge.dap_calls == []


async def test_vsc_set_var_uses_set_expression_when_offered(bridge):
    stopped_session(bridge, capabilities={"supportsSetExpression": True})
    bridge.dap_responses["setExpression"] = {"value": "5"}
    result = await VSCodeDebugger(hex_output=False).set_variable("x", "5", allow_writes=True)
    command, args = bridge.dap_calls[-1]
    assert command == "setExpression"
    assert args["expression"] == "x" and args["value"] == "5" and args["frameId"] == 7
    assert result["value"] == "5"


async def test_vsc_set_var_on_cppdbg_falls_back_to_gdb_set_var(bridge):
    stopped_session(bridge, capabilities={"supportsSetExpression": False})
    await VSCodeDebugger(hex_output=False).set_variable("cfg.retries", "5", allow_writes=True)
    expressions = [a.get("expression") for c, a in bridge.dap_calls if c == "evaluate"]
    assert "-exec set var (cfg.retries) = (5)" in expressions
    assert "setExpression" not in [c for c, _ in bridge.dap_calls]


async def test_vsc_set_var_without_any_route_is_a_clear_error(bridge):
    stopped_session(bridge, capabilities={"supportsSetExpression": False}, type="cppvsdbg")
    with pytest.raises(BridgeError, match="neither setExpression nor a GDB console"):
        await VSCodeDebugger(hex_output=False).set_variable("x", "1", allow_writes=True)
    assert bridge.dap_calls == []


@pytest.mark.parametrize("bad", ["\n", "\r", "\x00"], ids=repr)
@pytest.mark.parametrize("field", ["expression", "value"])
async def test_vsc_set_var_refuses_control_characters(bridge, field, bad):
    stopped_session(bridge, capabilities=None)
    args = {"expression": "x", "value": "1", field: f"a{bad}python"}
    with pytest.raises(ValueError):
        await VSCodeDebugger(hex_output=False).set_variable(allow_writes=True, **args)
    assert bridge.dap_calls == []
