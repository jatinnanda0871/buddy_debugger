# Architecture

```
                          ┌── vsc_* ──▶ bridge extension ──▶ VS Code debug session (cppdbg → gdb)
your AI tool ──MCP/stdio──┤          (HTTP, local only)       (Debug Adapter Protocol)
                          └── gdb_* ──▶ gdb --interpreter=mi3 ──▶ program, core dump or remote target
```

The MCP client starts `buddy-debugger` and talks to it over stdio. The server
offers two sets of tools:

- **`gdb_*`** starts and owns its own gdb processes and talks to them over
  GDB/MI, gdb's machine interface.
- **`vsc_*`** reaches a debug session VS Code already owns, through a small
  extension that forwards Debug Adapter Protocol (DAP) requests.

There are two because Linux allows one tracer per process. Once VS Code's
debug adapter is attached, a second gdb can't attach, so a live F5 session can
only be reached through the adapter that already owns it.

## Source layout

| Path | Role |
| --- | --- |
| [`server.py`](../src/buddy_debugger/server.py) | The MCP server: tool schemas, routing each `operation` to its handler, turning every failure into an error for that one call, and client cancellation |
| [`tools.py`](../src/buddy_debugger/tools.py) | `Debugger`, the `gdb_*` backend: named gdb sessions and every operation on them |
| [`session.py`](../src/buddy_debugger/session.py) | `GdbSession`: one gdb process, its MI commands and replies, stop events and program output |
| [`mi.py`](../src/buddy_debugger/mi.py) | Parser for GDB/MI output records |
| [`vscode_bridge.py`](../src/buddy_debugger/vscode_bridge.py) | `VSCodeDebugger`, the `vsc_*` backend: finds the bridge, and implements each operation with DAP requests |
| [`guard.py`](../src/buddy_debugger/guard.py) | Input checks shared by both backends: single-line strings, quoting, number ranges, blocked gdb commands |
| [`vscode-extension/extension.js`](../vscode-extension/extension.js) | The bridge extension: plain JavaScript with no dependencies and no build step |

The only runtime dependency is the MCP Python SDK.

## Design rules

- **One call, one answer.** A stop reports reason, frame, source and the
  locals that changed, and `triage` returns a crash's whole picture, so the
  agent needs fewer round trips.
- **Never pretend.** Resumes wait for the real stop event, and a timeout
  reports the program as running rather than inventing a stop.
- **A failed call fails alone.** Any exception becomes an error result for
  that call. The MCP session, the gdb process and the VS Code session carry
  on.
- **Everything is bounded.** Timeouts, step counts, memory sizes and text
  sizes all have ceilings, so one request can't run forever or return
  megabytes.
- **The extension stays thin.** It forwards requests and records events; the
  Python side does the interpreting, where it can be tested without VS Code.
- **Both backends speak the same language.** Shared operations have the same
  names and arguments, and both show numbers in hex.

## The VS Code bridge

### Discovery

When VS Code starts, the extension starts a local HTTP server: a Unix socket
in `$TMPDIR` with mode `0600` on Linux and macOS, or a loopback TCP port on
Windows. It writes the address and a new random 32-byte bearer token to
`~/.buddy-debugger/bridges/<vscode-pid>.json`, readable only by the user. The
server reads these files and deletes those of windows that are no longer
running. It picks the window whose workspace contains
`BUDDY_DEBUGGER_WORKSPACE` if that's set, and otherwise the most recently
started window.

### HTTP routes

Every request needs `Authorization: Bearer <token>`.

| Route | Purpose |
| --- | --- |
| `GET /status` | Version, features, and every debug session in the window with its state |
| `POST /request` | Send any DAP request to a session |
| `GET /events?since=N&wait=S` | Long-poll for debug events such as stops |
| `GET /output?sessionId=ID` | Collect a session's program output |
| `GET /configs` | The launch.json configurations |
| `POST /launch`, `POST /stop` | Start a configuration, as F5 does, or stop a session |
| `GET`, `POST /breakpoints` | List, add, remove or clear VS Code's breakpoints |
| `GET /editor?context=N` | The open file, cursor, selection and nearby lines |
| `GET /problems?severity=S&file=F` | The Problems panel, and how recent tasks ended |

`/status` lists `features`. The server uses them to tell an older extension
from a current one and to say when it needs updating.

### Commands

**Buddy Debugger Bridge: Show Status**, **Restart Server** (which issues a new
token) and **Copy Endpoint Info**.

## Tests

[`tests/`](../tests/) runs without gdb or VS Code: `fake_gdb.py` and
`fake_bridge.py` stand in for them. Contract tests check that `extension.js`,
the fake bridge and the Python client agree route by route, and
`test_extension_js.py` runs the real `extension.js` under Node with a stand-in
`vscode` module. The `test_negative_*` files throw malformed, out-of-range and
hostile input at every layer, down to raw JSON-RPC over stdio.

[`tests/live/`](../tests/live/) drives real gdb, QEMU and VS Code, and skips
whatever isn't installed. See [CONTRIBUTING.md](../CONTRIBUTING.md) for how to
run each part.
