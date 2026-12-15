# buddy_debugger

[![tests](https://github.com/jatinnanda0871/buddy_debugger/actions/workflows/tests.yml/badge.svg)](https://github.com/jatinnanda0871/buddy_debugger/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

An MCP server that gives an AI agent real control of a C/C++ debugger, through
two backends:

- **`vsc_*`**: drives the VS Code debug session you're already in (F5), via a
  small companion extension.
- **`gdb_*`**: drives a standalone GDB the agent owns. Use it for core dumps,
  headless work, and attaching to processes.

```
                          ┌── vsc_* ──▶ bridge extension ──▶ VS Code debug session (cppdbg → gdb)
your AI tool ──MCP/stdio──┤
                          └── gdb_* ──▶ gdb --interpreter=mi3 ──▶ target / core dump
```

Why two? Linux allows one ptrace tracer per process, so once VS Code's adapter
is attached, a second `gdb attach` fails. A live F5 session can only be reached
through the adapter that already owns it.

The only dependency is the MCP SDK; the extension is zero-dependency JS.

## Install

Run this on the machine where the debugger runs. For Remote-SSH, WSL or Dev
Containers, that means the remote side.

```bash
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/install.sh | sh
```

```powershell
# Windows
irm https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/install.ps1 | iex
```

This installs the `buddy-debugger` server (with uv, pipx, or a private venv)
and the VS Code bridge extension, then prints the server's path. It does not
change your MCP client's config; for that, see the next section. Re-run it to
upgrade, including over an older `gdb-mcp` install: it removes the old
extension itself, but uninstall the old server first (`pip uninstall gdb-mcp`)
and point your MCP client at `buddy-debugger`. After installing, it runs
`buddy-debugger --check`, which loads the server and lists its tools, and
stops with the error if the server can't start. Optional settings:

| Variable | Effect |
| --- | --- |
| `BUDDY_DEBUGGER_REF` | Pin a branch or tag |
| `BUDDY_DEBUGGER_NO_EXTENSION=1` | Skip the extension |

### Uninstall

```bash
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/uninstall.sh | sh
```

```powershell
# Windows
irm https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/uninstall.ps1 | iex
```

Or run `uninstall.sh` / `uninstall.ps1` from a checkout.
This removes the server (uv tool, pipx or the private venv), the VS Code
extension (including pre-rename `gdb-mcp-bridge` copies) and
`~/.buddy-debugger`. It leaves your MCP client's config alone and prints the
command to remove the server from it, e.g.
`claude mcp remove --scope user buddy-debugger`.

The `gdb_*` tools need `gdb` on `PATH` (or `GDB_PATH`); the `vsc_*` tools don't.

<details>
<summary>Manual / development install</summary>

```bash
git clone https://github.com/jatinnanda0871/buddy_debugger.git && cd buddy_debugger
pip install -e '.[dev]'                                                 # server + test deps
cp -r vscode-extension ~/.vscode/extensions/tisec.buddy-debugger-bridge-0.2.1
```

On a Remote-SSH or Dev Containers host, copy the extension into
`~/.vscode-server/extensions/` instead.
</details>

## Connect your MCP client

**Claude Code:**

```bash
claude mcp add --scope user buddy-debugger -- buddy-debugger
```

**Other clients** (`.mcp.json`, Claude Desktop, Cursor, …):

```json
{
  "mcpServers": {
    "buddy-debugger": {
      "command": "buddy-debugger",
      "env": { "GDB_PATH": "/usr/bin/gdb" }
    }
  }
}
```

If `buddy-debugger` isn't on your client's `PATH`, use the full path the
installer printed. Reload VS Code, then run **Buddy Debugger Bridge: Show
Status** to check that the bridge is up.

### Configuration

| Variable | Default | Effect |
| --- | --- | --- |
| `GDB_PATH` | `gdb` | gdb binary for the `gdb_*` tools |
| `BUDDY_DEBUGGER_TOOLS` | `all` | `vscode` or `gdb` exposes only that backend |
| `BUDDY_DEBUGGER_VSCODE_HEX` | `1` | `0` leaves your VS Code session in decimal |
| `BUDDY_DEBUGGER_WORKSPACE` | — | Prefer the VS Code window whose workspace contains this path |

## Workflows

**Debug the session you're in.** You hit a breakpoint or crash after F5; the
agent inspects your live session without relaunching it:

```
vsc_session(operation="status")                       → stop reason, frame, source
vsc_inspect(operation="triage")                       → crash: backtrace with locals, fault address, threads
vsc_inspect(operation="frame", frame_id=id)           → locals and args
vsc_inspect(operation="raw", command="thread apply all bt")
```

**Verify a fix.** `vsc_session(operation="launch")` runs the same code path
as pressing F5, so your `preLaunchTask`, `envFile`, args and `cwd` all apply:

```
vsc_breakpoint(operation="set", breakpoints=[{file, line}])   → shows in your gutter
vsc_session(operation="launch", name="Debug my app")           → builds, runs, waits for the stop
vsc_exec(operation="step") … vsc_session(operation="terminate")
```

If the build fails, the launch error names the failed task and the compiler's
errors, without waiting for someone to answer VS Code's "debug anyway?" dialog.

**Point at code.** Put the cursor on a line or select some code and say "why is
this null?". These need no debug session:

```
vsc_inspect(operation="editor")                       → file, cursor line, selection, unsaved edits
vsc_inspect(operation="problems")                     → compiler errors, how recent tasks ended
```

**Post-mortem.** For example `gdb_session(operation="load_core", binary=…, core=…)`,
then `gdb_inspect(operation="triage")`: signal and faulting address,
backtrace with locals, source, registers and the other threads, in one answer.

**See how values change.** Instead of stopping at every iteration:

```
gdb_exec(operation="trace", location="parser.c:88",
         expressions=["i", "buf->len"], max_hits=50)      → one table, a row per hit
```

In VS Code, set a logpoint: a breakpoint with a `logMessage` such as
`"i={i} len={buf->len}"` prints instead of stopping.

**Embedded and cross-architecture targets (ARM, AArch64, RISC-V, ...).**
Connect to whatever serves the GDB remote protocol (OpenOCD, J-Link,
pyOCD, gdbserver, QEMU) with a gdb that knows the target CPU:

```
gdb_session(operation="connect", target="localhost:3333", binary="fw.elf",
            gdb_path="arm-none-eabi-gdb")        → halted at the current PC
gdb_breakpoint(operation="set", location="isr_uart", condition="len > 64",
               condition_evaluation="target")    → condition runs on the target
gdb_exec(operation="continue")
```

A distribution's plain `gdb` usually knows only the host CPU. Use
`gdb-multiarch` or the toolchain's own gdb, passed as `gdb_path` or set in
`GDB_PATH`. Asking a host-only gdb for another architecture fails with a
message that says this. `architecture`, `endian` and `sysroot` (on `start` and
`connect`) cover binaries gdb can't identify by itself. Use `download=true` to
load or flash the binary, and `extended=true` for `gdbserver --multi`, where
`gdb_exec run` starts programs. Memory, registers, disassembly, breakpoints,
watchpoints and writes work the same as on the host.

**Let it run, then stop it.** `continue` and `run` take
`wait_for_stop=false` to return as soon as the program is moving. Then call
`interrupt` (`pause` under VS Code) to halt it wherever it is, or
`wait_stop` to collect the next stop. `interrupt` also works when a
`continue` timed out. If gdb's own interrupt doesn't stop a local program, it
signals the program directly (SIGINT on Linux/macOS, a debug break on
Windows). It never signals a remote target, whose process IDs belong to another
machine.

## Tools

There are eight tools, the same four groups on each backend. Each takes an
`operation` plus that operation's arguments. Operations that exist on both
backends use the same names and arguments on both.

| Tool | Operations |
| --- | --- |
| `gdb_session` | `start`, `stop`, `status`, `attach`, `connect`, `load_core`, `record` |
| `gdb_exec` | `run`, `continue`, `interrupt`, `wait_stop`, `trace`, `step`, `next`, `finish`, `stepi`, `nexti`, `until`, `return`, `reverse-{continue,step,next,finish}` |
| `gdb_breakpoint` | `set`, `watch`, `list`, `delete`, `enable`, `disable`, `modify` |
| `gdb_inspect` | `triage`, `backtrace`, `frame`, `eval`, `threads`, `select_thread`, `registers`, `memory`, `write_memory`, `set_var`, `globals`, `disassemble`, `source`, `program_output`, `raw` |
| `vsc_session` | `status` (call this first), `select`, `configs`, `launch`, `terminate` |
| `vsc_exec` | `continue`, `next`, `step`, `finish`, `pause`, `wait_stop` |
| `vsc_breakpoint` | `list`, `set`, `delete`, `clear` |
| `vsc_inspect` | `triage`, `backtrace`, `frame`, `eval`, `threads`, `memory`, `write_memory`, `set_var`, `globals`, `disassemble`, `program_output`, `editor`, `problems`, `raw` |

`gdb_*` tools also take an optional `session` name, so you can hold several
targets open at once.

Behaviour worth knowing:

- **Resume and step operations wait for the real stop.** On timeout they
  report `state: "running"`; they never invent a stop. `wait_for_stop=false`
  returns at once instead.
- **VS Code's UI follows the agent.** A `continue` or step from the agent goes
  through VS Code's own Continue/Step command where it can, so the editor
  shows the program running rather than still paused. `pause` on a program
  that is already stopped returns at once.
- **Several processes in VS Code.** `vsc_session` `status` lists every process
  being debugged in the window, not only the one selected in the debug toolbar.
  The agent switches with `vsc_session(operation="select", session=<id, pid or
  name>)`; omit `session` to follow VS Code's selection again. Your own
  selection in VS Code doesn't change. Launching a process next to others
  selects the new one. Waits, output and `terminate` apply to the selected
  process; if another one stops meanwhile, the result says so under
  `other_sessions_stopped`. Breakpoints are shared by all processes, as in
  VS Code.
- **Deleting VS Code breakpoints** matches the ones VS Code already holds,
  by file and line, function name, or an `id` from `list`. It reports any that
  matched nothing. Setting a breakpoint on a line that already has one
  replaces it, so `set` also changes a condition.
- **Conditions can run on the target.** `condition_evaluation="target"` on
  `gdb_breakpoint` `set`/`modify` sends conditions to a remote stub such as
  gdbserver. A breakpoint whose condition is false then never stops the
  target, which matters on a hot path or a slow link. gdb falls back to host
  evaluation, with a warning, where the target can't do it.
- **Every stop reports the whole picture:** reason, thread, frame, source lines
  and locals. Repeated stops in the same function return only the locals that
  changed. Structs, arrays and containers are compared too; those only partly
  shown (past 200 elements, or an adapter's `{...}`) are listed under
  `partly_compared` rather than counted as unchanged.
- **A trace cleans up after itself.** It ends after `max_hits`, at any other
  stop, or on timeout, which halts the program; `ended` says which. The program
  is left stopped and the trace's breakpoint is removed, also when the call is
  cancelled.
- **Logging breakpoints report back.** gdb's `dprintf` (through `raw`) comes
  back as `dprintf_output`, and VS Code logpoints in `program_output`. A
  logpoint needs some fixed text in its message: that is how its lines are
  told apart from the rest of the Debug Console.
- **Build errors come from VS Code's Problems panel.** A task's errors appear
  there only if the task has a `problemMatcher` (such as `$gcc`) in
  `tasks.json`. Without one, a failed launch can still name the task and its
  exit code. `source` tells compiler errors (`gcc`) from the editor's own
  analysis (`C/C++`, `clangd`).
- **Globals aren't locals.** `frame` shows locals and arguments only; use
  `globals` with an anchored `pattern` such as `'^g_'`.
- **Everything is hex,** on both backends. `memory` dumps rows with an ASCII
  gutter, and `vsc_inspect` also accepts expressions such as `&buf` as an
  `address`.
- **A failed call fails alone.** Bad arguments, a request the debug adapter
  doesn't implement, a crashed or silent gdb, or a call the client cancels
  all come back as an error for that one call; the server and the debug
  session carry on. Optional DAP requests (`disassemble`, `readMemory`, ...)
  are only sent if the adapter advertised them.
- **Nothing waits forever.** Timeouts are capped at an hour and cover time
  spent queued behind a slow command; step counts (10,000), memory reads
  (65,536 words) and similar sizes are bounded too.

## VS Code bridge

The extension in [vscode-extension/](vscode-extension/) is deliberately thin.
It forwards DAP requests, records debug events, and launches configurations.
All the interpretation happens in `buddy_debugger/vscode_bridge.py`.

**Discovery.** On startup the extension starts a local HTTP server: a `0600`
Unix socket in `$TMPDIR`, or a loopback TCP port on Windows. It writes the
address and a fresh 32-byte bearer token to
`~/.buddy-debugger/bridges/<vscode-pid>.json`. The server picks the live
window whose workspace contains your working path, so several windows can
coexist.

**HTTP routes** (each needs `Authorization: Bearer <token>`): `GET /status`,
`POST /request` (any DAP request), `GET /events?since=N&wait=S` (long-poll for
stops), `GET /output?sessionId=ID`, `GET /configs`, `GET /editor?context=N`,
`GET /problems?severity=S&file=F`, `POST /launch`, `POST /stop`, and
`GET`/`POST /breakpoints`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `buddyDebuggerBridge.enabled` | `true` | Run the bridge |
| `buddyDebuggerBridge.transport` | `auto` | `auto` \| `unix` \| `tcp` |
| `buddyDebuggerBridge.port` | `0` | TCP port; `0` picks a free one |

Commands: **Buddy Debugger Bridge: Show Status / Restart Server** (which
issues a new token) **/ Copy Endpoint Info**.

## Safety

- `eval` blocks inferior function calls unless you pass `allow_function_calls=true`.
- `write_memory` and `set_var` change the live program, so they refuse to run
  unless you pass `allow_writes=true`. `write_memory` takes hex bytes in
  memory order (at most 64 KiB) and reads them back. `gdb_inspect`'s
  `set_var` refuses values that call functions in the target; under VS Code
  that depends on the debug session's own settings.
- `gdb_session` `stop` detaches rather than kills, from an attached process
  or a remote target alike; pass `kill=true` to kill. `attach` and `connect`
  freeze the target until you continue it.
- `record` (needed for the `reverse-*` operations) is slow. Start it after
  stepping past calls into code without line info, such as `strlen`, or a
  single step can take minutes.
- `raw` runs arbitrary GDB commands, including `shell`. For a read-only
  posture, don't expose `gdb_inspect` / `vsc_inspect`.
- `raw` refuses commands that would make GDB wait for more lines (`python`,
  `define`, `commands`, `if`, `while`, ...), since those hang the session.
  Use the one-line form (`python print(1)`) or put the block in a file and
  `source` it. Arguments containing newlines are refused for the same reason.
- `editor` returns the file you have open and any text you selected, to the
  agent only when it asks. That includes files such as `.env`.
- The bridge socket is `0600`, with a fresh token per VS Code window.

Anyone who can call these tools can read the target's memory and run commands
as your user. Scope it accordingly.

## Programs run with sudo or in Docker

The `vsc_*` tools work on anything VS Code itself is debugging, so there it's
enough that VS Code can debug the program. The `gdb_*` tools start their own
gdb, which needs permission to trace the program.

**Run with sudo.** A normal user can't trace a root process, whatever
`ptrace_scope` says. Either:

- Let gdbserver run as root, then connect to it. Attach to the program itself,
  not to the `sudo` process that started it:

  ```bash
  sudo gdbserver --attach localhost:1234 <pid>     # or: sudo gdbserver localhost:1234 ./app
  ```

  `gdb_session(operation="connect", target="localhost:1234", binary="./app")`

- Or run gdb itself as root, through a small script. Set `GDB_PATH` to it for
  the `gdb_*` tools, or `miDebuggerPath` in launch.json for VS Code:

  ```sh
  #!/bin/sh
  exec sudo -n /usr/bin/gdb "$@"
  ```

  There is nowhere to type a password, so sudoers must allow it without one
  (`you ALL=(root) NOPASSWD: /usr/bin/gdb`). gdb can run any command, so that
  gives your user, and the agent, full root access.

**In Docker.** Start the container with `--cap-add=SYS_PTRACE`. Then either:

- Install this server and gdb inside the container, and have your MCP client
  start it there: `docker exec -i <container> buddy-debugger`. With VS Code Dev
  Containers, run the installer in the container, so that the extension is
  there too.
- Or publish a port (`-p 127.0.0.1:1234:1234`), run `gdbserver :1234 ./app` in
  the container, and `connect` to `localhost:1234` from the host.

Don't point `GDB_PATH` at a `docker exec ... gdb` script: process ids inside
the container mean something else on the host, so an interrupt could hit the
wrong process.

## Linux gotchas

- **Attach fails?** Run `sudo sysctl -w kernel.yama.ptrace_scope=0`, or grant
  `CAP_SYS_PTRACE`. In containers, use `--cap-add=SYS_PTRACE`.
- **No core file?** Run `ulimit -c unlimited` and check
  `/proc/sys/kernel/core_pattern`. If it's handled by systemd-coredump, export
  one with `coredumpctl dump <pid> --output=core`.
- **Bare addresses in backtraces?** Build with `-g`, and install the
  `-dbg`/`-debuginfo` packages for system libraries.

## Tests

```bash
pip install -e '.[dev]' && pytest -q
```

Unit, protocol and contract tests run anywhere. The tests in `tests/live/`
drive real gdb (they skip unless `gdb` and `clang++` are present) and real
VS Code (they need `BUDDY_DEBUGGER_LIVE_BRIDGE=1`).
`tests/live/test_live_remote.py` debugs 32-bit ARM and AArch64 programs under
QEMU with `gdb-multiarch`, and checks target-side conditions against
`gdbserver`. It skips unless those tools and the cross linkers
(`arm-linux-gnueabihf-ld`, `aarch64-linux-gnu-ld`) are present. The contract tests check
that `extension.js`, the fake bridge and the Python client agree, route for
route; `test_extension_js.py` runs the real `extension.js` under Node (skipped
without `node`). The `test_negative_*` files throw malformed, out-of-range and
hostile input at every layer, down to raw JSON-RPC over stdio.
