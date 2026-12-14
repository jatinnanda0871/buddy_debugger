"""Cross-architecture targets, target-side conditions and asynchronous control.

Driven against tests/fake_gdb.py and tests/fake_bridge.py; the same behaviour
against a real gdb-multiarch, QEMU and gdbserver is in
tests/live/test_live_remote.py. Covers:

* gdb_session connect -- `target remote` / `extended-remote` for embedded and
  cross targets (OpenOCD, gdbserver, QEMU), with a load/flash option;
* architecture / endian / sysroot for a gdb that is not debugging its own host,
  with a clear answer when the gdb was built for the host CPU only;
* breakpoint condition evaluation on the target (`condition_evaluation`);
* gdb_breakpoint delete;
* resuming without waiting (`wait_for_stop=false`), wait_stop, and an
  interrupt that still works when gdb's own interrupt does not stop the program.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

import buddy_debugger.session as session_module
import buddy_debugger.tools as tools_module
from buddy_debugger import mi, vscode_bridge
from buddy_debugger.server import TOOLS, VSCODE_TOOLS, build_server
from buddy_debugger.session import GdbError
from buddy_debugger.tools import Debugger
from buddy_debugger.vscode_bridge import VSCodeDebugger
from fake_bridge import FakeBridge
from fake_session import FakeGdbSession


@pytest.fixture
async def dbg(monkeypatch):
    monkeypatch.setattr(tools_module, "GdbSession", FakeGdbSession)
    debugger = Debugger(gdb_path="gdb")
    try:
        yield debugger
    finally:
        await debugger.shutdown_all()


@pytest.fixture
async def started(dbg):
    await dbg.start(binary=__file__)
    return dbg


def written(dbg: Debugger, session: str = "default") -> list[str]:
    return dbg.sessions[session].written


def sent_after(dbg: Debugger, marker: int) -> list[str]:
    return written(dbg)[marker:]


# == gdb_session connect =========================================================


async def test_connect_opens_a_session_and_halts_the_target(dbg):
    out = await dbg.connect("localhost:3333")
    assert "-target-select remote localhost:3333" in written(dbg)
    assert out["mode"] == "remote" and out["target"] == "localhost:3333"
    assert out["stop"]["state"] == "stopped"
    assert out["stop"]["frame"]["func"] == "_start"
    status = await dbg.status()
    assert status["remote_target"] == "localhost:3333"


async def test_connect_target_is_passed_unquoted(dbg):
    """-target-select hands its argument to `target` verbatim: quotes would break it."""
    await dbg.connect("192.168.7.2:2345")
    line = next(w for w in written(dbg) if w.startswith("-target-select"))
    assert '"' not in line


async def test_connect_extended_remote(dbg):
    out = await dbg.connect("localhost:2000", extended=True)
    assert "-target-select extended-remote localhost:2000" in written(dbg)
    assert out["mode"] == "extended-remote"


async def test_connect_refused_is_an_error_and_not_recorded(dbg):
    with pytest.raises(GdbError, match="Connection refused"):
        await dbg.connect("refused:1")
    assert dbg.sessions["default"].remote_target is None


async def test_connect_twice_is_refused(dbg):
    await dbg.connect("localhost:3333")
    with pytest.raises(ValueError, match="already connected"):
        await dbg.connect("localhost:4444")


@pytest.mark.parametrize(
    "target,match",
    [
        ("", "non-empty"),
        ("   ", "non-empty"),
        ("localhost:1\n-gdb-exit", "control"),
        ("localhost:1\r", "control"),
        ("x" * 2000, "limit"),
        (5, "string"),
        (None, "string"),
        (["localhost:1"], "string"),
    ],
)
async def test_connect_rejects_bad_targets_before_starting_gdb(dbg, target, match):
    with pytest.raises(ValueError, match=match):
        await dbg.connect(target)
    assert "default" not in dbg.sessions


async def test_connect_timeout_is_bounded(dbg):
    with pytest.raises(ValueError, match="timeout"):
        await dbg.connect("localhost:1", timeout=10**9)


async def test_connect_download_loads_the_binary(dbg):
    out = await dbg.connect("localhost:3333", binary=__file__, download=True)
    assert "-target-download" in written(dbg)
    assert out["download"]["load-size"] == "1024"
    # The binary is loaded before connecting, so gdb knows what to download.
    sent = written(dbg)
    assert sent.index(next(w for w in sent if w.startswith("-file-exec"))) < sent.index(
        next(w for w in sent if w.startswith("-target-select"))
    )


async def test_connect_download_without_a_binary_is_refused(dbg):
    with pytest.raises(ValueError, match="binary"):
        await dbg.connect("localhost:3333", download=True)


async def test_run_on_target_remote_points_at_continue(dbg):
    await dbg.connect("localhost:3333", binary=__file__)
    with pytest.raises(ValueError, match="continue"):
        await dbg.run()


async def test_run_on_extended_remote_is_allowed(dbg):
    await dbg.connect("localhost:2000", binary=__file__, extended=True)
    out = await dbg.run(timeout=5)
    assert out["state"] == "stopped"


async def test_stop_detaches_from_a_remote_target(dbg):
    await dbg.connect("localhost:3333")
    session = dbg.sessions["default"]
    out = await dbg.stop()
    assert out["action"] == "detached"
    assert "-target-detach" in session.written
    assert "-target-kill" not in session.written


async def test_stop_with_kill_kills_the_remote_program(dbg):
    await dbg.connect("localhost:3333")
    session = dbg.sessions["default"]
    out = await dbg.stop(kill=True)
    assert out["action"] == "killed"
    assert "-target-kill" in session.written


# == architecture / endian / sysroot ==========================================


async def test_start_with_an_architecture(dbg):
    out = await dbg.start(binary=__file__, architecture="arm")
    assert "-gdb-set architecture arm" in written(dbg)
    assert "architecture" in out


@pytest.mark.parametrize("arch", ["aarch64", "armv7", "i386:x86-64", "riscv:rv32", "auto"])
async def test_architecture_names_with_colons_and_digits(dbg, arch):
    await dbg.start(architecture=arch)
    assert f"-gdb-set architecture {arch}" in written(dbg)


async def test_unknown_architecture_explains_multiarch_and_cleans_up(dbg):
    with pytest.raises(ValueError) as caught:
        await dbg.start(architecture="mips64")
    message = str(caught.value)
    assert "gdb-multiarch" in message and "GDB_PATH" in message
    assert "aarch64" in message  # the list of names this gdb does know
    assert "default" not in dbg.sessions


@pytest.mark.parametrize(
    "arch",
    ["arm; shell rm -rf /", "arm\n-gdb-exit", "", " arm", "a" * 100, "arm arm", '"arm"', 5, True],
)
async def test_bad_architecture_values_are_refused(dbg, arch):
    with pytest.raises(ValueError, match="architecture"):
        await dbg.start(architecture=arch)
    assert "default" not in dbg.sessions


async def test_endian(dbg):
    out = await dbg.start(endian="big")
    assert "-gdb-set endian big" in written(dbg)
    assert out["endian"] == "big"


@pytest.mark.parametrize("endian", ["middle", "BIG", "", 1, "little-endian"])
async def test_bad_endian_is_refused(dbg, endian):
    with pytest.raises(ValueError, match="endian"):
        await dbg.start(endian=endian)


async def test_sysroot_with_spaces_goes_through_the_cli_unquoted(dbg):
    out = await dbg.start(sysroot="/opt/arm sysroot")
    assert any(w.startswith('-interpreter-exec console "set sysroot /opt/arm sysroot"') for w in written(dbg))
    assert out["sysroot"] == "/opt/arm sysroot"


@pytest.mark.parametrize("sysroot,match", [("", "non-empty"), ("/a\n/b", "control"), (7, "string")])
async def test_bad_sysroot_is_refused(dbg, sysroot, match):
    with pytest.raises(ValueError, match=match):
        await dbg.start(sysroot=sysroot)


async def test_connect_applies_the_architecture_before_connecting(dbg):
    await dbg.connect("localhost:3333", architecture="aarch64", sysroot="/srv/rootfs")
    sent = written(dbg)
    arch = sent.index("-gdb-set architecture aarch64")
    target = sent.index(next(w for w in sent if w.startswith("-target-select")))
    assert arch < target


async def test_start_passes_gdb_path_through(monkeypatch):
    seen = []

    class Recording(FakeGdbSession):
        def __init__(self, gdb_path="gdb", **kwargs):
            seen.append(gdb_path)
            super().__init__(gdb_path, **kwargs)

    monkeypatch.setattr(tools_module, "GdbSession", Recording)
    debugger = Debugger(gdb_path="gdb")
    try:
        await debugger.connect("localhost:3333", gdb_path="arm-none-eabi-gdb")
    finally:
        await debugger.shutdown_all()
    assert seen == ["arm-none-eabi-gdb"]


# == condition evaluation =======================================================


async def test_target_condition_evaluation_on_a_remote_target(dbg):
    await dbg.connect("localhost:3333", binary=__file__)
    out = await dbg.set_breakpoint("main", condition="i == 3", condition_evaluation="target")
    assert "-gdb-set breakpoint condition-evaluation target" in written(dbg)
    assert out["condition_evaluation"] == "target"
    assert "condition_evaluation_warning" not in out
    # Not inserted yet: the note says when it moves to the target, not that it failed.
    assert "next continue" in out["note"] and "cannot" not in out["note"]
    await dbg.cont(wait_for_stop=False)
    await dbg.interrupt(timeout=5)
    listing = await dbg.list_breakpoints()
    assert listing["breakpoints"][0]["evaluated-by"] == "target"


async def test_target_condition_evaluation_falls_back_with_a_warning(started):
    out = await started.set_breakpoint("main", condition="i == 3", condition_evaluation="target")
    assert "does not support" in out["condition_evaluation_warning"]
    assert out["condition_evaluated_by"] == "host"
    assert "cannot evaluate" in out["note"]


@pytest.mark.parametrize("mode", ["auto", "host"])
async def test_host_and_auto_modes(started, mode):
    out = await started.set_breakpoint("main", condition="x > 1", condition_evaluation=mode)
    assert out["condition_evaluation"] == mode
    assert "note" not in out


@pytest.mark.parametrize("mode", ["TARGET", "both", "", "target\n", 1, True, ["target"]])
async def test_bad_condition_evaluation_writes_nothing(started, mode):
    before = len(written(started))
    with pytest.raises(ValueError, match="condition_evaluation"):
        await started.set_breakpoint("main", condition="x", condition_evaluation=mode)
    assert written(started)[before:] == []


async def test_modify_can_change_only_condition_evaluation(dbg):
    await dbg.connect("localhost:3333", binary=__file__)
    await dbg.set_breakpoint("main", condition="i == 3")
    out = await dbg.modify_breakpoint(1, condition_evaluation="target")
    assert out["condition_evaluation"] == "target"


async def test_list_reports_the_condition_evaluation_mode(started):
    await started.set_breakpoint("main", condition="i", condition_evaluation="host")
    out = await started.list_breakpoints()
    assert out["condition_evaluation"] == "host"


# == delete ======================================================================


async def test_delete_removes_the_breakpoint(started):
    await started.set_breakpoint("main")
    assert await started.delete_breakpoint(1) == {"deleted": 1}
    assert "-break-delete 1" in written(started)
    assert (await started.list_breakpoints())["breakpoints"] == []


async def test_delete_accepts_a_numeric_string(started):
    await started.set_breakpoint("main")
    assert (await started.delete_breakpoint("1"))["deleted"] == 1


async def test_deleting_a_missing_breakpoint_is_an_error(started):
    with pytest.raises(GdbError, match="No breakpoint number 7"):
        await started.delete_breakpoint(7)


# == resuming without waiting ====================================================


async def test_continue_without_waiting_returns_at_once(started):
    await started.run(timeout=5)
    began = time.monotonic()
    out = await started.cont(wait_for_stop=False, timeout=60)
    assert time.monotonic() - began < 5
    assert out["state"] == "running"
    assert "interrupt" in out["note"] and "wait_stop" in out["note"]
    assert started.sessions["default"].running


async def test_interrupt_after_a_continue_without_waiting(started):
    await started.run(timeout=5)
    await started.cont(wait_for_stop=False)
    out = await started.interrupt()
    assert out["state"] == "stopped"
    assert out["signal"] == "SIGINT"


async def test_wait_stop_times_out_while_still_running(started):
    await started.run(timeout=5)
    await started.cont(wait_for_stop=False)
    out = await started.wait_stop(timeout=0.3)
    assert out["state"] == "running"


async def test_wait_stop_returns_a_stop_that_already_happened(started):
    out = await started.run(wait_for_stop=False)
    assert out["state"] == "running"
    await asyncio.sleep(0.3)  # the fake stops at main after 50 ms
    out = await started.wait_stop(timeout=5)
    assert out["state"] == "stopped" and out["reason"] == "breakpoint-hit"


async def test_wait_stop_does_not_replay_an_interrupt_stop(started):
    await started.run(timeout=5)
    await started.cont(wait_for_stop=False)
    await started.interrupt()
    began = time.monotonic()
    out = await started.wait_stop(timeout=10)
    assert time.monotonic() - began < 2
    assert "not running" in out["note"]


async def test_wait_stop_when_nothing_is_running(started):
    out = await started.wait_stop(timeout=10)
    assert "not running" in out["note"]


async def test_interrupt_when_not_running_says_so(started):
    await started.run(timeout=5)
    out = await started.interrupt()
    assert "not running" in out["note"]


@pytest.mark.parametrize("timeout", [-1, float("nan"), 10**9, "5", True])
async def test_interrupt_and_wait_stop_timeouts_are_bounded(started, timeout):
    with pytest.raises(ValueError, match="timeout"):
        await started.interrupt(timeout=timeout)
    with pytest.raises(ValueError, match="timeout"):
        await started.wait_stop(timeout=timeout)


async def test_run_records_the_inferior_pid(started):
    await started.run(timeout=5)
    assert started.sessions["default"].inferior_pid == 4242


async def test_interrupt_falls_back_to_signalling_the_program(started, monkeypatch):
    """gdb acknowledges -exec-interrupt but the program keeps running."""
    gdb = started.sessions["default"]
    await started.run(timeout=5)
    await started.evaluate("@@deafinterrupt")
    await started.cont(wait_for_stop=False)
    signalled = []

    def fake_signal(self):
        signalled.append(self.inferior_pid)
        record = mi.parse_line('*stopped,reason="signal-received",signal-name="SIGINT",thread-id="1"')
        self._dispatch(record)
        return True

    monkeypatch.setattr(session_module.GdbSession, "_signal_inferior", fake_signal)
    out = await started.interrupt(timeout=10)
    assert signalled == [4242]
    assert out["state"] == "stopped"
    assert gdb.running is False


async def test_interrupt_without_a_fallback_reports_the_timeout(started, monkeypatch):
    await started.run(timeout=5)
    await started.evaluate("@@deafinterrupt")
    await started.cont(wait_for_stop=False)
    monkeypatch.setattr(session_module.GdbSession, "_signal_inferior", lambda self: False)
    began = time.monotonic()
    out = await started.interrupt(timeout=1)
    assert time.monotonic() - began < 5
    assert out["state"] == "running"
    assert "did not stop" in out["note"]


async def test_a_remote_target_is_never_signalled_locally(dbg, monkeypatch):
    await dbg.connect("localhost:3333")
    gdb = dbg.sessions["default"]
    kills = []
    monkeypatch.setattr(session_module.os, "kill", lambda *a: kills.append(a))
    monkeypatch.setattr(session_module, "_debug_break_process", lambda pid: kills.append(pid) or True)
    assert gdb.inferior_pid == 42  # reported by the remote side
    assert gdb._signal_inferior() is False
    assert kills == []


async def test_a_local_program_is_signalled_the_platform_way(started, monkeypatch):
    await started.run(timeout=5)
    gdb = started.sessions["default"]
    calls = []
    monkeypatch.setattr(session_module.os, "kill", lambda *a: calls.append(("kill", *a)))
    monkeypatch.setattr(session_module, "_debug_break_process", lambda pid: calls.append(("break", pid)) or True)
    assert gdb._signal_inferior() is True
    if os.name == "nt":
        assert calls == [("break", 4242)]
    else:
        assert calls == [("kill", 4242, signal.SIGINT)]


async def test_no_pid_no_signal(started):
    gdb = started.sessions["default"]
    gdb.inferior_pid = None
    gdb.attached_pid = None
    assert gdb._signal_inferior() is False


@pytest.mark.parametrize("pid", ["0", "-1", "abc", "99999999999", "", "4.2"])
async def test_junk_pids_from_gdb_are_ignored(started, pid):
    gdb = started.sessions["default"]
    gdb.inferior_pid = None
    gdb._dispatch(mi.parse_line(f'=thread-group-started,id="i1",pid="{pid}"'))
    assert gdb.inferior_pid is None


async def test_thread_group_exit_forgets_the_pid(started):
    await started.run(timeout=5)
    gdb = started.sessions["default"]
    gdb._dispatch(mi.parse_line('=thread-group-exited,id="i1",exit-code="0"'))
    assert gdb.inferior_pid is None


# == the tool surface =============================================================


def _schema(tools, name):
    return next(t for t in tools if t.name == name).inputSchema


def test_schema_exposes_the_new_operations():
    session = _schema(TOOLS, "gdb_session")
    assert "connect" in session["properties"]["operation"]["enum"]
    for field in ("target", "extended", "download", "architecture", "endian", "sysroot", "gdb_path"):
        assert field in session["properties"], field
    assert session["properties"]["endian"]["enum"] == ["auto", "little", "big"]

    exec_ = _schema(TOOLS, "gdb_exec")
    assert "wait_stop" in exec_["properties"]["operation"]["enum"]
    assert exec_["properties"]["wait_for_stop"]["type"] == "boolean"

    bp = _schema(TOOLS, "gdb_breakpoint")
    assert bp["properties"]["condition_evaluation"]["enum"] == ["auto", "host", "target"]

    vexec = _schema(VSCODE_TOOLS, "vsc_exec")
    assert vexec["properties"]["wait_for_stop"]["type"] == "boolean"
    vbp = _schema(VSCODE_TOOLS, "vsc_breakpoint")
    assert "id" in vbp["properties"]["breakpoints"]["items"]["properties"]


def test_memory_help_is_not_x86_only():
    memory = _schema(TOOLS, "gdb_inspect")["properties"]["operation"]["description"]
    assert "ARM" in memory


async def test_connect_and_async_through_the_mcp_surface(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_module, "GdbSession", FakeGdbSession)
    monkeypatch.setattr(vscode_bridge, "BRIDGE_DIR", str(tmp_path / "none"))
    server = build_server(Debugger(gdb_path=sys.executable), VSCodeDebugger())

    async def call(client, name, **args):
        result = await client.call_tool(name, args)
        return result.isError, json.loads(result.content[0].text)

    async with create_connected_server_and_client_session(server) as client:
        err, out = await call(client, "gdb_session", operation="connect", target="localhost:3333",
                              binary=__file__, architecture="arm")
        assert not err and out["mode"] == "remote", out
        err, out = await call(client, "gdb_breakpoint", operation="set", location="main",
                              condition="i == 3", condition_evaluation="target")
        assert not err and out["condition_evaluation"] == "target" and "next continue" in out["note"], out
        err, out = await call(client, "gdb_exec", operation="continue", wait_for_stop=False)
        assert not err and out["state"] == "running", out
        err, out = await call(client, "gdb_exec", operation="interrupt", timeout=5)
        assert not err and out["state"] == "stopped", out
        err, out = await call(client, "gdb_exec", operation="wait_stop", timeout=1)
        assert not err and "not running" in out["note"], out
        err, out = await call(client, "gdb_breakpoint", operation="delete", number=1)
        assert not err and out == {"deleted": 1}, out
        err, out = await call(client, "gdb_exec", operation="run")
        assert err and "continue" in out["error"], out
        err, out = await call(client, "gdb_session", operation="stop")
        assert not err and out["action"] == "detached", out
        err, out = await call(client, "gdb_session", operation="start", architecture="bogus")
        assert err and "gdb-multiarch" in out["error"], out
        err, out = await call(client, "gdb_exec", operation="step", wait_for_stop=False)
        assert err, out  # steps always wait; the field is refused, not ignored


# == the VS Code side ==============================================================


@pytest.fixture
async def bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(vscode_bridge, "BRIDGE_DIR", str(tmp_path / "bridges"))
    os.makedirs(vscode_bridge.BRIDGE_DIR, exist_ok=True)
    fake = FakeBridge()
    await fake.start()
    with open(os.path.join(vscode_bridge.BRIDGE_DIR, f"{os.getpid()}.json"), "w") as fh:
        json.dump(fake.discovery_info(), fh)
    fake.add_session()
    fake.dap_responses.update(
        {
            "continue": {"allThreadsContinued": True},
            "next": {},
            "pause": {},
            "threads": {"threads": [{"id": 1, "name": "main"}]},
            "stackTrace": {"stackFrames": []},
        }
    )
    try:
        yield fake
    finally:
        await fake.stop()


async def test_vsc_continue_without_waiting(bridge):
    bridge.set_stopped()
    began = time.monotonic()
    out = await VSCodeDebugger().resume("continue", wait_for_stop=False, timeout=60)
    assert time.monotonic() - began < 5
    assert out["state"] == "running" and "pause" in out["note"]
    assert bridge.dap_calls == [("continue", {"threadId": 1})]


async def test_vsc_step_without_waiting(bridge):
    bridge.set_stopped()
    out = await VSCodeDebugger().resume("next", wait_for_stop=False)
    assert out["state"] == "running"


async def test_vsc_pause_on_a_stopped_program_returns_at_once(bridge):
    bridge.set_stopped()
    began = time.monotonic()
    out = await VSCodeDebugger().resume("pause", timeout=30)
    assert time.monotonic() - began < 5
    assert "already stopped" in out["note"]
    assert not any(c == "pause" for c, _ in bridge.dap_calls)


async def test_vsc_pause_still_asks_an_older_bridge(bridge):
    """An older bridge's `stopped` flag goes stale after a continue: do not trust it."""
    bridge.features = None
    bridge.set_stopped()

    async def stop_soon():
        await asyncio.sleep(0.2)
        bridge.set_stopped()

    task = asyncio.create_task(stop_soon())
    out = await VSCodeDebugger().resume("pause", timeout=5)
    await task
    assert any(c == "pause" for c, _ in bridge.dap_calls)
    assert out["state"] == "stopped"


async def test_vsc_pause_on_a_running_program_pauses(bridge):
    bridge.sessions[0]["threadId"] = 1

    async def stop_soon():
        await asyncio.sleep(0.2)
        bridge.set_stopped(reason="pause")

    task = asyncio.create_task(stop_soon())
    out = await VSCodeDebugger().resume("pause", timeout=5)
    await task
    assert ("pause", {"threadId": 1}) in bridge.dap_calls
    assert out["state"] == "stopped" and out["reason"] == "pause"


async def test_vsc_breakpoint_delete_reports_what_it_removed(bridge):
    vsc = VSCodeDebugger()
    await vsc.set_breakpoints([{"file": "/p/a.c", "line": 3}], action="add")
    out = await vsc.set_breakpoints(
        [{"file": "/p/a.c", "line": 3}, {"file": "/p/a.c", "line": 9}], action="remove"
    )
    assert out["removed"] == 1
    assert out["notFound"] == [{"file": "/p/a.c", "line": 9}]
    assert out["breakpoints"] == []
