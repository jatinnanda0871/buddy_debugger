#!/bin/sh
# One-command installer for buddy_debugger (Linux / macOS / WSL / Remote-SSH hosts):
#
#   curl -fsSL https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/install.sh | sh
#
# 1. fetches the source into ~/.buddy-debugger/src
# 2. installs the `buddy-debugger` MCP server (uv, else pipx, else a private venv)
# 3. installs the Buddy Debugger Bridge VS Code extension from that source
#
# It does not touch your MCP client's config -- see the README for that.
# Re-running it upgrades in place; uninstall.sh removes it again.
# Knobs (all optional):
#   BUDDY_DEBUGGER_REF=<branch|tag>   what to install (default: main)
#   BUDDY_DEBUGGER_NO_EXTENSION=1     skip the VS Code extension
set -eu

REPO="${BUDDY_DEBUGGER_REPO:-https://github.com/jatinnanda0871/buddy_debugger.git}"
REF="${BUDDY_DEBUGGER_REF:-main}"
HOME_DIR="${BUDDY_DEBUGGER_HOME:-$HOME/.buddy-debugger}"
SRC="$HOME_DIR/src"
EXT_ID="tisec.buddy-debugger-bridge"
NAME="buddy-debugger"

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

have git || die "git is required"

# -- 1. source ------------------------------------------------------------------
mkdir -p "$HOME_DIR"
if [ -d "$SRC/.git" ]; then
    say "Updating $SRC ($REF)"
    git -C "$SRC" fetch -q --depth 1 origin "$REF"
    git -C "$SRC" checkout -q --force FETCH_HEAD
elif [ -e "$SRC" ]; then
    die "$SRC exists but is not a git checkout; move it aside and re-run"
else
    say "Fetching $REPO ($REF)"
    git clone -q --depth 1 --branch "$REF" "$REPO" "$SRC"
fi

# -- 2. MCP server ----------------------------------------------------------------
if have uv; then
    say "Installing the $NAME server with uv"
    uv tool install -q --force --reinstall "$SRC"
    BIN="$(uv tool dir --bin)/$NAME"
elif have pipx; then
    say "Installing the $NAME server with pipx"
    pipx install --force "$SRC"
    BIN="${PIPX_BIN_DIR:-$HOME/.local/bin}/$NAME"
else
    PY=""
    for candidate in python3 python; do
        if have "$candidate" && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
            PY="$candidate"
            break
        fi
    done
    [ -n "$PY" ] || die "Python 3.10+ is required (or install uv: https://docs.astral.sh/uv/)"
    say "Installing the $NAME server into $HOME_DIR/venv"
    "$PY" -m venv "$HOME_DIR/venv" || die "could not create a venv; on Debian/Ubuntu: sudo apt install python3-venv"
    "$HOME_DIR/venv/bin/python" -m pip install -q --disable-pip-version-check --upgrade "$SRC"
    BIN="$HOME_DIR/venv/bin/$NAME"
fi
[ -x "$BIN" ] || BIN="$(command -v "$NAME" || true)"
[ -n "$BIN" ] || die "installed, but could not find the $NAME executable"
# Installing is not starting: catch a set of libraries that cannot run the
# server (an SDK beside a pydantic newer than it supports, say) here. Empty
# stdin: a server from before --check would otherwise wait for an MCP client.
if ! CHECK="$("$BIN" --check </dev/null 2>&1)"; then
    printf '%s\n' "$CHECK" | tail -n 8 >&2
    die "installed, but the server does not start ($NAME --check failed; output above). Please report it, with that output, at https://github.com/jatinnanda0871/buddy_debugger/issues"
fi
OK_LINE="$(printf '%s\n' "$CHECK" | grep ': ok (' | tail -n 1 || true)"
[ -z "$OK_LINE" ] || say "$OK_LINE"
say "Server: $BIN"

have gdb || warn "gdb is not on PATH -- the gdb_* tools need it (set GDB_PATH to point at one). The vsc_* tools work without it."

# -- 3. VS Code extension ---------------------------------------------------------
if [ "${BUDDY_DEBUGGER_NO_EXTENSION:-}" != "1" ]; then
    # The extension must run where the *debugger* runs: on a Remote-SSH or Dev
    # Containers host that is ~/.vscode-server, not the laptop's ~/.vscode.
    if [ -d "$HOME/.vscode-server" ]; then
        EXT_ROOT="$HOME/.vscode-server/extensions"
    else
        EXT_ROOT="$HOME/.vscode/extensions"
    fi
    VERSION="$(sed -n 's/^ *"version": *"\([^"]*\)".*/\1/p' "$SRC/vscode-extension/package.json" | head -n 1)"
    mkdir -p "$EXT_ROOT"
    # Drop earlier copies, including ones from before the rename to
    # buddy_debugger, so two bridges never run in the same window.
    rm -rf "$EXT_ROOT/$EXT_ID-"* "$EXT_ROOT/tisec.gdb-mcp-bridge-"* "$EXT_ROOT/gdb-mcp-bridge-"*
    cp -R "$SRC/vscode-extension" "$EXT_ROOT/$EXT_ID-$VERSION"
    say "VS Code extension: $EXT_ROOT/$EXT_ID-$VERSION"
fi

say "Done. Reload any open VS Code window (Developer: Reload Window), then add"
say "$BIN to your MCP client:"
say "https://github.com/jatinnanda0871/buddy_debugger#connect-your-mcp-client"
