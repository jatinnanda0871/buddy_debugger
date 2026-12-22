"""The install / uninstall scripts.

The scripts were exercised end to end by hand (install, reinstall over an
earlier gdb-mcp install, uninstall twice -- on Linux and on Windows PowerShell
5.1). What runs here on every test run: the scripts parse, they stay in step
with each other, and `buddy-debugger --check` -- which both installers run
after installing -- works.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = ["install.sh", "uninstall.sh"]
PS_SCRIPTS = ["install.ps1", "uninstall.ps1"]


def _posix_sh() -> str | None:
    if os.name == "nt":
        return None  # Git's sh.exe parses, but CRLF and path quirks make it a poor judge
    return shutil.which("sh")


@pytest.mark.parametrize("script", SCRIPTS)
def test_shell_scripts_parse(script):
    sh = _posix_sh()
    if sh is None:
        pytest.skip("no POSIX sh")
    done = subprocess.run([sh, "-n", str(REPO / script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("script", SCRIPTS)
def test_shell_scripts_have_lf_line_endings(script):
    assert b"\r\n" not in (REPO / script).read_bytes(), "CRLF breaks sh on Linux"


@pytest.mark.parametrize("script", PS_SCRIPTS)
def test_powershell_scripts_parse(script):
    shell = shutil.which("powershell") or shutil.which("pwsh")
    if shell is None:
        pytest.skip("no PowerShell")
    command = (
        "$errors = $null; [System.Management.Automation.Language.Parser]::ParseFile("
        f"'{REPO / script}', [ref]$null, [ref]$errors) | Out-Null; "
        "if ($errors) { $errors | ForEach-Object { $_.ToString() }; exit 1 }"
    )
    done = subprocess.run([shell, "-NoProfile", "-Command", command], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("pair", [("install.sh", "install.ps1"), ("uninstall.sh", "uninstall.ps1")])
def test_both_platforms_clean_up_the_same_extension_names(pair):
    for name in ("tisec.gdb-mcp-bridge-", "gdb-mcp-bridge-"):
        for script in pair:
            assert name in (REPO / script).read_text(encoding="utf-8"), (script, name)


def test_uninstallers_never_remove_the_whole_home_blindly():
    """BUDDY_DEBUGGER_HOME may point somewhere shared: only known children go."""
    sh = (REPO / "uninstall.sh").read_text(encoding="utf-8")
    assert 'rm -rf "$HOME_DIR"' not in sh
    ps = (REPO / "uninstall.ps1").read_text(encoding="utf-8")
    assert "Remove-Item -Recurse -Force $HomeDir" not in ps


def test_server_self_check_lists_the_tools():
    env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
    done = subprocess.run([sys.executable, "-m", "buddy_debugger", "--check"], env=env,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    assert done.returncode == 0, done.stderr
    assert ": ok (" in done.stdout and "mcp " in done.stdout and "pydantic " in done.stdout, done.stdout


def test_every_version_number_agrees():
    """The server, package, extension and manual-install path ship together."""
    import buddy_debugger

    root = Path(__file__).resolve().parent.parent
    version = buddy_debugger.__version__
    extension = json.loads((root / "vscode-extension" / "package.json").read_text("utf-8"))
    assert extension["version"] == version
    assert f'\nversion = "{version}"\n' in (root / "pyproject.toml").read_text("utf-8")
    assert f"buddy-debugger-bridge-{version}" in (root / "docs" / "install.md").read_text("utf-8")
    assert f"## {version}\n" in (root / "vscode-extension" / "CHANGELOG.md").read_text("utf-8")
    assert f"\n## {version}" in (root / "CHANGELOG.md").read_text("utf-8")
