"""An in-process stand-in for the VS Code bridge extension.

Serves the same HTTP contract as vscode-extension/extension.js over loopback
TCP, so the Python client can be tested without VS Code.  Tests script it by
pushing events and setting DAP responses.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

#: Mirrors OPTIONAL_REQUESTS in vscode-extension/extension.js.
OPTIONAL_REQUESTS = {
    "breakpointLocations": "supportsBreakpointLocationsRequest",
    "cancel": "supportsCancelRequest",
    "completions": "supportsCompletionsRequest",
    "configurationDone": "supportsConfigurationDoneRequest",
    "dataBreakpointInfo": "supportsDataBreakpoints",
    "disassemble": "supportsDisassembleRequest",
    "exceptionInfo": "supportsExceptionInfoRequest",
    "goto": "supportsGotoTargetsRequest",
    "gotoTargets": "supportsGotoTargetsRequest",
    "loadedSources": "supportsLoadedSourcesRequest",
    "modules": "supportsModulesRequest",
    "readMemory": "supportsReadMemoryRequest",
    "restart": "supportsRestartRequest",
    "restartFrame": "supportsRestartFrame",
    "reverseContinue": "supportsStepBack",
    "setDataBreakpoints": "supportsDataBreakpoints",
    "setExpression": "supportsSetExpression",
    "setFunctionBreakpoints": "supportsFunctionBreakpoints",
    "setInstructionBreakpoints": "supportsInstructionBreakpoints",
    "setVariable": "supportsSetVariable",
    "stepBack": "supportsStepBack",
    "stepInTargets": "supportsStepInTargetsRequest",
    "terminate": "supportsTerminateRequest",
    "terminateThreads": "supportsTerminateThreadsRequest",
    "writeMemory": "supportsWriteMemoryRequest",
}

#: A dap_responses value that never answers -- a wedged debug adapter.
HANG = object()


class AdapterError(Exception):
    """A dap_responses value: the adapter answers the request with this error."""


class FakeBridge:
    def __init__(self, *, token: str = "test-token") -> None:
        self.token = token
        self.server: asyncio.AbstractServer | None = None
        self.port = 0
        self.socket_path: str | None = None

        self.seq = 0
        self.events: list[dict[str, Any]] = []
        self._wakeup = asyncio.Event()

        # Scriptable state
        self.sessions: list[dict[str, Any]] = []
        self.active_session_id: str | None = None
        self.workspace_folders: list[dict[str, str]] = []
        self.dap_responses: dict[str, Any] = {}
        self.program_output = ""
        #: Output by session id, for tests with several sessions.
        self.session_output: dict[str, str] = {}
        self.breakpoints: list[dict[str, Any]] = []
        self.configs: list[dict[str, Any]] = []
        self.launch_should_fail = False
        #: Tasks the next launch runs; those with an exit code count as failed.
        self.launch_tasks: list[dict[str, Any]] = []
        self.editor: dict[str, Any] | None = None
        self.problems: list[dict[str, Any]] = []
        self.tasks: list[dict[str, Any]] = []
        #: Appended verbatim to every /events answer: junk a buggy or
        #: future bridge might send, to test the client tolerates it.
        self.extra_events: list[Any] = []
        #: What /status advertises, as the extension's FEATURES; set to None
        #: to play a bridge from before these existed.
        self.features: list[str] | None = [
            "resumeTracking", "uiResume", "breakpointIds", "multiSession", "logpointOutput",
            "editorContext",
        ]

        #: every DAP command the client sent, for assertions
        self.dap_calls: list[tuple[str, dict[str, Any]]] = []
        #: the session each of those went to
        self.dap_sessions: list[str] = []
        self.requests: list[str] = []

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def start_unix(self, path: str) -> None:
        """Serve over a Unix domain socket, as the extension does on Linux."""
        self.socket_path = path
        self.server = await asyncio.start_unix_server(self._handle, path)

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    def discovery_info(self, **overrides: Any) -> dict[str, Any]:
        info: dict[str, Any] = {
            "pid": os.getpid(),
            "token": self.token,
            "startedAt": int(time.time() * 1000),
            "workspaceName": "test",
            "workspaceFolders": [f["path"] for f in self.workspace_folders],
        }
        if self.socket_path:
            info["transport"] = "unix"
            info["socketPath"] = self.socket_path
        else:
            info["transport"] = "tcp"
            info["host"] = "127.0.0.1"
            info["port"] = self.port
        info.update(overrides)
        return info

    # -- scripting ----------------------------------------------------------

    def push_event(self, type_: str, **body: Any) -> dict[str, Any]:
        self.seq += 1
        event = {"seq": self.seq, "time": int(time.time() * 1000), "type": type_}
        event.update(body)
        self.events.append(event)
        self._wakeup.set()
        self._wakeup = asyncio.Event()
        return event

    def set_stopped(
        self, *, reason: str = "breakpoint", thread_id: int = 1, session_id: str = "s1"
    ) -> None:
        for session in self.sessions:
            if session["id"] == session_id:
                session["stopped"] = True
                session["lastStop"] = {"reason": reason, "threadId": thread_id}
                session["threadId"] = thread_id
        self.push_event("stopped", reason=reason, threadId=thread_id, sessionId=session_id)

    def add_session(
        self,
        *,
        id: str = "s1",
        name: str = "Debug",
        type: str = "cppdbg",
        capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session = {
            "id": id,
            "name": name,
            "type": type,
            "workspaceFolder": None,
            "stopped": False,
            "lastStop": None,
            "threadId": None,
            "capabilities": capabilities,
        }
        self.sessions.append(session)
        self.active_session_id = id
        return session

    # -- HTTP ---------------------------------------------------------------

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return

        text = head.decode("utf-8", "replace")
        lines = text.split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers = {}
        for line in lines[1:]:
            if ": " in line:
                key, value = line.split(": ", 1)
                headers[key.lower()] = value

        body: dict[str, Any] = {}
        length = int(headers.get("content-length", 0) or 0)
        if length:
            raw = await reader.readexactly(length)
            body = json.loads(raw.decode("utf-8") or "{}")

        self.requests.append(f"{method} {target}")

        if headers.get("authorization") != f"Bearer {self.token}":
            await self._respond(writer, 401, {"ok": False, "error": "bad token"})
            return

        path, _, query_string = target.partition("?")
        query = {}
        for pair in query_string.split("&"):
            if "=" in pair:
                key, value = pair.split("=", 1)
                query[key] = value

        try:
            payload = await self._route(method, path, query, body)
            await self._respond(writer, 200, payload)
        except Exception as exc:  # noqa: BLE001 - mirrors the extension
            await self._respond(writer, 400, {"ok": False, "error": str(exc)})

    async def _respond(
        self, writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]
    ) -> None:
        content = json.dumps(payload).encode("utf-8")
        head = (
            f"HTTP/1.1 {status} OK\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(content)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(head + content)
        await writer.drain()
        writer.close()

    async def _route(
        self, method: str, path: str, query: dict[str, str], body: dict[str, Any]
    ) -> dict[str, Any]:
        if path == "/status":
            status = {
                "ok": True,
                "lastSeq": self.seq,
                "activeSessionId": self.active_session_id,
                "sessions": self.sessions,
                "workspaceFolders": self.workspace_folders,
            }
            if self.features is not None:
                status["features"] = self.features
                status["version"] = "0.2.1"
            return status

        if path == "/request":
            # Same validation, capability gate and timeout as routeRequest().
            command = body.get("command") if isinstance(body, dict) else None
            if not isinstance(command, str) or not command.strip():
                raise RuntimeError('/request needs a "command" field holding a DAP request name')
            args = body.get("args")
            args = {} if args is None else args
            if not isinstance(args, dict):
                raise RuntimeError('/request "args" must be a JSON object')
            session = next(
                (s for s in self.sessions if s["id"] == (body.get("sessionId") or self.active_session_id)),
                None,
            )
            if session is None:
                raise RuntimeError("No active debug session.")
            flag = OPTIONAL_REQUESTS.get(command)
            caps = session.get("capabilities")
            if flag and isinstance(caps, dict) and not caps.get(flag):
                raise RuntimeError(
                    f"the '{session['type']}' debug adapter does not support the "
                    f"'{command}' request (it did not advertise {flag}), so it was not sent."
                )
            self.dap_calls.append((command, args))
            self.dap_sessions.append(session["id"])
            if command not in self.dap_responses:
                raise RuntimeError(f"unscripted DAP command: {command}")
            response = self.dap_responses[command]
            timeout_ms = body.get("timeoutMs")
            timeout = timeout_ms / 1000 if isinstance(timeout_ms, (int, float)) and timeout_ms > 0 else 30.0
            if response is HANG:
                await asyncio.sleep(timeout)
                raise RuntimeError(
                    f"the debug adapter did not answer '{command}' within {round(timeout)}s"
                )
            if callable(response):
                response = response(args)
            if isinstance(response, Exception):
                raise RuntimeError(str(response))
            return {"ok": True, "command": command, "body": response}

        if path == "/events":
            since = int(query.get("since", 0))
            wait = float(query.get("wait", 0))
            matching = [e for e in self.events if e["seq"] > since]
            if not matching and wait > 0:
                waiter = self._wakeup
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
                matching = [e for e in self.events if e["seq"] > since]
            return {"ok": True, "events": matching + self.extra_events, "lastSeq": self.seq}

        if path == "/output":
            out, self.program_output = self.program_output, ""
            wanted = query.get("sessionId")
            for key in [k for k in self.session_output if wanted in (None, k)]:
                out += self.session_output.pop(key)
            return {"ok": True, "output": out}

        if path == "/configs":
            return {
                "ok": True,
                "workspaces": [
                    {
                        "folder": "test",
                        "path": "/tmp/ws",
                        "configurations": self.configs,
                    }
                ],
            }

        if path in ("/editor", "/problems") and "editorContext" not in (self.features or []):
            raise RuntimeError(f"unknown route {path}")

        if path == "/editor":
            return {"ok": True, "editor": self.editor, "openFiles": []}

        if path == "/problems":
            order = ["error", "warning", "info", "hint"]
            worst = order.index(query["severity"])
            found = [p for p in self.problems if order.index(p["severity"]) <= worst]
            counts = {s: sum(p["severity"] == s for p in self.problems) for s in order}
            return {
                "ok": True, "counts": counts, "matching": len(found),
                "problems": found, "tasks": self.tasks,
            }

        if path == "/launch":
            ran = []
            for task in self.launch_tasks:
                started = self.push_event("taskStarted", name=task["name"])
                ran.append({"startedAt": started["seq"], **task})
            self.tasks += ran
            if self.launch_should_fail:
                raise RuntimeError("VS Code refused to start the configuration")
            taken = {s["id"] for s in self.sessions}
            fresh = next(f"s{n}" for n in range(1, 1000) if f"s{n}" not in taken)
            session = self.add_session(id=fresh, name=body.get("name", "Debug"))
            self.push_event("sessionStarted", sessionId=session["id"])
            return {
                "ok": True, "started": True, "lastSeq": self.seq, "session": session,
                "failedTasks": [t for t in ran if t["exitCode"]],
            }

        if path == "/stop":
            wanted = body.get("sessionId") or self.active_session_id
            self.sessions = [s for s in self.sessions if s["id"] != wanted]
            if self.active_session_id == wanted:
                self.active_session_id = self.sessions[0]["id"] if self.sessions else None
            return {"ok": True, "stopped": True}

        if path == "/breakpoints":
            if method == "GET":
                return {"ok": True, "breakpoints": self.breakpoints}
            action = body.get("action", "add")
            if action == "clear":
                self.breakpoints.clear()
            elif action == "add":
                self.breakpoints.extend(body.get("breakpoints", []))
            elif action == "remove":
                doomed = body.get("breakpoints", [])
                held = list(self.breakpoints)
                self.breakpoints = [b for b in held if b not in doomed]
                return {
                    "ok": True,
                    "removed": len(held) - len(self.breakpoints),
                    "notFound": [d for d in doomed if d not in held],
                    "breakpoints": self.breakpoints,
                }
            return {"ok": True, "breakpoints": self.breakpoints}

        raise RuntimeError(f"unknown route {path}")
