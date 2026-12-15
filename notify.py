"""Standalone CLI helper to send a message or file to your Telegram account."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import httpx

BASE_DIR = Path(__file__).resolve().parent


def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def main() -> None:
    load_env(BASE_DIR / ".env")
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = int(os.environ["ALLOWED_USER_ID"])

    parser = argparse.ArgumentParser(description="Send a message or file to Telegram.")
    parser.add_argument("message", nargs="?", default="", help="Message or caption text")
    parser.add_argument("--file", "-f", help="Path to a file to send as a document")
    parser.add_argument("--photo", "-p", help="Path to an image to send as a photo")
    args = parser.parse_args()

    api_base = f"https://api.telegram.org/bot{token}"

    with httpx.Client(timeout=60.0) as client:
        if args.photo:
            p = Path(args.photo)
            with p.open("rb") as fh:
                resp = client.post(
                    f"{api_base}/sendPhoto",
                    data={"chat_id": chat_id, "caption": args.message[:1024]},
                    files={"photo": (p.name, fh)},
                )
        elif args.file:
            p = Path(args.file)
            with p.open("rb") as fh:
                resp = client.post(
                    f"{api_base}/sendDocument",
                    data={"chat_id": chat_id, "caption": args.message[:1024]},
                    files={"document": (p.name, fh)},
                )
        else:
            if not args.message:
                raise SystemExit("Provide a message, --file, or --photo.")
            resp = client.post(
                f"{api_base}/sendMessage",
                json={"chat_id": chat_id, "text": args.message[:4096]},
            )
        resp.raise_for_status()
        print("Sent to Telegram.")


if __name__ == "__main__":
    main()
