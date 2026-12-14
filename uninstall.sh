#!/bin/sh
# Removes buddy_debugger (Linux / macOS / WSL / Remote-SSH hosts):
#
#   curl -fsSL https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/uninstall.sh | sh
#
# or `sh uninstall.sh` from a checkout. Undoes what
# install.sh did:
# 1. the `buddy-debugger` server (uv tool, pipx, or the private venv)
# 2. the Buddy Debugger Bridge VS Code extension, current and pre-rename copies
# 3. ~/.buddy-debugger (source, venv, bridge discovery files)
#
# It does not edit your MCP client's config; it prints the command for that.
# Knobs (all optional):
#   BUDDY_DEBUGGER_HOME=<dir>  where install.sh put things (default: ~/.buddy-debugger)
set -eu

HOME_DIR="${BUDDY_DEBUGGER_HOME:-$HOME/.buddy-debugger}"
NAME="buddy-debugger"
EXT_ID="tisec.buddy-debugger-bridge"

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }

removed=0

# -- 1. MCP server ----------------------------------------------------------------
if have uv && uv tool list 2>/dev/null | grep -q "^$NAME "; then
    say "Removing the $NAME server (uv tool)"
    uv tool uninstall "$NAME" >/dev/null && removed=1
fi
if have pipx && pipx list --short 2>/dev/null | grep -q "^$NAME "; then
    say "Removing the $NAME server (pipx)"
    pipx uninstall "$NAME" >/dev/null && removed=1
fi
if [ -d "$HOME_DIR/venv" ]; then
    say "Removing $HOME_DIR/venv"
    rm -rf "$HOME_DIR/venv"
    removed=1
fi

# -- 2. VS Code extension ---------------------------------------------------------
for root in "$HOME/.vscode/extensions" "$HOME/.vscode-server/extensions" \
            "$HOME/.vscode-insiders/extensions" "$HOME/.vscode-server-insiders/extensions"; do
    [ -d "$root" ] || continue
    for dir in "$root/$EXT_ID-"* "$root/tisec.gdb-mcp-bridge-"* "$root/gdb-mcp-bridge-"*; do
        [ -e "$dir" ] || continue  # the glob matched nothing
        say "Removing the VS Code extension $dir"
        rm -rf "$dir"
        removed=1
    done
done

# -- 3. ~/.buddy-debugger -----------------------------------------------------------
# Only what install.sh and the extension create, never the whole directory
# blindly: BUDDY_DEBUGGER_HOME may point somewhere shared.
if [ -d "$HOME_DIR" ]; then
    if [ -d "$HOME_DIR/src" ]; then
        say "Removing $HOME_DIR/src"
        rm -rf "$HOME_DIR/src"
        removed=1
    fi
    if [ -d "$HOME_DIR/bridges" ]; then
        rm -rf "$HOME_DIR/bridges"
        removed=1
    fi
    rmdir "$HOME_DIR" 2>/dev/null || true
fi

# -- what is left ---------------------------------------------------------------------
if [ "$removed" = 0 ]; then
    say "Nothing to remove: buddy_debugger is not installed for this user."
fi
if have "$NAME"; then
    warn "'$NAME' is still on PATH at $(command -v "$NAME") -- installed some other way (pip install -e?). Remove it with: pip uninstall $NAME"
fi
if have gdb-mcp; then
    warn "the pre-rename 'gdb-mcp' server is still installed at $(command -v gdb-mcp). Remove it with: pip uninstall gdb-mcp"
fi
say "Done. Reload any open VS Code window (Developer: Reload Window), and remove the"
say "server from your MCP client, e.g.: claude mcp remove --scope user $NAME"
