"""Manage multiple auto-repost projects from one install.

Usage:
  python -m src.projects new <name>   # scaffold projects/<name>/
  python -m src.projects list         # show every project + its config

A project is a folder with its own config.yaml, state/ and .env —
its own sources, destinations, tokens and publish history. The code
and the logo stay shared. Run a project with:

  NEWS_OUSSAMA_PROJECT=<name> python -m src.dashboard
  NEWS_OUSSAMA_PROJECT=<name> python -m src.monitor
  run-project.bat <name>              # Windows, same thing

The repo root itself is the original project (no variable needed).
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from src.paths import PROJECTS_DIR  # noqa: E402

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

CONFIG_TEMPLATE = """# NEWS OUSSAMA — مشروع {name}
# عدّل المصادر والوجهات من لوحة التحكم، أو من هنا مباشرة.
# التشغيل:
#   NEWS_OUSSAMA_PROJECT={name} python -m src.dashboard
#   run-project.bat {name}   (ويندوز)
settings:
  check_every_minutes: 30
  max_posts_per_check: 3
  watermark:
    enabled: true
    position: bottom-right
    size_px: 194
    margin_px: 30
  caption:
    template: '{{caption}}'
    max_chars: 1024
    hashtags: []
  editor:
    crop_to_9x16: false
    max_duration_seconds: 0
    loudnorm: false
    min_duration_seconds: 0
  publish:
    mode: draft
    windows: []
    auto_best_time: false
  cleanup:
    keep_days: 30
  discovery:
    max_per_source: 5
    scroll_steps: 4
    auth_file: state/fb-auth.json
sources:
- url: https://www.facebook.com/goalalgeria16
  name: Goal Algeria
  enabled: false
destinations:
- url: https://www.facebook.com/NewsDz9
  name: NewsDz9
  page_id: ''
  enabled: false
"""

ENV_TEMPLATE = """# أسرار مشروع {name} — ما تدخلش في Git أبدا.
# توكنات الصفحات: الصقها من لوحة التحكم (صفحة التوكنات).
# FB_PAGE_ACCESS_TOKEN_<page_id>=
# FB_USER_ACCESS_TOKEN=
"""


def valid_name(name: str) -> bool:
    return bool(NAME_RE.match(name or ""))


def new_project(name: str, projects_dir: Path = PROJECTS_DIR) -> Path:
    """Scaffold projects/<name>/ with its own config, state and .env.

    Nothing is copied from the current project — no state, no tokens,
    no publish history — so a new project can never re-publish the
    old one's posts. Raises SystemExit on a bad name or an existing
    project.
    """
    if not valid_name(name):
        raise SystemExit(
            f"bad project name {name!r} — use letters, digits, - and _")
    root = projects_dir / name
    if root.exists():
        raise SystemExit(f"project {name!r} already exists at {root}")
    (root / "state" / "downloads").mkdir(parents=True)
    (root / "config.yaml").write_text(
        CONFIG_TEMPLATE.format(name=name), encoding="utf-8")
    (root / ".env").write_text(
        ENV_TEMPLATE.format(name=name), encoding="utf-8")
    (root / "README.md").write_text(
        f"# NEWS OUSSAMA — مشروع {name}\n\n"
        "مشروع مستقل من نفس التثبيت: مصادرو ووجهاتو وتوكناتو وسجل "
        "النشر تاعو وحدو.\n\n"
        "## التشغيل\n\n"
        f"- اللوحة: `NEWS_OUSSAMA_PROJECT={name} python -m src.dashboard`\n"
        f"  (ويندوز: `run-project.bat {name}`)\n"
        f"- الفحص التلقائي: `NEWS_OUSSAMA_PROJECT={name} python -m src.monitor`\n"
        f"- الحلقة المستمرة: `NEWS_OUSSAMA_PROJECT={name} python -m src.scheduler`\n\n"
        "## الإعداد\n\n"
        "1. فعّل مصدر ووجهة في config.yaml (أو من اللوحة).\n"
        "2. الصق توكنات الصفحات من صفحة التوكنات في اللوحة.\n"
        "3. بدّل الوضع من draft إلى auto في الإعدادات كي تكون جاهز.\n",
        encoding="utf-8")
    return root


def list_projects(projects_dir: Path = PROJECTS_DIR) -> list[dict]:
    """Every project folder with a config.yaml, with its config summary."""
    import yaml

    out: list[dict] = []
    if not projects_dir.is_dir():
        return out
    for root in sorted(p for p in projects_dir.iterdir() if p.is_dir()):
        config_file = root / "config.yaml"
        if not config_file.is_file():
            continue
        try:
            cfg = yaml.safe_load(config_file.read_text(encoding="utf-8"))
            cfg = cfg if isinstance(cfg, dict) else {}
        except Exception:  # noqa: BLE001 — a broken config still lists
            cfg = {}
        sources = cfg.get("sources") or []
        dests = cfg.get("destinations") or []
        out.append({
            "name": root.name,
            "sources": len(sources),
            "sources_enabled": sum(1 for s in sources
                                   if s.get("enabled", True)),
            "destinations": len(dests),
            "destinations_enabled": sum(1 for d in dests
                                        if d.get("enabled", True)),
            "has_env": (root / ".env").is_file(),
            "path": str(root),
        })
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="src.projects")
    sub = ap.add_subparsers(dest="command", required=True)
    new = sub.add_parser("new", help="scaffold a new project")
    new.add_argument("name")
    sub.add_parser("list", help="show every project")
    a = ap.parse_args(argv)
    if a.command == "new":
        root = new_project(a.name)
        print(f"✅ مشروع {a.name} جاهز في {root}")
        print(f"  اللوحة: NEWS_OUSSAMA_PROJECT={a.name} python -m src.dashboard")
        print(f"  (ويندوز: run-project.bat {a.name})")
        print("  الخطوة الجاية: فعّل مصدر ووجهة، والصق التوكنات من اللوحة.")
    else:
        projects = list_projects()
        if not projects:
            print("ما كاين حتى مشروع بعد — أنشئ واحد: "
                  "python -m src.projects new <name>")
            return
        for p in projects:
            print(f"• {p['name']}: {p['sources_enabled']}/{p['sources']} "
                  f"مصدر مفعّل، {p['destinations_enabled']}/"
                  f"{p['destinations']} وجهة مفعّلة"
                  f"{'' if p['has_env'] else ' — بلا .env'}")
        print("المشروع الرئيسي (جذر المستودع) يشتغل بلا متغير.")


if __name__ == "__main__":
    main()
