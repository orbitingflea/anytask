from __future__ import annotations

import errno
import os
import stat
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from anytask._format import format_task, parse_task
from anytask._types import (
    ENV_ROOT,
    TASK_ID_RE,
    AnytaskError,
    Task,
    TaskEvent,
    TaskNotFoundError,
    ValidationError,
    make_task,
    now_utc,
    should_notify,
    task_number,
    timestamp_sort_key,
    validate_inline,
    validate_state,
    validate_task_id,
)

EventCallback = Callable[[TaskEvent], None]


class _UnsetType:
    pass


_UNSET = _UnsetType()
_MAX_CREATE_ATTEMPTS = 10_000


def default_root() -> Path:
    configured = os.environ.get(ENV_ROOT, "").strip()
    if configured:
        return Path(configured).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "anytask"
    return Path.home() / ".local" / "share" / "anytask"


def _read_regular_text(path: Path, boundary: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValidationError(
                f"task file cannot be a symlink: {path.name}"
            ) from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValidationError(f"task path must be a regular file: {path.name}")
        resolved = Path(os.path.realpath(path))
        if not resolved.is_relative_to(boundary):
            raise ValidationError(f"task file escapes root: {path.name}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"task file is not valid UTF-8: {path.name}") from exc


def _write_temp(root: Path, payload: bytes) -> Path:
    fd, raw_name = tempfile.mkstemp(prefix=".anytask-tmp-", dir=root)
    tmp_path = Path(raw_name)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    os.close(fd)
    return tmp_path


def _fsync_dir(root: Path) -> None:
    try:
        dir_fd = os.open(root, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _is_task_filename(name: str) -> bool:
    return name.endswith(".md") and TASK_ID_RE.fullmatch(name[:-3]) is not None


class TaskStore:
    def __init__(
        self,
        root: str | Path,
        *,
        on_event: EventCallback | None = None,
    ) -> None:
        self._root = Path(root).expanduser()
        self._on_event = on_event

    @property
    def root(self) -> Path:
        return self._root

    def _ensure_root_dir(self) -> Path:
        if self._root.exists() and not self._root.is_dir():
            raise ValidationError(f"task root is not a directory: {self._root}")
        self._root.mkdir(parents=True, exist_ok=True)
        return Path(os.path.realpath(self._root))

    def _existing_root_boundary(self) -> Path | None:
        if not self._root.exists():
            return None
        if not self._root.is_dir():
            raise ValidationError(f"task root is not a directory: {self._root}")
        return Path(os.path.realpath(self._root))

    def _task_path(self, task_id: str) -> Path:
        validate_task_id(task_id)
        return self._root / f"{task_id}.md"

    def _emit(self, task_id: str, old: Task | None, new: Task | None) -> TaskEvent:
        event = TaskEvent(
            task_id=task_id,
            old=old,
            new=new,
            notify=should_notify(old, new),
        )
        if self._on_event is not None:
            self._on_event(event)
        return event

    def _highest_number(self) -> int:
        highest = 0
        with os.scandir(self._root) as entries:
            for entry in entries:
                if _is_task_filename(entry.name):
                    num = task_number(entry.name[:-3])
                    highest = max(highest, num)
        return highest

    def get(self, task_id: str) -> Task:
        checked_id = validate_task_id(task_id)
        boundary = self._existing_root_boundary()
        if boundary is None:
            raise TaskNotFoundError(f"task not found: {checked_id}")
        path = self._root / f"{checked_id}.md"
        try:
            text = _read_regular_text(path, boundary)
        except FileNotFoundError as exc:
            raise TaskNotFoundError(f"task not found: {checked_id}") from exc
        return parse_task(text, expected_id=checked_id)

    def list(
        self,
        *,
        include_done: bool = False,
        state: str | None = None,
        project: str | None = None,
        thread_key: str | None = None,
    ) -> list[Task]:
        checked_state = None if state is None else validate_state(state)
        checked_project = (
            None if project is None else validate_inline(project, "project")
        )
        checked_thread = (
            None if thread_key is None else validate_inline(thread_key, "thread_key")
        )
        boundary = self._existing_root_boundary()
        if boundary is None:
            return []

        tasks: list[Task] = []
        with os.scandir(self._root) as entries:
            names = [entry.name for entry in entries if _is_task_filename(entry.name)]

        for name in names:
            stem = name[:-3]
            path = self._root / name
            try:
                text = _read_regular_text(path, boundary)
            except FileNotFoundError:
                continue
            task = parse_task(text, expected_id=stem)
            if checked_state is not None:
                if task.state != checked_state:
                    continue
            elif not include_done and task.state == "done":
                continue
            if checked_project is not None and checked_project not in task.projects:
                continue
            if checked_thread is not None and task.thread_key != checked_thread:
                continue
            tasks.append(task)

        tasks.sort(
            key=lambda t: (
                -timestamp_sort_key(t.updated_at, "updated_at"),
                task_number(t.id),
            )
        )
        return tasks

    def create(
        self,
        *,
        title: str,
        state: str = "todo",
        body: str = "",
        projects: Sequence[str] | None = None,
        thread_key: str | None = None,
        status: str | None = None,
        ask: str | None = None,
    ) -> Task:
        now = now_utc()
        make_task(
            task_id="t-1",
            title=title,
            state=state,
            created_at=now,
            updated_at=now,
            body=body,
            projects=projects,
            thread_key=thread_key,
            status=status,
            ask=ask,
        )
        self._ensure_root_dir()
        next_num = self._highest_number() + 1

        for offset in range(_MAX_CREATE_ATTEMPTS):
            candidate_id = f"t-{next_num + offset}"
            task = make_task(
                task_id=candidate_id,
                title=title,
                state=state,
                created_at=now,
                updated_at=now,
                body=body,
                projects=projects,
                thread_key=thread_key,
                status=status,
                ask=ask,
            )
            target = self._root / f"{candidate_id}.md"
            payload = format_task(task).encode("utf-8")
            tmp_path = _write_temp(self._root, payload)
            try:
                os.link(tmp_path, target)
            except FileExistsError:
                _safe_unlink(tmp_path)
                continue
            except BaseException:
                _safe_unlink(tmp_path)
                raise
            _safe_unlink(tmp_path)
            _fsync_dir(self._root)
            self._emit(task.id, None, task)
            return task

        raise AnytaskError("failed to allocate unique task id after retries")

    def update(
        self,
        task_id: str,
        *,
        title: str | _UnsetType = _UNSET,
        state: str | _UnsetType = _UNSET,
        body: str | _UnsetType = _UNSET,
        projects: Sequence[str] | _UnsetType = _UNSET,
        thread_key: str | None | _UnsetType = _UNSET,
        status: str | None | _UnsetType = _UNSET,
        ask: str | None | _UnsetType = _UNSET,
    ) -> Task:
        old = self.get(task_id)
        new_state = (
            old.state if isinstance(state, _UnsetType) else validate_state(state)
        )
        if isinstance(ask, _UnsetType):
            new_ask = old.ask if new_state == "blocked" else None
        else:
            new_ask = ask

        updated = make_task(
            task_id=old.id,
            title=old.title if isinstance(title, _UnsetType) else title,
            state=new_state,
            created_at=old.created_at,
            updated_at=now_utc(),
            body=old.body if isinstance(body, _UnsetType) else body,
            projects=old.projects if isinstance(projects, _UnsetType) else projects,
            thread_key=(
                old.thread_key if isinstance(thread_key, _UnsetType) else thread_key
            ),
            status=old.status if isinstance(status, _UnsetType) else status,
            ask=new_ask,
        )
        target = self._task_path(old.id)
        if target.is_symlink():
            raise ValidationError(f"task file cannot be a symlink: {target.name}")
        tmp_path = _write_temp(self._root, format_task(updated).encode("utf-8"))
        try:
            os.replace(tmp_path, target)
        except BaseException:
            _safe_unlink(tmp_path)
            raise
        _fsync_dir(self._root)
        self._emit(updated.id, old, updated)
        return updated

    def delete(self, task_id: str) -> Task:
        old = self.get(task_id)
        target = self._task_path(old.id)
        if target.is_symlink():
            raise ValidationError(f"task file cannot be a symlink: {target.name}")
        try:
            target.unlink()
        except FileNotFoundError as exc:
            raise TaskNotFoundError(f"task not found: {old.id}") from exc
        _fsync_dir(self._root)
        self._emit(old.id, old, None)
        return old
