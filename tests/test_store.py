from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from anytask import (
    TaskEvent,
    TaskNotFoundError,
    TaskStore,
    ValidationError,
    should_notify,
)


def test_missing_root_lists_empty_and_get_raises(tmp_path: Path) -> None:
    root = tmp_path / "missing"
    store = TaskStore(root)
    assert store.list() == []
    with pytest.raises(TaskNotFoundError):
        store.get("t-1")
    assert not root.exists()


def test_invalid_create_does_not_create_root(tmp_path: Path) -> None:
    root = tmp_path / "missing"
    store = TaskStore(root)
    with pytest.raises(ValidationError):
        store.create(title="   ")
    with pytest.raises(ValidationError):
        store.create(title="Need input", state="blocked")
    with pytest.raises(ValidationError):
        store.create(title="Oops", state="todo", ask="Why?")
    assert not root.exists()


def test_crud_invariants_and_notify_matrix(tmp_path: Path) -> None:
    events: list[TaskEvent] = []
    store = TaskStore(tmp_path, on_event=events.append)

    t1 = store.create(
        title="Build parser",
        projects=["alpha", "beta", "alpha"],
        thread_key="zulip:1",
        status="drafting",
        body="initial",
    )
    assert t1.id == "t-1"
    assert t1.projects == ("alpha", "beta")
    assert events[-1].old is None
    assert events[-1].new == t1
    assert events[-1].notify is False

    # Entering blocked without ask fails.
    with pytest.raises(ValidationError, match="requires a non-empty ask"):
        store.update("t-1", state="blocked")

    # Entering blocked with ask notifies.
    t1_b1 = store.update("t-1", state="blocked", ask="Pick format?")
    assert t1_b1.state == "blocked"
    assert t1_b1.ask == "Pick format?"
    assert events[-1].notify is True

    # Editing body/status/title/projects while blocked does NOT re-notify.
    t1_b2 = store.update(
        "t-1",
        body="added details",
        status="still paused",
        projects=["alpha"],
    )
    assert t1_b2.ask == "Pick format?"
    assert events[-1].notify is False

    # Changing ask while blocked DOES re-notify.
    t1_b3 = store.update("t-1", ask="Pick JSON or YAML?")
    assert t1_b3.ask == "Pick JSON or YAML?"
    assert events[-1].notify is True

    # Same ask text while blocked does NOT re-notify.
    store.update("t-1", ask="Pick JSON or YAML?")
    assert events[-1].notify is False

    # Leaving blocked with explicit ask fails.
    with pytest.raises(ValidationError, match="must not carry an ask"):
        store.update("t-1", state="in_progress", ask="leftover")

    # Leaving blocked without ask auto-clears ask and is quiet.
    t1_run = store.update("t-1", state="in_progress", status=None, thread_key=None)
    assert t1_run.ask is None
    assert t1_run.status is None
    assert t1_run.thread_key is None
    assert events[-1].notify is False

    # Done hides from default list.
    store.update("t-1", state="done", body="shipped")
    assert events[-1].notify is False
    assert store.list() == []
    assert [t.id for t in store.list(include_done=True)] == ["t-1"]
    assert [t.id for t in store.list(state="done")] == ["t-1"]

    # Delete emits quiet delete event.
    deleted = store.delete("t-1")
    assert deleted.id == "t-1"
    assert events[-1].old == deleted
    assert events[-1].new is None
    assert events[-1].notify is False
    assert not (tmp_path / "t-1.md").exists()

    with pytest.raises(TaskNotFoundError):
        store.delete("t-1")


def test_create_directly_blocked_notifies(tmp_path: Path) -> None:
    events: list[TaskEvent] = []
    store = TaskStore(tmp_path, on_event=events.append)
    task = store.create(title="Approve deploy", state="blocked", ask="Deploy now?")
    assert events[-1].notify is True
    assert should_notify(None, task) is True


def test_list_filters_and_exact_timestamp_sorting(tmp_path: Path) -> None:
    # t-1 omits fractional seconds; t-2 is 0.5s later with fractional seconds.
    (tmp_path / "t-1.md").write_text(
        "---\n"
        "id: t-1\n"
        "title: Earlier without micros\n"
        "state: todo\n"
        "projects:\n"
        "  - web\n"
        "thread_key: th-1\n"
        "created_at: 2026-11-28T22:00:00Z\n"
        "updated_at: 2026-11-28T22:00:00Z\n"
        "---\n",
        encoding="utf-8",
    )
    (tmp_path / "t-2.md").write_text(
        "---\n"
        "id: t-2\n"
        "title: Later with micros\n"
        "state: in_progress\n"
        "projects:\n"
        "  - web\n"
        "  - api\n"
        "thread_key: th-2\n"
        "created_at: 2026-11-28T22:00:00Z\n"
        "updated_at: 2026-11-28T22:00:00.500000Z\n"
        "---\n",
        encoding="utf-8",
    )
    (tmp_path / "notes.md").write_text("ignored non-task file\n", encoding="utf-8")

    store = TaskStore(tmp_path)
    assert [t.id for t in store.list()] == ["t-2", "t-1"]
    assert [t.id for t in store.list(project="api")] == ["t-2"]
    assert [t.id for t in store.list(project="web")] == ["t-2", "t-1"]
    assert [t.id for t in store.list(thread_key="th-1")] == ["t-1"]
    assert [t.id for t in store.list(state="todo")] == ["t-1"]


def test_concurrent_create_allocates_unique_ids(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)

    def _make(i: int) -> str:
        return store.create(title=f"Task {i}").id

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(_make, range(24)))

    assert len(set(ids)) == 24
    assert len(store.list()) == 24
    leftovers = [
        p.name for p in tmp_path.iterdir() if p.name.startswith(".anytask-tmp-")
    ]
    assert leftovers == []


def test_rejects_symlinks_and_path_traversal(tmp_path: Path) -> None:
    store_dir = tmp_path / "tasks"
    store_dir.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text(
        "---\n"
        "id: t-1\n"
        "title: Escape\n"
        "state: todo\n"
        "created_at: 2026-11-28T22:00:00Z\n"
        "updated_at: 2026-11-28T22:00:00Z\n"
        "---\n",
        encoding="utf-8",
    )
    (store_dir / "t-1.md").symlink_to(outside)

    store = TaskStore(store_dir)
    with pytest.raises(ValidationError, match="symlink"):
        store.get("t-1")
    with pytest.raises(ValidationError, match="symlink"):
        store.list()
    with pytest.raises(ValidationError, match="symlink"):
        store.delete("t-1")
    with pytest.raises(ValidationError, match="invalid task id"):
        store.get("../secret")
    with pytest.raises(ValidationError, match="invalid task id"):
        store.get("t-01")


def test_rejects_file_as_root(tmp_path: Path) -> None:
    not_dir = tmp_path / "file"
    not_dir.write_text("x", encoding="utf-8")
    store = TaskStore(not_dir)
    with pytest.raises(ValidationError, match="not a directory"):
        store.list()
    with pytest.raises(ValidationError, match="not a directory"):
        store.create(title="Fail")
