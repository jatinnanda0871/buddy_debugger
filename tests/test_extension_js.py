"""The real vscode-extension/extension.js, driven over HTTP by a Node harness.

tests/js/extension_harness.js loads the extension with a stand-in `vscode`
module and a scripted debug adapter, activates it, and replays the cases
below against its endpoint. This is the only place the extension's own code
runs in the suite (everything else talks to tests/fake_bridge.py), so it pins
what the original NotImplementedException report needs from the extension:

* optional DAP requests the adapter never advertised are refused with a clear
  501 and never reach the adapter;
* an adapter that rejects, throws, or never answers yields an error response
  -- promptly -- and the bridge keeps serving;
* malformed requests get a 4xx, not a crash.

Skipped when `node` is not on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

NODE = shutil.which("node")
HARNESS = Path(__file__).resolve().parent / "js" / "extension_harness.js"

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

INITIALIZE = {
    "type": "response",
    "command": "initialize",
    "success": True,
    "body": {
        "supportsConfigurationDoneRequest": True,
        "supportsDisassembleRequest": False,
        "supportsReadMemoryRequest": True,
    },
}


STOPPED = {
    "type": "event",
    "event": "stopped",
    "body": {"reason": "breakpoint", "threadId": 1, "allThreadsStopped": True},
}

#: A source file path in the platform's own form.
SRC = os.path.join(os.path.abspath(os.sep), "proj", "src", "main.c")


def request(command: Any = None, args: Any = None, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if command is not None:
        body["command"] = command
    if args is not None:
        body["args"] = args
    body.update(extra)
    return {"path": "/request", "body": body}


def status_is(code: int) -> Callable[[dict], None]:
    def check(outcome: dict) -> None:
        assert outcome["status"] == code, outcome

    return check


def error_mentions(code: int, *needles: str) -> Callable[[dict], None]:
    def check(outcome: dict) -> None:
        assert outcome["status"] == code, outcome
        assert outcome["json"]["ok"] is False, outcome
        for needle in needles:
            assert needle.lower() in outcome["json"]["error"].lower(), outcome

    return check


def not_sent(outcome: dict) -> None:
    assert outcome["adapterCalls"] == [], outcome


def ok(outcome: dict) -> None:
    assert outcome["status"] == 200 and outcome["json"]["ok"] is True, outcome


def where(predicate: Callable[[dict], bool], what: str) -> Callable[[dict], None]:
    def check(outcome: dict) -> None:
        assert predicate(outcome), f"expected {what}: {outcome}"

    return check


def running(outcome: dict) -> None:
    assert outcome["json"]["sessions"][0]["stopped"] is False, outcome


def fast(limit_ms: int) -> Callable[[dict], None]:
    def check(outcome: dict) -> None:
        assert outcome["ms"] < limit_ms, outcome

    return check


# (name, case, checks) -- run in this order, against one extension instance.

def console(text):
    return {"type": "event", "event": "output", "body": {"category": "console", "output": text}}


#: Two lines of an unsaved file, the second partly selected.
EDITOR = {"file": SRC, "text": "int a;\nint bb = 2;\nint c;", "dirty": True,
          "start": [1, 4], "end": [1, 6]}

#: [line from 0, severity, message, source, code]
DIAGNOSTICS = [
    [os.path.join(os.path.dirname(SRC), "util.h"), [[0, 1, "unused variable", "gcc", {"value": "W1"}]]],
    [SRC, [[6, 0, "expected ';'", "gcc", 42], [7, 3, "use nullptr", "C/C++", None]]],
]


CASES: list[tuple[str, dict, list[Callable[[dict], None]]]] = [
    ("capabilities unknown before initialize",
     {"method": "GET", "path": "/status"},
     [ok, where(lambda o: o["json"]["sessions"][0]["capabilities"] is None, "no capabilities yet")]),
    ("unadvertised request passes while capabilities are unknown",
     request("disassemble", {}), [ok]),
    ("initialize is captured",
     {"method": "GET", "path": "/status", "adapterMessages": [INITIALIZE]},
     [ok, where(lambda o: o["json"]["sessions"][0]["capabilities"]["supportsDisassembleRequest"] is False,
                "the initialize capabilities")]),
    # -- the reported issue ------------------------------------------------------
    ("unadvertised disassemble is refused", request("disassemble", {}),
     [error_mentions(501, "does not support", "disassemble", "supportsDisassembleRequest"), not_sent]),
    ("unadvertised stepBack is refused", request("stepBack", {"threadId": 1}),
     [error_mentions(501, "does not support"), not_sent]),
    ("unadvertised gotoTargets is refused", request("gotoTargets", {}),
     [error_mentions(501, "does not support"), not_sent]),
    ("unadvertised setVariable is refused", request("setVariable", {}),
     [error_mentions(501, "does not support"), not_sent]),
    ("advertised readMemory is forwarded", request("readMemory", {"memoryReference": "0x1"}),
     [ok, where(lambda o: o["adapterCalls"] == ["readMemory"], "readMemory to reach the adapter")]),
    ("mandatory request is always forwarded", request("threads"), [ok]),
    ("adapter NotImplementedException is an error response",
     request("notImplemented"), [error_mentions(400, "NotImplementedException")]),
    ("bridge still serves after NotImplementedException", request("threads"), [ok]),
    ("capabilities event updates the table",
     {**request("disassemble", {}), "adapterMessages": [
         {"type": "event", "event": "capabilities",
          "body": {"capabilities": {"supportsDisassembleRequest": True}}}]},
     [ok]),
    # -- adapters that misbehave -----------------------------------------------------
    ("wedged adapter times out", request("hang", timeoutMs=300),
     [error_mentions(504, "did not answer"), fast(5000)]),
    ("adapter throwing synchronously", request("throwSync"),
     [error_mentions(400, "threw synchronously")]),
    ("adapter rejecting with a non-Error", request("rejectNonError"),
     [error_mentions(400, "bare string")]),
    ("adapter answering undefined", request("undefinedResult"),
     [ok, where(lambda o: o["json"]["body"] is None, "a null body")]),
    ("adapter answering a circular object", request("circular"), [status_is(400)]),
    ("junk timeoutMs falls back to the default", request("threads", timeoutMs="abc"), [ok]),
    ("negative timeoutMs falls back to the default", request("threads", timeoutMs=-5), [ok]),
    ("huge timeoutMs is capped", request("threads", timeoutMs=1e300), [ok]),
    # -- malformed /request bodies ----------------------------------------------------
    ("no command", request(), [error_mentions(400, "command"), not_sent]),
    ("command number", request(5), [error_mentions(400, "command"), not_sent]),
    ("command empty", request(""), [error_mentions(400, "command"), not_sent]),
    ("command blank", request("   "), [error_mentions(400, "command"), not_sent]),
    ("command object", request({"x": 1}), [error_mentions(400, "command"), not_sent]),
    ("args array", request("echo", [1, 2]), [error_mentions(400, "args"), not_sent]),
    ("args string", request("echo", "x"), [error_mentions(400, "args"), not_sent]),
    ("args number", request("echo", 5), [error_mentions(400, "args"), not_sent]),
    ("args null means empty", {"path": "/request", "body": {"command": "echo", "args": None}},
     [ok, where(lambda o: o["json"]["body"] == {"args": {}}, "empty args")]),
    ("sessionId number", request("threads", sessionId=5), [error_mentions(400, "sessionId"), not_sent]),
    ("sessionId unknown", request("threads", sessionId="nope"), [error_mentions(400, "No debug session"), not_sent]),
    ("body is an array", {"path": "/request", "rawBody": "[1, 2]"}, [status_is(400), not_sent]),
    ("body is null", {"path": "/request", "rawBody": "null"}, [status_is(400), not_sent]),
    ("body is a string", {"path": "/request", "rawBody": '"threads"'}, [status_is(400), not_sent]),
    ("body is not JSON", {"path": "/request", "rawBody": "{command:"}, [error_mentions(400, "invalid JSON")]),
    ("body too large", {"path": "/request", "bodyBytes": 5 * 1024 * 1024},
     [where(lambda o: o["status"] in (0, 400), "a 400 or a closed connection")]),
    # -- other routes ---------------------------------------------------------------------
    ("bad token", {**request("threads"), "token": "x" * 64}, [status_is(401), not_sent]),
    ("no auth header", {**request("threads"), "auth": False}, [status_is(401), not_sent]),
    ("unknown route", {"method": "GET", "path": "/nope"}, [status_is(404)]),
    ("events with junk query", {"method": "GET", "path": "/events?since=abc&wait=xyz"}, [ok, fast(5000)]),
    ("events with negative wait", {"method": "GET", "path": "/events?wait=-5"}, [ok, fast(5000)]),
    ("breakpoints not a list", {"path": "/breakpoints", "body": {"breakpoints": "x"}}, [status_is(400)]),
    ("breakpoint null", {"path": "/breakpoints", "body": {"breakpoints": [None]}}, [status_is(400)]),
    ("breakpoint without line", {"path": "/breakpoints", "body": {"breakpoints": [{"file": "a.c"}]}},
     [error_mentions(400, "functionName")]),
    ("launch without workspace", {"path": "/launch", "body": {"name": "x"}},
     [error_mentions(400, "workspace")]),
    ("stop with junk body", {"path": "/stop", "rawBody": "[]"}, [status_is(200)]),
    # -- resumes keep VS Code's UI and the bridge's state in step ----------------------
    ("status advertises resume tracking", {"method": "GET", "path": "/status"},
     [ok, where(lambda o: "resumeTracking" in o["json"]["features"], "the feature flag"),
      where(lambda o: o["json"]["version"] == json.loads(
          (HARNESS.parents[2] / "vscode-extension" / "package.json").read_text("utf-8"))["version"],
          "its version")]),
    ("agent continue goes through VS Code's own command",
     {**request("continue", {"threadId": 1}), "adapterMessages": [STOPPED]},
     [ok, where(lambda o: o["json"].get("via") == "vscode", "the UI route"),
      where(lambda o: o["uiCommands"] == ["workbench.action.debug.continue"], "the continue command"),
      where(lambda o: o["adapterCalls"] == ["continue"], "exactly one continue")]),
    ("after an agent continue the session reads as running",
     {"method": "GET", "path": "/status"}, [ok, running]),
    ("the continue left a continued event",
     {"method": "GET", "path": "/events?since=0"},
     [ok, where(lambda o: any(e["type"] == "continued" and e.get("command") == "continue"
                              for e in o["json"]["events"]), "a continued event")]),
    ("agent step goes through VS Code's own command",
     {**request("next", {"threadId": 1}), "adapterMessages": [STOPPED]},
     [ok, where(lambda o: o["uiCommands"] == ["workbench.action.debug.stepOver"], "stepOver"),
      where(lambda o: o["adapterCalls"] == ["next"], "exactly one next")]),
    ("continue while running uses customRequest", request("continue", {"threadId": 1}),
     [ok, where(lambda o: o["uiCommands"] == [] and o["adapterCalls"] == ["continue"], "a direct request")]),
    ("continue still marks running when the UI does nothing",
     {**request("continue", {"threadId": 1}), "adapterMessages": [STOPPED], "uiMode": "inert",
      "then": {"method": "GET", "path": "/status"}},
     [ok, fast(6000), where(lambda o: o["adapterCalls"] == ["continue"], "exactly one continue"),
      where(lambda o: o["then"]["json"]["sessions"][0]["stopped"] is False, "running afterwards")]),
    ("continue falls back when the UI command fails",
     {**request("continue", {"threadId": 1}), "adapterMessages": [STOPPED], "uiMode": "throws"},
     [ok, fast(6000), where(lambda o: o["adapterCalls"] == ["continue"], "exactly one continue")]),
    ("continue for an unfocused thread uses customRequest",
     {**request("continue", {"threadId": 1}), "adapterMessages": [STOPPED], "focusedThread": 7},
     [ok, where(lambda o: o["uiCommands"] == [] and o["adapterCalls"] == ["continue"], "a direct request")]),
    ("a refused continue is an error and the program stays stopped",
     {**request("continue", {"threadId": 1}), "adapterMessages": [STOPPED], "refuseResume": True,
      "then": {"method": "GET", "path": "/status"}},
     [error_mentions(400, "not stopped"),
      where(lambda o: o["then"]["json"]["sessions"][0]["stopped"] is True, "still stopped")]),
    ("the user's own Continue button marks the session running",
     {"method": "GET", "path": "/status", "adapterMessages": [STOPPED], "trackerTraffic": [
         {"will": {"type": "request", "seq": 1, "command": "continue", "arguments": {"threadId": 1}}},
         {"did": {"type": "response", "request_seq": 1, "command": "continue", "success": True}}]},
     [ok, running]),
    ("a stop before the step's response leaves the session stopped",
     {"method": "GET", "path": "/status", "trackerTraffic": [
         {"will": {"type": "request", "seq": 2, "command": "next", "arguments": {"threadId": 1}}},
         {"did": STOPPED},
         {"did": {"type": "response", "request_seq": 2, "command": "next", "success": True}}]},
     [ok, where(lambda o: o["json"]["sessions"][0]["stopped"] is True, "still stopped")]),
    ("a response to an unknown request is ignored",
     {"method": "GET", "path": "/status", "trackerTraffic": [
         {"did": {"type": "response", "request_seq": 999999, "command": "continue", "success": True}},
         {"did": {"type": "response", "command": "continue", "success": True}},
         {"will": {"type": "request", "command": "continue"}},
         {"will": None}, {"did": None}, {"will": "junk"}]},
     [ok, where(lambda o: o["json"]["sessions"][0]["stopped"] is True, "still stopped")]),
    # -- deleting breakpoints actually deletes them --------------------------------------
    ("add a source breakpoint",
     {"path": "/breakpoints", "body": {"breakpoints": [{"file": SRC, "line": 10}]}},
     [ok, where(lambda o: len(o["json"]["breakpoints"]) == 1, "one breakpoint")]),
    ("setting the same line again replaces it",
     {"path": "/breakpoints", "body": {"breakpoints": [{"file": SRC, "line": 10, "condition": "i > 2"}]}},
     [ok, where(lambda o: len(o["json"]["breakpoints"]) == 1, "still one breakpoint"),
      where(lambda o: o["json"]["breakpoints"][0]["condition"] == "i > 2", "the new condition"),
      where(lambda o: o["json"]["replaced"] == 1, "one replaced")]),
    ("delete it by file and line",
     {"path": "/breakpoints", "body": {"action": "remove", "breakpoints": [{"file": SRC, "line": 10}]}},
     [ok, where(lambda o: o["json"]["removed"] == 1 and o["json"]["breakpoints"] == [], "it is gone")]),
    ("add two more", {"path": "/breakpoints", "body": {"breakpoints": [
        {"file": SRC, "line": 20}, {"functionName": "parse_header"}]}},
     [ok, where(lambda o: len(o["json"]["breakpoints"]) == 2, "two breakpoints")]),
    ("delete a function breakpoint by name",
     {"path": "/breakpoints", "body": {"action": "remove", "breakpoints": [{"functionName": "parse_header"}]}},
     [ok, where(lambda o: o["json"]["removed"] == 1 and len(o["json"]["breakpoints"]) == 1, "one left")]),
    ("delete by id from the list",
     {"path": "/breakpoints", "body": {"action": "remove", "breakpoints": [{"id": "$first"}]}},
     [ok, where(lambda o: o["json"]["removed"] == 1 and o["json"]["breakpoints"] == [], "none left")]),
    ("deleting what is not there reports it",
     {"path": "/breakpoints", "body": {"action": "remove", "breakpoints": [{"file": SRC, "line": 99}]}},
     [ok, where(lambda o: o["json"]["removed"] == 0 and len(o["json"]["notFound"]) == 1, "notFound")]),
    ("delete with a bad line", {"path": "/breakpoints", "body": {
        "action": "remove", "breakpoints": [{"file": SRC, "line": 0}]}}, [error_mentions(400, "line")]),
    ("delete with a non-object", {"path": "/breakpoints", "body": {
        "action": "remove", "breakpoints": ["x"]}}, [error_mentions(400, "object")]),
    ("delete with a bad id", {"path": "/breakpoints", "body": {
        "action": "remove", "breakpoints": [{"id": {"a": 1}}]}}, [error_mentions(400, "id")]),
    # -- what logpoints print reaches the agent ------------------------------------------
    ("set logpoints", {"path": "/breakpoints", "body": {"breakpoints": [
        {"file": SRC, "line": 30, "logMessage": "len={len} (max \\{4\\})"},
        {"file": SRC, "line": 31, "logMessage": "{only}{expressions}"}]}},
     [ok, where(lambda o: o["json"]["breakpoints"][0]["logMessage"].startswith("len="), "a logpoint")]),
    ("logpoint text is program output, the adapter's own chatter is not",
     {"method": "GET", "path": "/output?sessionId=session-1", "adapterMessages": [
         console("Loaded '/lib/libc.so'. Symbols loaded.\n"), console("len=17 (max {4})\r\n"),
         console("chatter\nlen=18 (max {4})\nlen=19 elsewhere\n"),
         {"type": "event", "event": "output", "body": {"category": "telemetry", "output": "len=1 (max {4})"}}]},
     [ok, where(lambda o: o["json"]["output"] == "len=17 (max {4})\nlen=18 (max {4})\n", "only the logpoint lines")]),
    ("remove the logpoints", {"path": "/breakpoints", "body": {"action": "clear"}}, [ok]),
    ("without logpoints, console text is not program output",
     {"method": "GET", "path": "/output?sessionId=session-1", "adapterMessages": [console("len=17 (max {4})\n")]},
     [ok, where(lambda o: o["json"]["output"] == "", "nothing")]),
    # -- a second process, not the one selected in VS Code -------------------------------
    ("every process is listed, with what tells them apart",
     {"method": "GET", "path": "/status", "startSecond": True, "secondMessages": [
         {"type": "event", "event": "process", "body": {"name": "server", "systemProcessId": 4242}}]},
     [ok, where(lambda o: [s["id"] for s in o["json"]["sessions"]] == ["session-1", "session-2"], "both"),
      where(lambda o: o["json"]["activeSessionId"] == "session-1", "the first selected"),
      where(lambda o: o["json"]["sessions"][1]["pid"] == 4242, "the pid"),
      where(lambda o: o["json"]["sessions"][1]["program"] == "/bin/server", "the program"),
      where(lambda o: "SECRET" not in json.dumps(o["json"]), "no environment")]),
    ("a request reaches the process it names", request("echo", {}, sessionId="session-2"),
     [ok, where(lambda o: o["adapterSessions"] == ["session-2"], "the second adapter")]),
    ("an unselected process VS Code has not listed yet is resumed directly",
     {**request("continue", {"threadId": 1}, sessionId="session-2"), "secondMessages": [STOPPED]},
     [ok, where(lambda o: o["uiCommands"] == [], "no UI command, which would hit the selected process"),
      where(lambda o: o["adapterSessions"] == ["session-2"], "the second adapter")]),
    ("the agent listing threads does not count as VS Code knowing them",
     {**request("threads", sessionId="session-2"), "secondMessages": [STOPPED],
      "then": request("continue", {"threadId": 1}, sessionId="session-2")},
     [ok, where(lambda o: o["then"]["json"].get("via") is None, "a direct request")]),
    ("an unselected process is resumed through VS Code's command, by name",
     {**request("continue", {"threadId": 1}, sessionId="session-2"), "secondMessages": [STOPPED],
      "uiListsThreadsOf": "session-2"},
     [ok, where(lambda o: o["json"].get("via") == "vscode", "the UI route"),
      where(lambda o: o["uiArgs"][0][1] == {"sessionId": "session-2", "threadId": "thread:session-2:1"},
            "the target"),
      where(lambda o: o["adapterSessions"] == ["session-2"], "only the second adapter")]),
    ("a continue right after the stop waits for VS Code to list the threads",
     {**request("continue", {"threadId": 1}, sessionId="session-2"), "secondMessages": [STOPPED],
      "uiListsThreadsLater": "session-2"},
     [ok, where(lambda o: o["json"].get("via") == "vscode", "the UI route, not a frozen UI")]),
    ("a restarted process that stops before VS Code announces it is stopped",
     {"method": "GET", "path": "/status", "restartSecondStopping": True},
     [ok, where(lambda o: [(s["id"], s["stopped"]) for s in o["json"]["sessions"]]
                == [("session-1", True), ("session-2", True)], "both, stopped")]),
    ("output is kept per process",
     {"method": "GET", "path": "/output?sessionId=session-2",
      "adapterMessages": [{"type": "event", "event": "output", "body": {"category": "stdout", "output": "one"}}],
      "secondMessages": [{"type": "event", "event": "output", "body": {"category": "stdout", "output": "two"}}],
      "then": {"method": "GET", "path": "/output"}},
     [ok, where(lambda o: o["json"]["output"] == "two", "only the second's output"),
      where(lambda o: o["then"]["json"]["output"] == "one", "the first's still there")]),
    ("an ended process leaves the list", {"method": "GET", "path": "/status", "endSecond": True},
     [ok, where(lambda o: [s["id"] for s in o["json"]["sessions"]] == ["session-1"], "one left")]),
    ("an ended process VS Code still has selected does not come back",
     {"method": "GET", "path": "/status", "secondStillActive": True,
      "then": {"method": "GET", "path": "/status"}},
     [ok, where(lambda o: [s["id"] for s in o["then"]["json"]["sessions"]] == ["session-1"], "one left")]),
    # -- what the user is looking at --------------------------------------------------------
    ("the editor: cursor, selection and unsaved text",
     {"method": "GET", "path": "/editor?context=1", "editors": [EDITOR]},
     [ok, where(lambda o: (o["json"]["editor"]["file"], o["json"]["editor"]["line"]) == (SRC, 2), "line 2"),
      where(lambda o: o["json"]["editor"]["unsaved"] is True, "unsaved"),
      where(lambda o: o["json"]["editor"]["selection"] == {"startLine": 2, "endLine": 2, "text": "bb"}, "bb"),
      where(lambda o: [(s["line"], s["current"]) for s in o["json"]["editor"]["source"]]
            == [(1, False), (2, True), (3, False)], "all three lines"),
      where(lambda o: o["json"]["openFiles"] == [{"file": SRC, "unsaved": True}], "the open file")]),
    ("no context means only the cursor line, and no selection is left out",
     {"method": "GET", "path": "/editor?context=0", "editors": [{**EDITOR, "end": None}]},
     [ok, where(lambda o: [s["line"] for s in o["json"]["editor"]["source"]] == [2], "one line"),
      where(lambda o: "selection" not in o["json"]["editor"], "no selection")]),
    ("an output pane is not the user's editor",
     {"method": "GET", "path": "/editor",
      "editors": [{"file": "tasks", "scheme": "output", "text": "log", "start": [0, 0]}, EDITOR]},
     [ok, where(lambda o: o["json"]["editor"]["file"] == SRC, "the source file"),
      where(lambda o: len(o["json"]["openFiles"]) == 1, "one open file")]),
    ("no editor open", {"method": "GET", "path": "/editor"},
     [ok, where(lambda o: o["json"]["editor"] is None, "none")]),
    ("junk editor context", {"method": "GET", "path": "/editor?context=abc", "editors": [EDITOR]}, [ok]),
    # -- the Problems panel -----------------------------------------------------------------
    ("errors only by default, with every kind counted",
     {"method": "GET", "path": "/problems", "diagnostics": DIAGNOSTICS},
     [ok, where(lambda o: o["json"]["counts"] == {"error": 1, "warning": 1, "info": 0, "hint": 1}, "counts"),
      where(lambda o: o["json"]["problems"] == [{
          "file": SRC, "line": 7, "column": 5, "severity": "error", "message": "expected ';'",
          "source": "gcc", "code": 42}], "the error")]),
    ("worst first", {"method": "GET", "path": "/problems?severity=hint"},
     [ok, where(lambda o: [p["severity"] for p in o["json"]["problems"]] == ["error", "warning", "hint"], "order"),
      where(lambda o: o["json"]["problems"][1]["code"] == "W1", "the code's value")]),
    ("problems of one file, by the end of its path",
     {"method": "GET", "path": "/problems?severity=hint&file=src/util.h"},
     [ok, where(lambda o: [p["line"] for p in o["json"]["problems"]] == [1], "util.h only")]),
    ("part of a file name is not the file", {"method": "GET", "path": "/problems?severity=hint&file=til.h"},
     [ok, where(lambda o: o["json"]["problems"] == [], "nothing")]),
    ("unknown severity", {"method": "GET", "path": "/problems?severity=fatal"}, [error_mentions(400, "severity")]),
    # -- a launch whose build fails ------------------------------------------------------------
    ("a failed build is reported while VS Code's dialog is still open",
     {"path": "/launch", "body": {"name": "x"}, "workspaceFolder": os.path.dirname(SRC),
      "launch": {"tasks": [{"name": "build", "exitCode": 2}], "outcome": "asking"},
      "then": {"method": "GET", "path": "/problems"}},
     [error_mentions(400, "build failed", "dialog"), fast(8000),
      where(lambda o: [(t["name"], t["exitCode"]) for t in o["then"]["json"]["tasks"]] == [("build", 2)],
            "the failed task")]),
    ("a refused launch still says so",
     {"path": "/launch", "body": {"name": "x"}, "launch": {"tasks": [{"name": "build", "exitCode": 2}]}},
     [error_mentions(400, "refused"), fast(2000)]),
    ("a launch that goes ahead names the tasks that failed, not earlier ones",
     {"path": "/launch", "body": {"name": "x"}, "tasksBefore": [{"name": "lint", "exitCode": 1}],
      "launch": {"tasks": [{"name": "gen", "exitCode": 0}, {"name": "build", "exitCode": 2}],
                 "outcome": "started"}},
     [ok, where(lambda o: o["json"]["session"]["id"] == "session-2", "the session"),
      where(lambda o: [t["name"] for t in o["json"]["failedTasks"]] == ["build"], "build only")]),
    ("close the workspace again",
     {"method": "GET", "path": "/status", "endSecond": True, "workspaceFolder": None}, [ok]),
    ("unknown breakpoint action", {"path": "/breakpoints", "body": {"action": "explode"}},
     [error_mentions(400, "action")]),
]


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory):
    home = tmp_path_factory.mktemp("node-home")
    cases_file = home / "cases.json"
    cases_file.write_text(json.dumps([{"name": name, **case} for name, case, _ in CASES]))
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    done = subprocess.run(
        [NODE, str(HARNESS), str(cases_file)],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout)


@pytest.mark.parametrize("name,checks", [(n, c) for n, _, c in CASES], ids=[n for n, _, _ in CASES])
def test_extension_case(outcomes, name, checks):
    outcome = outcomes[name]
    for check in checks:
        check(outcome)


def test_bridge_still_serving_after_every_case(outcomes):
    final = outcomes["__final_status"]
    assert final["status"] == 200 and final["json"]["ok"] is True, final


def test_no_unhandled_rejections_or_exceptions(outcomes):
    assert outcomes["__unhandled"] == []
