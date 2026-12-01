from __future__ import annotations

import builtins
import errno
import os
import secrets
import stat
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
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
    validate_field_lengths,
    validate_inline,
    validate_state,
    validate_task_id,
)

EventCallback = Callable[[TaskEvent], None]


class _UnsetType:
    pass


_UNSET = _UnsetType()
_MAX_CREATE_ATTEMPTS = 10_000
_MAX_TMP_ATTEMPTS = 128
_MAX_READ_RETRIES = 8

_SUPPORTS_DIR_FD: bool = (
    hasattr(os, "O_DIRECTORY")
    and os.listdir in os.supports_fd
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.link in os.supports_dir_fd
    and os.rename in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
)
_NON_REGULAR_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("EISDIR", "ENXIO", "EOPNOTSUPP")
    if (code := getattr(errno, name, None)) is not None
)


def default_root() -> Path:
    configured = os.environ.get(ENV_ROOT, "")
    if configured:
        if not configured.strip():
            raise ValidationError(f"{ENV_ROOT} must be non-empty")
        return Path(configured).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "")
    if xdg and os.path.isabs(xdg):
        return Path(xdg) / "anytask"
    return Path.home() / ".local" / "share" / "anytask"


def _is_task_filename(name: str) -> bool:
    return name.endswith(".md") and TASK_ID_RE.fullmatch(name[:-3]) is not None


def _is_symlink_path(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def _check_regular_stat(st: os.stat_result, name: str) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise ValidationError(f"task file cannot be a symlink: {name}")
    if not stat.S_ISREG(st.st_mode):
        raise ValidationError(f"task path must be a regular file: {name}")


class _PinnedDir:
    def __init__(self, *, dir_fd: int | None, base_dir: Path) -> None:
        self._dir_fd = dir_fd
        self._base_dir = base_dir

    def _entry_path(self, name: str) -> Path:
        return self._base_dir / name

    def list_task_names(self) -> list[str]:
        if self._dir_fd is not None:
            raw_names = os.listdir(self._dir_fd)
        else:
            raw_names = os.listdir(self._base_dir)
        return [name for name in raw_names if _is_task_filename(name)]

    def ensure_regular_entry(self, name: str) -> os.stat_result:
        if self._dir_fd is not None:
            st = os.stat(name, dir_fd=self._dir_fd, follow_symlinks=False)
        else:
            st = os.lstat(self._entry_path(name))
        _check_regular_stat(st, name)
        return st

    def read_regular_text(self, name: str) -> str:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        attempts = 1 if self._dir_fd is not None else _MAX_READ_RETRIES
        raw: bytes | None = None
        for _ in range(attempts):
            pre_st = self.ensure_regular_entry(name)
            try:
                if self._dir_fd is not None:
                    fd = os.open(name, flags, dir_fd=self._dir_fd)
                else:
                    fd = os.open(self._entry_path(name), flags)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValidationError(
                        f"task file cannot be a symlink: {name}"
                    ) from exc
                if exc.errno in _NON_REGULAR_ERRNOS:
                    raise ValidationError(
                        f"task path must be a regular file: {name}"
                    ) from exc
                raise
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ValidationError(f"task path must be a regular file: {name}")
                if self._dir_fd is None:
                    if not os.path.samestat(pre_st, fst):
                        continue
                    try:
                        post_st = self.ensure_regular_entry(name)
                        entry_path = self._entry_path(name)
                        resolved = Path(os.path.realpath(entry_path, strict=True))
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        if exc.errno == errno.ELOOP:
                            raise ValidationError(
                                f"task file cannot be a symlink: {name}"
                            ) from exc
                        raise
                    if not os.path.samestat(fst, post_st):
                        continue
                    if resolved != entry_path:
                        raise ValidationError(
                            f"task file cannot be a symlink or escape root: {name}"
                        )
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks)
                break
            finally:
                os.close(fd)
        if raw is None:
            raise AnytaskError(f"task file changed concurrently during open: {name}")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError(f"task file is not valid UTF-8: {name}") from exc

    def write_temp(self, payload: bytes) -> str:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd: int | None = None
        tmp_name = ""
        for _ in range(_MAX_TMP_ATTEMPTS):
            tmp_name = f".anytask-tmp-{os.getpid()}-{secrets.token_hex(8)}"
            try:
                if self._dir_fd is not None:
                    fd = os.open(tmp_name, flags, 0o600, dir_fd=self._dir_fd)
                else:
                    fd = os.open(self._entry_path(tmp_name), flags, 0o600)
                break
            except FileExistsError:
                continue
        if fd is None:
            raise AnytaskError("failed to allocate temporary task file")

        close_attempted = False
        try:
            view = memoryview(payload)
            written = 0
            while written < len(view):
                chunk_written = os.write(fd, view[written:])
                if chunk_written <= 0:
                    raise OSError(
                        errno.EIO, "zero-byte write while saving temporary task file"
                    )
                written += chunk_written
            os.fsync(fd)
            close_attempted = True
            os.close(fd)
        except BaseException:
            if not close_attempted:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.unlink_quiet(tmp_name)
            raise
        return tmp_name

    def link(self, src: str, dst: str) -> None:
        self.ensure_regular_entry(src)
        if os.link in os.supports_follow_symlinks:
            if self._dir_fd is not None:
                os.link(
                    src,
                    dst,
                    src_dir_fd=self._dir_fd,
                    dst_dir_fd=self._dir_fd,
                    follow_symlinks=False,
                )
            else:
                os.link(
                    self._entry_path(src),
                    self._entry_path(dst),
                    follow_symlinks=False,
                )
        elif self._dir_fd is not None:
            os.link(src, dst, src_dir_fd=self._dir_fd, dst_dir_fd=self._dir_fd)
        else:
            os.link(self._entry_path(src), self._entry_path(dst))

    def replace(self, src: str, dst: str) -> None:
        if self._dir_fd is not None:
            os.replace(src, dst, src_dir_fd=self._dir_fd, dst_dir_fd=self._dir_fd)
        else:
            os.replace(self._entry_path(src), self._entry_path(dst))

    def unlink(self, name: str) -> None:
        if self._dir_fd is not None:
            os.unlink(name, dir_fd=self._dir_fd)
        else:
            self._entry_path(name).unlink()

    def unlink_quiet(self, name: str) -> None:
        try:
            self.unlink(name)
        except OSError:
            pass

    def fsync(self) -> None:
        if self._dir_fd is None:
            return
        try:
            os.fsync(self._dir_fd)
        except OSError:
            pass


def _open_dir_fd(root: Path) -> int | None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        return os.open(root, flags)
    except FileNotFoundError:
        if _is_symlink_path(root):
            raise ValidationError(f"task root is a dangling symlink: {root}") from None
        return None
    except NotADirectoryError as exc:
        raise ValidationError(f"task root is not a directory: {root}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValidationError(f"task root symlink loop: {root}") from exc
        raise


def _validate_existing_root(root: Path) -> None:
    try:
        lst = os.lstat(root)
    except FileNotFoundError:
        return
    except NotADirectoryError as exc:
        raise ValidationError(f"task root is not a directory: {root}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValidationError(f"task root symlink loop: {root}") from exc
        raise
    if stat.S_ISLNK(lst.st_mode):
        try:
            target_st = os.stat(root)
        except FileNotFoundError:
            raise ValidationError(f"task root is a dangling symlink: {root}") from None
        except NotADirectoryError as exc:
            raise ValidationError(f"task root is not a directory: {root}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValidationError(f"task root symlink loop: {root}") from exc
            raise
        if not stat.S_ISDIR(target_st.st_mode):
            raise ValidationError(f"task root is not a directory: {root}")
    elif not stat.S_ISDIR(lst.st_mode):
        raise ValidationError(f"task root is not a directory: {root}")


@contextmanager
def open_root_dir(
    root: Path, *, create: bool
) -> Generator[_PinnedDir | None, None, None]:
    if create:
        _validate_existing_root(root)
        try:
            root.mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError) as exc:
            _validate_existing_root(root)
            raise ValidationError(f"task root is not a directory: {root}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValidationError(f"task root symlink loop: {root}") from exc
            raise

    if _SUPPORTS_DIR_FD:
        dir_fd = _open_dir_fd(root)
        if dir_fd is None:
            if create:
                raise ValidationError(f"task root disappeared during open: {root}")
            yield None
            return
        try:
            yield _PinnedDir(dir_fd=dir_fd, base_dir=root)
        finally:
            os.close(dir_fd)
        return

    try:
        st = os.stat(root)
    except FileNotFoundError:
        if _is_symlink_path(root):
            raise ValidationError(f"task root is a dangling symlink: {root}") from None
        if create:
            raise ValidationError(
                f"task root disappeared during open: {root}"
            ) from None
        yield None
        return
    except NotADirectoryError as exc:
        raise ValidationError(f"task root is not a directory: {root}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValidationError(f"task root symlink loop: {root}") from exc
        raise
    if not stat.S_ISDIR(st.st_mode):
        raise ValidationError(f"task root is not a directory: {root}")
    yield _PinnedDir(dir_fd=None, base_dir=Path(os.path.realpath(root)))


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

    def get(self, task_id: str) -> Task:
        checked_id = validate_task_id(task_id)
        with open_root_dir(self._root, create=False) as pinned:
            if pinned is None:
                raise TaskNotFoundError(f"task not found: {checked_id}")
            try:
                text = pinned.read_regular_text(f"{checked_id}.md")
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
    ) -> builtins.list[Task]:
        checked_state = None if state is None else validate_state(state)
        checked_project = (
            None if project is None else validate_inline(project, "project")
        )
        checked_thread = (
            None if thread_key is None else validate_inline(thread_key, "thread_key")
        )
        tasks: list[Task] = []
        with open_root_dir(self._root, create=False) as pinned:
            if pinned is None:
                return []
            try:
                names = pinned.list_task_names()
            except FileNotFoundError:
                return []
            except NotADirectoryError as exc:
                raise ValidationError(
                    f"task root is not a directory: {self._root}"
                ) from exc
            for name in names:
                stem = name[:-3]
                try:
                    text = pinned.read_regular_text(name)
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
        overview: str,
        state: str = "todo",
        body: str = "",
        projects: Sequence[str] | None = None,
        thread_key: str | None = None,
        status: str | None = None,
        ask: str | None = None,
    ) -> Task:
        now = now_utc()
        template = make_task(
            task_id="t-1",
            title=title,
            state=state,
            created_at=now,
            updated_at=now,
            body=body,
            overview=validate_inline(overview, "overview"),
            projects=projects,
            thread_key=thread_key,
            status=status,
            ask=ask,
        )
        validate_field_lengths(
            title=template.title,
            overview=template.overview,
            status=template.status,
            ask=template.ask,
            body=template.body,
        )
        created: Task | None = None
        with open_root_dir(self._root, create=True) as pinned:
            assert pinned is not None
            highest = 0
            for name in pinned.list_task_names():
                highest = max(highest, task_number(name[:-3]))
            next_num = highest + 1

            for offset in range(_MAX_CREATE_ATTEMPTS):
                candidate_id = f"t-{next_num + offset}"
                task = replace(template, id=candidate_id)
                target_name = f"{candidate_id}.md"
                tmp_name = pinned.write_temp(format_task(task).encode("utf-8"))
                try:
                    pinned.link(tmp_name, target_name)
                except FileExistsError:
                    pinned.unlink_quiet(tmp_name)
                    continue
                except BaseException:
                    pinned.unlink_quiet(tmp_name)
                    raise
                pinned.unlink_quiet(tmp_name)
                pinned.fsync()
                created = task
                break

        if created is None:
            raise AnytaskError("failed to allocate unique task id after retries")
        self._emit(created.id, None, created)
        return created

    def update(
        self,
        task_id: str,
        *,
        title: str | _UnsetType = _UNSET,
        overview: str | _UnsetType = _UNSET,
        state: str | _UnsetType = _UNSET,
        body: str | _UnsetType = _UNSET,
        projects: Sequence[str] | _UnsetType = _UNSET,
        thread_key: str | None | _UnsetType = _UNSET,
        status: str | None | _UnsetType = _UNSET,
        ask: str | None | _UnsetType = _UNSET,
    ) -> Task:
        checked_id = validate_task_id(task_id)
        target_name = f"{checked_id}.md"
        with open_root_dir(self._root, create=False) as pinned:
            if pinned is None:
                raise TaskNotFoundError(f"task not found: {checked_id}")
            try:
                old_text = pinned.read_regular_text(target_name)
            except FileNotFoundError as exc:
                raise TaskNotFoundError(f"task not found: {checked_id}") from exc
            old = parse_task(old_text, expected_id=checked_id)
            new_overview = (
                old.overview
                if isinstance(overview, _UnsetType)
                else validate_inline(overview, "overview")
            )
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
                overview=new_overview,
                projects=old.projects if isinstance(projects, _UnsetType) else projects,
                thread_key=(
                    old.thread_key if isinstance(thread_key, _UnsetType) else thread_key
                ),
                status=old.status if isinstance(status, _UnsetType) else status,
                ask=new_ask,
            )
            validate_field_lengths(
                title=None if isinstance(title, _UnsetType) else updated.title,
                overview=(
                    None if isinstance(overview, _UnsetType) else updated.overview
                ),
                status=None if isinstance(status, _UnsetType) else updated.status,
                ask=None if isinstance(ask, _UnsetType) else updated.ask,
                body=None if isinstance(body, _UnsetType) else updated.body,
            )
            tmp_name = pinned.write_temp(format_task(updated).encode("utf-8"))
            try:
                try:
                    pinned.ensure_regular_entry(target_name)
                except FileNotFoundError as exc:
                    raise TaskNotFoundError(f"task not found: {checked_id}") from exc
                pinned.replace(tmp_name, target_name)
            except BaseException:
                pinned.unlink_quiet(tmp_name)
                raise
            pinned.fsync()

        self._emit(updated.id, old, updated)
        return updated

    def delete(self, task_id: str) -> Task:
        checked_id = validate_task_id(task_id)
        target_name = f"{checked_id}.md"
        with open_root_dir(self._root, create=False) as pinned:
            if pinned is None:
                raise TaskNotFoundError(f"task not found: {checked_id}")
            try:
                old_text = pinned.read_regular_text(target_name)
            except FileNotFoundError as exc:
                raise TaskNotFoundError(f"task not found: {checked_id}") from exc
            old = parse_task(old_text, expected_id=checked_id)
            try:
                pinned.ensure_regular_entry(target_name)
                pinned.unlink(target_name)
            except FileNotFoundError as exc:
                raise TaskNotFoundError(f"task not found: {checked_id}") from exc
            pinned.fsync()

        self._emit(old.id, old, None)
        return old
