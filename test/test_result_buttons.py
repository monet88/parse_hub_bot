from pathlib import Path

from yaml import safe_load

from plugins.parse.sender import build_result_markup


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
    assert build_result_markup(raw_url, None) is None
    assert build_result_markup(raw_url, "ftp://invalid.example/video.mp4") is None
    assert build_result_markup(raw_url, "https://scontent.example/" + "a" * 2100) is None


def test_docker_compose_uses_local_build_and_declares_volumes() -> None:
    compose = safe_load(Path("docker-compose.yaml").read_text(encoding="utf-8"))
    bot = compose["services"]["bot"]
    assert bot["build"] == "."
    assert "z-mio" not in str(bot.get("image", ""))
    assert set(compose["volumes"]) >= {"data", "logs"}
