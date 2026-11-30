"""Caption handling: keep the original title/caption and description.

Rules:
- The original caption is always preserved (template ``{caption}``).
- Optional hashtags from config are appended on their own lines.
- Facebook Page posts are limited to 1024 characters — longer text is
  truncated cleanly with ``...`` so the post never fails on length.
"""
from __future__ import annotations


def build_caption(caption: str, template: str = "{caption}",
                  max_chars: int = 1024,
                  hashtags: list[str] | None = None) -> str:
    """Build the final caption from the original one.

    Only ``{caption}`` is a placeholder — any other braces in the
    template stay literal instead of raising KeyError (the old
    ``template.format(...)`` crashed the whole run on one bad template).
    """
    caption = (caption or "").strip()
    text = (template or "{caption}").replace("{caption}", caption).strip()
    for tag in hashtags or []:
        tag = tag.strip()
        if not tag:
            continue
        if not tag.startswith("#"):
            tag = "#" + tag
        if tag not in text:
            text = f"{text}\n{tag}" if text else tag
    return truncate(text, max_chars)


def truncate(text: str, max_chars: int) -> str:
    """Truncate to max_chars, ending with '...' instead of mid-word."""
    max_chars = max(int(max_chars or 1024), 4)
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 3].rstrip()
    # avoid cutting in the middle of a word when possible
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "..."


def caption_for_destination(cfg: dict, dest: dict, caption: str) -> str:
    """Caption for one destination: its own template/hashtags win,
    otherwise the global caption settings.

    A destination with ``caption_template`` (e.g. "🎬 {caption} |
    NEWS OUSSAMA") or ``hashtags`` (e.g. ["الجزائر_سبعة"]) gets its
    own wording; a destination with neither falls back to the global
    template/hashtags. An explicit empty ``hashtags: []`` on a
    destination means "no hashtags for this page".
    """
    settings = (cfg.get("settings") or {}).get("caption", {}) or {}
    template = dest.get("caption_template") or settings.get(
        "template", "{caption}")
    hashtags = (dest.get("hashtags") if dest.get("hashtags") is not None
                else (settings.get("hashtags") or []))
    try:
        max_chars = int(settings.get("max_chars", 1024))
    except (TypeError, ValueError):
        max_chars = 1024
    return build_caption(caption, template, max_chars, hashtags)
