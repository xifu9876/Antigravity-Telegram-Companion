"""Telegram Bot API 10.1+ Rich Messages and live streaming draft helpers."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from tg_format import strip_send_file_directives

logger = logging.getLogger("ag-bridge.rich")

RICH_MESSAGE_LIMIT = 30000

_SHARED_CLIENT: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None or _SHARED_CLIENT.is_closed:
        _SHARED_CLIENT = httpx.AsyncClient(
            timeout=20.0,
            limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
        )
    return _SHARED_CLIENT


def _split_rich_markdown(text: str, limit: int = RICH_MESSAGE_LIMIT) -> list[str]:
    """Split only if text exceeds Telegram's 32,768-char Rich Message limit."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n\n", 0, limit)
        if split_at < limit // 2:
            split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip("\n")
    return [c for c in chunks if c]


def _humanize_tool_name(name: str) -> str:
    cleaned = (name or "tool").strip()
    mapping = {
        "read_file": "Reading file",
        "write_file": "Writing file",
        "edit_file": "Editing file",
        "run_command": "Running command",
        "search_web": "Searching the web",
        "invoke_subagent": "Running subagent",
        "manage_task": "Checking task",
        "update_focus": "Updating progress",
        "update_steps": "Updating checklist",
    }
    return mapping.get(cleaned, f"Using {cleaned}")


def build_thinking_blocks(
    thinking_text: str,
    heading: str | None = None,
    body: str | None = None,
) -> list[dict[str, Any]]:
    """Build InputRichBlock list featuring a native thinking indicator."""
    blocks: list[dict[str, Any]] = [
        {"type": "thinking", "text": (thinking_text or "Thinking...")[:256]}
    ]
    if heading:
        blocks.append({"type": "heading", "size": 3, "text": heading[:120]})
    if body:
        blocks.append({"type": "paragraph", "text": body[:1000]})
    return blocks


def format_activity_details_markdown(tool_calls: list[dict[str, Any]], limit: int = 12) -> str:
    """Format a compact collapsible <details> block summarizing executed tools."""
    if not tool_calls:
        return ""
    names = [str(tc.get("name") or "tool") for tc in tool_calls]
    shown = names[-limit:]
    omitted = len(names) - len(shown)
    lines = []
    if omitted > 0:
        lines.append(f"• *(+{omitted} earlier step(s))*")
    for n in shown:
        lines.append(f"• `{n}`")
    inner = "\n".join(lines)
    return (
        f"\n\n<details>\n"
        f"<summary>Tools used ({len(names)})</summary>\n\n"
        f"{inner}\n"
        f"</details>"
    )


def strip_file_links_for_telegram(text: str) -> str:
    """Keep Rich Markdown clean while converting raw file:// markdown links to code."""
    return re.sub(r"\[([^\]]+)\]\(file:///[^)]+\)", r"`\1`", text)


async def send_rich_message(
    bot_token: str,
    chat_id: int,
    markdown_text: str,
) -> bool:
    """Send a Rich Markdown message via Bot API 10.1+ sendRichMessage.

    Returns True if all chunks were sent cleanly, False on error so caller can fall back.
    """
    cleaned = strip_send_file_directives(markdown_text)
    cleaned = strip_file_links_for_telegram(cleaned)
    if not cleaned:
        return True

    url = f"https://api.telegram.org/bot{bot_token}/sendRichMessage"
    client = _get_client()
    for part in _split_rich_markdown(cleaned):
        try:
            resp = await client.post(
                url,
                json={"chat_id": chat_id, "rich_message": {"markdown": part}},
            )
            data = resp.json()
            if not data.get("ok"):
                logger.warning("sendRichMessage failed: %s", data.get("description"))
                return False
        except Exception as exc:
            logger.warning("sendRichMessage error: %s", exc)
            return False
    return True


async def send_rich_draft(
    bot_token: str,
    chat_id: int,
    draft_id: int,
    blocks: list[dict[str, Any]],
    can_stop: bool = True,
) -> bool:
    """Stream an ephemeral Rich Message draft with native thinking block."""
    url = f"https://api.telegram.org/bot{bot_token}/sendRichMessageDraft"
    client = _get_client()
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "draft_id": draft_id,
        "rich_message": {"blocks": blocks},
        "can_stop": can_stop,
    }
    try:
        resp = await client.post(url, json=payload)
        data = resp.json()
        if not data.get("ok"):
            logger.warning("sendRichMessageDraft failed: %s", data.get("description"))
            return False
        return True
    except Exception as exc:
        logger.warning("sendRichMessageDraft error: %s", exc)
        return False


def summarize_live_tools(tool_calls: list[dict[str, Any]]) -> tuple[str, str]:
    """Return (thinking_line, body_summary) for the live draft stream."""
    if not tool_calls:
        return "Thinking through your request...", ""
    latest = str(tool_calls[-1].get("name") or "tool")
    thinking_line = f"{_humanize_tool_name(latest)} ({len(tool_calls)} step(s))..."
    recent = [str(tc.get("name") or "tool") for tc in tool_calls[-4:]]
    body = "Recent: " + " -> ".join(recent)
    return thinking_line, body


def _serialize_reply_markup(reply_markup: Any | None) -> dict[str, Any] | None:
    if reply_markup is None:
        return None
    if isinstance(reply_markup, dict):
        return reply_markup
    if hasattr(reply_markup, "to_dict"):
        return reply_markup.to_dict()
    return None


async def send_rich_menu(
    bot_token: str,
    chat_id: int,
    markdown_text: str,
    reply_markup: Any | None = None,
) -> bool:
    """Send a native Bot API 10.1+ Rich Markdown message with optional inline keyboard."""
    url = f"https://api.telegram.org/bot{bot_token}/sendRichMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": {"markdown": markdown_text},
    }
    rm = _serialize_reply_markup(reply_markup)
    if rm is not None:
        payload["reply_markup"] = rm
    client = _get_client()
    try:
        resp = await client.post(url, json=payload)
        data = resp.json()
        if not data.get("ok"):
            logger.warning("sendRichMenu failed: %s", data.get("description"))
            return False
        return True
    except Exception as exc:
        logger.warning("sendRichMenu error: %s", exc)
        return False


async def edit_rich_menu(
    bot_token: str,
    chat_id: int,
    message_id: int,
    markdown_text: str,
    reply_markup: Any | None = None,
) -> bool:
    """Edit an existing message into a native Bot API 10.1+ Rich Markdown message with keyboard."""
    url = f"https://api.telegram.org/bot{bot_token}/editMessageText"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "rich_message": {"markdown": markdown_text},
    }
    rm = _serialize_reply_markup(reply_markup)
    if rm is not None:
        payload["reply_markup"] = rm
    client = _get_client()
    try:
        resp = await client.post(url, json=payload)
        data = resp.json()
        if not data.get("ok"):
            desc = str(data.get("description") or "")
            if "message is not modified" in desc.lower():
                return True
            logger.warning("editRichMenu failed: %s", desc)
            return False
        return True
    except Exception as exc:
        logger.warning("editRichMenu error: %s", exc)
        return False
