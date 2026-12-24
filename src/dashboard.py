"""Local web dashboard (Python standard library only — no Flask needed).

Usage:
  python3 -m src.dashboard            # http://127.0.0.1:8080
  python3 -m src.dashboard --port 8000

Features:
- Edit sources and destinations in the browser (add / enable / disable /
  delete, set page_id), saved straight to config.yaml.
- Queue a post URL, then download + watermark it from the browser
  (button "سحب") — the queue is processed in the background.
- See ready/draft posts with a video preview, a download link, and a
  real "نشر" button per destination (or "نشر للكل"). Publishing runs
  in the background; the result appears in the status banner.
- See seen + published history.
- Set up Page tokens (🔑 توكنات الصفحات): paste each Page token, it is
  validated against the Graph API and written to the local .env —
  no file download needed, and tokens are never shown in full.
- Download the generated config.yaml.
"""
from __future__ import annotations

import argparse
import base64
import hmac
import html
import json
import mimetypes
import os
import re
import sys
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from src.paths import project_name, project_root  # noqa: E402

# Data root: the repo root by default, or projects/<name>/ when
# NEWS_OUSSAMA_PROJECT is set (see src/paths.py). sys.path above
# stays the repo root — the code lives there, not in the project.
BASE = project_root()

from src import tokens as tokens_mod  # noqa: E402
from src.caption import build_caption, caption_for_destination  # noqa: E402
from src.config import env, load_config, save_config  # noqa: E402
from src import state as state_mod  # noqa: E402
from src.diagnostics import DIAGNOSTICS, run_and_save  # noqa: E402
from src.discover import discover_all  # noqa: E402
from src.monitor import (DL, QUEUE, READY, RunLock, _parse_window,  # noqa: E402
                         clear_publish_failure,
                         effective_publish_windows, in_publish_window,
                         load_publish_failures, next_window_start,
                         process_queue, process_url, publish_commands,
                         record_publish_failure, refresh_ready)
from src.publisher import (AuthPublishError, ConsentMissingError,  # noqa: E402
                         PublishError, TransientPublishError, publish,
                         token_for_destination)
from src import safety as safety_mod  # noqa: E402
from src.stats import STATS, refresh_stats  # noqa: E402

STATUS = BASE / "state" / "last_action.json"
_JOBS = {"running": 0}

CSS = """
:root{--gold:#f5c518;--gold-dim:#c9a227;--bg:#0c0c0e;--card:#16171b;
--card2:#1d1e24;--border:#26272e;--text:#f4f4f5;--muted:#9a9aa5;
--green:#22c55e;--red:#ef4444;--radius:14px}
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
margin:0;background:var(--bg);color:var(--text);direction:rtl;line-height:1.6}
.wrap{max-width:1060px;margin:0 auto;padding:20px 16px 60px}
header{display:flex;align-items:center;gap:14px;padding:18px 20px;
background:linear-gradient(135deg,#16171b,#0c0c0e 60%);
border:1px solid var(--border);border-radius:var(--radius);margin-bottom:18px}
header img.logo{width:64px;height:64px;border-radius:50%;
border:2px solid var(--gold);background:#000;flex:none}
header h1{margin:0;font-size:22px;color:var(--gold);line-height:1.3}
header p{margin:2px 0 0;color:var(--muted);font-size:13px}
.mode-badge{margin-inline-start:auto;flex:none;background:var(--gold);
color:#111;font-weight:700;font-size:13px;padding:6px 14px;border-radius:999px}
.mode-badge.draft{background:#3f3f46;color:#fff}
a{color:var(--gold);text-decoration:none}
a:hover{text-decoration:underline}
.card{background:var(--card);border:1px solid var(--border);
border-radius:var(--radius);padding:18px 20px;margin-bottom:18px}
.card h2{margin:0 0 12px;font-size:17px;color:var(--gold)}
.card h2 .count{color:var(--muted);font-size:13px;font-weight:400}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:18px}
.stat{background:var(--card);border:1px solid var(--border);
border-radius:var(--radius);padding:14px 16px}
.stat .num{font-size:26px;font-weight:800;color:var(--gold);line-height:1.1}
.stat .lbl{color:var(--muted);font-size:13px}
input,select,textarea{background:var(--card2);color:var(--text);
border:1px solid var(--border);border-radius:8px;padding:8px 10px;margin:2px}
input:focus,select:focus{outline:2px solid var(--gold);outline-offset:1px}
button{background:#26272e;color:var(--text);border:1px solid var(--border);
border-radius:9px;padding:8px 16px;margin:2px;cursor:pointer;font-size:14px}
button:hover{border-color:var(--gold)}
button.publish,button.primary{background:var(--gold);color:#111;
font-weight:700;border-color:var(--gold)}
button.publish:hover,button.primary:hover{background:#ffd83d}
button.danger{background:transparent;color:var(--red);border-color:#5b2323}
button:disabled{opacity:.5;cursor:wait}
body.busy button.publish,body.busy button.primary{opacity:.55;pointer-events:none}
form{display:inline}
table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid var(--border);padding:10px 8px;
text-align:right;vertical-align:middle}
th{color:var(--muted);font-size:13px;font-weight:600}
tr:hover td{background:var(--card2)}
code{font-size:12px;word-break:break-all;background:#00000055;
padding:2px 6px;border-radius:6px}
.ok{color:var(--green)} .bad{color:var(--red)}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;
font-weight:700;background:#26272e}
.badge.ok{background:#052e16;color:var(--green)}
.badge.warn{background:#451a03;color:#fbbf24}
.badge.bad{background:#450a0a;color:#ef4444}
.status{padding:12px 16px;border-radius:10px;margin-bottom:18px;
border:1px solid var(--gold);background:#1a1503}
.status.ok{border-color:var(--green);background:#04160a}
.status.bad{border-color:var(--red);background:#1c0505}
.post-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.post{background:var(--card2);border:1px solid var(--border);
border-radius:12px;padding:14px}
.post video,.post img{width:100%;max-height:300px;object-fit:cover;
border-radius:10px;display:block;margin-bottom:10px;background:#000}
.post .cap{font-weight:600;margin-bottom:6px}
.post .meta{color:var(--muted);font-size:13px;margin-bottom:10px}
.post .actions{display:flex;flex-wrap:wrap;gap:4px;align-items:center}
details{font-size:12px;color:var(--muted);margin-top:8px}
footer{color:var(--muted);font-size:12px;text-align:center;margin-top:24px}
@media(max-width:640px){.stats{grid-template-columns:1fr 1fr}
.post-grid{grid-template-columns:1fr}header h1{font-size:18px}}
"""


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


_TOKEN_BADGES = {
    "ok": '<span class="badge ok">✅ صالح</span>',
    "configured": '<span class="badge warn">⚠️ محفوظ — ما تتحققش بعد</span>',
    "invalid": '<span class="badge bad">❌ غير صالح</span>',
    "missing": '<span class="badge">⭕ ناقص</span>',
}


def _save_tokens(cfg: dict, form: dict) -> tuple[list[str], bool]:
    """Validate pasted Page tokens and save the valid ones to .env.

    Returns (messages, all_ok). A token that fails validation is
    NEVER written to .env — the old (or missing) token stays as-is.
    """
    get = lambda k: (form.get(k) or [""])[0]  # noqa: E731
    stored = tokens_mod.load_token_status()
    messages: list[str] = []
    all_ok = True
    for row in tokens_mod.destination_token_status(cfg):
        raw = get(f"token_{row['page_id']}").strip()
        if not raw:
            continue
        result = tokens_mod.validate_token(raw, row["page_id"])
        stored[row["page_id"]] = {
            **result,
            "token_fingerprint": tokens_mod.token_fingerprint(raw),
            "checked_at": tokens_mod.now_iso(),
        }
        if result["ok"]:
            tokens_mod.write_env_tokens({row["env_key"]: raw})
            messages.append(
                f"✅ {row['name']}: توكن صالح — الصفحة «{result['page_name']}»"
                f" — تحفظ في .env")
        else:
            all_ok = False
            messages.append(f"❌ {row['name']}: {result['error']} — ما تحفظش")
    tokens_mod.save_token_status(stored)
    if not messages:
        messages.append("ما الصقت حتى توكن — الصق التوكن في الخانة واضغط حفظ")
        all_ok = False
    return messages, all_ok


def tokens_page(message: str = "", ok: bool = True) -> str:
    """🔑 توكنات الصفحات — paste, validate, save to .env.

    This is the fix for the .env delivery problem: the file download
    kept failing, so the tokens are pasted here instead. Full token
    values are never rendered — only the masked form.
    """
    cfg = load_config()
    rows = tokens_mod.destination_token_status(cfg)
    status_html = ""
    if message:
        cls = "status ok" if ok else "status bad"
        status_html = (f'<div class="{cls}">{esc(message)}</div>')
    cards = []
    for row in rows:
        detail = ""
        if row["status"] == "ok":
            detail = (f'الصفحة: {esc(row["page_name"] or "؟")}'
                      f' • تحقق {esc(row["checked_at"])}')
        elif row["status"] == "invalid" and row["error"]:
            detail = (f'{esc(row["error"])}'
                      f' • تحقق {esc(row["checked_at"])}')
        elif row["status"] == "configured":
            detail = "محفوظ في .env — الصقو من جديد باش يتحقق منو"
        remove_btn = ""
        if row["present"]:
            remove_btn = (
                f'<form method="post" action="/tokens-remove">'
                f'<input type="hidden" name="page_id" value="{esc(row["page_id"])}">'
                f'<button class="danger">🗑 حذف التوكن</button></form>')
        cards.append(f"""
<div class="card">
<h2>{esc(row["name"])} <span class="count">page_id {esc(row["page_id"])}</span></h2>
<p>{_TOKEN_BADGES[row["status"]]} {f"<code>{esc(row['masked'])}</code>" if row["masked"] else ""}</p>
{f"<p style='color:var(--muted);font-size:13px'>{detail}</p>" if detail else ""}
<form method="post" action="/tokens">
<input type="password" name="token_{esc(row["page_id"])}" placeholder="الصق توكن الصفحة هنا" style="width:70%" autocomplete="off">
<button class="primary">💾 حفظ وتحقق</button>
</form>
{remove_btn}
</div>""")
    user_token = env("FB_USER_ACCESS_TOKEN")
    refresh_card = f"""
<div class="card">
<h2>🔄 تجديد التوكنات بزر واحد</h2>
<p style="color:var(--muted);font-size:13px">الصق الـ User Token الطويل الأمد (60 يوم) مرة وحدة — من بعدها زر التجديد يجيب توكن جديد لكل صفحة بلا متصفح. الـ User Token يموت بعد 60 يوم: كي يموت، الصق واحد جديد من Graph API Explorer.</p>
<p>{f"المحفوظ: <code>{esc(tokens_mod.mask_token(user_token))}</code>" if user_token else "⭕ ما كاين حتى User Token محفوظ"}</p>
<form method="post" action="/tokens-user">
<input type="password" name="user_token" placeholder="الصق الـ User Token الطويل الأمد" style="width:70%" autocomplete="off">
<button class="primary">💾 حفظ الـ User Token</button>
</form>
<form method="post" action="/tokens-refresh"><button class="primary">🔄 جدّد توكنات الصفحات</button></form>
</div>"""
    return f"""<!DOCTYPE html><html lang="ar"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NEWS OUSSAMA — توكنات الصفحات</title><style>{CSS}</style></head><body>
<div class="wrap">
<header>
<img class="logo" src="/logo" alt="NEWS OUSSAMA">
<div><h1>🔑 توكنات الصفحات</h1><p>النشر التلقائي عبر Graph API يحتاج توكن طويل الأمد لكل صفحة</p></div>
</header>
{status_html}
<p><a href="/">← رجوع للوحة التحكم</a></p>
<div class="card">
<h2>منين نجيب التوكن؟</h2>
<p>الطريقة الكاملة في <a href="https://github.com/123sportdz/news-oussama-auto-repost/blob/main/docs/get-page-tokens.md">docs/get-page-tokens.md</a> — باختصار: من تطبيق NEWS OUSSAMA (App ID 4770375176523569) جيب User Token من Graph API Explorer، بدّلو لطويل الأمد، وجيب توكن كل صفحة من <code>/me/accounts</code> (NewsDz9) أو من عقدة الصفحة مباشرة (الجزائر سبعة). الصق كل توكن في خانته هنا — يتحقق منو (نوع PAGE، صلاحية <code>pages_manage_posts</code>، والـ id يطابق الصفحة) ويتحفظ وحدو في ملف <code>.env</code> المحلي.</p>
<p style="color:var(--muted);font-size:13px">التوكن ما يتبعتش لأي جهة غير graph.facebook.com للتحقق، وما يبانش كامل أبدا — غير أول 4 وآخر 4 حروف. <code>.env</code> ما يدخلش في Git.</p>
</div>
{refresh_card}
{"".join(cards)}
<p style="color:var(--muted)">البروفايل ينشر عبر facebook-cli — ما يحتاجش توكن.</p>
<footer>NEWS OUSSAMA • إعادة النشر التلقائية</footer>
</div>
</body></html>"""


def row_form(action: str, fields: dict, label: str,
             button_class: str = "") -> str:
    inputs = "".join(
        f'<input name="{esc(k)}" value="{esc(v)}" placeholder="{esc(k)}" size="18">'
        for k, v in fields.items())
    cls = f' class="{button_class}"' if button_class else ""
    return (f'<form method="post" action="{action}">{inputs}'
            f'<button{cls}>{esc(label)}</button></form>')


# ---------------------------------------------------------------- status ---

def set_status(message: str, ok: bool = True) -> None:
    try:
        state_mod.save_json(STATUS, {"message": message, "ok": ok})
    except Exception:
        pass


def get_status() -> dict:
    return state_mod.load_json(STATUS, {})


# ------------------------------------------------------- background jobs ---

def _publish_one(cfg: dict, pid: str, dest_name: str,
                 token: str = "", scheduled_at: int | None = None,
                 ) -> tuple[bool, str]:
    """Publish one ready post to one destination. Returns (ok, message).

    The token is resolved PER DESTINATION via
    publisher.token_for_destination (per-page
    FB_PAGE_ACCESS_TOKEN_<page_id> or the env var in the destination's
    token_env first, the shared FB_PAGE_ACCESS_TOKEN only as a
    fallback). A token for NewsDz9 must never be sent for aljazaer07.
    With ``scheduled_at`` the post is scheduled for that Unix time
    instead of published now (the publish-window check does not apply
    — the post goes live at the chosen time, not now).
    """
    windows = effective_publish_windows(cfg)
    if scheduled_at is None and not in_publish_window(windows):
        return False, (f"⏸ خارج أوقات النشر — النافذة القادمة "
                       f"{next_window_start(windows)}")
    ready = state_mod.load_json(READY, {})
    rec = ready.get(str(pid))
    if not rec:
        return False, f"المنشور {pid} غير موجود في الجاهز"
    dest = next((d for d in cfg.get("destinations", [])
                 if d.get("name") == dest_name), None)
    if dest is None:
        return False, f"الوجهة {dest_name} غير موجودة"
    if not dest.get("enabled", True):
        return False, f"الوجهة {dest_name} معطّلة"
    if state_mod.is_published(str(pid), dest_name):
        return False, f"المنشور منشور من قبل على {dest_name}"
    if safety_mod.approval_required(cfg):
        status = safety_mod.approval_status(str(pid), dest_name)
        if status == "rejected":
            return False, f"🚫 مرفوض في وضع الموافقة — {dest_name}"
        if status != "approved":
            return False, (f"✋ يستنى الموافقة — وافق عليه أولا من "
                           f"بطاقة المنشور ({dest_name})")
    report = safety_mod.check_originality(cfg, rec, dest)
    if safety_mod.originality_blocks(cfg, report):
        return False, (f"⛔ محظور بفحص الأصالة "
                       f"({report['score']}/100): "
                       + "؛ ".join(report["issues"]))
    if scheduled_at is None:
        defer = safety_mod.check_rate_limit(cfg, dest)
        if defer:
            return False, f"⏸ {dest_name}: {defer}"
    page_token = token_for_destination(
        dest, token or env("FB_PAGE_ACCESS_TOKEN"))
    try:
        text = caption_for_destination(cfg, dest, rec.get("caption", ""))
    except (ValueError, TypeError) as exc:
        return False, f"❌ إعداد التسمية غير صالح: {exc}"
    # The check-publish-mark sequence runs under the lock: two clicks
    # (or two tabs) must not both see "not published" and both publish.
    with RunLock() as locked:
        if not locked:
            return False, "⏳ عملية أخرى شغالة — جرّب بعد قليل"
        if state_mod.is_published(str(pid), dest_name):
            return False, f"المنشور منشور من قبل على {dest_name}"
        # A manual retry starts fresh: past automatic failures (and
        # an abandoned flag) do not block an explicit click.
        clear_publish_failure(str(pid), dest_name)
        try:
            result = publish(dest, text, rec["watermarked"], page_token,
                             scheduled_at=scheduled_at,
                             tiktok_transform=(cfg.get("settings", {})
                                               .get("tiktok_transform")))
        except ConsentMissingError as exc:
            record_publish_failure(str(pid), dest_name, exc,
                                   permanent=False)
            return False, (f"⏸ {dest_name}: موافقة Professional Consent ناقصة — "
                           f"النشر يبقى في الطابور. ({exc})")
        except (AuthPublishError, TransientPublishError) as exc:
            record_publish_failure(str(pid), dest_name, exc,
                                   permanent=False)
            return False, f"❌ {dest_name}: {exc}"
        except PublishError as exc:
            record_publish_failure(str(pid), dest_name, exc,
                                   permanent=True)
            return False, f"❌ {dest_name}: {exc}"
        except (KeyError, FileNotFoundError) as exc:
            return False, f"❌ {dest_name}: {exc}"
        clear_publish_failure(str(pid), dest_name)
        if isinstance(result, dict):
            import time as _time
            result = {**result, "published_at": int(_time.time())}
            if scheduled_at is not None:
                result["scheduled_at"] = int(scheduled_at)
        state_mod.mark_published(str(pid), dest_name, result)
        safety_mod.register_published_phash(
            str(pid), report.get("phash") or "", dest_name)
    if scheduled_at is not None:
        from datetime import datetime
        when = datetime.fromtimestamp(int(scheduled_at)).strftime(
            "%Y-%m-%d %H:%M")
        return True, f"🕐 تمت جدولة النشر على {dest_name} لـ {when}: {result}"
    return True, f"✅ نُشر على {dest_name}: {result}"


def _publish_job(pid: str, dest_name: str | None) -> None:
    try:
        cfg = load_config()
        # No shared-token pre-read here: _publish_one resolves the token
        # per destination (see its docstring).
        if dest_name:
            ok, msg = _publish_one(cfg, pid, dest_name)
            set_status(msg, ok)
            return
        messages = []
        all_ok = True
        for dest in cfg.get("destinations", []):
            if not dest.get("enabled", True):
                continue
            ok, msg = _publish_one(cfg, pid, dest["name"])
            messages.append(msg)
            all_ok = all_ok and ok
        set_status(" | ".join(messages) or "لا توجد وجهات مفعّلة", all_ok)
    except Exception as exc:  # noqa: BLE001 — the banner must never stay on "publishing…"
        set_status(f"❌ خطأ أثناء النشر: {exc}", False)


def _schedule_job(pid: str, dest_name: str, scheduled_at: int) -> None:
    try:
        cfg = load_config()
        ok, msg = _publish_one(cfg, pid, dest_name,
                               scheduled_at=scheduled_at)
        set_status(msg, ok)
    except Exception as exc:  # noqa: BLE001 — the banner must never stay on "scheduling…"
        set_status(f"❌ خطأ أثناء الجدولة: {exc}", False)


def _retry_failed_job(pid: str, dest_name: str) -> None:
    """One-click retry of a failed publish.

    _publish_one already clears the failure record and starts fresh,
    so a manual retry is never blocked by the automatic give-up cap.
    """
    try:
        cfg = load_config()
        ok, msg = _publish_one(cfg, pid, dest_name)
        set_status(msg, ok)
    except Exception as exc:  # noqa: BLE001 — the banner must never stay on "retrying…"
        set_status(f"❌ خطأ أثناء إعادة المحاولة: {exc}", False)


def _process_queue_job() -> None:
    try:
        cfg = load_config()
        urls = [l.strip() for l in QUEUE.read_text().splitlines()
                if l.strip()] if QUEUE.exists() else []
        if not urls:
            set_status("الطابور فارغ — أضف رابط منشور أولا", False)
            return
        done, remaining = process_queue(
            cfg, urls, int(cfg["settings"].get("max_posts_per_check", 3)))
        QUEUE.write_text("\n".join(remaining) + ("\n" if remaining else ""))
        ready = state_mod.load_json(READY, {})
        set_status(f"✅ تم سحب ومعالجة {len(done)} منشور — جاهز للنشر: "
                   f"{len(ready)}، متبقّي في الطابور: {len(remaining)}")
    except Exception as exc:  # noqa: BLE001 — surfaced in the banner
        set_status(f"❌ خطأ أثناء السحب: {exc}", False)


def _process_url_job(url: str) -> None:
    try:
        cfg = load_config()
        with RunLock() as locked:
            if not locked:
                set_status("⏳ عملية سحب أخرى شغالة — جرّب بعد قليل", False)
                return
            rec = process_url(url, cfg)
            ready = refresh_ready(cfg)
            ready[str(rec["post_id"])] = {**rec,
                                          "publish": publish_commands(cfg, rec)}
            state_mod.save_json(READY, ready)
        set_status(f"✅ تم سحب ومعالجة المنشور {rec['post_id']} — جاهز للنشر")
    except Exception as exc:  # noqa: BLE001 — surfaced in the banner
        set_status(f"❌ خطأ أثناء سحب {url}: {exc}", False)


def _cleanup_job() -> None:
    try:
        from src.cleanup import cleanup_downloads
        cfg = load_config()
        result = cleanup_downloads(cfg)
        freed = result["freed_bytes"] / (1024 * 1024)
        set_status(f"🧹 تنظيف: حُذف {len(result['deleted'])} ملف، "
                   f"تحرر {freed:.1f} MB")
    except Exception as exc:  # noqa: BLE001 — surfaced in the banner
        set_status(f"❌ خطأ أثناء التنظيف: {exc}", False)


def _refresh_stats_job() -> None:
    try:
        cfg = load_config()
        stats = refresh_stats(cfg)
        count = sum(len(v.get("destinations", {}))
                    for v in stats.values())
        set_status(f"📊 تم تحديث الإحصائيات لـ {count} منشور منشور")
    except Exception as exc:  # noqa: BLE001 — surfaced in the banner
        set_status(f"❌ خطأ أثناء تحديث الإحصائيات: {exc}", False)


def _best_time_job() -> None:
    try:
        from src.stats import refresh_best_time
        cfg = load_config()
        best = refresh_best_time(cfg)
        if not best:
            set_status("🕐 أفضل وقت: ما قدرتش نقرا بيانات الجمهور — "
                       "تحقق من التوكنات", False)
            return
        parts = [f"{v.get('name')}: {', '.join(v.get('windows') or [])}"
                 for v in best.values()]
        set_status("🕐 أفضل أوقات النشر (من بيانات الجمهور): "
                   + " • ".join(parts)
                   + " — اضغط «طبّق الأوقات المقترحة» باش يعتمدها النشر")
    except Exception as exc:  # noqa: BLE001 — surfaced in the banner
        set_status(f"❌ خطأ أثناء حساب أفضل وقت: {exc}", False)


def _refresh_tokens_job() -> None:
    try:
        cfg = load_config()
        rows = tokens_mod.refresh_page_tokens(cfg)
        ok_rows = [r for r in rows if r["status"] == "ok"]
        bad = [f"{r['name']}: {r['error']}" for r in rows
               if r["status"] != "ok"]
        if rows and not bad:
            set_status(f"🔄 تم تجديد توكنات {len(ok_rows)} صفحة ✅ — "
                       f"النشر التلقائي جاهز")
        elif ok_rows:
            set_status("🔄 تجديد التوكنات (جزئي): " + " | ".join(bad), False)
        elif rows:
            set_status("🔄 تجديد التوكنات فشل: " + " | ".join(bad), False)
        else:
            set_status("🔄 ما كاين حتى صفحة تحتاج توكن", False)
    except Exception as exc:  # noqa: BLE001 — surfaced in the banner
        set_status(f"❌ خطأ أثناء تجديد التوكنات: {exc}", False)


def _discover_job() -> None:
    try:
        cfg = load_config()
        report = discover_all(cfg)
        total_new = sum(r["new"] for r in report.values())
        errors = [f"{name}: {r['error']}" for name, r in report.items()
                  if r.get("error")]
        if errors:
            set_status("🔍 اكتشاف: " + " | ".join(errors), False)
        elif total_new:
            parts = [f"{name}: {r['new']} جديد" for name, r in report.items()
                     if r["new"]]
            set_status(f"🔍 اكتشف {total_new} منشور جديد — "
                       + "، ".join(parts) + " — اضغط سحب ومعالجة الطابور")
        else:
            set_status("🔍 لا توجد منشورات جديدة في المصادر")
    except Exception as exc:  # noqa: BLE001 — surfaced in the banner
        set_status(f"❌ خطأ أثناء الاكتشاف: {exc}", False)


def _diagnostics_job() -> None:
    try:
        checks = run_and_save()
        bad = [c["name"] for c in checks if not c["ok"]]
        if bad:
            set_status(f"🩺 الفحص: {len(checks) - len(bad)}/{len(checks)} سليم — "
                       f"مشاكل: {', '.join(bad)}", False)
        else:
            set_status(f"🩺 الفحص: كل شيء سليم ({len(checks)}/{len(checks)})")
    except Exception as exc:  # noqa: BLE001 — surfaced in the banner
        set_status(f"❌ خطأ أثناء الفحص: {exc}", False)


def _health_job() -> None:
    try:
        items = safety_mod.health_and_save(load_config(),
                                           notify_on_issue=True)
        bad = [i for i in items if i["status"] != "ok"]
        if bad:
            set_status(f"🩺 فحص الصحة: {len(items) - len(bad)}/"
                       f"{len(items)} سليم — "
                       + "؛ ".join(f"{i['name']}: {i['detail']}"
                                   for i in bad[:3]), False)
        else:
            set_status(f"🩺 فحص الصحة: كل شيء سليم ({len(items)}/{len(items)})")
    except Exception as exc:  # noqa: BLE001
        set_status(f"❌ خطأ أثناء فحص الصحة: {exc}", False)


def _run_in_background(target, *args) -> None:
    def wrapper() -> None:
        _JOBS["running"] += 1
        try:
            target(*args)
        finally:
            _JOBS["running"] -= 1

    threading.Thread(target=wrapper, daemon=True).start()


# ------------------------------------------------------------ file serving ---

_PID_RE = re.compile(r"^[0-9A-Za-z_-]+$")


def _resolve_download(pid: str) -> Path | None:
    """Watermarked file for a ready post id, or None. No traversal."""
    if not _PID_RE.match(pid or ""):
        return None
    for suffix in ("-watermarked.mp4", "-watermarked.jpg",
                   "-watermarked.jpeg", "-watermarked.png"):
        candidate = (DL / f"{pid}{suffix}").resolve()
        if candidate.is_file() and DL.resolve() in candidate.parents:
            return candidate
    return None


def _auth_ok(handler) -> bool:
    """True when no dashboard password is set, or the request carries
    valid HTTP Basic auth for it.

    The password lives in .env as DASHBOARD_PASSWORD. Empty (the
    default) keeps the old behavior: the dashboard trusts localhost
    only. Set a password before exposing the port (e.g. via a tunnel)
    so the dashboard — which can publish, delete tokens and read
    state — is not open to anyone who finds the URL. The username is
    free; only the password is checked, in constant time.
    """
    password = env("DASHBOARD_PASSWORD")
    if not password:
        return True
    auth = handler.headers.get("Authorization") or ""
    if not auth.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(
            auth[6:].strip()).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — malformed auth header
        return False
    supplied = decoded.split(":", 1)[-1] if ":" in decoded else decoded
    return hmac.compare_digest(supplied, password)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep the console quiet
        pass

    def _unauthorized(self) -> None:
        body = ("<h1>401 — هاد اللوحة محمية بكلمة سر</h1>"
                "<p>دخل كلمة السر (DASHBOARD_PASSWORD) باش تكمل.</p>"
                ).encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate",
                         'Basic realm="NEWS OUSSAMA"')
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send(self, body: str, ctype: str = "text/html; charset=utf-8",
              status: int = 200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path: Path) -> None:
        """Stream a file (chunked, with Range support for video seeking)."""
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        size = path.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = int(m.group(2))
                end = min(end, size - 1)
                if 0 <= start <= end:
                    status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range",
                             f"bytes {start}-{end}/{size}")
        self.send_header("Content-Disposition",
                         f'inline; filename="{path.name}"')
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _redirect_home(self) -> None:
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def do_GET(self):
        if not _auth_ok(self):
            return self._unauthorized()
        if self.path == "/config.yaml":
            # serve the user's actual file, not the merged defaults
            config_file = BASE / "config.yaml"
            if config_file.is_file():
                return self._send(config_file.read_text(encoding="utf-8"),
                                  "text/yaml; charset=utf-8")
            return self._send("<h1>404</h1>", status=404)
        if self.path == "/status.json":
            queue = ([l for l in QUEUE.read_text().splitlines() if l.strip()]
                     if QUEUE.exists() else [])
            ready = state_mod.load_json(READY, {})
            published = state_mod.load_json(state_mod.PUBLISHED, {})
            return self._send(json.dumps({
                "queue": len(queue), "ready": len(ready),
                "published": len(published),
                "busy": _JOBS["running"] > 0,
                "last_action": get_status(),
            }), "application/json; charset=utf-8")
        if self.path == "/logo":
            logo = REPO_ROOT / "assets" / "watermark-320.png"
            if logo.is_file():
                return self._send_file(logo)
            return self._send("<h1>404</h1>", status=404)
        if self.path.startswith("/file/"):
            found = _resolve_download(self.path[len("/file/"):].split("?")[0])
            if found is None:
                return self._send("<h1>404 — الملف غير موجود</h1>", status=404)
            return self._send_file(found)
        if self.path in ("/", ""):
            return self._send(home_page())
        if self.path == "/tokens":
            return self._send(tokens_page())
        self._send("<h1>404</h1>", status=404)

    def do_POST(self):
        if not _auth_ok(self):
            return self._unauthorized()
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return self._send("<h1>400 — طلب غير صالح</h1>", status=400)
        form = urllib.parse.parse_qs(body)
        get = lambda k, d="": (form.get(k) or [d])[0]

        def idx(lst: list) -> int | None:
            """Validated list index from the form, or None (400)."""
            raw = get("i")
            if not raw.isdigit():
                return None
            i = int(raw)
            return i if 0 <= i < len(lst) else None

        cfg = load_config()
        path = self.path
        if path == "/add-source":
            url = get("url").strip()
            if url:
                cfg.setdefault("sources", []).append({
                    "url": url, "name": get("name").strip() or url,
                    "enabled": True})
            else:
                set_status("رابط المصدر فارغ", False)
        elif path == "/add-destination":
            url = get("url").strip()
            if url:
                dest = {"url": url, "name": get("name").strip() or url,
                        "page_id": get("page_id") or "", "enabled": True}
                if get("kind").strip():
                    dest["kind"] = get("kind").strip()
                if get("account_id").strip():
                    dest["account_id"] = get("account_id").strip()
                if get("username").strip():
                    dest["username"] = get("username").strip().lstrip("@")
                cfg.setdefault("destinations", []).append(dest)
            else:
                set_status("رابط الوجهة فارغ", False)
        elif path == "/toggle-source":
            i = idx(cfg.get("sources", []))
            if i is None:
                return self._send("<h1>400 — مصدر غير صالح</h1>", status=400)
            src = cfg["sources"][i]
            src["enabled"] = not src.get("enabled", True)
        elif path == "/toggle-destination":
            i = idx(cfg.get("destinations", []))
            if i is None:
                return self._send("<h1>400 — وجهة غير صالحة</h1>", status=400)
            dst = cfg["destinations"][i]
            dst["enabled"] = not dst.get("enabled", True)
        elif path == "/delete-source":
            i = idx(cfg.get("sources", []))
            if i is None:
                return self._send("<h1>400 — مصدر غير صالح</h1>", status=400)
            del cfg["sources"][i]
        elif path == "/delete-destination":
            i = idx(cfg.get("destinations", []))
            if i is None:
                return self._send("<h1>400 — وجهة غير صالحة</h1>", status=400)
            del cfg["destinations"][i]
        elif path == "/set-page-id":
            i = idx(cfg.get("destinations", []))
            if i is None:
                return self._send("<h1>400 — وجهة غير صالحة</h1>", status=400)
            cfg["destinations"][i]["page_id"] = get("page_id")
        elif path == "/set-dest-caption":
            i = idx(cfg.get("destinations", []))
            if i is None:
                return self._send("<h1>400 — وجهة غير صالحة</h1>", status=400)
            dst = cfg["destinations"][i]
            template = get("caption_template").strip()
            if template:
                dst["caption_template"] = template
            elif "caption_template" in form:
                dst.pop("caption_template", None)
            if "hashtags" in form:
                dst["hashtags"] = [t.strip() for t in
                                   get("hashtags").split(",") if t.strip()]
            set_status(f"✏️ تم حفظ تسمية الوجهة {dst.get('name', '')}")
        elif path == "/queue":
            url = get("url").strip()
            QUEUE.parent.mkdir(parents=True, exist_ok=True)
            existing = QUEUE.read_text().splitlines() if QUEUE.exists() else []
            if url and url not in existing:
                existing.append(url)
            QUEUE.write_text("\n".join(existing) + ("\n" if existing else ""))
            return self._redirect_home()  # config unchanged — do not rewrite it
        elif path == "/queue-process":
            url = get("url").strip()
            if url:
                QUEUE.parent.mkdir(parents=True, exist_ok=True)
                existing = (QUEUE.read_text().splitlines()
                            if QUEUE.exists() else [])
                if url not in existing:
                    existing.append(url)
                QUEUE.write_text("\n".join(existing) + "\n")
                set_status(f"⏳ جارٍ سحب {url} …")
                _run_in_background(_process_url_job, url)
            else:
                set_status("أضف رابط منشور أولا", False)
            return self._redirect_home()  # config unchanged — do not rewrite it
        elif path == "/process":
            set_status("⏳ جارٍ سحب ومعالجة الطابور …")
            _run_in_background(_process_queue_job)
            return self._redirect_home()
        elif path == "/publish":
            set_status(f"⏳ جارٍ النشر إلى {get('destination')} …")
            _run_in_background(_publish_job, get("pid"), get("destination"))
            return self._redirect_home()
        elif path == "/schedule":
            from src.publisher import (parse_schedule_time,
                                       validate_scheduled_at)
            ts = parse_schedule_time(get("when"))
            problem = (validate_scheduled_at(ts) if ts is not None
                       else "وقت الجدولة غير صالح — اختر التاريخ والوقت")
            if problem:
                set_status(f"❌ الجدولة: {problem}", False)
            else:
                set_status(f"⏳ جارٍ جدولة النشر إلى "
                           f"{get('destination')} …")
                _run_in_background(_schedule_job, get("pid"),
                                   get("destination"), ts)
            return self._redirect_home()
        elif path == "/publish-all":
            set_status("⏳ جارٍ النشر إلى كل الوجهات …")
            _run_in_background(_publish_job, get("pid"), None)
            return self._redirect_home()
        elif path == "/retry-failed":
            set_status(f"⏳ جارٍ إعادة محاولة النشر إلى "
                       f"{get('destination')} …")
            _run_in_background(_retry_failed_job, get("pid"),
                               get("destination"))
            return self._redirect_home()
        elif path == "/clear-failed":
            clear_publish_failure(get("pid"), get("destination"))
            set_status(f"🗑 حُذف سجل فشل النشر إلى {get('destination')} "
                       f"للمنشور {get('pid')}")
            return self._redirect_home()
        elif path == "/delete-ready":
            pid = get("pid")
            ready = state_mod.load_json(READY, {})
            ready.pop(pid, None)
            state_mod.save_json(READY, ready)
            seen = state_mod.load_json(state_mod.SEEN, {})
            seen.pop(pid, None)
            state_mod.save_json(state_mod.SEEN, seen)
            set_status(f"🗑 حُذف المنشور {pid} من الجاهز (يمكن إعادة سحبه)")
            return self._redirect_home()
        elif path == "/set-caption":
            pid = get("pid")
            caption = get("caption").strip()
            ready = state_mod.load_json(READY, {})
            rec = ready.get(pid)
            if rec and caption:
                rec["caption"] = caption
                rec["publish"] = publish_commands(cfg, rec)
                state_mod.save_json(READY, ready)
                set_status(f"✏️ تم تعديل نص المنشور {pid}")
            else:
                set_status("النص فارغ أو المنشور غير موجود", False)
            return self._redirect_home()
        elif path == "/refresh-stats":
            set_status("⏳ جارٍ تحديث الإحصائيات …")
            _run_in_background(_refresh_stats_job)
            return self._redirect_home()
        elif path == "/best-time":
            set_status("⏳ جارٍ حساب أفضل وقت للنشر …")
            _run_in_background(_best_time_job)
            return self._redirect_home()
        elif path == "/apply-best-time":
            from src.stats import load_best_time
            best = load_best_time()
            windows = sorted({w for v in best.values()
                              for w in (v.get("windows") or [])})
            if not windows:
                set_status("🕐 ما كاين حتى اقتراح بعد — اضغط "
                           "«حساب أفضل وقت» أولا", False)
            else:
                pub = cfg.setdefault("settings", {}).setdefault(
                    "publish", {})
                pub["windows"] = windows
                pub["auto_best_time"] = True
                set_status("🕐 تم اعتماد أوقات النشر المقترحة: "
                           + ", ".join(windows)
                           + " — وتفعّل التحديث التلقائي")
            save_config(cfg)
            return self._redirect_home()
        elif path == "/cleanup":
            set_status("⏳ جارٍ تنظيف الملفات القديمة …")
            _run_in_background(_cleanup_job)
            return self._redirect_home()
        elif path == "/discover":
            set_status("⏳ جارٍ اكتشاف منشورات جديدة من المصادر …")
            _run_in_background(_discover_job)
            return self._redirect_home()
        elif path == "/health":
            set_status("⏳ جارٍ فحص الصحة …")
            _run_in_background(_health_job)
            return self._redirect_home()
        elif path in ("/approve", "/reject"):
            status = "approved" if path == "/approve" else "rejected"
            safety_mod.set_approval(get("pid"), get("destination"), status)
            set_status(("✅ تمت الموافقة على " if status == "approved"
                        else "🚫 تم رفض ")
                       + f"{get('pid')} → {get('destination')}")
            return self._redirect_home()
        elif path == "/diagnostics":
            set_status("⏳ جارٍ فحص النظام …")
            _run_in_background(_diagnostics_job)
            return self._redirect_home()
        elif path == "/tokens":
            messages, all_ok = _save_tokens(cfg, form)
            return self._send(tokens_page(" | ".join(messages), all_ok))
        elif path == "/tokens-user":
            raw = get("user_token").strip()
            if not raw:
                return self._send(tokens_page(
                    "الصق الـ User Token أولا", False))
            try:
                me = tokens_mod._graph_get(
                    "me", {"fields": "id,name", "access_token": raw},
                    urllib.request.urlopen)
                name = (me or {}).get("name") or ""
            except ValueError as exc:
                return self._send(tokens_page(
                    f"❌ الـ User Token غير صالح: {exc} — ما تحفظش", False))
            tokens_mod.write_env_tokens({"FB_USER_ACCESS_TOKEN": raw})
            return self._send(tokens_page(
                f"✅ تم حفظ الـ User Token ({name or 'مستخدم فيسبوك'}) — "
                f"درك تقدر تجدّد توكنات الصفحات بزر واحد", True))
        elif path == "/tokens-refresh":
            set_status("⏳ جارٍ تجديد توكنات الصفحات …")
            _run_in_background(_refresh_tokens_job)
            return self._redirect_home()
        elif path == "/tokens-remove":
            page_id = get("page_id").strip()
            if page_id:
                tokens_mod.write_env_tokens(
                    {}, remove=(tokens_mod.env_key_for_page(page_id),))
                stored = tokens_mod.load_token_status()
                stored.pop(page_id, None)
                tokens_mod.save_token_status(stored)
                return self._send(
                    tokens_page(f"🗑 حُذف توكن الصفحة {page_id} من .env", True))
            return self._send(tokens_page("page_id ناقص", False))
        elif path == "/telegram":
            # Telegram secrets live in .env (never in config.yaml,
            # which is tracked in git) — same pattern as Page tokens.
            updates = {}
            if get("bot_token").strip():
                updates["TELEGRAM_BOT_TOKEN"] = get("bot_token").strip()
            if get("chat_id").strip():
                updates["TELEGRAM_CHAT_ID"] = get("chat_id").strip()
            if updates:
                tokens_mod.write_env_tokens(updates)
                set_status("🔔 تم حفظ إعدادات Telegram في .env")
            else:
                set_status("الصق توكن البوت ومعرّف الشات أولا", False)
        elif path == "/telegram-test":
            from src.notify import send_telegram
            ok = send_telegram("🧪 NEWS OUSSAMA — التنبيهات خدامة ✅")
            set_status("✅ وصلت رسالة الاختبار على Telegram" if ok else
                       "❌ ما وصلتش — تحقق من توكن البوت ومعرّف الشات", ok)
        elif path == "/whatsapp":
            # WhatsApp Business secrets live in .env (never in
            # config.yaml, which is tracked in git) — same pattern as
            # Telegram and Page tokens.
            updates = {}
            if get("phone_number_id").strip():
                updates["WHATSAPP_PHONE_NUMBER_ID"] = \
                    get("phone_number_id").strip()
            if get("access_token").strip():
                updates["WHATSAPP_ACCESS_TOKEN"] = \
                    get("access_token").strip()
            if get("to").strip():
                updates["WHATSAPP_TO"] = get("to").strip().lstrip("+")
            if updates:
                tokens_mod.write_env_tokens(updates)
                set_status("💬 تم حفظ إعدادات واتساب في .env")
            else:
                set_status("الصق معرّف الرقم والتوكن ورقمك أولا", False)
        elif path == "/whatsapp-test":
            from src.notify import send_whatsapp
            ok = send_whatsapp("🧪 NEWS OUSSAMA — التنبيهات خدامة ✅")
            set_status("✅ وصلت رسالة الاختبار على واتساب" if ok else
                       "❌ ما وصلتش — تحقق من الإعدادات، وراسل رقم "
                       "العمل أولا (نافذة 24 ساعة)", ok)
        elif path == "/settings":
            settings = cfg.setdefault("settings", {})
            try:
                minutes = int(get("check_every_minutes") or 0)
                if minutes > 0:
                    settings["check_every_minutes"] = minutes
                per_check = int(get("max_posts_per_check") or 0)
                if per_check > 0:
                    settings["max_posts_per_check"] = per_check
                size = int(get("wm_size") or 0)
                if size > 0:
                    settings.setdefault("watermark", {})["size_px"] = size
                min_dur = int(get("min_duration") or 0)
                if min_dur >= 0:
                    settings.setdefault("editor", {})[
                        "min_duration_seconds"] = min_dur
                keep_days = int(get("keep_days") or 0)
                if keep_days >= 0:
                    settings.setdefault("cleanup", {})[
                        "keep_days"] = keep_days
            except ValueError:
                pass
            position = get("wm_position")
            if position in ("bottom-right", "bottom-left", "top-right",
                            "top-left", "center"):
                settings.setdefault("watermark", {})["position"] = position
            template = get("caption_template").strip()
            if template:
                settings.setdefault("caption", {})["template"] = template
            if "hashtags" in form:
                tags = [t.strip() for t in get("hashtags").split(",")
                        if t.strip()]
                settings.setdefault("caption", {})["hashtags"] = tags
            mode = get("mode")
            if mode in ("draft", "auto"):
                settings.setdefault("publish", {})["mode"] = mode
            windows = [w.strip() for w in get("windows").split(",")
                       if w.strip() and _parse_window(w.strip())]
            settings.setdefault("publish", {})["windows"] = windows
            settings.setdefault("publish", {})["auto_best_time"] = \
                "auto_best_time" in form
            settings.setdefault("publish", {})["approval_required"] = \
                "approval_required" in form
            set_status("⚙️ تم حفظ الإعدادات")
        else:
            return self._send("<h1>404</h1>", status=404)
        save_config(cfg)
        self._redirect_home()


def home_page() -> str:
    cfg = load_config()
    ready = state_mod.load_json(READY, {})
    seen = state_mod.load_json(state_mod.SEEN, {})
    published = state_mod.load_json(state_mod.PUBLISHED, {})
    settings = cfg.get("settings", {})
    status = get_status()

    def table(rows, headers):
        head = "".join(f"<th>{esc(h)}</th>" for h in headers)
        body = "".join(
            "<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>"
            for r in rows)
        return f"<table><tr>{head}</tr>{body}</table>"

    status_html = ""
    if status.get("message"):
        cls = "status ok" if status.get("ok") else "status bad"
        status_html = (f'<div id="status-banner" class="{cls}">'
                       f'{esc(status["message"])}</div>')
    else:
        status_html = '<div id="status-banner" class="status">جاهز</div>'

    src_rows = []
    for i, s in enumerate(cfg.get("sources", [])):
        src_rows.append([
            esc(s.get("name")), f'<a href="{esc(s.get("url"))}">{esc(s.get("url"))}</a>',
            "✅" if s.get("enabled", True) else "❌",
            (f'<form method="post" action="/toggle-source">'
             f'<input type="hidden" name="i" value="{i}">'
             f'<button>{"تعطيل" if s.get("enabled", True) else "تفعيل"}</button></form>'
             f'<form method="post" action="/delete-source">'
             f'<input type="hidden" name="i" value="{i}">'
             f'<button>حذف</button></form>'),
        ])
    dst_rows = []
    for i, d in enumerate(cfg.get("destinations", [])):
        dst_rows.append([
            esc(d.get("name")), esc(d.get("page_id") or d.get("account_id")
                                     or "— (ناقص)"),
            "✅" if d.get("enabled", True) else "❌",
            (row_form("/set-page-id", {"i": i, "page_id": d.get("page_id") or ""},
                      "حفظ page_id")
             + f'<form method="post" action="/toggle-destination">'
               f'<input type="hidden" name="i" value="{i}">'
               f'<button>{"تعطيل" if d.get("enabled", True) else "تفعيل"}</button></form>'
             + f'<form method="post" action="/delete-destination">'
               f'<input type="hidden" name="i" value="{i}">'
               f'<button>حذف</button></form>'
             + f'<form method="post" action="/set-dest-caption">'
               f'<input type="hidden" name="i" value="{i}">'
               f'<input name="caption_template" value="{esc(d.get("caption_template") or "")}" placeholder="قالب النص (مثلا 🎬 {{caption}})" size="22">'
               f'<input name="hashtags" value="{esc(", ".join(d.get("hashtags") or []))}" placeholder="هاشتاغات" size="14">'
               f'<button>✏️ حفظ التسمية</button></form>'),
        ])

    queue_urls = ([l.strip() for l in QUEUE.read_text().splitlines()
                   if l.strip()] if QUEUE.exists() else [])

    ready_cards = []
    failures = load_publish_failures()
    for pid, rec in ready.items():
        done = (published.get(pid) or {}).get("destinations", {})
        media = ""
        wm = rec.get("watermarked") or ""
        if _resolve_download(pid) is not None:
            if wm.lower().endswith((".mp4", ".mov", ".webm")):
                media = (f'<video controls preload="metadata" '
                         f'src="/file/{esc(pid)}"></video>')
            else:
                media = f'<img src="/file/{esc(pid)}" alt="preview">'
            media += f'<a href="/file/{esc(pid)}">⬇ تحميل الملف</a>'
        elif wm:
            media = f"<code>{esc(wm)}</code>"
        dest_parts = []
        for p in rec.get("publish", []):
            name = p["destination"]
            if name in done:
                dest_parts.append(
                    f'<span class="badge ok">{esc(name)}: ✅ منشور</span>')
            elif "blocked" in p:
                dest_parts.append(
                    f'<span class="badge warn">{esc(name)}: ⏸ محظور</span>'
                    f'<div style="font-size:12px;color:var(--muted)">'
                    f'{esc(p["blocked"])}</div>')
            else:
                fail = failures.get(pid, {}).get(name) or {}
                if fail.get("abandoned"):
                    dest_parts.append(
                        f'<span class="badge warn">{esc(name)}: ⛔ متوقف '
                        f'بعد 3 محاولات</span>'
                        f'<div style="font-size:12px;color:var(--muted)">'
                        f'{esc(fail.get("error") or "")}</div>')
                elif fail.get("attempts"):
                    dest_parts.append(
                        f'<div style="font-size:12px;color:var(--muted)">'
                        f'⚠️ فشل النشر إلى {esc(name)}: محاولة '
                        f'{fail["attempts"]}/3 — '
                        f'{esc(fail.get("error") or "")}</div>')
                if safety_mod.approval_required(cfg):
                    a_status = safety_mod.approval_status(pid, name)
                    if a_status == "approved":
                        dest_parts.append(
                            f'<span class="badge ok">{esc(name)}: '
                            f'✅ موافَق عليه</span>')
                    elif a_status == "rejected":
                        dest_parts.append(
                            f'<span class="badge bad">{esc(name)}: '
                            f'🚫 مرفوض</span>')
                    else:
                        dest_parts.append(
                            f'<span class="badge warn">{esc(name)}: '
                            f'✋ يستنى الموافقة</span>')
                    dest_parts.append(
                        f'<form method="post" action="/approve">'
                        f'<input type="hidden" name="pid" value="{esc(pid)}">'
                        f'<input type="hidden" name="destination" '
                        f'value="{esc(name)}">'
                        f'<button class="primary">✅ موافقة {esc(name)}'
                        f'</button></form>'
                        f'<form method="post" action="/reject">'
                        f'<input type="hidden" name="pid" value="{esc(pid)}">'
                        f'<input type="hidden" name="destination" '
                        f'value="{esc(name)}">'
                        f'<button class="danger">🚫 رفض {esc(name)}'
                        f'</button></form>')
                dest_parts.append(
                    f'<form method="post" action="/publish">'
                    f'<input type="hidden" name="pid" value="{esc(pid)}">'
                    f'<input type="hidden" name="destination" value="{esc(name)}">'
                    f'<button class="publish">🚀 نشر إلى {esc(name)}</button>'
                    f'</form>'
                    f'<form method="post" action="/schedule">'
                    f'<input type="hidden" name="pid" value="{esc(pid)}">'
                    f'<input type="hidden" name="destination" value="{esc(name)}">'
                    f'<input type="datetime-local" name="when" required>'
                    f'<button>🕐 جدولة</button></form>')
        actions = "".join(dest_parts)
        actions += (f'<form method="post" action="/publish-all">'
                    f'<input type="hidden" name="pid" value="{esc(pid)}">'
                    f'<button class="publish">🚀 نشر للكل</button></form>'
                    f'<form method="post" action="/delete-ready">'
                    f'<input type="hidden" name="pid" value="{esc(pid)}">'
                    f'<button class="danger">🗑 حذف</button></form>')
        caption_form = (
            f'<form method="post" action="/set-caption">'
            f'<input type="hidden" name="pid" value="{esc(pid)}">'
            f'<input name="caption" value="{esc(rec.get("caption"))}" '
            f'style="width:100%" placeholder="نص المنشور">'
            f'<button>✏️ حفظ النص</button></form>')
        ready_cards.append(f"""
<div class="post">
{media}
<div class="cap">{esc(rec.get("caption"))}</div>
<div class="meta">{esc(rec.get("owner") or "")} • {esc(rec.get("created") or "")}</div>
{caption_form}
<div class="actions">{actions}</div>
</div>""")

    failed_rows = []
    for pid, per_dest in failures.items():
        rec = ready.get(pid) or {}
        caption = (rec.get("caption") or "")[:80]
        for dest_name, fail in per_dest.items():
            attempts = fail.get("attempts", 0)
            badge = ('⛔ متوقف بعد 3 محاولات' if fail.get("abandoned")
                     else f'⚠️ فشل — محاولة {attempts}/3')
            if pid in ready:
                retry = (f'<form method="post" action="/retry-failed">'
                         f'<input type="hidden" name="pid" value="{esc(pid)}">'
                         f'<input type="hidden" name="destination" '
                         f'value="{esc(dest_name)}">'
                         f'<button class="primary">🔄 إعادة المحاولة'
                         f'</button></form>')
            else:
                retry = ('<span style="color:var(--muted);font-size:13px">'
                         'المنشور محذوف من الجاهز — أعد سحبه أولا</span>')
            failed_rows.append([
                esc(pid), esc(caption), esc(dest_name), badge,
                esc(fail.get("error") or ""),
                retry + (f'<form method="post" action="/clear-failed">'
                         f'<input type="hidden" name="pid" value="{esc(pid)}">'
                         f'<input type="hidden" name="destination" '
                         f'value="{esc(dest_name)}">'
                         f'<button>🗑 حذف من القائمة</button></form>'),
            ])
    failed_card = ""
    if failed_rows:
        failed_card = f"""
<div class="card">
<h2>⛔ منشورات فاشلة <span class="count">({len(failed_rows)})</span></h2>
{table(failed_rows, ["المنشور", "النص", "الوجهة", "الحالة", "الخطأ", "إجراءات"])}
<p style="color:var(--muted);font-size:13px">إعادة المحاولة تبدأ من جديد — ما يحسبش المحاولات القديمة ولا التوقف التلقائي بعد 3 محاولات.</p>
</div>"""

    stats = state_mod.load_json(STATS, {})
    diag = state_mod.load_json(DIAGNOSTICS, {})
    diag_rows = []
    for c in diag.get("checks", []):
        diag_rows.append([
            ("✅" if c.get("ok") else "❌") + " " + esc(c.get("name")),
            esc(c.get("detail") or ""),
        ])
    diag_html = (table(diag_rows, ["الفحص", "النتيجة"])
                 if diag_rows else
                 "<p style='color:var(--muted)'>لم يتم الفحص بعد — اضغط زر الفحص لتعرف واش خدام وواش معطّل.</p>")
    health = safety_mod.load_health()
    health_icons = {"ok": "✅ سليم", "warn": "⚠️ تحذير", "error": "❌ خطأ"}
    health_rows = [[health_icons.get(i.get("status"), "") + " "
                     + esc(i.get("name")), esc(i.get("detail") or "")]
                    for i in health.get("items", [])]
    health_html = (table(health_rows, ["البند", "النتيجة"])
                   + (f"<p style='color:var(--muted);font-size:13px'>"
                      f"آخر فحص: {esc(health.get('checked_at') or '')}</p>"
                      if health.get("checked_at") else "")
                   if health_rows else
                   "<p style='color:var(--muted)'>لم يتم فحص الصحة بعد.</p>")
    stats_rows = []
    for pid, entry in stats.items():
        for dest, info in (entry.get("destinations") or {}).items():
            eng = info.get("engagement") or {}
            eng_text = " • ".join(f"{k}: {v}" for k, v in eng.items()) or "—"
            stats_rows.append([
                esc(pid), esc(dest),
                (f'<a href="{esc(info.get("url") or "#")}">الرابط</a>'
                 if info.get("url") else "—"),
                esc(eng_text), esc(info.get("refreshed_at") or ""),
            ])

    wm = settings.get("watermark", {})
    cap = settings.get("caption", {})
    pub = settings.get("publish", {})
    settings_form = f"""
<form method="post" action="/settings">
فحص كل <input name="check_every_minutes" value="{esc(settings.get('check_every_minutes'))}" size="4"> دقيقة |
حد أقصى <input name="max_posts_per_check" value="{esc(settings.get('max_posts_per_check'))}" size="3"> منشور |
حجم الشعار <input name="wm_size" value="{esc(wm.get('size_px'))}" size="4">px |
موضع الشعار <select name="wm_position">
<option value="bottom-right"{" selected" if wm.get('position') == 'bottom-right' else ''}>أسفل يمين</option>
<option value="bottom-left"{" selected" if wm.get('position') == 'bottom-left' else ''}>أسفل يسار</option>
<option value="top-right"{" selected" if wm.get('position') == 'top-right' else ''}>أعلى يمين</option>
<option value="top-left"{" selected" if wm.get('position') == 'top-left' else ''}>أعلى يسار</option>
<option value="center"{" selected" if wm.get('position') == 'center' else ''}>الوسط</option>
</select><br>
قالب النص <input name="caption_template" value="{esc(cap.get('template'))}" size="30"> |
هاشتاغات <input name="hashtags" value="{esc(', '.join(cap.get('hashtags') or []))}" size="20" placeholder="#كرة, #أخبار"><br>
أقصر مدة للكليب <input name="min_duration" value="{esc((settings.get('editor') or {}).get('min_duration_seconds', 0))}" size="3"> ثانية (0 = الكل) |
الاحتفاظ بالملفات <input name="keep_days" value="{esc((settings.get('cleanup') or {}).get('keep_days', 30))}" size="3"> يوم (0 = أبدا ما يتحذف) |
الوضع <select name="mode">
<option value="auto"{" selected" if pub.get('mode') == 'auto' else ''}>تلقائي (نشر مباشر)</option>
<option value="draft"{" selected" if pub.get('mode') == 'draft' else ''}>مسودة (مراجعة أولا)</option>
</select> |
أوقات النشر <input name="windows" value="{esc(', '.join(pub.get('windows') or []))}" size="20" placeholder="18:00-23:00">
<label><input type="checkbox" name="auto_best_time" value="1"{' checked' if pub.get('auto_best_time') else ''}> أفضل وقت تلقائي (من بيانات الجمهور)</label>
<label><input type="checkbox" name="approval_required" value="1"{' checked' if pub.get('approval_required') else ''}> ✋ موافقة قبل النشر (كل مقطع يستنى موافقتك في اللوحة)</label>
<button>⚙️ حفظ الإعدادات</button>
</form>"""

    mode = (settings.get("publish", {}) or {}).get("mode", "draft")
    mode_badge = (f'<span class="mode-badge">{"🚀 تلقائي" if mode == "auto" else "📝 مسودة"}</span>')
    project_label = (f" • المشروع: {esc(project_name())}"
                     if project_name() else " • المشروع الرئيسي")
    token_rows = []
    for row in tokens_mod.destination_token_status(cfg):
        token_rows.append([
            esc(row["name"]), esc(row["page_id"]),
            _TOKEN_BADGES[row["status"]],
            esc(row["masked"]) if row["masked"] else "—",
            esc(row["page_name"]) if row["page_name"] else "—",
        ])
    token_card = f"""
<div class="card">
<h2>🔑 توكنات الصفحات</h2>
{table(token_rows, ["الصفحة", "page_id", "الحالة", "التوكن", "اسم الصفحة"])}
<p style="color:var(--muted);font-size:13px">البروفايل ينشر عبر facebook-cli — ما يحتاجش توكن. التوكنات تتحفظ برك في ملف .env المحلي، وما تبانش كاملة أبدا.</p>
<p><a href="/tokens">🔑 إعداد التوكنات</a> — الصق توكن كل صفحة، يتحقق منو ويتحفظ وحدو.</p>
</div>"""
    tg_token = env("TELEGRAM_BOT_TOKEN")
    tg_chat = env("TELEGRAM_CHAT_ID")
    tg_status = ("✅ مفعّلة" if tg_token and tg_chat else
                 "❌ مش مفعّلة — الصق توكن البوت ومعرّف الشات")
    telegram_card = f"""
<div class="card">
<h2>🔔 تنبيهات Telegram</h2>
<p>{tg_status}{f" • الشات <code>{esc(tg_chat)}</code>" if tg_chat else ""}{f" • البوت <code>{esc(tokens_mod.mask_token(tg_token))}</code>" if tg_token else ""}</p>
<p style="color:var(--muted);font-size:13px">تنبيه عند كل نشر (ملخص الفحص)، وعند فشل الاكتشاف أو موت توكن صفحة. أنشئ بوت من @BotFather وجيب معرّف الشات من @userinfobot.</p>
<form method="post" action="/telegram">
<input type="password" name="bot_token" placeholder="توكن البوت" style="width:45%" autocomplete="off">
<input name="chat_id" placeholder="معرّف الشات" style="width:25%">
<button class="primary">💾 حفظ</button>
</form>
<form method="post" action="/telegram-test"><button>🧪 ابعث رسالة اختبار</button></form>
</div>"""
    wa_id = env("WHATSAPP_PHONE_NUMBER_ID")
    wa_token = env("WHATSAPP_ACCESS_TOKEN")
    wa_to = env("WHATSAPP_TO")
    wa_status = ("✅ مفعّلة" if wa_id and wa_token and wa_to else
                 "❌ مش مفعّلة — الصق معرّف الرقم والتوكن ورقمك")
    whatsapp_card = f"""
<div class="card">
<h2>💬 تنبيهات واتساب</h2>
<p>{wa_status}{f" • الرقم <code>{esc(wa_to)}</code>" if wa_to else ""}{f" • التوكن <code>{esc(tokens_mod.mask_token(wa_token))}</code>" if wa_token else ""}</p>
<p style="color:var(--muted);font-size:13px">نفس تنبيهات Telegram، على واتساب (WhatsApp Business). تحتاج رقم WhatsApp Business (معرّف الرقم + توكن دائم من Meta). ملاحظة صادقة: الرسالة النصية توصل غير إذا راسلت رقم العمل خلال آخر 24 ساعة — خارج هاد المدة ميتا تطلب قالب رسالة.</p>
<form method="post" action="/whatsapp">
<input name="phone_number_id" placeholder="معرّف رقم العمل" style="width:30%">
<input type="password" name="access_token" placeholder="التوكن الدائم" style="width:35%" autocomplete="off">
<input name="to" placeholder="رقمك (مثلا 213XXXXXXXXX)" style="width:25%">
<button class="primary">💾 حفظ</button>
</form>
<form method="post" action="/whatsapp-test"><button>🧪 ابعث رسالة اختبار</button></form>
</div>"""
    stats_cards = f"""
<div class="stats">
<div class="stat"><div class="num">{len(queue_urls)}</div><div class="lbl">في الطابور</div></div>
<div class="stat"><div class="num">{len(ready)}</div><div class="lbl">جاهز للنشر</div></div>
<div class="stat"><div class="num">{len(published)}</div><div class="lbl">منشور</div></div>
<div class="stat"><div class="num">{len(seen)}</div><div class="lbl">معالَج</div></div>
</div>"""
    from src.stats import load_best_time
    best = load_best_time()
    best_rows = []
    for pid, v in best.items():
        best_rows.append([
            esc(v.get("name") or pid),
            esc(", ".join(f"{h:02d}:00" for h in (v.get("hours") or []))),
            esc(", ".join(v.get("windows") or [])),
            esc(v.get("refreshed_at") or ""),
        ])
    best_html = (table(best_rows, ["الصفحة", "أفضل الساعات",
                                   "النوافذ المقترحة", "آخر حساب"])
                 if best_rows else
                 "<p style='color:var(--muted)'>ما تحسبش بعد — اضغط "
                 "«حساب أفضل وقت».</p>")
    auto_best = (settings.get("publish", {}) or {}).get("auto_best_time")
    best_card = f"""
<div class="card">
<h2>🕐 أفضل وقت للنشر</h2>
<p style="color:var(--muted);font-size:13px">من بيانات الجمهور (المتابعين المتصلين كل ساعة، آخر 28 يوم) — {'✅ التحديث التلقائي مفعّل: النشر يستعمل هاد النوافذ بدل المكتوبة يدويا' if auto_best else '⏸ التحديث التلقائي معطّل: النشر يستعمل النوافذ المكتوبة في الإعدادات'}</p>
{best_html}
<form method="post" action="/best-time"><button>🔄 حساب أفضل وقت</button></form>
<form method="post" action="/apply-best-time"><button class="primary">✅ طبّق الأوقات المقترحة</button></form>
</div>"""
    ready_html = ('<div class="post-grid">' + "".join(ready_cards) + '</div>'
                  if ready_cards else
                  '<p style="color:var(--muted)">لا توجد منشورات جاهزة — أضف رابط ريل واضغط "سحب الآن ⬇".</p>')

    return f"""<!DOCTYPE html><html lang="ar"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NEWS OUSSAMA — لوحة التحكم</title><style>{CSS}</style></head><body>
<div class="wrap">
<header>
<img class="logo" src="/logo" alt="NEWS OUSSAMA">
<div><h1>NEWS OUSSAMA</h1><p>إعادة نشر تلقائية • فحص كل {esc(settings.get('check_every_minutes'))} دقيقة • حد أقصى {esc(settings.get('max_posts_per_check'))} منشور{project_label}</p></div>
{mode_badge}
</header>
{status_html}
{stats_cards}
{token_card}
{telegram_card}
{whatsapp_card}

<div class="card">
<h2>📥 أضف منشور للطابور</h2>
{row_form("/queue", {"url": ""}, "أضف للطابور")}
{row_form("/queue-process", {"url": ""}, "سحب الآن ⬇", "primary")}
<form method="post" action="/process"><button class="primary">⬇ سحب ومعالجة الطابور ({len(queue_urls)})</button></form>
<form method="post" action="/discover"><button class="primary">🔍 اكتشاف منشورات جديدة من المصادر</button></form>
<p style="color:var(--muted);font-size:13px">الاكتشاف يفتح الصفحات في متصفح مسجّل فيه فيسبوك ويجمع أحدث الريلز — يحتاج إعدادا واحدا: <code>python -m src.discover --login</code></p>
</div>

<div class="card">
<h2>🎬 جاهز للنشر <span class="count">({len(ready)})</span></h2>
{ready_html}
</div>

{failed_card}

<div class="card">
<h2>📺 المصادر</h2>
{table(src_rows, ["الاسم", "الرابط", "مفعّل", "إجراءات"])}
{row_form("/add-source", {"name": "", "url": ""}, "إضافة مصدر")}
</div>

<div class="card">
<h2>📄 الوجهات (صفحاتك)</h2>
{table(dst_rows, ["الاسم", "page_id / account_id", "مفعّل", "إجراءات"])}
{row_form("/add-destination", {"name": "", "url": "", "page_id": "", "kind": "", "account_id": "", "username": ""}, "إضافة وجهة")}
<p style="color:var(--muted);font-size:13px">وجهة إنستغرام: النوع <code>instagram</code> ومعرّف الحساب <code>account_id</code> من <code>instagram-cli accounts</code> — نفس الكليب بالشعار يتنشر كـ Reel. النشر الأول قد يطلب موافقة (بطاقة) مثل facebook-cli.</p>
<p style="color:var(--muted);font-size:13px">وجهة تيك توك: النوع <code>tiktok</code> واسم المستخدم في <code>username</code> (مثال <code>aljazaer7</code>) — المقطع يتحوّل لنسخة تيك توك ويترفع كمسودة لصندوق الحساب (توكنات في <code>.env</code>، شوف <code>docs/tiktok.md</code>) وتنشرها بنقرة من التطبيق. حد المسودات المعلقة 5 في 24 ساعة.</p>
</div>

<div class="card">
<h2>⚙️ الإعدادات</h2>
{settings_form}
</div>

{best_card}

<div class="card">
<h2>🩺 فحص الصحة (توكنات وإعدادات)</h2>
<form method="post" action="/health"><button>🔍 فحص الصحة</button></form>
{health_html}
<p style="color:var(--muted);font-size:13px">يتحقق من صلاحية توكنات الصفحات وتاريخ انتهائها وانتهاء الوصول للبيانات، توكنات تيك توك/إنستغرام، الإعدادات وجلسة الاكتشاف. يشتغل وحدو مع كل دورة مراقب وينبّه عند التغيّر. التفاصيل في <code>docs/safety.md</code>.</p>
</div>

<div class="card">
<h2>🩺 فحص النظام</h2>
<form method="post" action="/diagnostics"><button>🔍 فحص كل شيء</button></form>
{diag_html}
</div>

<div class="card">
<h2>📊 إحصائيات المنشورات</h2>
<form method="post" action="/refresh-stats"><button>🔄 تحديث الإحصائيات</button></form>
<form method="post" action="/cleanup"><button>🧹 تنظيف الملفات القديمة</button></form>
<p style="color:var(--muted);font-size:13px">التنظيف يحذف ملفات التحميل الأقدم من {esc((settings.get('cleanup') or {}).get('keep_days', 30))} يوم للمنشورات المنشورة في كل الوجهات — المنشورات الجاهزة ما تتمسش.</p>
{table(stats_rows, ["المنشور", "الوجهة", "الرابط", "التفاعل", "آخر تحديث"]) if stats_rows else "<p style='color:var(--muted)'>لا توجد إحصائيات بعد — انشر منشورا ثم اضغط تحديث الإحصائيات.</p>"}
</div>

<p style="color:var(--muted)">منشورات معالجة (seen): {len(seen)} | منشورات منشورة: {len(published)} | <a href="/config.yaml">⬇ تحميل config.yaml</a></p>
<footer>NEWS OUSSAMA • إعادة النشر التلقائية</footer>
</div>
<script>
let wasBusy = false;
async function poll() {{
  try {{
    const r = await fetch('/status.json');
    const s = await r.json();
    const banner = document.getElementById('status-banner');
    if (s.last_action && s.last_action.message && banner) {{
      banner.textContent = s.last_action.message;
      banner.className = 'status ' + (s.last_action.ok ? 'ok' : 'bad');
    }}
    document.body.classList.toggle('busy', !!s.busy);
    if (wasBusy && !s.busy) location.reload();
    wasBusy = s.busy;
  }} catch (e) {{}}
}}
setInterval(poll, 5000);
// Disable a publish button the moment it is clicked: the server-side
// busy flag only appears after the next 5s poll, so a fast double-click
// used to send the same publish twice.
document.querySelectorAll('form').forEach(function(f) {{
  f.addEventListener('submit', function() {{
    f.querySelectorAll('button').forEach(function(b) {{ b.disabled = true; }});
  }});
}});
</script>
</body></html>"""


def resolve_port(cli_port: int | None = None) -> int:
    """Dashboard port: --port wins, then DASHBOARD_PORT from .env,
    then 8080. A non-numeric .env value falls back to 8080.

    .env.example documents DASHBOARD_PORT, but until this fix nothing
    ever read it — the dashboard always bound 8080.
    """
    if cli_port:
        return cli_port
    try:
        return int(env("DASHBOARD_PORT") or 8080)
    except ValueError:
        return 8080


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="src.dashboard")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true",
                    help="do not open the browser automatically")
    a = ap.parse_args(argv)
    port = resolve_port(a.port)
    server = ThreadingHTTPServer((a.host, port), Handler)
    url = f"http://{a.host}:{port}"
    if not a.no_browser:
        def _open() -> None:
            import time
            import webbrowser
            time.sleep(1.5)  # let the server bind first
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()
    print(f"Dashboard: {url}  (Ctrl+C to stop)")
    server.serve_forever()


if __name__ == "__main__":
    main()
