# Tools and workflows

There are eight tools: four groups, once for each backend. Each takes an
`operation` plus that operation's arguments. Operations that exist on both
backends have the same names and arguments on both.

- **`vsc_*`** works on the debug session VS Code already owns. Use it when
  you debug in VS Code.
- **`gdb_*`** runs its own gdb. Use it for core dumps, headless machines,
  attaching to processes, and remote or embedded targets. These tools also
  take an optional `session` name, so the agent can keep several targets
  open at once.

Why two? Linux allows only one debugger (ptrace tracer) per process. Once
VS Code's debugger is attached, a second gdb can't attach, so a live F5
session can only be reached through VS Code.

| Tool | Operations |
| --- | --- |
| `vsc_session` | `status` (call this first), `select`, `configs`, `launch`, `terminate` |
| `vsc_exec` | `continue`, `next`, `step`, `finish`, `pause`, `wait_stop` |
| `vsc_breakpoint` | `list`, `set`, `delete`, `clear` |
| `vsc_inspect` | `triage`, `backtrace`, `frame`, `eval`, `threads`, `memory`, `write_memory`, `set_var`, `globals`, `disassemble`, `program_output`, `editor`, `problems`, `raw` |
| `gdb_session` | `start`, `stop`, `status`, `attach`, `connect`, `load_core`, `record` |
| `gdb_exec` | `run`, `continue`, `interrupt`, `wait_stop`, `trace`, `step`, `next`, `finish`, `stepi`, `nexti`, `until`, `return`, `reverse-{continue,step,next,finish}` |
| `gdb_breakpoint` | `set`, `watch`, `list`, `delete`, `enable`, `disable`, `modify` |
| `gdb_inspect` | `triage`, `backtrace`, `frame`, `eval`, `threads`, `select_thread`, `registers`, `memory`, `write_memory`, `set_var`, `globals`, `disassemble`, `source`, `program_output`, `raw` |

Each tool describes its operations and arguments to the agent itself, so you
don't need to explain them. The examples below show the calls an agent makes;
you just ask in plain words.

## Workflows

### Debug the session you're in

You hit a breakpoint or crash after F5. The agent inspects your live session
without restarting it:

```
vsc_session(operation="status")                       → stop reason, frame, source
vsc_inspect(operation="triage")                       → crash: backtrace with locals, fault address, threads
vsc_inspect(operation="frame", frame_id=id)           → locals and arguments
vsc_inspect(operation="raw", command="thread apply all bt")
```

### Verify a fix

`vsc_session(operation="launch")` does exactly what pressing F5 does, so your
`preLaunchTask`, `envFile`, arguments and working directory all apply:

```
vsc_breakpoint(operation="set", breakpoints=[{file, line}])   → shows in your editor's gutter
vsc_session(operation="launch", name="Debug my app")           → builds, runs, waits for the stop
vsc_exec(operation="step") … vsc_session(operation="terminate")
```

If the build fails, the launch error names the failed task and the compiler's
errors, without waiting for someone to answer VS Code's "debug anyway?"
dialog.

### Point at code

Put the cursor on a line or select some code, and ask "why is this null?".
These need no debug session:

```
vsc_inspect(operation="editor")                       → file, cursor line, selection, unsaved edits
vsc_inspect(operation="problems")                     → compiler errors, how recent tasks ended
```

### Post-mortem

```
gdb_session(operation="load_core", binary="./server", core="core.1234")
gdb_inspect(operation="triage")                       → signal and faulting address, backtrace with
                                                         locals, source, registers, other threads
```

### See how values change

Instead of stopping at every iteration:

```
gdb_exec(operation="trace", location="parser.c:88",
         expressions=["i", "buf->len"], max_hits=50)      → one table, a row per hit
```

In VS Code, set a logpoint instead: a breakpoint with a `logMessage` such as
`"i={i} len={buf->len}"` prints instead of stopping.

### Embedded and other CPU architectures (ARM, AArch64, RISC-V, ...)

Connect to anything that speaks the GDB remote protocol (OpenOCD, J-Link,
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
`GDB_PATH`; asking a host-only gdb for another architecture fails with a
message that says so. `architecture`, `endian` and `sysroot` (on `start` and
`connect`) cover binaries gdb can't identify by itself. `download=true` loads
or flashes the binary, and `extended=true` is for `gdbserver --multi`, where
`gdb_exec run` starts programs. Memory, registers, disassembly, breakpoints,
watchpoints and writes work as they do on the host.

### Let it run, then stop it

`continue` and `run` take `wait_for_stop=false` to return as soon as the
program is running. Then `interrupt` (`pause` under VS Code) halts it wherever
it is, or `wait_stop` collects the next stop. `interrupt` also works after a
`continue` timed out. If gdb's own interrupt doesn't stop a local program, it
signals the program directly (SIGINT on Linux and macOS, a debug break on
Windows). It never signals a remote target, whose process IDs belong to
another machine.

## Behaviour worth knowing

- **Resume and step operations wait for the real stop.** On timeout they
  report `state: "running"`; they never invent a stop. `wait_for_stop=false`
  returns at once instead.
- **Every stop reports the whole picture:** reason, thread, frame, source
  lines and locals. Repeated stops in the same function return only the locals
  that changed. Structs, arrays and containers are compared too; values only
  partly shown (past 200 elements, or an adapter's `{...}`) are listed under
  `partly_compared` rather than counted as unchanged.
- **VS Code's UI follows the agent.** A `continue` or step from the agent goes
  through VS Code's own Continue and Step commands where it can, so the editor
  shows the program running rather than still paused. `pause` on a program
  that is already stopped returns at once.
- **Several processes in VS Code.** `vsc_session` `status` lists every process
  being debugged in the window, not only the one selected in the debug
  toolbar. The agent switches with
  `vsc_session(operation="select", session=<id, pid or name>)`; leaving out
  `session` follows VS Code's selection again. Your own selection in VS Code
  doesn't change. Launching a process next to others selects the new one.
  Waits, output and `terminate` apply to the selected process; if another one
  stops meanwhile, the result says so under `other_sessions_stopped`.
  Breakpoints are shared by all processes, as in VS Code.
- **Deleting VS Code breakpoints** matches the ones VS Code already holds, by
  file and line, function name, or an `id` from `list`, and reports any that
  matched nothing. Setting a breakpoint on a line that already has one
  replaces it, so `set` also changes a condition.
- **Conditions can run on the target.** `condition_evaluation="target"` on
  `gdb_breakpoint` `set` and `modify` sends conditions to a remote stub such as
  gdbserver. A breakpoint whose condition is false then never stops the
  target, which matters on a hot path or a slow link. gdb falls back to host
  evaluation, with a warning, where the target can't do it.
- **A trace cleans up after itself.** It ends after `max_hits`, at any other
  stop, or on timeout, which halts the program; `ended` says which. The
  program is left stopped and the trace's breakpoint is removed, also when the
  call is cancelled.
- **Logging breakpoints report back.** gdb's `dprintf` (through `raw`) comes
  back as `dprintf_output`, and VS Code logpoints in `program_output`. A
  logpoint needs some fixed text in its message: that's how its lines are told
  apart from the rest of the Debug Console.
- **Build errors come from VS Code's Problems panel.** A task's errors appear
  there only if the task has a `problemMatcher` (such as `$gcc`) in
  `tasks.json`. Without one, a failed launch can still name the task and its
  exit code. `source` tells compiler errors (`gcc`) from the editor's own
  analysis (`C/C++`, `clangd`).
- **Globals aren't locals.** `frame` shows locals and arguments only; use
  `globals` with an anchored `pattern` such as `'^g_'`.
- **Numbers are shown in hex** on both backends. `memory` dumps rows with an
  ASCII column, and `vsc_inspect` also accepts expressions such as `&buf` as
  an `address`.
- **A failed call fails alone.** Bad arguments, a request the debug adapter
  doesn't implement, a crashed or silent gdb, or a call the client cancels all
  come back as an error for that one call; the server and the debug session
  carry on. Optional debug adapter requests (`disassemble`, `readMemory`, ...)
  are only sent if the adapter says it supports them.
- **Nothing waits forever.** Timeouts are capped at an hour and include time
  spent queued behind a slow command; step counts (10,000), memory reads
  (65,536 words) and similar sizes are bounded too.

## Other languages

The `vsc_*` tools speak the Debug Adapter Protocol, so most of them also work
with other debuggers VS Code runs, such as Python's `debugpy`. Operations that
need gdb (`raw`, `globals`, and the registers and fault address in `triage`)
say so when they can't run.
