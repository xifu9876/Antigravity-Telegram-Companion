"""Self-update helpers for pulling latest changes from GitHub safely."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("ag-bridge.updater")

REPO_DIR = Path(__file__).resolve().parent
UPDATE_NOTICE_PATH = REPO_DIR / ".update_notice.json"


def _run_git(args: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    """Run a git command in REPO_DIR with non-interactive environment."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    kwargs: dict[str, Any] = {
        "cwd": str(REPO_DIR),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(["git", *args], **kwargs)


def _run_git_network(args: list[str], timeout: float = 35.0) -> subprocess.CompletedProcess[str]:
    """Run a network git command, falling back to OpenSSL on Windows schannel cert errors."""
    res = _run_git(args, timeout=timeout)
    if res.returncode != 0 and "SEC_E_UNTRUSTED_ROOT" in (res.stderr or ""):
        res = _run_git(["-c", "http.sslbackend=openssl", *args], timeout=timeout)
    return res


def get_current_version() -> dict[str, str]:
    """Return local HEAD short SHA, full SHA, and commit subject."""
    short_sha = _run_git(["rev-parse", "--short", "HEAD"]).stdout.strip() or "unknown"
    full_sha = _run_git(["rev-parse", "HEAD"]).stdout.strip() or ""
    subject = _run_git(["log", "-1", "--format=%s"]).stdout.strip() or ""
    branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() or "main"
    return {
        "short_sha": short_sha,
        "full_sha": full_sha,
        "subject": subject,
        "branch": branch,
    }


def _is_tracked_dirty() -> bool:
    res = _run_git(["status", "--porcelain", "--untracked-files=no"])
    return bool(res.stdout.strip())


def check_for_updates(remote: str = "origin", branch: str = "main") -> dict[str, Any]:
    """Fetch remote branch and return update availability + incoming headlines."""
    current = get_current_version()
    fetch = _run_git_network(["fetch", remote, branch], timeout=35.0)
    if fetch.returncode != 0:
        err = (fetch.stderr or fetch.stdout or "git fetch failed").strip()
        return {
            **current,
            "has_update": False,
            "behind_count": 0,
            "remote_sha": current["short_sha"],
            "headline": "",
            "commits": [],
            "dirty": _is_tracked_dirty(),
            "error": err[:240],
        }

    ref = f"{remote}/{branch}"
    remote_sha = _run_git(["rev-parse", "--short", ref]).stdout.strip() or current["short_sha"]
    count_raw = _run_git(["rev-list", "--count", f"HEAD..{ref}"]).stdout.strip()
    try:
        behind = int(count_raw)
    except ValueError:
        behind = 0

    commits: list[str] = []
    headline = ""
    if behind > 0:
        log_res = _run_git(["log", "--format=%s", f"HEAD..{ref}", "-n", "6"])
        commits = [line.strip() for line in log_res.stdout.splitlines() if line.strip()]
        headline = commits[0] if commits else f"{behind} new commit(s)"

    return {
        **current,
        "has_update": behind > 0,
        "behind_count": behind,
        "remote_sha": remote_sha,
        "headline": headline,
        "commits": commits,
        "dirty": _is_tracked_dirty(),
        "error": None,
    }


def _verify_python_syntax() -> tuple[bool, str]:
    py_files = [str(p) for p in REPO_DIR.glob("*.py")]
    if not py_files:
        return True, ""
    kwargs: dict[str, Any] = {
        "cwd": str(REPO_DIR),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 30.0,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run([sys.executable, "-m", "py_compile", *py_files], **kwargs)
    return res.returncode == 0, (res.stderr or res.stdout or "").strip()


def _install_requirements() -> tuple[bool, str]:
    req = REPO_DIR / "requirements.txt"
    if not req.exists():
        return True, ""
    kwargs: dict[str, Any] = {
        "cwd": str(REPO_DIR),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 120.0,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [sys.executable, "-m", "pip", "install", "-q", "-r", str(req)],
        **kwargs,
    )
    return res.returncode == 0, (res.stderr or res.stdout or "").strip()


def apply_update(
    remote: str = "origin",
    branch: str = "main",
    auto: bool = False,
) -> dict[str, Any]:
    """Pull latest updates safely with rollback on syntax errors."""
    info = check_for_updates(remote=remote, branch=branch)
    if info.get("error"):
        return {"ok": False, "updated": False, "message": f"Fetch failed: {info['error']}", **info}
    if not info.get("has_update"):
        return {"ok": True, "updated": False, "message": "Already up to date.", **info}
    if info.get("dirty"):
        return {
            "ok": False,
            "updated": False,
            "message": "Local tracked files have uncommitted changes. Commit or stash them before updating.",
            **info,
        }

    prev_full = info["full_sha"]
    prev_short = info["short_sha"]
    ref = f"{remote}/{branch}"

    diff_req = _run_git(["diff", "--name-only", f"HEAD..{ref}", "--", "requirements.txt"])
    req_changed = bool(diff_req.stdout.strip())

    pull = _run_git_network(["pull", "--ff-only", remote, branch], timeout=60.0)
    if pull.returncode != 0:
        err = (pull.stderr or pull.stdout or "git pull failed").strip()
        return {"ok": False, "updated": False, "message": f"Pull failed: {err[:240]}", **info}

    syntax_ok, syntax_err = _verify_python_syntax()
    if not syntax_ok:
        logger.error("Update syntax check failed, rolling back to %s: %s", prev_short, syntax_err)
        if prev_full:
            _run_git(["reset", "--hard", prev_full])
        return {
            "ok": False,
            "updated": False,
            "message": f"Update failed syntax check and rolled back to {prev_short}: {syntax_err[:200]}",
            **info,
        }

    deps_msg = ""
    if req_changed:
        pip_ok, pip_err = _install_requirements()
        deps_msg = " (dependencies updated)" if pip_ok else f" (pip warning: {pip_err[:120]})"

    new_ver = get_current_version()
    notice = {
        "prev_sha": prev_short,
        "new_sha": new_ver["short_sha"],
        "headline": info["headline"] or new_ver["subject"],
        "commits": info["commits"],
        "auto": auto,
        "deps_msg": deps_msg,
        "timestamp": time.time(),
    }
    try:
        UPDATE_NOTICE_PATH.write_text(json.dumps(notice, indent=2), encoding="utf-8")
    except Exception:
        pass

    return {
        "ok": True,
        "updated": True,
        "message": f"Updated {prev_short} -> {new_ver['short_sha']}{deps_msg}",
        "new_sha": new_ver["short_sha"],
        "headline": notice["headline"],
        "commits": notice["commits"],
    }


def consume_update_notice() -> dict[str, Any] | None:
    """Read and remove the post-update restart marker, if present."""
    if not UPDATE_NOTICE_PATH.exists():
        return None
    try:
        data = json.loads(UPDATE_NOTICE_PATH.read_text(encoding="utf-8"))
        UPDATE_NOTICE_PATH.unlink(missing_ok=True)
        return data if isinstance(data, dict) else None
    except Exception:
        UPDATE_NOTICE_PATH.unlink(missing_ok=True)
        return None


def restart_bot_process(pid_path: Path | None = None) -> None:
    """Spawn a fresh bot.py process detached and exit the current process cleanly."""
    if pid_path and pid_path.exists():
        try:
            pid_path.unlink(missing_ok=True)
        except Exception:
            pass

    script = str(REPO_DIR / "bot.py")
    env = os.environ.copy()
    env["AG_SKIP_AUTOUPDATE_ONCE"] = "1"

    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        subprocess.Popen(
            [sys.executable, script],
            cwd=str(REPO_DIR),
            env=env,
            creationflags=creationflags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os._exit(0)
    else:
        os.execvpe(sys.executable, [sys.executable, script], env)
