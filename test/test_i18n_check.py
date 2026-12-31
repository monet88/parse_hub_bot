from __future__ import annotations

from pathlib import Path

from scripts.check_i18n import find_missing_i18n_keys


def test_find_missing_i18n_keys_catches_untranslated_literal(tmp_path: Path) -> None:
    (tmp_path / "i18n").mkdir()
    (tmp_path / "i18n" / "en-us.yaml").write_text("{}\n", encoding="utf-8")
    (tmp_path / "i18n" / "vi-vn.yaml").write_text("{}\n", encoding="utf-8")
    (tmp_path / "sample.py").write_text('msg = t_("你好世界")\n', encoding="utf-8")

    missing = find_missing_i18n_keys(tmp_path)
    assert [(loc, rel, key) for loc, rel, key, _ in missing] == [
        ("en-us.yaml", "sample.py", "65396ee4aad0"),
        ("vi-vn.yaml", "sample.py", "65396ee4aad0"),
    ]
