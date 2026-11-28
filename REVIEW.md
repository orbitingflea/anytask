Review against these repository invariants:

- Keep strictly one persistent object: `Task`, stored as one flat Markdown file per task (`<root>/<id>.md`). Reject nested per-project folders, secondary durable stores, counter files, lock files left behind on disk, or SQL engines.
- Runtime code must stay Python 3.11+ standard library only (`dependencies = []` in `pyproject.toml`).
- Enforce `ask` invariants mechanically on write and parse: `state == "blocked"` requires a non-empty single-line `ask`; non-`blocked` states forbid `ask` (leaving `blocked` on `update` auto-clears `ask`).
- `anytask` never sends notifications itself; it emits `(old, new)` `TaskEvent` values with `should_notify(old, new)` returning `True` only when entering `blocked` or changing `ask` while already `blocked`.
- `projects` is strictly an optional list of display/filter labels with no effect on file paths, IDs, permissions, or routing, and no separate session-level project-claiming step.
- Guard all file operations against path traversal, symlinks escaping or substituting task files, partial reads/writes (atomic create and atomic replace), and control/line-break characters in single-line fields.
- Prefer simple, direct, few-line implementations over speculative abstractions.
- Never include private host paths, personal usernames, or proprietary internal tool details in this repository.
