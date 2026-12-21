from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONFIG_RELATIVE = Path("data") / "config" / "platform_config.yaml"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def backup_live_config() -> Path | None:
    source = ROOT / CONFIG_RELATIVE
    if not source.exists():
        return None
    backup_dir = Path(tempfile.mkdtemp(prefix="cookie-sync-live-backup-"))
    destination = backup_dir / "platform_config.yaml"
    shutil.copy2(source, destination)
    return destination


def prepare_isolated_data() -> Path:
    temp_dir = Path(tempfile.mkdtemp(prefix="cookie-sync-smoke-"))
    destination_dir = temp_dir / "config"
    destination_dir.mkdir(parents=True, exist_ok=True)
    source = ROOT / CONFIG_RELATIVE
    if source.exists():
        shutil.copy2(source, destination_dir / "platform_config.yaml")
    return temp_dir


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run cookie-sync endpoint for manual E2E.")
    parser.add_argument("--live", action="store_true", help="Use real data/config (backed up first).")
    return parser.parse_args(argv)


async def run_endpoint(port: int, live: bool) -> None:
    from services.cookie_sync import CookieSyncEndpoint, cookie_sync_service

    endpoint = CookieSyncEndpoint(host="127.0.0.1", port=port, service=cookie_sync_service)
    await endpoint.start()
    mode = "LIVE" if live else "ISOLATED"
    print(f"Cookie sync endpoint ({mode}): http://127.0.0.1:{endpoint.port}/cookie-sync", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await endpoint.stop()


def main(argv: list[str] | None = None) -> int:
    args: Any = parse_args(argv)
    temp_dir: Path | None = None
    if args.live:
        backup = backup_live_config()
        print(f"LIVE config backup: {backup}" if backup else "LIVE mode: no platform_config.yaml to back up")
    else:
        temp_dir = prepare_isolated_data()
        os.environ["DATA_PATH"] = str(temp_dir)
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{temp_dir / 'db' / 'database.db'}"
        print(f"ISOLATED data directory: {temp_dir}")
    try:
        asyncio.run(run_endpoint(8787, args.live))
    except KeyboardInterrupt:
        pass
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
