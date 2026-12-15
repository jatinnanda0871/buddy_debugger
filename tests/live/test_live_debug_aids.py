"""Locals diffing, dprintf output, trace and triage against a real gdb."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from buddy_debugger.session import GdbError

pytestmark = pytest.mark.live

SOURCE = Path(__file__).parent / "debug_aids.cpp"
#: Without this clang leaves std::string's own members out of the debug info.
STANDALONE = ["-fstandalone-debug"]


def line_of(mark: str) -> int:
    for number, text in enumerate(SOURCE.read_text(encoding="utf-8").splitlines(), 1):
        if text.rstrip().endswith(f"// mark: {mark}"):
            return number
    raise AssertionError(f"no line marked {mark!r}")


def at(mark: str) -> str:
    return f"debug_aids.cpp:{line_of(mark)}"


@pytest.fixture(scope="module")
def aids_binary(cxx, gdb_path, tmp_path_factory) -> str:
    out = tmp_path_factory.mktemp("aids") / "debug_aids"
    built = subprocess.run(
        [cxx, "-g", "-O0", "-std=c++17", *STANDALONE, str(SOURCE), "-o", str(out)],
        capture_output=True, text=True,
    )
    if built.returncode != 0:
        pytest.skip(f"could not compile the target:\n{built.stderr[:600]}")
    return str(out)


def by_name(variables):
    return {v["name"]: v for v in variables}


# -- locals: structs, arrays and containers -----------------------------------


@pytest.fixture
async def in_containers(debugger, aids_binary):
    await debugger.start(binary=aids_binary)
    await debugger.set_breakpoint(at("containers"))
    stop = await debugger.run(args=["containers"], stop_at_main=False, timeout=60)
    assert stop["frame"]["func"].startswith("containers")
    return debugger, stop


async def test_first_stop_shows_compound_values_and_types(in_containers):
    _debugger, stop = in_containers
    variables = by_name(stop["variables"])
    assert variables["p"]["type"] == "Point"
    assert variables["p"]["value"] == "{x = 0x1, y = 0x2}"
    assert "before" in variables["s"]["value"]
    assert variables["n"]["type"] == "int"


async def test_stepping_reports_struct_array_and_container_changes(in_containers):
    debugger, _stop = in_containers
    await debugger.step("next")  # past `n = 0`
    seen = {}
    for name in ("p", "v", "s", "arr"):
        stop = await debugger.step("next")
        changed = by_name(stop["changed_variables"])
        assert list(changed) == [name], f"stepping over the change to {name}: {stop}"
        seen[name] = changed[name]
    assert seen["p"]["old"] == "{x = 0x1, y = 0x2}"
    assert seen["p"]["new"] == "{x = 0x2a, y = 0x2}"
    assert "0x7" in seen["v"]["new"]
    assert "before" in seen["s"]["old"] and "after" in seen["s"]["new"]


async def test_a_change_gdb_elides_is_not_claimed_as_unchanged(in_containers):
    """big[299] lies beyond the 200 elements gdb prints, so nobody compared it."""
    debugger, _stop = in_containers
    await debugger.step("next", count=5)
    stop = await debugger.step("next")  # big[299] = 1
    assert "big" in stop["partly_compared"]
    assert stop["unchanged_count"] + len(stop["partly_compared"]) == 6


async def test_frame_shows_compound_values(in_containers):
    debugger, _stop = in_containers
    frame = await debugger.select_frame(0)
    assert by_name(frame["variables"])["p"]["value"] == "{x = 0x1, y = 0x2}"


# -- dprintf ------------------------------------------------------------------


async def test_dprintf_output_comes_back_with_the_next_stop(debugger, aids_binary):
    await debugger.start(binary=aids_binary)
    await debugger.raw(f'dprintf {at("loop")},"i=%d total=%d\\n", i, total')
    await debugger.set_breakpoint(at("loop done"))
    stop = await debugger.run(stop_at_main=False, timeout=60)
    assert stop["dprintf_output"] == (
        "i=0 total=0\ni=1 total=0\ni=2 total=1\ni=3 total=5\ni=4 total=14\n"
    )
    # Delivered once.
    assert "dprintf_output" not in await debugger.program_output()


async def test_breakpoints_can_be_listed_next_to_a_dprintf(debugger, aids_binary):
    await debugger.start(binary=aids_binary)
    await debugger.raw(f'dprintf {at("loop")},"i=%d\\n", i')
    (only,) = (await debugger.list_breakpoints())["breakpoints"]
    assert only["type"] == "dprintf"


async def test_dprintf_output_does_not_include_gdbs_own_stop_text(debugger, aids_binary):
    """With nothing between the last hit and the crash, gdb's banner follows it directly."""
    await debugger.start(binary=aids_binary)
    await debugger.raw(f'dprintf {at("crash")},"about to crash %d\\n", before')
    stop = await debugger.run(args=["crash"], stop_at_main=False, timeout=60)
    assert stop["signal"] == "SIGSEGV"
    assert stop["dprintf_output"] == "about to crash 3\n"


# -- trace --------------------------------------------------------------------


@pytest.fixture
async def at_main(debugger, aids_binary):
    await debugger.start(binary=aids_binary)
    return debugger


async def breakpoints(debugger):
    return (await debugger.list_breakpoints())["breakpoints"]


async def test_trace_collects_a_table_and_ends_with_the_program(at_main):
    await at_main.run()
    result = await at_main.trace(at("loop"), ["i", "total", "p"])
    assert result["columns"] == ["thread", "i", "total", "p"]
    assert [row[1:3] for row in result["rows"]] == [
        ["0x0", "0x0"], ["0x1", "0x0"], ["0x2", "0x1"], ["0x3", "0x5"], ["0x4", "0xe"],
    ]
    assert result["rows"][2][3] == "{ x = 0x2, y = 0x4 }"  # one line per cell
    assert result["ended"] == "exited"
    assert "total=30" in result["stop"]["program_output"]
    assert await breakpoints(at_main) == []


async def test_trace_stops_at_the_last_wanted_hit(at_main):
    await at_main.run()
    result = await at_main.trace(at("loop"), ["i"], max_hits=2)
    assert (result["hits"], result["ended"]) == (2, "max_hits")
    assert result["stop"]["state"] == "stopped"
    assert (await at_main.evaluate("i"))["value"] == "0x1"
    assert await breakpoints(at_main) == []


async def test_trace_condition_and_a_bad_expression(at_main):
    await at_main.run()
    result = await at_main.trace(at("loop"), ["i", "nope", "accumulate(1)"], condition="i == 3")
    (row,) = result["rows"]
    assert row[1] == "0x3"
    assert "nope" in row[2] and row[2].startswith("<error")
    assert row[3].startswith("<error"), "a trace must not call functions in the program"


async def test_trace_ends_at_someone_elses_breakpoint(at_main):
    await at_main.run()
    other = await at_main.set_breakpoint(at("loop done"))
    result = await at_main.trace(at("loop"), ["i"])
    assert (result["hits"], result["ended"]) == (5, "other_stop")
    assert result["stop"]["breakpoint"] == other["breakpoint"]["number"]
    assert [b["number"] for b in await breakpoints(at_main)] == [other["breakpoint"]["number"]]


async def test_trace_counts_hits_shared_with_an_existing_breakpoint(at_main):
    """gdb reports only the first of two breakpoints at one address."""
    await at_main.run()
    await at_main.set_breakpoint(at("loop"))
    result = await at_main.trace(at("loop"), ["i"], max_hits=3)
    assert (result["hits"], result["ended"]) == (3, "max_hits")


async def test_trace_timeout_halts_the_program_and_cleans_up(at_main):
    await at_main.run(args=["spin"])
    result = await at_main.trace("accumulate", ["limit"], timeout=1)
    assert (result["hits"], result["ended"]) == (0, "timeout")
    assert result["stop"]["state"] == "stopped"
    assert await breakpoints(at_main) == []


async def test_a_cancelled_trace_leaves_no_breakpoint(at_main):
    await at_main.run(args=["spin"])
    task = asyncio.create_task(at_main.trace("accumulate", ["limit"], timeout=60))
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await breakpoints(at_main) == []
    assert (await at_main.status())["running"] is False


async def test_trace_before_run_says_so_and_cleans_up(at_main):
    with pytest.raises(GdbError, match="start it first"):
        await at_main.trace(at("loop"), ["i"])
    assert await breakpoints(at_main) == []


async def test_trace_of_an_unknown_location_fails(at_main):
    await at_main.run()
    with pytest.raises(GdbError, match="no_such_function"):
        await at_main.trace("no_such_function", ["i"])


# -- triage -------------------------------------------------------------------


def check_null_deref(result):
    assert result["fault"]["signal"] == "SIGSEGV"
    assert result["fault"]["address"] == "0x0"
    assert "null" in result["fault"]["note"]
    top, caller = result["backtrace"][:2]
    assert (top["func"], caller["func"]) == ("deref", "middle")
    assert by_name(top["variables"])["where"]["value"] == "0x0"
    assert by_name(caller["variables"])["origin"]["value"] == "{x = 0x3, y = 0x4}"
    assert any(l["current"] and "mark: crash" in l["text"] for l in result["source"]["lines"])
    assert {"rip", "rsp"} <= set(result["registers"]) or {"pc", "sp"} <= set(result["registers"])
    assert result["instruction"]
    assert "unavailable" not in result


async def test_triage_of_a_live_crash(at_main):
    await at_main.run(args=["crash"], stop_at_main=False)
    result = await at_main.triage()
    assert (result["reason"], result["signal"]) == ("signal-received", "SIGSEGV")
    check_null_deref(result)
    # The selected frame is the caller's business, not triage's to move.
    assert (await at_main.status())["frame"]["level"] == "0"


async def test_triage_keeps_the_selected_frame(at_main):
    await at_main.run(args=["crash"], stop_at_main=False)
    await at_main.select_frame(1)
    await at_main.triage()
    assert (await at_main.status())["frame"]["func"] == "middle"


async def test_triage_of_a_core_dump(at_main, aids_binary, tmp_path):
    await at_main.run(args=["crash"], stop_at_main=False)
    core = tmp_path / "target.core"
    await at_main.raw(f"generate-core-file {core}")
    assert os.path.exists(core)
    await at_main.load_core(aids_binary, str(core), session="post-mortem")
    result = await at_main.triage(session="post-mortem")
    assert result["core_file"] == str(core)
    check_null_deref(result)


async def test_triage_tells_a_sent_signal_from_a_fault(at_main):
    await at_main.run(args=["raise"], stop_at_main=False)
    result = await at_main.triage()
    assert "address" not in result["fault"]
    assert "raise" in result["fault"]["note"]
    # raise() is on top; the locals and source shown are from the program's own frame.
    assert any(f.get("func") == "main" and "variables" in f for f in result["backtrace"])


async def test_triage_without_a_program_says_so(at_main):
    with pytest.raises(GdbError, match="nothing to triage"):
        await at_main.triage()
