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


def fast(limit_ms: int) -> Callable[[dict], None]:
    def check(outcome: dict) -> None:
        assert outcome["ms"] < limit_ms, outcome

    return check


# (name, case, checks) -- run in this order, against one extension instance.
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
