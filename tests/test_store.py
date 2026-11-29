from __future__ import annotations

import errno
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from anytask import (
    MAX_ASK_CHARS,
    MAX_BODY_CHARS,
    MAX_STATUS_CHARS,
    MAX_TITLE_CHARS,
    TaskEvent,
    TaskNotFoundError,
    TaskStore,
    TaskWatcher,
    ValidationError,
    _store,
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


def test_create_accepts_single_pass_projects_iterable(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    gen: Any = (name for name in ("alpha", "beta", "alpha"))
    task = store.create(title="Generator projects", projects=gen)
    assert task.projects == ("alpha", "beta")
    assert store.get(task.id).projects == ("alpha", "beta")


def test_dangling_symlink_root_raises_validation_error(tmp_path: Path) -> None:
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    store = TaskStore(dangling)
    with pytest.raises(ValidationError, match="dangling symlink"):
        store.list()
    with pytest.raises(ValidationError, match="dangling symlink"):
        store.get("t-1")
    with pytest.raises(ValidationError, match="dangling symlink"):
        store.create(title="Fail")
    with pytest.raises(ValidationError, match="dangling symlink"):
        store.update("t-1", title="Fail")
    with pytest.raises(ValidationError, match="dangling symlink"):
        store.delete("t-1")


def test_rejects_fifo_and_socket_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if hasattr(os, "mkfifo"):
        os.mkfifo(tmp_path / "t-1.md")
        store = TaskStore(tmp_path)
        with pytest.raises(ValidationError, match="regular file"):
            store.get("t-1")
        with pytest.raises(ValidationError, match="regular file"):
            store.list()

    real_store = TaskStore(tmp_path)
    t2 = real_store.create(title="Regular")
    real_open = os.open

    def _enxio_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if str(path).endswith(f"{t2.id}.md"):
            raise OSError(errno.ENXIO, "no such device or address")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _enxio_open)
    with pytest.raises(ValidationError, match="regular file"):
        real_store.get(t2.id)


def test_fallback_without_dir_fd_rejects_internal_and_dangling_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_store, "_SUPPORTS_DIR_FD", False)
    store = TaskStore(tmp_path)
    store.create(title="Real task")
    (tmp_path / "t-2.md").symlink_to(tmp_path / "t-1.md")
    (tmp_path / "t-3.md").symlink_to(tmp_path / "does-not-exist.md")

    with pytest.raises(ValidationError, match="symlink"):
        store.get("t-2")
    with pytest.raises(ValidationError, match="symlink"):
        store.get("t-3")
    assert store.get("t-1").title == "Real task"


def test_write_temp_unlinks_when_os_close_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_close = os.close
    with _store.open_root_dir(tmp_path, create=False) as pinned:
        assert pinned is not None

        def _failing_close(fd: int) -> None:
            real_close(fd)
            raise OSError(errno.EIO, "close failed")

        monkeypatch.setattr(os, "close", _failing_close)
        with pytest.raises(OSError, match="close failed"):
            pinned.write_temp(b"payload")
        monkeypatch.setattr(os, "close", real_close)

    leftovers = [
        p.name for p in tmp_path.iterdir() if p.name.startswith(".anytask-tmp-")
    ]
    assert leftovers == []


def test_list_handles_concurrent_root_removal_on_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_store, "_SUPPORTS_DIR_FD", False)
    store = TaskStore(tmp_path)

    def _vanished(_path: Any) -> list[str]:
        raise FileNotFoundError

    monkeypatch.setattr(os, "listdir", _vanished)
    assert store.list() == []


def test_lone_surrogate_create_does_not_create_root(tmp_path: Path) -> None:
    root = tmp_path / "absent"
    store = TaskStore(root)
    with pytest.raises(ValidationError, match="surrogate"):
        store.create(title="a\ud800b")
    with pytest.raises(ValidationError, match="surrogate"):
        store.create(title="ok", body="a\ud800b")
    assert not root.exists()


def test_dir_fd_enabled_on_posix() -> None:
    if os.name == "posix" and hasattr(os, "O_DIRECTORY"):
        assert _store._SUPPORTS_DIR_FD is True


def test_link_uses_follow_symlinks_false_and_rejects_symlink_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "outside.txt"
    target.write_text("data", encoding="utf-8")
    (tmp_path / ".sym-tmp").symlink_to(target)

    with _store.open_root_dir(tmp_path, create=False) as pinned:
        assert pinned is not None
        with pytest.raises(ValidationError, match="symlink"):
            pinned.link(".sym-tmp", "t-1.md")

    seen_follow: list[bool | None] = []
    real_link = os.link
    if real_link in os.supports_follow_symlinks:

        def _spy_link(*args: Any, **kwargs: Any) -> None:
            seen_follow.append(kwargs.get("follow_symlinks"))
            real_link(*args, **kwargs)

        monkeypatch.setattr(os, "link", _spy_link)
        monkeypatch.setattr(os, "supports_follow_symlinks", {_spy_link})
        store = TaskStore(tmp_path)
        store.create(title="Check link")
        assert seen_follow == [False]


def test_fallback_read_retries_concurrent_replace_and_rejects_in_root_symlink_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_store, "_SUPPORTS_DIR_FD", False)
    store = TaskStore(tmp_path)
    store.create(title="v1")

    # Simulate an atomic os.replace between lstat and open (succeeds on retry).
    real_open = os.open
    replaced = False

    def _open_after_replace(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        nonlocal replaced
        if not replaced and str(path).endswith("t-1.md") and flags & os.O_WRONLY == 0:
            replaced = True
            new_tmp = tmp_path / ".swap"
            new_tmp.write_text(
                "---\n"
                "id: t-1\n"
                "title: v2\n"
                "state: todo\n"
                "created_at: 2026-11-28T22:00:00Z\n"
                "updated_at: 2026-11-28T22:00:01Z\n"
                "---\n",
                encoding="utf-8",
            )
            os.replace(new_tmp, tmp_path / "t-1.md")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _open_after_replace)
    assert store.get("t-1").title == "v2"
    assert replaced is True

    # Simulate rename-inside-root + symlink swap pointing to moved file (same inode).
    swapped = False

    def _open_with_symlink_swap(
        path: Any, flags: int, *args: Any, **kwargs: Any
    ) -> int:
        nonlocal swapped
        fd = real_open(path, flags, *args, **kwargs)
        if not swapped and str(path).endswith("t-1.md"):
            swapped = True
            moved = tmp_path / "moved.md"
            os.rename(tmp_path / "t-1.md", moved)
            (tmp_path / "t-1.md").symlink_to(moved)
        return fd

    monkeypatch.setattr(os, "open", _open_with_symlink_swap)
    with pytest.raises(ValidationError, match="symlink"):
        store.get("t-1")


def test_write_temp_rejects_zero_byte_write_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "write", lambda _fd, _buf: 0)
    with _store.open_root_dir(tmp_path, create=False) as pinned:
        assert pinned is not None
        with pytest.raises(OSError, match="zero-byte write"):
            pinned.write_temp(b"abc")
    leftovers = [
        p.name for p in tmp_path.iterdir() if p.name.startswith(".anytask-tmp-")
    ]
    assert leftovers == []


def test_symlink_loop_root_and_ancestor_raise_validation_error(tmp_path: Path) -> None:
    loop_a = tmp_path / "a"
    loop_b = tmp_path / "b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    for candidate in (loop_a, loop_a / "child"):
        store = TaskStore(candidate)
        with pytest.raises(ValidationError, match="symlink loop"):
            store.create(title="Loop")
        with pytest.raises(ValidationError, match="symlink loop"):
            store.list()


def test_field_length_limits_accept_exact_tolerance_and_leave_labels_uncapped(
    tmp_path: Path,
) -> None:
    assert (MAX_TITLE_CHARS, MAX_STATUS_CHARS, MAX_ASK_CHARS, MAX_BODY_CHARS) == (
        150,
        150,
        150,
        5_000,
    )
    store = TaskStore(tmp_path)
    task = store.create(
        title="  " + ("中" * 180) + "  ",
        state="blocked",
        status="s" * 180,
        ask="a" * 180,
        body="文" * 6_000,
        projects=["p" * 230],
        thread_key="k" * 230,
    )
    assert len(task.title) == 180
    assert store.get(task.id) == task


@pytest.mark.parametrize(
    ("field", "reported_limit", "hard_limit"),
    [
        ("title", MAX_TITLE_CHARS, 180),
        ("status", MAX_STATUS_CHARS, 180),
        ("ask", MAX_ASK_CHARS, 180),
        ("body", MAX_BODY_CHARS, 6_000),
    ],
)
def test_field_length_limits_reject_writes_reporting_base_limit(
    tmp_path: Path, field: str, reported_limit: int, hard_limit: int
) -> None:
    events: list[TaskEvent] = []
    missing_root = tmp_path / "missing"
    oversized = "x" * (hard_limit + 1)
    pattern = (
        rf"{field} exceeds maximum length of {reported_limit} characters "
        rf"\(got {hard_limit + 1}\)"
    )

    missing_store = TaskStore(missing_root, on_event=events.append)
    create_kwargs: dict[str, Any] = {
        "title": "ok",
        "state": "blocked" if field == "ask" else "in_progress",
        field: oversized,
    }
    with pytest.raises(ValidationError, match=pattern) as exc_info:
        missing_store.create(**create_kwargs)
    assert str(hard_limit) not in str(exc_info.value)
    assert not missing_root.exists()
    assert events == []

    store = TaskStore(tmp_path / "store", on_event=events.append)
    created = store.create(title="ok")
    events.clear()
    before = (tmp_path / "store" / "t-1.md").read_text(encoding="utf-8")

    update_kwargs: dict[str, Any] = {field: oversized}
    if field == "ask":
        update_kwargs["state"] = "blocked"
    with pytest.raises(ValidationError, match=pattern) as exc_info:
        store.update(created.id, **update_kwargs)
    assert str(hard_limit) not in str(exc_info.value)
    assert (tmp_path / "store" / "t-1.md").read_text(encoding="utf-8") == before
    assert events == []
    assert [
        p.name
        for p in (tmp_path / "store").iterdir()
        if p.name.startswith(".anytask-tmp-")
    ] == []


def test_non_blocked_oversized_ask_reports_state_invariant(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    with pytest.raises(ValidationError, match="must not carry an ask"):
        store.create(title="ok", state="todo", ask="x" * 181)
    task = store.create(title="ok")
    with pytest.raises(ValidationError, match="must not carry an ask"):
        store.update(task.id, state="in_progress", ask="x" * 181)


def test_legacy_oversized_task_remains_readable_updatable_and_deletable(
    tmp_path: Path,
) -> None:
    (tmp_path / "t-1.md").write_text(
        "---\n"
        "id: t-1\n"
        f"title: {'t' * 220}\n"
        "state: blocked\n"
        f"status: {'s' * 220}\n"
        f"ask: {'a' * 220}\n"
        "created_at: 2026-11-28T22:00:00Z\n"
        "updated_at: 2026-11-28T22:00:00Z\n"
        "---\n"
        f"{'b' * 7_000}",
        encoding="utf-8",
    )
    errors: list[tuple[Path, Exception]] = []
    watcher = TaskWatcher(tmp_path, on_error=lambda p, e: errors.append((p, e)))
    assert watcher.poll() == []
    assert errors == []

    store = TaskStore(tmp_path)
    assert [t.id for t in store.list()] == ["t-1"]
    assert len(store.get("t-1").body) == 7_000

    # Updating an unrelated field leaves untouched legacy fields intact.
    still_blocked = store.update("t-1", status="short status")
    assert still_blocked.status == "short status"
    assert still_blocked.ask == "a" * 220
    assert len(still_blocked.body) == 7_000

    # Leaving blocked auto-clears a legacy oversized ask.
    unblocked = store.update("t-1", state="in_progress")
    assert unblocked.ask is None

    # Writing a new oversized value still fails; trimming succeeds.
    with pytest.raises(ValidationError, match="maximum length of 150 characters"):
        store.update("t-1", title="n" * 181)
    trimmed = store.update("t-1", title="short", body="trimmed", state="done")
    assert trimmed.title == "short"
    assert trimmed.body == "trimmed"

    deleted = store.delete("t-1")
    assert deleted.id == "t-1"
    assert not (tmp_path / "t-1.md").exists()
