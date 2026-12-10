"""Negative tests for the Debugger (gdb_*) layer: hostile and nonsensical input.

What every tool argument has in common is that it ends up inside a GDB/MI
command line. These tests pin, per argument:

* quoting -- spaces, quotes and backslashes reach gdb intact (verified against
  real gdb 15.1 in tests/live/test_live_gdb.py), so a Windows path or a string
  literal in a condition cannot change what gdb parses;
* control characters -- a newline would split one command into two, so it is
  refused before anything is written to gdb;
* bounds -- counts and timeouts that would make a single request effectively
  endless (a billion steps, an infinite wait) are refused up front.
"""

from __future__ import annotations

import asyncio
import math
import os

import pytest

import buddy_debugger.tools as tools_module
from buddy_debugger.tools import Debugger
from fake_session import FakeGdbSession


@pytest.fixture
async def dbg(monkeypatch):
    monkeypatch.setattr(tools_module, "GdbSession", FakeGdbSession)
    debugger = Debugger(gdb_path="gdb")
    await debugger.start(binary=__file__)
    try:
        yield debugger
    finally:
        await debugger.shutdown_all()


def written(dbg: Debugger, session: str = "default") -> list[str]:
    return dbg.sessions[session].written


def clear(dbg: Debugger, session: str = "default") -> None:
    dbg.sessions[session].written.clear()


# -- quoting --------------------------------------------------------------------

AWKWARD = [
    ("spaces", "a b  c", '"a b  c"'),
    ("double quote", 'say "hi"', '"say \\"hi\\""'),
    ("backslash", "C:\\dir\\file.c", '"C:\\\\dir\\\\file.c"'),
    ("trailing backslash", "x\\", '"x\\\\"'),
    ("quote and backslash", '\\"', '"\\\\\\""'),
    ("unicode", "λ_ключ_😀", '"λ_ключ_😀"'),
    ("mi option lookalike", "-gdb-exit", '"-gdb-exit"'),
    ("token lookalike", "12^done", '"12^done"'),
    ("tab", "a\tb", '"a\tb"'),
]


@pytest.mark.parametrize("label,value,quoted", AWKWARD, ids=[a[0] for a in AWKWARD])
async def test_breakpoint_location_is_quoted(dbg, label, value, quoted):
    clear(dbg)
    await dbg.set_breakpoint(value)
    assert written(dbg)[-1].endswith(quoted)


@pytest.mark.parametrize("label,value,quoted", AWKWARD, ids=[a[0] for a in AWKWARD])
async def test_breakpoint_condition_is_quoted(dbg, label, value, quoted):
    clear(dbg)
    await dbg.set_breakpoint("main", condition=value)
    assert f"-c {quoted}" in written(dbg)[-1]


@pytest.mark.parametrize("label,value,quoted", AWKWARD, ids=[a[0] for a in AWKWARD])
async def test_modified_condition_is_quoted(dbg, label, value, quoted):
    await dbg.set_breakpoint("main")
    clear(dbg)
    await dbg.modify_breakpoint(1, condition=value)
    assert f"-break-condition 1 {quoted}" in written(dbg)


@pytest.mark.parametrize("label,value,quoted", AWKWARD, ids=[a[0] for a in AWKWARD])
async def test_eval_expression_is_quoted(dbg, label, value, quoted):
    clear(dbg)
    await dbg.evaluate(value)
    assert f"-data-evaluate-expression {quoted}" in written(dbg)


@pytest.mark.parametrize("label,value,quoted", AWKWARD, ids=[a[0] for a in AWKWARD])
async def test_memory_address_is_quoted(dbg, label, value, quoted):
    clear(dbg)
    await dbg.read_memory(value, count=4, word_size=4)
    assert any(w.startswith(f"-data-read-memory {quoted} ") for w in written(dbg))


@pytest.mark.parametrize("label,value,quoted", AWKWARD, ids=[a[0] for a in AWKWARD])
async def test_globals_pattern_is_quoted(dbg, label, value, quoted):
    clear(dbg)
    await dbg.list_globals(pattern=value)
    assert any(f"--name {quoted}" in w for w in written(dbg))


@pytest.mark.parametrize("label,value,quoted", AWKWARD, ids=[a[0] for a in AWKWARD])
async def test_disassemble_location_is_quoted(dbg, label, value, quoted):
    clear(dbg)
    await dbg.disassemble(location=value)
    assert any(w.startswith(f"-data-disassemble -a {quoted} ") for w in written(dbg))


async def test_windows_binary_path_survives_quoting(dbg, tmp_path):
    # `"` cannot appear in a Windows file name; there the separators are the
    # backslashes that need escaping.
    name = "plain" if os.name == "nt" else 'quote"and\\backslash'
    odd = tmp_path / "dir with space" / name
    odd.mkdir(parents=True, exist_ok=True)
    target = odd / "prog.exe"
    target.write_bytes(b"")
    clear(dbg)
    await dbg.load_binary(str(target))
    sent = next(w for w in written(dbg) if w.startswith("-file-exec-and-symbols"))
    expected = str(target).replace("\\", "\\\\").replace('"', '\\"')
    assert sent == f'-file-exec-and-symbols "{expected}"'


# -- control characters ---------------------------------------------------------------

CONTROL = ["\n", "\r", "\r\n", "\x00", "\x1b", "\x7f", "\x0b", "\x0c"]
CONTROL_IDS = ["LF", "CR", "CRLF", "NUL", "ESC", "DEL", "VT", "FF"]


def _calls(dbg: Debugger, bad: str):
    """Every Debugger call whose string argument is interpolated into MI/CLI."""
    return {
        "breakpoint location": lambda: dbg.set_breakpoint(f"main{bad}-gdb-exit"),
        "breakpoint condition": lambda: dbg.set_breakpoint("main", condition=f"1{bad}2"),
        "modify condition": lambda: dbg.modify_breakpoint(1, condition=f"1{bad}2"),
        "watch expression": lambda: dbg.set_watchpoint(f"x{bad}y"),
        "eval expression": lambda: dbg.evaluate(f"x{bad}y"),
        "memory address": lambda: dbg.read_memory(f"&x{bad}"),
        "globals pattern": lambda: dbg.list_globals(pattern=f"g_{bad}"),
        "disassemble location": lambda: dbg.disassemble(location=f"main{bad}"),
        "source location": lambda: dbg.list_source(location=f"main{bad}"),
        "raw command": lambda: dbg.raw(f"info registers{bad}-gdb-exit"),
        "program args string": lambda: dbg.run(args=f"a{bad}b"),
        "program args list": lambda: dbg.run(args=["ok", f"a{bad}b"]),
        "record method": lambda: dbg.record(action="start", method=f"full{bad}"),
    }


CALL_NAMES = list(_calls(None, "").keys())  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", CONTROL, ids=CONTROL_IDS)
@pytest.mark.parametrize("call", CALL_NAMES)
async def test_control_characters_are_refused_before_reaching_gdb(dbg, call, bad):
    clear(dbg)
    with pytest.raises(ValueError):
        await _calls(dbg, bad)[call]()
    assert written(dbg) == [], f"{call} wrote {written(dbg)}"


@pytest.mark.parametrize("call", CALL_NAMES)
async def test_non_string_values_are_refused_cleanly(dbg, call):
    """A number or list where a string belongs: ValueError, not a crash."""
    calls = {
        "breakpoint location": lambda: dbg.set_breakpoint(123),
        "breakpoint condition": lambda: dbg.set_breakpoint("main", condition=["x"]),
        "modify condition": lambda: dbg.modify_breakpoint(1, condition=5),
        "watch expression": lambda: dbg.set_watchpoint({"x": 1}),
        "eval expression": lambda: dbg.evaluate(None),
        "memory address": lambda: dbg.read_memory(0x1000),
        "globals pattern": lambda: dbg.list_globals(pattern=7),
        "disassemble location": lambda: dbg.disassemble(location=["main"]),
        "source location": lambda: dbg.list_source(location=3),
        "raw command": lambda: dbg.raw(["info"]),
        "program args string": lambda: dbg.run(args=[1]),
        "program args list": lambda: dbg.run(args=[None]),
        "record method": lambda: dbg.record(action="start", method=1),
    }
    clear(dbg)
    with pytest.raises((ValueError, TypeError, AttributeError)) as info:
        await calls[call]()
    assert not isinstance(info.value, AttributeError), info.value
    assert not any(w.startswith(("-exec", "-break", "-data")) for w in written(dbg))


# -- bounds ---------------------------------------------------------------------

BAD_COUNTS = [0, -1, -(2**63), 10**9, 2**64, 1.5, "3", True, None, math.nan, math.inf]
BAD_TIMEOUTS = [-1, -0.001, 10**9, math.inf, -math.inf, math.nan, "30", True, None]


@pytest.mark.parametrize("count", BAD_COUNTS, ids=repr)
@pytest.mark.parametrize("kind", ["step", "next", "stepi"])
async def test_step_count_out_of_range_is_refused(dbg, kind, count):
    clear(dbg)
    with pytest.raises(ValueError, match="count"):
        await dbg.step(kind, count=count)
    assert written(dbg) == []


@pytest.mark.parametrize("count", BAD_COUNTS, ids=repr)
async def test_reverse_count_out_of_range_is_refused(dbg, count):
    clear(dbg)
    with pytest.raises(ValueError, match="count"):
        await dbg.reverse("step", count=count)
    assert written(dbg) == []


@pytest.mark.parametrize("timeout", BAD_TIMEOUTS, ids=repr)
@pytest.mark.parametrize(
    "call",
    ["step", "cont", "reverse", "run", "raw"],
)
async def test_timeout_out_of_range_is_refused(dbg, call, timeout):
    calls = {
        "step": lambda: dbg.step("next", timeout=timeout),
        "cont": lambda: dbg.cont(timeout=timeout),
        "reverse": lambda: dbg.reverse("step", timeout=timeout),
        "run": lambda: dbg.run(timeout=timeout),
        "raw": lambda: dbg.raw("info registers", timeout=timeout),
    }
    clear(dbg)
    with pytest.raises(ValueError, match="timeout"):
        await calls[call]()
    assert written(dbg) == []


@pytest.mark.parametrize("count", [0, -1, 65_537, 10**12, 1.5, "16", None], ids=repr)
async def test_memory_count_out_of_range_is_refused(dbg, count):
    clear(dbg)
    with pytest.raises(ValueError, match="count"):
        await dbg.read_memory("&x", count=count)
    assert written(dbg) == []


@pytest.mark.parametrize("per_row", [0, -4, 65, 10**6, 2.5, "8"], ids=repr)
async def test_memory_per_row_out_of_range_is_refused(dbg, per_row):
    clear(dbg)
    with pytest.raises(ValueError, match="per_row"):
        await dbg.read_memory("&x", per_row=per_row)
    assert written(dbg) == []


@pytest.mark.parametrize("word_size", [0, 3, 16, -8, "8", None], ids=repr)
async def test_memory_word_size_must_be_4_or_8(dbg, word_size):
    clear(dbg)
    with pytest.raises(ValueError, match="word_size"):
        await dbg.read_memory("&x", word_size=word_size)


@pytest.mark.parametrize("count", [0, -1, 5_001, 10**9, 1.5], ids=repr)
async def test_disassemble_count_out_of_range_is_refused(dbg, count):
    clear(dbg)
    with pytest.raises(ValueError, match="instruction_count"):
        await dbg.disassemble(count=count)
    assert written(dbg) == []


@pytest.mark.parametrize("limit", [0, -1, 10_001, 10**9, 2.5], ids=repr)
async def test_backtrace_limit_out_of_range_is_refused(dbg, limit):
    clear(dbg)
    with pytest.raises(ValueError, match="limit"):
        await dbg.backtrace(limit=limit)
    assert written(dbg) == []


@pytest.mark.parametrize("limit", [0, -1, 10_001, 2**40], ids=repr)
async def test_globals_limit_out_of_range_is_refused(dbg, limit):
    clear(dbg)
    with pytest.raises(ValueError, match="max_results"):
        await dbg.list_globals(limit=limit)
    assert written(dbg) == []


@pytest.mark.parametrize("lines", [0, -5, 2_001, 10**9], ids=repr)
async def test_source_lines_out_of_range_is_refused(dbg, lines):
    clear(dbg)
    with pytest.raises(ValueError, match="lines"):
        await dbg.list_source(lines=lines)
    assert written(dbg) == []


@pytest.mark.parametrize("number", [0, -1, "abc", "", "1;2", 2**40, 1.5, None, [1]], ids=repr)
@pytest.mark.parametrize("call", ["delete", "enable", "disable", "modify"])
async def test_breakpoint_number_must_be_a_positive_integer(dbg, call, number):
    calls = {
        "delete": lambda: dbg.delete_breakpoint(number),
        "enable": lambda: dbg.enable_breakpoint(number, enabled=True),
        "disable": lambda: dbg.enable_breakpoint(number, enabled=False),
        "modify": lambda: dbg.modify_breakpoint(number, ignore_count=1),
    }
    clear(dbg)
    with pytest.raises(ValueError, match="number"):
        await calls[call]()
    assert written(dbg) == []


async def test_breakpoint_number_as_digit_string_is_accepted(dbg):
    await dbg.set_breakpoint("main")
    clear(dbg)
    await dbg.enable_breakpoint(" 1 ", enabled=False)
    assert "-break-disable 1" in written(dbg)


@pytest.mark.parametrize("value", [-1, 2**31, 1.5, "x"], ids=repr)
@pytest.mark.parametrize("call", ["select_frame", "select_thread", "ignore_count"])
async def test_frame_thread_and_ignore_count_are_bounded(dbg, call, value):
    calls = {
        "select_frame": lambda: dbg.select_frame(value),
        "select_thread": lambda: dbg.select_thread(value),
        "ignore_count": lambda: dbg.set_breakpoint("main", ignore_count=value),
    }
    clear(dbg)
    with pytest.raises(ValueError):
        await calls[call]()
    assert written(dbg) == []


@pytest.mark.parametrize("pid", [0, -1, 2**31, 1.5, "123", True], ids=repr)
async def test_attach_pid_is_bounded(dbg, pid):
    with pytest.raises(ValueError, match="pid"):
        await dbg.attach(pid, session="attach-test")
    assert "attach-test" not in dbg.sessions or not dbg.sessions["attach-test"].alive


@pytest.mark.parametrize(
    "method",
    ["full; shell rm -rf /", "FULL", "full pt extra", "-full", "1", "full\tpt", "a" * 300],
    ids=repr,
)
async def test_record_method_must_look_like_a_method(dbg, method):
    clear(dbg)
    with pytest.raises(ValueError, match="method"):
        await dbg.record(action="start", method=method)
    assert written(dbg) == []


@pytest.mark.parametrize("method", ["full", "btrace", "btrace pt", "btrace bts"])
async def test_real_record_methods_are_accepted(dbg, method):
    clear(dbg)
    await dbg.record(action="start", method=method)
    assert any(f"record {method}" in w for w in written(dbg))
    await dbg.record(action="stop")


# -- unknown enum values ----------------------------------------------------------


@pytest.mark.parametrize("kind", ["", "STEP", "jump", None, 1, "reverse-step"], ids=repr)
async def test_unknown_step_kind_is_refused(dbg, kind):
    clear(dbg)
    with pytest.raises((ValueError, KeyError)) as info:
        await dbg.step(kind)
    assert not isinstance(info.value, KeyError) or "kind" in str(info.value)
    assert written(dbg) == []


@pytest.mark.parametrize("kind", ["", "write ", "readwrite", None, 0])
async def test_unknown_watch_kind_is_refused(dbg, kind):
    clear(dbg)
    with pytest.raises(ValueError, match="kind"):
        await dbg.set_watchpoint("x", kind=kind)
    assert written(dbg) == []


# -- concurrency --------------------------------------------------------------------


async def test_function_calls_window_never_overlaps_a_plain_evaluate(dbg):
    """`may-call-functions on` must not leak into a concurrent evaluate.

    The plain evaluate is the one that must never run inside the window: it
    did not ask for inferior calls, and on a live target one has side effects.
    """
    gdb = dbg.sessions["default"]
    clear(dbg)
    calls = [dbg.evaluate(f"f{i}()", allow_function_calls=True) for i in range(10)]
    calls += [dbg.evaluate(f"plain{i}") for i in range(10)]
    await asyncio.gather(*calls)

    window_open = False
    for line in gdb.written:
        if line == "-gdb-set may-call-functions on":
            assert not window_open, "two windows interleaved"
            window_open = True
        elif line == "-gdb-set may-call-functions off":
            window_open = False
        elif line.startswith('-data-evaluate-expression "plain'):
            assert not window_open, f"{line} ran with function calls allowed"
    assert not window_open


async def test_failed_evaluate_still_closes_the_function_call_window(dbg):
    gdb = dbg.sessions["default"]
    clear(dbg)
    with pytest.raises(Exception):
        await dbg.evaluate("boom()", allow_function_calls=True)
    assert gdb.written[-1] == "-gdb-set may-call-functions off"
    assert not gdb.eval_lock.locked()


async def test_session_count_is_capped(dbg, monkeypatch):
    monkeypatch.setattr(tools_module, "MAX_SESSIONS", 3)
    await dbg.start(session="two")
    await dbg.start(session="three")
    with pytest.raises(ValueError, match="limit is 3"):
        await dbg.start(session="four")
    await dbg.stop(session="two")
    await dbg.start(session="four")  # room again once one is stopped


@pytest.mark.parametrize(
    "argv",
    [["one two"], ['quote"inside'], ["it's"], ["", "empty before"], ["$HOME", "*", "a;b", "`x`"]],
    ids=repr,
)
async def test_list_args_are_quoted_so_each_stays_one_argument(dbg, argv):
    import os
    import shlex
    import subprocess

    clear(dbg)
    await dbg.run(args=argv, timeout=10)
    sent = next(w for w in written(dbg) if w.startswith("-exec-arguments "))
    line = sent[len("-exec-arguments "):]
    if os.name == "nt":
        assert line == subprocess.list2cmdline(argv)
    else:
        assert shlex.split(line) == argv


async def test_string_args_are_passed_as_written(dbg):
    clear(dbg)
    await dbg.run(args='a "b c" d', timeout=10)
    assert '-exec-arguments a "b c" d' in written(dbg)


# -- writes: write_memory / set_var ---------------------------------------------------

NOT_OPTED_IN = [False, None, "true", 1, "yes"]


@pytest.mark.parametrize("allow", NOT_OPTED_IN, ids=repr)
async def test_write_memory_needs_explicit_opt_in(dbg, allow):
    clear(dbg)
    with pytest.raises(ValueError, match="allow_writes=true"):
        await dbg.write_memory("&x", "00", allow_writes=allow)
    assert written(dbg) == []


@pytest.mark.parametrize("allow", NOT_OPTED_IN, ids=repr)
async def test_set_var_needs_explicit_opt_in(dbg, allow):
    clear(dbg)
    with pytest.raises(ValueError, match="allow_writes=true"):
        await dbg.set_variable("x", "1", allow_writes=allow)
    assert written(dbg) == []


@pytest.mark.parametrize(
    "data",
    ["", "0x", "abc", "zz", "de ad b", "0xg0", "--", "0\x000", 1234, None, ["00"], "00" * (64 * 1024 + 1)],
    ids=lambda d: repr(d)[:20],
)
async def test_write_memory_data_must_be_whole_hex_bytes(dbg, data):
    clear(dbg)
    with pytest.raises(ValueError, match="data"):
        await dbg.write_memory("&x", data, allow_writes=True)
    assert written(dbg) == []


@pytest.mark.parametrize(
    "data,expected",
    [("deadbeef", "deadbeef"), ("0xDEADBEEF", "deadbeef"), ("de ad\tbe ef", "deadbeef"), ("00", "00")],
)
async def test_write_memory_normalises_hex(dbg, data, expected):
    clear(dbg)
    result = await dbg.write_memory("&x", data, allow_writes=True)
    assert f'-data-write-memory-bytes "&x" "{expected}"' in written(dbg)
    assert result["bytes_written"] == len(expected) // 2


@pytest.mark.parametrize("label,value,quoted", AWKWARD, ids=[a[0] for a in AWKWARD])
async def test_write_memory_address_is_quoted(dbg, label, value, quoted):
    clear(dbg)
    await dbg.write_memory(value, "00", allow_writes=True)
    assert any(w.startswith(f"-data-write-memory-bytes {quoted} ") for w in written(dbg))


async def test_write_memory_reads_back_what_it_wrote(dbg):
    clear(dbg)
    result = await dbg.write_memory("&x", "48656c6c6f210001", allow_writes=True)
    assert written(dbg)[-1] == '-data-read-memory-bytes "&x" 8'
    assert result["readback"] == "48656c6c6f210001" and result["verified"] is True


async def test_write_to_unwritable_memory_is_a_gdb_error(dbg):
    from buddy_debugger.session import GdbError

    with pytest.raises(GdbError, match="Cannot access memory"):
        await dbg.write_memory("0", "00", allow_writes=True)


@pytest.mark.parametrize("bad", CONTROL, ids=CONTROL_IDS)
@pytest.mark.parametrize("field", ["address", "expression", "value"])
async def test_write_operations_refuse_control_characters(dbg, field, bad):
    clear(dbg)
    with pytest.raises(ValueError):
        if field == "address":
            await dbg.write_memory(f"&x{bad}", "00", allow_writes=True)
        elif field == "expression":
            await dbg.set_variable(f"x{bad}", "1", allow_writes=True)
        else:
            await dbg.set_variable("x", f"1{bad}", allow_writes=True)
    assert written(dbg) == []


@pytest.mark.parametrize("expression,value", [("", "1"), ("x", ""), ("  ", "1"), ("x", "   "), (1, "1"), ("x", 2)])
async def test_set_var_needs_both_sides(dbg, expression, value):
    clear(dbg)
    with pytest.raises(ValueError):
        await dbg.set_variable(expression, value, allow_writes=True)
    assert written(dbg) == []


@pytest.mark.parametrize(
    "expression,value,sent",
    [
        ("x", "5", '"(x) = (5)"'),
        ("cfg.name[0]", "'A'", "\"(cfg.name[0]) = ('A')\""),
        ("s", '"hi"', '"(s) = (\\"hi\\")"'),
        ("a, b", "3", '"(a, b) = (3)"'),
    ],
)
async def test_set_var_sends_one_parenthesised_assignment(dbg, expression, value, sent):
    clear(dbg)
    await dbg.set_variable(expression, value, allow_writes=True)
    assert written(dbg) == [f"-data-evaluate-expression {sent}"]


async def test_set_var_never_opens_the_function_call_window(dbg):
    gdb = dbg.sessions["default"]
    clear(dbg)
    await asyncio.gather(
        dbg.evaluate("f()", allow_function_calls=True),
        dbg.set_variable("x", "g()", allow_writes=True),
    )
    window_open = False
    for line in gdb.written:
        if line.endswith("may-call-functions on"):
            window_open = True
        elif line.endswith("may-call-functions off"):
            window_open = False
        elif "(x) = (g())" in line:
            assert not window_open, "set_var ran with function calls allowed"
