# Safety

A debugger has full control of the program it debugs. Anyone who can call
these tools can read the program's memory and run commands as your user, so
give an agent automatic approval only for what you're comfortable with.

## What changes things

| Operation | Effect | Guard |
| --- | --- | --- |
| `write_memory`, `set_var` | Change the running program | Refused unless the call passes `allow_writes=true` |
| `eval` | Evaluates an expression; calling functions in the program can change it | Function calls are blocked unless the call passes `allow_function_calls=true` |
| `raw` | Runs any gdb command, including `shell` | None. Treat it like a terminal |
| `gdb_exec` `return` | Pops a frame without running the rest of the function | None |
| `gdb_session` `attach`, `connect` | Freeze the target until it is continued | None |
| `vsc_session` `launch`, `terminate` | Start or stop your program, as F5 and Stop would | None |

Everything else only reads state or moves execution (continue, step,
breakpoints).

To keep an agent read-only, don't auto-approve `gdb_inspect` and `vsc_inspect`,
since they contain `raw` and the write operations, and approve those calls one
by one instead.

## Details

- `write_memory` takes hex bytes in memory order (at most 64 KiB) and reads
  them back. `gdb_inspect`'s `set_var` refuses values that would call
  functions in the program; under VS Code, that depends on the debug
  session's own settings.
- `gdb_session` `stop` detaches rather than kills, from an attached process
  and from a remote target alike; pass `kill=true` to kill.
- `raw` refuses commands that make gdb wait for more input (`python`,
  `define`, `commands`, `if`, `while`, ...), because those would hang the
  session. Use the one-line form (`python print(1)`), or put the block in a
  file and `source` it. Arguments containing newlines are refused for the
  same reason.
- `record` (needed for the `reverse-*` operations) is slow. Start it after
  stepping past calls into code without line information, such as `strlen`,
  or a single step can take minutes.
- `vsc_inspect` `editor` returns the file you have open and any text you've
  selected, but only when the agent asks for it. That includes files such
  as `.env`.

## The VS Code bridge

The extension listens only on your machine: a Unix socket readable only by
your user (`0600`) on Linux and macOS, or a loopback TCP port on Windows. Every
request needs a random token that's created fresh each time VS Code starts the
bridge, and that's stored in `~/.buddy-debugger/bridges/`, readable only by
you. See [Architecture](architecture.md#the-vs-code-bridge) for details.

To report a vulnerability, see [SECURITY.md](../SECURITY.md).
