$ErrorActionPreference = "Stop"

$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BotScript = Join-Path $BridgeDir "bot.py"
$PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $PythonW) {
    $PythonExe = (Get-Command python.exe).Source
    $PythonW = Join-Path (Split-Path -Parent $PythonExe) "pythonw.exe"
}
if (-not (Test-Path $PythonW)) {
    throw "pythonw.exe not found."
}

$StartupDir = [Environment]::GetFolderPath("Startup")
$WshShell = New-Object -ComObject WScript.Shell

# 1. Telegram Bridge (silent pythonw)
$BridgeShortcut = Join-Path $StartupDir "AntigravityTelegramBridge.lnk"
$s1 = $WshShell.CreateShortcut($BridgeShortcut)
$s1.TargetPath = $PythonW
$s1.Arguments = "`"$BotScript`""
$s1.WorkingDirectory = $BridgeDir
$s1.WindowStyle = 7  # Minimized / hidden
$s1.Description = "Antigravity Telegram Personal Bridge"
$s1.Save()
Write-Host "Autostart shortcut created: $BridgeShortcut"

# 2. Antigravity App (minimized on boot)
$AgExe = Join-Path $env:LOCALAPPDATA "Programs\Antigravity\Antigravity.exe"
if (Test-Path $AgExe) {
    $AgShortcut = Join-Path $StartupDir "AntigravityApp.lnk"
    $s2 = $WshShell.CreateShortcut($AgShortcut)
    $s2.TargetPath = $AgExe
    $s2.WorkingDirectory = Split-Path -Parent $AgExe
    $s2.WindowStyle = 7  # Minimized
    $s2.Description = "Antigravity App"
    $s2.Save()
    Write-Host "Autostart shortcut created: $AgShortcut"
} else {
    Write-Warning "Antigravity.exe not found at $AgExe"
}
