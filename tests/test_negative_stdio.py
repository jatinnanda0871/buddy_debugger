"""Protocol abuse over real stdio: the server process must never die or wedge.

Runs `python -m buddy_debugger` as a subprocess -- exactly how an MCP client
runs it -- and feeds it one hostile JSON-RPC message at a time: malformed
JSON, null and odd ids, unknown methods, wrong field types, a 5 MB line,
pathological nesting, responses to requests never made, cancellations of
requests that do not exist. After each one the server must still answer a
ping promptly.

Also checks that a request stuck on an unresponsive VS Code bridge neither
blocks other requests nor survives being cancelled.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROMPT = 10.0


class StdioServer:
    def __init__(self, home: Path) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO / "src") + os.pathsep + env.get("PYTHONPATH", "")
        # Bridge discovery looks under the home directory; point it at ours.
        env["HOME"] = env["USERPROFILE"] = str(home)
        env.pop("BUDDY_DEBUGGER_TOOLS", None)
        env["BUDDY_DEBUGGER_GDB"] = "gdb-that-does-not-exist"
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "buddy_debugger"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(REPO),
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self.stderr: list[str] = []
        threading.Thread(target=self._pump, args=(self.proc.stdout, self.lines.put), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.proc.stderr, self.stderr.append), daemon=True).start()
        self._next_id = 1000
        self.replies: dict[str, dict] = {}

    @staticmethod
    def _pump(stream, sink) -> None:
        for raw in iter(stream.readline, b""):
            sink(raw.decode("utf-8", "replace").rstrip("\r\n"))

    def send_raw(self, data: str | bytes) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.proc.stdin.write(data + b"\n")
        self.proc.stdin.flush()

    def send(self, message: dict) -> None:
        self.send_raw(json.dumps(message))

    def new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def wait_for(self, request_id, timeout: float = PROMPT) -> dict | None:
        """The reply to `request_id`; replies to other ids are kept, not lost."""
        deadline = time.monotonic() + timeout
        key = json.dumps(request_id)
        while True:
            if key in self.replies:
                return self.replies.pop(key)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                line = self.lines.get(timeout=max(0.01, remaining))
            except queue.Empty:
                return None
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and "id" in message:
                self.replies[json.dumps(message["id"])] = message

    def request(self, method: str, params: dict | None = None, timeout: float = PROMPT):
        request_id = self.new_id()
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        return self.wait_for(request_id, timeout)

    def ping(self) -> bool:
        return self.request("ping") is not None

    def initialize(self) -> None:
        reply = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "negative-tests", "version": "0"},
            },
            timeout=30,
        )
        assert reply is not None and "result" in reply, reply
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("home")


@pytest.fixture(scope="module")
def _server_holder(home):
    holder = {"server": None}
    yield holder
    if holder["server"] is not None:
        holder["server"].close()


@pytest.fixture
def server(_server_holder, home):
    """One server process for the module -- replaced if a test killed it, so a
    single failure shows up as that test failing, not as every later one."""
    current = _server_holder["server"]
    if current is None or current.proc.poll() is not None:
        current = StdioServer(home)
        current.initialize()
        _server_holder["server"] = current
    return current


def call(name, arguments, **extra):
    return {"name": name, "arguments": arguments, **extra}


HOSTILE: dict[str, str | dict] = {
    "unknown method": {"jsonrpc": "2.0", "id": 101, "method": "foo/bar", "params": {}},
    "resources/list": {"jsonrpc": "2.0", "id": 102, "method": "resources/list", "params": {}},
    "resources/read": {"jsonrpc": "2.0", "id": 103, "method": "resources/read", "params": {"uri": "file:///x"}},
    "prompts/list": {"jsonrpc": "2.0", "id": 104, "method": "prompts/list", "params": {}},
    "prompts/get": {"jsonrpc": "2.0", "id": 105, "method": "prompts/get", "params": {"name": "x"}},
    "logging/setLevel": {"jsonrpc": "2.0", "id": 106, "method": "logging/setLevel", "params": {"level": "debug"}},
    "completion/complete": {"jsonrpc": "2.0", "id": 107, "method": "completion/complete", "params": {
        "ref": {"type": "ref/prompt", "name": "x"}, "argument": {"name": "a", "value": "b"}}},
    "resources/subscribe": {"jsonrpc": "2.0", "id": 108, "method": "resources/subscribe", "params": {"uri": "file:///x"}},
    "unknown tool": {"jsonrpc": "2.0", "id": 110, "method": "tools/call", "params": call("nope", {})},
    "tools/call params null": {"jsonrpc": "2.0", "id": 111, "method": "tools/call", "params": None},
    "tools/call no params": {"jsonrpc": "2.0", "id": 112, "method": "tools/call"},
    "tools/call name null": {"jsonrpc": "2.0", "id": 113, "method": "tools/call", "params": {"name": None}},
    "tools/call name number": {"jsonrpc": "2.0", "id": 114, "method": "tools/call", "params": {"name": 5, "arguments": {}}},
    "tools/call arguments null": {"jsonrpc": "2.0", "id": 115, "method": "tools/call", "params": call("gdb_session", None)},
    "tools/call arguments list": {"jsonrpc": "2.0", "id": 116, "method": "tools/call", "params": call("gdb_session", [1, 2])},
    "tools/call arguments string": {"jsonrpc": "2.0", "id": 117, "method": "tools/call", "params": call("gdb_session", "status")},
    "tools/call operation null": {"jsonrpc": "2.0", "id": 118, "method": "tools/call", "params": call("gdb_session", {"operation": None})},
    "tools/call operation object": {"jsonrpc": "2.0", "id": 119, "method": "tools/call", "params": call("gdb_session", {"operation": {"a": 1}})},
    "tools/call vsc no bridge": {"jsonrpc": "2.0", "id": 120, "method": "tools/call", "params": call("vsc_session", {"operation": "status"})},
    "tools/call gdb missing": {"jsonrpc": "2.0", "id": 121, "method": "tools/call", "params": call("gdb_session", {"operation": "start"})},
    "tools/list params null": {"jsonrpc": "2.0", "id": 122, "method": "tools/list", "params": None},
    "tools/list cursor junk": {"jsonrpc": "2.0", "id": 123, "method": "tools/list", "params": {"cursor": {"x": 1}}},
    "method null": {"jsonrpc": "2.0", "id": 124, "method": None},
    "method number": {"jsonrpc": "2.0", "id": 125, "method": 42},
    "method empty": {"jsonrpc": "2.0", "id": 126, "method": ""},
    "id null": {"jsonrpc": "2.0", "id": None, "method": "tools/list"},
    "id object": {"jsonrpc": "2.0", "id": {"a": 1}, "method": "tools/list"},
    "id float": {"jsonrpc": "2.0", "id": 1.5, "method": "tools/list"},
    "id huge": {"jsonrpc": "2.0", "id": 2**80, "method": "tools/list"},
    "id negative": {"jsonrpc": "2.0", "id": -1, "method": "tools/list"},
    "id string": {"jsonrpc": "2.0", "id": "abc", "method": "tools/list"},
    "duplicate id": {"jsonrpc": "2.0", "id": 101, "method": "tools/list"},
    "no jsonrpc field": {"id": 127, "method": "tools/list"},
    "wrong jsonrpc version": {"jsonrpc": "1.0", "id": 128, "method": "tools/list"},
    "jsonrpc number": {"jsonrpc": 2, "id": 129, "method": "tools/list"},
    "initialize again": {"jsonrpc": "2.0", "id": 130, "method": "initialize", "params": {
        "protocolVersion": "1999-01-01", "capabilities": {}, "clientInfo": {"name": "x", "version": "0"}}},
    "initialize junk": {"jsonrpc": "2.0", "id": 131, "method": "initialize", "params": {"protocolVersion": 5}},
    "malformed json": '{"jsonrpc": "2.0", "id": 132, "method": ',
    "trailing garbage": '{"jsonrpc": "2.0", "id": 133, "method": "ping"} trailing',
    "nan argument": '{"jsonrpc":"2.0","id":134,"method":"tools/call","params":{"name":"gdb_exec","arguments":{"operation":"step","timeout":NaN}}}',
    "infinity argument": '{"jsonrpc":"2.0","id":135,"method":"tools/call","params":{"name":"gdb_exec","arguments":{"operation":"step","count":Infinity}}}',
    "literal null": "null",
    "literal number": "42",
    "literal string": '"hello"',
    "literal true": "true",
    "empty object": "{}",
    "empty array": "[]",
    "batch array": '[{"jsonrpc":"2.0","id":136,"method":"ping"}]',
    "blank line": "",
    "whitespace line": "   \t ",
    "binary garbage": "\x00\x01\x02\x7f",
    "invalid utf-8": b"\xff\xfe\xfd{\x80}",
    "lone surrogate escape": '{"jsonrpc":"2.0","id":137,"method":"tools/call","params":{"name":"gdb_inspect","arguments":{"operation":"eval","expression":"\\ud800"}}}',
    "unknown notification": {"jsonrpc": "2.0", "method": "notifications/bogus"},
    "notification with params junk": {"jsonrpc": "2.0", "method": "notifications/initialized", "params": [1]},
    "cancel unknown request": {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99999}},
    "cancel null params": {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": None},
    "cancel junk id": {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": {"x": 1}}},
    "progress for nothing": {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": 1, "progress": 5}},
    "roots changed": {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"},
    "response to nothing": {"jsonrpc": "2.0", "id": 777, "result": {}},
    "error response to nothing": {"jsonrpc": "2.0", "id": 778, "error": {"code": 1, "message": "x"}},
    "result and error": {"jsonrpc": "2.0", "id": 779, "result": {}, "error": {"code": 1, "message": "x"}},
    "huge line 5MB": json.dumps({"jsonrpc": "2.0", "id": 138, "method": "tools/call",
                                 "params": call("gdb_inspect", {"operation": "eval", "expression": "x" * 5_000_000})}),
    "huge tool name": json.dumps({"jsonrpc": "2.0", "id": 139, "method": "tools/call", "params": call("x" * 1_000_000, {})}),
    "deep nesting": '{"jsonrpc":"2.0","id":140,"method":"tools/call","params":{"name":"gdb_session","arguments":{"operation":"status","x":'
                    + "[" * 100_000 + "]" * 100_000 + "}}}",
    "deep nesting objects": '{"jsonrpc":"2.0","id":141,"method":"ping","params":' + '{"a":' * 50_000 + "1" + "}" * 50_000 + "}",
    "many keys": json.dumps({"jsonrpc": "2.0", "id": 142, "method": "tools/call",
                             "params": call("gdb_session", {"operation": "status", **{f"k{i}": i for i in range(50_000)}})}),
}


@pytest.mark.parametrize("label", list(HOSTILE))
def test_hostile_message_leaves_the_server_responsive(server, label):
    message = HOSTILE[label]
    if isinstance(message, dict):
        server.send(message)
    else:
        server.send_raw(message)
    assert server.proc.poll() is None, "\n".join(server.stderr[-30:])
    assert server.ping(), f"no pong after {label!r}:\n" + "\n".join(server.stderr[-30:])


REQUESTS_THAT_NEED_AN_ANSWER = [
    "unknown method", "unknown tool", "tools/call arguments list",
    "tools/call operation null", "tools/call vsc no bridge", "tools/call gdb missing",
    "nan argument", "infinity argument", "huge line 5MB", "huge tool name",
]


@pytest.mark.parametrize("label", REQUESTS_THAT_NEED_AN_ANSWER)
def test_bad_requests_get_an_answer_rather_than_silence(server, label):
    message = dict(HOSTILE[label]) if isinstance(HOSTILE[label], dict) else json.loads(HOSTILE[label])
    message["id"] = server.new_id()
    server.send(message)
    reply = server.wait_for(message["id"], timeout=30)
    assert reply is not None, f"{label}: no answer"
    if "result" in reply:
        assert reply["result"].get("isError") is True, reply
    else:
        assert "error" in reply, reply


def test_a_hundred_bad_tool_calls_back_to_back(server):
    ids = []
    for i in range(100):
        request_id = server.new_id()
        ids.append(request_id)
        server.send({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                     "params": call("gdb_exec", {"operation": "step", "count": -i})})
    answered = {request_id: server.wait_for(request_id, timeout=30) for request_id in ids}
    assert all(answered.values()), [k for k, v in answered.items() if v is None]
    assert server.ping()


# -- a request stuck on an unresponsive bridge -------------------------------------


@pytest.fixture
def silent_bridge(home):
    """A 'VS Code bridge' that accepts connections and never answers."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]
    held: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
                held.append(conn)
            except OSError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    bridges = home / ".buddy-debugger" / "bridges"
    bridges.mkdir(parents=True, exist_ok=True)
    descriptor = bridges / "silent.json"
    descriptor.write_text(json.dumps({
        "pid": os.getpid(), "token": "t", "transport": "tcp",
        "host": "127.0.0.1", "port": port, "startedAt": 1,
    }))
    try:
        yield
    finally:
        descriptor.unlink()
        stop.set()
        thread.join()
        for conn in held:
            conn.close()
        listener.close()


def test_stuck_request_does_not_block_others_and_can_be_cancelled(server, silent_bridge):
    stuck_id = server.new_id()
    server.send({"jsonrpc": "2.0", "id": stuck_id, "method": "tools/call",
                 "params": call("vsc_session", {"operation": "status"})})
    time.sleep(0.5)
    # Other requests are served while that one waits on the bridge.
    started = time.monotonic()
    assert server.ping()
    listed = server.request("tools/list")
    assert listed is not None and len(listed.get("result", {}).get("tools", [])) == 8, listed
    other = server.request("tools/call", call("gdb_exec", {"operation": "step", "count": 0}))
    assert other is not None and other["result"]["isError"] is True
    assert time.monotonic() - started < PROMPT

    server.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                 "params": {"requestId": stuck_id, "reason": "test"}})
    # The cancelled call ends now, as an error -- not after the bridge timeout.
    reply = server.wait_for(stuck_id, timeout=PROMPT)
    assert reply is not None, "the cancelled call was never answered"
    assert "cancel" in json.dumps(reply).lower(), reply
    assert server.proc.poll() is None, "\n".join(server.stderr[-30:])
    assert server.ping()
    again = server.request("tools/call", call("gdb_session", {"operation": "status"}))
    assert again is not None


def test_server_exits_cleanly_when_the_client_goes_away(home):
    s = StdioServer(home)
    s.initialize()
    s.proc.stdin.close()
    assert s.proc.wait(timeout=15) is not None


def test_cancelling_calls_repeatedly_never_ends_the_session(server, silent_bridge):
    """mcp 1.10 ended the whole session on the first cancelled request."""
    for _ in range(10):
        stuck_id = server.new_id()
        server.send({"jsonrpc": "2.0", "id": stuck_id, "method": "tools/call",
                     "params": call("vsc_session", {"operation": "status"})})
        time.sleep(0.1)
        server.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                     "params": {"requestId": stuck_id}})
        assert server.wait_for(stuck_id, timeout=PROMPT) is not None
    assert server.proc.poll() is None, "\n".join(server.stderr[-30:])
    assert server.ping()


def test_cancelling_a_finished_or_unknown_request_is_harmless(server):
    done = server.request("tools/call", call("gdb_session", {"operation": "status"}))
    assert done is not None
    for request_id in (done["id"], 424242, "not-a-request", None):
        server.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                     "params": {"requestId": request_id}})
    assert server.ping()


def test_a_second_initialize_does_not_break_later_requests(server):
    """mcp 1.10 stayed 'initializing' after a repeated initialize."""
    again = server.request("initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "again", "version": "0"},
    })
    assert again is not None
    listed = server.request("tools/list")
    assert listed is not None and len(listed.get("result", {}).get("tools", [])) == 8, listed
    status = server.request("tools/call", call("gdb_session", {"operation": "status"}))
    assert status is not None and "result" in status, status
