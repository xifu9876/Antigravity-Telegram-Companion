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
MODEL_CACHE_PATH = Path(__file__).resolve().parent / "models_cache.json"
MODEL_CACHE_TTL_SECONDS = 600.0  # 10 minutes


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
        self._models_cache: dict[str, Any] | None = None
        self._models_cache_at: float = 0.0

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

    async def _call_service(
        self, service: str, method: str, payload: dict[str, Any], auto_launch: bool = True
    ) -> dict[str, Any]:
        ep = self._endpoint or await self.discover(auto_launch=auto_launch)
        client = self._get_client()
        url = f"http://{ep.address}/{service}/{method}"
        try:
            resp = await client.post(url, headers=self._headers(ep), json=payload)
        except httpx.RequestError:
            self._endpoint = None
            ep = await self.discover(force=True, auto_launch=auto_launch)
            url = f"http://{ep.address}/{service}/{method}"
            resp = await client.post(url, headers=self._headers(ep), json=payload)

        if resp.status_code in (401, 403):
            self._endpoint = None
            ep = await self.discover(force=True, auto_launch=auto_launch)
            url = f"http://{ep.address}/{service}/{method}"
            resp = await client.post(url, headers=self._headers(ep), json=payload)

        resp.raise_for_status()
        return resp.json()

    async def _call(
        self, method: str, payload: dict[str, Any], auto_launch: bool = True
    ) -> dict[str, Any]:
        return await self._call_service(
            "product.v1.ConversationService", method, payload, auto_launch=auto_launch
        )

    @staticmethod
    def _load_models_disk_cache() -> dict[str, Any] | None:
        if not MODEL_CACHE_PATH.exists():
            return None
        try:
            data = json.loads(MODEL_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("models"), list):
                return data
        except Exception:
            pass
        return None

    @staticmethod
    def _save_models_disk_cache(catalog: dict[str, Any]) -> None:
        try:
            MODEL_CACHE_PATH.write_text(
                json.dumps(catalog, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    @staticmethod
    def _parse_model_catalog(raw: dict[str, Any]) -> dict[str, Any]:
        models: list[dict[str, Any]] = []
        by_enum: dict[str, dict[str, Any]] = {}
        by_label: dict[str, dict[str, Any]] = {}

        for cfg in raw.get("clientModelConfigs") or []:
            model_id = str(cfg.get("modelId") or "").strip()
            label = str(cfg.get("label") or model_id).strip()
            enum_id = str((cfg.get("modelOrAlias") or {}).get("model") or "").strip()
            if not model_id:
                continue
            quota = cfg.get("quotaInfo") or {}
            entry = {
                "id": model_id,
                "label": label,
                "enum": enum_id,
                "tag": cfg.get("tagTitle"),
                "description": cfg.get("tagDescription"),
                "disabled": bool(cfg.get("disabled")),
                "supports_images": bool(cfg.get("supportsImages")),
                "quota_remaining": quota.get("remainingFraction"),
                "quota_reset": quota.get("resetTime"),
            }
            models.append(entry)
            if enum_id:
                by_enum[enum_id] = entry
            if label:
                by_label[label] = entry

        # Match groupedModels families to their concrete modelId entries
        families: list[dict[str, Any]] = []
        grouped = raw.get("groupedModels") or {}
        used_ids: set[str] = set()
        for family_key, fmeta in grouped.items():
            display_name = str(fmeta.get("displayName") or family_key).strip()
            levels: list[dict[str, Any]] = []
            for lvl in fmeta.get("supportedThinkingLevels") or []:
                suffix = str(lvl.get("thinkingSuffix") or "").strip()
                lvl_name = str(lvl.get("thinkingDisplayName") or suffix.title()).strip()
                candidate_id = f"{family_key}-{suffix}" if suffix else family_key
                match = next((m for m in models if m["id"] == candidate_id), None)
                if not match:
                    # Fallback match by label prefix + suffix
                    match = next(
                        (
                            m
                            for m in models
                            if m["label"].lower().startswith(display_name.lower())
                            and f"({suffix.lower()})" in m["label"].lower()
                        ),
                        None,
                    )
                if match:
                    used_ids.add(match["id"])
                    levels.append(
                        {
                            "suffix": suffix,
                            "display_name": lvl_name,
                            **match,
                        }
                    )
            if levels:
                families.append(
                    {
                        "key": family_key,
                        "display_name": display_name,
                        "tag": next((l["tag"] for l in levels if l.get("tag")), None),
                        "disabled": all(l["disabled"] for l in levels),
                        "quota_remaining": next(
                            (l["quota_remaining"] for l in levels if l.get("quota_remaining") is not None),
                            None,
                        ),
                        "quota_reset": next(
                            (l["quota_reset"] for l in levels if l.get("quota_reset")),
                            None,
                        ),
                        "levels": levels,
                    }
                )

        # Put any "New" families first so newly added Antigravity models stay on top
        families.sort(key=lambda f: (f["disabled"], 0 if f.get("tag") == "New" else 1))

        # Any ungrouped, non-disabled standalone models
        extras = [m for m in models if m["id"] not in used_ids]

        default_enum = (
            (raw.get("defaultOverrideModelConfig") or {})
            .get("modelOrAlias", {})
            .get("model")
        )
        default_entry = by_enum.get(str(default_enum or ""))
        default_model_id = default_entry["id"] if default_entry else None
        if not default_model_id:
            first_enabled = next((m for m in models if not m["disabled"]), None)
            default_model_id = first_enabled["id"] if first_enabled else "gemini-4-hydrogen-medium"

        return {
            "models": models,
            "families": families,
            "extras": extras,
            "default_model_id": default_model_id,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "source": "live",
        }

    async def get_available_models(
        self, force: bool = False, max_age: float = MODEL_CACHE_TTL_SECONDS
    ) -> dict[str, Any]:
        """Fetch live models & quotas from Antigravity LS with memory + disk caching."""
        now = time.monotonic()
        if not force and self._models_cache is not None and (now - self._models_cache_at) < max_age:
            return self._models_cache

        if not force and self._models_cache is None:
            disk = self._load_models_disk_cache()
            if disk is not None:
                self._models_cache = disk
                # Check if disk cache is still fresh
                fetched_at = disk.get("fetched_at")
                if fetched_at:
                    try:
                        age = (
                            datetime.now(timezone.utc)
                            - datetime.fromisoformat(str(fetched_at))
                        ).total_seconds()
                        if 0 <= age < max_age:
                            self._models_cache_at = now - age
                            return disk
                    except Exception:
                        pass

        try:
            raw = await self._call_service(
                "exa.language_server_pb.LanguageServerService",
                "GetCascadeModelConfigData",
                {},
                auto_launch=False,
            )
            catalog = self._parse_model_catalog(raw)
            self._models_cache = catalog
            self._models_cache_at = now
            self._save_models_disk_cache(catalog)
            return catalog
        except Exception:
            if self._models_cache is not None:
                fallback = dict(self._models_cache)
                fallback["source"] = "cache"
                return fallback
            disk = self._load_models_disk_cache()
            if disk is not None:
                self._models_cache = disk
                disk_copy = dict(disk)
                disk_copy["source"] = "cache"
                return disk_copy
            return {
                "models": [
                    {"id": "gemini-helium-medium", "label": "Gemini Helium (Medium)", "disabled": False, "tag": "New"},
                    {"id": "gemini-4-hydrogen-medium", "label": "Gemini Hydrogen (Medium)", "disabled": False, "tag": None},
                ],
                "families": [],
                "extras": [],
                "default_model_id": "gemini-helium-medium",
                "fetched_at": None,
                "source": "fallback",
            }

    async def list_conversations(
        self,
        page_size: int = 15,
        include_archived: bool = False,
        page_token: str | None = None,
        auto_launch: bool = True,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "pageSize": page_size,
            "includeArchived": include_archived,
        }
        if page_token:
            payload["pageToken"] = page_token
        data = await self._call("ListConversations", payload, auto_launch=auto_launch)
        return data.get("conversations", [])

    async def list_all_conversations(
        self, max_items: int = 100, include_archived: bool = False
    ) -> list[dict[str, Any]]:
        """Fetch up to max_items conversations across pages (most recently modified first)."""
        results: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        while len(results) < max_items:
            batch_size = min(100, max_items - len(results))
            payload: dict[str, Any] = {
                "pageSize": batch_size,
                "includeArchived": include_archived,
            }
            if page_token:
                payload["pageToken"] = page_token
            data = await self._call("ListConversations", payload)
            batch = data.get("conversations") or []
            if not batch:
                break
            results.extend(batch)
            next_token = data.get("nextPageToken") or ""
            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            page_token = next_token
        return results[:max_items]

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

    async def resolve_model_enum(self, model_id_or_alias: str | None) -> str | None:
        """Resolve a modelId (e.g. 'gemini-helium-medium') to its MODEL_PLACEHOLDER_* enum."""
        if not model_id_or_alias:
            return None
        target = str(model_id_or_alias).strip()
        if target.startswith("MODEL_"):
            return target
        catalog = await self.get_available_models(force=False)
        for m in catalog.get("models") or []:
            if m.get("id") == target and m.get("enum"):
                return str(m["enum"])
        return None

    async def send_message(
        self,
        conversation_id: str,
        prompt_text: str,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Send a follow-up message directly into an existing conversation (in-place)."""
        payload: dict[str, Any] = {
            "cascadeId": conversation_id,
            "items": [{"text": prompt_text}],
        }
        model_enum = await self.resolve_model_enum(model)
        if model_enum:
            payload["cascadeConfig"] = {
                "plannerConfig": {
                    "requestedModel": {"model": model_enum}
                }
            }
        return await self._call_service(
            "exa.language_server_pb.LanguageServerService",
            "SendUserCascadeMessage",
            payload,
        )

    async def get_trajectory(self, conversation_id: str) -> dict[str, Any]:
        """Return the full GetCascadeTrajectory payload."""
        return await self._call_service(
            "exa.language_server_pb.LanguageServerService",
            "GetCascadeTrajectory",
            {"cascadeId": conversation_id},
            auto_launch=False,
        )

    async def get_trajectory_status(self, conversation_id: str) -> tuple[str | None, int]:
        """Return (CASCADE_RUN_STATUS_*, num_total_steps) from GetCascadeTrajectory."""
        data = await self.get_trajectory(conversation_id)
        return data.get("status"), int(data.get("numTotalSteps") or 0)

    async def submit_user_interaction(
        self,
        conversation_id: str,
        trajectory_id: str,
        step_index: int,
        interaction_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Submit an approval, denial, or ask-question answer via HandleCascadeUserInteraction."""
        try:
            return await self._call_service(
                "exa.language_server_pb.LanguageServerService",
                "HandleCascadeUserInteraction",
                {
                    "cascadeId": conversation_id,
                    "interaction": {
                        "trajectoryId": trajectory_id,
                        "stepIndex": int(step_index),
                        **interaction_payload,
                    },
                },
                auto_launch=False,
            )
        except httpx.HTTPStatusError as exc:
            detail = (exc.response.text or "").strip()
            raise RuntimeError(
                f"HTTP {exc.response.status_code}: {detail[:300] or exc}"
            ) from exc

    @staticmethod
    def inspect_trajectory_state(traj: dict[str, Any]) -> dict[str, Any]:
        """Inspect status, waiting-for-approval steps, and running background steps."""
        status = traj.get("status")
        num_total_steps = int(traj.get("numTotalSteps") or 0)
        inner = traj.get("trajectory") or {}
        trajectory_id = str(inner.get("trajectoryId") or "")
        steps = inner.get("steps") or []

        waiting_steps: list[dict[str, Any]] = []
        running_background_count = 0

        background_types = {
            "CORTEX_STEP_TYPE_RUN_COMMAND",
            "CORTEX_STEP_TYPE_INVOKE_SUBAGENT",
            "CORTEX_STEP_TYPE_MCP_TOOL",
        }
        active_statuses = {
            "CORTEX_STEP_STATUS_RUNNING",
            "CORTEX_STEP_STATUS_PENDING",
            "CORTEX_STEP_STATUS_QUEUED",
        }
        known_req_keys = (
            "runCommand",
            "permission",
            "filePermission",
            "askQuestion",
            "mcp",
            "openBrowserUrl",
            "deploy",
            "elicitation",
        )

        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            step_status = str(step.get("status") or "")
            step_type = str(step.get("type") or "")
            if step_status in active_statuses and step_type in background_types:
                running_background_count += 1
            if step_status != "CORTEX_STEP_STATUS_WAITING":
                continue

            req = step.get("requestedInteraction") or {}
            kind = next((k for k in known_req_keys if isinstance(req.get(k), dict)), None)
            spec = dict(req.get(kind) or {}) if kind else {}
            if not kind and step_type == "CORTEX_STEP_TYPE_RUN_COMMAND":
                kind = "runCommand"
                spec = dict(step.get("runCommand") or {})
            elif not kind:
                kind = next(iter(req.keys()), step_type or "unknown")
                if isinstance(req.get(kind), dict):
                    spec = dict(req[kind])

            # Enrich runCommand spec from step.runCommand if requestedInteraction omitted command text
            if kind == "runCommand" and not (spec.get("proposedCommandLine") or spec.get("commandLine")):
                rc = step.get("runCommand") or {}
                if rc.get("proposedCommandLine") or rc.get("commandLine"):
                    spec["proposedCommandLine"] = rc.get("proposedCommandLine") or rc.get("commandLine")

            waiting_steps.append(
                {
                    "step_index": int(step.get("stepIndex") if step.get("stepIndex") is not None else idx),
                    "step_type": step_type,
                    "kind": kind,
                    "spec": spec,
                }
            )

        return {
            "status": status,
            "num_total_steps": num_total_steps,
            "trajectory_id": trajectory_id,
            "waiting_steps": waiting_steps,
            "running_background_count": running_background_count,
        }

    @staticmethod
    def build_interaction_payload(
        kind: str,
        spec: dict[str, Any],
        approve: bool = True,
        option_index: int | None = None,
    ) -> dict[str, Any] | None:
        """Build the oneof interaction payload for HandleCascadeUserInteractionRequest."""
        if kind == "runCommand":
            cmd = str(spec.get("proposedCommandLine") or spec.get("commandLine") or "")
            return {
                "runCommand": {
                    "confirm": bool(approve),
                    "proposedCommandLine": cmd,
                    "submittedCommandLine": cmd,
                }
            }
        if kind in {"permission", "filePermission"}:
            body: dict[str, Any] = {"allow": bool(approve)}
            scope = spec.get("scope")
            if scope is not None:
                body["scope"] = scope
            elif approve and kind == "permission":
                body["scope"] = "PERMISSION_SCOPE_ONCE"
            if spec.get("absolutePathUri"):
                body["absolutePathUri"] = spec["absolutePathUri"]
            return {kind: body}
        if kind in {"mcp", "openBrowserUrl"}:
            return {kind: {"confirm": bool(approve)}}
        if kind == "askQuestion":
            if not approve:
                return {"askQuestion": {"cancelled": True, "responses": []}}
            questions = spec.get("questions") or []
            if not questions or option_index is None:
                return None
            q0 = questions[0] or {}
            options = q0.get("options") or []
            if option_index < 0 or option_index >= len(options):
                return None
            chosen = options[option_index]
            opt_id = chosen.get("id") if isinstance(chosen, dict) else None
            opt_text = chosen.get("text") if isinstance(chosen, dict) else str(chosen)
            entry_resp: dict[str, Any] = {
                "question": q0.get("question", ""),
                "options": options,
                "isMultiSelect": bool(q0.get("isMultiSelect", False)),
            }
            if opt_id is not None:
                entry_resp["selectedOptionIds"] = [opt_id]
            else:
                entry_resp["writeInResponse"] = str(opt_text or "")
            return {"askQuestion": {"cancelled": False, "responses": [entry_resp]}}
        return None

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
