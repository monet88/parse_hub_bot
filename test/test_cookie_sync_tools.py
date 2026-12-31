from __future__ import annotations

from typing import Any

from scripts.check_compose import validate_compose, validate_vps_compose


def compose_data() -> dict[str, Any]:
    return {
        "services": {
            "bot": {
                "command": ["python", "bot.py", "--cookie-sync-bind-all", "--shortcut-bind-all"],
                "ports": [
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
                ],
                "environment": {"BOT_TOKEN": "placeholder"},
                "volumes": [
                    {"type": "volume", "source": "data", "target": "/app/data"},
                    {"type": "volume", "source": "logs", "target": "/app/logs"},
                ],
            }
        },
        "volumes": {"data": {}, "logs": {}},
    }


def test_validate_compose_accepts_expected_contract() -> None:
    assert validate_compose(compose_data()) == []


def test_validate_compose_rejects_public_port_and_cookie_env() -> None:
    data = compose_data()
    data["services"]["bot"]["ports"][0]["host_ip"] = "0.0.0.0"
    data["services"]["bot"]["environment"]["COOKIE_SYNC_TOKEN"] = "legacy"
    errors = validate_compose(data)
    assert any("127.0.0.1:8787:8787" in error for error in errors)
    assert any("COOKIE_SYNC_*" in error for error in errors)


def test_validate_compose_rejects_missing_shortcut_port_or_flag() -> None:
    data = compose_data()
    data["services"]["bot"]["ports"] = [data["services"]["bot"]["ports"][0]]
    data["services"]["bot"]["command"] = ["python", "bot.py", "--cookie-sync-bind-all"]
    errors = validate_compose(data)
    assert any("127.0.0.1:8788:8788" in error for error in errors)
    assert any("--shortcut-bind-all" in error for error in errors)


def test_validate_compose_accepts_documented_test_urls_from_env_file() -> None:
    data = compose_data()
    data["services"]["bot"]["environment"]["COOKIE_SYNC_TEST_URLS"] = (
        '{"facebook":"https://www.facebook.com/watch/?v=1"}'
    )
    assert validate_compose(data) == []


def vps_compose_data() -> dict[str, Any]:
    data = compose_data()
    data["services"]["bot"]["cpus"] = 1
    data["services"]["bot"]["mem_limit"] = "1572864000"
    return data


def test_validate_vps_compose_accepts_expected_contract() -> None:
    assert validate_vps_compose(vps_compose_data()) == []


def test_validate_vps_compose_rejects_tmpfs_gpu_and_missing_limits() -> None:
    data = compose_data()
    data["services"]["bot"]["tmpfs"] = ["/app/downloads:size=2G"]
    data["services"]["bot"]["deploy"] = {
        "resources": {"reservations": {"devices": [{"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}]}}
    }
    errors = validate_vps_compose(data)
    assert any("tmpfs" in error for error in errors)
    assert any("GPU" in error for error in errors)
    assert any("CPU and memory limits" in error for error in errors)
