from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(name: str, cmd: list[str], *, cwd: Path | None = None) -> bool:
    print(f"==> {name}", flush=True)
    result = subprocess.run(cmd, cwd=cwd or ROOT)
    if result.returncode != 0:
        print(f"FAILED: {name} (exit {result.returncode})", flush=True)
        return False
    return True


def main() -> int:
    node = shutil.which("node")
    if node is None:
        print("FAILED: node executable not found", flush=True)
        return 1
    steps: list[tuple[str, list[str], Path | None]] = [
        ("ruff", [sys.executable, "-m", "ruff", "check", "."], None),
        ("mypy", [sys.executable, "-m", "mypy", "."], None),
        ("pytest", [sys.executable, "-m", "pytest", "-q"], None),
        ("extension node tests", [node, "--test"], ROOT / "extension" / "cookie-sync"),
        ("compose contract", [sys.executable, str(ROOT / "scripts" / "check_compose.py")], None),
    ]
    for name, cmd, cwd in steps:
        if not run(name, cmd, cwd=cwd):
            return 1
    print("All checks passed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
