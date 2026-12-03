from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

from anytask import helper_plugin


class _Cursor(NamedTuple):
    path: Path
    total_lines: int
    size_bytes: int
    last_seen_line: int


class _Ctx(NamedTuple):
    events: tuple[Mapping[str, Any], ...]
    cursor: _Cursor | None
    options: Mapping[str, Any]


def _event(**overrides: Any) -> dict[str, Any]:
    return {
        "event": "Stop",
        "agent": "claude",
        "launch": "t3-thread",
        "session_id": "s-anytask",
        "cwd": "/work",
        "t3_thread_id": "th-at",
        **overrides,
    }


def test_plugin_contract_and_zero_anyhelper_import() -> None:
    assert "anyhelper" not in sys.modules
    plugin = helper_plugin.PLUGIN
    assert plugin.preamble is helper_plugin.preamble
    assert plugin.prompt is helper_plugin.prompt
    assert plugin.handle is helper_plugin.handle
    assert plugin.mcp_tools == (
        "anytask/list_tasks",
        "anytask/show_task",
        "anytask/update_task_state",
    )


def test_preamble_language_default_and_override() -> None:
    default_ctx = _Ctx((_event(),), None, {})
    default_text = helper_plugin.PLUGIN.preamble(default_ctx)
    assert "in the user's language" in default_text
    assert "include_done: true" in default_text
    assert "limit <= 25" in default_text
    assert "clear_status: true" in default_text
    assert "expected_updated_at" in default_text
    assert '{"nudge": null}' in default_text
    assert '{"nudge": "missing_card"}' in default_text
    assert '{"nudge": "stale_card"}' in default_text

    blank_ctx = _Ctx((_event(),), None, {"language": "   "})
    assert helper_plugin.PLUGIN.preamble(blank_ctx) == default_text

    zh_ctx = _Ctx((_event(),), None, {"language": "Simplified Chinese"})
    zh_text = helper_plugin.PLUGIN.preamble(zh_ctx)
    assert "in Simplified Chinese" in zh_text
    assert "the user's language" not in zh_text
    assert "expected_updated_at" in zh_text


def test_prompt_skips_and_windowing(tmp_path: Path) -> None:
    tx = tmp_path / "s.jsonl"
    tx.write_text("{}\n" * 30, encoding="utf-8")
    plugin = helper_plugin.PLUGIN

    assert plugin.prompt(_Ctx((_event(),), None, {})) is None
    assert plugin.prompt(_Ctx((), _Cursor(tx, 30, 90, 0), {})) is None
    assert plugin.prompt(_Ctx((_event(),), _Cursor(tx, 0, 0, 0), {})) is None
    assert (
        plugin.prompt(
            _Ctx((_event(stop_hook_active=True),), _Cursor(tx, 30, 90, 0), {})
        )
        is None
    )

    cases = [
        (5, 0, 1),
        (30, 0, 10),
        (40, 30, 31),
        (40, 40, 40),
        (100, 30, 80),
    ]
    for total, seen, expected_start in cases:
        ev = _event(
            t3_thread_id=None,
            last_assistant_message="{" + "a" * 950 + "}",
        )
        text = plugin.prompt(_Ctx((ev,), _Cursor(tx, total, total * 3, seen), {}))
        assert text is not None
        assert f"start_line={expected_start}" in text
        assert "t3_thread_id=\n" in text
        assert f"transcript_path={tx}" in text
        msg_line = next(
            line
            for line in text.splitlines()
            if line.startswith("last_assistant_message=")
        )
        assert len(msg_line.removeprefix("last_assistant_message=")) == 800


def test_handle_parses_nudges_and_options(tmp_path: Path) -> None:
    tx = tmp_path / "s.jsonl"
    plugin = helper_plugin.PLUGIN
    default_ctx = _Ctx((_event(),), _Cursor(tx, 30, 90, 0), {})

    assert plugin.handle(default_ctx, SimpleNamespace(reply='{"nudge": null}')) == ()
    assert (
        plugin.handle(
            default_ctx,
            SimpleNamespace(
                reply='Checked "nudge": "missing_card" earlier.\n{"nudge": null}'
            ),
        )
        == ()
    )
    assert (
        plugin.handle(default_ctx, SimpleNamespace(reply='{"nudge": "invented"}')) == ()
    )
    assert plugin.handle(default_ctx, SimpleNamespace(reply=None)) == ()

    missing_posts = plugin.handle(
        default_ctx, SimpleNamespace(reply='{"nudge": "missing_card"}')
    )
    assert len(missing_posts) == 1
    assert missing_posts[0].key == "missing_card"
    assert missing_posts[0].cooldown_s == 1800.0
    assert missing_posts[0].wake_after_s is None
    assert "task card" in missing_posts[0].text.lower()

    custom_ctx = _Ctx(
        (_event(),),
        _Cursor(tx, 30, 90, 0),
        {
            "nudge_cooldown_s": 900.0,
            "wake_after_s": 300.0,
            "nudges": {"missing_card": "Custom missing card nudge."},
        },
    )
    overridden = plugin.handle(
        custom_ctx, SimpleNamespace(reply='{"nudge": "missing_card"}')
    )
    assert len(overridden) == 1
    assert overridden[0].text == "Custom missing card nudge."
    assert overridden[0].key == "missing_card"
    assert overridden[0].cooldown_s == 900.0
    assert overridden[0].wake_after_s == 300.0

    fallback = plugin.handle(
        custom_ctx,
        SimpleNamespace(reply='Done.\n```json\n{"nudge": "stale_card"}\n```'),
    )
    assert len(fallback) == 1
    assert fallback[0].key == "stale_card"
    assert fallback[0].cooldown_s == 900.0
    assert fallback[0].wake_after_s == 300.0
    assert "title or overview" in fallback[0].text.lower()

    disabled_ctx = _Ctx(
        (_event(),),
        _Cursor(tx, 30, 90, 0),
        {"nudges": {"missing_card": ""}},
    )
    assert (
        plugin.handle(disabled_ctx, SimpleNamespace(reply='{"nudge": "missing_card"}'))
        == ()
    )
