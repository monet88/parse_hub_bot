"""Deterministic builder and HubSign signer for the ParseHubBot iOS Shortcut.

Generates a placeholder-only Apple Shortcut XML plist (safe for public CI/repo
releases with zero embedded secrets) and optionally signs it via RoutineHub's
HubSign service into an AEA1-wrapped `.shortcut` file importable on iOS 15+.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
NAMESPACE_UUID = uuid.UUID("7f3d5e9c-4a12-4b6d-8c3e-9a21f4b8c101")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_SIGNED_BYTES = 5 * 1024 * 1024

PLACEHOLDER_SERVER_URL = "https://YOUR_SERVER_URL"
PLACEHOLDER_TOKEN = "YOUR_TOKEN"

HUBSIGN_LEGACY_URL = "https://hubsign.routinehub.services/sign"
HUBSIGN_API_URL = "https://routinehub.co/api/v1/sign-shortcut"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_SIGN_ATTEMPTS = 2
DEFAULT_RETRY_DELAY_SECONDS = 3.0


def _uid(label: str) -> str:
    return str(uuid.uuid5(NAMESPACE_UUID, label)).upper()


def _tok_attach_output(out_uuid: str, out_name: str) -> dict[str, Any]:
    return {
        "Value": {
            "OutputUUID": out_uuid,
            "OutputName": out_name,
            "Type": "ActionOutput",
        },
        "WFSerializationType": "WFTextTokenAttachment",
    }


def _tok_attach_var(var_name: str) -> dict[str, Any]:
    return {
        "Value": {
            "Type": "Variable",
            "VariableName": var_name,
        },
        "WFSerializationType": "WFTextTokenAttachment",
    }


def _tok_string(parts: list[str | dict[str, Any]]) -> dict[str, Any]:
    rendered = ""
    attachments: dict[str, dict[str, Any]] = {}
    utf16_pos = 0
    for part in parts:
        if isinstance(part, str):
            rendered += part
            utf16_pos += len(part.encode("utf-16-le")) // 2
        else:
            rendered += "\ufffc"
            attachments[f"{{{utf16_pos}, 1}}"] = part
            utf16_pos += 1
    value: dict[str, Any] = {"string": rendered}
    if attachments:
        value["attachmentsByRange"] = attachments
    return {
        "Value": value,
        "WFSerializationType": "WFTextTokenString",
    }


def _var_ref(var_name: str) -> dict[str, Any]:
    return {"Type": "Variable", "VariableName": var_name}


def _out_ref(out_uuid: str, out_name: str) -> dict[str, Any]:
    return {"Type": "ActionOutput", "OutputUUID": out_uuid, "OutputName": out_name}


def _if_input_var(var_name: str) -> dict[str, Any]:
    return {
        "Type": "Variable",
        "Variable": _tok_attach_var(var_name),
    }


def _comment(text: str) -> dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.comment",
        "WFWorkflowActionParameters": {"WFCommentActionText": text},
    }


def _text_action(parts: str | list[str | dict[str, Any]], action_uuid: str | None = None) -> dict[str, Any]:
    text_value: str | dict[str, Any] = _tok_string(parts) if isinstance(parts, list) else parts
    params: dict[str, Any] = {"WFTextActionText": text_value}
    if action_uuid is not None:
        params["UUID"] = action_uuid
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.gettext",
        "WFWorkflowActionParameters": params,
    }


def _set_var(name: str, attach_dict: dict[str, Any]) -> dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.setvariable",
        "WFWorkflowActionParameters": {
            "WFVariableName": name,
            "WFInput": attach_dict,
        },
    }


def _url_action(parts: list[str | dict[str, Any]], action_uuid: str) -> dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.url",
        "WFWorkflowActionParameters": {
            "UUID": action_uuid,
            "WFURLActionURL": _tok_string(parts),
        },
    }


def _dict_item(key_str: str, val_token_str: dict[str, Any]) -> dict[str, Any]:
    return {
        "WFItemType": 0,
        "WFKey": _tok_string([key_str]),
        "WFValue": val_token_str,
    }


def _get_dict_value(key: str, input_attach: dict[str, Any], action_uuid: str) -> dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.getvalueforkey",
        "WFWorkflowActionParameters": {
            "UUID": action_uuid,
            "WFDictionaryKey": key,
            "WFGetDictionaryValueType": "Value",
            "WFInput": input_attach,
        },
    }


def _detect_dictionary(input_attach: dict[str, Any], action_uuid: str) -> dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.detect.dictionary",
        "WFWorkflowActionParameters": {
            "UUID": action_uuid,
            "WFInput": input_attach,
        },
    }


def _if_str(group_id: str, *, mode: int, condition: int = 4, target: str = "", var_name: str = "") -> dict[str, Any]:
    params: dict[str, Any] = {
        "GroupingIdentifier": group_id,
        "WFControlFlowMode": mode,
    }
    if mode == 0:
        params["WFCondition"] = condition
        if target:
            params["WFConditionalActionString"] = target
        params["WFInput"] = _if_input_var(var_name)
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
        "WFWorkflowActionParameters": params,
    }


def _show_alert(message_out_uuid: str) -> dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.alert",
        "WFWorkflowActionParameters": {
            "WFAlertActionTitle": "Download Failed",
            "WFAlertActionMessage": _tok_string([_out_ref(message_out_uuid, "Dictionary Value")]),
            "WFAlertActionCancelButtonShown": False,
        },
    }


def build_shortcut_plist() -> dict[str, Any]:
    """Build the complete, placeholder-only ParseHubBot iOS Shortcut plist dict."""
    actions: list[dict[str, Any]] = []

    actions.append(_comment("ParseHubBot iOS Shortcut — downloads photos and videos from Share Sheet or Clipboard."))
    actions.append(
        _comment(
            "Shortcuts generated by Shortcuts Playground.\n"
            "Configure ServerURL and Token below (issue tokens in Telegram via /admin -> Shortcut Tokens)."
        )
    )

    actions.append({"WFWorkflowActionIdentifier": "is.workflow.actions.handoff", "WFWorkflowActionParameters": {}})

    u_srv = _uid("text_server_url")
    idx_server = len(actions)
    actions.append(_text_action(PLACEHOLDER_SERVER_URL, u_srv))
    actions.append(_set_var("ServerURL", _tok_attach_output(u_srv, "Text")))

    u_tok = _uid("text_token")
    idx_token = len(actions)
    actions.append(_text_action(PLACEHOLDER_TOKEN, u_tok))
    actions.append(_set_var("Token", _tok_attach_output(u_tok, "Text")))

    u_submit_url = _uid("submit_url")
    actions.append(_url_action([_var_ref("ServerURL"), "/api/v1/jobs?wait=15"], u_submit_url))

    u_post = _uid("post_job")
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.downloadurl",
            "WFWorkflowActionParameters": {
                "UUID": u_post,
                "ShowHeaders": True,
                "WFURL": _tok_string([_out_ref(u_submit_url, "URL")]),
                "WFHTTPMethod": "POST",
                "WFHTTPBodyType": "JSON",
                "WFHTTPHeaders": {
                    "Value": {
                        "WFDictionaryFieldValueItems": [
                            _dict_item("Authorization", _tok_string(["Bearer ", _var_ref("Token")])),
                            _dict_item("Content-Type", _tok_string(["application/json"])),
                        ]
                    },
                    "WFSerializationType": "WFDictionaryFieldValue",
                },
                "WFJSONValues": {
                    "Value": {
                        "WFDictionaryFieldValueItems": [
                            _dict_item("text", _tok_string([{"Type": "ExtensionInput"}])),
                        ]
                    },
                    "WFSerializationType": "WFDictionaryFieldValue",
                },
            },
        }
    )

    u_dict1 = _uid("dict_job_1")
    actions.append(_detect_dictionary(_tok_attach_output(u_post, "Contents of URL"), u_dict1))
    actions.append(_set_var("Job", _tok_attach_output(u_dict1, "Dictionary")))

    u_get_jid = _uid("get_job_id")
    actions.append(_get_dict_value("job_id", _tok_attach_var("Job"), u_get_jid))
    u_txt_jid = _uid("txt_job_id")
    actions.append(_text_action([_out_ref(u_get_jid, "Dictionary Value")], u_txt_jid))
    actions.append(_set_var("JobId", _tok_attach_output(u_txt_jid, "Text")))

    u_get_st = _uid("get_status_1")
    actions.append(_get_dict_value("status", _tok_attach_var("Job"), u_get_st))
    u_txt_st = _uid("txt_status_1")
    actions.append(_text_action([_out_ref(u_get_st, "Dictionary Value")], u_txt_st))
    actions.append(_set_var("Status", _tok_attach_output(u_txt_st, "Text")))

    g_if_jid = _uid("if_job_id_empty")
    actions.append(
        _comment(
            "Check whether job_id was returned by the server:\n"
            "- Input uses JobId text from the initial response\n"
            "- On failure, reads message from Job and stops the shortcut"
        )
    )
    actions.append(_if_str(g_if_jid, mode=0, condition=101, var_name="JobId"))
    u_err1 = _uid("get_err_1")
    actions.append(_get_dict_value("message", _tok_attach_var("Job"), u_err1))
    actions.append(_show_alert(u_err1))
    actions.append({"WFWorkflowActionIdentifier": "is.workflow.actions.exit", "WFWorkflowActionParameters": {}})
    actions.append(_if_str(g_if_jid, mode=2))

    g_rep = _uid("repeat_poll")
    actions.append(
        _comment(
            "Poll job status up to 20 times while queued or running:\n"
            "- Loop checks Status variable against ready and failed\n"
            "- Waits 3 seconds and refreshes Job and Status"
        )
    )
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.count",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": g_rep,
                "WFControlFlowMode": 0,
                "WFRepeatCount": 20,
            },
        }
    )

    g_if_ready = _uid("if_not_ready")
    actions.append(_comment("Skip polling if Status is already ready:\n- Input uses Status variable"))
    actions.append(_if_str(g_if_ready, mode=0, condition=5, target="ready", var_name="Status"))

    g_if_failed = _uid("if_not_failed")
    actions.append(_comment("Skip polling if Status is already failed:\n- Input uses Status variable"))
    actions.append(_if_str(g_if_failed, mode=0, condition=5, target="failed", var_name="Status"))

    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.delay",
            "WFWorkflowActionParameters": {"WFDelayTime": 3},
        }
    )
    u_poll_url = _uid("poll_url")
    actions.append(_url_action([_var_ref("ServerURL"), "/api/v1/jobs/", _var_ref("JobId")], u_poll_url))
    u_poll = _uid("get_job_poll")
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.downloadurl",
            "WFWorkflowActionParameters": {
                "UUID": u_poll,
                "ShowHeaders": True,
                "WFURL": _tok_string([_out_ref(u_poll_url, "URL")]),
                "WFHTTPMethod": "GET",
                "WFHTTPHeaders": {
                    "Value": {
                        "WFDictionaryFieldValueItems": [
                            _dict_item("Authorization", _tok_string(["Bearer ", _var_ref("Token")])),
                        ]
                    },
                    "WFSerializationType": "WFDictionaryFieldValue",
                },
            },
        }
    )
    u_dict2 = _uid("dict_job_2")
    actions.append(_detect_dictionary(_tok_attach_output(u_poll, "Contents of URL"), u_dict2))
    actions.append(_set_var("Job", _tok_attach_output(u_dict2, "Dictionary")))

    u_get_st2 = _uid("get_status_2")
    actions.append(_get_dict_value("status", _tok_attach_var("Job"), u_get_st2))
    u_txt_st2 = _uid("txt_status_2")
    actions.append(_text_action([_out_ref(u_get_st2, "Dictionary Value")], u_txt_st2))
    actions.append(_set_var("Status", _tok_attach_output(u_txt_st2, "Text")))

    actions.append(_if_str(g_if_failed, mode=2))
    actions.append(_if_str(g_if_ready, mode=2))
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.count",
            "WFWorkflowActionParameters": {
                "UUID": _uid("repeat_poll_end"),
                "GroupingIdentifier": g_rep,
                "WFControlFlowMode": 2,
            },
        }
    )

    g_if_not_ready = _uid("if_post_poll_not_ready")
    actions.append(_comment("Verify job completed with ready status:\n- Input uses Status variable after polling loop"))
    actions.append(_if_str(g_if_not_ready, mode=0, condition=5, target="ready", var_name="Status"))
    u_err2 = _uid("get_err_2")
    actions.append(_get_dict_value("message", _tok_attach_var("Job"), u_err2))
    actions.append(_show_alert(u_err2))
    actions.append({"WFWorkflowActionIdentifier": "is.workflow.actions.exit", "WFWorkflowActionParameters": {}})
    actions.append(_if_str(g_if_not_ready, mode=2))

    u_items = _uid("get_items")
    actions.append(_get_dict_value("items", _tok_attach_var("Job"), u_items))
    actions.append(_set_var("Items", _tok_attach_output(u_items, "Dictionary Value")))

    u_count = _uid("count_items")
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.count",
            "WFWorkflowActionParameters": {
                "UUID": u_count,
                "WFCountType": "Items",
                "WFInput": _tok_attach_var("Items"),
                "Input": _tok_attach_var("Items"),
            },
        }
    )
    actions.append(_set_var("ItemCount", _tok_attach_output(u_count, "Count")))

    g_each = _uid("repeat_each_item")
    actions.append(
        _comment(
            "Save each downloaded item to Photos or open large files in Safari:\n"
            "- Iterates over Items list from Job\n"
            "- Uses ticket_download_path for one-time authenticated download"
        )
    )
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": g_each,
                "WFControlFlowMode": 0,
                "WFInput": _tok_attach_var("Items"),
            },
        }
    )

    u_tgt = _uid("get_save_target")
    actions.append(_get_dict_value("save_target", _tok_attach_var("Repeat Item"), u_tgt))
    u_txt_tgt = _uid("txt_save_target")
    actions.append(_text_action([_out_ref(u_tgt, "Dictionary Value")], u_txt_tgt))
    actions.append(_set_var("Target", _tok_attach_output(u_txt_tgt, "Text")))

    u_path = _uid("get_ticket_path")
    actions.append(_get_dict_value("ticket_download_path", _tok_attach_var("Repeat Item"), u_path))
    u_txt_path = _uid("txt_ticket_path")
    actions.append(_text_action([_out_ref(u_path, "Dictionary Value")], u_txt_path))
    actions.append(_set_var("DlPath", _tok_attach_output(u_txt_path, "Text")))

    u_dl_url = _uid("item_download_url")
    actions.append(_url_action([_var_ref("ServerURL"), _var_ref("DlPath")], u_dl_url))

    g_if_tgt = _uid("if_target_photos")
    actions.append(
        _comment(
            "Route item by save_target:\n"
            "- Input uses Target variable (photos or files)\n"
            "- Photos path downloads media and saves to Recents; Otherwise opens URL in Safari"
        )
    )
    actions.append(_if_str(g_if_tgt, mode=0, condition=4, target="photos", var_name="Target"))

    u_media = _uid("download_media")
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.downloadurl",
            "WFWorkflowActionParameters": {
                "UUID": u_media,
                "ShowHeaders": False,
                "WFURL": _tok_string([_out_ref(u_dl_url, "URL")]),
                "WFHTTPMethod": "GET",
            },
        }
    )
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.savetocameraroll",
            "WFWorkflowActionParameters": {
                "WFInput": _tok_attach_output(u_media, "Contents of URL"),
            },
        }
    )
    actions.append(_if_str(g_if_tgt, mode=1))
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.openurl",
            "WFWorkflowActionParameters": {
                "WFInput": _tok_attach_output(u_dl_url, "URL"),
            },
        }
    )
    actions.append(_if_str(g_if_tgt, mode=2))
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "UUID": _uid("repeat_each_end"),
                "GroupingIdentifier": g_each,
                "WFControlFlowMode": 2,
            },
        }
    )

    g_menu = _uid("menu_after_save")
    u_photos_url = _uid("photos_redirect_url")
    actions.append(
        _comment(
            "Ask whether to open Photos after saving:\n"
            "- Prompt displays ItemCount saved by the loop above\n"
            "- Open Photos opens photos-redirect://; Done finishes without leaving the current app"
        )
    )
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.choosefrommenu",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": g_menu,
                "WFControlFlowMode": 0,
                "WFMenuItems": ["Open Photos", "Done"],
                "WFMenuPrompt": _tok_string(["Saved ", _var_ref("ItemCount"), " item(s)."]),
            },
        }
    )
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.choosefrommenu",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": g_menu,
                "WFControlFlowMode": 1,
                "WFMenuItemTitle": "Open Photos",
            },
        }
    )
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.url",
            "WFWorkflowActionParameters": {
                "UUID": u_photos_url,
                "WFURLActionURL": "photos-redirect://",
            },
        }
    )
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.openurl",
            "WFWorkflowActionParameters": {
                "WFInput": _tok_attach_output(u_photos_url, "URL"),
            },
        }
    )
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.choosefrommenu",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": g_menu,
                "WFControlFlowMode": 1,
                "WFMenuItemTitle": "Done",
            },
        }
    )
    actions.append({"WFWorkflowActionIdentifier": "is.workflow.actions.nothing", "WFWorkflowActionParameters": {}})
    actions.append(
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.choosefrommenu",
            "WFWorkflowActionParameters": {
                "UUID": _uid("menu_done_end"),
                "GroupingIdentifier": g_menu,
                "WFControlFlowMode": 2,
            },
        }
    )

    return {
        "WFWorkflowActions": actions,
        "WFWorkflowClientVersion": "2700.0.4",
        "WFWorkflowHasOutputFallback": False,
        "WFWorkflowHasShortcutInputVariables": True,
        "WFWorkflowIcon": {
            "WFWorkflowIconGlyphNumber": 59693,
            "WFWorkflowIconStartColor": 463140863,
        },
        "WFWorkflowImportQuestions": [
            {
                "ActionIndex": idx_server,
                "Category": "Parameter",
                "DefaultValue": "",
                "ParameterKey": "WFTextActionText",
                "Text": "Server URL (e.g. https://node.tailnet.ts.net, no trailing slash)",
            },
            {
                "ActionIndex": idx_token,
                "Category": "Parameter",
                "DefaultValue": "",
                "ParameterKey": "WFTextActionText",
                "Text": "Bearer Token (created in Telegram via /admin -> Shortcut Tokens)",
            },
        ],
        "WFWorkflowInputContentItemClasses": [
            "WFURLContentItem",
            "WFStringContentItem",
            "WFRichTextContentItem",
            "WFSafariWebPageContentItem",
        ],
        "WFWorkflowMinimumClientVersion": 1113,
        "WFWorkflowMinimumClientVersionString": "1113",
        "WFWorkflowNoInputBehavior": {
            "Name": "WFWorkflowNoInputBehaviorGetClipboard",
            "Parameters": {},
        },
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowTypes": ["ActionExtension"],
    }


def render_shortcut_xml() -> bytes:
    """Serialize the ParseHubBot shortcut plist as UTF-8 XML bytes."""
    return plistlib.dumps(build_shortcut_plist(), fmt=plistlib.FMT_XML)


def verify_signed_shortcut(data: bytes) -> None:
    """Validate that signed bytes form a non-empty AEA1 container with Apple certs."""
    if len(data) < 4096:
        raise ValueError(f"Signed shortcut unexpectedly small ({len(data)} bytes)")
    if data[:4] != b"AEA1":
        raise ValueError(f"Invalid signed shortcut magic header: {data[:4]!r}")
    if b"Apple" not in data[:4096]:
        raise ValueError("Signed AEA1 container header missing Apple certificate chain")


def _multipart_sign_body(xml_bytes: bytes, *, name: str, api_key: str) -> tuple[bytes, str]:
    boundary = f"----ParseHubBotBoundary{uuid.uuid4().hex}"
    crlf = b"\r\n"
    safe_name = name.replace('"', "").replace("\r", "").replace("\n", "")
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="shortcut_name"\r\n\r\n{safe_name}\r\n'.encode(),
        f'--{boundary}\r\nContent-Disposition: form-data; name="api_key"\r\n\r\n{api_key}\r\n'.encode(),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="shortcut_file"; '
            f'filename="{safe_name}.shortcut"\r\nContent-Type: application/x-plist\r\n\r\n'
        ).encode()
        + xml_bytes
        + crlf,
        f"--{boundary}--\r\n".encode(),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def sign_via_hubsign(
    xml_bytes: bytes,
    *,
    name: str = "ParseHubBot",
    api_key: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    attempts: int = DEFAULT_SIGN_ATTEMPTS,
    retry_delay: float = DEFAULT_RETRY_DELAY_SECONDS,
) -> bytes:
    """Sign an unsigned XML shortcut plist using RoutineHub HubSign."""
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    clean_key = (api_key or "").strip()
    if "\r" in clean_key or "\n" in clean_key:
        raise ValueError("ROUTINEHUB_API_KEY must not contain newlines")
    if clean_key:
        body, content_type = _multipart_sign_body(xml_bytes, name=name, api_key=clean_key)
        target_url = HUBSIGN_API_URL
        headers = {
            "Content-Type": content_type,
            "User-Agent": "cherri/1.0",
        }
    else:
        body = json.dumps({"shortcutName": name, "shortcut": xml_bytes.decode("utf-8")}).encode("utf-8")
        target_url = HUBSIGN_LEGACY_URL
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "cherri/1.0",
            "Origin": "https://routinehub.co",
            "Referer": "https://routinehub.co/",
        }

    req = Request(target_url, data=body, headers=headers, method="POST")
    status = 200
    signed = b""
    for attempt in range(1, attempts + 1):
        try:
            with urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                signed = bytes(resp.read(MAX_SIGNED_BYTES + 1))
            break
        except HTTPError as exc:
            snippet = exc.read(256).decode("utf-8", errors="replace").strip()
            msg = f"HubSign HTTP {exc.code} ({exc.reason}): {snippet}"
            if clean_key:
                msg = msg.replace(clean_key, "[REDACTED]")
            if (exc.code >= 500 or exc.code == 429) and attempt < attempts:
                if retry_delay > 0:
                    time.sleep(retry_delay * attempt)
                continue
            raise RuntimeError(msg) from exc
        except URLError as exc:
            msg = f"HubSign network error: {exc.reason}"
            if clean_key:
                msg = msg.replace(clean_key, "[REDACTED]")
            if attempt < attempts:
                if retry_delay > 0:
                    time.sleep(retry_delay * attempt)
                continue
            raise RuntimeError(msg) from exc
        except TimeoutError as exc:
            if attempt < attempts:
                if retry_delay > 0:
                    time.sleep(retry_delay * attempt)
                continue
            raise RuntimeError(f"HubSign timeout error: {exc}") from exc

    if status != 200:
        raise RuntimeError(f"HubSign returned unexpected HTTP {status}")
    if len(signed) > MAX_SIGNED_BYTES:
        raise RuntimeError(f"HubSign response exceeds {MAX_SIGNED_BYTES} byte limit")
    try:
        verify_signed_shortcut(signed)
    except ValueError as exc:
        raise RuntimeError(f"HubSign verification failed: {exc}") from exc
    return signed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and optionally HubSign the ParseHubBot iOS Shortcut.")
    parser.add_argument("--name", default="ParseHubBot", help="Shortcut display name (default: ParseHubBot).")
    parser.add_argument("--sign", action="store_true", help="Sign via HubSign and verify AEA1 container.")
    parser.add_argument("--out", type=Path, default=None, help="Output file path (.shortcut or .xml).")
    parser.add_argument("--xml-out", type=Path, default=None, help="Optional path to also write unsigned XML.")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS:.0f}).",
    )
    args = parser.parse_args(argv)
    if not NAME_RE.fullmatch(args.name):
        print(f"Invalid --name: {args.name!r} (expected {NAME_RE.pattern})", file=sys.stderr)
        return 2

    xml_bytes = render_shortcut_xml()
    out_path: Path = args.out or (ROOT / "dist" / (f"{args.name}.shortcut" if args.sign else f"{args.name}.xml"))

    if args.xml_out is not None:
        args.xml_out.parent.mkdir(parents=True, exist_ok=True)
        args.xml_out.write_bytes(xml_bytes)
        print(f"Wrote unsigned XML: {args.xml_out} ({len(xml_bytes)} bytes)")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.sign:
        api_key = os.environ.get("ROUTINEHUB_API_KEY") or None
        signed_bytes = sign_via_hubsign(xml_bytes, name=args.name, api_key=api_key, timeout=args.timeout)
        out_path.write_bytes(signed_bytes)
        print(f"Wrote AEA1-signed shortcut: {out_path} ({len(signed_bytes)} bytes)")
    else:
        out_path.write_bytes(xml_bytes)
        print(f"Wrote unsigned XML shortcut: {out_path} ({len(xml_bytes)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
