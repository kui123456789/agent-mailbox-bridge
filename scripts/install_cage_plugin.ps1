param(
  [ValidateSet("Direct", "DraftSubmit")]
  [string]$Mode = "Direct",
  [switch]$Force,
  [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$srcPlugin = Join-Path $repoRoot "cage-plugin\agent-bridge"
$cagePluginsDir = Join-Path $env:USERPROFILE ".claude-cage\plugins"
$targetPluginDir = Join-Path $cagePluginsDir "agent-bridge"
$validatorScript = Join-Path $cagePluginsDir "cage-plugin\server.py"
$draftsDir = Join-Path $env:USERPROFILE ".local\share\plugin-drafts\agent-bridge"

function Resolve-Python39Plus {
  foreach ($cmdName in @("python3", "python")) {
    $cmds = @(Get-Command $cmdName -All -CommandType Application -ErrorAction SilentlyContinue)
    foreach ($cmd in $cmds) {
      $prevPref = $ErrorActionPreference
      $ErrorActionPreference = "Continue"
      try {
        # Use -I to isolate from current working directory (prevents local json.py shadowing)
        $raw = & $cmd.Source -I -c "import json, sys; print(json.dumps({'ok': sys.version_info >= (3, 9), 'exe': sys.executable, 'ver': sys.version.split()[0]}))" 2>$null
        $exitCode = $LASTEXITCODE
      } finally {
        $ErrorActionPreference = $prevPref
      }
      if ($exitCode -ne 0 -or -not $raw) { continue }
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
  throw "Python 3.9+ executable not found in PATH."
}

function Invoke-OfficialValidator {
  param(
    [string]$PythonExe,
    [string]$ValidatorPath,
    [string]$PluginFolder
  )
  if (-not (Test-Path -LiteralPath $ValidatorPath)) {
    Write-Output "SKIP_VALIDATOR: local cage-plugin validator not found at $ValidatorPath"
    return
  }
  Write-Output "=== Running official Cage plugin validator ==="
  $tmpParent = Join-Path ([System.IO.Path]::GetTempPath()) ("cage-validate-" + [guid]::NewGuid().ToString("N"))
  $tmpPlugin = Join-Path $tmpParent "agent-bridge"
  New-Item -ItemType Directory -Force -Path $tmpParent | Out-Null
  try {
    Copy-Item -LiteralPath $PluginFolder -Destination $tmpPlugin -Recurse -Force
    Get-ChildItem -LiteralPath $tmpPlugin -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
    # Keep script pure ASCII and pass all Windows paths via argv (safe for quotes and non-ASCII chars)
    $pyScript = @'
import importlib.util, json, os, sys
tmp_parent, validator_path, real_py = sys.argv[1], sys.argv[2], sys.argv[3]
os.environ["PLUGIN_DRAFTS_DIR"] = tmp_parent
os.environ["PATH"] = os.path.dirname(real_py) + os.pathsep + os.environ.get("PATH", "")
spec = importlib.util.spec_from_file_location("cage_validator", validator_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
report = mod.run_validation("agent-bridge")
print(json.dumps({
    "ok": report["ok"],
    "errors": report["errors"],
    "warnings": report["warnings"],
    "tools": [t["name"] for t in report["tools"]],
}, ensure_ascii=True))
sys.exit(0 if report["ok"] else 1)
'@
    # Write temporary runner script file to avoid PowerShell 5.1 argument quote stripping with -c
    $runnerPy = Join-Path $tmpParent "validate_runner.py"
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($runnerPy, $pyScript, $utf8NoBom)
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
      $out = & $PythonExe $runnerPy $tmpParent $ValidatorPath $PythonExe 2>&1
      $valExit = $LASTEXITCODE
    } finally {
      $ErrorActionPreference = $prevPref
    }
    $out | ForEach-Object { Write-Output $_ }
    if ($valExit -ne 0) {
      throw "Official Cage plugin validation failed (exit=$valExit)."
    }
  } finally {
    Remove-Item -LiteralPath $tmpParent -Recurse -Force -ErrorAction SilentlyContinue
  }
}

if ($Uninstall) {
  foreach ($p in @($targetPluginDir, $draftsDir)) {
    if (Test-Path -LiteralPath $p) {
      Remove-Item -LiteralPath $p -Recurse -Force
      Write-Output "REMOVED: $p"
    }
  }
  Write-Output "UNINSTALL_OK (restart or reload extensions in Cage to apply)"
  exit 0
}

if (-not (Test-Path -LiteralPath $srcPlugin)) {
  throw "Source plugin folder not found: $srcPlugin"
}

$realPython = Resolve-Python39Plus
Write-Output "RESOLVED_PYTHON: $realPython"

# Prepare staged copy with resolved Python command matching the actual deployed artifact
$parentForStage = if ($Mode -eq "DraftSubmit") { Split-Path $draftsDir -Parent } else { $cagePluginsDir }
New-Item -ItemType Directory -Force -Path $parentForStage | Out-Null
$stageDir = Join-Path $parentForStage (".staging-agent-bridge-" + [guid]::NewGuid().ToString("N"))

try {
  Copy-Item -LiteralPath $srcPlugin -Destination $stageDir -Recurse -Force
  Get-ChildItem -LiteralPath $stageDir -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force

  $extPath = Join-Path $stageDir "extension.json"
  $ext = Get-Content -LiteralPath $extPath -Raw -Encoding UTF8 | ConvertFrom-Json
  $ext.contributes.mcpServers[0].command = @($realPython, "server.py")
  $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
  [System.IO.File]::WriteAllText($extPath, (($ext | ConvertTo-Json -Depth 12) + "`n"), $utf8NoBom)

  # Validate the exact staged manifest and files before touching the destination
  Invoke-OfficialValidator -PythonExe $realPython -ValidatorPath $validatorScript -PluginFolder $stageDir

  if ($Mode -eq "DraftSubmit") {
    $bakDraft = $null
    if (Test-Path -LiteralPath $draftsDir) {
      if (-not $Force) {
        throw "Draft already exists at $draftsDir. Pass -Force to replace it safely (previous draft will be backed up)."
      }
      $bakDraft = "$draftsDir.bak-" + (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + ([guid]::NewGuid().ToString("N").Substring(0, 8))
      Move-Item -LiteralPath $draftsDir -Destination $bakDraft
    }
    try {
      Move-Item -LiteralPath $stageDir -Destination $draftsDir
    } catch {
      if ($bakDraft -and (Test-Path -LiteralPath $bakDraft) -and -not (Test-Path -LiteralPath $draftsDir)) {
        Move-Item -LiteralPath $bakDraft -Destination $draftsDir -ErrorAction SilentlyContinue
      }
      throw
    }
    if ($bakDraft) { Write-Output "BACKED_UP_OLD_DRAFT: $bakDraft" }
    Write-Output "DRAFT_COPIED: $draftsDir"
    Write-Output "Next: in Cage, ask cage-plugin to submit 'agent-bridge' or open Pending Drafts."
    exit 0
  }

  # Direct mode: also write installed native plugin.json (kind: host) inside staging before swap
  $pluginManifest = [ordered]@{
    name        = $ext.name
    displayName = $ext.displayName
    version     = $ext.version
    description = $ext.description
    icon        = $ext.icon
    engines     = [ordered]@{ cage = ">=0.2.0" }
    kind        = "host"
    platforms   = $ext.platforms
    permissions = $ext.permissions
    categories  = $ext.categories
    contributes = $ext.contributes
  }
  [System.IO.File]::WriteAllText(
    (Join-Path $stageDir "plugin.json"),
    (($pluginManifest | ConvertTo-Json -Depth 12) + "`n"),
    $utf8NoBom
  )

  $bakDir = $null
  $inPlaceFallback = $false
  $backupRoot = Join-Path $env:USERPROFILE ".claude-cage\plugin-backups"
  if (Test-Path -LiteralPath $targetPluginDir) {
    New-Item -ItemType Directory -Force -Path $backupRoot | Out-Null
    $bakDir = Join-Path $backupRoot ("agent-bridge.bak-" + (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + ([guid]::NewGuid().ToString("N").Substring(0, 8)))
    try {
      Move-Item -LiteralPath $targetPluginDir -Destination $bakDir -ErrorAction Stop
    } catch {
      # On Windows, a running Cage host plugin holds a CWD handle on the plugin folder.
      # Back up by copying first, then update files in place and ask the user to reload in Cage.
      $inPlaceFallback = $true
      Copy-Item -LiteralPath $targetPluginDir -Destination $bakDir -Recurse -Force -ErrorAction Stop
    }
  }
  if ($inPlaceFallback) {
    Copy-Item -Path (Join-Path $stageDir "*") -Destination $targetPluginDir -Recurse -Force -ErrorAction Stop
    Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue
  } else {
    try {
      Move-Item -LiteralPath $stageDir -Destination $targetPluginDir -ErrorAction Stop
    } catch {
      $moveErr = $_.Exception.Message
      if ($bakDir -and (Test-Path -LiteralPath $bakDir) -and -not (Test-Path -LiteralPath $targetPluginDir)) {
        try {
          Move-Item -LiteralPath $bakDir -Destination $targetPluginDir -ErrorAction Stop
        } catch {
          throw "Failed to install new plugin ($moveErr) AND failed to restore backup at $bakDir ($($_.Exception.Message))."
        }
      }
      throw
    }
  }

  if ($bakDir) { Write-Output "BACKED_UP_OLD: $bakDir" }
  Write-Output "INSTALLED_CAGE_PLUGIN: $targetPluginDir"
  if ($inPlaceFallback) {
    Write-Output "NOTE: Updated files in place because the plugin is currently running in Cage. Click 'Save' or toggle Enable in Cage to restart the plugin with the new code."
  } else {
    Write-Output "Next: open Cage -> Plugins -> Reload / Enable 'Agent Mailbox Bridge'."
  }
} finally {
  if (Test-Path -LiteralPath $stageDir) {
    Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue
  }
}
