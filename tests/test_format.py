from __future__ import annotations

import pytest

from anytask._format import format_task, parse_task
from anytask._types import ValidationError, make_task


def test_round_trip_minimal_task() -> None:
    task = make_task(
        task_id="t-1",
        title="Ship MVP",
        state="todo",
        created_at="2026-11-28T22:00:00.000001Z",
        updated_at="2026-11-28T22:00:00.000001Z",
    )
    rendered = format_task(task)
    assert "projects:" not in rendered
    assert "thread_key:" not in rendered
    assert "status:" not in rendered
    assert "ask:" not in rendered
    assert parse_task(rendered, expected_id="t-1") == task


def test_round_trip_full_special_chars_and_body() -> None:
    body = "---\nleading separator\n\n- [x] done\r\n- [ ] next\nno trailing newline"
    task = make_task(
        task_id="t-42",
        title='Fix: "quoted" & #hash — true / null / 123',
        state="blocked",
        projects=("true", "alpha:beta", "中文项目"),
        thread_key="discord:guild/chan:999",
        status="step '1' of 2: waiting",
        ask="Use 30s or 60s?",
        created_at="2026-11-28T22:00:00Z",
        updated_at="2026-11-28T22:05:00.654321Z",
        body=body,
    )
    rendered = format_task(task)
    parsed = parse_task(rendered, expected_id="t-42")
    assert parsed == task


def test_parse_hand_edited_plain_and_single_quoted_scalars() -> None:
    raw = (
        "---\r\n"
        "id: t-3\r\n"
        "title: 'Can''t stop: won''t stop'\r\n"
        "state: blocked\r\n"
        "projects: []\r\n"
        "ask: Approve this change?\r\n"
        "created_at: 2026-11-28T22:00:00Z\r\n"
        "updated_at: 2026-11-28T22:00:01Z\r\n"
        "---\r\n"
        "Hello body\n"
    )
    parsed = parse_task(raw, expected_id="t-3")
    assert parsed.title == "Can't stop: won't stop"
    assert parsed.projects == ()
    assert parsed.ask == "Approve this change?"
    assert parsed.body == "Hello body\n"


def test_parse_closing_delimiter_without_trailing_newline() -> None:
    raw = (
        "---\n"
        "id: t-1\n"
        "title: Bare end\n"
        "state: done\n"
        "created_at: 2026-11-28T22:00:00Z\n"
        "updated_at: 2026-11-28T22:00:00Z\n"
        "---"
    )
    parsed = parse_task(raw, expected_id="t-1")
    assert parsed.body == ""


@pytest.mark.parametrize(
    "bad_raw",
    [
        "no frontmatter\n",
        "---\nid: t-1\n",
        "---\nid: t-1\n\ntitle: x\nstate: todo\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: x\nstate: todo\nextra: nope\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\nid: t-1\ntitle: x\nstate: todo\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: x\nstate: todo\nprojects:\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: x\nstate: todo\nprojects: inline\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: x\nstate: blocked\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: x\nstate: todo\nask: stray\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: 'a'''b'\nstate: todo\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        '---\nid: t-1\ntitle: "unterminated\nstate: todo\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n',
        "---\nid: t-1\ntitle: a\rb\nstate: todo\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle:x\nstate: todo\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: x\nstate: todo\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\nprojects:\n---\n",
        "---\nid: t-1\ntitle: x\nstate: todo\nprojects:\n  bad\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: x\nstate: invalid\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-0\ntitle: x\nstate: todo\ncreated_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        "---\nid: t-1\ntitle: x\nstate: todo\ncreated_at: not-a-time\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
    ],
)
def test_parse_rejects_malformed_frontmatter(bad_raw: str) -> None:
    with pytest.raises(ValidationError):
        parse_task(bad_raw)


def test_parse_rejects_expected_id_mismatch() -> None:
    raw = (
        "---\n"
        "id: t-2\n"
        "title: Mismatch\n"
        "state: todo\n"
        "created_at: 2026-11-28T22:00:00Z\n"
        "updated_at: 2026-11-28T22:00:00Z\n"
        "---\n"
    )
    with pytest.raises(ValidationError, match="does not match filename stem"):
        parse_task(raw, expected_id="t-1")


@pytest.mark.parametrize(
    "bad_char",
    [
        "\n",
        "\r",
        "\t",
        "\x00",
        "\x0b",
        "\x0c",
        "\x1b",
        "\x1c",
        "\x7f",
        "\x85",
        "\u2028",
        "\u2029",
    ],
)
def test_rejects_control_and_linebreak_chars_in_inline_fields(bad_char: str) -> None:
    with pytest.raises(ValidationError):
        make_task(
            task_id="t-1",
            title=f"a{bad_char}b",
            state="todo",
            created_at="2026-11-28T22:00:00Z",
            updated_at="2026-11-28T22:00:00Z",
        )
