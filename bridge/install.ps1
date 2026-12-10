#Requires -Version 5.1
<#
vivo TWS local RFCOMM bridge - installer (Windows PowerShell 5.1 compatible)

  install.ps1                     install for current user, then start in background
  install.ps1 -NoStart            install only, do not start now
  install.ps1 -NoAutostart        do not start with Windows
  install.ps1 -NoShortcut         skip Start Menu / Desktop shortcuts
  install.ps1 -Uninstall          remove files, shortcuts and running bridge

Default install dir: %LOCALAPPDATA%\vivo-buds-bridge
The script is ASCII-only on purpose: PS 5.1 reads BOM-less UTF-8 as GBK.
#>
[CmdletBinding()]
param(
    [string]$InstallDir,
    [switch]$Autostart,
    [switch]$NoAutostart,
    [switch]$NoStart,
    [switch]$NoShortcut,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$HealthUrl = 'http://127.0.0.1:8765/bridge/health'
$LinkName = 'vivo TWS Bridge.lnk'

if (-not $InstallDir) {
    $InstallDir = Join-Path $env:LOCALAPPDATA 'vivo-buds-bridge'
}

function Write-Step([string]$msg) { Write-Host "[*] $msg" }
function Write-Ok([string]$msg) { Write-Host "[+] $msg" -ForegroundColor Green }
function Write-Warn([string]$msg) { Write-Host "[!] $msg" -ForegroundColor Yellow }
function Fail([string]$msg) {
    Write-Host "[x] $msg" -ForegroundColor Red
    exit 1
}

function Get-ShortcutPaths {
    $paths = New-Object System.Collections.ArrayList
    [void]$paths.Add((Join-Path ([Environment]::GetFolderPath('Programs')) $LinkName))
    if (-not $NoShortcut) {
        [void]$paths.Add((Join-Path ([Environment]::GetFolderPath('Desktop')) $LinkName))
    }
    [void]$paths.Add((Join-Path ([Environment]::GetFolderPath('Startup')) $LinkName))
    return $paths
}

function Stop-BridgeProcesses {
    $found = $false
    $targets = New-Object System.Collections.ArrayList

    # 1) PID reported by /bridge/health: the instance the user is actually using
    try {
        $h = Invoke-RestMethod -Uri $HealthUrl -UseBasicParsing -TimeoutSec 2
        if ($h -and $h.pid) { [void]$targets.Add([int]$h.pid) }
    } catch { }

    # 2) any process living under the install dir (python / pythonw / bundled exe /
    #    leftover cmd wrappers). PyInstaller onefile has both a parent and a child.
    try {
        $all = Get-CimInstance Win32_Process
    } catch {
        $all = @()
    }
    foreach ($p in $all) {
        if ($p.ProcessId -eq $PID) { continue }
        $hit = $false
        if ($p.ExecutablePath -and $p.ExecutablePath -like "$InstallDir*") { $hit = $true }
        if ($p.CommandLine -and $p.CommandLine -like "*$InstallDir*") { $hit = $true }
        if ($hit) { [void]$targets.Add([int]$p.ProcessId) }
    }

    foreach ($targetId in ($targets | Sort-Object -Unique)) {
        try {
            Stop-Process -Id $targetId -Force -ErrorAction Stop
            $found = $true
        } catch { }
    }
    return $found
}

function New-Shortcut([string]$path, [string]$target, [string]$workdir, [int]$windowStyle, [string]$arguments = '') {
    $parent = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $parent)) {
        [void](New-Item -ItemType Directory -Force -Path $parent)
    }
    $ws = New-Object -ComObject WScript.Shell
    $lnk = $ws.CreateShortcut($path)
    $lnk.TargetPath = $target
    $lnk.WorkingDirectory = $workdir
    $lnk.Description = 'vivo TWS local RFCOMM bridge (http://127.0.0.1:8765/)'
    $lnk.WindowStyle = $windowStyle
    if ($arguments) { $lnk.Arguments = $arguments }
    $lnk.Save()
}

# ---------------------------------------------------------------- uninstall

if ($Uninstall) {
    Write-Step 'Stopping installed bridge...'
    if (Stop-BridgeProcesses) { Write-Ok 'Bridge process stopped.' }

    Write-Step 'Removing shortcuts...'
    foreach ($p in (Get-ShortcutPaths)) {
        if (Test-Path -LiteralPath $p) {
            Remove-Item -LiteralPath $p -Force
            Write-Ok "Removed $p"
        }
    }

    if (Test-Path -LiteralPath $InstallDir) {
        $removed = $false
        for ($i = 0; $i -lt 10; $i++) {
            try {
                Remove-Item -LiteralPath $InstallDir -Recurse -Force -ErrorAction Stop
                $removed = $true
                break
            } catch {
                Start-Sleep -Milliseconds 500
            }
        }
        if ($removed) {
            Write-Ok "Removed $InstallDir"
        } else {
            Write-Warn "Could not remove ${InstallDir}: a bridge window may still be open. Close it and run uninstall.cmd again."
        }
    } else {
        Write-Warn "Install dir not found: $InstallDir"
    }

    Write-Ok 'Uninstall finished.'
    exit 0
}

# ------------------------------------------------------------ find python

$exeSrc = Join-Path $SourceDir 'vivo-bridge.exe'
$useExe = Test-Path -LiteralPath $exeSrc

if ($useExe) {
    Write-Ok 'Bundled runtime: vivo-bridge.exe (no Python required)'
} else {

Write-Step 'Looking for Python 3...'
$candidates = New-Object System.Collections.ArrayList

$cmd = Get-Command py.exe -ErrorAction SilentlyContinue
if ($cmd) { [void]$candidates.Add(@{ Exe = $cmd.Source; Prefix = @('-3') }) }

$cmd = Get-Command python.exe -ErrorAction SilentlyContinue
if ($cmd -and $cmd.Source -notlike '*WindowsApps*' -and $cmd.Source -notlike '*\mise\shims\*') {
    [void]$candidates.Add(@{ Exe = $cmd.Source; Prefix = @() })
}

$patterns = @(
    (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe'),
    (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python*\python.exe'),
    'D:\AgentDir\CherryStudio\Toolchain\mise\uv-python\cpython-*\python.exe'
)
foreach ($pattern in $patterns) {
    $hits = Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
    foreach ($hit in $hits) {
        [void]$candidates.Add(@{ Exe = $hit.FullName; Prefix = @() })
    }
}

$mise = Get-Command mise.exe -ErrorAction SilentlyContinue
if ($mise) {
    try {
        # Call mise through .NET so its stderr noise stays out of the installer output.
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $mise.Source
        $psi.Arguments = 'which python'
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $mp = [System.Diagnostics.Process]::Start($psi)
        $mout = $mp.StandardOutput.ReadToEnd()
        [void]$mp.StandardError.ReadToEnd()
        $mp.WaitForExit()
        if ($mp.ExitCode -eq 0 -and $mout.Trim()) {
            [void]$candidates.Add(@{ Exe = $mout.Trim(); Prefix = @() })
        }
    } catch { }
}

function Test-PythonCandidate($cand) {
    try {
        if ($cand.Prefix.Count -gt 0) {
            $out = & $cand.Exe $cand.Prefix[0] '-c' 'import sys;print(sys.version_info[0])'
        } else {
            $out = & $cand.Exe '-c' 'import sys;print(sys.version_info[0])'
        }
        if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { return $false }
        $text = ($out | Out-String).Trim()
        if ($text -match '3') { return $true }
    } catch { }
    return $false
}

$pythonExe = $null
foreach ($cand in $candidates) {
    if (Test-PythonCandidate $cand) {
        $pythonExe = $cand.Exe
        break
    }
}

if (-not $pythonExe) {
    Fail 'Python 3 not found. Use the full package with vivo-bridge.exe, or install Python 3.'
}
Write-Ok "Python: $pythonExe"

}

# ------------------------------------------------------------------ files

$required = @('bridge.py', 'start.cmd', 'stop.cmd', 'README.md')
foreach ($name in $required) {
    $src = Join-Path $SourceDir $name
    if (-not (Test-Path -LiteralPath $src)) {
        Fail "Missing $name next to install.ps1. Extract the whole zip first."
    }
}

$SiteDir = Split-Path -Parent $SourceDir
$siteFiles = @('index.html', 'diagnose.html')
$hasSite = Test-Path -LiteralPath (Join-Path $SiteDir 'index.html')
if (-not $hasSite) {
    Write-Warn 'No local console page in this package; bridge will redirect / to the online console.'
}

Write-Step "Installing to $InstallDir"
[void](New-Item -ItemType Directory -Force -Path $InstallDir)
foreach ($name in $required) {
    Copy-Item -LiteralPath (Join-Path $SourceDir $name) -Destination $InstallDir -Force
}
if ($useExe) {
    Copy-Item -LiteralPath $exeSrc -Destination $InstallDir -Force
    $exeMB = [math]::Round((Get-Item -LiteralPath $exeSrc).Length / 1MB, 1)
    Write-Ok "Runtime: vivo-bridge.exe ($exeMB MB, no Python needed)"
}
if ($hasSite) {
    foreach ($name in $siteFiles) {
        Copy-Item -LiteralPath (Join-Path $SiteDir $name) -Destination $InstallDir -Force
    }
    $assetsSrc = Join-Path $SiteDir 'assets'
    if (Test-Path -LiteralPath $assetsSrc) {
        $assetsDst = Join-Path $InstallDir 'assets'
        if (-not (Test-Path -LiteralPath $assetsDst)) {
            [void](New-Item -ItemType Directory -Force -Path $assetsDst)
        }
        Copy-Item -Path (Join-Path $assetsSrc '*') -Destination $assetsDst -Recurse -Force
    }
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
if ($useExe) {
    $runTemplate = @'
@echo off
chcp 65001 >nul
cd /d "%~dp0"
"%~dp0vivo-bridge.exe" %*
echo.
pause
'@
} else {
    $runTemplate = @'
@echo off
chcp 65001 >nul
cd /d "%~dp0"
"__PYTHON__" -u "%~dp0bridge.py" %*
echo.
pause
'@
}
$runContent = $runTemplate
if (-not $useExe) {
    $runContent = $runContent.Replace('__PYTHON__', $pythonExe)
}
$runContent = $runContent -replace "\r?\n", "`r`n"
$runPath = Join-Path $InstallDir 'run.cmd'
[System.IO.File]::WriteAllText($runPath, $runContent, $utf8NoBom)
Write-Ok "Launcher: $runPath"

if ($useExe) {
    $stopTemplate = @'
@echo off
chcp 65001 >nul
"%~dp0vivo-bridge.exe" --stop
echo.
pause
'@
    $stopPath = Join-Path $InstallDir 'stop.cmd'
    [System.IO.File]::WriteAllText($stopPath, ($stopTemplate -replace "\r?\n", "`r`n"), $utf8NoBom)
    Write-Ok "Stopper: $stopPath"
}

# Background mode: hidden launcher, no console window / taskbar icon
$logPath = Join-Path $InstallDir 'bridge.log'
if ($useExe) {
    $vbsPath = Join-Path $InstallDir 'start-hidden.vbs'
    $vbs = @"
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "$InstallDir"
sh.Run """$($InstallDir)\vivo-bridge.exe"" --log-file ""$logPath""", 0, False
"@
    $vbs = $vbs -replace "\r?\n", "`r`n"
    $unicode = New-Object System.Text.UnicodeEncoding($false, $true)
    [System.IO.File]::WriteAllText($vbsPath, $vbs, $unicode)
    $shortcutTarget = Join-Path $env:WINDIR 'System32\wscript.exe'
    $shortcutArgs = "`"$vbsPath`""
    $shortcutWindow = 1
    $useHidden = $true
    Write-Ok "Background launcher: $vbsPath (hidden, no console)"
} else {
    $pythonwExe = Join-Path (Split-Path -Parent $pythonExe) 'pythonw.exe'
    $useHidden = Test-Path -LiteralPath $pythonwExe
    if ($useHidden) {
        $shortcutTarget = $pythonwExe
        $shortcutArgs = "-u `"$InstallDir\bridge.py`" --log-file `"$logPath`""
        $shortcutWindow = 1
        Write-Ok "Background launcher: $pythonwExe (no console)"
    } else {
        $shortcutTarget = $runPath
        $shortcutArgs = ''
        $shortcutWindow = 7
        Write-Warn 'pythonw.exe not found; shortcuts fall back to a minimized console.'
    }
}

# -------------------------------------------------------------- shortcuts

if (-not $NoShortcut) {
    Write-Step 'Creating shortcuts...'
    $startMenu = Join-Path ([Environment]::GetFolderPath('Programs')) $LinkName
    New-Shortcut $startMenu $shortcutTarget $InstallDir $shortcutWindow $shortcutArgs
    Write-Ok "Start Menu: $startMenu"

    $desktop = Join-Path ([Environment]::GetFolderPath('Desktop')) $LinkName
    New-Shortcut $desktop $shortcutTarget $InstallDir $shortcutWindow $shortcutArgs
    Write-Ok "Desktop:    $desktop"
}

$startupLink = Join-Path ([Environment]::GetFolderPath('Startup')) $LinkName
if ($NoAutostart) {
    if (Test-Path -LiteralPath $startupLink) {
        Remove-Item -LiteralPath $startupLink -Force
        Write-Ok 'Autostart shortcut removed.'
    } else {
        Write-Ok 'Autostart disabled (nothing to remove).'
    }
} else {
    New-Shortcut $startupLink $shortcutTarget $InstallDir $shortcutWindow $shortcutArgs
    if ($useHidden) {
        Write-Ok "Autostart:  $startupLink (hidden, no taskbar)"
    } else {
        Write-Ok "Autostart:  $startupLink (minimized at logon)"
    }
}

# ------------------------------------------------------------- smoke test

$testPort = 8766
$testBase = "http://127.0.0.1:$testPort"
Write-Step "Smoke test on port $testPort..."

$portBusy = $false
try {
    $null = Invoke-WebRequest -Uri "$testBase/bridge/health" -UseBasicParsing -TimeoutSec 1
    $portBusy = $true
} catch { }

if ($portBusy) {
    Write-Warn "Port $testPort is busy; skipped the smoke test."
} else {
    if ($useExe) {
        $proc = Start-Process -FilePath (Join-Path $InstallDir 'vivo-bridge.exe') `
            -ArgumentList @('--port', "$testPort") `
            -WorkingDirectory $InstallDir -WindowStyle Hidden -PassThru
        $waitSeconds = 4
    } else {
        $proc = Start-Process -FilePath $pythonExe `
            -ArgumentList @('-u', (Join-Path $InstallDir 'bridge.py'), '--port', "$testPort") `
            -WorkingDirectory $InstallDir -WindowStyle Hidden -PassThru
        $waitSeconds = 2
    }
    Start-Sleep -Seconds $waitSeconds
    $healthy = $false
    try {
        $resp = Invoke-WebRequest -Uri "$testBase/bridge/health" -UseBasicParsing -TimeoutSec 3
        if ($resp.StatusCode -eq 200) { $healthy = $true }
    } catch { }

    # Stop through --stop: it finds the real server PID (onefile exe spawns a child).
    try {
        if ($useExe) {
            & (Join-Path $InstallDir 'vivo-bridge.exe') --port "$testPort" --stop | Out-Null
        } else {
            & $pythonExe (Join-Path $InstallDir 'bridge.py') --port "$testPort" --stop | Out-Null
        }
    } catch { }
    try { Stop-Process -Id $proc.Id -Force -ErrorAction Stop } catch { }

    if ($healthy) {
        Write-Ok 'Smoke test passed: bridge answered /bridge/health.'
    } else {
        Write-Warn 'Bridge did not answer the health check; run the shortcut and read bridge.log.'
    }
}

# ------------------------------------------------------------ start now

if (-not $NoStart) {
    $running = $false
    try {
        $null = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec 2
        $running = $true
    } catch { }

    if ($running) {
        Write-Ok 'Bridge is already running on port 8765.'
    } else {
        try {
            Start-Process -FilePath $shortcutTarget -ArgumentList $shortcutArgs `
                -WorkingDirectory $InstallDir -WindowStyle Hidden
            Start-Sleep -Seconds 4
            $started = $false
            try {
                $resp = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec 3
                if ($resp.StatusCode -eq 200) { $started = $true }
            } catch { }
            if ($started) {
                Write-Ok 'Bridge started in background (http://127.0.0.1:8765/).'
            } else {
                Write-Warn 'Bridge did not come up yet; start it from the shortcut and read bridge.log.'
            }
        } catch {
            Write-Warn "Could not start the bridge automatically: $($_.Exception.Message)"
        }
    }
}

Write-Host ''
Write-Ok 'Install finished.'
Write-Host "  Folder : $InstallDir"
Write-Host "  Start  : $runPath"
Write-Host "  Open   : http://127.0.0.1:8765/"
Write-Host '  Console: https://ikunattackerz.uk/vivo-buds-web/'
if ($useExe) {
    Write-Host '  Runtime: bundled vivo-bridge.exe (no Python required)'
} else {
    Write-Host "  Python : $pythonExe"
}
if ($NoAutostart) {
    Write-Host '  Logon  : autostart disabled'
} else {
    Write-Host '  Logon  : autostart ON (install.cmd -NoAutostart to disable)'
}
if ($useHidden) {
    Write-Host "  Log    : $logPath"
    Write-Host "  Stop   : $InstallDir\stop.cmd  (or run.cmd --stop)"
}
Write-Host '  Remove : install.cmd -Uninstall'
exit 0
