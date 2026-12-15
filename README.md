# Antigravity Telegram Companion

![License](https://img.shields.io/badge/license-MIT-24292e?style=flat)
![Python](https://img.shields.io/badge/python-3.10%2B-24292e?style=flat)
![Platform](https://img.shields.io/badge/platform-Windows-24292e?style=flat)

Control your local **Google Antigravity** desktop instance and PC from Telegram. Switch chats, send text or voice notes, stream live tool-call progress, transfer built files (APKs, ZIPs, reports), and run permission-gated PC controls without exposing OAuth tokens or running a heavy companion app.

![Antigravity Telegram Companion Demo](assets/demo.gif)

## Architecture

```mermaid
flowchart LR
    TG["Telegram (Mobile / Desktop)"] <-->|"Bot API (Restricted to ALLOWED_USER_ID)"| BOT["Local Bridge (bot.py)"]
    BOT <-->|"127.0.0.1 ConversationService"| LS["Antigravity Desktop App"]
    BOT -->|"Reads progress & output"| LOG["Local transcript.jsonl"]
    BOT -->|"Permission-gated"| PC["Windows PC (Status / Files / Power)"]
```

- **Local-only Antigravity integration:** Discovers the running Antigravity Language Server via `~/.gemini/antigravity/daemon/hub_*.json` and calls `ConversationService` locally. Never extracts, proxies, or touches Google OAuth tokens.
- **Clean sidebar management:** Automatically archives prior Telegram-tagged continuation turns so your Antigravity sidebar stays uncluttered.
- **Single-user locked:** Every update, callback, and file upload is strictly gated to `ALLOWED_USER_ID` in private DM only.

---

## Setup with an AI Agent (Recommended)

Point Antigravity (or any AI coding agent) to this repository and ask it to set it up using [`AGENT_SETUP.md`](AGENT_SETUP.md):

> "Clone `https://github.com/xifu9876/Antigravity-Telegram-Companion` and follow `AGENT_SETUP.md` to set it up on my PC."

---

## Manual Quickstart

1. **Create a Telegram bot** with `@BotFather` (`/newbot`) and copy the bot token.
2. **Get your numeric user ID** from `@userinfobot`.
3. **Clone & install:**
   ```powershell
   git clone https://github.com/xifu9876/Antigravity-Telegram-Companion.git
   cd Antigravity-Telegram-Companion
   pip install -r requirements.txt
   copy .env.example .env
   ```
4. **Edit `.env`** with your `TELEGRAM_BOT_TOKEN` and `ALLOWED_USER_ID`.
5. **Run the bridge:**
   ```powershell
   python bot.py
   ```
   Or double-click `start_bridge.bat`. To run silently on Windows startup (alongside minimized Antigravity), run `.\install_autostart.ps1`.

---

## Commands

| Command | Description |
| --- | --- |
| `/start` | Interactive dashboard with inline navigation & collapsible command reference |
| `/chats` | List recent Antigravity conversations and tap to select or watch |
| `/new <prompt>` | Start a fresh Antigravity conversation |
| `/use <id>` / `/clear` | Switch active chat by ID prefix or clear active chat |
| `/setproject` | Bind new Telegram chats to the active chat's Antigravity project |
| `/watch` / `/stopwatch` | Stream live tool-call progress and final output |
| `/usage` / `/model` | View local token usage and switch Hydrogen effort (`low`, `medium`, `high`, `extra_high`) or tier (`flash_lite`, `flash`, `pro`) |
| `/get <path>` | Download a file or zipped directory from your PC (up to 49 MB) |
| `/screenshot` | Capture your PC screen silently |
| `/sh <command>` | Run a PowerShell command (hidden window) |
| `/status` | Host CPU, RAM, Disk, Bot RAM, Antigravity RAM, and open foreground apps |
| `/perms` | Toggle `allow_shell`, `allow_shutdown`, `allow_files`, `allow_screenshot`, `auto_watch` |
| `/lock` / `/sleep` / `/restart` / `/shutdown` | PC power controls (`restart` and `shutdown` require 2-step confirmation) |

Plain text messages, **voice notes**, and **files/photos with captions** are forwarded directly to Antigravity.

## Standalone Notifier (`notify.py`)

Any local script or Antigravity task can send a message, file, or photo directly to your Telegram account:

```powershell
python notify.py "Build finished."
python notify.py --file "dist\app-release.apk" "Release build ready"
python notify.py --photo "preview.png" "UI check"
```

An optional Antigravity skill template is included at [`skills/telegram-ping/SKILL.md`](skills/telegram-ping/SKILL.md).

## License

[MIT](LICENSE)
