# Troubleshooting

## Setup

- **The agent says no VS Code window is running the bridge.** Reload the
  VS Code window after installing, then run **Buddy Debugger Bridge: Show
  Status** from the Command Palette. With Remote-SSH, WSL or Dev Containers,
  the server and the extension must both be installed on the remote side.
- **`vsc_session` `status` warns that the extension is older than the
  server.** Run the installer again, then reload the VS Code window.
- **Several VS Code windows are open and the agent uses the wrong one.** Set
  `BUDDY_DEBUGGER_WORKSPACE` to a path inside the right workspace.
- **The MCP client can't start `buddy-debugger`.** Use the full path the
  installer printed, and run `buddy-debugger --check` to see the error.

## Linux

- **Attach fails.** Run `sudo sysctl -w kernel.yama.ptrace_scope=0`, or grant
  `CAP_SYS_PTRACE`. In containers, use `--cap-add=SYS_PTRACE`.
- **No core file.** Run `ulimit -c unlimited` and check
  `/proc/sys/kernel/core_pattern`. If cores go to systemd-coredump, export one
  with `coredumpctl dump <pid> --output=core`.
- **Backtraces show bare addresses.** Build with `-g`, and install the
  `-dbg` or `-debuginfo` packages for system libraries.
- **`std::string` and other library types show no members with clang.**
  clang leaves out debug information for library types by default; build with
  `-fstandalone-debug`.

## Programs run with sudo

The `vsc_*` tools work on anything VS Code itself can debug. The `gdb_*` tools
start their own gdb, which needs permission to trace the program, and a normal
user can't trace a root process, whatever `ptrace_scope` says. Either:

- Run gdbserver as root, and connect to it. Attach to the program itself, not
  to the `sudo` process that started it:

  ```bash
  sudo gdbserver --attach localhost:1234 <pid>     # or: sudo gdbserver localhost:1234 ./app
  ```

  Then `gdb_session(operation="connect", target="localhost:1234", binary="./app")`.

- Or run gdb itself as root, through a small script. Set `GDB_PATH` to it for
  the `gdb_*` tools, or `miDebuggerPath` in launch.json for VS Code:

  ```sh
  #!/bin/sh
  exec sudo -n /usr/bin/gdb "$@"
  ```

  There's nowhere to type a password, so sudoers must allow it without one
  (`you ALL=(root) NOPASSWD: /usr/bin/gdb`). gdb can run any command, so this
  gives your user, and the agent, full root access.

## Programs in Docker

Start the container with `--cap-add=SYS_PTRACE`. Then either:

- Install this server and gdb inside the container, and have your MCP client
  start it there: `docker exec -i <container> buddy-debugger`. With VS Code
  Dev Containers, run the installer in the container, so that the extension
  is there too.
- Or publish a port (`-p 127.0.0.1:1234:1234`), run `gdbserver :1234 ./app` in
  the container, and `connect` to `localhost:1234` from the host.

Don't point `GDB_PATH` at a `docker exec ... gdb` script: process IDs inside
the container mean something else on the host, so an interrupt could hit the
wrong process.

## Still stuck?

Open an [issue](https://github.com/jatinnanda0871/buddy_debugger/issues/new/choose)
with the output of `buddy-debugger --check`, your operating system, and what
the agent tried.
