"""Suggested colours for what interfaces show (SPEC §5.1).

Every action, decision choice, warning, level and step text carries
`style: {tone, color}`. `tone` is semantic; `color` is nixctl's suggestion for it,
from the one palette below, which `[ui.colors]` in config.toml may change per tone
(`danger = "#ff0000"`). An interface uses `style.color` unless it overrides that tone
itself; it never decides what is dangerous, only how it looks.
"""

from __future__ import annotations

import re

TONES = ("neutral", "info", "ok", "warning", "danger", "progress")
PALETTE = {
    "neutral": "#8b8d98",
    "info": "#0090ff",
    "ok": "#30a46c",
    "warning": "#ffb224",
    "danger": "#e5484d",
    "progress": "#12a594",
}
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")

# What each engine code looks like.
DANGER_TONE = {"none": "ok", "low": "warning", "high": "danger"}
WARNING_TONE = {"none": "warning", "low": "warning", "high": "danger"}
CHOICE_TONE = {"none": "neutral", "low": "warning", "high": "danger"}
LEVEL_TONE = {"ok": "ok", "info": "info", "warn": "warning", "error": "danger", "unknown": "neutral"}
STEP_STATE_TONE = {"pending": "neutral", "running": "progress", "ok": "ok", "failed": "danger",
                   "skipped": "neutral"}


def palette(config=None) -> dict:
    """tone -> colour: the built-in palette with config.toml's [ui.colors] on top
    (a value that is not #rrggbb, or an unknown tone, is ignored)."""
    out = dict(PALETTE)
    for tone, color in (getattr(config, "ui_colors", None) or {}).items():
        if tone in out and isinstance(color, str) and _HEX.match(color):
            out[tone] = color.lower()
    return out


def style(tone: str, config=None) -> dict:
    tone = tone if tone in PALETTE else "neutral"
    return {"tone": tone, "color": palette(config)[tone]}
