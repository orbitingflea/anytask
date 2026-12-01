from __future__ import annotations

import threading
from pathlib import Path

import pytest

from anytask import TaskEvent, TaskStore, TaskWatcher, ValidationError, watch_tasks


def test_watcher_silent_seed_and_lifecycle_events(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    store.create(
        overview="Overview.",
        title="Pre-existing",
        state="blocked",
        ask="Already waiting?",
    )

    watcher = TaskWatcher(tmp_path)
    assert watcher.poll() == []

    # Same-state blocked body edit is quiet.
    store.update("t-1", body="more info")
    events = watcher.poll()
    assert len(events) == 1
    assert events[0].task_id == "t-1"
    assert events[0].notify is False

    # Changing ask while blocked triggers notify.
    store.update("t-1", ask="New question?")
    events = watcher.poll()
    assert len(events) == 1
    assert events[0].notify is True

    # Creating a new blocked task notifies; todo stays quiet.
    store.create(overview="Overview.", title="Second", state="todo")
    store.create(overview="Overview.", title="Third", state="blocked", ask="Confirm?")
    events = watcher.poll()
    assert [(e.task_id, e.notify) for e in events] == [("t-2", False), ("t-3", True)]

    # Deleting emits quiet delete.
    store.delete("t-2")
    events = watcher.poll()
    assert len(events) == 1
    assert events[0].task_id == "t-2"
    assert events[0].new is None
    assert events[0].notify is False


def test_watcher_emit_initial_and_missing_root(tmp_path: Path) -> None:
    missing = tmp_path / "later"
    watcher = TaskWatcher(missing)
    assert watcher.poll() == []

    store = TaskStore(missing)
    store.create(overview="Overview.", title="Arrived")
    events = watcher.poll()
    assert [e.task_id for e in events] == ["t-1"]

    initial = TaskWatcher(missing, emit_initial=True)
    events = initial.poll()
    assert [e.task_id for e in events] == ["t-1"]
    assert events[0].old is None


def test_watcher_preserves_snapshot_on_malformed_file(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    original = store.create(overview="Overview.", title="Good task")
    errors: list[tuple[Path, Exception]] = []
    watcher = TaskWatcher(tmp_path, on_error=lambda p, e: errors.append((p, e)))

    path = tmp_path / "t-1.md"
    path.write_text("corrupt", encoding="utf-8")
    assert watcher.poll() == []
    assert len(errors) == 1
    assert errors[0][0] == path

    # Fixing with a new state reports transition from previous valid snapshot.
    path.write_text(
        "---\n"
        "id: t-1\n"
        "title: Good task\n"
        "state: blocked\n"
        "ask: Fixed?\n"
        f"created_at: {original.created_at}\n"
        "updated_at: 2026-11-28T23:00:00Z\n"
        "---\n",
        encoding="utf-8",
    )
    events = watcher.poll()
    assert len(events) == 1
    assert events[0].old == original
    assert events[0].notify is True


def test_watcher_detects_same_size_in_place_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "t-1.md"
    base = (
        "---\n"
        "id: t-1\n"
        "title: Same len\n"
        "state: blocked\n"
        "ask: Option {opt}?\n"
        "created_at: 2026-11-28T22:00:00Z\n"
        "updated_at: 2026-11-28T22:00:00Z\n"
        "---\n"
    )
    path.write_text(base.format(opt="A"), encoding="utf-8")
    watcher = TaskWatcher(tmp_path)
    path.write_text(base.format(opt="B"), encoding="utf-8")
    events = watcher.poll()
    assert len(events) == 1
    assert events[0].notify is True


def test_watch_tasks_stops_and_validates_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "t-1.md").write_text("corrupt", encoding="utf-8")
    errors: list[tuple[Path, Exception]] = []
    for bad in (
        0,
        -1.0,
        float("nan"),
        float("inf"),
        threading.TIMEOUT_MAX + 1.0,
        10**400,
        -(10**400),
        True,
    ):
        with pytest.raises(ValidationError):
            watch_tasks(
                tmp_path,
                lambda _e: None,
                interval=bad,
                on_error=lambda p, e: errors.append((p, e)),
            )
    assert errors == []
    (tmp_path / "t-1.md").unlink()

    seen: list[TaskEvent] = []
    seeded = threading.Event()
    ready = threading.Event()
    stop = threading.Event()
    orig_poll = TaskWatcher.poll

    def _sync_poll(self: TaskWatcher) -> list[TaskEvent]:
        result = orig_poll(self)
        seeded.set()
        return result

    monkeypatch.setattr(TaskWatcher, "poll", _sync_poll)

    def _on_event(ev: TaskEvent) -> None:
        seen.append(ev)
        ready.set()

    thread = threading.Thread(
        target=watch_tasks,
        args=(tmp_path, _on_event),
        kwargs={"interval": 0.02, "stop_event": stop},
    )
    thread.start()
    try:
        assert seeded.wait(timeout=2.0)
        TaskStore(tmp_path).create(overview="Overview.", title="Live")
        assert ready.wait(timeout=2.0)
    finally:
        stop.set()
        thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert [e.task_id for e in seen] == ["t-1"]


def test_watcher_handles_huge_id_and_dangling_root_symlink(tmp_path: Path) -> None:
    root = tmp_path / "store"
    store = TaskStore(root)
    store.create(overview="Overview.", title="Ok")
    errors: list[tuple[Path, Exception]] = []
    watcher = TaskWatcher(root, on_error=lambda p, e: errors.append((p, e)))

    (root / "t-1.md").write_text(
        "---\n"
        f"id: t-{'9' * 5000}\n"
        "title: Huge\n"
        "state: todo\n"
        "created_at: 2026-11-28T22:00:00Z\n"
        "updated_at: 2026-11-28T22:00:00Z\n"
        "---\n",
        encoding="utf-8",
    )
    assert watcher.poll() == []
    assert len(errors) == 1
    assert isinstance(errors[0][1], ValidationError)

    (root / "t-1.md").unlink()
    root.rmdir()
    root.symlink_to(tmp_path / "missing-target")
    with pytest.raises(ValidationError, match="dangling symlink"):
        watcher.poll()


def test_watch_tasks_no_double_poll_and_respects_preset_stop(tmp_path: Path) -> None:
    (tmp_path / "t-1.md").write_text("corrupt", encoding="utf-8")
    errors: list[tuple[Path, Exception]] = []

    preset_stop = threading.Event()
    preset_stop.set()
    watch_tasks(
        tmp_path,
        lambda _e: None,
        interval=0.5,
        stop_event=preset_stop,
        on_error=lambda p, e: errors.append((p, e)),
    )
    assert errors == []

    class _StopOnFirstWait(threading.Event):
        def __init__(self) -> None:
            super().__init__()
            self.waits: list[float | None] = []

        def wait(self, timeout: float | None = None) -> bool:
            self.waits.append(timeout)
            self.set()
            return True

    stopper = _StopOnFirstWait()
    watch_tasks(
        tmp_path,
        lambda _e: None,
        interval=60.0,
        stop_event=stopper,
        on_error=lambda p, e: errors.append((p, e)),
    )
    assert stopper.waits == [60.0]
    assert len(errors) == 1
