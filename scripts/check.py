from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_BANNED_UPSTREAM_TOKENS = ("MisakaSisters", "ParseHubot", "z-mio/parse_hub_bot")
_BRANDING_DIRS = ("plugins", "i18n")


def run(name: str, cmd: list[str], *, cwd: Path | None = None) -> bool:
    print(f"==> {name}", flush=True)
    result = subprocess.run(cmd, cwd=cwd or ROOT)
    if result.returncode != 0:
        print(f"FAILED: {name} (exit {result.returncode})", flush=True)
        return False
    return True


def check_uv_lock() -> bool:
    print("==> uv.lock schema", flush=True)
    lock_path = ROOT / "uv.lock"
    if not lock_path.exists():
        print("FAILED: uv.lock not found", flush=True)
        return False
    with lock_path.open(encoding="utf-8") as handle:
        first_line = handle.readline().strip()
    if first_line != "version = 1":
        print(f"FAILED: uv.lock must stay version = 1 (got {first_line!r})", flush=True)
        return False
    return True


def find_upstream_branding_leaks(root: Path = ROOT) -> list[str]:
    hits: list[str] = []
    for rel_dir in _BRANDING_DIRS:
        base = root / rel_dir
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in (".py", ".yaml", ".yml"):
                continue
            for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                for token in _BANNED_UPSTREAM_TOKENS:
                    if token in line:
                        rel = path.relative_to(root).as_posix()
                        hits.append(
                            f"{rel}:{line_no}: banned upstream token {token!r} "
                            "(replace with monet88/parse_hub_bot fork branding; see docs/agents/upstream-sync.md)"
                        )
    return hits


def check_fork_branding() -> bool:
    print("==> fork branding", flush=True)
    hits = find_upstream_branding_leaks(ROOT)
    if hits:
        for hit in hits:
            print(f"FAILED: {hit}", flush=True)
        return False
    return True


def main() -> int:
    node = shutil.which("node")
    if node is None:
        print("FAILED: node executable not found", flush=True)
        return 1
    static_ok = check_uv_lock()
    static_ok = check_fork_branding() and static_ok
    static_steps: list[tuple[str, list[str], Path | None]] = [
        ("ruff", [sys.executable, "-m", "ruff", "check", "."], None),
        ("mypy", [sys.executable, "-m", "mypy", "."], None),
    ]
    for name, cmd, cwd in static_steps:
        static_ok = run(name, cmd, cwd=cwd) and static_ok
    if not static_ok:
        return 1

    runtime_steps: list[tuple[str, list[str], Path | None]] = [
        ("pytest", [sys.executable, "-m", "pytest", "-q"], None),
        ("extension node tests", [node, "--test"], ROOT / "extension" / "cookie-sync"),
        ("compose contract", [sys.executable, str(ROOT / "scripts" / "check_compose.py")], None),
        ("i18n parity", [sys.executable, str(ROOT / "scripts" / "check_i18n.py")], None),
    ]
    for name, cmd, cwd in runtime_steps:
        if not run(name, cmd, cwd=cwd):
            return 1
    print("All checks passed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
