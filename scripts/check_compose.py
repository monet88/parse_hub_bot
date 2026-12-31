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


def validate_vps_compose(data: Any) -> list[str]:
    errors = validate_compose(data)
    if not isinstance(data, dict):
        return errors
    services = data.get("services")
    service = services.get("bot") if isinstance(services, dict) else None
    if not isinstance(service, dict):
        return errors
    if service.get("tmpfs"):
        errors.append("VPS compose must not mount tmpfs on /app/downloads")
    deploy = service.get("deploy")
    resources = deploy.get("resources") if isinstance(deploy, dict) else None
    reservations = resources.get("reservations") if isinstance(resources, dict) else None
    devices = reservations.get("devices") if isinstance(reservations, dict) else None
    if devices:
        errors.append("VPS compose must not reserve GPU devices")
    limits = resources.get("limits") if isinstance(resources, dict) else None
    has_cpu = service.get("cpus") is not None or (isinstance(limits, dict) and limits.get("cpus") is not None)
    has_mem = service.get("mem_limit") is not None or (isinstance(limits, dict) and limits.get("memory") is not None)
    if not has_cpu or not has_mem:
        errors.append("VPS compose must set explicit CPU and memory limits")
    return errors


def _load_compose_json(filename: str) -> tuple[Any | None, str | None]:
    try:
        proc = subprocess.run(
            ["docker", "compose", "-f", filename, "config", "--format", "json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return None, f"check_compose: docker compose not found ({filename})"
    if proc.returncode != 0:
        return None, f"check_compose: docker compose config failed ({filename})"
    try:
        return json.loads(proc.stdout), None
    except json.JSONDecodeError:
        return None, f"check_compose: docker compose returned invalid JSON ({filename})"


def main() -> int:
    for filename, validator in (
        ("docker-compose.yaml", validate_compose),
        ("docker-compose.vps.yaml", validate_vps_compose),
    ):
        data, load_err = _load_compose_json(filename)
        if load_err is not None:
            print(load_err)
            return 1
        errors = validator(data)
        if errors:
            for error in errors:
                print(f"check_compose ({filename}): {error}")
            return 1
    print(
        "check_compose: OK (host 127.0.0.1:8787 & 127.0.0.1:8788, "
        "bind-all command, named data/logs volumes, VPS limits)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
