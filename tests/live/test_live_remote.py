"""Remote and cross-architecture debugging, and asynchronous control, for real.

* 32-bit ARM and AArch64 programs run under qemu-user's gdbstub (`qemu-arm -g
  PORT`), which stands in for a board behind OpenOCD or gdbserver, debugged
  with gdb-multiarch through gdb_session(operation='connect').
* Target-side breakpoint conditions against a real gdbserver.
* Resume-without-waiting, wait_stop and interrupt against a real gdb.
* Breakpoint deletion.

Every group skips on its own when its tools are missing: gdb-multiarch,
qemu-arm / qemu-aarch64 (or the -static builds), the cross linkers
arm-linux-gnueabihf-ld / aarch64-linux-gnu-ld, gdbserver, and clang.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest
from _helpers import find_cxx

pytestmark = pytest.mark.live

HERE = Path(__file__).parent
CROSS_SOURCE = HERE / "cross_target.c"

#: arch -> (clang --target, linker, qemu candidates, a register only that CPU has,
#: what `show architecture` reports)
CROSS = {
    "arm": ("armv7a-linux-gnueabihf", "arm-linux-gnueabihf-ld", ("qemu-arm-static", "qemu-arm"), "r0", "arm"),
    "aarch64": ("aarch64-linux-gnu", "aarch64-linux-gnu-ld", ("qemu-aarch64-static", "qemu-aarch64"), "x0", "aarch64"),
}


def _which(*names: str) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def _line_of(path: Path, marker: str) -> int:
    for number, text in enumerate(path.read_text().splitlines(), start=1):
        if marker in text:
            return number
    raise AssertionError(f"{marker} not in {path}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _listening(port: int) -> bool:
    """Whether something listens on `port`, without connecting to it.

    A probe connection is not harmless: qemu-user's gdbstub and gdbserver
    --once serve exactly one connection, and treat the probe as that one.
    """
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) > 3 and fields[3] == "0A" and int(fields[1].rsplit(":", 1)[1], 16) == port:
                return True
    return False


def _wait_listening(port: int, proc: subprocess.Popen, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"the stub exited early with {proc.returncode}")
        if _listening(port):
            return
        time.sleep(0.05)
    raise RuntimeError(f"nothing listened on port {port}")


@pytest.fixture(scope="session")
def gdb_multiarch() -> str:
    found = _which("gdb-multiarch")
    if found is None:
        pytest.skip("gdb-multiarch is not installed")
    return found


@pytest.fixture(scope="session")
def clang() -> str:
    found = find_cxx()
    if found is None:
        pytest.skip("no clang on PATH")
    return found


@pytest.fixture(scope="session")
def cross_binaries(clang, tmp_path_factory) -> dict[str, str]:
    """The cross target, built for every architecture whose linker is here."""
    out_dir = tmp_path_factory.mktemp("cross")
    built: dict[str, str] = {}
    for arch, (triple, linker, _qemu, _reg, _name) in CROSS.items():
        ld = _which(linker)
        if ld is None:
            continue
        obj, elf = out_dir / f"{arch}.o", out_dir / f"{arch}.elf"
        compiled = subprocess.run(
            [clang, "-x", "c", f"--target={triple}", "-g", "-O0", "-ffreestanding",
             "-fno-stack-protector", "-c", str(CROSS_SOURCE), "-o", str(obj)],
            capture_output=True, text=True,
        )
        if compiled.returncode != 0:
            continue
        linked = subprocess.run([ld, "-static", "-e", "_start", str(obj), "-o", str(elf)],
                                capture_output=True, text=True)
        if linked.returncode == 0:
            built[arch] = str(elf)
    return built


@pytest.fixture
def qemu_target(cross_binaries):
    """Start one program under qemu-user's gdbstub; yields (port, elf)."""
    procs: list[subprocess.Popen] = []

    def start(arch: str) -> tuple[int, str]:
        elf = cross_binaries.get(arch)
        if elf is None:
            pytest.skip(f"cannot build for {arch} (no {CROSS[arch][1]})")
        qemu = _which(*CROSS[arch][2])
        if qemu is None:
            pytest.skip(f"no {' or '.join(CROSS[arch][2])}")
        port = _free_port()
        proc = subprocess.Popen([qemu, "-g", str(port), elf],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(proc)
        _wait_listening(port, proc)
        return port, elf

    yield start
    for proc in procs:
        proc.kill()
        proc.wait(timeout=10)


@pytest.fixture
async def debugger():
    from buddy_debugger.tools import Debugger

    dbg = Debugger()
    try:
        yield dbg
    finally:
        await dbg.shutdown_all()


# == cross-architecture over a remote stub ======================================


@pytest.mark.parametrize("arch", sorted(CROSS))
async def test_cross_target_breakpoint_condition_and_state(debugger, gdb_multiarch, qemu_target, arch):
    port, elf = qemu_target(arch)
    out = await debugger.connect(f"localhost:{port}", binary=elf, gdb_path=gdb_multiarch)
    assert out["stop"]["state"] == "stopped", out
    assert CROSS[arch][4] in out["architecture"], out

    loop = _line_of(CROSS_SOURCE, "LOOP_LINE")
    await debugger.set_breakpoint(f"cross_target.c:{loop}", condition="i == 3")
    stop = await debugger.cont(timeout=30)
    assert stop["state"] == "stopped" and stop["reason"] == "breakpoint-hit", stop
    assert (await debugger.evaluate("i"))["value"] == "0x3"

    registers = (await debugger.registers())["registers"]
    assert {"pc", "sp", CROSS[arch][3]} <= set(registers), sorted(registers)[:20]

    memory = await debugger.read_memory("&big_value", count=1, word_size=4)
    assert memory["rows"][0]["data"][0] == "0x12345678", memory

    frames = (await debugger.backtrace())["frames"]
    assert frames[0]["func"] == "main"
    assert (await debugger.disassemble(count=4))["instructions"]

    # Deleted, so the next continue runs into spin() instead of stopping here.
    await debugger.delete_breakpoint(1)
    assert (await debugger.list_breakpoints())["breakpoints"] == []

    # Asynchronous control on a remote board: resume, check, halt.
    running = await debugger.cont(wait_for_stop=False)
    assert running["state"] == "running"
    still = await debugger.wait_stop(timeout=0.5)
    assert still["state"] == "running"
    # qemu-user's gdbstub ignores gdb's interrupt packet (real boards behind
    # OpenOCD or gdbserver honour it -- see the gdbserver test below), so
    # here the requirement is an honest answer within the timeout.
    began = time.monotonic()
    halted = await debugger.interrupt(timeout=3)
    assert time.monotonic() - began < 10
    if halted["state"] == "stopped":
        assert int((await debugger.evaluate("counter"))["value"], 16) > 0
    else:
        assert "did not stop" in halted["note"], halted

    out = await debugger.stop()
    assert out["action"] == "detached"


async def test_architecture_can_be_forced(debugger, gdb_multiarch):
    out = await debugger.start(gdb_path=gdb_multiarch, architecture="armv7")
    assert "armv7" in out["architecture"]


async def test_host_only_gdb_names_the_fix(debugger):
    plain = shutil.which("gdb")
    if plain is None:
        pytest.skip("gdb is not installed")
    probe = subprocess.run([plain, "-nx", "-batch", "-ex", "set architecture aarch64"],
                           capture_output=True, text=True)
    if "Undefined item" not in probe.stderr + probe.stdout:
        pytest.skip("this gdb already supports aarch64")
    with pytest.raises(ValueError, match="gdb-multiarch") as caught:
        await debugger.start(architecture="aarch64")
    assert "i386" in str(caught.value)  # what this gdb does support
    assert "default" not in debugger.sessions


# == target-side breakpoint conditions =============================================

LOOP_PROGRAM = """\
int main(void) {
    int total = 0;
    for (int i = 0; i < 10; i++) {
        total += i; /* HERE */
    }
    return total;
}
"""


@pytest.fixture
def gdbserver_target(clang, tmp_path):
    gdbserver = _which("gdbserver")
    if gdbserver is None:
        pytest.skip("gdbserver is not installed")
    source = tmp_path / "loop.c"
    source.write_text(LOOP_PROGRAM)
    program = tmp_path / "loop"
    built = subprocess.run([clang, "-x", "c", "-g", "-O0", str(source), "-o", str(program)],
                           capture_output=True, text=True)
    if built.returncode != 0:
        pytest.skip(f"could not compile: {built.stderr[:300]}")
    port = _free_port()
    proc = subprocess.Popen([gdbserver, "--once", f"localhost:{port}", str(program)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_listening(port, proc)
        yield port, str(program), _line_of(source, "HERE")
    finally:
        proc.kill()
        proc.wait(timeout=10)


async def test_conditions_are_evaluated_on_gdbserver(debugger, gdbserver_target):
    port, program, line = gdbserver_target
    await debugger.connect(f"localhost:{port}", binary=program)
    out = await debugger.set_breakpoint(f"loop.c:{line}", condition="i == 7",
                                        condition_evaluation="target")
    assert "condition_evaluation_warning" not in out, out
    assert "next continue" in out.get("note", "next continue"), out

    stop = await debugger.cont(timeout=30)
    assert stop["reason"] == "breakpoint-hit", stop
    assert (await debugger.evaluate("i"))["value"] == "0x7"
    listing = await debugger.list_breakpoints()
    assert listing["condition_evaluation"] == "target"
    assert listing["breakpoints"][0]["evaluated-by"] == "target", listing
    # Evaluated on the target, the seven false hits never reached gdb.
    assert listing["breakpoints"][0]["times"] == "1"


async def test_target_mode_without_a_capable_target_warns(debugger, target_binary):
    await debugger.start(binary=target_binary)
    out = await debugger.set_breakpoint("parse_header", condition="limit > 0",
                                        condition_evaluation="target")
    assert "does not support" in out["condition_evaluation_warning"]
    assert out["condition_evaluated_by"] == "host"
    stop = await debugger.run(stop_at_main=False, timeout=60)
    assert stop["reason"] == "breakpoint-hit"


async def test_async_interrupt_on_a_remote_target(debugger, clang, tmp_path):
    gdbserver = _which("gdbserver")
    if gdbserver is None:
        pytest.skip("gdbserver is not installed")
    source = tmp_path / "spin.c"
    source.write_text(SPIN_PROGRAM)
    program = tmp_path / "spin"
    built = subprocess.run([clang, "-x", "c", "-g", "-O0", str(source), "-o", str(program)],
                           capture_output=True, text=True)
    if built.returncode != 0:
        pytest.skip(f"could not compile: {built.stderr[:300]}")
    port = _free_port()
    proc = subprocess.Popen([gdbserver, "--once", f"localhost:{port}", str(program)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_listening(port, proc)
        await debugger.connect(f"localhost:{port}", binary=str(program))
        # Get past the dynamic loader first, which over gdbserver can take
        # longer than the spin below on a loaded machine.
        await debugger.set_breakpoint("main", temporary=True)
        assert (await debugger.cont(timeout=60))["reason"] == "breakpoint-hit"
        assert (await debugger.cont(wait_for_stop=False))["state"] == "running"
        assert (await debugger.wait_stop(timeout=0.5))["state"] == "running"
        halted = await debugger.interrupt(timeout=10)
        assert halted["state"] == "stopped", halted
        assert int((await debugger.evaluate("counter"))["value"], 16) > 0
        await debugger.set_variable("keep_going", "0", allow_writes=True)
        done = await debugger.cont(timeout=30)
        assert done["state"] == "exited", done
    finally:
        proc.kill()
        proc.wait(timeout=10)


# == asynchronous control, natively ==================================================

SPIN_PROGRAM = """\
volatile int keep_going = 1;
volatile unsigned long counter = 0;
int main(void) {
    while (keep_going) {
        counter++;
    }
    return 7;
}
"""


@pytest.fixture
def spin_binary(clang, gdb_path, tmp_path) -> str:
    source = tmp_path / "spin.c"
    source.write_text(SPIN_PROGRAM)
    program = tmp_path / "spin"
    built = subprocess.run([clang, "-x", "c", "-g", "-O0", str(source), "-o", str(program)],
                           capture_output=True, text=True)
    if built.returncode != 0:
        pytest.skip(f"could not compile: {built.stderr[:300]}")
    return str(program)


async def test_run_without_waiting_then_interrupt(debugger, spin_binary):
    await debugger.start(binary=spin_binary)
    out = await debugger.run(stop_at_main=False, wait_for_stop=False)
    assert out["state"] == "running"
    assert debugger.sessions["default"].inferior_pid

    assert (await debugger.wait_stop(timeout=0.5))["state"] == "running"
    status = await debugger.status()
    assert status["state"] == "running"

    halted = await debugger.interrupt(timeout=10)
    assert halted["state"] == "stopped", halted
    assert halted["signal"] in ("SIGINT", "0"), halted

    await debugger.set_variable("keep_going", "0", allow_writes=True)
    done = await debugger.cont(timeout=30)
    assert done["state"] == "exited" and done["exit_code"] in ("07", "7", "0x7"), done


async def test_signal_fallback_halts_a_real_program(debugger, spin_binary, monkeypatch):
    """When -exec-interrupt cannot be used, SIGINT to the inferior still halts it."""
    from buddy_debugger import session as session_module

    await debugger.start(binary=spin_binary)
    await debugger.run(stop_at_main=False, wait_for_stop=False)
    gdb = debugger.sessions["default"]
    real_send = session_module.GdbSession.send

    async def refuse_interrupt(self, command, **kwargs):
        if command.startswith("-exec-interrupt"):
            raise session_module.GdbError("interrupt unavailable", command)
        return await real_send(self, command, **kwargs)

    monkeypatch.setattr(session_module.GdbSession, "send", refuse_interrupt)
    halted = await debugger.interrupt(timeout=10)
    assert halted["state"] == "stopped", halted
    assert gdb.running is False


async def test_deleted_breakpoint_does_not_stop_the_program(debugger, target_binary):
    await debugger.start(binary=target_binary)
    await debugger.set_breakpoint("parse_header")
    number = int((await debugger.list_breakpoints())["breakpoints"][0]["number"])
    assert (await debugger.delete_breakpoint(number)) == {"deleted": number}
    out = await debugger.run(stop_at_main=False, timeout=60)
    assert out["state"] == "exited", out
