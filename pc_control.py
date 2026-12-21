"""Permission-gated PC control utilities (status, shell, screenshots, power, files)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import ImageGrab
import comtypes
from pycaw.pycaw import AudioUtilities

TELEGRAM_MAX_FILE_BYTES = 49 * 1024 * 1024  # 49 MB safe margin under 50 MB Bot API limit
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


async def run_shell(command: str, timeout: int = 60) -> tuple[int, str]:
    """Execute a PowerShell command silently (no console window) and return (returncode, output)."""
    proc = await asyncio.create_subprocess_exec(
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-Command",
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, f"Command timed out after {timeout}s."
    text = (stdout or b"").decode("utf-8", errors="replace").strip()
    return proc.returncode or 0, text or "(no output)"


async def get_pc_status() -> str:
    """Return system status, Antigravity & Bot RAM usage, and open foreground apps."""
    bot_pid = os.getpid()
    ps = rf"""
$os = Get-CimInstance Win32_OperatingSystem
$cpu = (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
$totalRam = [math]::Round($os.TotalVisibleMemorySize / 1MB, 1)
$freeRam = [math]::Round($os.FreePhysicalMemory / 1MB, 1)
$usedRam = [math]::Round($totalRam - $freeRam, 1)
$disk = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='C:'"
$freeDisk = [math]::Round($disk.FreeSpace / 1GB, 1)
$totalDisk = [math]::Round($disk.Size / 1GB, 1)
$uptime = (Get-Date) - $os.LastBootUpTime
$bat = Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue | Select-Object -First 1
$batStr = if ($bat) {{ "$($bat.EstimatedChargeRemaining)%" }} else {{ "AC / Desktop" }}

$botProc = Get-Process -Id {bot_pid} -ErrorAction SilentlyContinue
$botRamMb = if ($botProc) {{ [math]::Round($botProc.WorkingSet64 / 1MB, 1) }} else {{ 0 }}

$agProcs = Get-Process -Name "Antigravity", "language_server" -ErrorAction SilentlyContinue
$agRamMb = if ($agProcs) {{ [math]::Round(($agProcs | Measure-Object WorkingSet64 -Sum).Sum / 1MB, 1) }} else {{ 0 }}

$apps = Get-Process | Where-Object {{ $_.MainWindowTitle -ne "" }} |
    Sort-Object WorkingSet64 -Descending |
    Select-Object -First 8 |
    ForEach-Object {{ "$($_.ProcessName) ($([math]::Round($_.WorkingSet64 / 1MB, 0)) MB)" }}
$appsStr = if ($apps) {{ $apps -join ", " }} else {{ "None" }}

"Host: $env:COMPUTERNAME`nCPU: $cpu% | RAM: $usedRam / $totalRam GB`nDisk C: $freeDisk / $totalDisk GB free`nUptime: $([int]$uptime.TotalHours)h $($uptime.Minutes)m | Power: $batStr`nBot RAM: $botRamMb MB | Antigravity RAM: $agRamMb MB`nOpen Apps: $appsStr"
"""
    _, out = await run_shell(ps, timeout=15)
    return out


async def take_screenshot(output_path: Path) -> Path:
    """Capture the screen silently in-process using Pillow (no popup window)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    def _grab() -> None:
        img = ImageGrab.grab(all_screens=True)
        img.save(output_path, format="PNG")

    await asyncio.to_thread(_grab)
    return output_path


async def power_action(action: str) -> str:
    """Execute a PC power action: shutdown, restart, lock, or sleep."""
    action = action.lower().strip()
    if action == "shutdown":
        await run_shell("shutdown /s /t 5", timeout=10)
        return "PC will shut down in 5 seconds."
    if action == "restart":
        await run_shell("shutdown /r /t 5", timeout=10)
        return "PC will restart in 5 seconds."
    if action == "lock":
        await run_shell("rundll32.exe user32.dll,LockWorkStation", timeout=10)
        return "PC locked."
    if action == "sleep":
        await run_shell("rundll32.exe powrprof.dll,SetSuspendState 0,1,0", timeout=10)
        return "PC entering sleep mode."
    raise ValueError(f"Unknown power action: {action}")


def _volume_sync(action: str, value: int | None = None) -> tuple[int, bool]:
    """Read or update Windows master speaker volume in-process."""
    comtypes.CoInitialize()
    try:
        ep = AudioUtilities.GetSpeakers().EndpointVolume
        current = round(ep.GetMasterVolumeLevelScalar() * 100)
        muted = bool(ep.GetMute())
        act = action.lower().strip()
        if act == "get":
            return current, muted
        if act == "mute":
            ep.SetMute(1, None)
            return current, True
        if act == "unmute":
            ep.SetMute(0, None)
            return current, False
        if act == "toggle":
            new_mute = not muted
            ep.SetMute(1 if new_mute else 0, None)
            return current, new_mute
        if act == "up":
            target = min(100, current + (10 if value is None else value))
        elif act == "down":
            target = max(0, current - (10 if value is None else value))
        elif act == "set":
            if value is None:
                raise ValueError("Volume value required")
            target = max(0, min(100, value))
        else:
            raise ValueError(f"Unknown volume action: {action}")

        ep.SetMasterVolumeLevelScalar(target / 100.0, None)
        if target > 0 and muted:
            ep.SetMute(0, None)
            muted = False
        return round(ep.GetMasterVolumeLevelScalar() * 100), bool(ep.GetMute())
    finally:
        comtypes.CoUninitialize()


async def get_volume_state() -> tuple[int, bool]:
    """Return current (volume_percent, is_muted)."""
    return await asyncio.to_thread(_volume_sync, "get")


async def control_volume(action: str, value: int | None = None) -> tuple[int, bool]:
    """Adjust or mute PC speaker volume and return updated (volume_percent, is_muted)."""
    return await asyncio.to_thread(_volume_sync, action, value)


def prepare_file_for_send(raw_path: str) -> tuple[Path, bool]:
    """Resolve a file or directory for Telegram upload. Returns (path, is_temp_zip)."""
    target = Path(raw_path.strip().strip('"').strip("'")).expanduser()
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {target}")

    is_temp = False
    if target.is_dir():
        tmp_dir = Path(tempfile.gettempdir()) / "ag_tg_bridge"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        zip_base = tmp_dir / target.name
        archive_path = Path(shutil.make_archive(str(zip_base), "zip", root_dir=str(target)))
        target = archive_path
        is_temp = True

    size = target.stat().st_size
    if size > TELEGRAM_MAX_FILE_BYTES:
        if is_temp:
            target.unlink(missing_ok=True)
        mb = size / (1024 * 1024)
        raise ValueError(
            f"File '{target.name}' is {mb:.1f} MB, which exceeds Telegram's 50 MB bot limit."
        )
    return target, is_temp
