"""Client for discovering and interacting with the local Antigravity Language Server."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

APP_DATA_DIR = Path(
    os.environ.get("ANTIGRAVITY_APP_DATA_DIR", Path.home() / ".gemini" / "antigravity")
)
DAEMON_DIR = APP_DATA_DIR / "daemon"
BRAIN_DIR = APP_DATA_DIR / "brain"


def _is_pid_alive(pid: int) -> bool:
    """Check if a Windows process ID is currently running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        ctypes.windll.kernel32.CloseHandle(handle)
        STILL_ACTIVE = 259
        return bool(ok and exit_code.value == STILL_ACTIVE)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@dataclass
class LSEndpoint:
    address: str
    csrf_token: str
    pid: int | None = None
    version: str | None = None


def _find_antigravity_exe() -> Path | None:
    """Locate the Antigravity desktop executable on Windows."""
    env_exe = os.environ.get("ANTIGRAVITY_EXE")
    candidates = [
        Path(env_exe) if env_exe else None,
        Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        / "Programs"
        / "Antigravity"
        / "Antigravity.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Antigravity"
        / "Antigravity.exe",
    ]
    for path in candidates:
        if path and path.is_file():
            return path
    return None


def _launch_antigravity_minimized(exe_path: Path) -> None:
    """Launch Antigravity.exe minimized without stealing focus."""
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 7  # SW_SHOWMINNOACTIVE
    creationflags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    subprocess.Popen(
        [str(exe_path)],
        cwd=str(exe_path.parent),
        startupinfo=startupinfo,
        creationflags=creationflags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class AntigravityClient:
    """Async client for Antigravity's ConversationService and local transcripts."""

    def __init__(self) -> None:
        self._endpoint: LSEndpoint | None = None
        self._launch_lock = asyncio.Lock()
        self._last_launch_attempt: float = 0.0
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=15.0,
                trust_env=False,
                limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def _headers(self, endpoint: LSEndpoint) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": endpoint.csrf_token,
        }

    async def _probe(self, endpoint: LSEndpoint) -> bool:
        url = f"http://{endpoint.address}/product.v1.ConversationService/ListConversations"
        try:
            client = self._get_client()
            resp = await client.post(
                url,
                headers=self._headers(endpoint),
                json={"pageSize": 1},
                timeout=2.5,
            )
            return resp.status_code == 200
        except Exception:
            return False

    async def _scan_endpoints(self, force: bool = False) -> LSEndpoint | None:
        """Check cached, env, and daemon hub files for a live language server."""
        if self._endpoint and not force:
            if await self._probe(self._endpoint):
                return self._endpoint

        # 1. Check environment variables if present
        env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        env_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        if env_addr and env_csrf:
            ep = LSEndpoint(address=env_addr, csrf_token=env_csrf)
            if await self._probe(ep):
                self._endpoint = ep
                return ep

        # 2. Scan daemon hub_*.json files newest-first
        if DAEMON_DIR.exists():
            hub_files = sorted(
                DAEMON_DIR.glob("hub_*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for hub_file in hub_files:
                try:
                    data = json.loads(hub_file.read_text(encoding="utf-8"))
                except Exception:
                    continue
                pid = int(data.get("pid", 0))
                port = data.get("httpPort")
                csrf = data.get("csrfToken")
                if not port or not csrf:
                    continue
                if pid and not _is_pid_alive(pid):
                    continue
                ep = LSEndpoint(
                    address=f"127.0.0.1:{port}",
                    csrf_token=csrf,
                    pid=pid,
                    version=data.get("lsVersion"),
                )
                if await self._probe(ep):
                    self._endpoint = ep
                    return ep
        return None

    async def discover(
        self,
        force: bool = False,
        auto_launch: bool = True,
        wait_seconds: float = 35.0,
    ) -> LSEndpoint:
        """Find the active Antigravity language server, auto-launching if needed."""
        ep = await self._scan_endpoints(force=force)
        if ep:
            return ep

        if auto_launch and os.name == "nt":
            exe_path = _find_antigravity_exe()
            if exe_path:
                async with self._launch_lock:
                    ep = await self._scan_endpoints(force=True)
                    if ep:
                        return ep
                    now = time.monotonic()
                    if now - self._last_launch_attempt > 15.0:
                        self._last_launch_attempt = now
                        _launch_antigravity_minimized(exe_path)

                    deadline = time.monotonic() + wait_seconds
                    while time.monotonic() < deadline:
                        await asyncio.sleep(1.0)
                        ep = await self._scan_endpoints(force=True)
                        if ep:
                            return ep

        raise RuntimeError(
            "Could not connect to a running Antigravity Language Server. "
            "Make sure the Antigravity app is open on your PC."
        )

    async def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        ep = self._endpoint or await self.discover()
        client = self._get_client()
        url = f"http://{ep.address}/product.v1.ConversationService/{method}"
        try:
            resp = await client.post(url, headers=self._headers(ep), json=payload)
        except httpx.RequestError:
            self._endpoint = None
            ep = await self.discover(force=True)
            url = f"http://{ep.address}/product.v1.ConversationService/{method}"
            resp = await client.post(url, headers=self._headers(ep), json=payload)

        if resp.status_code in (401, 403):
            self._endpoint = None
            ep = await self.discover(force=True)
            url = f"http://{ep.address}/product.v1.ConversationService/{method}"
            resp = await client.post(url, headers=self._headers(ep), json=payload)

        resp.raise_for_status()
        return resp.json()

    async def list_conversations(
        self, page_size: int = 15, include_archived: bool = False
    ) -> list[dict[str, Any]]:
        data = await self._call(
            "ListConversations",
            {"pageSize": page_size, "includeArchived": include_archived},
        )
        return data.get("conversations", [])

    async def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        return await self._call(
            "GetConversation", {"conversationId": conversation_id}
        )

    async def create_conversation(
        self,
        prompt_text: str,
        title: str | None = None,
        model: str = "flash",
        tags: list[str] | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "tags": tags or ["telegram"],
            "prompt": [{"text": prompt_text}],
        }
        if title:
            payload["title"] = title
        if project_id:
            payload["projectId"] = project_id
        data = await self._call("CreateConversation", payload)
        return data.get("conversation", data)

    async def update_conversation(
        self, conversation_id: str, annotations: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._call(
            "UpdateConversation",
            {"conversationId": conversation_id, "annotations": annotations},
        )

    async def delete_conversation(self, conversation_id: str) -> dict[str, Any]:
        return await self._call(
            "DeleteConversation", {"conversationId": conversation_id}
        )

    @staticmethod
    def transcript_paths(conversation_id: str) -> tuple[Path, Path]:
        logs_dir = BRAIN_DIR / conversation_id / ".system_generated" / "logs"
        return logs_dir / "transcript.jsonl", logs_dir / "transcript_full.jsonl"

    @classmethod
    def read_transcript_state(cls, conversation_id: str) -> dict[str, Any]:
        """Read tool calls and the latest assistant response from a conversation's transcript."""
        compact_path, full_path = cls.transcript_paths(conversation_id)
        if not compact_path.exists():
            return {"steps": 0, "tool_calls": [], "last_response": None}

        lines = compact_path.read_text(encoding="utf-8", errors="replace").splitlines()
        tool_calls: list[dict[str, Any]] = []
        last_planner_idx: int | None = None
        last_planner_entry: dict[str, Any] | None = None

        for idx, raw in enumerate(lines):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if entry.get("type") == "PLANNER_RESPONSE":
                for tc in entry.get("tool_calls") or []:
                    tool_calls.append(
                        {"step": entry.get("step_index"), "name": tc.get("name"), "args": tc.get("args")}
                    )
                if entry.get("content"):
                    last_planner_idx = idx
                    last_planner_entry = entry

        last_response: str | None = None
        if last_planner_entry is not None:
            if "content" in (last_planner_entry.get("truncated_fields") or []) and full_path.exists():
                full_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if last_planner_idx is not None and last_planner_idx < len(full_lines):
                    try:
                        full_entry = json.loads(full_lines[last_planner_idx])
                        last_response = full_entry.get("content")
                    except json.JSONDecodeError:
                        last_response = last_planner_entry.get("content")
            if last_response is None:
                last_response = last_planner_entry.get("content")

        return {
            "steps": len(lines),
            "tool_calls": tool_calls,
            "last_response": last_response,
        }

    @classmethod
    def get_usage_summary(cls, active_conversation_id: str | None = None) -> dict[str, Any]:
        """Compute local token usage for today and the active chat from transcript logs."""
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        today_in = 0
        today_cached = 0
        today_out = 0
        today_chats = 0
        active_stats = {"input": 0, "cached": 0, "output": 0, "model": "unknown"}

        if BRAIN_DIR.exists():
            for conv_dir in BRAIN_DIR.iterdir():
                tfile = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                if not tfile.exists():
                    continue
                is_active = conv_dir.name == active_conversation_id
                chat_has_today = False
                try:
                    lines = tfile.read_text(encoding="utf-8", errors="replace").splitlines()
                except Exception:
                    continue
                for raw in lines:
                    if not raw.strip():
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") != "PLANNER_RESPONSE":
                        continue
                    inp = int(entry.get("input_tokens") or 0)
                    cac = int(entry.get("cache_read_tokens") or 0)
                    out = int(entry.get("output_tokens") or 0)
                    if is_active:
                        active_stats["input"] += inp
                        active_stats["cached"] += cac
                        active_stats["output"] += out
                        if entry.get("model"):
                            active_stats["model"] = entry["model"]
                    if str(entry.get("created_at", "")).startswith(today_prefix):
                        chat_has_today = True
                        today_in += inp
                        today_cached += cac
                        today_out += out
                if chat_has_today:
                    today_chats += 1

        return {
            "today_chats": today_chats,
            "today_input": today_in,
            "today_cached": today_cached,
            "today_output": today_out,
            "active": active_stats,
        }
