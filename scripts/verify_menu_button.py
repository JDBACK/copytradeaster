from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


def _redact(text: str, token: str | None = None) -> str:
    cleaned = _BOT_TOKEN_RE.sub("bot<redacted>", text)
    return cleaned.replace(token, "<redacted>") if token else cleaned


def _dotenv_val(filename: str, key: str) -> str | None:
    try:
        lines = (ROOT / filename).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        name, sep, val = line.partition("=")
        if sep and name.strip() == key and val.strip():
            return val.strip().strip("\"'")
    return None


def _api(token: str, method: str, payload: dict | None = None) -> dict:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        detail = _redact(str(exc), token)
        raise RuntimeError(f"Bot API {method} failed ({type(exc).__name__}): {detail}") from None
    if not body.get("ok"):
        raise RuntimeError(f"Bot API {method} not ok: {_redact(str(body), token)}")
    return body["result"]


def _btn_url(state: dict) -> str | None:
    return (state.get("web_app") or {}).get("url") if state.get("type") == "web_app" else None


def _check_scope(token: str, label: str, params: dict, expected: str, fix: bool) -> bool:
    def _err(phase: str, exc: Exception) -> bool:
        print(f"{label}: {phase} ({type(exc).__name__}: {_redact(str(exc), token)})")
        return False

    try:
        state = _api(token, "getChatMenuButton", params)
    except Exception as exc:
        return _err("CHECK FAILED", exc)
    if (cur := _btn_url(state)) == expected:
        print(f"{label}: MATCH {cur}")
        return True
    print(f"{label}: MISMATCH got {cur!r} want {expected!r}")
    if not fix:
        return False
    try:
        btn = {"type": "web_app", "text": "ASTER COPY", "web_app": {"url": expected}}
        _api(token, "setChatMenuButton", {**params, "menu_button": btn})
    except Exception as exc:
        return _err("REPAIR FAILED", exc)
    # Telegram Bot API exhibits read-after-write lag after setChatMenuButton.
    for _ in range(4):
        time.sleep(5)
        try:
            state = _api(token, "getChatMenuButton", params)
        except Exception as exc:
            return _err("RECHECK FAILED", exc)
        if _btn_url(state) == expected:
            print(f"{label}: REPAIRED {expected}")
            return True
    print(f"{label}: REPAIR UNCONFIRMED got {_btn_url(state)!r}")
    return False


def main(expected_url: str, fix: bool) -> int:
    token = (os.environ.get("CT_TELEGRAM_BOT_TOKEN") or "").strip() or _dotenv_val(
        ".botkey", "BOT_KEY"
    )
    if not token:
        print("ERROR: no bot token (CT_TELEGRAM_BOT_TOKEN or .botkey)", file=sys.stderr)
        return 1
    admins = (
        (os.environ.get("CT_TELEGRAM_ADMIN_IDS") or "").strip()
        or _dotenv_val(".env", "CT_TELEGRAM_ADMIN_IDS")
        or ""
    )
    cleaned = expected_url.strip().rstrip("/")
    expected = f"{cleaned if cleaned.endswith('/miniapp') else f'{cleaned}/miniapp'}/"
    scopes = [("default", {})] + [
        (f"chat {c}", {"chat_id": int(c)}) for c in re.findall(r"-?\d+", admins)
    ]
    return 0 if all([_check_scope(token, lbl, p, expected, fix) for lbl, p in scopes]) else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Verify the Mini App menu button URL.")
    p.add_argument("--expected-url", required=True)
    p.add_argument("--fix", action="store_true")
    a = p.parse_args()
    sys.exit(main(a.expected_url, a.fix))
