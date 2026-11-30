"""YouTube URL parsing, metadata, captions, and thumbnails (no full video download)."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import yt_dlp
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import (
    CouldNotRetrieveTranscript,
    NoTranscriptFound,
    TranscriptsDisabled,
    VideoUnavailable,
    YouTubeTranscriptApiException,
)

YT_URL_RE = re.compile(
    r"(?i)https?://(?:www\.|m\.|music\.)?youtube\.com/\S+|https?://youtu\.be/\S+"
)
# Standard watch IDs are 11 chars; trailing `/` in ?v=ID/ breaks the transcript API.
_VIDEO_ID_RE = re.compile(r"^([A-Za-z0-9_-]{11})")

DEFAULT_TRANSCRIPT_LANGS = ("ru", "en", "en-US", "uk", "de", "fr", "es", "it", "pt", "ja", "ko")


def normalize_video_id(raw: str | None) -> str | None:
    if not raw:
        return None
    raw = raw.strip().strip("/")
    match = _VIDEO_ID_RE.match(raw)
    if match:
        return match.group(1)
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", raw.split("/")[0])
    return cleaned[:11] if len(cleaned) >= 11 else None


def find_youtube_url(text: str) -> str | None:
    for match in YT_URL_RE.finditer(text or ""):
        return match.group(0).rstrip(").,]>\"'/")
    return None


def extract_video_id(url: str) -> str | None:
    parts = urlparse(url.strip())
    host = (parts.hostname or "").lower()
    if host in {"youtu.be", "www.youtu.be"}:
        vid = parts.path.strip("/").split("/")[0]
        return normalize_video_id(vid)
    if host.endswith("youtube.com") or host == "youtube.com":
        path_bits = [p for p in parts.path.split("/") if p]
        if path_bits[:1] == ["shorts"] and len(path_bits) >= 2:
            return normalize_video_id(path_bits[1])
        if path_bits[:1] == ["live"] and len(path_bits) >= 2:
            return normalize_video_id(path_bits[1])
        qs = parse_qs(parts.query)
        if "v" in qs and qs["v"][0]:
            return normalize_video_id(qs["v"][0])
    return None


def _snippets_to_text(snippets) -> str:
    parts: list[str] = []
    for snip in snippets:
        t = (snip.text or "").replace("\n", " ").strip()
        if t:
            parts.append(t)
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def _parse_vtt(path: Path) -> str:
    lines: list[str] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.upper() == "WEBVTT" or "-->" in line:
            continue
        if re.fullmatch(r"\d+", line):
            continue
        if line.startswith("NOTE"):
            continue
        clean = re.sub(r"<[^>]+>", "", line).strip()
        if clean:
            lines.append(clean)
    # Auto-subs often repeat the same line across cues
    deduped: list[str] = []
    for line in lines:
        if not deduped or deduped[-1] != line:
            deduped.append(line)
    return re.sub(r"\s+", " ", " ".join(deduped)).strip()


def _fetch_transcript_api(video_id: str, languages: tuple[str, ...]) -> tuple[str, str]:
    ytt = YouTubeTranscriptApi()
    fetched = ytt.fetch(video_id, languages=languages)
    lang = getattr(fetched, "language_code", "") or ""
    return _snippets_to_text(fetched), lang


def _fetch_transcript_ytdlp(
    video_id: str,
    languages: tuple[str, ...] = DEFAULT_TRANSCRIPT_LANGS,
) -> tuple[str, str]:
    url = f"https://www.youtube.com/watch?v={video_id}"
    with tempfile.TemporaryDirectory() as tmp:
        outtmpl = str(Path(tmp) / "%(id)s")
        opts = {
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": list(languages),
            "subtitlesformat": "vtt",
            "outtmpl": outtmpl,
            "quiet": True,
            "no_warnings": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        vtts = sorted(Path(tmp).glob("*.vtt"))
        if not vtts:
            raise NoTranscriptFound(video_id)
        # Prefer manual over auto if both exist
        vtts.sort(key=lambda p: (".auto" in p.name.lower(), len(p.name)))
        text = _parse_vtt(vtts[0])
        if not text:
            raise NoTranscriptFound(video_id)
        lang = ""
        name = vtts[0].stem
        for part in name.split("."):
            if len(part) in (2, 5) and part.replace("-", "").isalpha():
                lang = part
        return text, lang


def fetch_video_metadata(video_id: str) -> tuple[str, str | None]:
    url = f"https://www.youtube.com/watch?v={video_id}"
    opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    info = info or {}
    title = str(info.get("title") or "").strip() or video_id
    thumb_url: str | None = str(info.get("thumbnail") or "").strip() or None
    thumbs = info.get("thumbnails") or []
    if thumbs:
        best = max(thumbs, key=lambda t: int(t.get("height") or 0))
        thumb_url = str(best.get("url") or thumb_url or "").strip() or thumb_url
    if not thumb_url:
        thumb_url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    return title, thumb_url


def fetch_video_title(video_id: str) -> str:
    title, _ = fetch_video_metadata(video_id)
    return title


def thumbnail_fallback_url(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def download_bytes(url: str, *, timeout: float = 20.0) -> bytes | None:
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(url)
            if resp.status_code == 200 and resp.content:
                ct = (resp.headers.get("content-type") or "").lower()
                if "image" in ct or resp.content[:3] == b"\xff\xd8\xff":
                    return resp.content
    except Exception:
        pass
    return None


def fetch_thumbnail_bytes(video_id: str, primary_url: str | None) -> bytes | None:
    for url in (primary_url, thumbnail_fallback_url(video_id)):
        if not url:
            continue
        data = download_bytes(url)
        if data:
            return data
    return None


_DETAIL_LIMIT = 1_200


def _truncate_detail(text: str, limit: int = _DETAIL_LIMIT) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _api_error_detail(exc: BaseException) -> str:
    name = type(exc).__name__
    if isinstance(exc, CouldNotRetrieveTranscript):
        cause = exc.cause
        if cause:
            return f"{name}: {_truncate_detail(str(cause))}"
    raw = str(exc).strip()
    if raw:
        first = raw.split("\n", 1)[0].strip()
        return f"{name}: {_truncate_detail(first)}"
    return name


def _ytdlp_error_detail(exc: BaseException) -> str:
    name = type(exc).__name__
    raw = str(exc).strip()
    if not raw:
        return name
    for line in raw.splitlines():
        line = line.strip()
        if line.upper().startswith("ERROR:"):
            return f"{name}: {_truncate_detail(line)}"
    return f"{name}: {_truncate_detail(raw)}"


def build_transcript_failure_hint(
    api_err: BaseException | None,
    ytdlp_exc: BaseException | None,
) -> str:
    lines = ["Не удалось скачать субтитры для этого видео.", ""]
    if api_err is not None:
        lines.append(f"• youtube-transcript-api — {_api_error_detail(api_err)}")
    if ytdlp_exc is not None:
        lines.append(f"• yt-dlp — {_ytdlp_error_detail(ytdlp_exc)}")
    if api_err is None and ytdlp_exc is None:
        lines.append("• причина неизвестна")
    lines.append("")
    lines.append(
        "Название и превью могли загрузиться отдельно — это не значит, что субтитры есть."
    )
    return "\n".join(lines)


class TranscriptError(Exception):
    def __init__(self, message: str, *, user_hint: str | None = None) -> None:
        super().__init__(message)
        self.user_hint = user_hint or message


def fetch_transcript(
    video_id: str,
    languages: tuple[str, ...] = DEFAULT_TRANSCRIPT_LANGS,
) -> tuple[str, str, str]:
    """Return (plain_text, language_code, source_label)."""
    api_err: BaseException | None = None
    try:
        text, lang = _fetch_transcript_api(video_id, languages)
        return text, lang, "api"
    except (TranscriptsDisabled, NoTranscriptFound, VideoUnavailable) as exc:
        api_err = exc
    except YouTubeTranscriptApiException as exc:
        api_err = exc

    try:
        text, lang = _fetch_transcript_ytdlp(video_id, languages)
        return text, lang, "ytdlp"
    except Exception as ytdlp_exc:
        raise TranscriptError(
            f"transcript failed for {video_id}: api={api_err!r} ytdlp={ytdlp_exc!r}",
            user_hint=build_transcript_failure_hint(api_err, ytdlp_exc),
        ) from ytdlp_exc