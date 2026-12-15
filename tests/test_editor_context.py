"""Editor context, the Problems panel, and launches whose build fails."""

from __future__ import annotations

import pytest

from buddy_debugger.server import _dispatch_vsc
from buddy_debugger.vscode_bridge import BridgeError, VSCodeDebugger
from test_vscode_bridge import bridge  # noqa: F401 -- fixture


def problem(line, message, *, severity="error", source="gcc"):
    return {
        "file": "/src/main.cpp", "line": line, "column": 5,
        "severity": severity, "message": message, "source": source,
    }


async def inspect(operation, **args):
    return await _dispatch_vsc(VSCodeDebugger(), "vsc_inspect", {"operation": operation, **args})


async def test_editor_needs_no_debug_session(bridge):
    bridge.editor = {
        "file": "/src/main.cpp", "line": 7, "unsaved": True, "source": [],
        "selection": {"startLine": 7, "endLine": 8, "text": "p->next"},
    }
    out = await inspect("editor", context_lines=3)
    assert (out["file"], out["line"], out["unsaved"]) == ("/src/main.cpp", 7, True)
    assert out["selection"] == {"start_line": 7, "end_line": 8, "text": "p->next"}
    assert bridge.requests[-1] == "GET /editor?context=3"


async def test_editor_with_nothing_open_says_so(bridge):
    assert "No file is open" in (await inspect("editor"))["note"]


async def test_problems_are_limited_and_say_what_was_left_out(bridge):
    bridge.problems = [problem(n, f"e{n}") for n in range(5)] + [problem(9, "w", severity="warning")]
    out = await inspect("problems", max_problems=2)
    assert [p["message"] for p in out["problems"]] == ["e0", "e1"]
    assert out["omitted"] == 3
    assert out["counts"]["warning"] == 1
    assert "omitted" not in await inspect("problems", min_severity="warning")


async def test_problems_file_is_escaped(bridge):
    await inspect("problems", file="my dir/a&b.c")
    assert bridge.requests[-1].endswith("&file=my%20dir%2Fa%26b.c")


async def test_failed_task_without_errors_points_at_the_problem_matcher(bridge):
    bridge.tasks = [{"startedAt": 1, "name": "build", "exitCode": 2}]
    out = await inspect("problems")
    assert out["recent_tasks"] == [{"name": "build", "exit_code": 2}]
    assert "problemMatcher" in out["note"]


@pytest.mark.parametrize("operation", ["editor", "problems"])
async def test_an_older_extension_is_named_as_the_cause(bridge, operation):
    bridge.features = ["logpointOutput"]
    with pytest.raises(BridgeError, match="too old.*installer"):
        await inspect(operation)
    status = await VSCodeDebugger().status()
    assert "older than this server" in status["warning"]


@pytest.mark.parametrize("args", [
    {"min_severity": "fatal"}, {"file": " "}, {"file": "a\nb"}, {"file": "x" * 100_000}, {"max_problems": 0},
])
async def test_bad_problem_arguments_are_refused(bridge, args):
    with pytest.raises(ValueError):
        await inspect("problems", **args)
    assert bridge.requests == []


# -- launch -----------------------------------------------------------------------


async def launch_error() -> str:
    with pytest.raises(BridgeError) as caught:
        await VSCodeDebugger().launch("cfg", wait_for_stop=False)
    return str(caught.value)


async def test_failed_build_lists_the_task_and_compiler_errors_first(bridge):
    bridge.launch_should_fail = True
    bridge.launch_tasks = [{"name": "gen", "exitCode": 0}, {"name": "build", "exitCode": 2}]
    bridge.problems = [problem(1, "squiggle", source="C/C++"), problem(3, "expected ';'")]
    text = await launch_error()
    assert "refused to start" in text
    assert "Failed tasks: build (exit code 2)" in text
    assert "/src/main.cpp:3:5: error: expected ';' [gcc]" in text
    assert text.index("expected ';'") < text.index("squiggle")


async def test_failed_build_without_parsed_errors_explains_why(bridge):
    bridge.launch_should_fail = True
    bridge.launch_tasks = [{"name": "build", "exitCode": 2}]
    assert "problemMatcher" in await launch_error()


async def test_other_launch_failures_do_not_blame_old_tasks_or_the_editor(bridge):
    bridge.push_event("taskStarted", name="build")
    bridge.tasks = [{"startedAt": 1, "name": "build", "exitCode": 2}]
    bridge.problems = [problem(1, "squiggle", source="C/C++")]
    bridge.launch_should_fail = True
    assert await launch_error() == "VS Code refused to start the configuration"


async def test_launch_failure_with_an_older_extension_is_unchanged(bridge):
    bridge.features = None
    bridge.launch_should_fail = True
    assert await launch_error() == "VS Code refused to start the configuration"


async def test_started_despite_a_failed_build_warns(bridge):
    bridge.launch_tasks = [{"name": "build", "exitCode": 2}]
    bridge.problems = [problem(3, "expected ';'")]
    out = await VSCodeDebugger().launch("cfg", wait_for_stop=False)
    assert out["started"] is True
    assert "older build" in out["build"]["warning"]
    assert out["build"]["failed_tasks"] == ["build (exit code 2)"]
    assert "expected ';'" in out["build"]["problems"][0]


async def test_a_clean_launch_has_no_build_section(bridge):
    bridge.launch_tasks = [{"name": "build", "exitCode": 0}]
    assert "build" not in await VSCodeDebugger().launch("cfg", wait_for_stop=False)
