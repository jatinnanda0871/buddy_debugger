# Removes buddy_debugger on Windows:
#
#   irm https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/uninstall.ps1 | iex
#
# or .\uninstall.ps1 from a checkout. Undoes what install.ps1 did:
# the `buddy-debugger` server (uv tool, pipx, or the private venv), the Buddy Debugger
# Bridge VS Code extension (current and pre-rename copies), and ~\.buddy-debugger.
# It does not edit your MCP client's config; it prints the command for that.
# Optional knob: $env:BUDDY_DEBUGGER_HOME.
$ErrorActionPreference = 'Stop'

function Get-Setting($name, $default) {
    $value = [Environment]::GetEnvironmentVariable($name)
    if ($value) { $value } else { $default }
}
function Say($msg) { Write-Host "==> $msg" }
function Have($cmd) { [bool](Get-Command $cmd -ErrorAction SilentlyContinue) }

$HomeDir = Get-Setting 'BUDDY_DEBUGGER_HOME' (Join-Path $HOME '.buddy-debugger')
$Name = 'buddy-debugger'
$ExtId = 'tisec.buddy-debugger-bridge'
$Removed = $false

# -- 1. MCP server ----------------------------------------------------------------
if (Have uv) {
    $listed = & uv tool list 2>$null | Select-String -Pattern "^$Name " -Quiet
    if ($listed) {
        Say "Removing the $Name server (uv tool)"
        & uv tool uninstall $Name | Out-Null
        $Removed = $true
    }
}
if (Have pipx) {
    $listed = & pipx list --short 2>$null | Select-String -Pattern "^$Name " -Quiet
    if ($listed) {
        Say "Removing the $Name server (pipx)"
        & pipx uninstall $Name | Out-Null
        $Removed = $true
    }
}
$Venv = Join-Path $HomeDir 'venv'
if (Test-Path $Venv) {
    Say "Removing $Venv"
    Remove-Item -Recurse -Force $Venv
    $Removed = $true
}

# -- 2. VS Code extension ---------------------------------------------------------
$Stale = @("$ExtId-*", 'tisec.gdb-mcp-bridge-*', 'gdb-mcp-bridge-*')
foreach ($root in @((Join-Path $HOME '.vscode\extensions'), (Join-Path $HOME '.vscode-insiders\extensions'))) {
    if (-not (Test-Path $root)) { continue }
    Get-ChildItem $root -Directory |
        Where-Object { $dirName = $_.Name; $Stale | Where-Object { $dirName -like $_ } } |
        ForEach-Object {
            Say "Removing the VS Code extension $($_.FullName)"
            Remove-Item -Recurse -Force $_.FullName
            $Removed = $true
        }
}

# -- 3. ~\.buddy-debugger -----------------------------------------------------------
# Only what install.ps1 and the extension create, never the whole directory
# blindly: BUDDY_DEBUGGER_HOME may point somewhere shared.
if (Test-Path $HomeDir) {
    $SrcDir = Join-Path $HomeDir 'src'
    if (Test-Path $SrcDir) {
        Say "Removing $SrcDir"
        Remove-Item -Recurse -Force $SrcDir
        $Removed = $true
    }
    $Bridges = Join-Path $HomeDir 'bridges'
    if (Test-Path $Bridges) {
        Remove-Item -Recurse -Force $Bridges
        $Removed = $true
    }
    if (-not (Get-ChildItem $HomeDir -Force)) { Remove-Item -Force $HomeDir }
}

# -- what is left ---------------------------------------------------------------------
if (-not $Removed) { Say 'Nothing to remove: buddy_debugger is not installed for this user.' }
$still = Get-Command $Name -ErrorAction SilentlyContinue
if ($still) {
    Write-Warning "'$Name' is still on PATH at $($still.Source) -- installed some other way (pip install -e?). Remove it with: pip uninstall $Name"
}
$legacy = Get-Command gdb-mcp -ErrorAction SilentlyContinue
if ($legacy) {
    Write-Warning "the pre-rename 'gdb-mcp' server is still installed at $($legacy.Source). Remove it with: pip uninstall gdb-mcp"
}
Say 'Done. Reload any open VS Code window (Developer: Reload Window), and remove the'
Say "server from your MCP client, e.g.: claude mcp remove --scope user $Name"
