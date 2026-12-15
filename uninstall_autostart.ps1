$StartupDir = [Environment]::GetFolderPath("Startup")
foreach ($name in @("AntigravityTelegramBridge.lnk", "AntigravityApp.lnk")) {
    $path = Join-Path $StartupDir $name
    if (Test-Path $path) {
        Remove-Item $path -Force
        Write-Host "Removed autostart shortcut: $path"
    }
}
