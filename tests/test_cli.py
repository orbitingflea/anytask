from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from anytask import TaskEvent
from anytask._cli import main
from anytask._store import default_root


def test_cli_full_workflow_and_root_position(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANYTASK_PROJECT", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO("body line 1\nbody line 2\n"))

    # --root after subcommand
    rc = main(
        [
            "create",
            "--root",
            str(tmp_path),
            "--title",
            "Write tests",
            "--overview",
            "Exercise the CLI end to end.",
            "--project",
            "core",
            "--thread",
            "slack:1",
            "--status",
            "starting",
            "--body",
            "-",
            "--json",
        ]
    )
    assert rc == 0
    created = json.loads(capsys.readouterr().out)
    assert created["task_id"] == "t-1"
    assert created["old"] is None
    assert created["notify"] is False
    assert created["new"]["body"] == "body line 1\nbody line 2\n"
    assert created["new"]["projects"] == ["core"]
    assert created["new"]["overview"] == "Exercise the CLI end to end."

    # --root before subcommand
    rc = main(["--root", str(tmp_path), "list"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out == "t-1  todo  Write tests  [core]  thread:slack:1  status: starting"

    # Update to blocked notifies.
    rc = main(
        [
            "update",
            "t-1",
            "--root",
            str(tmp_path),
            "--state",
            "blocked",
            "--ask",
            "Ship now?",
            "--json",
        ]
    )
    assert rc == 0
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["notify"] is True
    assert blocked["new"]["ask"] == "Ship now?"

    # Show text format
    rc = main(["show", "t-1", "--root", str(tmp_path)])
    assert rc == 0
    shown = capsys.readouterr().out
    assert "ask: Ship now?" in shown
    assert "title: Write tests\noverview: Exercise the CLI end to end.\n" in shown
    assert "body line 1\nbody line 2\n" in shown

    # Clear status/thread/projects and move to done (auto-clears ask).
    rc = main(
        [
            "update",
            "t-1",
            "--root",
            str(tmp_path),
            "--state",
            "done",
            "--clear-status",
            "--clear-thread",
            "--clear-projects",
            "--json",
        ]
    )
    assert rc == 0
    done = json.loads(capsys.readouterr().out)
    assert done["notify"] is False
    assert done["new"]["ask"] is None
    assert done["new"]["status"] is None
    assert done["new"]["thread_key"] is None
    assert done["new"]["projects"] == []

    # Hidden from default list, visible with --all.
    assert main(["list", "--root", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["list", "--root", str(tmp_path), "--all", "--json"]) == 0
    assert [t["id"] for t in json.loads(capsys.readouterr().out)] == ["t-1"]

    # Delete emits TaskEvent JSON.
    assert main(["delete", "t-1", "--root", str(tmp_path), "--json"]) == 0
    deleted = json.loads(capsys.readouterr().out)
    assert deleted["task_id"] == "t-1"
    assert deleted["new"] is None
    assert deleted["notify"] is False


def test_cli_env_project_default_and_no_project(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANYTASK_ROOT", str(tmp_path))
    monkeypatch.setenv("ANYTASK_PROJECT", "alpha, beta")

    assert (
        main(["create", "--overview", "Overview.", "--title", "Uses env", "--json"])
        == 0
    )
    ev1 = json.loads(capsys.readouterr().out)
    assert ev1["new"]["projects"] == ["alpha", "beta"]

    assert (
        main(
            [
                "create",
                "--overview",
                "Overview.",
                "--title",
                "Explicit",
                "--project",
                "gamma",
                "--json",
            ]
        )
        == 0
    )
    ev2 = json.loads(capsys.readouterr().out)
    assert ev2["new"]["projects"] == ["gamma"]

    assert (
        main(
            [
                "create",
                "--overview",
                "Overview.",
                "--title",
                "None",
                "--no-project",
                "--json",
            ]
        )
        == 0
    )
    ev3 = json.loads(capsys.readouterr().out)
    assert ev3["new"]["projects"] == []


def test_cli_errors_return_nonzero(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["show", "t-99", "--root", str(tmp_path)]) == 1
    assert "task not found" in capsys.readouterr().err

    assert (
        main(
            [
                "create",
                "--root",
                str(tmp_path),
                "--overview",
                "Overview.",
                "--title",
                "One",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == "t-1"

    assert main(["update", "t-1", "--root", str(tmp_path)]) == 1
    assert "at least one field flag" in capsys.readouterr().err

    assert main(["update", "t-1", "--root", str(tmp_path), "--state", "blocked"]) == 1
    assert "requires a non-empty ask" in capsys.readouterr().err


def test_default_root_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANYTASK_ROOT", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", "relative/dir")
    assert default_root() == Path.home() / ".local" / "share" / "anytask"

    monkeypatch.setenv("XDG_DATA_HOME", f" {tmp_path / 'xdg'}")
    assert default_root() == Path.home() / ".local" / "share" / "anytask"

    spaced_xdg = f"{tmp_path / 'xdg'} "
    monkeypatch.setenv("XDG_DATA_HOME", spaced_xdg)
    assert default_root() == Path(spaced_xdg) / "anytask"

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert default_root() == tmp_path / "xdg" / "anytask"

    spaced_root = f"{tmp_path / 'explicit'} "
    monkeypatch.setenv("ANYTASK_ROOT", spaced_root)
    assert default_root() == Path(spaced_root)

    monkeypatch.setenv("ANYTASK_ROOT", "   ")
    from anytask import ValidationError

    with pytest.raises(ValidationError, match="ANYTASK_ROOT"):
        default_root()


def test_cli_watch_exits_zero_on_keyboard_interrupt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        main(
            [
                "create",
                "--root",
                str(tmp_path),
                "--overview",
                "Overview.",
                "--title",
                "Seed",
            ]
        )
        == 0
    )
    capsys.readouterr()

    from anytask import _watch

    original_poll = _watch.TaskWatcher.poll
    calls = 0

    def _poll_once(self: _watch.TaskWatcher) -> list[TaskEvent]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return original_poll(self)
        raise KeyboardInterrupt

    monkeypatch.setattr(_watch.TaskWatcher, "poll", _poll_once)
    rc = main(
        ["watch", "--root", str(tmp_path), "--emit-initial", "--interval", "0.01"]
    )
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["task_id"] == "t-1"


def test_cli_non_watch_propagates_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _InterruptStdin:
        def read(self) -> str:
            raise KeyboardInterrupt

    monkeypatch.setattr("sys.stdin", _InterruptStdin())
    with pytest.raises(KeyboardInterrupt):
        main(
            [
                "create",
                "--root",
                str(tmp_path),
                "--overview",
                "Overview.",
                "--title",
                "Abort",
                "--body",
                "-",
            ]
        )


def test_cli_invalid_utf8_stdin_returns_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BadUtf8Stdin:
        def read(self) -> str:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr("sys.stdin", _BadUtf8Stdin())
    rc = main(
        [
            "create",
            "--root",
            str(tmp_path),
            "--overview",
            "Overview.",
            "--title",
            "Bad",
            "--body",
            "-",
        ]
    )
    assert rc == 1
    assert "not valid UTF-8" in capsys.readouterr().err


@pytest.mark.parametrize("env_val", ["\t", "\n", "alpha\t", "alpha,\x0b,beta"])
def test_cli_env_project_rejects_control_chars(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_val: str,
) -> None:
    monkeypatch.setenv("ANYTASK_PROJECT", env_val)
    rc = main(
        [
            "create",
            "--root",
            str(tmp_path),
            "--overview",
            "Overview.",
            "--title",
            "Env bad",
        ]
    )
    assert rc == 1
    assert "control characters" in capsys.readouterr().err


def test_cli_watch_rejects_huge_interval_before_scanning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "t-1.md").write_text("corrupt", encoding="utf-8")
    rc = main(["watch", "--root", str(tmp_path), "--interval", "1e20"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "interval" in err
    assert "t-1.md" not in err


def test_cli_rejects_oversized_fields_without_modifying_store(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_root = tmp_path / "missing"
    rc = main(
        [
            "create",
            "--root",
            str(missing_root),
            "--overview",
            "Overview.",
            "--title",
            "t" * 73,
        ]
    )
    assert rc == 1
    assert "title exceeds 60 characters (got 73). Raise the abstraction level" in (
        capsys.readouterr().err
    )
    assert not missing_root.exists()

    assert (
        main(
            [
                "create",
                "--root",
                str(tmp_path),
                "--overview",
                "Overview.",
                "--title",
                "t" * 72,
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == "t-1"
    before = (tmp_path / "t-1.md").read_text(encoding="utf-8")

    rc = main(["update", "t-1", "--root", str(tmp_path), "--overview", "o" * 481])
    assert rc == 1
    assert "overview exceeds 400 characters (got 481). Raise the abstraction" in (
        capsys.readouterr().err
    )

    rc = main(["update", "t-1", "--root", str(tmp_path), "--status", "s" * 181])
    assert rc == 1
    assert "status exceeds 150 characters (got 181). Keep wording natural" in (
        capsys.readouterr().err
    )

    rc = main(
        [
            "update",
            "t-1",
            "--root",
            str(tmp_path),
            "--state",
            "blocked",
            "--ask",
            "a" * 181,
        ]
    )
    assert rc == 1
    assert "ask exceeds 150 characters (got 181). Keep wording natural" in (
        capsys.readouterr().err
    )

    monkeypatch.setattr("sys.stdin", io.StringIO("b" * 6_001))
    rc = main(["update", "t-1", "--root", str(tmp_path), "--body", "-"])
    assert rc == 1
    assert "body exceeds maximum length of 5000 characters (got 6001)" in (
        capsys.readouterr().err
    )

    assert (tmp_path / "t-1.md").read_text(encoding="utf-8") == before


def test_cli_create_requires_overview_and_update_replaces_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["create", "--root", str(tmp_path), "--title", "No overview"])
    assert exc_info.value.code == 2
    assert "--overview" in capsys.readouterr().err
    assert not tmp_path.joinpath("t-1.md").exists()

    assert (
        main(["create", "--root", str(tmp_path), "--title", "T", "--overview", " "])
        == 1
    )
    assert "overview must be non-empty" in capsys.readouterr().err

    assert (
        main(["create", "--root", str(tmp_path), "--title", "T", "--overview", "A."])
        == 0
    )
    capsys.readouterr()
    assert main(["update", "t-1", "--root", str(tmp_path), "--overview", "B."]) == 0
    capsys.readouterr()
    assert main(["show", "t-1", "--root", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["overview"] == "B."


def test_cli_show_legacy_task_omits_overview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "t-1.md").write_text(
        "---\nid: t-1\ntitle: Legacy\nstate: todo\n"
        "created_at: 2026-11-28T22:00:00Z\nupdated_at: 2026-11-28T22:00:00Z\n---\n",
        encoding="utf-8",
    )
    assert main(["show", "t-1", "--root", str(tmp_path)]) == 0
    assert "overview" not in capsys.readouterr().out
