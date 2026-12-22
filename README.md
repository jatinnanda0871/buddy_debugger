# buddy_debugger

[![tests](https://github.com/jatinnanda0871/buddy_debugger/actions/workflows/tests.yml/badge.svg)](https://github.com/jatinnanda0871/buddy_debugger/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Let your AI coding agent debug C and C++ programs with a real debugger.**

buddy_debugger is an [MCP](https://modelcontextprotocol.io) server. It gives
agents such as Claude Code, Cursor or Copilot a debugger they can drive
themselves: set breakpoints, step, read variables and memory, and explain a
crash. The agent no longer has to guess from source code or ask you to paste
a backtrace.

It works in two places:

- **Your VS Code debug session.** Press F5, stop at a breakpoint or a crash,
  and ask the agent what went wrong. It inspects the session you're already
  in, and VS Code's UI follows what it does.
- **A standalone GDB** that the agent runs itself, for core dumps, headless
  machines, attaching to processes, and remote or embedded targets (gdbserver,
  OpenOCD, QEMU) on any CPU architecture.

```
                          ┌── vsc_* ──▶ bridge extension ──▶ VS Code debug session (cppdbg → gdb)
your AI tool ──MCP/stdio──┤
                          └── gdb_* ──▶ gdb --interpreter=mi3 ──▶ program, core dump or remote target
```

## What the agent can do

- **Explain a crash in one call:** signal, faulting address, backtrace with
  locals, source, registers and the other threads.
- **Step through code** and see only the variables that changed, structs and
  containers included.
- **Watch values over time** without stopping: trace an expression across
  many hits, or set VS Code logpoints.
- **Fix and re-run:** launch your launch.json configuration exactly like F5.
  If the build fails, it sees the compiler errors and can fix them if asked.
- **Understand what you point at:** the file, line and code you have
  selected in VS Code.
- **Go low-level when needed:** memory dumps, disassembly, registers,
  watchpoints and reverse debugging.

## Quick start

**1. Install** on the machine where your program runs (for WSL, Remote-SSH or
Dev Containers, that's the remote side):

```bash
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/install.sh | sh
```

```powershell
# Windows
irm https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/install.ps1 | iex
```

This installs the `buddy-debugger` server and the VS Code bridge extension,
checks that the server starts, and prints its path.

**2. Connect your agent.** For Claude Code:

```bash
claude mcp add --scope user buddy-debugger -- buddy-debugger
```

For other clients, add this to their MCP configuration:

```json
{ "mcpServers": { "buddy-debugger": { "command": "buddy-debugger" } } }
```

**3. Reload VS Code** and start debugging. Then ask, for example:

> Why did it crash?
>
> Step through `parse_header` and tell me when `len` goes negative.
>
> Load `core.1234` for `./server` and find the bug.

The standalone GDB tools need `gdb` installed; the VS Code tools don't.

## Requirements

- Python 3.10 or later
- For the VS Code tools: VS Code 1.75 or later, and a debug extension for
  your language (for C/C++, Microsoft's C/C++ extension)
- For the standalone tools: GDB (tested with GDB 15; versions older than 8.1
  fall back to the older MI2 protocol). For other CPU architectures,
  `gdb-multiarch` or the toolchain's own gdb.

CI runs the tests on Linux, Windows and macOS, and against real GDB on Linux.
On Apple Silicon Macs GDB doesn't run, so use the VS Code tools there.

## Documentation

| | |
| --- | --- |
| [Installation](docs/install.md) | Options, upgrading, uninstalling, manual setup, configuration |
| [Tools and workflows](docs/tools.md) | Every tool and operation, with examples |
| [Safety](docs/safety.md) | What the agent can change, and how to limit it |
| [Troubleshooting](docs/troubleshooting.md) | sudo, Docker, ptrace, core dumps, missing symbols |
| [Architecture](docs/architecture.md) | How it works inside, and the VS Code bridge protocol |
| [Contributing](CONTRIBUTING.md) | Development setup, tests, and how to send changes |
| [Changelog](CHANGELOG.md) | What changed in each version |

## Security

The agent can read your program's memory and, through `raw`, run any gdb
command, including shell commands, as your user. Writes to the program need
an explicit `allow_writes=true`. Read [Safety](docs/safety.md) before giving
an agent automatic approval for these tools, and report vulnerabilities as
described in [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
