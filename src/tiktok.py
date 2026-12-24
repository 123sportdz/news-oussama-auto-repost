"""TikTok destination: value-adding transform + inbox-draft upload.

Two halves:

1. ``transform_for_tiktok`` re-edits a clip into a TikTok-specific
   version: 1080x1920 reframe over a blurred copy of itself, a news
   headline banner rendered from the clip title, a small NEWS OUSSAMA
   logo, loudness normalisation, optional head/tail trim and short
   branded freeze-frame intro/outro. This is a genuine editorial
   re-edit that adds presentation value — deliberately NOT flip /
   speed / filter tricks to disguise a duplicate, and it does NOT
   guarantee TikTok will not class the result as unoriginal content.
   Adding your own commentary/caption when posting the draft is what
   strengthens originality most (see docs/tiktok.md).

2. ``upload_tiktok_draft`` sends that file to the account's TikTok
   inbox as a draft via the official Content Posting API (Upload
   mode, ``video.upload`` scope). The user finishes and posts it with
   one tap in the TikTok app. Direct Post is intentionally not used:
   unaudited clients can only post SELF_ONLY to private accounts,
   and TikTok's audit rejects internal own-account tools.

Tokens live only in .env (TIKTOK_ACCESS_TOKEN, optionally
TIKTOK_CLIENT_KEY / TIKTOK_CLIENT_SECRET / TIKTOK_REFRESH_TOKEN for
refresh). Token values are never logged or returned.
"""
from __future__ import annotations

import json
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from src.config import env
from src.editor import LOGO
from src.publisher import (AuthPublishError, PublishError,
                           TransientPublishError, is_photo_path)

API_BASE = "https://open.tiktokapis.com"
INBOX_INIT_URL = f"{API_BASE}/v2/post/publish/inbox/video/init/"
STATUS_URL = f"{API_BASE}/v2/post/publish/status/fetch/"
OAUTH_TOKEN_URL = f"{API_BASE}/v2/oauth/token/"

# TikTok chunk rules: every chunk 5-64 MB, the last may reach 128 MB.
# Files up to 64 MB go in a single chunk.
MB = 1024 * 1024
MAX_SINGLE_CHUNK = 64 * MB
CHUNK_SIZE = 32 * MB
MAX_LAST_CHUNK = 128 * MB

PENDING_DRAFT_LIMIT_MESSAGE = (
    "تيك توك رفض المسودة: وصلت لحد 5 مسودات معلقة في 24 ساعة — "
    "انشر أو احذف مسودة من صندوق تيك توك أولاً، ومبعد عاود المحاولة"
)

DEFAULT_TRANSFORM = {
    "enabled": True,
    "headline": True,
    "logo_size_px": 140,
    "trim_start_seconds": 0,
    "trim_end_seconds": 0,
    "intro_seconds": 0.8,
    "outro_seconds": 0.5,
    "loudnorm": True,
}


class TikTokAuthError(AuthPublishError):
    """Missing/expired TikTok token or missing video.upload scope.

    A setup problem, not a bad video — monitor never counts it
    toward the publish give-up cap."""


class TikTokPendingLimitError(TransientPublishError):
    """5 pending inbox drafts in 24h — wait/post one, then retry.

    Transient on purpose: the clip is fine, the inbox is full, so it
    must never count toward the publish give-up cap."""


# ------------------------------------------------------------------
# Transform
# ------------------------------------------------------------------

_FONT_CANDIDATES = [
    # Windows (the user's machine) first, then Linux/macOS.
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoKufiArabic-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


def _headline_font(size: int):
    from PIL import ImageFont
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    return ImageFont.load_default()


def render_headline_banner(title: str, out: Path | str,
                           width: int = 1080, height: int = 230) -> Path:
    """News headline banner PNG (transparent) from the clip title.

    Arabic text is drawn with PIL (raqm shaping when available, as on
    Windows/Linux wheels) right-aligned, wrapped to at most 2 lines.
    """
    from PIL import Image, ImageDraw

    title = " ".join((title or "").split()) or "NEWS OUSSAMA"
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Dark translucent panel with a gold edge — channel identity.
    draw.rounded_rectangle([24, 18, width - 24, height - 18], radius=28,
                           fill=(10, 10, 12, 215))
    draw.rounded_rectangle([24, 18, width - 24, 34], radius=8,
                           fill=(227, 172, 30, 255))
    font = _headline_font(54)
    small = _headline_font(34)
    # Greedy wrap by measured width (works for Arabic and Latin).
    max_w = width - 110
    lines: list[str] = []
    current = ""
    for word in title.split():
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w or not current:
            current = trial
        else:
            lines.append(current)
            current = word
        if len(lines) == 2:
            break
    if current and len(lines) < 2:
        lines.append(current)
    if len(lines) == 2 and draw.textlength(lines[1], font=font) > max_w:
        while lines[1] and draw.textlength(lines[1] + "…",
                                           font=font) > max_w:
            lines[1] = lines[1][:-1]
        lines[1] += "…"
    y = 52
    for line in lines[:2]:
        draw.text((width - 55, y), line, font=font,
                  fill=(244, 241, 232, 255), anchor="ra")
        y += 68
    draw.text((55, height - 62), "NEWS OUSSAMA", font=small,
              fill=(227, 172, 30, 255), anchor="la")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return out


def build_transform_filter(settings: dict | None = None,
                           has_banner: bool = True) -> str:
    """filter_complex: blurred-background 9:16 reframe + banner + logo.

    Inputs: [0]=video, [1]=logo, [2]=banner (when has_banner).
    """
    cfg = {**DEFAULT_TRANSFORM, **(settings or {})}
    intro = float(cfg.get("intro_seconds") or 0)
    outro = float(cfg.get("outro_seconds") or 0)
    parts = [
        # Blurred full-frame background from the clip itself.
        "[0]split=2[bg][fg]",
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,gblur=sigma=28,eq=brightness=-0.12[bgb]",
        # Foreground fitted inside 1080x1920, never cropped away.
        "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fgs]",
        "[bgb][fgs]overlay=(W-w)/2:(H-h)/2[base]",
    ]
    current = "[base]"
    if has_banner:
        parts.append(f"{current}[2]overlay=0:120[withbanner]")
        current = "[withbanner]"
    logo_size = int(cfg.get("logo_size_px") or 140)
    parts.append(f"[1]scale={logo_size}:-1[logo]")
    parts.append(f"{current}[logo]overlay=W-w-36:36[withlogo]")
    current = "[withlogo]"
    if intro > 0 or outro > 0:
        # Branded freeze-frame intro/outro (editorial pacing, the
        # banner+logo are already on those frames).
        parts.append(
            f"{current}tpad=start_duration={intro}:start_mode=clone"
            f":stop_duration={outro}:stop_mode=clone[vout]")
    else:
        parts.append(f"{current}null[vout]")
    return ";".join(parts)


def build_transform_command(inp: Path | str, out: Path | str,
                            banner: Path | str | None = None,
                            settings: dict | None = None,
                            duration_seconds: float = 0) -> list[str]:
    """Build (but do not run) the ffmpeg transform command."""
    cfg = {**DEFAULT_TRANSFORM, **(settings or {})}
    trim_start = float(cfg.get("trim_start_seconds") or 0)
    trim_end = float(cfg.get("trim_end_seconds") or 0)
    intro = float(cfg.get("intro_seconds") or 0)
    outro = float(cfg.get("outro_seconds") or 0)
    cmd = ["ffmpeg", "-y"]
    if trim_start > 0:
        cmd += ["-ss", str(trim_start)]
    cmd += ["-i", str(inp), "-i", str(LOGO)]
    if banner:
        cmd += ["-i", str(banner)]
    if trim_end > 0 and duration_seconds > trim_start + trim_end:
        cmd += ["-t", str(duration_seconds - trim_start - trim_end)]
    cmd += ["-filter_complex",
            build_transform_filter(cfg, has_banner=bool(banner)),
            "-map", "[vout]", "-map", "0:a?"]
    audio = []
    if cfg.get("loudnorm", True):
        audio.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    if intro > 0:
        audio.append(f"adelay={int(intro * 1000)}:all=1")
    if outro > 0:
        audio.append(f"apad=pad_dur={outro}")
    if audio:
        cmd += ["-af", ",".join(audio)]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
            str(out)]
    return cmd


def _probe_duration(path: Path) -> float:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            text=True, capture_output=True, timeout=30)
        return float((result.stdout or "0").strip() or 0)
    except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
        return 0.0


def transform_for_tiktok(inp: Path | str, out: Path | str,
                         title: str = "",
                         settings: dict | None = None) -> Path:
    """Produce the TikTok version of a clip. Returns the output path.

    Cached: an existing non-empty output is reused, so a retry after
    a failed upload does not re-encode.
    """
    cfg = {**DEFAULT_TRANSFORM, **(settings or {})}
    inp, out = Path(inp), Path(out)
    if out.exists() and out.stat().st_size > 0:
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    banner = None
    if cfg.get("headline", True):
        banner = render_headline_banner(
            title, out.with_name(f"{out.stem}-banner.png"))
    cmd = build_transform_command(
        inp, out, banner=banner, settings=cfg,
        duration_seconds=_probe_duration(inp))
    print("running:", " ".join(cmd))
    try:
        result = subprocess.run(cmd, text=True, capture_output=True,
                                timeout=600)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        raise PublishError(f"TikTok transform failed: {exc}") from exc
    if result.returncode != 0 or not out.exists() \
            or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        raise PublishError(
            "TikTok transform failed: "
            f"{(result.stderr or '')[-400:]}")
    return out


# ------------------------------------------------------------------
# Content Posting API — Upload (inbox draft)
# ------------------------------------------------------------------

def plan_chunks(size: int) -> list[tuple[int, int]]:
    """[(start, end_inclusive), ...] honouring TikTok chunk rules."""
    if size <= 0:
        raise PublishError("TikTok upload: empty file")
    if size <= MAX_SINGLE_CHUNK:
        return [(0, size - 1)]
    chunks = []
    start = 0
    while start < size:
        remaining = size - start
        if remaining <= MAX_LAST_CHUNK:
            chunks.append((start, size - 1))
            break
        chunks.append((start, start + CHUNK_SIZE - 1))
        start += CHUNK_SIZE
    return chunks


def _api_post(url: str, payload: dict, token: str, urlopen,
              timeout: int = 60) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json; charset=UTF-8"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise _api_error(exc.code, body) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransientPublishError(
            f"TikTok API unreachable (network): {exc}") from exc


def _api_error(status: int, body: str) -> PublishError:
    """Map a TikTok API error body to a clear, token-free error."""
    code = ""
    message = ""
    try:
        error = (json.loads(body) or {}).get("error") or {}
        code = str(error.get("code") or "")
        message = str(error.get("message") or "")
    except (json.JSONDecodeError, AttributeError):
        pass
    if code == "spam_risk_too_many_pending_share":
        return TikTokPendingLimitError(PENDING_DRAFT_LIMIT_MESSAGE)
    if status in (401, 403) or code in ("scope_not_authorized",
                                        "access_token_invalid"):
        return TikTokAuthError(
            f"TikTok رفض التوكن ({status} {code or message}) — تأكد أن "
            "TIKTOK_ACCESS_TOKEN في .env صالح وفيه صلاحية video.upload "
            "(شوف docs/tiktok.md)")
    if status == 429 or code == "rate_limit_exceeded":
        return TransientPublishError(
            "TikTok rate limit — عاود المحاولة في الفحص الجاي")
    if status >= 500:
        return TransientPublishError(
            f"TikTok API failed ({status}): {message or body[:300]}")
    return PublishError(
        f"TikTok API failed ({status} {code}): {message or body[:300]}")


def refresh_access_token(urlopen=None, write_env=None) -> str:
    """Exchange TIKTOK_REFRESH_TOKEN for a fresh access token.

    Persists the rotated refresh token (and the new access token) to
    .env via the project's atomic writer. Returns "" when refresh is
    not configured. Never logs token values.
    """
    urlopen = urlopen or urllib.request.urlopen
    client_key = env("TIKTOK_CLIENT_KEY")
    client_secret = env("TIKTOK_CLIENT_SECRET")
    refresh = env("TIKTOK_REFRESH_TOKEN")
    if not (client_key and client_secret and refresh):
        return ""
    data = urllib.parse.urlencode({
        "client_key": client_key,
        "client_secret": client_secret,
        "grant_type": "refresh_token",
        "refresh_token": refresh,
    }).encode("utf-8")
    req = urllib.request.Request(
        OAUTH_TOKEN_URL, data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise TikTokAuthError(
            f"TikTok token refresh failed ({exc.code}) — أعد تفويض "
            "الحساب وحط refresh token جديد في .env (docs/tiktok.md)"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransientPublishError(
            f"TikTok token refresh unreachable (network): {exc}") from exc
    access = str(payload.get("access_token") or "")
    if not access:
        raise TikTokAuthError(
            "TikTok token refresh returned no access_token — أعد "
            "تفويض الحساب (docs/tiktok.md)")
    updates = {"TIKTOK_ACCESS_TOKEN": access}
    if payload.get("refresh_token"):
        updates["TIKTOK_REFRESH_TOKEN"] = str(payload["refresh_token"])
    if write_env is None:
        from src.tokens import write_env_tokens
        write_env = write_env_tokens
    write_env(updates)
    return access


def access_token(urlopen=None) -> str:
    """Current TikTok access token: .env value, refreshed when absent."""
    token = env("TIKTOK_ACCESS_TOKEN")
    if token:
        return token
    token = refresh_access_token(urlopen=urlopen)
    if not token:
        raise TikTokAuthError(
            "ما كاين حتى توكن تيك توك — حط TIKTOK_ACCESS_TOKEN في .env "
            "(أو TIKTOK_CLIENT_KEY/TIKTOK_CLIENT_SECRET/"
            "TIKTOK_REFRESH_TOKEN للتجديد التلقائي). شوف docs/tiktok.md")
    return token


def _put_chunk(upload_url: str, chunk: bytes, start: int, end: int,
               total: int, urlopen) -> None:
    req = urllib.request.Request(
        upload_url, data=chunk, method="PUT",
        headers={"Content-Type": "video/mp4",
                 "Content-Length": str(len(chunk)),
                 "Content-Range": f"bytes {start}-{end}/{total}"})
    try:
        with urlopen(req, timeout=300) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise _api_error(exc.code, body) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransientPublishError(
            f"TikTok chunk upload failed (network): {exc}") from exc


def upload_tiktok_draft(video_path: Path | str, token: str = "",
                        urlopen=None, sleep=time.sleep,
                        status_attempts: int = 30,
                        status_delay: float = 5.0) -> dict:
    """Upload a video as an inbox draft; returns the status payload.

    Success means TikTok reported SEND_TO_USER_INBOX (the user then
    posts it from the app) or PUBLISH_COMPLETE. Raises
    TikTokAuthError / TikTokPendingLimitError / PublishError.
    """
    urlopen = urlopen or urllib.request.urlopen
    video_path = Path(video_path)
    if is_photo_path(video_path):
        raise PublishError(
            "وجهة تيك توك للفيديو فقط في هاد النسخة — الصور ما تترفعش")
    size = video_path.stat().st_size
    chunks = plan_chunks(size)
    token = token or access_token(urlopen=urlopen)
    try:
        init = _api_post(INBOX_INIT_URL, {"source_info": {
            "source": "FILE_UPLOAD",
            "video_size": size,
            "chunk_size": (size if len(chunks) == 1
                           else CHUNK_SIZE),
            "total_chunk_count": len(chunks),
        }}, token, urlopen)
    except TikTokAuthError:
        # Access tokens last ~2h: one refresh + retry when configured.
        refreshed = refresh_access_token(urlopen=urlopen)
        if not refreshed or refreshed == token:
            raise
        token = refreshed
        init = _api_post(INBOX_INIT_URL, {"source_info": {
            "source": "FILE_UPLOAD",
            "video_size": size,
            "chunk_size": (size if len(chunks) == 1
                           else CHUNK_SIZE),
            "total_chunk_count": len(chunks),
        }}, token, urlopen)
    data = init.get("data") or {}
    publish_id = data.get("publish_id")
    upload_url = data.get("upload_url")
    if not publish_id or not upload_url:
        raise PublishError(
            "TikTok inbox init returned no publish_id/upload_url: "
            f"{str(init)[:300]}")
    with open(video_path, "rb") as fh:
        for start, end in chunks:
            fh.seek(start)
            _put_chunk(upload_url, fh.read(end - start + 1),
                       start, end, size, urlopen)
    last: dict = {}
    for attempt in range(status_attempts):
        last = _api_post(STATUS_URL, {"publish_id": publish_id},
                         token, urlopen)
        status = str((last.get("data") or {}).get("status") or "")
        if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
            return {"publish_id": publish_id, "status": status,
                    "tiktok_draft": True}
        if status == "FAILED":
            reason = (last.get("data") or {}).get("fail_reason") or ""
            raise PublishError(
                f"TikTok draft processing FAILED: {reason}")
        if attempt < status_attempts - 1:
            sleep(status_delay)
    raise TransientPublishError(
        "TikTok draft still processing after "
        f"{status_attempts} status checks (publish_id {publish_id}) — "
        "تحقق من صندوق تيك توك قبل إعادة المحاولة باش ما تتكررش المسودة")


def publish_tiktok(destination: dict, text: str,
                   video_path: Path | str,
                   transform_settings: dict | None = None,
                   urlopen=None) -> dict:
    """Transform (unless disabled) then upload as an inbox draft.

    The transformed file is cached next to the watermarked one
    (<stem>-tiktok.mp4) so retries reuse it. The headline comes from
    the first line of the caption text.
    """
    video_path = Path(video_path)
    cfg = {**DEFAULT_TRANSFORM, **(transform_settings or {})}
    to_upload = video_path
    if cfg.get("enabled", True):
        title = (text or "").strip().splitlines()[0] \
            if (text or "").strip() else ""
        to_upload = transform_for_tiktok(
            video_path,
            video_path.with_name(f"{video_path.stem}-tiktok.mp4"),
            title=title, settings=cfg)
    result = upload_tiktok_draft(to_upload, urlopen=urlopen)
    result["username"] = destination.get("username") or ""
    result["transformed"] = str(to_upload)
    return result
