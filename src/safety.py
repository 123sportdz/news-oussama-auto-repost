"""Safety round: health check, originality check, rate limits, approval.

Four guards that run BEFORE anything is published, so a dead token, a
duplicate clip, a posting burst or an unreviewed post is caught here
instead of by Facebook/TikTok:

1. Health check (``python -m src.safety --health``): every enabled
   destination's token/config state, Facebook Page-token validity and
   expiry via /debug_token (including data_access_expires_at — the
   date after which the app loses data access even when the token
   itself never expires), TikTok/Instagram token presence, config
   problems, and the discovery session's age. Arabic report:
   سليم / تحذير / خطأ per item. Token values are never printed.
2. Originality check: a perceptual hash (dHash of sampled frames)
   compared with the registry of already-published clips, plus
   duration/resolution/audio/title checks and — for TikTok — whether
   the value-adding transform is enabled. Score 0-100; warn by
   default, block only when settings.safety.originality_mode=block.
   Honest limit: this does NOT detect foreign watermarks. It catches
   the same (or near-same) clip being published again; a foreign
   logo baked into a new clip is not detected here.
3. Rate limits per destination (per hour / per day / minimum gap),
   enforced by deferring to the next monitor cycle, never by
   dropping the post.
4. Approval mode (settings.publish.approval_required): ready posts
   wait for an explicit approve/reject per destination in the
   dashboard; a rejection is recorded and never auto-retried.

State files (all under state/, all covered by the daily backup):
  health.json       last health report
  approvals.json    {post_id: {destination: {status, at, notified}}}
  originality.json  {post_id: {phash, destinations: [...]}} registry
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from src.paths import project_root  # noqa: E402

BASE = project_root()

from src import state as state_mod  # noqa: E402
from src.config import env, load_config, validate_config  # noqa: E402

HEALTH = BASE / "state" / "health.json"
APPROVALS = BASE / "state" / "approvals.json"
ORIGINALITY = BASE / "state" / "originality.json"

DEFAULT_LIMITS = {"max_per_hour": 2, "max_per_day": 10,
                  "min_interval_minutes": 20}


def safety_settings(cfg: dict) -> dict:
    return (cfg.get("settings", {}) or {}).get("safety", {}) or {}


# ------------------------------------------------------------- health --

def _item(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def _expiry_status(label: str, ts, warn_days: int, now: float) -> dict | None:
    """Warn/error item for one expiry timestamp, or None when fine.

    ts 0/None means "never expires" in Graph debug_token output.
    """
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    days = (ts - now) / 86400
    if days < 0:
        return _item(label, "error", f"انتهى في {when} — جدّد التوكن/التفويض")
    if days <= warn_days:
        return _item(label, "warn",
                     f"ينتهي في {when} (بعد {int(days)} يوم) — جدّد قبلها")
    return _item(label, "ok", f"صالح حتى {when}")


def _fb_page_health(cfg: dict, dest: dict, warn_days: int,
                    now: float, urlopen) -> list[dict]:
    from src.publisher import token_for_destination
    from src.tokens import _graph_get

    name = dest.get("name") or dest.get("page_id") or "صفحة"
    token = token_for_destination(dest, env("FB_PAGE_ACCESS_TOKEN"))
    if not token:
        return [_item(f"توكن فيسبوك — {name}", "error",
                      "الوجهة مفعّلة بلا توكن — الصقو في صفحة التوكنات "
                      "في اللوحة (النشر يطيح على facebook-cli)")]
    try:
        debug = _graph_get("debug_token",
                           {"input_token": token, "access_token": token},
                           urlopen)
    except ValueError as exc:
        return [_item(f"توكن فيسبوك — {name}", "error",
                      f"ما قدرناش نتحققو من التوكن: {exc}")]
    data = debug.get("data") or {}
    items = []
    if not data.get("is_valid"):
        items.append(_item(f"توكن فيسبوك — {name}", "error",
                           "التوكن غير صالح (is_valid = false) — "
                           "جدّدو من صفحة التوكنات"))
        return items
    scopes = data.get("scopes") or []
    if "pages_manage_posts" not in scopes:
        items.append(_item(f"توكن فيسبوك — {name}", "error",
                           "التوكن ما فيهش صلاحية pages_manage_posts"))
    else:
        items.append(_item(f"توكن فيسبوك — {name}", "ok",
                           "صالح وفيه صلاحية النشر"))
    for label, key in ((f"انتهاء توكن {name}", "expires_at"),
                       (f"انتهاء الوصول للبيانات — {name}",
                        "data_access_expires_at")):
        expiry = _expiry_status(label, data.get(key), warn_days, now)
        if expiry:
            items.append(expiry)
    return items


def run_health(cfg: dict | None = None, urlopen=None,
               now: float | None = None) -> list[dict]:
    """Health items for every enabled destination + config + session."""
    cfg = cfg or load_config()
    urlopen = urlopen or urllib.request.urlopen
    now = time.time() if now is None else now
    warn_days = int(safety_settings(cfg).get("expiry_warn_days", 14) or 14)
    items: list[dict] = []

    problems = validate_config(cfg)
    items.append(_item(
        "الإعدادات", "error" if problems else "ok",
        "؛ ".join(problems) if problems else "config.yaml سليم"))

    for dest in cfg.get("destinations", []):
        if not dest.get("enabled", True):
            continue
        kind = dest.get("kind") or "page"
        name = dest.get("name") or kind
        if kind == "tiktok":
            if env("TIKTOK_ACCESS_TOKEN"):
                items.append(_item(f"توكن تيك توك — {name}", "ok",
                                   "موجود في .env"))
            elif (env("TIKTOK_CLIENT_KEY") and env("TIKTOK_CLIENT_SECRET")
                  and env("TIKTOK_REFRESH_TOKEN")):
                items.append(_item(f"توكن تيك توك — {name}", "ok",
                                   "التجديد التلقائي مهيأ (refresh token)"))
            else:
                items.append(_item(f"توكن تيك توك — {name}", "error",
                                   "الوجهة مفعّلة بلا توكنات — حط "
                                   "TIKTOK_ACCESS_TOKEN في .env "
                                   "(شوف docs/tiktok.md)"))
        elif kind == "instagram":
            if dest.get("account_id"):
                items.append(_item(f"إنستغرام — {name}", "ok",
                                   "account_id موجود (النشر عبر "
                                   "instagram-cli، قد يطلب موافقة)"))
            else:
                items.append(_item(f"إنستغرام — {name}", "error",
                                   "account_id ناقص — شغّل "
                                   "instagram-cli accounts"))
        elif kind == "profile":
            items.append(_item(f"البروفايل — {name}", "ok",
                               "ينشر عبر facebook-cli، بلا توكن"))
        else:
            items.extend(_fb_page_health(cfg, dest, warn_days, now, urlopen))

    if env("FB_USER_ACCESS_TOKEN"):
        try:
            from src.tokens import _graph_get
            debug = _graph_get(
                "debug_token",
                {"input_token": env("FB_USER_ACCESS_TOKEN"),
                 "access_token": env("FB_USER_ACCESS_TOKEN")}, urlopen)
            data = debug.get("data") or {}
            if not data.get("is_valid"):
                items.append(_item("User Token (تجديد توكنات الصفحات)",
                                   "error",
                                   "غير صالح — الصق واحد جديد في صفحة "
                                   "التوكنات"))
            else:
                items.append(_item("User Token (تجديد توكنات الصفحات)",
                                   "ok", "صالح"))
                for label, key in (
                        ("انتهاء User Token", "expires_at"),
                        ("انتهاء الوصول للبيانات — User Token",
                         "data_access_expires_at")):
                    expiry = _expiry_status(label, data.get(key),
                                            warn_days, now)
                    if expiry:
                        items.append(expiry)
        except ValueError as exc:
            items.append(_item("User Token (تجديد توكنات الصفحات)",
                               "error", f"ما قدرناش نتحققو: {exc}"))

    from src.discover import AUTH_FILE
    if AUTH_FILE.exists():
        age_days = (datetime.now()
                    - datetime.fromtimestamp(
                        AUTH_FILE.stat().st_mtime)).days
        items.append(_item(
            "جلسة الاكتشاف (فيسبوك)",
            "warn" if age_days > 60 else "ok",
            f"موجودة منذ {age_days} يوم"
            + (" — قديمة: إذا الاكتشاف لقى 0 منشورات سجّل الدخول: "
               "python -m src.discover --login" if age_days > 60 else "")))
    else:
        items.append(_item("جلسة الاكتشاف (فيسبوك)", "warn",
                           "غير موجودة — الاكتشاف التلقائي ما يخدمش حتى "
                           "تسجّل الدخول: python -m src.discover --login"))
    return items


def format_health(items: list[dict]) -> str:
    icons = {"ok": "✅ سليم", "warn": "⚠️ تحذير", "error": "❌ خطأ"}
    lines = ["🩺 فحص صحة NEWS OUSSAMA"]
    for it in items:
        lines.append(f"{icons.get(it['status'], it['status'])} — "
                     f"{it['name']}: {it['detail']}")
    return "\n".join(lines)


def health_and_save(cfg: dict | None = None, urlopen=None,
                    notify_on_issue: bool = False) -> list[dict]:
    items = run_health(cfg, urlopen=urlopen)
    previous = load_health().get("items") or []
    state_mod.save_json(HEALTH, {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "items": items})
    # Notify once per change, not every monitor cycle: the same dead
    # token would otherwise alert every 30 minutes forever.
    signature = [(i["name"], i["status"]) for i in items
                 if i["status"] != "ok"]
    old_signature = [(i.get("name"), i.get("status")) for i in previous
                     if i.get("status") != "ok"]
    if notify_on_issue and signature and signature != old_signature:
        from src.notify import notify
        notify(format_health(items))
    return items


def load_health() -> dict:
    return state_mod.load_json(HEALTH, {})


# --------------------------------------------------------- originality --

def _dhash_image(path: Path) -> str:
    """64-bit difference hash of one image, as 16 hex chars."""
    from PIL import Image
    with Image.open(path) as im:
        gray = im.convert("L").resize((9, 8))
        pixels = list(gray.getdata())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[row * 9 + col]
                                   > pixels[row * 9 + col + 1] else 0)
    return f"{bits:016x}"


def perceptual_hash(path: Path | str) -> str:
    """Perceptual fingerprint of a clip/photo: dHash of sampled frames.

    Video: frames at 25/50/75% of the duration (ffmpeg), one dHash
    each, joined with '-'. Photo: a single dHash. Empty string when
    the file cannot be read — callers treat that as "unknown", never
    as a match.
    """
    path = Path(path)
    if not path.exists():
        return ""
    if path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        try:
            return _dhash_image(path)
        except Exception:  # noqa: BLE001 — unreadable photo = unknown
            return ""
    probe = probe_media(path)
    duration = probe.get("duration") or 0
    if duration <= 0:
        return ""
    hashes = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, frac in enumerate((0.25, 0.5, 0.75)):
            frame = Path(tmp) / f"frame{i}.jpg"
            try:
                subprocess.run(
                    ["ffmpeg", "-v", "error", "-ss",
                     str(max(0.0, duration * frac)), "-i", str(path),
                     "-frames:v", "1", "-q:v", "5", str(frame)],
                    capture_output=True, timeout=60)
            except (subprocess.TimeoutExpired, FileNotFoundError):
                return ""
            if frame.exists():
                try:
                    hashes.append(_dhash_image(frame))
                except Exception:  # noqa: BLE001
                    pass
    return "-".join(hashes)


def hash_distance(a: str, b: str) -> int | None:
    """Hamming distance between two perceptual hashes (None = unknown)."""
    if not a or not b:
        return None
    parts_a, parts_b = a.split("-"), b.split("-")
    if len(parts_a) != len(parts_b):
        return None
    total = 0
    for x, y in zip(parts_a, parts_b):
        try:
            total += bin(int(x, 16) ^ int(y, 16)).count("1")
        except ValueError:
            return None
    return total


def probe_media(path: Path | str) -> dict:
    """{duration, width, height, has_audio} via ffprobe ({} on failure)."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,width,height",
             "-of", "json", str(path)],
            text=True, capture_output=True, timeout=30)
        data = json.loads(result.stdout or "{}")
    except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
        return {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"),
                 {})
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {"duration": duration,
            "width": int(video.get("width") or 0),
            "height": int(video.get("height") or 0),
            "has_audio": any(s.get("codec_type") == "audio"
                             for s in streams)}


def load_originality_registry() -> dict:
    return state_mod.load_json(ORIGINALITY, {})


def register_published_phash(pid: str, phash: str, dest_name: str) -> None:
    if not phash:
        return
    registry = load_originality_registry()
    entry = registry.setdefault(str(pid), {"phash": phash,
                                           "destinations": []})
    entry["phash"] = phash
    if dest_name not in entry["destinations"]:
        entry["destinations"].append(dest_name)
    state_mod.save_json(ORIGINALITY, registry)


def check_originality(cfg: dict, record: dict, dest: dict,
                      phash: str | None = None,
                      probe: dict | None = None) -> dict:
    """Score one ready clip for one destination before publishing.

    Returns {score, issues, duplicate_of, phash}. Score starts at
    100; a near-identical perceptual hash to an already-published
    clip is the big deduction. This catches re-publishing the same
    content — it does not detect foreign watermarks (documented
    limit, see docs/safety.md).
    """
    settings = safety_settings(cfg)
    threshold = int(settings.get("duplicate_distance", 24) or 24)
    media = Path(record.get("watermarked") or "")
    is_photo = media.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
    if phash is None:
        phash = record.get("phash") or perceptual_hash(media)
    if probe is None:
        probe = {} if is_photo else probe_media(media)

    score = 100
    issues: list[str] = []
    duplicate_of = ""
    pid = str(record.get("post_id") or "")
    for other_pid, entry in load_originality_registry().items():
        if other_pid == pid:
            continue
        distance = hash_distance(phash, entry.get("phash") or "")
        if distance is not None and distance <= threshold:
            duplicate_of = other_pid
            score -= 60
            issues.append(
                f"بصمة قريبة بزاف من منشور منشور من قبل ({other_pid}) — "
                "نفس المحتوى تقريباً")
            break
    if not phash:
        score -= 10
        issues.append("ما قدرناش نحسبو بصمة المقطع (ملف غير مقروء؟)")
    if not (record.get("caption") or "").strip():
        score -= 15
        issues.append("بلا عنوان/وصف")
    if not is_photo:
        duration = probe.get("duration") or 0
        if duration and duration < 3:
            score -= 15
            issues.append(f"مقطع قصير بزاف ({duration:.1f} ثانية)")
        if probe.get("width") and probe["width"] < 480:
            score -= 10
            issues.append(f"دقة ضعيفة ({probe['width']}px)")
        if probe and not probe.get("has_audio"):
            score -= 10
            issues.append("بلا صوت")
    if dest.get("kind") == "tiktok":
        transform = (cfg.get("settings", {}) or {}).get(
            "tiktok_transform", {}) or {}
        if not transform.get("enabled", True):
            score -= 25
            issues.append("تحويل تيك توك معطّل — النسخة كيف كيف تاع "
                          "فيسبوك (خطر محتوى متكرر)")
    return {"score": max(0, score), "issues": issues,
            "duplicate_of": duplicate_of, "phash": phash}


def originality_blocks(cfg: dict, report: dict) -> bool:
    """True when config says block and the report is bad enough."""
    settings = safety_settings(cfg)
    if settings.get("originality_mode", "warn") != "block":
        return False
    min_score = int(settings.get("originality_min_score", 50) or 50)
    return bool(report.get("duplicate_of")) or report["score"] < min_score


# ---------------------------------------------------------- rate limits --

def limits_for(cfg: dict, dest: dict) -> dict:
    """Effective limits: destination override > safety defaults > built-in."""
    limits = dict(DEFAULT_LIMITS)
    limits.update(safety_settings(cfg).get("rate_limits") or {})
    limits.update(dest.get("rate_limits") or {})
    return {k: int(limits.get(k) or 0) for k in DEFAULT_LIMITS}


def _published_times(dest_name: str, published: dict) -> list[float]:
    times = []
    for entry in published.values():
        result = (entry.get("destinations") or {}).get(dest_name)
        if isinstance(result, dict) and result.get("published_at"):
            try:
                times.append(float(result["published_at"]))
            except (TypeError, ValueError):
                pass
    return sorted(times)


def check_rate_limit(cfg: dict, dest: dict,
                     published: dict | None = None,
                     now: float | None = None) -> str:
    """'' when publishing now is within limits, else the defer reason.

    Deferral is not failure: the post stays ready and the next
    monitor cycle retries. Old history entries without a
    published_at timestamp are ignored (they predate this guard).
    """
    limits = limits_for(cfg, dest)
    if not any(limits.values()):
        return ""
    now = time.time() if now is None else now
    published = (state_mod.load_json(state_mod.PUBLISHED, {})
                 if published is None else published)
    times = _published_times(dest.get("name") or "", published)
    if limits["min_interval_minutes"] and times:
        gap = (now - times[-1]) / 60
        if gap < limits["min_interval_minutes"]:
            wait = int(limits["min_interval_minutes"] - gap) + 1
            return (f"فاصل النشر: آخر منشور منذ {int(gap)} دقيقة — "
                    f"يُؤجَّل {wait} دقيقة أخرى")
    if limits["max_per_hour"]:
        last_hour = [t for t in times if now - t < 3600]
        if len(last_hour) >= limits["max_per_hour"]:
            return (f"حد الساعة: {len(last_hour)}/"
                    f"{limits['max_per_hour']} منشورات — يُؤجَّل")
    if limits["max_per_day"]:
        last_day = [t for t in times if now - t < 86400]
        if len(last_day) >= limits["max_per_day"]:
            return (f"حد اليوم: {len(last_day)}/"
                    f"{limits['max_per_day']} منشورات — يُؤجَّل")
    return ""


# ------------------------------------------------------------- approval --

def approval_required(cfg: dict) -> bool:
    publish = (cfg.get("settings", {}) or {}).get("publish", {}) or {}
    return bool(publish.get("approval_required", False))


def load_approvals() -> dict:
    return state_mod.load_json(APPROVALS, {})


def approval_status(pid: str, dest_name: str,
                    approvals: dict | None = None) -> str:
    """'approved' / 'rejected' / 'pending' for one (post, destination)."""
    approvals = load_approvals() if approvals is None else approvals
    entry = (approvals.get(str(pid)) or {}).get(dest_name) or {}
    return entry.get("status") or "pending"


def set_approval(pid: str, dest_name: str, status: str) -> dict:
    approvals = load_approvals()
    approvals.setdefault(str(pid), {})[dest_name] = {
        "status": status,
        "at": datetime.now().isoformat(timespec="seconds"),
        "notified": True,
    }
    state_mod.save_json(APPROVALS, approvals)
    return approvals


def mark_approval_notified(pid: str, dest_name: str) -> bool:
    """True the first time (so the pending alert is sent once)."""
    approvals = load_approvals()
    entry = approvals.setdefault(str(pid), {}).setdefault(
        dest_name, {"status": "pending", "at": "", "notified": False})
    if entry.get("notified"):
        return False
    entry["notified"] = True
    state_mod.save_json(APPROVALS, approvals)
    return True


def main(argv: list[str] | None = None) -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="src.safety")
    ap.add_argument("--health", action="store_true",
                    help="run the health check and print the Arabic report")
    ap.add_argument("--notify", action="store_true",
                    help="also notify Telegram/WhatsApp on warn/error")
    a = ap.parse_args(argv)
    items = health_and_save(notify_on_issue=a.notify)
    print(format_health(items))
    if any(i["status"] == "error" for i in items):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
