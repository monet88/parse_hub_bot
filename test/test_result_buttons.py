import time
from pathlib import Path

from yaml import safe_load

from plugins.parse.sender import _direct_url_expires_at, build_result_markup


def test_build_result_markup_has_download_and_source_buttons() -> None:
    raw_url = "https://www.facebook.com/reel/1026774603284106"
    direct_url = "https://scontent.example/video.mp4?token=abc"
    markup = build_result_markup(raw_url, direct_url)
    assert markup is not None
    row = markup.inline_keyboard[0]
    assert [button.text for button in row] == ["Tải chất lượng cao nhất", "URL gốc"]
    assert row[0].url == direct_url
    assert row[0].callback_data is None
    assert row[1].url == raw_url
    for invalid_direct in (None, "ftp://invalid.example/video.mp4", "https://scontent.example/" + "a" * 2100):
        fallback = build_result_markup(raw_url, invalid_direct)
        assert fallback is not None
        assert [(b.text, b.url) for b in fallback.inline_keyboard[0]] == [("URL gốc", raw_url)]

    direct_only = build_result_markup("BV1xx411c7mD", direct_url)
    assert direct_only is not None
    assert [(b.text, b.url) for b in direct_only.inline_keyboard[0]] == [("Tải chất lượng cao nhất", direct_url)]
    assert build_result_markup("BV1xx411c7mD", None) is None


def test_docker_compose_uses_local_build_and_declares_volumes() -> None:
    compose = safe_load((Path(__file__).resolve().parents[1] / "docker-compose.yaml").read_text(encoding="utf-8"))
    bot = compose["services"]["bot"]
    assert bot["build"] == "."
    assert "z-mio" not in str(bot.get("image", ""))
    assert set(compose["volumes"]) >= {"data", "logs"}


def test_direct_url_expires_at_does_not_extend_already_expired_urls() -> None:
    past_ts = int(time.time()) - 3600
    expired = _direct_url_expires_at(f"https://scontent.example/v.mp4?oe={past_ts:x}")
    assert expired is not None
    assert expired <= time.time()

    future_ts = int(time.time()) + 3600
    valid = _direct_url_expires_at(f"https://scontent.example/v.mp4?expires={future_ts}")
    assert valid == float(future_ts)

    far_future = int(time.time()) + 30 * 24 * 3600
    clamped = _direct_url_expires_at(f"https://scontent.example/v.mp4?expires={far_future}")
    assert clamped is not None
    assert abs(clamped - (time.time() + 7 * 24 * 3600)) < 5

    fallback = _direct_url_expires_at("https://scontent.example/v.mp4")
    assert fallback is not None
    assert abs(fallback - (time.time() + 6 * 3600)) < 5
