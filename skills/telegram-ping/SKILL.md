---
name: telegram-ping
description: >-
  Send messages, progress pings, screenshots, or files directly to the user's
  personal Telegram bot. ONLY use this skill when the user explicitly asks to
  ping, notify, or send something to Telegram, or when a prompt starts with
  [Telegram | Rich] / [Telegram | Compact].
---

# Telegram Ping Helper

When the user explicitly asks you to send a message, progress update, image,
or file to Telegram, run `notify.py` from your `Antigravity-Telegram-Companion`
installation directory:

- **Send a text message (Rich Markdown by default):**
  ```powershell
  python "<REPO_DIR>\notify.py" "## Build complete!\n\n- Tests passed\n- Ready to ship"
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
- **`[Telegram | Rich]` (Default — Bot API 10.1+ Rich Messages):**
  You can freely use full Markdown: headings (`#`, `##`), aligned GFM tables,
  task checklists (`- [x]`), fenced code blocks, LaTeX math (`$x^2$`),
  blockquotes, and collapsible `<details>` blocks. Avoid raw `file:///` links.
- **`[Telegram | Compact]` (Compact HTML mode):**
  Keep replies clean, concise, and minimal — short paragraphs, simple bullet
  points, no markdown tables, and no `file:///` links.
- When sending files back through the Telegram bridge, include
  `[SEND_FILE: C:\absolute\path\to\file]` in your final reply.
- `notify.py` sends text via `sendRichMessage` by default with automatic
  fallback to compact HTML (`--compact` forces HTML; `--raw` sends plain text).
