"""Several processes under one VS Code window: all visible, one selected.

The agent must see every debug session, switch between them itself, and never
have a call land on -- or report the stop of -- a process other than the one
it is working on.
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from fake_bridge import FakeBridge
from buddy_debugger import vscode_bridge
from buddy_debugger.server import _dispatch_vsc
from buddy_debugger.vscode_bridge import BridgeError, VSCodeDebugger


@pytest.fixture
async def bridge(tmp_path, monkeypatch):
    """A client (s1) and a server (s2); VS Code has the server selected."""
    monkeypatch.setattr(vscode_bridge, "BRIDGE_DIR", str(tmp_path))
    fake = FakeBridge()
    await fake.start()
    (tmp_path / f"{os.getpid()}.json").write_text(json.dumps(fake.discovery_info()))
    fake.add_session(id="s1", name="Client")["pid"] = 111
    fake.add_session(id="s2", name="Server")["pid"] = 222
    fake.dap_responses.update(
        {
            "threads": {"threads": [{"id": 1, "name": "main"}]},
            "stackTrace": {"stackFrames": [{"id": 1000, "name": "main", "line": 1}]},
            "scopes": {"scopes": []},
            "evaluate": {"result": "1"},
            "continue": {},
            "pause": {},
        }
    )
    try:
        yield fake
    finally:
        await fake.stop()


@pytest.fixture
def vsc(bridge):
    return VSCodeDebugger(hex_output=False)


async def later(delay, action):
    await asyncio.sleep(delay)
    action()


async def test_status_lists_every_process(bridge, vsc):
    bridge.set_stopped(session_id="s1")
    status = await vsc.status()
    assert status["session"]["id"] == "s2"
    assert [(s["id"], s["state"], s["pid"]) for s in status["sessions"]] == [
        ("s1", "stopped", 111),
        ("s2", "running", 222),
    ]
    assert status["sessions"][1]["selected_in_vscode"] is True


@pytest.mark.parametrize("wanted", ["s1", "111", "Client", "clie"])
async def test_select_by_id_pid_or_name(bridge, vsc, wanted):
    status = await _dispatch_vsc(vsc, "vsc_session", {"operation": "select", "session": wanted})
    assert status["session"]["id"] == "s1"
    await vsc.threads()
    assert set(bridge.dap_sessions) == {"s1"}
    assert bridge.active_session_id == "s2"  # VS Code's own selection is untouched


async def test_select_nothing_follows_vscode_again(bridge, vsc):
    await vsc.select("s1")
    assert (await vsc.select())["session"]["id"] == "s2"


@pytest.mark.parametrize("wanted, message", [("nope", "Client.*Server"), ("er", None), ("e", "pass an id")])
async def test_select_must_name_exactly_one(bridge, vsc, wanted, message):
    if message is None:  # only "Server" contains it
        assert (await vsc.select(wanted))["session"]["id"] == "s2"
        return
    with pytest.raises(BridgeError, match=message):
        await vsc.select(wanted)


@pytest.mark.parametrize("wanted", ["", "  ", 5])
async def test_select_rejects_junk(bridge, vsc, wanted):
    with pytest.raises(ValueError):
        await vsc.select(wanted)


async def test_results_name_the_process(bridge, vsc):
    bridge.set_stopped(session_id="s1")
    await vsc.select("s1")
    assert (await vsc.backtrace())["session"] == {"id": "s1", "name": "Client"}


async def test_waiting_ignores_another_process_stopping(bridge, vsc):
    await vsc.select("s1")

    def stops():
        bridge.set_stopped(session_id="s2", reason="exception")
        bridge.set_stopped(session_id="s1")

    task = asyncio.create_task(later(0.2, stops))
    result = await vsc.resume("continue", timeout=5)
    await task
    assert result["session"]["id"] == "s1"
    assert result["reason"] == "breakpoint"
    assert [(s["id"], s["reason"]) for s in result["other_sessions_stopped"]] == [("s2", "exception")]
    assert set(bridge.dap_sessions) == {"s1"}


async def test_another_process_exiting_is_not_our_exit(bridge, vsc):
    await vsc.select("s1")
    task = asyncio.create_task(
        later(0.1, lambda: bridge.push_event("exited", sessionId="s2", exitCode=3))
    )
    result = await vsc.wait_stop(timeout=0.8)
    await task
    assert result["state"] == "running"


async def test_a_call_stays_on_its_process_when_vscode_moves(bridge, vsc):
    """VS Code selects whichever process stopped last, even mid-call."""
    bridge.active_session_id = "s1"

    def stops():
        bridge.active_session_id = "s2"
        bridge.set_stopped(session_id="s2")
        bridge.set_stopped(session_id="s1")

    task = asyncio.create_task(later(0.2, stops))
    result = await vsc.resume("continue", timeout=5)
    await task
    assert result["session"]["id"] == "s1"
    assert set(bridge.dap_sessions) == {"s1"}


async def test_wait_stop_returns_at_once_if_it_stopped_earlier(bridge, vsc):
    bridge.set_stopped(session_id="s1")
    await vsc.select("s1")
    started = time.monotonic()
    result = await vsc.wait_stop(timeout=10)
    assert result["state"] == "stopped" and "already" in result["note"]
    assert time.monotonic() - started < 5


async def test_terminate_stops_only_the_selected_process(bridge, vsc):
    await vsc.select("s1")
    await vsc.terminate()
    assert [s["id"] for s in bridge.sessions] == ["s2"]
    assert (await vsc.status())["session"]["id"] == "s2"


async def test_the_selected_process_ending_is_reported_not_papered_over(bridge, vsc):
    await vsc.select("s1")
    del bridge.sessions[0]
    with pytest.raises(BridgeError, match="'Client' has ended.*Server"):
        await vsc.threads()
    assert bridge.dap_calls == []
    await vsc.threads()  # told once; now following VS Code
    assert bridge.dap_sessions == ["s2"]


async def test_status_after_the_selected_process_ended(bridge, vsc):
    await vsc.select("s1")
    del bridge.sessions[0]
    status = await vsc.status()
    assert status["session"]["id"] == "s2"
    assert "has ended" in status["note"]


async def test_output_is_read_per_process(bridge, vsc):
    bridge.session_output = {"s1": "from client", "s2": "from server"}
    await vsc.select("s1")
    assert (await vsc.program_output())["output"] == "from client"
    await vsc.select("s2")
    assert (await vsc.program_output())["output"] == "from server"


async def test_launching_next_to_others_selects_the_new_process(bridge, vsc):
    def stops():
        bridge.active_session_id = "s1"  # VS Code stays on a stopped process
        bridge.set_stopped(session_id="s1")
        bridge.set_stopped(session_id="s3", reason="entry")

    task = asyncio.create_task(later(0.3, stops))
    result = await vsc.launch("Third", timeout=5)
    await task
    assert result["stop"]["reason"] == "entry"
    assert (await vsc.status())["session"]["id"] == "s3"


async def test_compound_launch_settles_on_whichever_stops(bridge, vsc):
    bridge.sessions.clear()

    def stops():
        bridge.add_session(id="other", name="Part two")
        bridge.set_stopped(session_id="other")

    task = asyncio.create_task(later(0.3, stops))
    result = await vsc.launch("Compound", timeout=5)
    await task
    assert result["session"]["id"] == "other"
    assert result["stop"]["state"] == "stopped"
    assert set(bridge.dap_sessions) == {"other"}


async def test_nothing_selected_in_vscode(bridge, vsc):
    bridge.active_session_id = None
    status = await vsc.status()
    assert "select" in status["hint"] and len(status["sessions"]) == 2
    del bridge.sessions[1]
    assert (await vsc.status())["session"]["id"] == "s1"  # the only candidate


async def test_one_process_reads_as_before(bridge, vsc):
    del bridge.sessions[0]
    status = await vsc.status()
    assert "sessions" not in status
    assert "session" not in await vsc.threads()


# -- keeping VS Code's UI in step ---------------------------------------------------


@pytest.mark.parametrize(
    "command, instead",
    [("continue", "continue"), ("c", "continue"), (" next ", "next"), ("n", "next"),
     ("s", "step"), ("step", "step"), ("fin", "finish"), ("finish", "finish")],
)
async def test_raw_resumes_are_sent_to_vsc_exec(bridge, vsc, command, instead):
    """Behind VS Code's back they would leave its UI showing a paused program."""
    with pytest.raises(ValueError, match=rf"vsc_exec\(operation='{instead}'\)"):
        await vsc.exec_gdb(command)
    assert bridge.dap_calls == []


@pytest.mark.parametrize("command", ["info registers", "continue 5", "stepi", "show confirm"])
async def test_other_raw_commands_still_run(bridge, vsc, command):
    assert (await vsc.exec_gdb(command))["output"] == "1"


async def test_status_says_when_the_extension_is_older_than_the_server(bridge, vsc):
    assert "warning" not in await vsc.status()
    bridge.features = None
    assert "reload" in (await vsc.status())["warning"]
