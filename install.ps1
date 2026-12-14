# One-command installer for buddy_debugger on Windows:
#
#   irm https://raw.githubusercontent.com/jatinnanda0871/buddy_debugger/main/install.ps1 | iex
#
# Same steps as install.sh: fetch the source into ~\.buddy-debugger\src, install the
# `buddy-debugger` server (uv, else pipx, else a private venv), install the VS Code
# bridge extension from that source. It does not touch your MCP client's config --
# see the README for that. Re-running it upgrades in place; uninstall.ps1 removes it.
# Optional knobs:
# $env:BUDDY_DEBUGGER_REF, $env:BUDDY_DEBUGGER_NO_EXTENSION=1.
$ErrorActionPreference = 'Stop'

function Get-Setting($name, $default) {
    $value = [Environment]::GetEnvironmentVariable($name)
    if ($value) { $value } else { $default }
}
function Say($msg) { Write-Host "==> $msg" }
function Have($cmd) { [bool](Get-Command $cmd -ErrorAction SilentlyContinue) }
function Invoke-Checked {
    # Native commands don't throw on failure; stop the install if one fails.
    & $args[0] @($args | Select-Object -Skip 1)
    if ($LASTEXITCODE -ne 0) { throw "failed: $($args -join ' ')" }
}

$Repo = Get-Setting 'BUDDY_DEBUGGER_REPO' 'https://github.com/jatinnanda0871/buddy_debugger.git'
$Ref = Get-Setting 'BUDDY_DEBUGGER_REF' 'main'
$HomeDir = Get-Setting 'BUDDY_DEBUGGER_HOME' (Join-Path $HOME '.buddy-debugger')
$Src = Join-Path $HomeDir 'src'
$ExtId = 'tisec.buddy-debugger-bridge'

if (-not (Have git)) { throw 'git is required' }

# -- 1. source ------------------------------------------------------------------
New-Item -ItemType Directory -Force $HomeDir | Out-Null
if (Test-Path (Join-Path $Src '.git')) {
    Say "Updating $Src ($Ref)"
    Invoke-Checked git -C $Src fetch -q --depth 1 origin $Ref
    Invoke-Checked git -C $Src checkout -q --force FETCH_HEAD
} elseif (Test-Path $Src) {
    throw "$Src exists but is not a git checkout; move it aside and re-run"
} else {
    Say "Fetching $Repo ($Ref)"
    Invoke-Checked git clone -q --depth 1 --branch $Ref $Repo $Src
}

# -- 2. MCP server ----------------------------------------------------------------
if (Have uv) {
    Say 'Installing the buddy-debugger server with uv'
    Invoke-Checked uv tool install -q --force --reinstall $Src
    $Bin = Join-Path (& uv tool dir --bin) 'buddy-debugger.exe'
} elseif (Have pipx) {
    Say 'Installing the buddy-debugger server with pipx'
    Invoke-Checked pipx install --force $Src
    $Bin = Join-Path (Get-Setting 'PIPX_BIN_DIR' (Join-Path $HOME '.local\bin')) 'buddy-debugger.exe'
} else {
    $VersionCheck = 'import sys; sys.exit(sys.version_info < (3, 10))'
    $Py = $null
    if (Have py) {
        & py -3 -c $VersionCheck 2>$null
        if ($LASTEXITCODE -eq 0) { $Py = @('py', '-3') }
    }
    if (-not $Py -and (Have python)) {
        & python -c $VersionCheck 2>$null
        if ($LASTEXITCODE -eq 0) { $Py = @('python') }
    }
    if (-not $Py) { throw 'Python 3.10+ is required (or install uv: https://docs.astral.sh/uv/)' }
    $Venv = Join-Path $HomeDir 'venv'
    Say "Installing the buddy-debugger server into $Venv"
    Invoke-Checked @Py -m venv $Venv
    Invoke-Checked (Join-Path $Venv 'Scripts\python.exe') -m pip install -q --disable-pip-version-check --upgrade $Src
    $Bin = Join-Path $Venv 'Scripts\buddy-debugger.exe'
}
if (-not (Test-Path $Bin)) { $Bin = (Get-Command buddy-debugger -ErrorAction SilentlyContinue).Source }
if (-not $Bin) { throw 'installed, but could not find the buddy-debugger executable' }
# Installing is not starting: catch a set of libraries that cannot run the
# server (an SDK beside a pydantic newer than it supports, say) here. Empty
# stdin: a server from before --check would otherwise wait for an MCP client.
$CheckDir = Join-Path ([IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString())
New-Item -ItemType Directory $CheckDir | Out-Null
try {
    $In = Join-Path $CheckDir 'in'; $Out = Join-Path $CheckDir 'out'; $Err = Join-Path $CheckDir 'err'
    New-Item -ItemType File $In | Out-Null
    $proc = Start-Process -FilePath $Bin -ArgumentList '--check' -NoNewWindow -Wait -PassThru `
        -RedirectStandardInput $In -RedirectStandardOutput $Out -RedirectStandardError $Err
    $checkExit = $proc.ExitCode
    $CheckOut = @(Get-Content $Out | Where-Object { $_ })
    $Check = $CheckOut + @(Get-Content $Err | Where-Object { $_ })
} finally {
    Remove-Item -Recurse -Force $CheckDir
}
if ($checkExit -ne 0) {
    $Check | Select-Object -Last 8 | ForEach-Object { Write-Host $_ }
    throw 'installed, but the server does not start (buddy-debugger --check failed; output above). Please report it, with that output, at https://github.com/jatinnanda0871/buddy_debugger/issues'
}
if ($CheckOut) { Say ($CheckOut | Select-Object -Last 1) }
Say "Server: $Bin"

if (-not (Have gdb)) {
    Write-Warning 'gdb is not on PATH -- the gdb_* tools need it (set GDB_PATH). The vsc_* tools work without it.'
}

# -- 3. VS Code extension ---------------------------------------------------------
if ($env:BUDDY_DEBUGGER_NO_EXTENSION -ne '1') {
    $ExtRoot = Join-Path $HOME '.vscode\extensions'
    $Version = (Get-Content (Join-Path $Src 'vscode-extension\package.json') -Raw | ConvertFrom-Json).version
    New-Item -ItemType Directory -Force $ExtRoot | Out-Null
    # Drop earlier copies, including ones from before the rename to
    # buddy_debugger, so two bridges never run in the same window.
    $Stale = @("$ExtId-*", 'tisec.gdb-mcp-bridge-*', 'gdb-mcp-bridge-*')
    Get-ChildItem $ExtRoot -Directory |
        Where-Object { $name = $_.Name; $Stale | Where-Object { $name -like $_ } } |
        Remove-Item -Recurse -Force
    $Dest = Join-Path $ExtRoot "$ExtId-$Version"
    Copy-Item -Recurse (Join-Path $Src 'vscode-extension') $Dest
    Say "VS Code extension: $Dest"
}

Say 'Done. Reload any open VS Code window (Developer: Reload Window), then add'
Say "$Bin to your MCP client:"
Say 'https://github.com/jatinnanda0871/buddy_debugger#connect-your-mcp-client'
