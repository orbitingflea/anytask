"""Protocol-only anyhelper plugin for background task-card housekeeping."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from importlib.resources import files
from typing import Any, NamedTuple

__all__ = ["PLUGIN", "handle", "preamble", "prompt"]

_NUDGE_RE = re.compile(r'"nudge"\s*:\s*(null|"(\w+)")')
_DEFAULT_LANGUAGE = "the user's language"
_DEFAULT_COOLDOWN_S = 1800.0
_MAX_ASSISTANT_MESSAGE_CHARS = 800
_TAIL_WINDOW_LINES = 20

_TEXT: dict[str, Any] = tomllib.loads(
    (files(__package__ or "anytask") / "helper_plugin.toml").read_text("utf-8")
)


class _Post(NamedTuple):
    text: str
    key: str = ""
    cooldown_s: float = 0.0
    wake_after_s: float | None = None


class _Plugin(NamedTuple):
    preamble: Callable[[Any], str]
    prompt: Callable[[Any], str | None]
    handle: Callable[[Any, Any], Sequence[_Post]]
    mcp_tools: tuple[str, ...] = ()


def preamble(ctx: Any) -> str:
    raw_language = ctx.options.get("language")
    language = (
        raw_language.strip()
        if isinstance(raw_language, str) and raw_language.strip()
        else _DEFAULT_LANGUAGE
    )
    return str(_TEXT["duty"]).format(status_language=language)


def prompt(ctx: Any) -> str | None:
    cursor = ctx.cursor
    events = ctx.events
    if not cursor or not cursor.total_lines or not events:
        return None
    ev = events[-1]
    if ev.get("stop_hook_active"):
        return None
    start_line = min(
        max(1, cursor.last_seen_line + 1, cursor.total_lines - _TAIL_WINDOW_LINES),
        cursor.total_lines,
    )
    fields = {
        "session_id": ev.get("session_id") or "",
        "t3_thread_id": ev.get("t3_thread_id") or "",
        "cwd": ev.get("cwd") or "",
        "path": cursor.path,
        "total_lines": cursor.total_lines,
        "size_bytes": cursor.size_bytes,
        "last_seen_line": cursor.last_seen_line,
        "start_line": start_line,
        "last_assistant_message": str(ev.get("last_assistant_message") or "")[
            :_MAX_ASSISTANT_MESSAGE_CHARS
        ],
    }
    return str(_TEXT["turn"]).format(**fields)


def handle(ctx: Any, record: Any) -> tuple[_Post, ...]:
    hits = _NUDGE_RE.findall(record.reply or "")
    code = hits[-1][1] if hits else ""
    if not code:
        return ()
    raw_nudges = ctx.options.get("nudges")
    custom_nudges = raw_nudges if isinstance(raw_nudges, Mapping) else {}
    text = custom_nudges[code] if code in custom_nudges else _TEXT["nudges"].get(code)
    if not isinstance(text, str) or not text:
        return ()
    cooldown_s = ctx.options.get("nudge_cooldown_s", _DEFAULT_COOLDOWN_S)
    return (_Post(text, code, cooldown_s, ctx.options.get("wake_after_s")),)


PLUGIN = _Plugin(preamble, prompt, handle, tuple(_TEXT["tools"]))
