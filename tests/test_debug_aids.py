"""Locals diffing, trace and triage where no real gdb is needed.

tests/live/test_live_debug_aids.py covers the gdb_* side against real gdb.
"""

from __future__ import annotations

import json
import os

import pytest

from buddy_debugger import vscode_bridge
from buddy_debugger.tools import (
    MAX_LOCAL_TEXT,
    Debugger,
    _trace_expressions,
    describe_fault,
    diff_locals,
    parse_registers,
)
from buddy_debugger.vscode_bridge import BridgeError, VSCodeDebugger
from fake_bridge import AdapterError, FakeBridge

# -- diff_locals --------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["{...}", "[16]", "{0x1, 0x2...}", '"aaaa"...', "<error: Cannot access memory>", None],
)
def test_a_value_only_partly_shown_is_not_called_unchanged(value):
    assert diff_locals({"v": value, "i": "1"}, {"v": value, "i": "1"}) == {
        "changed_variables": [], "unchanged_count": 1, "partly_compared": ["v"],
    }


@pytest.mark.parametrize("value", ['"loading..."', '"a \\"b\\"..."', "{x = 0x1, y = 0x2}", "0x10"])
def test_a_fully_shown_value_is_unchanged(value):
    assert diff_locals({"v": value}, {"v": value}) == {"changed_variables": [], "unchanged_count": 1}


def test_long_values_are_cut_around_the_difference():
    old = "a" * 5000 + "X" + "b" * 5000
    new = "a" * 5000 + "Y" + "b" * 5000
    (change,) = diff_locals({"v": old}, {"v": new})["changed_variables"]
    assert "X" in change["old"] and "Y" in change["new"]
    assert len(change["old"]) < MAX_LOCAL_TEXT + 20


# -- describe_fault / parse_registers -------------------------------------------


def test_fault_descriptions():
    assert describe_fault(11, 1, 0x18)["address"] == "0x18"
    assert "null" in describe_fault(11, 1, 0x18)["note"]
    assert describe_fault(11, 1, 0x7F0000001000) == {"signal": "SIGSEGV", "address": "0x7f0000001000"}
    # si_code SI_KERNEL: the recorded address is 0, and wrong.
    assert "address" not in describe_fault(11, 0x80, 0)
    # kill() and raise(), as a signed and an unsigned si_code
    for code in (0, -6, 0xFFFFFFFA):
        assert "address" not in describe_fault(11, code, 0x3E8)
    assert describe_fault(6, -6, 0) == {"signal": "SIGABRT"}
    assert describe_fault(None, None, None) is None


def test_registers_are_parsed_without_the_dull_ones():
    text = (
        "rax            0x0                 0\n"
        "rip            0x5555555554e3      0x5555555554e3 <main()+282>\n"
        "eflags         0x10202             [ IF RF ]\n"
        "cs             0x33                51\n"
        "k0             0x3f80              16256\n"
        "fs_base        0x7ffff7e8c740      140737352615744\n"
    )
    assert parse_registers(text) == {"rax": "0x0", "rip": "0x5555555554e3", "eflags": "0x10202"}


# -- trace arguments ------------------------------------------------------------


@pytest.mark.parametrize("bad", [None, [], "i", [""], [1], ["i\n-gdb-exit"], ["i"] * 21])
def test_bad_trace_expressions_are_refused(bad):
    with pytest.raises(ValueError):
        _trace_expressions(bad)


async def test_trace_and_triage_without_a_session_fail_cleanly():
    dbg = Debugger()
    with pytest.raises(Exception, match="session"):
        await dbg.trace("main", ["i"])
    with pytest.raises(Exception, match="session"):
        await dbg.triage()


# -- triage under VS Code ---------------------------------------------------------


@pytest.fixture
async def bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(vscode_bridge, "BRIDGE_DIR", str(tmp_path / "bridges"))
    os.makedirs(vscode_bridge.BRIDGE_DIR, exist_ok=True)
    fake = FakeBridge()
    await fake.start()
    with open(os.path.join(vscode_bridge.BRIDGE_DIR, f"{os.getpid()}.json"), "w") as fh:
        json.dump(fake.discovery_info(), fh)
    try:
        yield fake
    finally:
        await fake.stop()


def crash_in(bridge, source, *, kind="cppdbg", capabilities=None):
    """A session stopped on a crash in a library, called from `source`."""
    bridge.add_session(type=kind, capabilities=capabilities)
    bridge.set_stopped(reason="exception", thread_id=7)

    def stack(args):
        if args["threadId"] != 7:
            return {"stackFrames": [{"id": 90, "name": "poll", "line": 0}], "totalFrames": 1}
        frames = [
            {"id": 1, "name": "strlen", "line": 0},
            {"id": 2, "name": "parse", "line": 2, "source": {"path": str(source)}},
        ]
        return {"stackFrames": frames[: args["levels"]], "totalFrames": 2}

    def evaluate(args):
        text = args["expression"]
        for part, answer in (
            ("si_signo", "$1 = 0xb"), ("si_code", "$2 = 0x1"), ("si_addr", "$3 = 0x10"),
            ("info registers", "rip            0x401000      0x401000 <strlen>\n"),
        ):
            if part in text:
                return {"result": answer}
        return {"result": ""}

    bridge.dap_responses.update(
        stackTrace=stack,
        evaluate=evaluate,
        scopes={"scopes": [
            {"name": "Locals", "variablesReference": 10},
            {"name": "Registers", "variablesReference": 11},
        ]},
        variables=lambda args: {"variables": [
            {"name": "s" if args["variablesReference"] == 10 else "rax", "value": "0x0", "type": "char *"}
        ]},
        threads={"threads": [{"id": 7, "name": "main"}, {"id": 8, "name": "worker"}]},
    )


async def test_vsc_triage_answers_everything_at_once(bridge, tmp_path):
    source = tmp_path / "a.c"
    source.write_text("int parse(char *s) {\n  return strlen(s);\n}\n")
    crash_in(bridge, source)
    result = await VSCodeDebugger().triage()
    assert result["reason"] == "exception"
    assert result["fault"]["address"] == "0x10"
    assert result["registers"] == {"rip": "0x401000"}
    library, own = result["backtrace"]
    assert "variables" not in library
    assert [v["name"] for v in own["variables"]] == ["s"], "registers do not belong in the locals"
    assert any(l["current"] and "strlen(s)" in l["text"] for l in result["source"])
    assert result["other_threads"] == [
        {"id": 8, "name": "worker", "func": "poll", "file": None, "line": 0}
    ]
    assert "unavailable" not in result


async def test_vsc_triage_works_without_a_gdb_underneath(bridge, tmp_path):
    source = tmp_path / "a.py"
    source.write_text("def parse(s):\n  return s.x\n")
    crash_in(bridge, source, kind="debugpy", capabilities={"supportsExceptionInfoRequest": True})
    bridge.dap_responses["exceptionInfo"] = {"exceptionId": "AttributeError", "breakMode": "always"}
    result = await VSCodeDebugger().triage()
    assert result["exception"]["exceptionId"] == "AttributeError"
    assert "registers" not in result and "fault" not in result
    assert "evaluate" not in [command for command, _ in bridge.dap_calls]


async def test_vsc_triage_survives_parts_that_fail(bridge, tmp_path):
    crash_in(bridge, tmp_path / "missing.c")
    bridge.dap_responses["scopes"] = AdapterError("no scopes today")
    bridge.dap_responses["threads"] = AdapterError("no threads today")
    result = await VSCodeDebugger().triage()
    assert len(result["backtrace"]) == 2
    assert set(result["unavailable"]) == {"locals", "threads"}


async def test_vsc_triage_of_a_running_program_says_so(bridge):
    bridge.add_session()
    with pytest.raises(BridgeError, match="running"):
        await VSCodeDebugger().triage()


async def test_vsc_stop_does_not_call_a_summarised_struct_unchanged(bridge, tmp_path):
    crash_in(bridge, tmp_path / "a.c")
    bridge.dap_responses["variables"] = {"variables": [
        {"name": "p", "value": "{...}", "variablesReference": 12}, {"name": "i", "value": "1"},
    ]}
    vsc = VSCodeDebugger()
    await vsc._diff_locals(2, "parse")
    assert await vsc._diff_locals(2, "parse") == {
        "changed_variables": [], "unchanged_count": 1, "partly_compared": ["p"],
    }
