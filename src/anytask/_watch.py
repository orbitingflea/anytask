from __future__ import annotations

import math
import threading
from collections.abc import Callable
from pathlib import Path

from anytask._format import parse_task
from anytask._store import open_root_dir
from anytask._types import (
    AnytaskError,
    Task,
    TaskEvent,
    ValidationError,
    should_notify,
    task_number,
)

ErrorCallback = Callable[[Path, Exception], None]
EventCallback = Callable[[TaskEvent], None]


def validate_interval(interval: float) -> float:
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise ValidationError(
            f"interval must be finite, > 0, and <= {threading.TIMEOUT_MAX}: {interval!r}"
        )
    if isinstance(interval, float) and not math.isfinite(interval):
        raise ValidationError(
            f"interval must be finite, > 0, and <= {threading.TIMEOUT_MAX}: {interval!r}"
        )
    if interval <= 0 or interval > threading.TIMEOUT_MAX:
        raise ValidationError(
            f"interval must be finite, > 0, and <= {threading.TIMEOUT_MAX}: {interval!r}"
        )
    return float(interval)


class TaskWatcher:
    def __init__(
        self,
        root: str | Path,
        *,
        emit_initial: bool = False,
        on_error: ErrorCallback | None = None,
    ) -> None:
        self._root = Path(root).expanduser()
        self._on_error = on_error
        self._snapshot: dict[str, tuple[str, Task]] = {}
        if not emit_initial:
            self.poll()

    @property
    def root(self) -> Path:
        return self._root

    def _scan(self) -> tuple[dict[str, tuple[str, Task]], set[str]]:
        current: dict[str, tuple[str, Task]] = {}
        failed: set[str] = set()
        with open_root_dir(self._root, create=False) as pinned:
            if pinned is None:
                return {}, set()
            try:
                names = pinned.list_task_names()
            except FileNotFoundError:
                return {}, set()
            except NotADirectoryError as exc:
                raise ValidationError(
                    f"task root is not a directory: {self._root}"
                ) from exc

            for name in names:
                task_id = name[:-3]
                path = self._root / name
                try:
                    raw = pinned.read_regular_text(name)
                    previous = self._snapshot.get(task_id)
                    if previous is not None and previous[0] == raw:
                        current[task_id] = previous
                    else:
                        current[task_id] = (raw, parse_task(raw, expected_id=task_id))
                except FileNotFoundError:
                    continue
                except (AnytaskError, OSError) as exc:
                    failed.add(task_id)
                    if self._on_error is not None:
                        self._on_error(path, exc)
        return current, failed

    def poll(self) -> list[TaskEvent]:
        current, failed = self._scan()
        events: list[TaskEvent] = []
        next_snapshot: dict[str, tuple[str, Task]] = dict(current)

        for task_id, entry in self._snapshot.items():
            if task_id in failed:
                next_snapshot[task_id] = entry
            elif task_id not in current:
                events.append(
                    TaskEvent(
                        task_id=task_id,
                        old=entry[1],
                        new=None,
                        notify=False,
                    )
                )

        for task_id, (_, new_task) in current.items():
            previous = self._snapshot.get(task_id)
            if previous is None:
                events.append(
                    TaskEvent(
                        task_id=task_id,
                        old=None,
                        new=new_task,
                        notify=should_notify(None, new_task),
                    )
                )
            elif previous[1] != new_task:
                events.append(
                    TaskEvent(
                        task_id=task_id,
                        old=previous[1],
                        new=new_task,
                        notify=should_notify(previous[1], new_task),
                    )
                )

        self._snapshot = next_snapshot
        events.sort(key=lambda e: task_number(e.task_id))
        return events

    def watch(
        self,
        callback: EventCallback,
        *,
        interval: float = 0.5,
        stop_event: threading.Event | None = None,
    ) -> None:
        checked = validate_interval(interval)
        stopper = stop_event if stop_event is not None else threading.Event()
        while not stopper.is_set():
            for event in self.poll():
                callback(event)
            if stopper.wait(checked):
                return


def watch_tasks(
    root: str | Path,
    callback: EventCallback,
    *,
    interval: float = 0.5,
    emit_initial: bool = False,
    stop_event: threading.Event | None = None,
    on_error: ErrorCallback | None = None,
) -> None:
    checked = validate_interval(interval)
    stopper = stop_event if stop_event is not None else threading.Event()
    if stopper.is_set():
        return
    watcher = TaskWatcher(root, emit_initial=emit_initial, on_error=on_error)
    if not emit_initial and stopper.wait(checked):
        return
    watcher.watch(callback, interval=checked, stop_event=stopper)
