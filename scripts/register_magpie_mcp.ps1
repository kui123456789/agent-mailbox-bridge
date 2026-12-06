param(
  [switch]$Uninstall
)

$ErrorActionPreference = "Continue"

$mag = Join-Path $env:LOCALAPPDATA "Programs\Magpie\magpie.com"
if (-not (Test-Path -LiteralPath $mag)) {
  Write-Error "magpie.com not found at $mag"
  exit 1
}

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$hostServer = Join-Path $repoRoot "host-mcp\server.py"

function Resolve-Python39Plus {
  foreach ($cmdName in @("python3", "python")) {
    $cmds = @(Get-Command $cmdName -All -CommandType Application -ErrorAction SilentlyContinue)
    foreach ($cmd in $cmds) {
      $raw = & $cmd.Source -I -c "import json, sys; print(json.dumps({'ok': sys.version_info >= (3, 9), 'exe': sys.executable}))" 2>$null
      if ($LASTEXITCODE -ne 0 -or -not $raw) { continue }
      try {
        $info = ($raw -join "") | ConvertFrom-Json
      } catch {
        continue
      }
      if ($info.ok -and $info.exe -and (Test-Path -LiteralPath $info.exe)) {
        return [string]$info.exe
      }
    }
  }
  return $null
}

function Test-MagpieMcpExists {
  param([string]$Name)
  $null = & $mag library mcp show $Name 2>$null
  return ($LASTEXITCODE -eq 0)
}

if ($Uninstall) {
  $failed = @()
  foreach ($name in @("agent-bridge-codex", "agent-bridge-agy")) {
    if (-not (Test-MagpieMcpExists -Name $name)) {
      Write-Output "ALREADY_ABSENT: $name"
      continue
    }
    $out = & $mag library mcp rm $name 2>&1
    $rc = $LASTEXITCODE
    $out | ForEach-Object { Write-Output $_ }
    if ($rc -ne 0) {
      $failed += "$name (exit=$rc)"
    } else {
      Write-Output "REMOVED: $name"
    }
  }
  if ($failed.Count -gt 0) {
    Write-Error ("Failed to remove Magpie MCP entries: " + ($failed -join ", "))
    exit 1
  }
  & $mag library sync
  if ($LASTEXITCODE -ne 0) {
    Write-Error "magpie library sync failed after uninstall (exit=$LASTEXITCODE)"
    exit $LASTEXITCODE
  }
  Write-Output "UNREGISTERED_FROM_MAGPIE"
  exit 0
}

if (-not (Test-Path -LiteralPath $hostServer)) {
  Write-Error "Host MCP server not found: $hostServer"
  exit 1
}

$realPython = Resolve-Python39Plus
if (-not $realPython) {
  Write-Error "Could not resolve Python 3.9+ executable."
  exit 1
}

# Pre-flight import and CLI check without starting stdio or touching mailbox DB
$preflight = & $realPython $hostServer --help 2>&1
if ($LASTEXITCODE -ne 0) {
  $preflight | ForEach-Object { Write-Output $_ }
  Write-Error "Host MCP server preflight check failed (exit=$LASTEXITCODE)."
  exit $LASTEXITCODE
}

$existedCodex = Test-MagpieMcpExists -Name "agent-bridge-codex"
$existedAgy = Test-MagpieMcpExists -Name "agent-bridge-agy"
$createdNow = @()

function Rollback-NewEntries {
  foreach ($n in $createdNow) {
    Write-Output "ROLLBACK: removing newly created Magpie MCP '$n'"
    & $mag library mcp rm $n 2>&1 | Out-Null
  }
}

# Register separate role-pinned MCP entries so Codex and Antigravity never mix identities,
# and strictly exclude Claude Code to keep official Claude isolated.
Write-Output "=== Registering agent-bridge-codex (agents=codex) ==="
& $mag library mcp add agent-bridge-codex "agents=codex" -- $realPython $hostServer --role codex
if ($LASTEXITCODE -ne 0) {
  Write-Error "Failed to register agent-bridge-codex (exit=$LASTEXITCODE)"
  exit $LASTEXITCODE
}
if (-not $existedCodex) { $createdNow += "agent-bridge-codex" }

Write-Output "=== Registering agent-bridge-agy (agents=agy,antigravity) ==="
& $mag library mcp add agent-bridge-agy "agents=agy,antigravity" -- $realPython $hostServer --role antigravity
if ($LASTEXITCODE -ne 0) {
  $rc = $LASTEXITCODE
  Rollback-NewEntries
  Write-Error "Failed to register agent-bridge-agy (exit=$rc); rolled back new entries."
  exit $rc
}
if (-not $existedAgy) { $createdNow += "agent-bridge-agy" }

Write-Output "=== Syncing Magpie library ==="
& $mag library sync
if ($LASTEXITCODE -ne 0) {
  $rc = $LASTEXITCODE
  Rollback-NewEntries
  Write-Error "magpie library sync failed (exit=$rc); rolled back new entries."
  exit $rc
}

Write-Output "REGISTERED_AND_SYNCED_OK"
exit 0
