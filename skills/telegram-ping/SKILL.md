---
name: telegram-ping
description: >-
  Send messages, progress pings, screenshots, or files directly to the user's
  personal Telegram bot. ONLY use this skill when the user explicitly asks to
  ping, notify, or send something to Telegram.
---

# Telegram Ping Helper

When the user explicitly asks you to send a message, progress update, image,
or file to Telegram, run `notify.py` from your `Antigravity-Telegram-Companion`
installation directory:

- **Send a text message:**
  ```powershell
  python "<REPO_DIR>\notify.py" "Build complete!"
  ```
- **Send a file (APK, ZIP, PDF, etc.):**
  ```powershell
  python "<REPO_DIR>\notify.py" --file "C:\path\to\file.zip" "Here is your build"
  ```
- **Send an image:**
  ```powershell
  python "<REPO_DIR>\notify.py" --photo "C:\path\to\preview.png" "Preview"
  ```

## Formatting Guidelines for Telegram
- Keep messages **clean, concise, and minimal** — Telegram is read on a phone.
- `notify.py` automatically converts Markdown (`**bold**`, `*italic*`,
  `` `code` ``, ```` ```pre``` ````, `- bullets`, `> quotes`, `[label](url)`)
  into Telegram HTML (pass `--raw` to send unformatted plain text).
- Avoid markdown tables, heavy `###` heading chains, and `file:///` links
  (local paths should be written as plain filenames or `` `code` ``).
