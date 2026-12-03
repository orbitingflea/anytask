from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from anytask import (
    ConflictError,
    TaskNotFoundError,
    TaskStore,
    ValidationError,
    _fs,
    _store,
    _types,
)


def test_lock_rejects_symlink_and_directory(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    task = store.create(overview="Overview.", title="Locked")
    outside = tmp_path / "outside.lock"
    outside.write_bytes(b"")
    lock_path = tmp_path / f".{task.id}.lock"
    lock_path.symlink_to(outside)
    with pytest.raises(ValidationError, match="symlink"):
        store.update(task.id, status="fail")
    lock_path.unlink()
    lock_path.mkdir()
    with pytest.raises(ValidationError, match="regular file"):
        store.update(task.id, status="fail")


def test_update_advances_updated_at_when_clock_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen = "2026-12-03T12:00:00.000000Z"
    monkeypatch.setattr(_types, "now_utc", lambda: frozen)
    monkeypatch.setattr(_store, "now_utc", lambda: frozen)
    store = TaskStore(tmp_path)
    first = store.create(overview="Overview.", title="Clock")
    second = store.update(
        first.id, status="step 1", expected_updated_at=first.updated_at
    )
    assert second.updated_at == "2026-12-03T12:00:00.000001Z"
    with pytest.raises(ConflictError):
        store.update(first.id, status="stale", expected_updated_at=first.updated_at)


def test_concurrent_cas_updates_allow_single_winner(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    created = store.create(overview="Overview.", title="Race")
    barrier = threading.Barrier(8)

    def _race(i: int) -> str:
        barrier.wait()
        try:
            store.update(
                created.id,
                status=f"worker-{i}",
                expected_updated_at=created.updated_at,
            )
            return "ok"
        except ConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_race, range(8)))

    assert results.count("ok") == 1
    assert results.count("conflict") == 7


def test_store_delete_holds_per_task_lock_and_prevents_resurrection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TaskStore(tmp_path)
    task = store.create(overview="Overview.", title="Do not resurrect")

    in_delete = threading.Event()
    release_delete = threading.Event()
    real_unlink = _fs.PinnedDir.unlink

    def _paused_unlink(self: _fs.PinnedDir, name: str) -> None:
        if name == f"{task.id}.md":
            in_delete.set()
            assert release_delete.wait(timeout=5)
        real_unlink(self, name)

    monkeypatch.setattr(_fs.PinnedDir, "unlink", _paused_unlink)

    with ThreadPoolExecutor(max_workers=2) as pool:
        del_fut = pool.submit(store.delete, task.id)
        assert in_delete.wait(timeout=5)

        upd_fut = pool.submit(store.update, task.id, status="zombie")
        with pytest.raises(TimeoutError):
            upd_fut.result(timeout=0.05)

        release_delete.set()
        del_fut.result(timeout=5)
        with pytest.raises(TaskNotFoundError):
            upd_fut.result(timeout=5)

    assert not (tmp_path / f"{task.id}.md").exists()


def test_store_update_lock_preserves_disjoint_concurrent_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TaskStore(tmp_path)
    task = store.create(overview="Overview.", title="Original")

    in_first = threading.Event()
    release_first = threading.Event()
    real_write_temp = _fs.PinnedDir.write_temp
    paused = False

    def _pause_once(self: _fs.PinnedDir, payload: bytes) -> str:
        nonlocal paused
        if not paused and b"from-a" in payload:
            paused = True
            in_first.set()
            assert release_first.wait(timeout=5)
        return real_write_temp(self, payload)

    monkeypatch.setattr(_fs.PinnedDir, "write_temp", _pause_once)

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(store.update, task.id, status="from-a")
        assert in_first.wait(timeout=5)

        fut_b = pool.submit(store.update, task.id, title="From B")
        with pytest.raises(TimeoutError):
            fut_b.result(timeout=0.05)

        release_first.set()
        fut_a.result(timeout=5)
        fut_b.result(timeout=5)

    final = store.get(task.id)
    assert final.status == "from-a"
    assert final.title == "From B"


def test_cross_process_flock_serializes_delete_and_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TaskStore(tmp_path)
    task = store.create(overview="Overview.", title="Cross proc")

    helper = (
        "import fcntl, os, sys; "
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
        "fcntl.flock(fd, fcntl.LOCK_EX); "
        "print('locked', flush=True); "
        "sys.stdin.readline(); "
        "os.unlink(sys.argv[2]); "
        "fcntl.flock(fd, fcntl.LOCK_UN); "
        "os.close(fd)"
    )
    lock_path = tmp_path / f".{task.id}.lock"
    task_path = tmp_path / f"{task.id}.md"
    proc = subprocess.Popen(
        [sys.executable, "-c", helper, str(lock_path), str(task_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None and proc.stdin is not None
    assert proc.stdout.readline().strip() == "locked"

    with ThreadPoolExecutor(max_workers=1) as pool:
        upd_fut = pool.submit(store.update, task.id, status="late")
        with pytest.raises(TimeoutError):
            upd_fut.result(timeout=0.05)

        proc.stdin.write("go\n")
        proc.stdin.flush()
        assert proc.wait(timeout=10) == 0
        with pytest.raises(TaskNotFoundError):
            upd_fut.result(timeout=10)

    assert not task_path.exists()

    # Fallback without dir_fd also honors flock cleanly.
    monkeypatch.setattr(_fs, "_SUPPORTS_DIR_FD", False)
    task2 = store.create(overview="Overview.", title="Fallback")
    lock_fd = os.open(tmp_path / f".{task2.id}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut2 = pool.submit(
            store.update, task2.id, status="after", expected_updated_at=task2.updated_at
        )
        with pytest.raises(TimeoutError):
            fut2.result(timeout=0.05)
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        assert fut2.result(timeout=10).status == "after"
