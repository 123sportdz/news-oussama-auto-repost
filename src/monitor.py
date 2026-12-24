"""Monitor: process the URL queue — read, download, edit, draft/publish.

Discovery — honest note:
  Facebook gives NO public feed/API for pages you do not manage.
  Tested 2026-11-20 and FAILED: yt-dlp page/reels listing, RSSHub
  (Cloudflare block), mbasic curl, facebook-cli pages posts list
  (only managed pages). What DOES work:
    1. Browser check — open each source page in your own Chrome
       and take the latest post URLs.
    2. Paste a post/reel URL — fastest and 100% reliable.
  So the queue (state/queue.txt, one URL per line) is filled by
  (1) or (2); this script does everything else automatically.

Usage:
  python3 -m src.monitor              # process queue.txt (up to max per check)
  python3 -m src.monitor --url <url>  # add one URL to the queue and process it
  python3 -m src.monitor --dry-run    # show what would happen, change nothing
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from src.paths import project_root  # noqa: E402

# Data root: the repo root by default, or projects/<name>/ when
# NEWS_OUSSAMA_PROJECT is set (see src/paths.py). sys.path above
# stays the repo root — the code lives there, not in the project.
BASE = project_root()

from src import state as state_mod  # noqa: E402
from src.caption import build_caption, caption_for_destination  # noqa: E402
from src.config import (CONFIG_PATH, enabled_destinations, enabled_sources,  # noqa: E402
                        env, load_config, validate_config)
from src.downloader import download_video, post_id_from_url, post_info  # noqa: E402
from src.editor import watermark_photo, watermark_video  # noqa: E402
from src.publisher import (AuthPublishError, ConsentMissingError,  # noqa: E402
                         PublishError, TransientPublishError, publish,
                         token_for_destination)

QUEUE = BASE / "state" / "queue.txt"
READY = BASE / "state" / "ready.json"
PUBLISH_FAILED = BASE / "state" / "publish_failed.json"
DL = BASE / "state" / "downloads"

# A (post, destination) that fails with a per-video error this many
# times is abandoned: it stays ready but is never retried
# automatically. Auth, network and consent problems never count —
# the post is fine, the setup is not.
MAX_PUBLISH_ATTEMPTS = 3


def load_publish_failures() -> dict:
    """publish_failed.json as {post_id: {destination: record}}."""
    return state_mod.load_json(PUBLISH_FAILED, {})


def save_publish_failures(data: dict) -> None:
    state_mod.save_json(PUBLISH_FAILED, data)


def is_publish_abandoned(pid: str, dest_name: str) -> bool:
    rec = load_publish_failures().get(str(pid), {}).get(dest_name)
    return bool(rec and rec.get("abandoned"))


def record_publish_failure(pid: str, dest_name: str, error,
                           permanent: bool) -> tuple[int, bool, bool]:
    """Record one publish failure. Returns (attempts, just_abandoned,
    first_alert).

    Only permanent (per-video) errors count toward the give-up cap.
    Every kind of failure is recorded so the first one alerts once
    and repeats stay silent until the post succeeds or is abandoned.
    """
    data = load_publish_failures()
    per_post = data.setdefault(str(pid), {})
    rec = per_post.setdefault(dest_name, {"attempts": 0, "error": "",
                                         "alerted": False,
                                         "abandoned": False})
    rec["error"] = str(error)[:200]
    first_alert = not rec["alerted"]
    rec["alerted"] = True
    just_abandoned = False
    if permanent and not rec["abandoned"]:
        rec["attempts"] += 1
        if rec["attempts"] >= MAX_PUBLISH_ATTEMPTS:
            rec["abandoned"] = True
            just_abandoned = True
    save_publish_failures(data)
    return rec["attempts"], just_abandoned, first_alert


def clear_publish_failure(pid: str, dest_name: str) -> None:
    """Drop the failure record — the post published, or a manual
    retry starts fresh."""
    data = load_publish_failures()
    per_post = data.get(str(pid))
    if per_post and dest_name in per_post:
        del per_post[dest_name]
        if not per_post:
            del data[str(pid)]
        save_publish_failures(data)


def publish_commands(cfg: dict, record: dict) -> list[dict]:
    """Publish commands for one watermarked record.

    In draft mode these are saved only — nothing is published.
    In auto mode the caller may run them, but only when page_id is set
    and Professional Consent is approved; otherwise they stay queued.
    """
    settings = cfg.get("settings", {})
    cmds = []
    for d in cfg.get("destinations", []):
        if not d.get("enabled", True):
            continue
        text = caption_for_destination(cfg, d, record["caption"])
        if d.get("kind") == "profile":
            cmds.append({
                "destination": d["name"],
                "command": ["facebook-cli", "post", "create", "--message", text,
                            "--file", record["watermarked"]],
            })
        elif d.get("kind") == "tiktok":
            # No CLI command exists: the draft upload runs in-process
            # via the Content Posting API (see src/tiktok.py).
            cmds.append({"destination": d["name"],
                         "command": ["tiktok-inbox-draft",
                                     "@" + str(d.get("username")
                                               or "aljazaer7"),
                                     record["watermarked"]]})
        elif d.get("kind") == "instagram":
            account_id = d.get("account_id") or ""
            if not account_id:
                cmds.append({"destination": d["name"],
                             "blocked": "account_id missing — run "
                             "instagram-cli accounts and paste the "
                             "account id"})
            else:
                cmd = ["instagram-cli", "post-feed", "--account-id",
                       account_id, "--file", record["watermarked"]]
                wm = record["watermarked"]
                if not str(wm).lower().endswith((".jpg", ".jpeg", ".png",
                                                  ".webp")):
                    from pathlib import Path as _Path
                    stem = _Path(wm).stem
                    cmd += ["--cover",
                            str(_Path(wm).with_name(f"{stem}-cover.jpg"))]
                cmd += ["--caption", text]
                cmds.append({"destination": d["name"], "command": cmd})
        else:
            pid = d.get("page_id") or ""
            if not pid:
                cmds.append({"destination": d["name"],
                             "blocked": "page_id missing — publish once via the "
                             "browser, then post read returns owner_id"})
            else:
                cmds.append({
                    "destination": d["name"],
                    "command": ["facebook-cli", "pages", "posts", "create",
                                "--page-id", pid, "--text", text,
                                "--privacy", "PUBLIC",
                                "--file", record["watermarked"]],
                })
    return cmds


def file_sha256(path: Path | str) -> str:
    """SHA-256 of a media file — the content fingerprint for dedup."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_duplicate_by_hash(seen: dict, content_hash: str,
                           exclude_pid: str = "") -> str | None:
    """Post id of an earlier post with the same video/photo bytes, if any.

    Source pages often repost the same clip under a new post id — post_id
    dedup alone would publish it twice.
    """
    for pid, rec in seen.items():
        if pid != str(exclude_pid) and rec.get("content_hash") == content_hash:
            return str(pid)
    return None


def _parse_window(window: str) -> tuple[int, int] | None:
    try:
        start, end = window.split("-", 1)
        sh, sm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
        return (sh * 60 + sm, eh * 60 + em)
    except (ValueError, AttributeError):
        return None


def in_publish_window(windows: list[str] | None,
                      now: datetime | None = None) -> bool:
    """True when publishing is allowed now. Empty list = always allowed.

    Windows are local-time "HH:MM-HH:MM" ranges; overnight ranges
    (e.g. "22:00-01:00") work too.
    """
    if not windows:
        return True
    now = now or datetime.now()
    minute = now.hour * 60 + now.minute
    for window in windows:
        parsed = _parse_window(window)
        if parsed is None:
            continue
        start, end = parsed
        if start <= end:
            if start <= minute < end:
                return True
        elif minute >= start or minute < end:
            return True
    return False


def next_window_start(windows: list[str] | None,
                      now: datetime | None = None) -> str | None:
    """Start ("HH:MM") of the next publish window, or None if always open."""
    if not windows:
        return None
    now = now or datetime.now()
    minute = now.hour * 60 + now.minute
    starts = sorted(
        p[0] for w in windows if (p := _parse_window(w)) is not None)
    if not starts:
        return None
    for start in starts:
        if start > minute:
            return f"{start // 60:02d}:{start % 60:02d}"
    first = starts[0]
    return f"{first // 60:02d}:{first % 60:02d}"


def effective_publish_windows(cfg: dict,
                              now: datetime | None = None) -> list[str]:
    """Publish windows in force now.

    When settings.publish.auto_best_time is on and
    state/best_time.json holds fresh (<= 7 days) windows from the
    Pages' own audience data, those win — the audience beats a
    hand-written guess. Otherwise the configured windows. A missing
    or stale best-time file falls back silently to the configured
    windows, so publishing never blocks on insights.
    """
    publish = cfg.get("settings", {}).get("publish", {}) or {}
    configured = publish.get("windows") or []
    if not publish.get("auto_best_time"):
        return configured
    try:
        from src.stats import BEST_TIME_MAX_AGE_DAYS, load_best_time
        best = load_best_time()
    except Exception:  # noqa: BLE001 — insights must never block publishing
        return configured
    now = now or datetime.now()
    windows: list[str] = []
    for entry in best.values():
        refreshed = entry.get("refreshed_at") or ""
        try:
            age = (now - datetime.fromisoformat(refreshed)).days
        except ValueError:
            continue
        if age <= BEST_TIME_MAX_AGE_DAYS:
            windows.extend(entry.get("windows") or [])
    return sorted(set(windows)) or configured


def refresh_ready(cfg: dict) -> dict:
    """Recompute publish commands for ready posts from the CURRENT config,
    so a page_id filled in later unblocks them without reprocessing."""
    ready = state_mod.load_json(READY, {})
    for rec in ready.values():
        if "caption" in rec and "watermarked" in rec:
            rec["publish"] = publish_commands(cfg, rec)
    state_mod.save_json(READY, ready)
    return ready


def media_duration(path: Path) -> float:
    """Video duration in seconds (ffprobe); 0.0 when unreadable."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            text=True, capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return 0.0
    try:
        return float((result.stdout or "0").strip() or 0)
    except ValueError:
        return 0.0


def media_ok(path: Path, is_photo: bool = False) -> bool:
    """True when a downloaded/edited media file is complete and readable.

    A killed ffmpeg leaves a big file behind with no moov atom — size
    alone cannot tell it apart from a good file (seen 2026-11-20: a
    39.8 MB watermarked mp4 was corrupt). ffprobe/PIL actually reads it.
    """
    if not path.exists() or path.stat().st_size == 0:
        return False
    if is_photo:
        try:
            from PIL import Image
            with Image.open(path) as im:
                im.verify()
            return True
        except Exception:  # noqa: BLE001 — any unreadable image is bad
            return False
    return media_duration(path) > 0


def known_post_ids(seen: dict) -> set[str]:
    """Every id a seen post is known by.

    The browser /reel/ id and the facebook-cli post id are DIFFERENT
    numbers for the same reel (seen live 2026-11-20), and the yt-dlp
    fallback keys by the URL id while the CLI keys by its own fbid.
    Checking only one namespace re-queues already-processed reels.
    """
    ids = set(seen.keys())
    for rec in seen.values():
        if isinstance(rec, dict):
            if rec.get("url_id"):
                ids.add(str(rec["url_id"]))
            if rec.get("post_id"):
                ids.add(str(rec["post_id"]))
    return ids


def process_url(url: str, cfg: dict) -> dict:
    """Process one post URL: read -> download -> edit -> record.

    Skips posts already in seen.json (never repost the same post_id) —
    unless their watermarked file is missing or corrupt, in which case
    the post is re-processed instead of trusting a broken file.
    Returns the record (new or already-seen).
    """
    info = post_info(url)
    pid = str(info["post_id"])
    url_id = post_id_from_url(url)
    wm_settings = cfg["settings"].get("watermark", {})
    editor = cfg["settings"].get("editor", {})
    wm_enabled = bool(wm_settings.get("enabled", True))
    is_photo = (info.get("media_type") or "").lower().find("photo") >= 0
    # watermark disabled → the raw file IS the publishable file
    wm = (DL / f"{pid}.{'jpg' if is_photo else 'mp4'}" if not wm_enabled
          else DL / f"{pid}-watermarked.{'jpg' if is_photo else 'mp4'}")
    seen = state_mod.load_json(state_mod.SEEN, {})
    found_pid = pid if pid in seen else (
        url_id if url_id and url_id in seen else None)
    if found_pid is not None:
        # the files are named by the id the post was first seen under
        seen_wm = (DL / f"{found_pid}.{'jpg' if is_photo else 'mp4'}"
                   if not wm_enabled else
                   DL / f"{found_pid}-watermarked.{'jpg' if is_photo else 'mp4'}")
        if media_ok(seen_wm, is_photo):
            print(f"SKIP already seen: {found_pid} "
                  f"({info['caption'][:60]})")
            return seen[found_pid]
        print(f"seen {found_pid} but watermarked file is missing/corrupt — "
              f"re-processing")

    print(f"NEW: {pid} | {info['owner']} | {info['created']} | {info['caption']}")
    DL.mkdir(parents=True, exist_ok=True)
    raw = DL / f"{pid}.{'jpg' if is_photo else 'mp4'}"
    if not media_ok(raw, is_photo):
        download_video(url, raw)
    if not is_photo:
        # Quality filter: ignore clips shorter than the configured
        # minimum (editor.min_duration_seconds, 0 = off). A duration
        # of 0 means "unreadable" — that is a download problem, not a
        # short clip, so it is not filtered here.
        min_duration = int(editor.get("min_duration_seconds", 0) or 0)
        if min_duration > 0:
            duration = media_duration(raw)
            if 0 < duration < min_duration:
                raise SystemExit(
                    f"too short ({duration:.1f}s < {min_duration}s) — "
                    f"skipped by the quality filter "
                    f"(editor.min_duration_seconds)")
    content_hash = file_sha256(raw)
    seen = state_mod.load_json(state_mod.SEEN, {})
    dup = find_duplicate_by_hash(seen, content_hash, exclude_pid=pid)
    if dup:
        dup_rec = seen[dup]
        dup_wm = Path(dup_rec.get("watermarked") or "")
        if media_ok(dup_wm, is_photo):
            print(f"DUPLICATE content of {dup} — skipping re-edit/repost")
            raw.unlink(missing_ok=True)
            state_mod.mark_seen(pid, {**info, "content_hash": content_hash,
                                      "duplicate_of": dup,
                                      "url_id": url_id})
            return dup_rec
        print(f"DUPLICATE content of {dup} but its watermarked file is "
              f"corrupt — re-editing")
    if wm_enabled and not media_ok(wm, is_photo):
        if is_photo:
            watermark_photo(raw, wm, size=int(wm_settings.get("size_px", 320)),
                            margin=int(wm_settings.get("margin_px", 30)))
        else:
            watermark_video(
                raw, wm,
                size_px=int(wm_settings.get("size_px", 194)),
                margin=int(wm_settings.get("margin_px", 30)),
                position=wm_settings.get("position", "bottom-right"),
                crop_to_9x16=bool(editor.get("crop_to_9x16", False)),
                max_duration_seconds=int(editor.get("max_duration_seconds", 0)),
                loudnorm=bool(editor.get("loudnorm", False)),
            )
    record = {**info, "raw": str(raw), "watermarked": str(wm),
              "content_hash": content_hash, "url_id": url_id}
    state_mod.mark_seen(pid, record)
    return record


FAILED = BASE / "state" / "failed.txt"
LOCK = BASE / "state" / "monitor.lock"


class RunLock:
    """One processing run at a time (cron vs manual vs dashboard).

    Without this, the 30-min cron and a manual/dashboard run process the
    same queue at once: two ffmpeg re-encodes on a 1.5-CPU box each run
    at half speed and both hit the 300s timeout (seen 2026-11-20), and
    both write the same ready.json. The lock file holds the owner's PID;
    a lock whose PID is dead is stale and gets taken over.
    """

    def __init__(self, path: Path = LOCK) -> None:
        self.path = path
        self.acquired = False

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            self.acquired = True
            return True
        except FileExistsError:
            try:
                pid = int(self.path.read_text().strip())
                os.kill(pid, 0)  # alive?
                return False
            except (ValueError, ProcessLookupError, PermissionError,
                    OSError):
                self.path.unlink(missing_ok=True)
                return self.__enter__()

    def __exit__(self, *exc) -> bool:
        if self.acquired:
            self.path.unlink(missing_ok=True)
        return False


def process_queue(cfg: dict, urls: list[str], limit: int,
                  dry_run: bool = False) -> tuple[list[str], list[str]]:
    """Process up to ``limit`` URLs. Returns (done, remaining).

    Progress is saved after EVERY url (ready.json + queue.txt), and one
    failing url is recorded in state/failed.txt instead of stalling or
    losing the whole batch — a hung or broken download used to block
    everything with no timeout and no saved progress. A second run
    (cron/manual/dashboard) while one holds the lock does nothing and
    leaves the queue untouched.
    """
    with RunLock() as locked:
        if not locked:
            print("another processing run is already active — skipping")
            return [], urls
        return _process_queue_locked(cfg, urls, limit, dry_run)


MAX_FAILED_ATTEMPTS = 3


def load_failed() -> dict[str, dict]:
    """failed.txt as {url: {error, attempts}} — one line per failure."""
    out: dict[str, dict] = {}
    if not FAILED.exists():
        return out
    for line in FAILED.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split(" | ")]
        url = parts[0]
        attempts = 1
        error = parts[1] if len(parts) > 1 else ""
        for part in parts[2:]:
            if part.startswith("attempts:"):
                try:
                    attempts = int(part.split(":", 1)[1])
                except ValueError:
                    attempts = 1
        out[url] = {"error": error, "attempts": attempts}
    return out


def save_failed(failed: dict[str, dict]) -> None:
    FAILED.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{url} | {info.get('error', '')} | "
             f"attempts:{info.get('attempts', 1)}"
             for url, info in failed.items()]
    FAILED.write_text("\n".join(lines) + ("\n" if lines else ""),
                      encoding="utf-8")


def _process_queue_locked(cfg: dict, urls: list[str], limit: int,
                          dry_run: bool = False) -> tuple[list[str],
                                                         list[str]]:
    ready = refresh_ready(cfg)
    failed = load_failed()
    done, remaining = [], []
    for i, url in enumerate(urls[:limit]):
        if dry_run:
            print(f"[dry-run] would process {url}")
            remaining.append(url)
            continue
        try:
            rec = process_url(url, cfg)
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            # SystemExit is what process_url raises on download/read
            # failures — it is a BaseException, not an Exception.
            attempts = failed.get(url, {}).get("attempts", 0) + 1
            print(f"FAILED {url}: {exc} (attempt {attempts}/"
                  f"{MAX_FAILED_ATTEMPTS})")
            # transient failure (network blip, Facebook hiccup): keep it
            # for the next run instead of losing it forever; after the
            # max attempts it stays in failed.txt and is never retried.
            failed[url] = {"error": str(exc), "attempts": attempts}
            if attempts >= MAX_FAILED_ATTEMPTS:
                print(f"  giving up on {url} after {attempts} attempts — "
                      f"see state/failed.txt")
            save_failed(failed)
            continue
        failed.pop(url, None)
        save_failed(failed)
        rec["publish"] = publish_commands(cfg, rec)
        ready[str(rec["post_id"])] = rec
        done.append(url)
        state_mod.save_json(READY, ready)
        rest = urls[i + 1:]
        QUEUE.write_text("\n".join(rest) + ("\n" if rest else ""))
    remaining += urls[limit:]
    state_mod.save_json(READY, ready)
    return done, remaining


def requeue_failed(urls: list[str]) -> list[str]:
    """Prepend failed URLs with attempts left to the queue (deduped).

    The failed.txt entry is deliberately kept in place: dropping it
    here would reset the attempts counter, so the next failure would
    record attempt 1 again and the URL would be retried forever
    instead of giving up after MAX_FAILED_ATTEMPTS. The entry is
    removed only when the retry succeeds (see _process_queue_locked).
    """
    failed = load_failed()
    retry = [u for u, info in failed.items()
             if info.get("attempts", 1) < MAX_FAILED_ATTEMPTS
             and u not in urls]
    return retry + urls


def publish_ready(cfg: dict, token: str = "") -> None:
    """Auto mode: publish every ready post to destinations not yet done.

    Each (post_id, destination) is published at most once — see
    state.mark_published. Consent errors leave the post queued.

    The token is resolved PER DESTINATION via token_for_destination
    (per-page FB_PAGE_ACCESS_TOKEN_<page_id> or the env var in the
    destination's token_env first, the shared FB_PAGE_ACCESS_TOKEN
    only as a fallback) — a token for one Page is never sent for
    another. ``token`` here is only that shared fallback.
    """
    ready = state_mod.load_json(READY, {})
    windows = effective_publish_windows(cfg)
    if not in_publish_window(windows):
        print(f"  ⏸ outside publish window; next window starts "
              f"{next_window_start(windows)}")
        return
    shared = token or env("FB_PAGE_ACCESS_TOKEN")
    published_count = 0
    failed: list[str] = []
    for pid, rec in ready.items():
        for dest in cfg.get("destinations", []):
            if not dest.get("enabled", True):
                continue
            name = dest["name"]
            text = caption_for_destination(cfg, dest, rec["caption"])
            if state_mod.is_published(pid, name):
                continue
            if is_publish_abandoned(pid, name):
                print(f"  ⛔ {pid} → {name}: abandoned after "
                      f"{MAX_PUBLISH_ATTEMPTS} publish attempts")
                continue
            # Safety round guards (src/safety.py): approval, then
            # originality, then rate limits. All defer, none drop.
            from src import safety as safety_mod
            if safety_mod.approval_required(cfg):
                status = safety_mod.approval_status(pid, name)
                if status == "rejected":
                    print(f"  🚫 {pid} → {name}: مرفوض في وضع الموافقة")
                    continue
                if status != "approved":
                    print(f"  ✋ {pid} → {name}: يستنى الموافقة في اللوحة")
                    if safety_mod.mark_approval_notified(pid, name):
                        from src.notify import notify
                        notify(f"✋ NEWS OUSSAMA — مقطع يستنى الموافقة\n"
                               f"{(rec.get('caption') or '')[:120]}\n"
                               f"الوجهة: {name} — وافق أو ارفض من اللوحة")
                    continue
            report = safety_mod.check_originality(cfg, rec, dest)
            if report["issues"]:
                print(f"  🔎 أصالة {pid} → {name}: "
                      f"{report['score']}/100 — "
                      + "؛ ".join(report["issues"]))
            if safety_mod.originality_blocks(cfg, report):
                print(f"  ⛔ {pid} → {name}: محظور بفحص الأصالة "
                      f"({report['score']}/100)")
                continue
            defer = safety_mod.check_rate_limit(cfg, dest)
            if defer:
                print(f"  ⏸ {pid} → {name}: {defer}")
                continue
            try:
                result = publish(
                    dest, text, rec["watermarked"],
                    token_for_destination(dest, shared),
                    tiktok_transform=(cfg.get("settings", {})
                                      .get("tiktok_transform")))
            except ConsentMissingError as exc:
                print(f"  ⏸ {name}: {exc}")
                _, _, first = record_publish_failure(
                    pid, name, exc, permanent=False)
                if first:
                    failed.append(f"{name}: موافقة Professional Consent ناقصة")
                continue
            except (AuthPublishError, TransientPublishError) as exc:
                print(f"  ❌ {name}: {exc}")
                _, _, first = record_publish_failure(
                    pid, name, exc, permanent=False)
                if first:
                    failed.append(f"{name}: {exc}")
                continue
            except PublishError as exc:
                print(f"  ❌ {name}: {exc}")
                _, just_abandoned, first = record_publish_failure(
                    pid, name, exc, permanent=True)
                if just_abandoned:
                    failed.append(f"⛔ {name}: توقف بعد "
                                  f"{MAX_PUBLISH_ATTEMPTS} محاولات — {exc}")
                elif first:
                    failed.append(f"{name}: {exc}")
                continue
            clear_publish_failure(pid, name)
            if isinstance(result, dict):
                result = {**result,
                          "published_at": int(__import__("time").time())}
            state_mod.mark_published(pid, name, result)
            safety_mod.register_published_phash(
                pid, report.get("phash") or "", name)
            print(f"  ✅ published to {name}: {result}")
            published_count += 1
    if published_count or failed:
        from src.notify import notify
        lines = ["📰 NEWS OUSSAMA — نتيجة فحص النشر"]
        if published_count:
            lines.append(f"✅ تنشر: {published_count}")
        for item in failed[:5]:
            lines.append(f"❌ {item}")
        if len(failed) > 5:
            lines.append(f"… و {len(failed) - 5} أخطاء أخرى")
        notify("\n".join(lines))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="src.monitor")
    ap.add_argument("--url", action="append", default=[])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--discover", action="store_true",
                    help="find new posts from source pages first "
                    "(needs Playwright + one-time Facebook login)")
    ap.add_argument("--config", default=str(CONFIG_PATH))
    a = ap.parse_args(argv)

    try:
        cfg = load_config(a.config)
    except (FileNotFoundError, OSError, ValueError) as exc:
        print(f"❌ cannot load config {a.config}: {exc}")
        return
    for problem in validate_config(cfg):
        print(f"  ! config: {problem}")
    print(f"Sources enabled: {[s['name'] for s in enabled_sources(cfg)]}")
    print(f"Destinations enabled: {[d['name'] for d in enabled_destinations(cfg)]}")
    settings = cfg.get("settings") or {}
    publish = settings.get("publish") or {}
    print(f"Publish mode: {publish.get('mode', 'draft')} | "
          f"check every {settings.get('check_every_minutes', 30)} min | "
          f"max {settings.get('max_posts_per_check', 3)} per check")

    # state/ is what prevents re-publishing — back it up daily, but a
    # backup failure must never block the run.
    try:
        from src.backup import backup_state_if_due
        backup_cfg = settings.get("backup") or {}
        dest = backup_state_if_due(
            max_age_hours=int(backup_cfg.get("max_age_hours", 24) or 24),
            keep=int(backup_cfg.get("keep", 7) or 7))
        if dest:
            print(f"  💾 state backed up to {dest}")
    except Exception as exc:  # noqa: BLE001 — backup is best-effort
        print(f"  ! state backup failed (continuing): {exc}")

    try:
        from src.safety import health_and_save
        health = health_and_save(cfg, notify_on_issue=True)
        bad = [i for i in health if i["status"] != "ok"]
        if bad:
            print(f"  🩺 فحص الصحة: {len(bad)} تحذير/خطأ — "
                  + "؛ ".join(f"{i['name']}: {i['detail']}" for i in bad[:3]))
    except Exception as exc:  # noqa: BLE001 — health never blocks the run
        print(f"  ! health check failed (continuing): {exc}")

    if a.discover:
        from src.discover import discover_all
        print("Discovering new posts from source pages …")
        try:
            report = discover_all(cfg)
        except SystemExit as exc:
            print(f"Discovery skipped: {exc}")
        else:
            for name, r in report.items():
                if r.get("error"):
                    print(f"  {name}: خطأ — {r['error']}")

    if a.url:
        QUEUE.parent.mkdir(parents=True, exist_ok=True)
        existing = QUEUE.read_text().splitlines() if QUEUE.exists() else []
        for u in a.url:
            if u not in existing:
                existing.append(u)
        QUEUE.write_text("\n".join(existing) + "\n")

    urls = [l.strip() for l in QUEUE.read_text().splitlines()
            if l.strip()] if QUEUE.exists() else []
    if not a.dry_run:
        # failed URLs with attempts left get retried, not lost forever
        urls = requeue_failed(urls)
    refresh_ready(cfg)
    if not urls:
        print("Queue is empty (state/queue.txt). Add a post URL with --url, "
              "or wait for the browser check to fill it.")
        print("Sources to check next:")
        for s in enabled_sources(cfg):
            print(f"  - {s['name']}: {s['url']}")
        return

    done, remaining = process_queue(cfg, urls,
                                    int(settings.get("max_posts_per_check", 3)),
                                    dry_run=a.dry_run)
    QUEUE.write_text("\n".join(remaining) + ("\n" if remaining else ""))
    ready = state_mod.load_json(READY, {})
    print(f"\nProcessed {len(done)}, ready in state/ready.json: {len(ready)}, "
          f"remaining in queue: {len(remaining)}")
    if publish.get("mode") == "draft":
        print("Mode is draft: nothing was published. Review state/ready.json, "
              "then publish each watermarked file.")
    elif not a.dry_run:
        publish_ready(cfg)

    # Retention: downloads/ grows forever (441 MB on the VM on
    # 2026-11-22). Delete old files of fully-published posts — but a
    # cleanup failure must never block the run.
    try:
        from src.cleanup import cleanup_downloads
        result = cleanup_downloads(cfg)
        if result["deleted"]:
            print(f"  🧹 cleanup: deleted {len(result['deleted'])} file(s), "
                  f"freed {result['freed_bytes'] / (1024 * 1024):.1f} MB")
    except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
        print(f"  ! cleanup failed (continuing): {exc}")


if __name__ == "__main__":
    main()
