# Changelog

All notable changes to the Buddy Debugger Bridge extension are documented here.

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
