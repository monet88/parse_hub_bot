#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

if sys.platform != "win32":
    import fcntl
else:
    fcntl = None

LOCK_PATH = Path("/run/parse-bot-cookie-check.lock")
ENV_PATH = Path("/opt/parse-hub-bot/.env")
STATE_PATH = Path("/opt/parse-hub-bot/.cookie_watchdog_state.json")
PLATFORMS = ("facebook", "instagram", "threads")
LABELS = {"facebook": "Facebook", "instagram": "Instagram", "threads": "Threads"}

CONTAINER_PROBE = r"""
import asyncio, json
from core import pl_cfg
from services.parser import ParseService, classify_validation_error
from utils.redaction import ephemeral_redaction_secrets

async def main() -> None:
    svc = ParseService()
    out = {}
    for plat in ("facebook", "instagram", "threads"):
        p_cfg = pl_cfg.platforms.get(plat)
        cookies = p_cfg.cookies if p_cfg and p_cfg.cookies else []
        if not cookies:
            out[plat] = {"status": "missing"}
            continue
        cookie = cookies[0].get_secret_value()
        probe = getattr(svc, f"probe_{plat}_session", None)
        if probe is None:
            out[plat] = {"status": "transient", "reason": "missing_probe"}
            continue
        with ephemeral_redaction_secrets(cookie):
            try:
                ok = await asyncio.wait_for(probe(cookie), timeout=60.0)
                out[plat] = {"status": "expired", "reason": "session_invalid"} if ok is False else {"status": "ok"}
            except Exception as exc:
                code = classify_validation_error(exc)
                status = "expired" if code == 422 else "transient"
                out[plat] = {"status": status, "reason": type(exc).__name__}
    print(json.dumps(out))

asyncio.run(main())
"""


@contextmanager
def _acquire_lock(lock_path: Path) -> Iterator[bool]:
    if fcntl is None:
        yield True
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as lockf:
        try:
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def compute_alert_transitions(
    results: dict[str, dict[str, Any]],
    prev_state: dict[str, dict[str, Any]],
    now: float,
) -> tuple[dict[str, dict[str, Any]], list[str], list[str]]:
    new_state: dict[str, dict[str, Any]] = {}
    expired_now: list[str] = []
    recovered_now: list[str] = []

    for plat in PLATFORMS:
        info = results.get(plat) or {"status": "transient"}
        status = info.get("status", "transient")
        prev = prev_state.get(plat) or {}
        was_alerted = bool(prev.get("alerted", False))

        if status in ("expired", "missing"):
            if not was_alerted:
                expired_now.append(plat)
            alerted = True
        elif status == "ok":
            if was_alerted:
                recovered_now.append(plat)
            alerted = False
        else:
            alerted = was_alerted

        new_state[plat] = {
            "alerted": alerted,
            "last_status": status,
            "updated_at": now,
        }

    return new_state, expired_now, recovered_now


def load_env(path: Path) -> tuple[str | None, list[str]]:
    if not path.exists():
        return None, []
    token: str | None = None
    admins: list[str] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip("'\"")
        if k == "BOT_TOKEN" and v:
            token = v
        elif k == "ADMIN_IDS" and v:
            admins = [x.strip() for x in v.split(",") if x.strip()]
    return token, admins


def send_telegram(token: str, chat_ids: list[str], text: str) -> None:
    if not token or not chat_ids:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for cid in chat_ids:
        data = urllib.parse.urlencode({"chat_id": cid, "text": text}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except Exception as exc:
            print(f"telegram notify failed chat_id={cid} err={type(exc).__name__}", file=sys.stderr)


def is_container_running() -> bool:
    r = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", "parse_bot"],
        capture_output=True,
        text=True,
    )
    return r.returncode == 0 and r.stdout.strip().lower() == "true"


def run_probe() -> dict[str, dict[str, Any]]:
    r = subprocess.run(
        ["docker", "exec", "-i", "parse_bot", "python", "-"],
        input=CONTAINER_PROBE,
        capture_output=True,
        text=True,
        timeout=210,
    )
    if r.returncode != 0:
        raise RuntimeError(f"container probe failed rc={r.returncode}: {r.stderr.strip()[-200:]}")
    for line in reversed(r.stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                return parsed
    raise RuntimeError("container probe returned no JSON output")


def load_state(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(path: Path, state: dict[str, dict[str, Any]]) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    f: IO[str]
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    if sys.platform != "win32":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main() -> int:
    with _acquire_lock(LOCK_PATH) as acquired:
        if not acquired:
            print("cookie check already running; skipping")
            return 0

        if not is_container_running():
            print("parse_bot is not running; skipping check")
            return 0

        results = run_probe()
        prev_state = load_state(STATE_PATH)
        new_state, expired_now, recovered_now = compute_alert_transitions(results, prev_state, time.time())
        save_state(STATE_PATH, new_state)

        token, admins = load_env(ENV_PATH)
        if expired_now:
            names = ", ".join(LABELS.get(p, p) for p in expired_now)
            msg = (
                f"⚠️ Cookie parse_bot trên pancake-vps đã hết hạn: {names}\n"
                "• Cập nhật nhanh: mở Sync-Cookie-VPS.cmd trên Windows hoặc dán cookie mới qua /admin."
            )
            send_telegram(token or "", admins, msg)
        if recovered_now:
            names = ", ".join(LABELS.get(p, p) for p in recovered_now)
            send_telegram(
                token or "",
                admins,
                f"✅ Cookie parse_bot trên pancake-vps đã hoạt động lại: {names}.",
            )

        summary = {p: (results.get(p) or {}).get("status", "unknown") for p in PLATFORMS}
        print(json.dumps({"results": summary, "alerted": expired_now, "recovered": recovered_now}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
