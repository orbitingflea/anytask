# anytask

Minimal, zero-dependency flat-store Markdown task tracker and CLI for AI coding agents.

## Design

- **One persistent object (`Task`):** Stored as one flat Markdown file per task at `<root>/<id>.md` (`t-1.md`, `t-2.md`, ...) with strict YAML-subset frontmatter and a free-text Markdown body overwritten in place. No SQL, no nested project directories, no counter file, and no daemon.
- **Python 3.11+ standard library only:** Zero third-party runtime dependencies (`dependencies = []`).
- **Mechanical `ask` invariant:** `state: blocked` requires a non-empty single-line `ask`. Non-`blocked` states forbid `ask`; leaving `blocked` via `update` automatically clears `ask`.
- **Events without sending notifications:** `anytask` never sends messages or pings itself. Mutations and the file watcher emit `(old, new)` `TaskEvent` records with `notify = should_notify(old, new)`, which is `True` only when entering `blocked` or when `ask` text changes while already `blocked`. Downstream chat bots or Web UIs own delivery (quiet footnotes/edits vs. loud pings).
- **Optional `projects` labels:** `projects` is a list of display/filter labels with zero effect on file path, task ID, permissions, or routing. No session-level project-claiming step is required.
- **Atomic single-file writes:** `create` links a flushed temp file (`os.link`, retrying on ID collision); `update` atomically replaces via `os.replace` (last-writer-wins on concurrent edits to the same task). Symlinks and path escapes are rejected.

## Task Fields

| Field | Required | Managed by | Description |
| --- | --- | --- | --- |
| `id` | Yes | Tool | Immutable sequential ID (`t-1`, `t-2`, ...), matching filename stem. |
| `title` | Yes | Caller | Single-line task goal (150-char limit; `create`/`update` error above 180, reporting 150, for 20% rounding tolerance). |
| `state` | Yes | Caller | `todo`, `in_progress`, `blocked`, or `done`. |
| `body` | No | Caller | Free-text Markdown overwritten in place (status details, links, checklist; 5,000-char limit, `create`/`update` error above 6,000, reporting 5,000, for 20% rounding tolerance). |
| `projects` | No | Caller | Zero, one, or many single-line display/filter labels (deduplicated). |
| `thread_key` | No | Caller | Loose, mutable single-line link to a thread or channel. |
| `status` | No | Caller | Single-line live progress text overwritten in place (150-char limit; `create`/`update` error above 180, reporting 150, for 20% rounding tolerance). |
| `ask` | When `blocked` | Caller / Tool | Single-line human prompt; auto-cleared when leaving `blocked` (150-char limit; `create`/`update` error above 180, reporting 150, for 20% rounding tolerance). |
| `created_at` | Yes | Tool | UTC timestamp (`YYYY-MM-DDTHH:MM:SS.ffffffZ`). |
| `updated_at` | Yes | Tool | UTC timestamp bumped on every `create` and `update`. |

## CLI

`--root <dir>` works before or after the subcommand. Resolution order: `--root`, `ANYTASK_ROOT`, `$XDG_DATA_HOME/anytask`, `~/.local/share/anytask`.

```bash
# Create a task (reads ANYTASK_PROJECT if --project is omitted; --no-project ignores it)
anytask create --title "Fix login timeout" --state in_progress --project auth --thread "slack:C1/T1" --status "Reproducing" --body -

# List active (non-done) tasks sorted by updated_at descending
anytask list
anytask list --all --project auth --thread "slack:C1/T1" --json

# Show one task
anytask show t-1
anytask show t-1 --json

# Update state, ask, status, labels, thread link, or body
anytask update t-1 --state blocked --ask "Should timeout be 30s or 60s?"
anytask update t-1 --state in_progress --status "Applying 30s timeout"  # auto-clears ask
anytask update t-1 --state done --clear-status --body "Set timeout to 30s in auth config."

# Delete a task
anytask delete t-1

# Stream change events as JSON lines (Ctrl-C exits 0)
anytask watch --interval 0.5
```

Mutating commands with `--json` (`create`, `update`, `delete`) and `watch` share the same `TaskEvent` JSON shape: `{"task_id", "old", "new", "notify"}`.

Environment variables:

- `ANYTASK_ROOT`: default root directory when `--root` is omitted.
- `ANYTASK_PROJECT`: optional comma-separated default project labels for `create` when neither `--project` nor `--no-project` is passed.

## Python API

```python
from anytask import TaskEvent, TaskStore, TaskWatcher, should_notify

def handle(event: TaskEvent) -> None:
    if event.notify and event.new is not None:
        print(f"Blocked {event.task_id}: {event.new.ask}")

store = TaskStore("/tmp/tasks", on_event=handle)
task = store.create(title="Ship v0.1", projects=["core"])
store.update(task.id, state="blocked", ask="Ready to tag release?")

watcher = TaskWatcher("/tmp/tasks")  # silent initial seed by default
events = watcher.poll()              # detects out-of-process file changes
```

## Known Tradeoffs

- **ID reuse on tail delete:** With no separate counter file, deleting the highest-numbered task allows its number to be allocated again on the next `create`.
- **Concurrent updates to the same task:** Atomic replace prevents corrupt or partial files, using last-writer-wins semantics (no version check or lock file).
- **Polling watcher:** `TaskWatcher` uses standard-library directory scanning for portability and zero dependencies. Malformed files invoke `on_error` while retaining the previous valid snapshot instead of emitting false deletes.
- **Separate boundaries:** If some tasks need separate sync or privacy boundaries, pass a different `--root`.

## Development

```bash
pip install -e ".[dev]"
black --check src tests
ruff check src tests
pyrefly check src tests
pytest -q
```
