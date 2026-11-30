"""Project roots: one install, many projects.

The original single-project layout is the repo root itself
(config.yaml, state/, .env at the top level). A named project lives
under projects/<name>/ with its own config.yaml, state/ and .env —
its own sources, destinations, tokens and publish history — while
the code, the logo and the install stay shared.

Selection is one environment variable, read when a module starts:

    NEWS_OUSSAMA_PROJECT=football2 python3 -m src.dashboard

Unset (or empty) means the repo root — the behaviour every existing
install already has. A name that has no folder under projects/ fails
fast with a clear message instead of silently using the wrong state.
"""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROJECTS_DIR = REPO_ROOT / "projects"


def project_name() -> str:
    """The selected project name, or "" for the repo-root project."""
    return (os.environ.get("NEWS_OUSSAMA_PROJECT") or "").strip()


def project_root(name: str | None = None) -> Path:
    """Root dir of a project: its config.yaml, state/ and .env live here.

    ``name`` overrides the environment; None reads
    NEWS_OUSSAMA_PROJECT. Unset means the repo root itself.
    """
    selected = (name if name is not None else project_name())
    selected = (selected or "").strip()
    if not selected:
        return REPO_ROOT
    root = PROJECTS_DIR / selected
    if not root.is_dir():
        raise SystemExit(
            f"project {selected!r} not found under projects/ — create it "
            f"with: python -m src.projects new {selected}")
    return root
