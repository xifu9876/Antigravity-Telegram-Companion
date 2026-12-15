# AI Agent Setup Guide

If a user asked you to set up **Antigravity Telegram Companion** from this repository, follow these steps in order.

## Prerequisites
- **OS:** Windows 10/11 (PowerShell)
- **Python:** 3.10+ (`python --version`)
- **Antigravity Desktop App** installed and signed in

## Step 1: Clone and Install Dependencies
```powershell
git clone https://github.com/xifu9876/Antigravity-Telegram-Companion.git
cd Antigravity-Telegram-Companion
pip install -r requirements.txt
```

## Step 2: Collect User Credentials (Ask the User)
Ask the user for two values (never commit or log them):
1. **Telegram Bot Token** — created via `@BotFather` (`/newbot`) on Telegram.
2. **Telegram Numeric User ID** — retrieved via `@userinfobot` on Telegram.

Write them to `.env` in the repository root:
```ini
TELEGRAM_BOT_TOKEN=<token>
ALLOWED_USER_ID=<numeric_user_id>
```

## Step 3: Verify Syntax & Bot Connection
```powershell
python -m py_compile bot.py antigravity_client.py pc_control.py notify.py
python notify.py "Antigravity Telegram Companion setup verified."
```

## Step 4: Optional — Enable Silent Windows Boot Autostart
Ask the user if they want the bridge (and minimized Antigravity) to start automatically on Windows login:
```powershell
.\install_autostart.ps1
```
(To remove autostart later, run `.\uninstall_autostart.ps1`.)

## Step 5: Optional — Install the `telegram-ping` Antigravity Skill
If the user wants any Antigravity chat to be able to ping or send files to Telegram when explicitly asked:
1. Copy `skills/telegram-ping/SKILL.md` to `%USERPROFILE%\.gemini\antigravity\skills\telegram-ping\SKILL.md`.
2. Replace `<REPO_DIR>` with the absolute path to the cloned repository.

## Step 6: Start the Bridge Detached
```powershell
$dir = (Get-Location).Path
$pythonw = (Get-Command pythonw.exe).Source
Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = "`"$pythonw`" `"$dir\bot.py`""
    CurrentDirectory = $dir
}
```
Verify `bridge.log` shows `Application started`, then tell the user to send `/start` to their bot on Telegram.
