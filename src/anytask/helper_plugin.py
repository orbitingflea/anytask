"""Protocol-only background helper plugin for task-card housekeeping."""

from __future__ import annotations

import json
import math
import subprocess
import tomllib
from collections.abc import Callable, Mapping, Sequence
from importlib.resources import files
from typing import Any, NamedTuple

__all__ = ["PLUGIN", "handle", "preamble", "prompt"]

_DEFAULT_LANGUAGE = "the user's language"
_DEFAULT_COOLDOWN_S = 1800.0
_MAX_WAKE_AFTER_S = 604800.0
_MAX_ASSISTANT_MESSAGE_CHARS = 800
_TAIL_WINDOW_LINES = 20
_THREAD_KEY_TIMEOUT_S = 2.0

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


def _resolve_thread_key(options: Mapping[str, Any], thread_id: str) -> str:
    raw_cmd = options.get("thread_key_cmd")
    if (
        isinstance(raw_cmd, (str, bytes, bytearray))
        or not isinstance(raw_cmd, Sequence)
        or not raw_cmd
        or not all(isinstance(part, str) and part for part in raw_cmd)
    ):
        return ""
    if any("{thread_id}" in part for part in raw_cmd) and not thread_id:
        return ""
    resolved_cmd = [part.replace("{thread_id}", thread_id) for part in raw_cmd]
    try:
        proc = subprocess.run(
            resolved_cmd,
            capture_output=True,
            timeout=_THREAD_KEY_TIMEOUT_S,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    raw_output = proc.stdout.decode("utf-8", errors="replace")
    raw_trimmed = raw_output.rstrip("\r\n")
    lines = raw_trimmed.splitlines()
    if len(lines) != 1 or lines[0] != raw_trimmed:
        return ""
    output = lines[0].strip()
    if not output:
        return ""
    return output


def _parse_nonneg_float(value: Any, *, max_value: float | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    if not math.isfinite(result) or result < 0.0:
        return None
    if max_value is not None and result > max_value:
        return None
    return result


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
    raw_thread_id = ev.get("t3_thread_id")
    t3_thread_id = raw_thread_id.strip() if isinstance(raw_thread_id, str) else ""
    thread_key = _resolve_thread_key(ctx.options, t3_thread_id)
    fields = {
        "session_id": ev.get("session_id") or "",
        "thread_key": thread_key,
        "t3_thread_id": t3_thread_id,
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


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


def handle(ctx: Any, record: Any) -> tuple[_Post, ...]:
    reply = getattr(record, "reply", None)
    if not isinstance(reply, str):
        return ()
    try:
        parsed = json.loads(reply.strip(), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return ()
    if not isinstance(parsed, dict):
        return ()
    code = parsed.get("nudge")
    if not isinstance(code, str) or not code:
        return ()
    raw_nudges = ctx.options.get("nudges")
    custom_nudges = raw_nudges if isinstance(raw_nudges, Mapping) else {}
    text = custom_nudges[code] if code in custom_nudges else _TEXT["nudges"].get(code)
    if not isinstance(text, str) or not text:
        return ()
    raw_cooldown = _parse_nonneg_float(ctx.options.get("nudge_cooldown_s"))
    cooldown_s = _DEFAULT_COOLDOWN_S if raw_cooldown is None else raw_cooldown
    wake_after_s = _parse_nonneg_float(
        ctx.options.get("wake_after_s"), max_value=_MAX_WAKE_AFTER_S
    )
    return (_Post(text, code, cooldown_s, wake_after_s),)


PLUGIN = _Plugin(preamble, prompt, handle, tuple(_TEXT["tools"]))
