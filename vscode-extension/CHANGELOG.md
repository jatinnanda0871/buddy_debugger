# Changelog

All notable changes to the Buddy Debugger Bridge extension are documented here.

## 0.2.1

- What logpoints print now reaches the agent as program output. It was dropped
  because adapters send it to the Debug Console rather than as stdout.
- The agent can ask what you are looking at (file, cursor, selection, unsaved
  edits) and for the errors in the Problems panel.
- A launch whose build fails is reported to the agent at once, with the failed
  task, instead of when VS Code's "debug anyway?" dialog is answered.

## 0.2.0

- Every process being debugged in the window is published, not only the one
  selected in the debug toolbar. Program output is kept per process.
- VS Code's UI follows a continue or step from the agent, including for a
  process or thread that isn't selected, and for a breakpoint hit before VS
  Code has finished starting the session.
- Deleting breakpoints works, by id, file and line, or function name. Setting
  one where there already is one replaces it.

## 0.1.0

Initial release.

- Publishes the active VS Code debug session over a local HTTP server
  (Unix domain socket on Linux/macOS, loopback TCP on Windows), authenticated
  with a per-activation bearer token.
- Forwards arbitrary DAP requests via `POST /request`, exposes `launch.json`
  configurations, launch/terminate control, breakpoint read/write, and an
  event log for long-polling real stops.
- Status bar item and **Buddy Debugger Bridge: Show Status / Restart Server / Copy
  Endpoint Info** commands.
