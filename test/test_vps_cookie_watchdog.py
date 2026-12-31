from __future__ import annotations

from pathlib import Path

from scripts.vps_cookie_watchdog import compute_alert_transitions, load_env


def test_compute_alert_transitions_deduplicates_and_recovers() -> None:
    s1, exp1, rec1 = compute_alert_transitions(
        {"facebook": {"status": "expired"}, "instagram": {"status": "ok"}, "threads": {"status": "ok"}},
        {},
        100.0,
    )
    assert exp1 == ["facebook"]
    assert rec1 == []
    assert s1["facebook"]["alerted"] is True

    # Repeated expired stays deduplicated
    s2, exp2, rec2 = compute_alert_transitions(
        {"facebook": {"status": "expired"}, "instagram": {"status": "ok"}, "threads": {"status": "ok"}},
        s1,
        200.0,
    )
    assert exp2 == []
    assert rec2 == []
    assert s2["facebook"]["alerted"] is True

    # Transient errors neither trigger alerts nor clear existing alerted state
    s3, exp3, rec3 = compute_alert_transitions(
        {"facebook": {"status": "transient"}, "instagram": {"status": "transient"}, "threads": {"status": "ok"}},
        s2,
        300.0,
    )
    assert exp3 == []
    assert rec3 == []
    assert s3["facebook"]["alerted"] is True
    assert s3["instagram"]["alerted"] is False

    # Recovery clears alerted and emits recovery notice once
    s4, exp4, rec4 = compute_alert_transitions(
        {"facebook": {"status": "ok"}, "instagram": {"status": "ok"}, "threads": {"status": "ok"}},
        s3,
        400.0,
    )
    assert exp4 == []
    assert rec4 == ["facebook"]
    assert s4["facebook"]["alerted"] is False


def test_load_env_parses_token_and_admin_ids(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        '# comment\nBOT_TOKEN="123:abc"\nADMIN_IDS=111, 222\nIGNORED=foo\n',
        encoding="utf-8",
    )
    token, admins = load_env(env_file)
    assert token == "123:abc"
    assert admins == ["111", "222"]
