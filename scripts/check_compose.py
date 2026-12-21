from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_PORTS = [
    {
        "mode": "ingress",
        "host_ip": "127.0.0.1",
        "target": 8787,
        "published": "8787",
        "protocol": "tcp",
    },
    {
        "mode": "ingress",
        "host_ip": "127.0.0.1",
        "target": 8788,
        "published": "8788",
        "protocol": "tcp",
    },
]
EXPECTED_COMMAND = ["python", "bot.py", "--cookie-sync-bind-all", "--shortcut-bind-all"]


def validate_compose(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return ["compose output is not a JSON object"]
    errors: list[str] = []
    services = data.get("services")
    service = services.get("bot") if isinstance(services, dict) else None
    if not isinstance(service, dict):
        return ["missing services.bot"]
    if service.get("ports") != EXPECTED_PORTS:
        errors.append("bot must publish only 127.0.0.1:8787:8787 and 127.0.0.1:8788:8788")
    if service.get("command") != EXPECTED_COMMAND:
        errors.append("bot command must pass --cookie-sync-bind-all and --shortcut-bind-all")
    environment = service.get("environment")
    if isinstance(environment, dict) and any(
        str(key).startswith("COOKIE_SYNC_") and str(key) != "COOKIE_SYNC_TEST_URLS" for key in environment
    ):
        errors.append("COOKIE_SYNC_* environment must not be set in compose")
    volumes = service.get("volumes")
    if not isinstance(volumes, list):
        errors.append("missing bot volumes")
    else:
        pairs = {
            (item.get("type"), item.get("source"), item.get("target"))
            for item in volumes
            if isinstance(item, dict)
        }
        for wanted in (("volume", "data", "/app/data"), ("volume", "logs", "/app/logs")):
            if wanted not in pairs:
                errors.append(f"missing volume {wanted[1]}:{wanted[2]}")
    top_volumes = data.get("volumes")
    if not isinstance(top_volumes, dict):
        errors.append("missing top-level volumes")
    else:
        for name in ("data", "logs"):
            if name not in top_volumes:
                errors.append(f"missing named volume {name}")
    return errors


def main() -> int:
    try:
        proc = subprocess.run(
            ["docker", "compose", "-f", "docker-compose.yaml", "config", "--format", "json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        print("check_compose: docker compose not found")
        return 1
    if proc.returncode != 0:
        print("check_compose: docker compose config failed")
        return 1
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        print("check_compose: docker compose returned invalid JSON")
        return 1
    errors = validate_compose(data)
    if errors:
        for error in errors:
            print(f"check_compose: {error}")
        return 1
    print("check_compose: OK (host 127.0.0.1:8787 & 127.0.0.1:8788, bind-all command, named data/logs volumes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
