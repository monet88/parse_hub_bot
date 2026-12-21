from __future__ import annotations

import json
import plistlib
import re
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest

from scripts import build_ios_shortcut as bis


def _walk_attachments(obj: Any) -> list[tuple[str, dict[str, dict[str, Any]]]]:
    found: list[tuple[str, dict[str, dict[str, Any]]]] = []
    if isinstance(obj, dict):
        if obj.get("WFSerializationType") == "WFTextTokenString" and isinstance(obj.get("Value"), dict):
            val = obj["Value"]
            atts = val.get("attachmentsByRange")
            if isinstance(atts, dict):
                found.append((str(val.get("string", "")), atts))
        for child in obj.values():
            found.extend(_walk_attachments(child))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_walk_attachments(item))
    return found


def test_render_shortcut_xml_is_deterministic_and_secret_free() -> None:
    xml1 = bis.render_shortcut_xml()
    xml2 = bis.render_shortcut_xml()
    assert xml1 == xml2

    text = xml1.decode("utf-8")
    assert re.search(r"tail[0-9a-f]+\.ts\.net", text) is None
    assert bis.PLACEHOLDER_SERVER_URL in text
    assert bis.PLACEHOLDER_TOKEN in text


def test_import_questions_and_control_flow_and_utf16_offsets() -> None:
    plist = bis.build_shortcut_plist()
    actions = plist["WFWorkflowActions"]
    assert len(actions) == 75

    questions = plist["WFWorkflowImportQuestions"]
    assert len(questions) == 2

    server_q, token_q = questions
    assert server_q["ParameterKey"] == "WFTextActionText"
    assert token_q["ParameterKey"] == "WFTextActionText"
    assert (
        actions[server_q["ActionIndex"]]["WFWorkflowActionParameters"]["WFTextActionText"] == bis.PLACEHOLDER_SERVER_URL
    )
    assert actions[token_q["ActionIndex"]]["WFWorkflowActionParameters"]["WFTextActionText"] == bis.PLACEHOLDER_TOKEN

    # Control flow groups open (0) and close (2) must balance.
    open_groups: dict[str, int] = {}
    for act in actions:
        params = act.get("WFWorkflowActionParameters", {})
        gid = params.get("GroupingIdentifier")
        mode = params.get("WFControlFlowMode")
        if gid is not None and mode is not None:
            open_groups.setdefault(gid, 0)
            if mode == 0:
                open_groups[gid] += 1
            elif mode == 2:
                open_groups[gid] -= 1
    assert open_groups and all(v == 0 for v in open_groups.values())

    # Every WFTextTokenString attachment range must point at U+FFFC in UTF-16 code units.
    tokens = _walk_attachments(actions)
    assert tokens
    for raw_str, atts in tokens:
        utf16 = raw_str.encode("utf-16-le")
        for range_key in atts:
            pos_str, length_str = range_key.strip("{}").split(",")
            pos = int(pos_str)
            length = int(length_str)
            assert length == 1
            unit = utf16[pos * 2 : (pos + 1) * 2].decode("utf-16-le")
            assert unit == "\ufffc"


def test_verify_signed_shortcut_checks_magic_size_and_apple_cert() -> None:
    valid = b"AEA1" + b"\x00" * 100 + b"Apple Inc." + b"\x00" * 4000
    bis.verify_signed_shortcut(valid)

    with pytest.raises(ValueError, match="small"):
        bis.verify_signed_shortcut(b"AEA1" + b"Apple" + b"\x00" * 100)

    with pytest.raises(ValueError, match="magic"):
        bis.verify_signed_shortcut(b"bplist00" + b"Apple" + b"\x00" * 4200)

    with pytest.raises(ValueError, match="Apple"):
        bis.verify_signed_shortcut(b"AEA1" + b"\x00" * 4200)


class _FakeResp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self, amt: int | None = None) -> bytes:
        return self._body if amt is None else self._body[:amt]

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def test_sign_via_hubsign_legacy_and_api_key_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, dict[str, str], bytes]] = []
    signed_blob = b"AEA1" + b"\x00" * 64 + b"Apple Root CA" + b"\x00" * 4200

    def fake_urlopen(req: Any, timeout: float = 30.0) -> _FakeResp:
        captured.append((req.full_url, dict(req.headers), bytes(req.data)))
        return _FakeResp(signed_blob, status=200)

    monkeypatch.setattr(bis, "urlopen", fake_urlopen)
    xml_bytes = bis.render_shortcut_xml()

    out_legacy = bis.sign_via_hubsign(xml_bytes, name="ParseHubBot")
    assert out_legacy == signed_blob
    url1, headers1, body1 = captured[0]
    assert url1 == bis.HUBSIGN_LEGACY_URL
    parsed = json.loads(body1.decode("utf-8"))
    assert parsed["shortcutName"] == "ParseHubBot"
    assert parsed["shortcut"].startswith("<?xml")
    assert headers1["Origin"] == "https://routinehub.co"

    out_api = bis.sign_via_hubsign(xml_bytes, name="ParseHubBot", api_key="secret-rh-key")
    assert out_api == signed_blob
    url2, headers2, body2 = captured[1]
    assert url2 == bis.HUBSIGN_API_URL
    assert "multipart/form-data" in headers2["Content-type"]
    assert b'name="api_key"' in body2
    assert b'name="shortcut_file"' in body2


def test_sign_via_hubsign_redacts_api_key_in_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    class _FakeHTTPError(HTTPError):
        def read(self, amt: int | None = None) -> bytes:
            return b"bad key my-secret-rh-key-999"

    def raise_err(req: Any, timeout: float = 30.0) -> Any:
        nonlocal calls
        calls += 1
        raise _FakeHTTPError(req.full_url, 403, "Forbidden", hdrs={}, fp=None)  # type: ignore[arg-type]

    monkeypatch.setattr(bis, "urlopen", raise_err)
    with pytest.raises(RuntimeError) as exc_info:
        bis.sign_via_hubsign(b"<plist/>", api_key="my-secret-rh-key-999", retry_delay=0.0)
    assert calls == 1
    assert "my-secret-rh-key-999" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_sign_via_hubsign_timeout_raises_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def raise_timeout(req: Any, timeout: float = 60.0) -> Any:
        nonlocal calls
        calls += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr(bis, "urlopen", raise_timeout)
    with pytest.raises(RuntimeError, match="timeout"):
        bis.sign_via_hubsign(b"<plist/>", attempts=2, retry_delay=0.0)
    assert calls == 2


def test_sign_via_hubsign_retries_transient_timeout_and_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    signed_blob = b"AEA1" + b"\x00" * 64 + b"Apple Inc." + b"\x00" * 4200

    class _Fake502(HTTPError):
        def read(self, amt: int | None = None) -> bytes:
            return b"bad gateway"

    class _Fake401(HTTPError):
        def read(self, amt: int | None = None) -> bytes:
            return b"unauthorized"

    timeout_calls = 0

    def succeed_after_timeout(req: Any, timeout: float = 60.0) -> _FakeResp:
        nonlocal timeout_calls
        timeout_calls += 1
        if timeout_calls == 1:
            raise TimeoutError("first call timed out")
        return _FakeResp(signed_blob, status=200)

    monkeypatch.setattr(bis, "urlopen", succeed_after_timeout)
    assert bis.sign_via_hubsign(b"<plist/>", retry_delay=0.0) == signed_blob
    assert timeout_calls == 2

    gw_calls = 0

    def succeed_after_502(req: Any, timeout: float = 60.0) -> _FakeResp:
        nonlocal gw_calls
        gw_calls += 1
        if gw_calls == 1:
            raise _Fake502(req.full_url, 502, "Bad Gateway", hdrs={}, fp=None)  # type: ignore[arg-type]
        return _FakeResp(signed_blob, status=200)

    monkeypatch.setattr(bis, "urlopen", succeed_after_502)
    assert bis.sign_via_hubsign(b"<plist/>", retry_delay=0.0) == signed_blob
    assert gw_calls == 2

    auth_calls = 0

    def fail_401(req: Any, timeout: float = 60.0) -> Any:
        nonlocal auth_calls
        auth_calls += 1
        raise _Fake401(req.full_url, 401, "Unauthorized", hdrs={}, fp=None)  # type: ignore[arg-type]

    monkeypatch.setattr(bis, "urlopen", fail_401)
    with pytest.raises(RuntimeError, match="401"):
        bis.sign_via_hubsign(b"<plist/>", retry_delay=0.0)
    assert auth_calls == 1

    with pytest.raises(ValueError, match="attempts"):
        bis.sign_via_hubsign(b"<plist/>", attempts=0)


def test_cli_writes_valid_xml_without_signing(tmp_path: Path) -> None:
    out_xml = tmp_path / "ParseHubBot.xml"
    rc = bis.main(["--out", str(out_xml)])
    assert rc == 0
    assert out_xml.is_file()
    loaded = plistlib.loads(out_xml.read_bytes())
    assert len(loaded["WFWorkflowActions"]) == 75


def test_downloadurl_uses_token_string_and_show_headers() -> None:
    plist = bis.build_shortcut_plist()
    download_actions = [
        act
        for act in plist["WFWorkflowActions"]
        if act["WFWorkflowActionIdentifier"] == "is.workflow.actions.downloadurl"
    ]
    assert len(download_actions) == 3
    for act in download_actions:
        params = act["WFWorkflowActionParameters"]
        assert params["WFURL"]["WFSerializationType"] == "WFTextTokenString"
        assert params["WFURL"]["Value"]["string"] == "\ufffc"
        has_headers = bool((params.get("WFHTTPHeaders") or {}).get("Value", {}).get("WFDictionaryFieldValueItems"))
        assert params["ShowHeaders"] is has_headers


def test_completion_menu_offers_open_photos_and_done() -> None:
    actions = bis.build_shortcut_plist()["WFWorkflowActions"]
    menu_actions = [act for act in actions if act["WFWorkflowActionIdentifier"] == "is.workflow.actions.choosefrommenu"]
    assert [act["WFWorkflowActionParameters"]["WFControlFlowMode"] for act in menu_actions] == [0, 1, 1, 2]
    assert menu_actions[0]["WFWorkflowActionParameters"]["WFMenuItems"] == ["Open Photos", "Done"]
    assert [act["WFWorkflowActionParameters"]["WFMenuItemTitle"] for act in menu_actions[1:3]] == [
        "Open Photos",
        "Done",
    ]
    photos_urls = [
        act
        for act in actions
        if act["WFWorkflowActionIdentifier"] == "is.workflow.actions.url"
        and act["WFWorkflowActionParameters"].get("WFURLActionURL") == "photos-redirect://"
    ]
    assert len(photos_urls) == 1
    photos_uuid = photos_urls[0]["WFWorkflowActionParameters"]["UUID"]
    open_urls = [act for act in actions if act["WFWorkflowActionIdentifier"] == "is.workflow.actions.openurl"]
    assert any(
        act["WFWorkflowActionParameters"]["WFInput"]["Value"].get("OutputUUID") == photos_uuid for act in open_urls
    )


@pytest.mark.parametrize("bad_name", ["..", "../escape", "a/b", ".hidden"])
def test_cli_rejects_unsafe_shortcut_name(tmp_path: Path, bad_name: str) -> None:
    out_xml = tmp_path / "should_not_exist.xml"
    assert bis.main(["--name", bad_name, "--out", str(out_xml)]) == 2
    assert not out_xml.exists()


def test_sign_via_hubsign_rejects_newline_key_and_oversized_response(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="newlines"):
        bis.sign_via_hubsign(b"<plist/>", api_key="bad\r\nkey")

    oversized = b"AEA1" + b"\x00" * (bis.MAX_SIGNED_BYTES + 16)
    monkeypatch.setattr(bis, "urlopen", lambda req, timeout=60.0: _FakeResp(oversized, status=200))
    with pytest.raises(RuntimeError, match="exceeds"):
        bis.sign_via_hubsign(b"<plist/>")


def _collect_action_outputs(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        if obj.get("Type") == "ActionOutput":
            out_uuid = obj.get("OutputUUID")
            assert isinstance(out_uuid, str) and out_uuid
            found.append(out_uuid)
        for child in obj.values():
            found.extend(_collect_action_outputs(child))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_collect_action_outputs(item))
    return found


def test_shortcut_output_uuid_references_and_input_serialization() -> None:
    actions = bis.build_shortcut_plist()["WFWorkflowActions"]
    seen_uuids: set[str] = set()
    attachment_only_actions = {
        "is.workflow.actions.openurl",
        "is.workflow.actions.detect.dictionary",
        "is.workflow.actions.getvalueforkey",
        "is.workflow.actions.savetocameraroll",
    }

    for act in actions:
        params = act.get("WFWorkflowActionParameters", {})
        for out_uuid in _collect_action_outputs(params):
            assert out_uuid in seen_uuids, f"OutputUUID {out_uuid} referenced before definition"

        if act["WFWorkflowActionIdentifier"] in attachment_only_actions:
            assert params["WFInput"]["WFSerializationType"] == "WFTextTokenAttachment"

        own_uuid = params.get("UUID")
        if own_uuid is not None:
            assert isinstance(own_uuid, str) and own_uuid
            assert own_uuid not in seen_uuids, f"Duplicate action UUID {own_uuid}"
            seen_uuids.add(own_uuid)
