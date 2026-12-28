"""Antigravity <-> Telegram Personal Bridge Bot.

Restricted strictly to ALLOWED_USER_ID. Supports:
- Listing, switching, creating, and watching Antigravity conversations
- Live progress updates (tool calls) and final output previews
- Sending/receiving files (including zipping folders like build outputs)
- Permission-gated PC controls (status, screenshot, shell, lock/sleep/restart/shutdown)
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import html
import json
import logging
import os
import re
import socket
import uuid
from pathlib import Path
from typing import Any

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from antigravity_client import AntigravityClient
from pc_control import (
    control_volume,
    get_pc_status,
    get_volume_state,
    power_action,
    prepare_file_for_send,
    run_shell,
    take_screenshot,
)
from tg_format import (
    SEND_FILE_PATTERN,
    chunk_markdown,
    markdown_to_telegram_html,
    strip_send_file_directives,
)
from tg_rich import (
    build_thinking_blocks,
    edit_rich_menu,
    format_activity_details_markdown,
    send_rich_draft,
    send_rich_menu,
    send_rich_message,
    summarize_live_tools,
)
from updater import (
    apply_update,
    check_for_updates,
    consume_update_notice,
    get_current_version,
    restart_bot_process,
)

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
INBOX_DIR = BASE_DIR / "inbox"
SCREENSHOT_PATH = BASE_DIR / "inbox" / "latest_screenshot.png"
PID_PATH = BASE_DIR / "bot.pid"

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(BASE_DIR / "bridge.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("ag_tg_bridge")


def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


load_env(BASE_DIR / ".env")
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])

DEFAULT_CONFIG: dict[str, Any] = {
    "active_conversation_id": None,
    "project_id": None,
    "default_model": "gemini-helium-medium",
    "auto_watch": True,
    "watch_all_chats": False,
    "auto_update": True,
    "rich_messages": True,
    "permissions": {
        "allow_shell": True,
        "allow_shutdown": True,
        "allow_files": True,
        "allow_screenshot": True,
        "allow_approvals": True,
    },
}

TIER_ALIASES: tuple[str, ...] = ("flash_lite", "flash", "pro")
LEVEL_SHORT_LABELS: dict[str, str] = {
    "low": "Low",
    "medium": "Med",
    "high": "High",
    "xhigh": "XHigh",
    "extra_high": "XHigh",
}


def _resolve_model_choice(choice: str, current_model: str, catalog: dict[str, Any]) -> str | None:
    """Resolve user input (effort, tier alias, or full model ID) against the live catalog."""
    raw = choice.strip().lower()
    if raw == "extra_high":
        raw = "xhigh"

    models = catalog.get("models") or []
    enabled_ids = {m["id"] for m in models if not m.get("disabled")}
    if raw in enabled_ids or raw in TIER_ALIASES:
        return raw

    # Effort shorthand applies to the current model's family (or first enabled family)
    families = [f for f in (catalog.get("families") or []) if not f.get("disabled")]
    if raw in {"low", "medium", "high", "xhigh"} and families:
        target_family = next(
            (f for f in families if any(l["id"] == current_model for l in f.get("levels") or [])),
            families[0],
        )
        for lvl in target_family.get("levels") or []:
            if lvl.get("suffix") == raw and not lvl.get("disabled"):
                return lvl["id"]

    # Allow explicit family/custom IDs as a fallback
    if raw.startswith(("gemini-", "claude-")) and not raw.endswith("-disabled"):
        return raw
    return None


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        save_config(DEFAULT_CONFIG)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(DEFAULT_CONFIG))
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    merged.update({k: v for k, v in data.items() if k != "permissions"})
    if isinstance(data.get("permissions"), dict):
        merged["permissions"].update(data["permissions"])
    return merged


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


ag_client = AntigravityClient()
watch_tasks: dict[str, asyncio.Task[None]] = {}
pending_interactions: dict[str, dict[str, Any]] = {}
notified_waiting_steps: dict[tuple[str, int], str] = {}
pending_workflow: dict[int, str] = {}
monitor_task: asyncio.Task[None] | None = None

AG_WORKFLOWS: tuple[tuple[str, str, str], ...] = (
    ("plan", "/plan", "📋 /plan"),
    ("grill_me", "/grill-me", "🔥 /grill-me"),
    ("brainstorm", "/brainstorming", "💡 /brainstorming"),
    ("boost", "/boost", "🚀 /boost"),
    ("compact", "/compact", "🧹 /compact"),
    ("verify", "/verify-and-stop", "✅ /verify-and-stop"),
)
AG_WORKFLOW_ALIASES: dict[str, str] = {
    **{tg_cmd: ag_cmd for tg_cmd, ag_cmd, _ in AG_WORKFLOWS},
    "grill": "/grill-me",
    "brainstorming": "/brainstorming",
}
CHATS_PER_PAGE = 8
CHATS_CACHE_TTL = 15.0
_chats_cache: dict[str, Any] = {"items": [], "fetched_at": 0.0}


def _fmt_tok(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.2f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def _ascii_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a compact aligned monospaced table suitable for Telegram <pre> blocks."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(cell))
    fmt_row = lambda r: " | ".join(
        str(r[i] if i < len(r) else "").ljust(widths[i]) for i in range(len(widths))
    ).rstrip()
    sep = "-+-".join("-" * w for w in widths)
    lines = [fmt_row(headers), sep] + [fmt_row(r) for r in rows]
    return "\n".join(lines)


def _md_escape_cell(value: Any) -> str:
    return " ".join(str(value).replace("|", "\\|").split())


def _md_table(
    headers: list[str],
    rows: list[list[Any]],
    aligns: list[str] | None = None,
) -> str:
    """Render a true Markdown table for Telegram Bot API 10.1+ Rich Messages."""
    align_map = {"left": ":---", "center": ":---:", "right": "---:"}
    sep_cells = [
        align_map.get(aligns[i], ":---") if aligns and i < len(aligns) else ":---"
        for i in range(len(headers))
    ]
    lines = [
        "| " + " | ".join(_md_escape_cell(h) for h in headers) + " |",
        "| " + " | ".join(sep_cells) + " |",
    ]
    for row in rows:
        padded = [
            _md_escape_cell(row[i] if i < len(row) else "")
            for i in range(len(headers))
        ]
        lines.append("| " + " | ".join(padded) + " |")
    return "\n".join(lines)


async def _reply_menu(
    message: Any,
    text: str,
    kb: InlineKeyboardMarkup,
    mode: str | None,
) -> None:
    if mode == "rich":
        ok = await send_rich_menu(BOT_TOKEN, message.chat_id, text, kb)
        if ok:
            return
        await message.reply_text(re.sub(r"[*_`<>]", "", text)[:4000], reply_markup=kb)
        return
    await message.reply_text(text, reply_markup=kb, parse_mode=mode)


async def _edit_menu(
    query: Any,
    text: str,
    kb: InlineKeyboardMarkup,
    mode: str | None,
) -> None:
    if mode == "rich":
        ok = await edit_rich_menu(
            BOT_TOKEN, query.message.chat_id, query.message.message_id, text, kb
        )
        if ok:
            return
        try:
            await query.edit_message_text(re.sub(r"[*_`<>]", "", text)[:4000], reply_markup=kb)
        except BadRequest:
            pass
        return
    try:
        await query.edit_message_text(text, reply_markup=kb, parse_mode=mode)
    except BadRequest:
        pass


def _parse_pc_status_kv(raw: str) -> tuple[dict[str, str], str]:
    """Parse key:value pairs out of pc_control.get_pc_status() text."""
    kv: dict[str, str] = {}
    open_apps = ""
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("Open Apps:"):
            open_apps = line.partition(":")[2].strip()
            continue
        for part in line.split("|"):
            part = part.strip()
            if ":" in part:
                k, _, v = part.partition(":")
                kv[k.strip()] = v.strip()
    return kv, open_apps


def is_authorized(update: Update) -> bool:
    user = update.effective_user
    chat = update.effective_chat
    return bool(
        user
        and chat
        and user.id == ALLOWED_USER_ID
        and chat.id == ALLOWED_USER_ID
    )


def chunk_text(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        split_at = text.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")
    return chunks


async def send_long_message(
    bot, chat_id: int, text: str, use_rich: bool | None = None
) -> None:
    cleaned = strip_send_file_directives(text)
    if not cleaned:
        return
    if use_rich is None:
        use_rich = bool(load_config().get("rich_messages", True))
    if use_rich:
        ok = await send_rich_message(BOT_TOKEN, chat_id, text)
        if ok:
            return
        logger.warning("Rich message send failed, falling back to compact HTML")
    for part in chunk_markdown(cleaned):
        html_part = markdown_to_telegram_html(part)
        if not html_part:
            continue
        try:
            if len(html_part) <= 4096:
                await bot.send_message(
                    chat_id=chat_id,
                    text=html_part,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            else:
                for sub in chunk_text(part, limit=3900):
                    await bot.send_message(chat_id=chat_id, text=sub)
        except BadRequest as exc:
            logger.warning("HTML send failed (%s), falling back to plain text", exc)
            for sub in chunk_text(part, limit=3900):
                await bot.send_message(chat_id=chat_id, text=sub)


async def send_file_to_chat(bot, chat_id: int, raw_path: str, caption: str = "") -> None:
    target, is_temp = prepare_file_for_send(raw_path)
    try:
        with target.open("rb") as fh:
            await bot.send_document(
                chat_id=chat_id,
                document=fh,
                filename=target.name,
                caption=caption[:1024] if caption else None,
            )
    finally:
        if is_temp:
            target.unlink(missing_ok=True)


def _main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("💬 Chats", callback_data="menu:chats"),
                InlineKeyboardButton("🆕 New Chat", callback_data="menu:new"),
            ],
            [
                InlineKeyboardButton("🧩 Workflows", callback_data="menu:workflows"),
                InlineKeyboardButton("📊 Model & Usage", callback_data="menu:usage"),
            ],
            [
                InlineKeyboardButton("🖥 PC Status", callback_data="menu:status"),
                InlineKeyboardButton("📸 Screenshot", callback_data="menu:screenshot"),
            ],
            [
                InlineKeyboardButton("🔊 Volume", callback_data="menu:volume"),
                InlineKeyboardButton("⚡ Power", callback_data="menu:power"),
            ],
            [
                InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings"),
            ],
        ]
    )


def _render_home(cfg: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup, str | None]:
    active = cfg.get("active_conversation_id")
    active_raw = active[:8] if active else "None (next msg starts new)"
    model_raw = str(cfg.get("default_model", "gemini-helium-medium"))
    rich_on = bool(cfg.get("rich_messages", True))
    mode_badge = "Rich" if rich_on else "Compact"

    if rich_on:
        text = (
            "### Antigravity Personal Bridge\n\n"
            f"Active: `{active_raw}` · Mode: `{mode_badge}` · Model: `{model_raw}`\n\n"
            "<details>\n"
            "<summary>Commands Reference</summary>\n\n"
            "| Command | Description |\n"
            "| :--- | :--- |\n"
            "| `/chats` | Browse & switch chats (paginated) |\n"
            "| `/new <prompt>` | Start a fresh chat |\n"
            "| `/use <id>` | Switch active chat (or `/clear`) |\n"
            "| `/setproject` | Bind chats to active project |\n"
            "| `/watch` · `/stopwatch` | Live progress watcher |\n"
            "| `/model [name]` | Switch model or effort |\n"
            "| `/usage` | Token usage & model quotas |\n"
            "| `/status` | PC, RAM & open apps |\n"
            "| `/vol [0-100\\|up\\|down\\|mute]` | Native PC volume |\n"
            "| `/screenshot` | Capture screen silently |\n"
            "| `/get <path>` | Send file or folder (`.zip`) |\n"
            "| `/sh <cmd>` | Run PowerShell command |\n"
            "| `/lock` · `/sleep` · `/restart` · `/shutdown` | PC power |\n"
            "| `/settings` · `/perms` · `/update` | Bridge settings |\n"
            "</details>"
        )
        return text, _main_menu_keyboard(), "rich"

    active_str = html.escape(active_raw)
    model_str = html.escape(model_raw)
    text = (
        "🤖 <b>Antigravity Personal Bridge</b>\n"
        f"Active: <code>{active_str}</code>  ·  Mode: <code>{mode_badge}</code>\n"
        f"Model: <code>{model_str}</code>\n\n"
        "<blockquote expandable>"
        "<b>Commands Reference</b>\n\n"
        "<b>Chats &amp; Agent</b>\n"
        "/chats — Browse &amp; switch chats (paginated)\n"
        "/new &lt;prompt&gt; — Start a fresh chat\n"
        "/use &lt;id&gt; — Switch active chat (or /clear)\n"
        "/setproject — Bind chats to active project\n"
        "/watch — Watch active chat progress\n"
        "/stopwatch — Stop watching chats\n"
        "/model [name] — Switch model or effort\n"
        "/usage — Token usage &amp; model quotas\n\n"
        "<b>PC &amp; Files</b>\n"
        "/status — PC, RAM &amp; open apps\n"
        "/vol [0-100|up|down|mute] — Volume\n"
        "/screenshot — Capture screen silently\n"
        "/get &lt;path&gt; — Send file or folder (.zip)\n"
        "/sh &lt;cmd&gt; — Run PowerShell command\n"
        "/lock · /sleep · /restart · /shutdown\n\n"
        "<b>System</b>\n"
        "/settings — Formatting, updates &amp; perms\n"
        "/perms — Toggle permissions\n"
        "/update — Check &amp; install GitHub updates"
        "</blockquote>"
    )
    return text, _main_menu_keyboard(), ParseMode.HTML


def _render_settings(cfg: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup, str | None]:
    rich_on = bool(cfg.get("rich_messages", True))
    watch_on = bool(cfg.get("auto_watch", True))
    pc_watch_on = bool(cfg.get("watch_all_chats", True))
    upd_on = bool(cfg.get("auto_update", True))
    ver = get_current_version()

    mode_str = "Rich Messages + Live Thinking" if rich_on else "Compact HTML"
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✨ Rich Formatting: {'✅ ON' if rich_on else '❌ OFF'}",
                    callback_data="perm:rich_messages",
                )
            ],
            [
                InlineKeyboardButton(
                    f"👁 Auto-Watch: {'✅ ON' if watch_on else '❌ OFF'}",
                    callback_data="perm:auto_watch",
                )
            ],
            [
                InlineKeyboardButton(
                    f"🖥 Watch PC Chats: {'✅ ON' if pc_watch_on else '❌ OFF'}",
                    callback_data="perm:watch_all_chats",
                )
            ],
            [
                InlineKeyboardButton(
                    f"🔄 Auto-Update: {'✅ ON' if upd_on else '❌ OFF'}",
                    callback_data="perm:auto_update",
                )
            ],
            [
                InlineKeyboardButton("🔐 Permissions", callback_data="menu:perms"),
                InlineKeyboardButton("⬆️ Updates", callback_data="menu:update"),
            ],
            [InlineKeyboardButton("⬅️ Back", callback_data="menu:home")],
        ]
    )
    if rich_on:
        table = _md_table(
            ["Setting", "Value"],
            [
                ["Formatting", mode_str],
                ["Auto-Watch", "ON" if watch_on else "OFF"],
                ["Watch PC Chats", "ON" if pc_watch_on else "OFF"],
                ["Auto-Update", "ON" if upd_on else "OFF"],
                ["Version", f"`{ver['short_sha']}`"],
            ],
        )
        return f"### Settings\n\n{table}", kb, "rich"

    text = (
        "⚙️ <b>Settings</b>\n\n"
        f"Formatting: <code>{mode_str}</code>\n"
        f"Auto-Watch: <code>{'ON' if watch_on else 'OFF'}</code>\n"
        f"Watch PC Chats: <code>{'ON' if pc_watch_on else 'OFF'}</code>\n"
        f"Auto-Update: <code>{'ON' if upd_on else 'OFF'}</code>\n"
        f"Version: <code>{html.escape(ver['short_sha'])}</code>"
    )
    return text, kb, ParseMode.HTML


def _perms_keyboard(cfg: dict[str, Any]) -> InlineKeyboardMarkup:
    perms = cfg["permissions"]

    def label(name: str, key: str) -> str:
        state = "✅ ON" if perms.get(key) else "❌ OFF"
        return f"{name}: {state}"

    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(label("Remote Approvals", "allow_approvals"), callback_data="perm:allow_approvals")],
            [InlineKeyboardButton(label("Shell (/sh)", "allow_shell"), callback_data="perm:allow_shell")],
            [InlineKeyboardButton(label("Power (/shutdown)", "allow_shutdown"), callback_data="perm:allow_shutdown")],
            [InlineKeyboardButton(label("Files (/get & upload)", "allow_files"), callback_data="perm:allow_files")],
            [InlineKeyboardButton(label("Screenshot", "allow_screenshot"), callback_data="perm:allow_screenshot")],
            [InlineKeyboardButton("⬅️ Settings", callback_data="menu:settings")],
        ]
    )


def _format_conv_label(conv: dict[str, Any], active_id: str | None) -> str:
    cid = conv.get("id", "")
    ann = conv.get("annotations") or {}
    st = conv.get("state") or {}
    title = ann.get("title") or st.get("summary") or cid[:8]
    title = " ".join(title.split())[:42]
    run_state = st.get("runState", "")
    icon = "🟢" if run_state == "RUN_STATE_RUNNING" else "⚪"
    star = " ⭐" if cid == active_id else ""
    return f"{icon} {title}{star}"


def _register_pending_interaction(
    conversation_id: str,
    trajectory_id: str,
    step: dict[str, Any],
) -> str:
    """Register a waiting step and return a short 10-char callback token."""
    if len(pending_interactions) > 200:
        for old_key in list(pending_interactions.keys())[:100]:
            pending_interactions.pop(old_key, None)
    token = uuid.uuid4().hex[:10]
    pending_interactions[token] = {
        "conversation_id": conversation_id,
        "trajectory_id": trajectory_id,
        "step_index": step["step_index"],
        "kind": step["kind"],
        "spec": step.get("spec") or {},
        "handled": False,
        "chat_id": None,
        "message_id": None,
    }
    return token


def _build_waiting_alert(
    title: str,
    conversation_id: str,
    trajectory_id: str,
    step: dict[str, Any],
    allow_buttons: bool = True,
) -> tuple[str, InlineKeyboardMarkup | None, str | None]:
    """Build Telegram alert text + inline approval buttons for a WAITING step."""
    kind = step["kind"]
    spec = step.get("spec") or {}
    token = _register_pending_interaction(conversation_id, trajectory_id, step)
    safe_title = html.escape(title or conversation_id[:8])

    if kind == "runCommand":
        cmd = str(spec.get("proposedCommandLine") or spec.get("commandLine") or "(command)")
        body = (
            f"⏸ <b>Waiting for Command Approval</b>\n"
            f"Chat: <code>{safe_title}</code>\n"
            f"<pre>{html.escape(cmd[:1500])}</pre>"
        )
        kb = (
            InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Approve", callback_data=f"appr:{token}:yes"),
                        InlineKeyboardButton("❌ Reject", callback_data=f"appr:{token}:no"),
                    ]
                ]
            )
            if allow_buttons and trajectory_id
            else None
        )
        return body, kb, token

    if kind in {"permission", "filePermission"}:
        target = str(spec.get("absolutePathUri") or (spec.get("resource") or {}).get("target") or "(resource)")
        reason = str(spec.get("blockReason") or "").replace("BLOCK_REASON_", "")
        reason_line = f"\nReason: <code>{html.escape(reason)}</code>" if reason and reason != "UNSPECIFIED" else ""
        body = (
            f"⏸ <b>Waiting for Permission Approval</b>\n"
            f"Chat: <code>{safe_title}</code>{reason_line}\n"
            f"Target: <code>{html.escape(target[:1000])}</code>"
        )
        kb = (
            InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Allow", callback_data=f"appr:{token}:yes"),
                        InlineKeyboardButton("❌ Deny", callback_data=f"appr:{token}:no"),
                    ]
                ]
            )
            if allow_buttons and trajectory_id
            else None
        )
        return body, kb, token

    if kind in {"mcp", "openBrowserUrl"}:
        target = str(spec.get("url") or spec.get("toolName") or spec.get("serverName") or kind)
        label_kind = "Browser URL" if kind == "openBrowserUrl" else "MCP Tool"
        body = (
            f"⏸ <b>Waiting for {label_kind} Approval</b>\n"
            f"Chat: <code>{safe_title}</code>\n"
            f"Target: <code>{html.escape(target[:1000])}</code>"
        )
        kb = (
            InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Allow", callback_data=f"appr:{token}:yes"),
                        InlineKeyboardButton("❌ Deny", callback_data=f"appr:{token}:no"),
                    ]
                ]
            )
            if allow_buttons and trajectory_id
            else None
        )
        return body, kb, token

    if kind == "askQuestion":
        questions = spec.get("questions") or []
        q0 = questions[0] if questions and isinstance(questions[0], dict) else {}
        q_text = str(q0.get("question") or "Antigravity asked a question.")
        options = q0.get("options") or []
        is_multi = bool(q0.get("isMultiSelect", False))
        body = (
            f"❓ <b>Waiting for Your Answer</b>\n"
            f"Chat: <code>{safe_title}</code>\n\n"
            f"{html.escape(q_text[:1500])}"
        )
        rows: list[list[InlineKeyboardButton]] = []
        if allow_buttons and trajectory_id and len(questions) == 1 and not is_multi and options:
            for idx, opt in enumerate(options[:5]):
                opt_label = str(opt.get("text") if isinstance(opt, dict) else opt)[:48]
                rows.append([InlineKeyboardButton(opt_label, callback_data=f"appr:{token}:opt:{idx}")])
            rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"appr:{token}:no")])
        elif allow_buttons and trajectory_id:
            body += "\n\n<i>Multi-part question — answer on PC or tap Cancel.</i>"
            rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"appr:{token}:no")])
        return body, (InlineKeyboardMarkup(rows) if rows else None), token

    body = (
        f"⏸ <b>Waiting for User Input on PC</b>\n"
        f"Chat: <code>{safe_title}</code>\n"
        f"Prompt type: <code>{html.escape(str(kind))}</code>"
    )
    return body, None, token


async def _notify_waiting_step(
    bot,
    chat_id: int,
    title: str,
    conversation_id: str,
    trajectory_id: str,
    step: dict[str, Any],
) -> None:
    key = (conversation_id, step["step_index"])
    if key in notified_waiting_steps:
        return
    cfg = load_config()
    allow_approvals = bool(cfg["permissions"].get("allow_approvals", True))
    text, kb, token = _build_waiting_alert(
        title, conversation_id, trajectory_id, step, allow_buttons=allow_approvals
    )
    if not allow_approvals and kb is None:
        text += "\n<i>(Remote approvals OFF in /perms)</i>"
    try:
        msg = await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        notified_waiting_steps[key] = token or ""
        if token and token in pending_interactions:
            pending_interactions[token]["chat_id"] = msg.chat_id
            pending_interactions[token]["message_id"] = msg.message_id
    except Exception as exc:
        logger.warning("Failed sending waiting approval alert: %s", exc)


async def _resolve_cleared_waiting_steps(
    bot, conversation_id: str, active_indices: set[int]
) -> None:
    stale = [
        (cid, sidx)
        for (cid, sidx) in list(notified_waiting_steps.keys())
        if cid == conversation_id and sidx not in active_indices
    ]
    for key in stale:
        token = notified_waiting_steps.pop(key, "")
        entry = pending_interactions.get(token)
        if entry and not entry.get("handled") and entry.get("chat_id") and entry.get("message_id"):
            entry["handled"] = True
            try:
                await bot.edit_message_text(
                    chat_id=entry["chat_id"],
                    message_id=entry["message_id"],
                    text="☑️ Approval resolved on PC — resuming task.",
                )
            except Exception:
                pass


async def watch_conversation(
    bot,
    chat_id: int,
    conversation_id: str,
    title_hint: str = "",
    baseline_steps: int | None = None,
    baseline_response: str | None = None,
    wait_for_new_turn: bool = False,
) -> None:
    """Poll a conversation until IDLE + 0 running tasks, alerting on WAITING steps."""
    cfg_start = load_config()
    use_rich = bool(cfg_start.get("rich_messages", True))
    draft_id = max(1, int(asyncio.get_running_loop().time() * 1000) & 0x7FFFFFFF)
    draft_ok = False
    progress_msg = None

    if use_rich:
        draft_ok = await send_rich_draft(
            BOT_TOKEN,
            chat_id,
            draft_id,
            build_thinking_blocks("Thinking through your request..."),
            can_stop=True,
        )
    if not draft_ok:
        progress_msg = await bot.send_message(
            chat_id=chat_id,
            text=f"⏳ Watching {title_hint or conversation_id[:8]}...",
        )

    last_status_text = ""
    last_draft_sig = ""
    initial_state = AntigravityClient.read_transcript_state(conversation_id)
    initial_tool_count = len(initial_state["tool_calls"])
    seen_tools = initial_tool_count
    prev_response = baseline_response if baseline_response is not None else initial_state["last_response"]
    base_steps = baseline_steps if baseline_steps is not None else initial_state["steps"]
    saw_activity = not wait_for_new_turn
    waiting_for_subagent = False
    subagent_wait_polls = 0

    try:
        for step in range(540):  # up to ~17 minutes (1s fast poll initially, then 2s)
            await asyncio.sleep(1.0 if step < 25 else 2.0)

            traj_status: str | None = None
            traj_steps = 0
            traj_id = ""
            waiting_steps: list[dict[str, Any]] = []
            running_bg = 0
            try:
                traj = await ag_client.get_trajectory(conversation_id)
                inspected = AntigravityClient.inspect_trajectory_state(traj)
                traj_status = inspected["status"]
                traj_steps = inspected["num_total_steps"]
                traj_id = inspected["trajectory_id"]
                waiting_steps = inspected["waiting_steps"]
                running_bg = inspected["running_background_count"]
            except Exception:
                traj_status = None

            title = title_hint or conversation_id[:8]
            if traj_status is not None:
                await _resolve_cleared_waiting_steps(
                    bot, conversation_id, {w["step_index"] for w in waiting_steps}
                )
                for w in waiting_steps:
                    await _notify_waiting_step(bot, chat_id, title, conversation_id, traj_id, w)
                is_idle = (
                    traj_status == "CASCADE_RUN_STATUS_IDLE"
                    and running_bg == 0
                    and not waiting_steps
                )
            else:
                try:
                    conv = await ag_client.get_conversation(conversation_id)
                except Exception as exc:
                    logger.warning("get_conversation error: %s", exc)
                    continue
                st = conv.get("state") or {}
                run_state = st.get("runState", "")
                is_idle = run_state == "RUN_STATE_IDLE"

            tstate = AntigravityClient.read_transcript_state(conversation_id)
            tools = tstate["tool_calls"]
            cur_steps = max(tstate["steps"], traj_steps)

            if not is_idle or cur_steps > base_steps:
                saw_activity = True
                if waiting_for_subagent and not is_idle:
                    waiting_for_subagent = False
                    subagent_wait_polls = 0

            if not is_idle:
                turn_tools = tools[initial_tool_count:]
                if draft_ok:
                    if waiting_steps:
                        think_line, body = (
                            "Waiting for your approval...",
                            f"{len(waiting_steps)} step(s) paused — check alert above.",
                        )
                    else:
                        think_line, body = summarize_live_tools(turn_tools)
                    sig = f"{think_line}|{body}"
                    if sig != last_draft_sig or step % 6 == 0:
                        ok = await send_rich_draft(
                            BOT_TOKEN,
                            chat_id,
                            draft_id,
                            build_thinking_blocks(think_line, heading=title if turn_tools else None, body=body or None),
                            can_stop=True,
                        )
                        if ok:
                            last_draft_sig = sig
                        else:
                            draft_ok = False
                elif progress_msg is not None and len(tools) > seen_tools:
                    recent = tools[-5:]
                    tool_lines = "\n".join(f"• {t['name']}" for t in recent)
                    status_text = f"⚙️ {title}\nSteps/tools ({len(tools)}):\n{tool_lines}"
                    seen_tools = len(tools)
                    if status_text != last_status_text:
                        try:
                            await progress_msg.edit_text(status_text[:4000])
                            last_status_text = status_text
                        except Exception:
                            pass

            # Keep waiting after an interim subagent launch reply so we catch the wakeup result!
            if is_idle and waiting_for_subagent and not saw_activity:
                subagent_wait_polls += 1
                if draft_ok and subagent_wait_polls % 5 == 0:
                    await send_rich_draft(
                        BOT_TOKEN,
                        chat_id,
                        draft_id,
                        build_thinking_blocks("Waiting for subagent to finish...", heading=title),
                        can_stop=True,
                    )
                if subagent_wait_polls < 120:  # up to ~4 minutes for slow subagents/image gen
                    continue
                return

            # When continuing in-place, give Antigravity a brief window to flip from IDLE -> RUNNING
            if is_idle and wait_for_new_turn and not saw_activity and step < 12:
                continue

            if is_idle:
                final_text = tstate["last_response"]
                turn_tools = tools[initial_tool_count:]
                if final_text and (final_text != prev_response or (saw_activity and cur_steps > base_steps)):
                    launched_subagent = any(t.get("name") == "invoke_subagent" for t in turn_tools)
                    if progress_msg is not None and not launched_subagent:
                        try:
                            await progress_msg.edit_text(f"✅ {title} — Done (0 running tasks)")
                        except Exception:
                            pass
                    out_text = final_text
                    if use_rich and turn_tools:
                        out_text += format_activity_details_markdown(turn_tools)
                    if not launched_subagent:
                        out_text += "\n\n✅ *Done (0 running tasks)*"
                    await send_long_message(bot, chat_id, out_text, use_rich=use_rich)

                    # Auto-send any [SEND_FILE: path] directives
                    cfg = load_config()
                    if cfg["permissions"].get("allow_files"):
                        for match in SEND_FILE_PATTERN.findall(final_text):
                            try:
                                await send_file_to_chat(bot, chat_id, match.strip())
                            except Exception as f_exc:
                                await bot.send_message(
                                    chat_id=chat_id,
                                    text=f"⚠️ Failed to send file `{match.strip()}`: {f_exc}",
                                )

                    if launched_subagent:
                        # Reset turn tracking and stay alive for the subagent's wakeup response!
                        prev_response = final_text
                        base_steps = cur_steps
                        initial_tool_count = len(tools)
                        seen_tools = initial_tool_count
                        saw_activity = False
                        waiting_for_subagent = True
                        subagent_wait_polls = 0
                        draft_id = (draft_id + 1) & 0x7FFFFFFF
                        if use_rich:
                            draft_ok = await send_rich_draft(
                                BOT_TOKEN,
                                chat_id,
                                draft_id,
                                build_thinking_blocks("Waiting for subagent to finish...", heading=title),
                                can_stop=True,
                            )
                        continue
                else:
                    if progress_msg is not None:
                        try:
                            await progress_msg.edit_text(f"✅ {title} is idle (0 running tasks).")
                        except Exception:
                            pass
                    elif use_rich:
                        await send_rich_message(
                            BOT_TOKEN, chat_id, f"✅ **{title}** is idle (`0` running tasks)."
                        )
                return
    except asyncio.CancelledError:
        if progress_msg is not None:
            try:
                await progress_msg.edit_text(f"🛑 Stopped watching {conversation_id[:8]}.")
            except Exception:
                pass
        raise
    finally:
        watch_tasks.pop(conversation_id, None)


def start_watching(
    bot,
    chat_id: int,
    conversation_id: str,
    title_hint: str = "",
    baseline_steps: int | None = None,
    baseline_response: str | None = None,
    wait_for_new_turn: bool = False,
) -> None:
    existing = watch_tasks.get(conversation_id)
    if existing and not existing.done():
        return
    watch_tasks[conversation_id] = asyncio.create_task(
        watch_conversation(
            bot,
            chat_id,
            conversation_id,
            title_hint=title_hint,
            baseline_steps=baseline_steps,
            baseline_response=baseline_response,
            wait_for_new_turn=wait_for_new_turn,
        )
    )


# ---------------------------------------------------------------------------
# Command Handlers
# ---------------------------------------------------------------------------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    text, kb, pm = _render_home(cfg)
    for attempt in range(2):
        try:
            await _reply_menu(update.effective_message, text, kb, pm)
            return
        except (TimedOut, NetworkError) as exc:
            if attempt == 0:
                logger.warning("cmd_start transient error (%s), retrying...", exc)
                await asyncio.sleep(0.5)
            else:
                raise


def _render_perms(cfg: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup, str | None]:
    use_rich = bool(cfg.get("rich_messages", True))
    perms = cfg["permissions"]
    kb = _perms_keyboard(cfg)
    if use_rich:
        rows = [
            ["Remote Approvals", "ON" if perms.get("allow_approvals", True) else "OFF"],
            ["Shell (`/sh`)", "ON" if perms.get("allow_shell") else "OFF"],
            ["Power (`/shutdown`)", "ON" if perms.get("allow_shutdown") else "OFF"],
            ["Files (`/get` & upload)", "ON" if perms.get("allow_files") else "OFF"],
            ["Screenshot", "ON" if perms.get("allow_screenshot") else "OFF"],
        ]
        table = _md_table(["Permission", "State"], rows, aligns=["left", "center"])
        return f"### Bridge Permissions\n\n{table}\n\nTap a button below to toggle.", kb, "rich"
    return "🔐 Bridge Permissions (tap to toggle):", kb, None


async def _get_chats_cached(force_refresh: bool = False) -> list[dict[str, Any]]:
    now = asyncio.get_running_loop().time()
    if (
        not force_refresh
        and _chats_cache["items"]
        and (now - float(_chats_cache["fetched_at"])) < CHATS_CACHE_TTL
    ):
        return _chats_cache["items"]
    convs = await ag_client.list_all_conversations(max_items=100)
    _chats_cache["items"] = convs
    _chats_cache["fetched_at"] = now
    return convs


async def _render_chats_reply(
    cfg: dict[str, Any],
    page: int = 0,
    force_refresh: bool = False,
    picker_mode: str | None = None,
) -> tuple[str, InlineKeyboardMarkup, str | None]:
    use_rich = bool(cfg.get("rich_messages", True))
    convs = await _get_chats_cached(force_refresh=force_refresh)
    active_id = cfg.get("active_conversation_id")
    if not convs:
        empty_kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🆕 Start Fresh Next Message", callback_data="chat:clear")],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:home")],
            ]
        )
        return "No Antigravity conversations found.", empty_kb, None

    total = len(convs)
    total_pages = max(1, (total + CHATS_PER_PAGE - 1) // CHATS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * CHATS_PER_PAGE
    slice_convs = convs[start : start + CHATS_PER_PAGE]

    buttons: list[list[InlineKeyboardButton]] = []
    md_rows: list[list[str]] = []
    plain_lines = [f"💬 Antigravity Chats — Page {page + 1}/{total_pages} ({total} total):"]

    num_buttons: list[InlineKeyboardButton] = []
    for idx, c in enumerate(slice_convs, start=start + 1):
        cid = c["id"]
        label = _format_conv_label(c, active_id)
        ann = c.get("annotations") or {}
        st = c.get("state") or {}
        raw_title = " ".join((ann.get("title") or st.get("summary") or cid[:8]).split())
        raw_title = raw_title.replace("📱", "").strip()
        if len(raw_title) > 28:
            raw_title = raw_title[:27] + "…"
        is_running = st.get("runState") == "RUN_STATE_RUNNING"
        status_str = "RUN" if is_running else "idle"
        num_cell = f"**{idx}***" if cid == active_id else f"**{idx}**"
        md_rows.append([num_cell, f"`{cid[:8]}`", status_str, raw_title])
        plain_lines.append(f"{idx}. [{cid[:8]}] ({status_str}) {label}")
        if picker_mode in {"use", "watch"}:
            prefix = "⭐ " if (picker_mode == "use" and cid == active_id) else ""
            num_buttons.append(
                InlineKeyboardButton(f"{prefix}{idx}", callback_data=f"chat:{picker_mode}:{cid}")
            )

    if picker_mode in {"use", "watch"}:
        for i in range(0, len(num_buttons), 4):
            buttons.append(num_buttons[i : i + 4])
        buttons.append([InlineKeyboardButton("⬅️ Cancel", callback_data=f"chats:page:{page}")])
        hint = (
            "Choose a chat number to **select**:"
            if picker_mode == "use"
            else "Choose a chat number to **watch**:"
        )
    else:
        buttons.append(
            [
                InlineKeyboardButton("Select Chat", callback_data=f"chats:pick:use:{page}"),
                InlineKeyboardButton("Watch Chat", callback_data=f"chats:pick:watch:{page}"),
            ]
        )
        if total_pages > 1:
            nav_row: list[InlineKeyboardButton] = []
            if page > 0:
                nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"chats:page:{page - 1}"))
            nav_row.append(InlineKeyboardButton(f"{page + 1} / {total_pages}", callback_data="noop"))
            if page + 1 < total_pages:
                nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"chats:page:{page + 1}"))
            buttons.append(nav_row)
        buttons.append(
            [
                InlineKeyboardButton("🆕 New Chat", callback_data="chat:clear"),
                InlineKeyboardButton("🔄 Refresh", callback_data=f"chats:refresh:{page}"),
            ]
        )
        buttons.append([InlineKeyboardButton("⬅️ Back", callback_data="menu:home")])
        hint = "Use **Select Chat** or **Watch Chat** below (`*` = active)."

    if use_rich:
        table = _md_table(
            ["#", "ID", "St", "Title"],
            md_rows,
            aligns=["center", "left", "center", "left"],
        )
        text = (
            f"### Antigravity Chats · Page {page + 1}/{total_pages} ({total} total)\n\n"
            f"{table}\n\n"
            f"{hint}"
        )
        return text, InlineKeyboardMarkup(buttons), "rich"

    plain_hint = hint.replace("**", "").replace("`", "")
    plain_lines.append("")
    plain_lines.append(plain_hint)
    return "\n".join(plain_lines), InlineKeyboardMarkup(buttons), None


async def cmd_chats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    try:
        text, kb, pm = await _render_chats_reply(cfg, page=0, force_refresh=True)
        await _reply_menu(update.effective_message, text, kb, pm)
    except Exception as exc:
        await update.effective_message.reply_text(f"❌ Error listing chats: {exc}")


async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    cfg["active_conversation_id"] = None
    save_config(cfg)
    await update.effective_message.reply_text("🆕 Active chat cleared. Your next message will start a new Antigravity chat.")


async def cmd_use(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /use <conversation_id_or_prefix>")
        return
    prefix = context.args[0].strip()
    convs = await ag_client.list_conversations(page_size=30)
    matches = [c for c in convs if c.get("id", "").startswith(prefix)]
    if not matches:
        await update.effective_message.reply_text(f"No conversation found matching `{prefix}`.")
        return
    conv = matches[0]
    cid = conv["id"]
    cfg = load_config()
    cfg["active_conversation_id"] = cid
    save_config(cfg)
    title = (conv.get("annotations") or {}).get("title") or cid[:8]
    await update.effective_message.reply_text(f"⭐ Active chat set to: {title} (`{cid[:8]}`)")
    if (conv.get("state") or {}).get("runState") == "RUN_STATE_RUNNING":
        start_watching(context.bot, update.effective_chat.id, cid, title_hint=title)


async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    cid = cfg.get("active_conversation_id")
    if context.args:
        prefix = context.args[0].strip()
        convs = await ag_client.list_conversations(page_size=30)
        matches = [c for c in convs if c.get("id", "").startswith(prefix)]
        if matches:
            cid = matches[0]["id"]
    if not cid:
        await update.effective_message.reply_text("No active chat to watch. Use /chats to pick one.")
        return
    start_watching(context.bot, update.effective_chat.id, cid)


async def cmd_stopwatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    count = 0
    for task in list(watch_tasks.values()):
        if not task.done():
            task.cancel()
            count += 1
    await update.effective_message.reply_text(f"🛑 Cancelled {count} active watcher(s).")


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    if not context.args:
        text, kb, pm = await _render_usage(cfg, force_refresh=False)
        await _reply_menu(update.effective_message, text, kb, pm)
        return
    choice = context.args[0].strip().lower()
    if choice == "refresh":
        text, kb, pm = await _render_usage(cfg, force_refresh=True)
        await _reply_menu(update.effective_message, text, kb, pm)
        return
    catalog = await ag_client.get_available_models(force=False)
    current_model = cfg.get("default_model", catalog.get("default_model_id", "gemini-helium-medium"))
    model_id = _resolve_model_choice(choice, current_model, catalog)
    if not model_id:
        await update.effective_message.reply_text(
            "Unknown or unavailable model. Use /model to browse live models, "
            "/model refresh to update, or /model low|medium|high|xhigh."
        )
        return
    cfg["default_model"] = model_id
    save_config(cfg)
    await update.effective_message.reply_text(f"✅ Default model set to `{model_id}`.")


async def _render_status(cfg: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup, str | None]:
    use_rich = bool(cfg.get("rich_messages", True))
    pc_info = await get_pc_status()
    try:
        ep = await ag_client.discover(auto_launch=False)
        ag_str = f"Connected ({ep.address}, v{ep.version or '?'})"
        ag_short = f"Online v{ep.version or '?'}"
    except Exception as exc:
        ag_str = f"Disconnected ({exc})"
        ag_short = "Offline"
    active = cfg.get("active_conversation_id")
    model = str(cfg.get("default_model", "gemini-helium-medium"))
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="menu:status"),
                InlineKeyboardButton("⬅️ Back", callback_data="menu:home"),
            ]
        ]
    )

    if use_rich:
        kv, open_apps = _parse_pc_status_kv(pc_info)
        sys_rows = [
            ["CPU", kv.get("CPU", "?")],
            ["RAM", kv.get("RAM", "?")],
            ["Disk C", kv.get("Disk C", "?")],
            ["Uptime", kv.get("Uptime", "?")],
            ["Power", kv.get("Power", "?")],
            ["Bot RAM", kv.get("Bot RAM", "?")],
            ["AG RAM", kv.get("Antigravity RAM", "?")],
        ]
        sys_table = _md_table(["Metric", "Value"], sys_rows)
        apps_block = f"\n\n**Open Apps:** {open_apps}" if open_apps else ""
        host = kv.get("Host", "PC")
        text = (
            f"### PC Status · `{host}`\n\n"
            f"{sys_table}"
            f"{apps_block}\n\n"
            f"**Antigravity:** `{ag_short}` · **Chat:** `{active[:8] if active else 'None'}` · **Model:** `{model}`"
        )
        return text, kb, "rich"

    text = (
        f"🖥 PC Status:\n{pc_info}\n\n"
        f"🤖 Antigravity LS: {ag_str}\n"
        f"⭐ Active Chat: {active[:8] if active else 'None'}\n"
        f"🧠 Model: {model}"
    )
    return text, kb, None


async def _render_usage(
    cfg: dict[str, Any], force_refresh: bool = False
) -> tuple[str, InlineKeyboardMarkup, str | None]:
    use_rich = bool(cfg.get("rich_messages", True))
    active_id = cfg.get("active_conversation_id")
    stats = AntigravityClient.get_usage_summary(active_id)
    act = stats["active"]
    catalog = await ag_client.get_available_models(force=force_refresh)
    current_model = cfg.get("default_model", catalog.get("default_model_id", "gemini-helium-medium"))
    source = catalog.get("source", "live")
    source_note = {"live": "live", "cache": "cached", "fallback": "offline fallback"}.get(source, source)
    available_count = len([m for m in catalog.get("models", []) if not m.get("disabled")])

    rows: list[list[InlineKeyboardButton]] = []
    enabled_families = [f for f in (catalog.get("families") or []) if not f.get("disabled")]
    model_table_rows: list[list[str]] = []

    if enabled_families:
        for fam in enabled_families:
            badge = " ✨" if fam.get("tag") == "New" else ""
            q = fam.get("quota_remaining")
            q_str = f" · {round(float(q) * 100)}% left" if isinstance(q, (int, float)) else ""
            q_cell = f"{round(float(q) * 100)}%" if isinstance(q, (int, float)) else "n/a"
            is_active_fam = any(l["id"] == current_model for l in fam.get("levels") or [])
            mark = "*" if is_active_fam else " "
            fam_name = fam["display_name"].replace("Gemini ", "G-")
            model_table_rows.append([f"{fam_name[:14]}{mark}", q_cell, "New" if fam.get("tag") == "New" else "OK"])
            rows.append(
                [InlineKeyboardButton(f"{fam['display_name']}{badge}{q_str}", callback_data="noop")]
            )
            level_row: list[InlineKeyboardButton] = []
            for lvl in fam.get("levels") or []:
                if lvl.get("disabled"):
                    continue
                short = LEVEL_SHORT_LABELS.get(lvl.get("suffix", ""), lvl.get("display_name", "?"))
                prefix = "✅ " if current_model == lvl["id"] else ""
                level_row.append(
                    InlineKeyboardButton(f"{prefix}{short}", callback_data=f"model:{lvl['id']}")
                )
            if level_row:
                rows.append(level_row)

    enabled_extras = [m for m in (catalog.get("extras") or []) if not m.get("disabled")]
    if enabled_extras:
        for m in enabled_extras:
            q = m.get("quota_remaining")
            q_cell = f"{round(float(q) * 100)}%" if isinstance(q, (int, float)) else "n/a"
            mark = "*" if current_model == m["id"] else " "
            model_table_rows.append([f"{m['label'][:14]}{mark}", q_cell, "OK"])
        for i in range(0, len(enabled_extras), 2):
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{'✅ ' if current_model == m['id'] else ''}{m['label']}",
                        callback_data=f"model:{m['id']}",
                    )
                    for m in enabled_extras[i : i + 2]
                ]
            )

    locked = [m["label"] for m in (catalog.get("models") or []) if m.get("disabled")]

    rows.append(
        [
            InlineKeyboardButton(
                f"{'✅ ' if current_model == t else ''}{t}",
                callback_data=f"model:{t}",
            )
            for t in TIER_ALIASES
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🔄 Refresh Models", callback_data="models:refresh"),
            InlineKeyboardButton("⬅️ Back", callback_data="menu:home"),
        ]
    )

    if use_rich:
        tok_rows = [
            [
                "**Today**",
                _fmt_tok(stats["today_input"]),
                _fmt_tok(stats["today_cached"]),
                _fmt_tok(stats["today_output"]),
            ]
        ]
        if active_id:
            tok_rows.append(
                [
                    f"`{active_id[:8]}`",
                    _fmt_tok(act["input"]),
                    _fmt_tok(act["cached"]),
                    _fmt_tok(act["output"]),
                ]
            )
        tok_table = _md_table(
            ["Scope", "In", "Cache", "Out"],
            tok_rows,
            aligns=["left", "right", "right", "right"],
        )
        parts = [
            "### Antigravity Models & Usage",
            f"Default: `{current_model}` · Catalog: `{source_note}` ({available_count} avail) · Today: `{stats['today_chats']}` chats",
            f"\n**Token Usage**\n\n{tok_table}",
        ]
        if model_table_rows:
            m_table = _md_table(
                ["Model", "Quota", "Tag"],
                model_table_rows,
                aligns=["left", "center", "center"],
            )
            parts.append(f"\n**Available Models** (`*` = active)\n\n{m_table}")
        if locked:
            parts.append(f"\n*Plan-locked:* {', '.join(locked)}")
        return "\n".join(parts), InlineKeyboardMarkup(rows), "rich"

    text = (
        "📊 Antigravity Models & Usage\n\n"
        f"Default Model: {current_model}\n"
        f"Catalog: {source_note} ({available_count} available)\n"
        f"Today's Chats: {stats['today_chats']}\n"
        f"Today's Tokens: {stats['today_input']:,} in / {stats['today_cached']:,} cached / {stats['today_output']:,} out\n"
    )
    if active_id:
        text += (
            f"\nActive Chat ({active_id[:8]} — {act['model']}):\n"
            f"Tokens: {act['input']:,} in / {act['cached']:,} cached / {act['output']:,} out\n"
        )
    if locked:
        text += f"\nPlan-locked: {', '.join(locked)}"
    return text, InlineKeyboardMarkup(rows), None


async def _render_volume(
    state: tuple[int, bool] | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, InlineKeyboardMarkup, str | None]:
    use_rich = bool((cfg if cfg is not None else load_config()).get("rich_messages", True))
    level, muted = state if state is not None else await get_volume_state()
    filled = round(level / 10)
    bar = "█" * filled + "░" * (10 - filled)
    icon = "🔇" if muted or level == 0 else ("🔉" if level < 50 else "🔊")
    status = "Muted" if muted else "Active"
    mute_label = "🔊 Unmute" if muted else "🔇 Mute"
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔉 -10%", callback_data="vol:down:10"),
                InlineKeyboardButton("🔉 -5%", callback_data="vol:down:5"),
                InlineKeyboardButton("🔊 +5%", callback_data="vol:up:5"),
                InlineKeyboardButton("🔊 +10%", callback_data="vol:up:10"),
            ],
            [
                InlineKeyboardButton("10%", callback_data="vol:set:10"),
                InlineKeyboardButton("25%", callback_data="vol:set:25"),
                InlineKeyboardButton("50%", callback_data="vol:set:50"),
                InlineKeyboardButton("75%", callback_data="vol:set:75"),
                InlineKeyboardButton("100%", callback_data="vol:set:100"),
            ],
            [
                InlineKeyboardButton(mute_label, callback_data="vol:toggle:0"),
                InlineKeyboardButton("🔄 Refresh", callback_data="menu:volume"),
                InlineKeyboardButton("⬅️ Back", callback_data="menu:home"),
            ],
        ]
    )
    if use_rich:
        text = (
            f"### {icon} PC Volume Control\n\n"
            f"`{bar}` **{level}%** · `{status}`"
        )
        return text, kb, "rich"
    text = (
        f"{icon} PC Volume Control\n\n"
        f"Level: {bar} {level}% ({status})"
    )
    return text, kb, None


async def cmd_volume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    args = [a.strip().lower().rstrip("%") for a in context.args if a.strip()]
    if not args:
        text, kb, pm = await _render_volume(cfg=cfg)
        await _reply_menu(update.effective_message, text, kb, pm)
        return
    arg = args[0]
    try:
        if arg in {"up", "increase", "+"}:
            state = await control_volume("up", 10)
        elif arg in {"down", "decrease", "-"}:
            state = await control_volume("down", 10)
        elif arg in {"mute", "off"}:
            state = await control_volume("mute")
        elif arg in {"unmute", "on"}:
            state = await control_volume("unmute")
        elif arg == "toggle":
            state = await control_volume("toggle")
        elif arg.startswith("+") and arg[1:].isdigit():
            state = await control_volume("up", int(arg[1:]))
        elif arg.startswith("-") and arg[1:].isdigit():
            state = await control_volume("down", int(arg[1:]))
        elif arg.isdigit():
            state = await control_volume("set", int(arg))
        else:
            await update.effective_message.reply_text(
                "Usage: /vol [0-100 | +10 | -10 | up | down | mute | unmute]"
            )
            return
        text, kb, pm = await _render_volume(state, cfg=cfg)
        await _reply_menu(update.effective_message, text, kb, pm)
    except Exception as exc:
        await update.effective_message.reply_text(f"❌ Volume error: {exc}")


def _render_workflows(cfg: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup, str | None]:
    use_rich = bool(cfg.get("rich_messages", True))
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(AG_WORKFLOWS), 2):
        rows.append(
            [
                InlineKeyboardButton(label, callback_data=f"wf:pick:{key}")
                for key, _, label in AG_WORKFLOWS[i : i + 2]
            ]
        )
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="menu:home")])
    kb = InlineKeyboardMarkup(rows)
    if use_rich:
        text = (
            "### 🧩 Antigravity Workflows\n\n"
            "Tap a workflow to attach it to your next prompt, or type any `/command` directly (e.g. `/plan`, `/grill_me`, `/brainstorm`)."
        )
        return text, kb, "rich"
    text = (
        "🧩 Antigravity Workflows\n\n"
        "Tap a workflow to attach it to your next prompt, or type any /command directly (e.g. /plan, /grill_me)."
    )
    return text, kb, None


async def cmd_workflows(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    text, kb, pm = _render_workflows(cfg)
    await _reply_menu(update.effective_message, text, kb, pm)


async def _forward_slash_to_antigravity(
    update: Update, context: ContextTypes.DEFAULT_TYPE, raw_text: str
) -> None:
    parts = raw_text.split(None, 1)
    cmd_token = parts[0].lstrip("/").split("@", 1)[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    ag_cmd = AG_WORKFLOW_ALIASES.get(cmd_token, f"/{cmd_token}")
    prompt = f"{ag_cmd} {rest}".strip() if rest else ag_cmd
    await _dispatch_to_antigravity(update, context, prompt, force_new=False)


async def cmd_workflow_shortcut(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    raw_text = (update.effective_message.text or "").strip()
    if not raw_text:
        return
    await _forward_slash_to_antigravity(update, context, raw_text)


async def on_unknown_slash_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    raw_text = (update.effective_message.text or "").strip()
    if not raw_text.startswith("/"):
        return
    await _forward_slash_to_antigravity(update, context, raw_text)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    text, kb, pm = await _render_status(cfg)
    await _reply_menu(update.effective_message, text, kb, pm)


async def cmd_usage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    text, kb, pm = await _render_usage(cfg)
    await _reply_menu(update.effective_message, text, kb, pm)


async def cmd_perms(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    text, kb, pm = _render_perms(cfg)
    await _reply_menu(update.effective_message, text, kb, pm)


async def cmd_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    if not cfg["permissions"].get("allow_screenshot"):
        await update.effective_message.reply_text("🚫 Screenshot permission is OFF. Enable it in /perms.")
        return
    msg = await update.effective_message.reply_text("📸 Capturing screen...")
    try:
        img = await take_screenshot(SCREENSHOT_PATH)
        with img.open("rb") as fh:
            await context.bot.send_photo(chat_id=update.effective_chat.id, photo=fh)
        await msg.delete()
    except Exception as exc:
        await msg.edit_text(f"❌ Screenshot failed: {exc}")


async def cmd_get_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    if not cfg["permissions"].get("allow_files"):
        await update.effective_message.reply_text("🚫 File transfer permission is OFF. Enable it in /perms.")
        return
    raw_path = " ".join(context.args).strip()
    if not raw_path:
        await update.effective_message.reply_text("Usage: /get <file_or_folder_path>")
        return
    status = await update.effective_message.reply_text("📦 Preparing file...")
    try:
        await send_file_to_chat(context.bot, update.effective_chat.id, raw_path)
        await status.delete()
    except Exception as exc:
        await status.edit_text(f"❌ {exc}")


async def cmd_shell(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    if not cfg["permissions"].get("allow_shell"):
        await update.effective_message.reply_text("🚫 Shell permission is OFF. Enable it in /perms.")
        return
    command = update.effective_message.text.partition(" ")[2].strip()
    if not command:
        await update.effective_message.reply_text("Usage: /sh <powershell_command>")
        return
    status = await update.effective_message.reply_text("💻 Running...")
    code, out = await run_shell(command, timeout=60)
    await status.delete()
    await send_long_message(
        context.bot,
        update.effective_chat.id,
        f"Exit {code}:\n{out}",
    )


async def _prompt_power(update: Update, action: str) -> None:
    cfg = load_config()
    if not cfg["permissions"].get("allow_shutdown"):
        await update.effective_message.reply_text("🚫 Power control permission is OFF. Enable it in /perms.")
        return
    if action in {"lock", "sleep"}:
        res = await power_action(action)
        await update.effective_message.reply_text(f"⚡ {res}")
        return
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"✅ Yes, {action.upper()} now", callback_data=f"power:confirm:{action}"),
                InlineKeyboardButton("❌ Cancel", callback_data="power:cancel"),
            ]
        ]
    )
    await update.effective_message.reply_text(
        f"⚠️ Confirm PC {action.upper()}? This will execute immediately.",
        reply_markup=kb,
    )


async def cmd_shutdown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_authorized(update):
        await _prompt_power(update, "shutdown")


async def cmd_restart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_authorized(update):
        await _prompt_power(update, "restart")


async def cmd_lock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_authorized(update):
        await _prompt_power(update, "lock")


async def cmd_sleep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_authorized(update):
        await _prompt_power(update, "sleep")


async def _render_update(cfg: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    info = await asyncio.to_thread(check_for_updates)
    auto_on = cfg.get("auto_update", True)
    auto_label = "✅ Auto-Update: ON" if auto_on else "❌ Auto-Update: OFF"

    lines = [
        "🔄 <b>Companion Update Status</b>",
        f"Branch: <code>{html.escape(info['branch'])}</code>",
        f"Installed: <code>{html.escape(info['short_sha'])}</code> — {html.escape(info.get('subject') or 'n/a')}",
    ]
    rows: list[list[InlineKeyboardButton]] = []

    if info.get("error"):
        lines.append(f"\n⚠️ Check failed: <code>{html.escape(info['error'])}</code>")
    elif info.get("has_update"):
        lines.append(
            f"\n🆕 <b>Update available</b> ({info['behind_count']} new commit(s), "
            f"latest <code>{html.escape(info['remote_sha'])}</code>)"
        )
        lines.append(f"<b>Headline:</b> {html.escape(info['headline'])}")
        if len(info.get("commits") or []) > 1:
            lines.append("\nChanges:")
            for c in info["commits"][:5]:
                lines.append(f"• {html.escape(c)}")
        if info.get("dirty"):
            lines.append("\n⚠️ Working tree has local tracked changes — commit/stash before updating.")
        else:
            rows.append([InlineKeyboardButton("⬆️ Update & Restart Now", callback_data="update:apply")])
    else:
        lines.append("\n✅ You are running the latest version.")

    rows.append([InlineKeyboardButton(auto_label, callback_data="perm:auto_update")])
    rows.append(
        [
            InlineKeyboardButton("🔍 Check Again", callback_data="menu:update"),
            InlineKeyboardButton("⬅️ Back", callback_data="menu:home"),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    text, kb, pm = _render_settings(cfg)
    await _reply_menu(update.effective_message, text, kb, pm)


async def cmd_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    text, kb = await _render_update(cfg)
    await update.effective_message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def _dispatch_to_antigravity(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_text: str,
    force_new: bool = False,
    title_override: str | None = None,
) -> None:
    cfg = load_config()
    active_id = None if force_new else cfg.get("active_conversation_id")
    project_id = cfg.get("project_id")
    keep_title: str | None = title_override
    selected_model = cfg.get("default_model", "gemini-helium-medium")

    launch_notice = None
    if ag_client._endpoint is None:
        try:
            await ag_client.discover(auto_launch=False)
        except Exception:
            launch_notice = await update.effective_message.reply_text(
                "🚀 Antigravity is closed — starting it in the background..."
            )
            try:
                await ag_client.discover(auto_launch=True)
            except Exception as exc:
                if launch_notice:
                    try:
                        await launch_notice.edit_text(f"❌ Could not start Antigravity: {exc}")
                    except Exception:
                        pass
                return

    if cfg.get("rich_messages", True):
        tg_tag = "[Telegram | Rich]"
    else:
        tg_tag = "[Telegram | Compact]"
    send_file_hint = " (Reply with [SEND_FILE: C:\\path\\file] to send files back.)"

    # Fast in-place continuation via SendUserCascadeMessage (no new chat created!)
    if active_id:
        title_hint = active_id[:8]
        try:
            prev_conv = await ag_client.get_conversation(active_id)
            prev_ann = prev_conv.get("annotations") or {}
            prev_st = prev_conv.get("state") or {}
            title_hint = prev_ann.get("title") or prev_st.get("summary") or active_id[:8]
        except Exception:
            pass

        baseline = AntigravityClient.read_transcript_state(active_id)
        try:
            _, traj_steps = await ag_client.get_trajectory_status(active_id)
            base_steps = max(baseline["steps"], traj_steps)
        except Exception:
            base_steps = baseline["steps"]

        followup_text = f"{tg_tag}{send_file_hint}\n{user_text}"
        try:
            await ag_client.send_message(active_id, followup_text, model=selected_model)
            if launch_notice:
                try:
                    await launch_notice.delete()
                except Exception:
                    pass
            if cfg.get("auto_watch", True):
                start_watching(
                    context.bot,
                    update.effective_chat.id,
                    active_id,
                    title_hint=title_hint,
                    baseline_steps=base_steps,
                    baseline_response=baseline["last_response"],
                    wait_for_new_turn=True,
                )
            else:
                await update.effective_message.reply_text(
                    f"📨 Sent to chat `{active_id[:8]}`. Use /watch to follow it."
                )
            return
        except Exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code == 404:
                logger.info("Active chat %s not found, creating a fresh chat instead", active_id)
                active_id = None
            else:
                if launch_notice:
                    try:
                        await launch_notice.delete()
                    except Exception:
                        pass
                await update.effective_message.reply_text(f"❌ Could not reach Antigravity: {exc}")
                return

    if not keep_title:
        clean_preview = " ".join(user_text.split())[:42]
        keep_title = f"📱 {clean_preview}" if clean_preview else "📱 Telegram Chat"
    prompt_to_send = f"{tg_tag}{send_file_hint}\n{user_text}"

    try:
        conv = await ag_client.create_conversation(
            prompt_text=prompt_to_send,
            title=keep_title,
            model=selected_model,
            tags=["telegram"],
            project_id=project_id,
        )
    except Exception as exc:
        if launch_notice:
            try:
                await launch_notice.delete()
            except Exception:
                pass
        await update.effective_message.reply_text(f"❌ Could not reach Antigravity: {exc}")
        return

    if launch_notice:
        try:
            await launch_notice.delete()
        except Exception:
            pass

    new_id = conv.get("id")
    if new_id:
        cfg["active_conversation_id"] = new_id
        save_config(cfg)
        if cfg.get("auto_watch", True):
            start_watching(
                context.bot,
                update.effective_chat.id,
                new_id,
                title_hint=keep_title or user_text[:40],
            )
        else:
            await update.effective_message.reply_text(f"🚀 Started chat `{new_id[:8]}`. Use /watch to follow it.")


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    prompt = update.effective_message.text.partition(" ")[2].strip()
    if not prompt:
        await cmd_clear(update, context)
        return
    await _dispatch_to_antigravity(update, context, prompt, force_new=True)


async def cmd_setproject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    arg = (context.args[0].strip() if context.args else "").lower()
    if arg == "clear":
        cfg["project_id"] = None
        save_config(cfg)
        await update.effective_message.reply_text("✅ Default project cleared (using outside-of-project).")
        return
    if arg:
        cfg["project_id"] = context.args[0].strip()
        save_config(cfg)
        await update.effective_message.reply_text(f"✅ Default project set to `{cfg['project_id']}`.")
        return

    active_id = cfg.get("active_conversation_id")
    if not active_id:
        await update.effective_message.reply_text(
            "Select a chat in your target project first (/chats), then run /setproject (or /setproject clear)."
        )
        return
    try:
        conv = await ag_client.get_conversation(active_id)
        pid = (conv.get("metadata") or {}).get("projectId")
        if not pid or pid == "outside-of-project":
            await update.effective_message.reply_text("Active chat is not inside a named Antigravity project.")
            return
        cfg["project_id"] = pid
        save_config(cfg)
        await update.effective_message.reply_text(f"✅ Bound Telegram chats to project `{pid}`.")
    except Exception as exc:
        await update.effective_message.reply_text(f"❌ Error reading active chat: {exc}")


# ---------------------------------------------------------------------------
# Callback & Message Handlers
# ---------------------------------------------------------------------------


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    cfg = load_config()

    if data == "menu:home":
        text, kb, pm = _render_home(cfg)
        await _edit_menu(query, text, kb, pm)
    elif data == "menu:chats":
        text, kb, pm = await _render_chats_reply(cfg, page=0, force_refresh=True)
        await _edit_menu(query, text, kb, pm)
    elif data.startswith("chats:page:"):
        try:
            page = int(data.split(":", 2)[2])
        except ValueError:
            page = 0
        text, kb, pm = await _render_chats_reply(cfg, page=page, force_refresh=False)
        await _edit_menu(query, text, kb, pm)
    elif data.startswith("chats:refresh:"):
        try:
            page = int(data.split(":", 2)[2])
        except ValueError:
            page = 0
        text, kb, pm = await _render_chats_reply(cfg, page=page, force_refresh=True)
        await _edit_menu(query, text, kb, pm)
    elif data.startswith("chats:pick:"):
        parts = data.split(":")
        picker_mode = parts[2] if len(parts) > 2 else "use"
        try:
            page = int(parts[3]) if len(parts) > 3 else 0
        except ValueError:
            page = 0
        text, kb, pm = await _render_chats_reply(
            cfg, page=page, force_refresh=False, picker_mode=picker_mode
        )
        await _edit_menu(query, text, kb, pm)
    elif data == "menu:status":
        text, kb, pm = await _render_status(cfg)
        await _edit_menu(query, text, kb, pm)
    elif data == "menu:usage":
        text, kb, pm = await _render_usage(cfg)
        await _edit_menu(query, text, kb, pm)
    elif data == "menu:update":
        text, kb = await _render_update(cfg)
        try:
            await query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except BadRequest:
            pass
    elif data == "update:apply":
        await query.edit_message_text("⏳ Pulling latest update from GitHub...")
        res = await asyncio.to_thread(apply_update, "origin", "main", False)
        if res.get("updated"):
            headline = html.escape(res.get("headline") or "Latest changes")
            await query.edit_message_text(
                f"✅ <b>Updated &amp; restarting...</b>\n"
                f"Version: <code>{html.escape(res.get('new_sha', '?'))}</code>\n"
                f"Headline: {headline}",
                parse_mode=ParseMode.HTML,
            )
            await asyncio.sleep(1.0)
            restart_bot_process(PID_PATH)
        else:
            await query.edit_message_text(
                f"ℹ️ {html.escape(res.get('message') or 'No update applied.')}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="menu:update")]]),
            )
    elif data == "menu:volume":
        text, kb, pm = await _render_volume(cfg=cfg)
        await _edit_menu(query, text, kb, pm)
    elif data.startswith("vol:"):
        _, act, raw_val = data.split(":", 2)
        state = await control_volume(act, int(raw_val))
        text, kb, pm = await _render_volume(state, cfg=cfg)
        await _edit_menu(query, text, kb, pm)
    elif data == "noop":
        return
    elif data == "models:refresh":
        text, kb, pm = await _render_usage(cfg, force_refresh=True)
        await _edit_menu(query, text, kb, pm)
    elif data.startswith("model:"):
        choice = data.split(":", 1)[1]
        catalog = await ag_client.get_available_models(force=False)
        current_model = cfg.get("default_model", catalog.get("default_model_id", "gemini-helium-medium"))
        model_id = _resolve_model_choice(choice, current_model, catalog)
        if model_id:
            cfg["default_model"] = model_id
            save_config(cfg)
        text, kb, pm = await _render_usage(cfg, force_refresh=False)
        await _edit_menu(query, text, kb, pm)
    elif data == "menu:screenshot":
        if not cfg["permissions"].get("allow_screenshot"):
            await query.message.reply_text("🚫 Screenshot permission is OFF.")
            return
        img = await take_screenshot(SCREENSHOT_PATH)
        with img.open("rb") as fh:
            await context.bot.send_photo(chat_id=query.message.chat_id, photo=fh)
    elif data == "menu:settings":
        text, kb, pm = _render_settings(cfg)
        await _edit_menu(query, text, kb, pm)
    elif data == "menu:workflows":
        text, kb, pm = _render_workflows(cfg)
        await _edit_menu(query, text, kb, pm)
    elif data.startswith("wf:pick:"):
        key = data.split(":", 2)[2]
        ag_cmd = AG_WORKFLOW_ALIASES.get(key, f"/{key}")
        pending_workflow[query.message.chat_id] = ag_cmd
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"🚀 Send {ag_cmd} now", callback_data="wf:run"),
                    InlineKeyboardButton("❌ Cancel", callback_data="wf:cancel"),
                ]
            ]
        )
        await query.edit_message_text(
            f"🧩 Selected `{ag_cmd}`.\nSend your prompt now, or tap **Send {ag_cmd} now** to run it on its own.",
            reply_markup=kb,
        )
    elif data == "wf:run":
        ag_cmd = pending_workflow.pop(query.message.chat_id, None)
        if not ag_cmd:
            await query.edit_message_text("ℹ️ No workflow selected.")
            return
        await query.edit_message_text(f"🚀 Running `{ag_cmd}`...")
        await _dispatch_to_antigravity(update, context, ag_cmd, force_new=False)
    elif data == "wf:cancel":
        pending_workflow.pop(query.message.chat_id, None)
        text, kb, pm = _render_workflows(cfg)
        await _edit_menu(query, text, kb, pm)
    elif data == "menu:perms":
        text, kb, pm = _render_perms(cfg)
        await _edit_menu(query, text, kb, pm)
    elif data == "menu:new":
        cfg["active_conversation_id"] = None
        save_config(cfg)
        await query.edit_message_text(
            "🆕 Active chat cleared. Send your next message or voice note to start a fresh Antigravity chat!",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="menu:home")]]),
        )
    elif data == "menu:power":
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔒 Lock", callback_data="power:quick:lock"),
                    InlineKeyboardButton("😴 Sleep", callback_data="power:quick:sleep"),
                ],
                [
                    InlineKeyboardButton("🔄 Restart", callback_data="power:ask:restart"),
                    InlineKeyboardButton("⏻ Shutdown", callback_data="power:ask:shutdown"),
                ],
                [InlineKeyboardButton("⬅️ Back", callback_data="menu:home")],
            ]
        )
        await query.edit_message_text("⚡ PC Power Controls:", reply_markup=kb)
    elif data.startswith("power:quick:"):
        action = data.split(":", 2)[2]
        if not cfg["permissions"].get("allow_shutdown"):
            await query.message.reply_text("🚫 Power permission is OFF.")
            return
        res = await power_action(action)
        await query.message.reply_text(f"⚡ {res}")
    elif data.startswith("power:ask:"):
        action = data.split(":", 2)[2]
        if not cfg["permissions"].get("allow_shutdown"):
            await query.message.reply_text("🚫 Power permission is OFF.")
            return
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(f"✅ Yes, {action.upper()} now", callback_data=f"power:confirm:{action}"),
                    InlineKeyboardButton("❌ Cancel", callback_data="power:cancel"),
                ]
            ]
        )
        await query.message.reply_text(f"⚠️ Confirm PC {action.upper()}?", reply_markup=kb)
    elif data.startswith("perm:"):
        key = data.split(":", 1)[1]
        if key in {"auto_watch", "watch_all_chats", "auto_update", "rich_messages"}:
            cfg[key] = not cfg.get(key, True)
            save_config(cfg)
            text, kb, pm = _render_settings(cfg)
            await _edit_menu(query, text, kb, pm)
        elif key in cfg["permissions"]:
            cfg["permissions"][key] = not cfg["permissions"][key]
            save_config(cfg)
            text, kb, pm = _render_perms(cfg)
            await _edit_menu(query, text, kb, pm)
    elif data.startswith("appr:"):
        if not cfg["permissions"].get("allow_approvals", True):
            await query.message.reply_text("🚫 Remote approvals are OFF. Enable in /perms.")
            return
        parts = data.split(":")
        token = parts[1] if len(parts) > 1 else ""
        choice = parts[2] if len(parts) > 2 else ""
        entry = pending_interactions.get(token)
        if not entry or entry.get("handled"):
            try:
                await query.edit_message_text("ℹ️ This approval request was already handled.")
            except Exception:
                pass
            return
        approve = choice in {"yes", "opt"}
        opt_idx = int(parts[3]) if choice == "opt" and len(parts) > 3 and parts[3].isdigit() else None
        payload = AntigravityClient.build_interaction_payload(
            entry["kind"], entry["spec"], approve=approve, option_index=opt_idx
        )
        if not payload:
            await query.message.reply_text(
                f"ℹ️ Prompt type `{entry['kind']}` can't be submitted from Telegram — please handle on PC."
            )
            return
        try:
            await ag_client.submit_user_interaction(
                entry["conversation_id"],
                entry["trajectory_id"],
                entry["step_index"],
                payload,
            )
            entry["handled"] = True
            notified_waiting_steps.pop((entry["conversation_id"], entry["step_index"]), None)
            verdict = "✅ Approved from Telegram" if approve else "❌ Rejected from Telegram"
            if choice == "opt" and opt_idx is not None:
                qs = (entry["spec"].get("questions") or [{}])
                opts = (qs[0].get("options") or []) if qs else []
                picked = opts[opt_idx] if opt_idx < len(opts) else ""
                picked_lbl = picked.get("text") if isinstance(picked, dict) else str(picked)
                verdict = f"✅ Answered from Telegram: {picked_lbl}"
            await query.edit_message_text(verdict)
        except Exception as exc:
            await query.message.reply_text(f"❌ Failed to send approval: {exc}")
    elif data == "chat:clear":
        cfg["active_conversation_id"] = None
        save_config(cfg)
        await query.message.reply_text("🆕 Active chat cleared. Next message starts a fresh chat.")
    elif data.startswith("chat:use:"):
        cid = data.split(":", 2)[2]
        cfg["active_conversation_id"] = cid
        save_config(cfg)
        await query.message.reply_text(f"⭐ Switched active chat to `{cid[:8]}`.")
    elif data.startswith("chat:watch:"):
        cid = data.split(":", 2)[2]
        start_watching(context.bot, query.message.chat_id, cid)
    elif data == "power:cancel":
        await query.message.edit_text("❎ Power action cancelled.")
    elif data.startswith("power:confirm:"):
        action = data.split(":", 2)[2]
        if not cfg["permissions"].get("allow_shutdown"):
            await query.message.edit_text("🚫 Power permission is OFF.")
            return
        res = await power_action(action)
        await query.message.edit_text(f"⚡ {res}")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    text = (update.effective_message.text or "").strip()
    if not text:
        return

    lower = text.lower()
    if lower in {"shutdown pc", "shut down pc", "shut down my pc", "shutdown my pc"}:
        await _prompt_power(update, "shutdown")
        return
    if lower in {"restart pc", "restart my pc", "reboot pc"}:
        await _prompt_power(update, "restart")
        return
    if lower in {"lock pc", "lock my pc"}:
        await _prompt_power(update, "lock")
        return
    if lower in {"take a screenshot", "screenshot"}:
        await cmd_screenshot(update, context)
        return

    # Instant native volume shortcuts (zero AI delay)
    if lower in {"volume", "vol", "voice", "check volume", "pc volume"}:
        text_v, kb_v, pm_v = await _render_volume()
        await _reply_menu(update.effective_message, text_v, kb_v, pm_v)
        return
    if re.fullmatch(r"(?:please\s+)?(?:increase|turn\s+up|raise|boost)\s+(?:the\s+)?(?:volume|voice|sound)|volume\s+up|louder", lower):
        state = await control_volume("up", 10)
        text_v, kb_v, pm_v = await _render_volume(state)
        await _reply_menu(update.effective_message, text_v, kb_v, pm_v)
        return
    if re.fullmatch(r"(?:please\s+)?(?:decrease|turn\s+down|lower|reduce)\s+(?:the\s+)?(?:volume|voice|sound)|volume\s+down|quieter", lower):
        state = await control_volume("down", 10)
        text_v, kb_v, pm_v = await _render_volume(state)
        await _reply_menu(update.effective_message, text_v, kb_v, pm_v)
        return
    if lower in {"mute", "mute volume", "mute voice", "mute pc", "mute audio"}:
        state = await control_volume("mute")
        text_v, kb_v, pm_v = await _render_volume(state)
        await _reply_menu(update.effective_message, text_v, kb_v, pm_v)
        return
    if lower in {"unmute", "unmute volume", "unmute voice", "unmute pc", "unmute audio"}:
        state = await control_volume("unmute")
        text_v, kb_v, pm_v = await _render_volume(state)
        await _reply_menu(update.effective_message, text_v, kb_v, pm_v)
        return
    vol_match = re.fullmatch(r"(?:set\s+)?(?:the\s+)?(?:volume|vol|voice)\s*(?:to\s*)?([+-]?\d{1,3})\s*%?", lower)
    if vol_match:
        raw_num = vol_match.group(1)
        if raw_num.startswith("+"):
            state = await control_volume("up", int(raw_num[1:]))
        elif raw_num.startswith("-"):
            state = await control_volume("down", int(raw_num[1:]))
        else:
            state = await control_volume("set", int(raw_num))
        text_v, kb_v, pm_v = await _render_volume(state)
        await _reply_menu(update.effective_message, text_v, kb_v, pm_v)
        return

    if chat_id := update.effective_chat.id if update.effective_chat else None:
        wf_prefix = pending_workflow.pop(chat_id, None)
        if wf_prefix:
            text = f"{wf_prefix} {text}"

    await _dispatch_to_antigravity(update, context, text, force_new=False)


async def on_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update):
        return
    cfg = load_config()
    if not cfg["permissions"].get("allow_files"):
        await update.effective_message.reply_text("🚫 File transfer permission is OFF.")
        return

    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    msg = update.effective_message
    if msg.document:
        tg_file = await msg.document.get_file()
        dest = INBOX_DIR / (msg.document.file_name or f"file_{tg_file.file_unique_id}")
    elif msg.photo:
        tg_file = await msg.photo[-1].get_file()
        dest = INBOX_DIR / f"photo_{tg_file.file_unique_id}.jpg"
    elif msg.voice:
        tg_file = await msg.voice.get_file()
        dest = INBOX_DIR / f"voice_{tg_file.file_unique_id}.ogg"
    elif msg.audio:
        tg_file = await msg.audio.get_file()
        ext = Path(msg.audio.file_name or "audio.mp3").suffix or ".mp3"
        dest = INBOX_DIR / f"audio_{tg_file.file_unique_id}{ext}"
    else:
        return

    await tg_file.download_to_drive(custom_path=str(dest))
    caption = (msg.caption or "").strip()
    if msg.voice or msg.audio:
        await msg.reply_text(f"🎙️ Voice note saved. Sending to Antigravity...")
        prompt = (
            f"The user sent a voice note saved at: {dest}\n"
            "Read/listen to this audio file using read_file to understand their request, "
            "then carry it out."
        )
        if caption:
            prompt += f"\n\nAdditional caption:\n{caption}"
        await _dispatch_to_antigravity(
            update, context, prompt, force_new=False, title_override="📱 Voice Note"
        )
    elif caption:
        await msg.reply_text(f"📥 Saved to `{dest}`. Forwarding to Antigravity...")
        await _dispatch_to_antigravity(
            update,
            context,
            f"User uploaded file to: {dest}\n\nCaption/Request:\n{caption}",
            force_new=False,
        )
    else:
        await msg.reply_text(f"📥 Saved to `{dest}`")


async def _send_startup_ping(application: Application) -> None:
    host = socket.gethostname()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ver = get_current_version()
    notice = consume_update_notice()
    if notice:
        mode = "Auto-updated" if notice.get("auto") else "Updated"
        headline = html.escape(str(notice.get("headline") or ver["subject"] or "Latest changes"))
        text = (
            f"✅ <b>{mode} &amp; Bridge Online</b>\n"
            f"Version: <code>{html.escape(str(notice.get('prev_sha', '?')))}</code> → "
            f"<code>{html.escape(str(notice.get('new_sha', ver['short_sha'])))}</code>\n"
            f"Headline: {headline}\n"
            f"Host: <code>{html.escape(host)}</code> | <code>{now_str}</code>"
        )
    else:
        text = (
            f"🟢 <b>PC Started &amp; Bridge Online</b>\n"
            f"Host: <code>{html.escape(host)}</code> | <code>{html.escape(ver['short_sha'])}</code>\n"
            f"Time: <code>{now_str}</code>\n"
            f"Antigravity Telegram Bridge initialized and is running smoothly."
        )
    for attempt in range(4):
        try:
            await application.bot.send_message(
                chat_id=ALLOWED_USER_ID,
                text=text,
                parse_mode=ParseMode.HTML,
            )
            logger.info("Sent startup ping to user %s", ALLOWED_USER_ID)
            return
        except (TimedOut, NetworkError) as exc:
            if attempt < 3:
                await asyncio.sleep(3 * (attempt + 1))
            else:
                logger.warning("Failed to send startup ping after retries: %s", exc)
        except Exception as exc:
            logger.warning("Failed to send startup ping: %s", exc)
            return


async def _monitor_pc_chats(application: Application) -> None:
    """Auto-watch active Antigravity Desktop App chats when enabled in settings."""
    while True:
        await asyncio.sleep(4.0)
        try:
            cfg = load_config()
            if not cfg.get("watch_all_chats", True):
                continue
            ep = await ag_client._scan_endpoints(force=False)
            if not ep:
                continue
            convs = await ag_client.list_conversations(page_size=10, auto_launch=False)
            for conv in convs:
                cid = conv.get("id")
                if not cid:
                    continue
                st = conv.get("state") or {}
                if st.get("runState") != "RUN_STATE_RUNNING":
                    continue
                existing = watch_tasks.get(cid)
                if existing and not existing.done():
                    continue
                title = (conv.get("annotations") or {}).get("title") or st.get("summary") or cid[:8]
                tstate = AntigravityClient.read_transcript_state(cid)
                start_watching(
                    application.bot,
                    ALLOWED_USER_ID,
                    cid,
                    title_hint=str(title),
                    baseline_steps=tstate["steps"],
                    baseline_response=tstate["last_response"],
                    wait_for_new_turn=False,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("PC chat monitor tick error: %s", exc)


async def post_init(application: Application) -> None:
    global monitor_task
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("start", "Show main menu & quick buttons"),
                BotCommand("workflows", "Antigravity workflows (/plan, /grill-me...)"),
                BotCommand("plan", "Run Antigravity /plan"),
                BotCommand("grill_me", "Run Antigravity /grill-me"),
                BotCommand("brainstorm", "Run Antigravity /brainstorming"),
                BotCommand("boost", "Run Antigravity /boost"),
                BotCommand("compact", "Run Antigravity /compact"),
                BotCommand("chats", "List & switch Antigravity chats"),
                BotCommand("new", "Start a new Antigravity chat"),
                BotCommand("clear", "Clear active chat"),
                BotCommand("setproject", "Bind Telegram chats to active project"),
                BotCommand("watch", "Watch active chat progress"),
                BotCommand("stopwatch", "Stop watching chats"),
                BotCommand("model", "Switch model (flash/pro/flash_lite)"),
                BotCommand("usage", "Show local token usage & model"),
                BotCommand("status", "PC, RAM & open apps status"),
                BotCommand("vol", "Native PC volume control"),
                BotCommand("screenshot", "Capture PC screen"),
                BotCommand("get", "Send a file or zipped folder from PC"),
                BotCommand("sh", "Run a PowerShell command"),
                BotCommand("settings", "Formatting, updates & permissions"),
                BotCommand("perms", "Toggle bridge permissions"),
                BotCommand("update", "Check & install GitHub updates"),
                BotCommand("lock", "Lock PC"),
                BotCommand("sleep", "Sleep PC"),
                BotCommand("restart", "Restart PC (with confirmation)"),
                BotCommand("shutdown", "Shut down PC (with confirmation)"),
            ]
        )
    except Exception as exc:
        logger.warning("Failed to set bot commands during post_init: %s", exc)

    asyncio.create_task(_send_startup_ping(application))
    if monitor_task is None or monitor_task.done():
        monitor_task = asyncio.create_task(_monitor_pc_chats(application))


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, (TimedOut, NetworkError)):
        logger.warning("Telegram network/timeout error: %s", context.error)
        return
    logger.error("Unhandled exception while handling update:", exc_info=context.error)


def main() -> None:
    cfg = load_config()
    if cfg.get("auto_update", True) and os.environ.get("AG_SKIP_AUTOUPDATE_ONCE") != "1":
        logger.info("Checking for GitHub updates on boot...")
        upd = apply_update(auto=True)
        if upd.get("updated"):
            logger.info("Auto-updated: %s (%s). Restarting...", upd.get("message"), upd.get("headline"))
            restart_bot_process(PID_PATH)
        elif upd.get("error"):
            logger.warning("Auto-update check skipped: %s", upd.get("error"))

    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    request = HTTPXRequest(
        connection_pool_size=32,
        connect_timeout=20.0,
        read_timeout=20.0,
        write_timeout=20.0,
        pool_timeout=10.0,
    )
    get_updates_request = HTTPXRequest(
        connection_pool_size=8,
        connect_timeout=20.0,
        read_timeout=30.0,
        write_timeout=20.0,
        pool_timeout=10.0,
    )
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .get_updates_request(get_updates_request)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )
    app.add_error_handler(error_handler)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("workflows", cmd_workflows))
    app.add_handler(CommandHandler("plan", cmd_workflow_shortcut))
    app.add_handler(CommandHandler("grill_me", cmd_workflow_shortcut))
    app.add_handler(CommandHandler("grill", cmd_workflow_shortcut))
    app.add_handler(CommandHandler("brainstorm", cmd_workflow_shortcut))
    app.add_handler(CommandHandler("boost", cmd_workflow_shortcut))
    app.add_handler(CommandHandler("compact", cmd_workflow_shortcut))
    app.add_handler(CommandHandler("chats", cmd_chats))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("use", cmd_use))
    app.add_handler(CommandHandler("setproject", cmd_setproject))
    app.add_handler(CommandHandler("watch", cmd_watch))
    app.add_handler(CommandHandler("stopwatch", cmd_stopwatch))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("usage", cmd_usage))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("vol", cmd_volume))
    app.add_handler(CommandHandler("volume", cmd_volume))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("perms", cmd_perms))
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CommandHandler("screenshot", cmd_screenshot))
    app.add_handler(CommandHandler("get", cmd_get_file))
    app.add_handler(CommandHandler("sendfile", cmd_get_file))
    app.add_handler(CommandHandler("sh", cmd_shell))
    app.add_handler(CommandHandler("shutdown", cmd_shutdown))
    app.add_handler(CommandHandler("restart", cmd_restart))
    app.add_handler(CommandHandler("lock", cmd_lock))
    app.add_handler(CommandHandler("sleep", cmd_sleep))

    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(
        MessageHandler(
            filters.Document.ALL | filters.PHOTO | filters.VOICE | filters.AUDIO,
            on_file,
        )
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.COMMAND, on_unknown_slash_command))

    logger.info("Starting Antigravity Telegram Bridge for user %s...", ALLOWED_USER_ID)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
