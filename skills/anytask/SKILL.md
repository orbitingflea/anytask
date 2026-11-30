---
name: anytask
description: Use when you need to check, create, update, or remove ongoing task information.
---

# AnyTask

`anytask` is a task board shared by you and other agent sessions. Each task records the status of a piece of ongoing work.

## Scope of Task

A task is a unit of work whose state is beyond a single agent response, which can be summarized in one short title. Typical examples:
- Development work like a bug fix, a feature implementation, etc. A task is typically one or few closely related PRs.
- Discussion with the user to design something.
- Explaining something to the user that takes more than one turn.

One session can handle many tasks, and one task can span multiple sessions.

## Structure of Task

A task stores the current snapshot of the work status, and in particular should not be a history log. It has the following fields:
- `title`: a short name of the task (150 characters max).
- `body`: a free-form Markdown text to describe the context for the task, including but not limited to the background, motivation, intent, goal, high-level approach, key knowledge for working on the task, current progress, and outcome (if available). Stay under 5000 characters.
- `projects`: a (list of) project labels that are closely related to this task. Typically you have one project-label per task, though 0 or many are permitted.
- `thread_key` (optional): ID of the task's leader thread. A task has at most one leader thread, which is responsible for making progress on the task and serves as its point of contact. When creating a task, set it to your session's `anychat` thread ID, or leave it empty if your session has none. When you take over a task from another thread, update `thread_key` to your session's `anychat` thread ID, or clear it if your session has none.
- `state` is `todo`, `in_progress`, `blocked`, or `done`.
  - `todo` means the task has not started yet (likely because prerequisites are not met)
  - `in_progress` means the task is in progress normally
    - For tasks that are `in_progress`, set the `status` field: a one-line short summary of the current progress (150 characters max). More details of progress can be added to `body` if helpful.
  - `blocked` particularly means the work is paused and is waiting on the user (not on background tasks, other agents, or CI).
    - For tasks that are `blocked`, set the `ask` field: a one-line short summary of what you need the user to do to unblock this task (from a high level; 150 characters max).
  - `done` means the task is already finished.

Note that the character limits are a loose cap, not a target length. Usually you should stay far below the character limit.

Keep each task up-to-date throughout the work. Before starting work on a task (whether new, `todo`, or `blocked`), create it or update it so that `state` is `in_progress` and `status` is up-to-date. Update the task's fields whenever the goal, progress, or state changes (for example, set `ask` when `blocked`, and clear `status` when `done`). If your standard workflow involves following a playbook or checklist for a task, put the playbook or checklist in `body` (shortened if needed to stay under the limit) and update `status` after each step.

## Talking to the User

Unless stated otherwise, `anytask` is agents' internal tool: The user cannot see tasks, is unaware of this system, and receives no notification when a task changes status. Do not mention `anytask` or task IDs to the user, and still communicate directly in chat. Keep the task information up-to-date for other agents to read.

## Commands

```bash
anytask list  # displaying non-done tasks; also --all, --state, --project, --thread
anytask show <id>
anytask create --title "..." --state in_progress --project <label> --status "..." --body -
anytask update <id> --state blocked --ask "..."
anytask update <id> --state in_progress --status "..."
anytask update <id> --state done --clear-status --body "..."
```

`--body -` reads stdin. Pass `--thread <id>` on `create` or `update` to set `thread_key`. `update` replaces passed fields (`--body`, `--project`, `--thread`) instead of appending, and leaving `blocked` clears `ask` automatically. See `anytask --help` or `anytask <cmd> --help` for `delete`, `--clear-*`, and other flags.
