"""Hostile input against a real gdb: what the fake-MI tests can only assume.

The quoting and refusal rules in buddy_debugger.guard were designed against
gdb 15.1's actual parser; these tests hold them to it. Each one also checks
the session still answers afterwards, because the failure mode that matters
is not an error -- it is a gdb left waiting for input that never comes.

Skips unless gdb and clang++ are installed.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time

import pytest

from buddy_debugger.session import GdbError

pytestmark = pytest.mark.live


async def still_answers(debugger) -> None:
    result = await debugger.evaluate("1 + 2")
    assert result["value"] in ("3", "0x3")


# -- quoting reaches gdb intact -----------------------------------------------------


async def test_condition_with_a_string_literal_and_escapes(stopped_in_parse_header):
    dbg = stopped_in_parse_header
    result = await dbg.set_breakpoint(
        "handle_packet", condition='strcmp(payload, "he said \\"hi\\"") != 0'
    )
    assert 'strcmp(payload, "he said \\"hi\\"") != 0' == result["breakpoint"]["cond"]
    await still_answers(dbg)


async def test_modify_condition_with_quotes_round_trips(debugger, target_binary):
    await debugger.start(binary=target_binary)
    inserted = await debugger.set_breakpoint("parse_header")
    number = inserted["breakpoint"]["number"]
    modified = await debugger.modify_breakpoint(number, condition='raw[0] == \'h\' && limit != 7')
    assert modified["breakpoint"]["cond"] == "raw[0] == 'h' && limit != 7"


async def test_eval_of_a_string_containing_backslashes(stopped_in_parse_header):
    result = await stopped_in_parse_header.evaluate('sizeof("a\\\\b")')
    assert result["value"] in ("4", "0x4")


async def test_memory_address_expression_with_spaces(stopped_in_parse_header):
    result = await stopped_in_parse_header.read_memory("&g_table[0] + 1", count=1, word_size=8)
    assert "2222222222222222" in result["dump"]


async def test_disassemble_with_a_spaced_expression(stopped_in_parse_header):
    result = await stopped_in_parse_header.disassemble(location="$pc + 0", count=3)
    assert result["instructions"]


async def test_binary_path_with_spaces_quotes_and_backslashes(debugger, target_binary, tmp_path):
    odd_dir = tmp_path / 'dir with space' / 'it\'s "quoted"' / "back\\slash"
    odd_dir.mkdir(parents=True)
    odd = odd_dir / "target copy"
    shutil.copy(target_binary, odd)
    os.chmod(odd, 0o755)
    await debugger.start(binary=str(odd))
    await debugger.set_breakpoint("parse_header")
    stop = await debugger.run(stop_at_main=False, timeout=60)
    assert stop["state"] == "stopped"
    assert stop["frame"]["func"] == "parse_header"


async def test_program_args_with_quotes_and_spaces(debugger, target_binary):
    await debugger.start(binary=target_binary, args=["one two", 'three"four'])
    stop = await debugger.run(stop_at_main=True, timeout=60)
    assert stop["state"] == "stopped"
    argc = await debugger.evaluate("argc")
    assert argc["value"] in ("3", "0x3")


@pytest.mark.parametrize(
    "location",
    ["no_such_function_anywhere", "target.cpp:999999", "*0", '"', "\\"],
    ids=repr,
)
async def test_bad_breakpoint_locations_are_errors_not_wedges(debugger, target_binary, location):
    await debugger.start(binary=target_binary)
    try:
        await debugger.set_breakpoint(location, pending=False)
    except GdbError:
        pass
    await still_answers_without_process(debugger)


async def still_answers_without_process(debugger) -> None:
    result = await debugger.evaluate("sizeof(int)")
    assert result["value"] in ("4", "0x4")


# -- commands that would leave gdb waiting ------------------------------------------


@pytest.mark.parametrize(
    "command",
    ["python", "commands", "commands 1", "define f", "if 1", "while 0", "document f", "pi"],
)
async def test_block_commands_are_refused_and_gdb_keeps_answering(stopped_in_parse_header, command):
    with pytest.raises(ValueError):
        await stopped_in_parse_header.raw(command)
    await still_answers(stopped_in_parse_header)


@pytest.mark.parametrize(
    "command", ["python print(6 * 7)", "if 1 == 1", "shell true", "echo ok\\n"]
)
async def test_one_line_forms_still_work(stopped_in_parse_header, command):
    if command == "if 1 == 1":
        # `if COND` with nothing after it opens a block even on one line.
        with pytest.raises(ValueError):
            await stopped_in_parse_header.raw(command)
        return
    result = await stopped_in_parse_header.raw(command)
    assert "output" in result
    await still_answers(stopped_in_parse_header)


async def test_slow_console_command_times_out_and_the_session_recovers(stopped_in_parse_header):
    dbg = stopped_in_parse_header
    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await dbg.raw("shell sleep 3", timeout=0.5)
    assert time.monotonic() - started < 3
    # gdb finishes the sleep on its own; the session is usable after that.
    await asyncio.sleep(3.5)
    await still_answers(dbg)


async def test_a_slow_command_does_not_hold_up_others_past_their_timeout(stopped_in_parse_header):
    dbg = stopped_in_parse_header
    slow = asyncio.create_task(dbg.raw("shell sleep 3", timeout=10))
    await asyncio.sleep(0.3)
    started = time.monotonic()
    gdb = dbg.sessions["default"]
    with pytest.raises(asyncio.TimeoutError, match="still busy"):
        await gdb.send("-data-evaluate-expression 1", timeout=0.5)
    assert time.monotonic() - started < 2
    await slow
    await still_answers(dbg)


# -- size limits against real data -------------------------------------------------------


async def test_largest_allowed_memory_read_works(stopped_in_parse_header):
    from buddy_debugger.tools import MAX_MEMORY_WORDS

    # 512 KiB: an MI answer of several MiB, far past asyncio's 64 KiB line
    # limit that used to drop it on the floor.
    result = await stopped_in_parse_header.read_memory(
        "&big_buffer_for_tests", count=MAX_MEMORY_WORDS, word_size=8
    )
    assert result["rows"]
    await still_answers(stopped_in_parse_header)


async def test_unreadable_memory_is_an_error_not_a_hang(stopped_in_parse_header):
    with pytest.raises(GdbError):
        await stopped_in_parse_header.read_memory("0", count=4, word_size=8)
    await still_answers(stopped_in_parse_header)


async def test_deep_backtrace_limit_is_fine(stopped_in_parse_header):
    from buddy_debugger.tools import MAX_FRAMES

    result = await stopped_in_parse_header.backtrace(limit=MAX_FRAMES)
    assert len(result["frames"]) >= 3


async def test_globals_with_a_regex_that_matches_nothing(debugger, target_binary):
    await debugger.start(binary=target_binary)
    result = await debugger.list_globals(pattern="^zz_no_such_global_[0-9]+$")
    assert result["count"] == 0 if "count" in result else not result.get("globals")


async def test_eval_of_a_function_call_is_refused_by_default(stopped_in_parse_header):
    with pytest.raises(GdbError):
        await stopped_in_parse_header.evaluate('(unsigned long)strlen("abc")')
    allowed = await stopped_in_parse_header.evaluate(
        '(unsigned long)strlen("abc")', allow_function_calls=True
    )
    assert allowed["value"] in ("3", "0x3")
    # The window closed again.
    with pytest.raises(GdbError):
        await stopped_in_parse_header.evaluate('(unsigned long)strlen("abc")')
