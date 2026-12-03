from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from anytask import TaskStore
from anytask._cli import main
from anytask._mcp import serve_state_mcp

_SRC = Path(__file__).resolve().parents[1] / "src"


def _run_raw(root: Path, data: bytes) -> list[Any]:
    out = io.BytesIO()
    serve_state_mcp(root, stdin=io.BytesIO(data), stdout=out)
    raw = out.getvalue()
    assert raw == b"" or raw.endswith(b"\n")
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def _rpc(root: Path, *messages: Any) -> list[Any]:
    lines = [json.dumps(m).encode("utf-8") + b"\n" for m in messages]
    return _run_raw(root, b"".join(lines))


def _req(method: str, req_id: Any = 1, **extra: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, **extra}


def _call(root: Path, name: Any, arguments: Any = None) -> Any:
    params: dict[str, Any] = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    (reply,) = _rpc(root, _req("tools/call", params=params))
    return reply


def _tool_ok(root: Path, name: str, arguments: dict[str, Any]) -> Any:
    result = _call(root, name, arguments)["result"]
    assert result["isError"] is False
    return json.loads(result["content"][0]["text"])


def _tool_err(root: Path, name: str, arguments: dict[str, Any]) -> str:
    result = _call(root, name, arguments)["result"]
    assert result["isError"] is True
    return result["content"][0]["text"]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    store = TaskStore(tmp_path)
    store.create(title="First", overview="One.", status="starting")
    store.create(title="Second", overview="Two.", state="done", projects=["core"])
    return tmp_path


def test_initialize_negotiates_protocol_version(root: Path) -> None:
    replies = _rpc(
        root,
        _req("initialize", 1, params={"protocolVersion": "2024-11-05"}),
        _req("initialize", 2, params={"protocolVersion": "1999-01-01"}),
        _req("initialize", 3),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert [r["result"]["protocolVersion"] for r in replies] == [
        "2024-11-05",
        "2025-06-18",
        "2025-06-18",
    ]
    info = replies[0]["result"]
    assert info["capabilities"] == {"tools": {}}
    assert info["serverInfo"]["name"] == "anytask-state"
    assert isinstance(info["serverInfo"]["version"], str)


def test_ping_and_params_validation(root: Path) -> None:
    replies = _rpc(
        root,
        _req("ping", 1),
        _req("ping", 2, params=None),
        _req("tools/list", 3, params=[]),
        _req("tools/call", 4),
        _req("resources/list", 5),
    )
    assert replies[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert [r["error"]["code"] for r in replies[1:]] == [
        -32602,
        -32602,
        -32602,
        -32601,
    ]


def test_tools_list_exposes_only_scoped_tools(root: Path) -> None:
    (reply,) = _rpc(root, _req("tools/list"))
    tools = {t["name"]: t for t in reply["result"]["tools"]}
    assert sorted(tools) == ["list_tasks", "show_task", "update_task_state"]
    for tool in tools.values():
        assert tool["inputSchema"]["additionalProperties"] is False
    update = tools["update_task_state"]["inputSchema"]
    assert update["required"] == ["task_id"]
    assert sorted(update["properties"]) == [
        "ask",
        "clear_status",
        "expected_thread_key",
        "expected_updated_at",
        "state",
        "status",
        "task_id",
    ]


def test_list_and_show_tasks(root: Path) -> None:
    assert [t["id"] for t in _tool_ok(root, "list_tasks", {})] == ["t-1"]
    both = _tool_ok(root, "list_tasks", {"include_done": True})
    assert sorted(t["id"] for t in both) == ["t-1", "t-2"]
    assert [t["id"] for t in _tool_ok(root, "list_tasks", {"state": "done"})] == ["t-2"]
    core = _tool_ok(root, "list_tasks", {"include_done": True, "project": "core"})
    assert [t["id"] for t in core] == ["t-2"]
    assert _tool_ok(root, "list_tasks", {"thread_key": "x"}) == []
    shown = _tool_ok(root, "show_task", {"task_id": "t-1"})
    assert shown == TaskStore(root).get("t-1").to_dict()


def test_update_task_state_round_trip(root: Path) -> None:
    event = _tool_ok(
        root, "update_task_state", {"task_id": "t-1", "state": "blocked", "ask": "Go?"}
    )
    assert set(event) == {"task_id", "old", "new", "notify"}
    assert event["notify"] is True
    assert event["new"]["state"] == "blocked"
    assert event["new"]["ask"] == "Go?"
    event = _tool_ok(root, "update_task_state", {"task_id": "t-1", "state": "todo"})
    assert event["new"]["ask"] is None
    event = _tool_ok(
        root,
        "update_task_state",
        {"task_id": "t-1", "status": "x", "clear_status": False},
    )
    assert event["new"]["status"] == "x"
    event = _tool_ok(
        root, "update_task_state", {"task_id": "t-1", "clear_status": True}
    )
    assert event["new"]["status"] is None
    assert TaskStore(root).get("t-1").status is None


@pytest.mark.parametrize(
    ("name", "arguments", "fragment"),
    [
        ("update_task_state", {"task_id": "t-1", "title": "x"}, "title"),
        ("update_task_state", {"task_id": "t-1", "body": "x", "projects": []}, "body"),
        ("update_task_state", {"task_id": "t-1", "ask": None}, "ask"),
        ("update_task_state", {"task_id": "t-1", "clear_status": "true"}, "boolean"),
        ("update_task_state", {"task_id": "t-1", "clear_status": False}, "requires"),
        ("update_task_state", {"task_id": "t-1"}, "requires"),
        (
            "update_task_state",
            {"task_id": "t-1", "expected_updated_at": "2026-01-01T00:00:00Z"},
            "requires",
        ),
        (
            "update_task_state",
            {"task_id": "t-1", "state": "done", "expected_updated_at": 123},
            "string",
        ),
        (
            "update_task_state",
            {"task_id": "t-1", "state": "done", "expected_thread_key": None},
            "string",
        ),
        ("update_task_state", {"state": "done"}, "task_id"),
        (
            "update_task_state",
            {"task_id": "t-1", "status": "x", "clear_status": True},
            "clear_status",
        ),
        ("update_task_state", {"task_id": "t-1", "state": "blocked"}, "ask"),
        ("update_task_state", {"task_id": "t-1", "ask": "Go?"}, "ask"),
        ("update_task_state", {"task_id": "t-9", "state": "done"}, "not found"),
        ("list_tasks", {"include_done": 1}, "boolean"),
        ("list_tasks", {"state": None}, "state"),
        ("list_tasks", {"state": "nope"}, "invalid state"),
        ("show_task", {}, "task_id"),
        ("show_task", {"task_id": 1}, "string"),
        ("show_task", {"task_id": "t-9"}, "not found"),
    ],
)
def test_tool_errors_are_reported_in_results(
    root: Path, name: str, arguments: dict[str, Any], fragment: str
) -> None:
    before = TaskStore(root).get("t-1")
    assert fragment in _tool_err(root, name, arguments)
    assert TaskStore(root).get("t-1") == before


@pytest.mark.parametrize("name", ["create_task", "delete_task", "update_task", 7])
def test_unknown_tools_are_invalid_params(root: Path, name: Any) -> None:
    assert _call(root, name, {})["error"]["code"] == -32602


def _null_arguments(root: Path) -> Any:
    params = {"name": "show_task", "arguments": None}
    (reply,) = _rpc(root, _req("tools/call", params=params))
    return reply


def test_tools_call_envelope(root: Path) -> None:
    assert _null_arguments(root)["error"]["code"] == -32602
    assert _call(root, "show_task", ["t-1"])["error"]["code"] == -32602
    assert _call(root, "list_tasks")["result"]["isError"] is False


def test_framing_and_invalid_requests(root: Path) -> None:
    data = b"\n".join(
        [
            b"   ",
            b"{not json",
            b"[" * 20000 + b"]" * 20000,
            b'{"jsonrpc":"2.0","id":1,"method":"ping"}\xff',
            b"[]",
            b'{"id":2,"method":"ping"}',
            b'{"jsonrpc":"2.0","id":true,"method":"ping"}',
            b'{"jsonrpc":"2.0","id":"a","method":3}',
            b"5",
            b'{"jsonrpc":"2.0","method":"ping"}',
            b"",
        ]
    )
    replies = _run_raw(root, data)
    assert [(r["id"], r["error"]["code"]) for r in replies] == [
        (None, -32700),
        (None, -32700),
        (None, -32700),
        (None, -32600),
        (2, -32600),
        (None, -32600),
        ("a", -32600),
        (None, -32600),
    ]
    before = TaskStore(root).get("t-1")
    note_call = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {
            "name": "update_task_state",
            "arguments": {"task_id": "t-1", "state": "done"},
        },
    }
    assert _rpc(root, note_call) == []
    assert TaskStore(root).get("t-1") == before


def test_batches(root: Path) -> None:
    (batch,) = _rpc(
        root,
        [
            _req("ping", 1),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            7,
            _req("nope", "x"),
        ],
    )
    assert batch[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert batch[1]["error"]["code"] == -32600
    assert batch[2]["id"] == "x" and batch[2]["error"]["code"] == -32601
    note = {"jsonrpc": "2.0", "method": "ping"}
    assert _rpc(root, [note, note]) == []


def test_unicode_and_surrogate_output(root: Path) -> None:
    (reply,) = _run_raw(root, b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}\n')
    assert reply["id"] == "\ud800"
    event = _tool_ok(root, "update_task_state", {"task_id": "t-1", "status": "进行中"})
    assert event["new"]["status"] == "进行中"


def _cli_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(_SRC), env.get("PYTHONPATH")])
    )
    return env


@pytest.mark.parametrize("before", [True, False])
def test_cli_state_mcp_end_to_end(root: Path, before: bool) -> None:
    root_args = ["--root", str(root)]
    args = [*root_args, "state-mcp"] if before else ["state-mcp", *root_args]
    request = _req(
        "tools/call",
        params={
            "name": "update_task_state",
            "arguments": {"task_id": "t-1", "status": "进行中"},
        },
    )
    env = _cli_env()
    env["PYTHONIOENCODING"] = "ascii"
    proc = subprocess.run(
        [sys.executable, "-m", "anytask", *args],
        input=json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n",
        capture_output=True,
        env=env,
        timeout=30,
        check=True,
    )
    (reply,) = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines()]
    assert (
        json.loads(reply["result"]["content"][0]["text"])["new"]["status"] == "进行中"
    )


def test_cli_state_mcp_ctrl_c_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []

    def fake_serve(path: Path) -> None:
        seen.append(path)
        raise KeyboardInterrupt

    monkeypatch.setattr("anytask._cli.serve_state_mcp", fake_serve)
    assert main(["state-mcp", "--root", str(tmp_path)]) == 0
    assert seen == [tmp_path]


def test_mcp_update_task_state_cas_and_thread_scope(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    t1 = store.create(title="Scoped", overview="O.", thread_key="th-1")
    t2 = store.create(title="Unscoped", overview="O.")

    ev = _tool_ok(
        tmp_path,
        "update_task_state",
        {
            "task_id": t1.id,
            "status": "step 1",
            "expected_updated_at": t1.updated_at,
            "expected_thread_key": "th-1",
        },
    )
    assert ev["new"]["status"] == "step 1"
    fresh_ts = ev["new"]["updated_at"]

    err_ts = _tool_err(
        tmp_path,
        "update_task_state",
        {
            "task_id": t1.id,
            "status": "stale",
            "expected_updated_at": t1.updated_at,
        },
    )
    assert t1.updated_at in err_ts and fresh_ts in err_ts
    assert store.get(t1.id).status == "step 1"

    err_thread = _tool_err(
        tmp_path,
        "update_task_state",
        {
            "task_id": t1.id,
            "status": "wrong thread",
            "expected_thread_key": "th-2",
        },
    )
    assert "th-2" in err_thread and "th-1" in err_thread
    assert store.get(t1.id).status == "step 1"

    err_none = _tool_err(
        tmp_path,
        "update_task_state",
        {
            "task_id": t2.id,
            "status": "wrong thread",
            "expected_thread_key": "th-1",
        },
    )
    assert "th-1" in err_none and "None" in err_none
    assert store.get(t2.id).status is None
