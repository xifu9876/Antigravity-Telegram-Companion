"""Clean, minimal Markdown-to-Telegram-HTML formatting utilities."""

from __future__ import annotations

import html
import re

SEND_FILE_PATTERN = re.compile(r"\[SEND_FILE:\s*([^\]]+)\]", re.IGNORECASE)


def strip_send_file_directives(text: str) -> str:
    """Remove [SEND_FILE: ...] markers from user-visible Telegram text."""
    cleaned = SEND_FILE_PATTERN.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def chunk_markdown(text: str, limit: int = 3500) -> list[str]:
    """Split markdown into chunks under `limit`, keeping fenced code blocks balanced."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunk = remaining[:split_at]
        remaining = remaining[split_at:].lstrip("\n")

        # Keep fenced code blocks balanced across chunks
        if chunk.count("```") % 2 == 1:
            last_fence = chunk.rfind("```")
            lang_line = chunk[last_fence + 3 :].split("\n", 1)[0].strip()
            lang = lang_line if re.fullmatch(r"[A-Za-z0-9_+-]+", lang_line) else ""
            chunk = chunk.rstrip() + "\n```"
            remaining = f"```{lang}\n{remaining}"

        chunks.append(chunk)
    return chunks


def _format_inline(text: str) -> str:
    """Convert inline markdown (links, bold, italic, strike) to Telegram HTML."""
    placeholders: dict[str, str] = {}

    def hold(rendered: str) -> str:
        key = f"\x00INL{len(placeholders)}\x00"
        placeholders[key] = rendered
        return key

    # Inline code: `code`
    def _repl_code(m: re.Match[str]) -> str:
        return hold(f"<code>{html.escape(m.group(1), quote=False)}</code>")

    text = re.sub(r"`([^`\n]+)`", _repl_code, text)

    # Markdown links: [label](url)
    def _repl_link(m: re.Match[str]) -> str:
        label = m.group(1).strip()
        url = m.group(2).strip()
        if url.startswith(("http://", "https://")):
            safe_url = html.escape(url, quote=True)
            safe_label = html.escape(label, quote=False)
            return hold(f'<a href="{safe_url}">{safe_label}</a>')
        # Local file:// or relative links aren't clickable in Telegram -> clean inline code
        return hold(f"<code>{html.escape(label, quote=False)}</code>")

    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _repl_link, text)

    # Escape remaining HTML special chars
    text = html.escape(text, quote=False)

    # Bold: **text** or __text__
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"<b>\1</b>", text)

    # Strikethrough: ~~text~~
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)

    # Italic: *text* or _text_ (avoiding snake_case)
    text = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<i>\1</i>", text)

    for key, val in placeholders.items():
        text = text.replace(key, val)
    return text


def markdown_to_telegram_html(text: str) -> str:
    """Convert Antigravity Markdown into clean, minimal Telegram HTML."""
    if not text:
        return ""

    # 1. Extract fenced code blocks first so nothing inside is altered
    code_blocks: dict[str, str] = {}

    def _repl_fence(m: re.Match[str]) -> str:
        lang = (m.group(1) or "").strip()
        body = html.escape(m.group(2).rstrip("\n"), quote=False)
        key = f"\x00BLK{len(code_blocks)}\x00"
        if lang and re.fullmatch(r"[A-Za-z0-9_+-]+", lang):
            code_blocks[key] = f'<pre><code class="language-{lang}">{body}</code></pre>'
        else:
            code_blocks[key] = f"<pre>{body}</pre>"
        return key

    text = re.sub(r"```([^\n`]*)\n(.*?)```", _repl_fence, text, flags=re.DOTALL)

    # 2. Process line-by-line for headings, bullets, horizontal rules, blockquotes
    lines = text.splitlines()
    out_lines: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if stripped in code_blocks:
            out_lines.append(stripped)
            i += 1
            continue

        # Horizontal rules -> subtle blank line
        if re.fullmatch(r"[-*_]{3,}", stripped):
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            i += 1
            continue

        # Headings (# ... ######) -> clean bold line
        hm = re.match(r"^#{1,6}\s+(.+)$", stripped)
        if hm:
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            out_lines.append(f"<b>{_format_inline(hm.group(1).strip())}</b>")
            i += 1
            continue

        # Blockquotes (> ...) -> <blockquote>...</blockquote>
        if line.lstrip().startswith(">"):
            quote_parts: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                q = re.sub(r"^\s*>\s?", "", lines[i])
                if q:
                    quote_parts.append(_format_inline(q))
                i += 1
            if quote_parts:
                out_lines.append(f"<blockquote>{chr(10).join(quote_parts)}</blockquote>")
            continue

        # Bullet lists (- item or * item) -> • item
        bm = re.match(r"^(\s*)[-*]\s+(.+)$", line)
        if bm:
            indent = "  " * (len(bm.group(1)) // 2)
            out_lines.append(f"{indent}• {_format_inline(bm.group(2))}")
            i += 1
            continue

        out_lines.append(_format_inline(line))
        i += 1

    result = "\n".join(out_lines)
    for key, val in code_blocks.items():
        result = result.replace(key, val)

    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result
