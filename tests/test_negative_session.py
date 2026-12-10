"""Negative tests for the gdb session layer: every way gdb can misbehave.

Each test drives tests/fake_gdb.py into one failure mode (a malformed or
oversized answer, dying mid-command, never answering, flooding stderr, ...)
and checks two things: the caller gets a clear error *promptly* rather than
sitting out a timeout, and the session is still usable afterwards wherever
that is physically possible.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from buddy_debugger import session as session_module
from buddy_debugger.session import GdbError, GdbStartupError
from fake_session import FakeGdbSession

#: Far below every timeout used here: "promptly" means well under this.
PROMPT = 5.0


@pytest.fixture
async def gdb():
    s = FakeGdbSession()
    await s.start()
    try:
        yield s
    finally:
        await s.close()


async def evaluate(s, expression: str, timeout: float = 30.0):
    return await s.send(f'-data-evaluate-expression "{expression}"', timeout=timeout)


async def assert_still_usable(s):
    result = await evaluate(s, "1 + 1", timeout=10)
    assert result.payload["value"] == "42"


# -- malformed and oversized answers ------------------------------------------


async def test_malformed_result_fails_fast_not_at_timeout(gdb):
    started = time.monotonic()
    with pytest.raises(GdbError, match="could not be parsed"):
        await evaluate(gdb, "@@malformed", timeout=30)
    assert time.monotonic() - started < PROMPT
    await assert_still_usable(gdb)


async def test_oversized_answer_fails_only_that_command(gdb, monkeypatch):
    monkeypatch.setattr(session_module, "MAX_MI_LINE", 1024 * 1024)
    started = time.monotonic()
    with pytest.raises(GdbError, match="larger than"):
        await evaluate(gdb, "@@hugeline", timeout=30)
    assert time.monotonic() - started < PROMPT
    await assert_still_usable(gdb)


async def test_answer_larger_than_asyncio_readline_limit_is_delivered(gdb):
    """2 MiB is 32x StreamReader's default 64 KiB line limit."""
    result = await evaluate(gdb, "@@hugeline", timeout=30)
    assert len(result.payload["value"]) == 2 * 1024 * 1024
    await assert_still_usable(gdb)


async def test_garbage_lines_between_records_are_ignored(gdb):
    result = await evaluate(gdb, "@@garbage", timeout=10)
    assert result.payload["value"] == "42"
    await assert_still_usable(gdb)


async def test_answer_split_across_writes_is_reassembled(gdb):
    result = await evaluate(gdb, "@@split", timeout=10)
    assert result.payload["value"] == "split-ok"


async def test_stderr_flood_does_not_block_gdb(gdb):
    """1 MiB on stderr: without a reader the pipe fills and gdb freezes."""
    result = await evaluate(gdb, "@@stderrflood", timeout=10)
    assert result.payload["value"] == "flooded"
    assert "warning" in gdb.stderr_tail()
    assert len(gdb.stderr_tail()) <= session_module.STDERR_TAIL
    await assert_still_usable(gdb)


# -- gdb going away -----------------------------------------------------------


async def test_gdb_dying_mid_command_fails_it_fast(gdb):
    started = time.monotonic()
    with pytest.raises(GdbStartupError, match="exited before answering"):
        await evaluate(gdb, "@@die", timeout=30)
    assert time.monotonic() - started < PROMPT
    assert not gdb.alive


@pytest.mark.skipif(
    os.name == "nt",
    reason="closing fd 1 in the fake does not end the pipe on Windows (the C "
    "runtime still holds the handle); gdb exiting is covered by the @@die test",
)
async def test_stdout_closing_mid_command_fails_it_fast(gdb):
    started = time.monotonic()
    with pytest.raises(GdbStartupError):
        await evaluate(gdb, "@@closeout", timeout=30)
    assert time.monotonic() - started < PROMPT
    assert not gdb.alive


async def test_commands_after_gdb_died_fail_immediately(gdb):
    with pytest.raises(GdbStartupError):
        await evaluate(gdb, "@@die")
    started = time.monotonic()
    for _ in range(5):
        with pytest.raises(GdbStartupError):
            await evaluate(gdb, "x", timeout=30)
    assert time.monotonic() - started < PROMPT


async def test_in_flight_and_queued_commands_all_fail_when_gdb_dies(gdb):
    # One command gdb will never answer, four more queued behind it.
    calls = [asyncio.create_task(evaluate(gdb, "@@silent", timeout=30))]
    await asyncio.sleep(0.2)
    calls += [asyncio.create_task(evaluate(gdb, f"q{i}", timeout=30)) for i in range(4)]
    await asyncio.sleep(0.2)
    started = time.monotonic()
    gdb.proc.kill()
    results = await asyncio.wait_for(
        asyncio.gather(*calls, return_exceptions=True), timeout=PROMPT
    )
    assert all(isinstance(r, GdbStartupError) for r in results), results
    assert time.monotonic() - started < PROMPT


async def test_a_stuck_command_does_not_block_later_calls_past_their_timeout(gdb):
    """Commands are serialized; the queue wait counts against each timeout."""
    stuck = asyncio.create_task(evaluate(gdb, "@@silent", timeout=30))
    await asyncio.sleep(0.2)
    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError, match="still busy with"):
        await evaluate(gdb, "x", timeout=0.5)
    assert time.monotonic() - started < PROMPT
    stuck.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stuck
    # The cancelled command released the lock: the session works again.
    await assert_still_usable(gdb)


async def test_cancelling_a_queued_command_does_not_leak_the_lock(gdb):
    stuck = asyncio.create_task(evaluate(gdb, "@@silent", timeout=1))
    await asyncio.sleep(0.1)
    queued = [asyncio.create_task(evaluate(gdb, f"q{i}", timeout=30)) for i in range(5)]
    await asyncio.sleep(0.1)
    for task in queued:
        task.cancel()
    await asyncio.gather(*queued, return_exceptions=True)
    with pytest.raises(asyncio.TimeoutError):
        await stuck
    await assert_still_usable(gdb)
    assert not gdb._cmd_lock.locked()


async def test_waiting_for_a_stop_ends_when_gdb_dies(gdb):
    await gdb.send("-exec-run", timeout=10)
    await gdb.wait_for_stop(5)
    waiter = asyncio.create_task(gdb.execute("-exec-continue", stop_timeout=30))
    await asyncio.sleep(0.3)
    started = time.monotonic()
    gdb.proc.kill()
    with pytest.raises(GdbStartupError):
        await asyncio.wait_for(waiter, timeout=PROMPT)
    assert time.monotonic() - started < PROMPT


async def test_write_to_dead_gdb_is_a_startup_error_not_broken_pipe(gdb):
    gdb.proc.kill()
    await gdb.proc.wait()
    await asyncio.sleep(0.1)
    with pytest.raises(GdbStartupError):
        await gdb.send("-gdb-set x y", timeout=5)


async def test_closing_twice_is_harmless(gdb):
    await gdb.close()
    await gdb.close()
    assert not gdb.alive


# -- timeouts and concurrency -------------------------------------------------


async def test_unanswered_command_times_out_and_the_session_survives(gdb):
    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await evaluate(gdb, "@@silent", timeout=0.5)
    assert time.monotonic() - started < PROMPT
    await assert_still_usable(gdb)


async def test_many_concurrent_commands_each_get_their_own_answer(gdb):
    expressions = [f"x{i}" for i in range(50)] + ["boom"] * 5
    results = await asyncio.gather(
        *(evaluate(gdb, e, timeout=20) for e in expressions), return_exceptions=True
    )
    assert all(r.payload["value"] == "42" for r in results[:50])
    assert all(isinstance(r, GdbError) for r in results[50:])
    assert not gdb._pending


async def test_concurrent_stop_waiters_all_see_the_same_stop(gdb):
    """A stop is broadcast: one waiter must not consume it from the others."""
    cursor = gdb.stop_cursor()
    waiters = [
        asyncio.create_task(gdb.wait_for_stop(10, after=cursor)) for _ in range(3)
    ]
    await asyncio.sleep(0.05)
    await gdb.send("-exec-run", timeout=10)
    stops = await asyncio.wait_for(asyncio.gather(*waiters), timeout=PROMPT)
    assert all(s is not None and s.reason == "breakpoint-hit" for s in stops)
    assert len({id(s) for s in stops}) == 1


async def test_abandoned_continue_does_not_steal_a_later_stop(gdb):
    await gdb.send("-exec-run", timeout=10)
    await gdb.wait_for_stop(5)
    # The client gives up on this continue almost at once...
    _result, stop = await gdb.execute("-exec-continue", stop_timeout=0.05)
    assert stop is None
    # ...and the interrupt must still get *its* stop.
    stop = await gdb.interrupt(timeout=5)
    assert stop is not None and stop.reason == "signal-received"


async def test_wait_for_stop_times_out_cleanly_when_nothing_stops(gdb):
    started = time.monotonic()
    assert await gdb.wait_for_stop(0.2) is None
    assert time.monotonic() - started < PROMPT


async def test_stop_history_overflow_still_returns_a_stop(gdb):
    cursor = gdb.stop_cursor()
    for _ in range(session_module._STOP_HISTORY * 2):
        gdb._dispatch(
            session_module.mi.parse_line('*stopped,reason="end-stepping-range"')
        )
    stop = await gdb.wait_for_stop(1, after=cursor)
    assert stop is not None and stop.reason == "end-stepping-range"


async def test_interrupt_when_not_running_returns_without_waiting(gdb):
    started = time.monotonic()
    await gdb.interrupt(timeout=30)
    assert time.monotonic() - started < PROMPT


# -- console commands that would wedge gdb ---------------------------------------

BLOCKING_COMMANDS = [
    "python",
    "python-interactive",
    "pi",
    "py",
    "  python  ",
    "guile",
    "gu",
    "shell",
    "!",
    "compile",
    "compile code",
    "compile -raw --",
    "expression",
    "commands",
    "commands 1",
    "comm 2",
    "define foo",
    "document foo",
    "if 1",
    "while 1",
    "while-stepping 3",
    "stepping 3",
    "ws 3",
    "actions",
    "edit",
    "guile-repl",
    "gr",
    "server python",
    "server commands 1",
]


@pytest.mark.parametrize("command", BLOCKING_COMMANDS)
async def test_block_opening_console_command_is_refused_before_sending(gdb, command):
    gdb.written.clear()
    with pytest.raises(ValueError, match="(?i)block|wait for more input"):
        await gdb.console(command, timeout=5)
    assert gdb.written == []
    await assert_still_usable(gdb)


CONTROL_CHARACTER_COMMANDS = [
    "info registers\n-gdb-exit",
    "p 1\rp 2",
    "p 1\x00",
    "p 1\x1b[2J",
    "p 1\x7f",
    "\n",
]


@pytest.mark.parametrize("command", CONTROL_CHARACTER_COMMANDS)
async def test_multi_line_console_command_is_refused_before_sending(gdb, command):
    gdb.written.clear()
    with pytest.raises(ValueError):
        await gdb.console(command, timeout=5)
    assert gdb.written == []


ALLOWED_LOOKALIKES = [
    "info breakpoints",
    "print commands",
    "p python",
    "echo define\\n",
    "python print(1)",
    "py print(2)",
    "pi print(3)",
    "if_var",
    "whilex",
    "shell-like",
    "set var x = 1",
    "info line *0x401000",
    "x/4xw $sp",
    "compile print 1",
    "guile (display 1)",
    "!true",
    "shell true",
    # gdb's command lookup is case-sensitive: these are undefined commands
    # (an error from gdb), not the block-opening ones.
    "PYTHON",
    "Commands",
]


@pytest.mark.parametrize("command", ALLOWED_LOOKALIKES)
async def test_one_line_console_commands_are_not_refused(gdb, command):
    output = await gdb.console(command, timeout=10)
    assert "console line one" in output
