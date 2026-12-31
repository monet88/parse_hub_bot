from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import yaml
from easy_ai18n._parser import CallVisitor

ROOT = Path(__file__).resolve().parents[1]
IGNORED_PARTS = frozenset({".venv", "__pycache__", ".git", "test"})
TARGET_LOCALES = ("en-us.yaml", "vi-vn.yaml")


def find_missing_i18n_keys(root: Path = ROOT) -> list[tuple[str, str, str, str]]:
    """Return (locale_file, rel_path, md5_key, source_text) for missing static t_/_t keys."""
    locales = {
        name: yaml.safe_load((root / "i18n" / name).read_text(encoding="utf-8")) or {}
        for name in TARGET_LOCALES
    }
    missing: list[tuple[str, str, str, str]] = []
    for py_path in sorted(root.rglob("*.py")):
        if any(part in IGNORED_PARTS for part in py_path.parts):
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        visitor = CallVisitor(["t_", "_t"])
        visitor.visit(tree)
        rel = py_path.relative_to(root).as_posix()
        for node in visitor.nodes:
            if len(node.args) == 1 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                text = node.args[0].value
                key = hashlib.md5(text.encode("utf-8")).hexdigest()[:12]
                for locale_name, mapping in locales.items():
                    if key not in mapping:
                        missing.append((locale_name, rel, key, text))
    return missing


def main() -> int:
    missing = find_missing_i18n_keys()
    if not missing:
        print("==> i18n parity: OK", flush=True)
        return 0
    for locale_name, rel, key, text in missing:
        print(f"MISSING i18n/{locale_name}: {key} ({rel}) -> {text!r}", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
