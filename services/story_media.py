from __future__ import annotations

import asyncio
import ipaddress
import os
import subprocess
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx
from parsehub.errors import DownloadError, ParseError
from parsehub.utils.helpers import UA

from log import logger
from services.gallery_media import (
    _drain_stream,
    _rmtree_shielded,
    _safe_unlink,
    _terminate_process_tree,
    _track_cleanup_task,
)
from utils.media_processing_unit import CPU_H264_VIDEO_ARGS, NVENC_HEVC_VIDEO_ARGS
from utils.redaction import redact_secrets

logger = logger.bind(name="StoryMedia")

MAX_MPD_BYTES = 512 * 1024
MAX_CDN_FILE_BYTES = 500 * 1024 * 1024
MAX_CDN_REDIRECT_HOPS = 5
CDN_CHUNK_SIZE = 65536
DEFAULT_CDN_TIMEOUT = 60.0
DEFAULT_FFMPEG_TIMEOUT = 180.0
DEFAULT_FFMPEG_WAIT_TIMEOUT = 10.0

CDN_DOMAIN_SUFFIXES: frozenset[str] = frozenset(
    {
        "fbcdn.net",
        "fbsbx.com",
        "cdninstagram.com",
    }
)

_DISALLOWED_CDN_QUERY_PARAMS = frozenset({"bytestart", "byteend"})
_EIGHT_BIT_H264_PREFIXES = ("avc1.42", "avc1.4d", "avc1.64")
_H264_PREFIXES = ("avc1", "avc3")
_VIDEO_CODEC_PREFIXES = ("avc1", "avc3", "hev1", "hvc1", "vp09", "vp9", "av01")
_AUDIO_CODEC_PREFIXES = ("mp4a", "opus", "ac-3", "ec-3", "vorbis")
_STRIPPED_CDN_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization"})


@dataclass(frozen=True)
class DashRepresentation:
    url: str
    mime_type: str
    codecs: str
    width: int
    height: int
    bandwidth: int
    is_video: bool
    is_audio: bool
    is_8bit_h264: bool
    is_aac: bool


@dataclass(frozen=True)
class DashSelection:
    video: DashRepresentation
    audio: DashRepresentation | None


def is_ip_or_private_host(host: str) -> bool:
    """Return True if host is empty, localhost, or any IPv4/IPv6 literal."""
    clean = (host or "").strip().lower().rstrip(".")
    if not clean:
        return True
    if clean == "localhost" or clean.endswith(".localhost"):
        return True
    candidate = clean[1:-1] if clean.startswith("[") and clean.endswith("]") else clean
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return False
    # Reject all IP literals (including loopback, RFC1918/private, link-local, reserved, and public IPs).
    return True


def host_matches_suffixes(host: str, suffixes: frozenset[str], *, require_subdomain: bool = False) -> bool:
    clean = (host or "").strip().lower().rstrip(".")
    if not clean or clean.startswith(".") or ".." in clean:
        return False
    for raw_suffix in suffixes:
        suffix = raw_suffix.strip().lower().lstrip("*").lstrip(".").rstrip(".")
        if not suffix:
            continue
        if require_subdomain:
            if clean.endswith(f".{suffix}"):
                return True
        elif clean == suffix or clean.endswith(f".{suffix}"):
            return True
    return False


def is_allowed_cdn_url(
    url: str,
    *,
    allow_byte_range: bool = False,
    allowed_suffixes: frozenset[str] = CDN_DOMAIN_SUFFIXES,
) -> bool:
    """Validate that a CDN media URL is HTTPS, non-IP, on an allowed CDN domain, and without byte-range params."""
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    if port not in (None, 443):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if is_ip_or_private_host(host):
        return False
    if not host_matches_suffixes(host, allowed_suffixes, require_subdomain=True):
        return False
    if not allow_byte_range and parts.query:
        query_keys = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
        if query_keys & _DISALLOWED_CDN_QUERY_PARAMS:
            return False
    return True


def validate_cdn_url(
    url: str,
    *,
    allow_byte_range: bool = False,
    allowed_suffixes: frozenset[str] = CDN_DOMAIN_SUFFIXES,
) -> str:
    if not is_allowed_cdn_url(url, allow_byte_range=allow_byte_range, allowed_suffixes=allowed_suffixes):
        raise DownloadError("Rejected disallowed CDN media URL")
    return url


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[1] if "}" in tag else tag


def _elem_attrs(elem: ET.Element) -> dict[str, str]:
    return {_local_name(k): v for k, v in elem.attrib.items()}


def _direct_children(elem: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in elem if _local_name(child.tag) == name]


def _has_disallowed_segment_container(elem: ET.Element) -> bool:
    return any(_local_name(child.tag) in ("SegmentTemplate", "SegmentList") for child in elem)


def _resolve_base_url(elem: ET.Element, parent_base: str) -> str:
    current = parent_base
    for child in _direct_children(elem, "BaseURL"):
        text = (child.text or "").strip()
        if text:
            current = urljoin(current, text) if current else text
            break
    return current


def _safe_non_negative_int(value: str | None) -> int:
    if not value:
        return 0
    try:
        parsed = int(value.strip())
    except ValueError:
        return 0
    return max(0, parsed)


def _codec_tokens(codecs: str) -> list[str]:
    return [token.strip().lower() for token in codecs.split(",") if token.strip()]


def _is_8bit_h264(codecs: str) -> bool:
    return any(token.startswith(_EIGHT_BIT_H264_PREFIXES) for token in _codec_tokens(codecs))


def _is_h264(codecs: str) -> bool:
    return any(token.startswith(_H264_PREFIXES) for token in _codec_tokens(codecs))


def _is_aac_audio(codecs: str, mime_type: str) -> bool:
    tokens = _codec_tokens(codecs)
    if tokens:
        return any(token.startswith("mp4a") for token in tokens)
    return mime_type.strip().lower().split(";", 1)[0] == "audio/mp4"


def _video_rank(rep: DashRepresentation) -> tuple[int, int, int, int]:
    if rep.is_8bit_h264:
        tier = 2
    elif _is_h264(rep.codecs):
        tier = 1
    else:
        tier = 0
    return (tier, rep.width * rep.height, max(rep.width, rep.height), rep.bandwidth)


def _audio_rank(rep: DashRepresentation) -> tuple[int, int]:
    return (1 if rep.is_aac else 0, rep.bandwidth)


def parse_dash_mpd(
    mpd_xml: str | bytes,
    *,
    allowed_suffixes: frozenset[str] = CDN_DOMAIN_SUFFIXES,
) -> DashSelection:
    """Parse a DASH MPD manifest and select the best video and optional audio representations."""
    if isinstance(mpd_xml, bytes):
        if len(mpd_xml) > MAX_MPD_BYTES:
            raise ParseError("DASH MPD exceeds 512 KiB size limit")
        xml_text = mpd_xml.decode("utf-8", errors="replace")
    else:
        if len(mpd_xml.encode("utf-8")) > MAX_MPD_BYTES:
            raise ParseError("DASH MPD exceeds 512 KiB size limit")
        xml_text = mpd_xml

    lowered = xml_text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise ParseError("DASH MPD contains disallowed XML declaration")

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ParseError("Invalid DASH MPD XML") from exc

    mpd_base = _resolve_base_url(root, "")
    periods = _direct_children(root, "Period")
    containers: list[tuple[ET.Element, str]] = (
        [(period, _resolve_base_url(period, mpd_base)) for period in periods] if periods else [(root, mpd_base)]
    )

    videos: list[DashRepresentation] = []
    audios: list[DashRepresentation] = []

    for container, container_base in containers:
        if _has_disallowed_segment_container(container):
            continue
        for adaptation_set in _direct_children(container, "AdaptationSet"):
            if _has_disallowed_segment_container(adaptation_set):
                continue
            as_attrs = _elem_attrs(adaptation_set)
            as_base = _resolve_base_url(adaptation_set, container_base)
            as_content_type = as_attrs.get("contentType", "").strip().lower()
            as_mime = as_attrs.get("mimeType", "").strip().lower()
            as_codecs = as_attrs.get("codecs", "").strip()
            as_width = _safe_non_negative_int(as_attrs.get("width"))
            as_height = _safe_non_negative_int(as_attrs.get("height"))

            for rep in _direct_children(adaptation_set, "Representation"):
                if _has_disallowed_segment_container(rep):
                    continue
                rep_url = _resolve_base_url(rep, as_base)
                if not is_allowed_cdn_url(rep_url, allowed_suffixes=allowed_suffixes):
                    continue

                rep_attrs = _elem_attrs(rep)
                mime_type = rep_attrs.get("mimeType", "").strip().lower() or as_mime
                codecs = rep_attrs.get("codecs", "").strip() or as_codecs
                width = _safe_non_negative_int(rep_attrs.get("width")) or as_width
                height = _safe_non_negative_int(rep_attrs.get("height")) or as_height
                bandwidth = _safe_non_negative_int(rep_attrs.get("bandwidth"))

                tokens = _codec_tokens(codecs)
                is_video = (
                    as_content_type == "video"
                    or mime_type.startswith("video/")
                    or (
                        not mime_type
                        and (width > 0 or height > 0 or any(t.startswith(_VIDEO_CODEC_PREFIXES) for t in tokens))
                    )
                )
                is_audio = (
                    not is_video
                    and (
                        as_content_type == "audio"
                        or mime_type.startswith("audio/")
                        or any(t.startswith(_AUDIO_CODEC_PREFIXES) for t in tokens)
                    )
                )
                if not is_video and not is_audio:
                    continue

                entry = DashRepresentation(
                    url=rep_url,
                    mime_type=mime_type,
                    codecs=codecs,
                    width=width,
                    height=height,
                    bandwidth=bandwidth,
                    is_video=is_video,
                    is_audio=is_audio,
                    is_8bit_h264=_is_8bit_h264(codecs) if is_video else False,
                    is_aac=_is_aac_audio(codecs, mime_type) if is_audio else False,
                )
                if is_video:
                    videos.append(entry)
                else:
                    audios.append(entry)

    if not videos:
        raise ParseError("No valid video representation found in DASH MPD")

    best_video = max(videos, key=_video_rank)
    best_audio = max(audios, key=_audio_rank) if audios else None
    return DashSelection(video=best_video, audio=best_audio)


def _write_chunk_sync(file_obj: Any, chunk: bytes) -> None:
    file_obj.write(chunk)


async def download_cdn_file(
    url: str,
    dest_path: Path,
    *,
    proxy: str | None = None,
    max_bytes: int = MAX_CDN_FILE_BYTES,
    timeout: float = DEFAULT_CDN_TIMEOUT,
    headers: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    allow_byte_range: bool = False,
    allowed_suffixes: frozenset[str] = CDN_DOMAIN_SUFFIXES,
) -> Path:
    """Download a CDN media file without cookies, validating every redirect hop against the CDN allowlist."""
    current = validate_cdn_url(url, allow_byte_range=allow_byte_range, allowed_suffixes=allowed_suffixes)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    req_headers: dict[str, str] = {"User-Agent": UA}
    if headers:
        for key, value in headers.items():
            if key.lower() not in _STRIPPED_CDN_HEADERS:
                req_headers[key] = value

    tmp_path = dest.parent / f".tmp_cdn_{uuid.uuid4().hex[:8]}{dest.suffix or '.bin'}"
    visited: set[str] = set()
    hops = 0

    try:
        async with httpx.AsyncClient(
            proxy=proxy,
            follow_redirects=False,
            timeout=timeout,
            headers=req_headers,
            transport=transport,
        ) as client:
            while True:
                visit_key = current.split("#", 1)[0]
                if visit_key in visited:
                    raise DownloadError("CDN redirect loop detected")
                visited.add(visit_key)
                client.cookies.clear()

                try:
                    async with client.stream("GET", current) as response:
                        status_code = response.status_code
                        if status_code in (301, 302, 303, 307, 308):
                            location = response.headers.get("location")
                            if not location:
                                raise DownloadError("CDN redirect missing Location header")
                            next_url = urljoin(current, location)
                            validate_cdn_url(
                                next_url,
                                allow_byte_range=allow_byte_range,
                                allowed_suffixes=allowed_suffixes,
                            )
                            hops += 1
                            if hops > MAX_CDN_REDIRECT_HOPS:
                                raise DownloadError("CDN redirect limit exceeded")
                            current = next_url
                            continue

                        if status_code >= 400:
                            raise DownloadError(f"CDN download failed (HTTP {status_code})")

                        content_length = response.headers.get("content-length")
                        if content_length is not None:
                            try:
                                if int(content_length) > max_bytes:
                                    raise DownloadError("CDN file exceeds maximum allowed size")
                            except ValueError:
                                pass

                        total_bytes = 0
                        with open(tmp_path, "wb") as out_file:
                            async for chunk in response.aiter_bytes(chunk_size=CDN_CHUNK_SIZE):
                                total_bytes += len(chunk)
                                if total_bytes > max_bytes:
                                    raise DownloadError("CDN file exceeds maximum allowed size")
                                write_task = asyncio.create_task(asyncio.to_thread(_write_chunk_sync, out_file, chunk))
                                try:
                                    await asyncio.shield(write_task)
                                except asyncio.CancelledError:
                                    with suppress(Exception):
                                        await write_task
                                    raise

                        if total_bytes == 0:
                            raise DownloadError("CDN returned empty response")
                        break
                except httpx.HTTPError as exc:
                    raise DownloadError("CDN download network error") from exc

        os.replace(tmp_path, dest)
        return dest
    except BaseException:
        _safe_unlink(tmp_path)
        raise


def build_ffmpeg_mux_cmd(
    video_path: Path,
    output_path: Path,
    *,
    audio_path: Path | None = None,
    video_is_8bit_h264: bool = True,
    audio_is_aac: bool = True,
    use_nvenc: bool = False,
) -> list[str]:
    """Build a hardened local-only ffmpeg mux/transcode command."""
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-protocol_whitelist",
        "file",
        "-nostats",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
    ]
    if audio_path is not None:
        cmd.extend(["-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0"])
    else:
        cmd.extend(["-map", "0:v:0"])

    if video_is_8bit_h264:
        if audio_path is None:
            cmd.extend(["-c:v", "copy", "-an"])
        elif audio_is_aac:
            cmd.extend(["-c", "copy"])
        else:
            cmd.extend(["-c:v", "copy", "-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.extend(NVENC_HEVC_VIDEO_ARGS if use_nvenc else CPU_H264_VIDEO_ARGS)
        if audio_path is None:
            cmd.append("-an")
        elif use_nvenc and audio_is_aac:
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])

    cmd.extend(["-movflags", "+faststart", "-y", str(output_path)])
    return cmd


async def _run_ffmpeg_mux_once(
    cmd: list[str],
    *,
    output_path: Path,
    label: str,
    timeout: float,
    wait_timeout: float,
) -> None:
    kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.DEVNULL,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
    else:
        kwargs["start_new_session"] = True

    proc: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[bytes] | None = None

    try:
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        except OSError as exc:
            logger.warning(f"Failed to execute ffmpeg: {redact_secrets(exc)}")
            raise DownloadError("Failed to execute ffmpeg") from exc

        stderr_task = asyncio.create_task(_drain_stream(proc.stderr, max_bytes=4096))
        try:
            await asyncio.wait_for(asyncio.gather(proc.wait(), stderr_task), timeout=timeout)
        except TimeoutError:
            raise DownloadError(f"ffmpeg mux timed out after {timeout}s") from None

        stderr_bytes = await stderr_task
        if proc.returncode != 0:
            detail = stderr_bytes.decode("utf-8", errors="replace").strip()[-300:]
            if detail:
                logger.warning(f"ffmpeg mux failed (code={proc.returncode}): {redact_secrets(detail)}")
            raise DownloadError(f"ffmpeg mux failed (code={proc.returncode})")
        if not output_path.exists() or output_path.stat().st_size == 0:
            raise DownloadError("ffmpeg produced empty MP4 output")
    finally:
        cancelled_exc: asyncio.CancelledError | None = None
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
        if proc is not None and proc.returncode is None:
            term_task = _track_cleanup_task(
                asyncio.create_task(_terminate_process_tree(proc)),
                label=f"terminate_ffmpeg({label})",
            )
            try:
                await asyncio.shield(term_task)
            except asyncio.CancelledError as exc:
                cancelled_exc = exc
                with suppress(ProcessLookupError, OSError):
                    proc.kill()
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=wait_timeout)
                except asyncio.CancelledError as exc:
                    if cancelled_exc is None:
                        cancelled_exc = exc
                except Exception:
                    pass
        if stderr_task is not None:
            try:
                await asyncio.gather(stderr_task, return_exceptions=True)
            except asyncio.CancelledError as exc:
                if cancelled_exc is None:
                    cancelled_exc = exc
        if cancelled_exc is not None:
            raise cancelled_exc


async def mux_dash_streams(
    video_path: Path,
    output_path: Path,
    *,
    audio_path: Path | None = None,
    video_is_8bit_h264: bool = True,
    audio_is_aac: bool = True,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
    wait_timeout: float = DEFAULT_FFMPEG_WAIT_TIMEOUT,
) -> Path:
    """Mux local video (and optional audio) streams via ffmpeg with process-tree & temp-dir cleanup."""
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    work_dir = dest.parent / f".tmp_mux_{uuid.uuid4().hex[:8]}"
    work_dir.mkdir(parents=True, exist_ok=True)
    tmp_out = work_dir / "muxed.mp4"
    v_path = Path(video_path)
    a_path = Path(audio_path) if audio_path is not None else None

    try:
        if video_is_8bit_h264:
            cmd = build_ffmpeg_mux_cmd(
                v_path,
                tmp_out,
                audio_path=a_path,
                video_is_8bit_h264=True,
                audio_is_aac=audio_is_aac,
            )
            await _run_ffmpeg_mux_once(
                cmd, output_path=tmp_out, label=work_dir.name, timeout=timeout, wait_timeout=wait_timeout
            )
            logger.info(f"[StoryMedia] DASH mux done: label={work_dir.name}, encoder=copy, audio_is_aac={audio_is_aac}")
        else:
            nvenc_cmd = build_ffmpeg_mux_cmd(
                v_path,
                tmp_out,
                audio_path=a_path,
                video_is_8bit_h264=False,
                audio_is_aac=audio_is_aac,
                use_nvenc=True,
            )
            try:
                await _run_ffmpeg_mux_once(
                    nvenc_cmd, output_path=tmp_out, label=work_dir.name, timeout=timeout, wait_timeout=wait_timeout
                )
                logger.info(
                    f"[StoryMedia] DASH mux done: label={work_dir.name}, "
                    f"encoder=hevc_nvenc, audio_is_aac={audio_is_aac}"
                )
            except DownloadError as exc:
                msg = str(exc)
                if "timed out" in msg or "Failed to execute" in msg:
                    raise
                logger.warning(
                    f"[StoryMedia] hevc_nvenc mux failed for {work_dir.name}, falling back to libx264 CPU: {exc}"
                )
                _safe_unlink(tmp_out)
                cpu_cmd = build_ffmpeg_mux_cmd(
                    v_path,
                    tmp_out,
                    audio_path=a_path,
                    video_is_8bit_h264=False,
                    audio_is_aac=False,
                    use_nvenc=False,
                )
                await _run_ffmpeg_mux_once(
                    cpu_cmd, output_path=tmp_out, label=work_dir.name, timeout=timeout, wait_timeout=wait_timeout
                )
                logger.info(f"[StoryMedia] DASH mux done: label={work_dir.name}, encoder=libx264, audio_is_aac=False")

        os.replace(tmp_out, dest)
        return dest
    finally:
        await _rmtree_shielded(work_dir)


async def download_and_mux_dash(
    selection: DashSelection,
    output_path: Path,
    *,
    proxy: str | None = None,
    max_bytes: int = MAX_CDN_FILE_BYTES,
    download_timeout: float = DEFAULT_CDN_TIMEOUT,
    ffmpeg_timeout: float = DEFAULT_FFMPEG_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Path:
    """Download selected DASH video/audio streams cookie-lessly and mux them into output_path."""
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = dest.parent / f".tmp_dash_{uuid.uuid4().hex[:8]}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    try:
        video_file = await download_cdn_file(
            selection.video.url,
            stage_dir / "video.m4v",
            proxy=proxy,
            max_bytes=max_bytes,
            timeout=download_timeout,
            transport=transport,
        )
        audio_file: Path | None = None
        if selection.audio is not None:
            video_size = video_file.stat().st_size
            if video_size >= max_bytes:
                raise DownloadError("CDN file exceeds maximum allowed size")
            remaining = max_bytes - video_size
            audio_file = await download_cdn_file(
                selection.audio.url,
                stage_dir / "audio.m4a",
                proxy=proxy,
                max_bytes=remaining,
                timeout=download_timeout,
                transport=transport,
            )
        return await mux_dash_streams(
            video_file,
            dest,
            audio_path=audio_file,
            video_is_8bit_h264=selection.video.is_8bit_h264,
            audio_is_aac=selection.audio.is_aac if selection.audio is not None else True,
            timeout=ffmpeg_timeout,
        )
    finally:
        await _rmtree_shielded(stage_dir)
