# Installation

Install on the machine where the debugger runs. For Remote-SSH, WSL or Dev
Containers, that means the remote side, because that's where VS Code's
debugger and your program are.

## Installer

```bash
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/install.sh | sh
```

```powershell
# Windows
irm https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/install.ps1 | iex
```

The installer:

1. installs the `buddy-debugger` server, with uv, pipx, or a private virtual
   environment, whichever it finds first;
2. copies the VS Code bridge extension into your VS Code extensions folder;
3. runs `buddy-debugger --check`, which loads the server and lists its tools,
   and stops with the error if the server can't start;
4. prints the server's full path.

It doesn't change your MCP client's configuration; see
[Connect your MCP client](#connect-your-mcp-client).

| Variable | Effect |
| --- | --- |
| `BUDDY_DEBUGGER_REF` | Install a specific branch or tag |
| `BUDDY_DEBUGGER_NO_EXTENSION=1` | Skip the VS Code extension |

**Upgrading:** run the installer again, then reload VS Code. This also
upgrades an older `gdb-mcp` install: the installer removes the old extension
itself, but uninstall the old server first (`pip uninstall gdb-mcp`) and point
your MCP client at `buddy-debugger`.

## Connect your MCP client

**Claude Code:**

```bash
claude mcp add --scope user buddy-debugger -- buddy-debugger
```

**Other clients** (`.mcp.json`, Claude Desktop, Cursor, VS Code, ...):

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
Status** from the Command Palette to check that the bridge is running.

## Configuration

Set these in the `env` of your MCP client's configuration.

| Variable | Default | Effect |
| --- | --- | --- |
| `GDB_PATH` | `gdb` | The gdb that the `gdb_*` tools run |
| `BUDDY_DEBUGGER_TOOLS` | `all` | `vscode` or `gdb` offers only that backend's tools, which also saves the agent some context |
| `BUDDY_DEBUGGER_VSCODE_HEX` | `1` | `0` leaves your VS Code session showing numbers in decimal |
| `BUDDY_DEBUGGER_WORKSPACE` | — | With several VS Code windows open, prefer the one whose workspace contains this path |

VS Code settings for the bridge extension:

| Setting | Default | Meaning |
| --- | --- | --- |
| `buddyDebuggerBridge.enabled` | `true` | Run the bridge |
| `buddyDebuggerBridge.transport` | `auto` | `auto`, `unix` or `tcp` |
| `buddyDebuggerBridge.port` | `0` | TCP port; `0` picks a free one |

## Uninstall

```bash
# Linux / macOS / WSL
curl -fsSL https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/uninstall.sh | sh
```

```powershell
# Windows
irm https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/uninstall.ps1 | iex
```

Or run `uninstall.sh` / `uninstall.ps1` from a checkout. This removes the
server, the VS Code extension (including older `gdb-mcp-bridge` copies) and
`~/.buddy-debugger`. It leaves your MCP client's configuration alone and
prints the command that removes the server from it, for example
`claude mcp remove --scope user buddy-debugger`.

## Manual install

```bash
git clone https://github.com/jatinnanda0871/buddy_debugger.git && cd buddy_debugger
pip install -e '.[dev]'                                                 # server and test dependencies
cp -r vscode-extension ~/.vscode/extensions/tisec.buddy-debugger-bridge-0.2.1
```

On a Remote-SSH or Dev Containers host, copy the extension into
`~/.vscode-server/extensions/` instead.
