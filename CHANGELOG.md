# Changelog

Changes that users notice, newest first. The VS Code extension's own changes
are also listed in [vscode-extension/CHANGELOG.md](vscode-extension/CHANGELOG.md).

## 0.2.1

### Added

- `triage` on `gdb_inspect` and `vsc_inspect`: a crash's signal, faulting
  address, backtrace with locals, source, registers and other threads in one
  call. Works on core dumps too.
- `gdb_exec` `trace`: record expressions over many breakpoint hits into one
  table, without stopping at each.
- VS Code logpoints: breakpoints with a `logMessage`, whose output reaches the
  agent as program output.
- `vsc_inspect` `editor`: the file, cursor, selection and unsaved edits the
  user is looking at.
- `vsc_inspect` `problems`: errors from VS Code's Problems panel, and how
  recent tasks ended.
- A `vsc_session` `launch` whose build fails now reports the failed task and
  the compiler's errors at once, instead of waiting for VS Code's "debug
  anyway?" dialog to be answered.
- CI now runs the tests on macOS as well as Linux and Windows.

### Fixed

- Changes to structs, arrays and containers were missed when stepping, and
  `frame` didn't show their values.
- Output from gdb `dprintf` breakpoints was lost.
- `gdb_breakpoint` `list` failed whenever a `dprintf` breakpoint existed.
- `gdb_inspect` and `vsc_inspect` described themselves as read-only, although
  they include `write_memory`, `set_var` and `raw`.

## 0.2.0

### Added

- Several processes debugged in one VS Code window: `vsc_session` `status`
  lists them all and `select` picks one.
- `write_memory` and `set_var`, behind `allow_writes=true`.
- One-command installers and uninstallers for Linux, macOS, WSL and Windows.

### Changed

- Renamed from gdb-mcp to buddy_debugger.
- VS Code's UI follows a continue or step from the agent.

### Fixed

- Deleting VS Code breakpoints now works, by id, file and line, or function
  name.
- Many fixes for malformed input, and for sessions that end or restart while
  the agent is using them.

## 0.1.0

First version: the `gdb_*` tools for a standalone GDB, and the `vsc_*` tools
with the VS Code bridge extension.
