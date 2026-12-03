from __future__ import annotations

import importlib.metadata
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from anytask._store import TaskStore
from anytask._types import STATES, AnytaskError, TaskEvent, ValidationError

PROTOCOL_VERSIONS: tuple[str, ...] = ("2024-11-05", "2025-03-26", "2025-06-18")
SERVER_NAME = "anytask-state"

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602

_Json = dict[str, Any]
_Handler = Callable[[Path, _Json], Any]


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _server_version() -> str:
    try:
        return importlib.metadata.version("anytask")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def _string(description: str) -> _Json:
    return {"type": "string", "description": description}


def _state(description: str) -> _Json:
    return {"type": "string", "enum": list(STATES), "description": description}


def _schema(properties: _Json, *, required: tuple[str, ...] = ()) -> _Json:
    schema: _Json = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    schema["additionalProperties"] = False
    return schema


_TASK_ID = _string("Task ID (for example, t-1).")
_TYPE_NAMES: dict[type, str] = {bool: "boolean", str: "string"}


def _check_args(
    arguments: _Json, types: dict[str, type], *, required: tuple[str, ...] = ()
) -> None:
    unknown = sorted(set(arguments) - set(types))
    if unknown:
        raise ValidationError(f"unsupported argument(s): {', '.join(unknown)}")
    for key in required:
        if key not in arguments:
            raise ValidationError(f"missing required argument: {key}")
    for key, value in arguments.items():
        if not isinstance(value, types[key]):
            raise ValidationError(f"argument {key} must be a {_TYPE_NAMES[types[key]]}")


def _list_tasks(root: Path, arguments: _Json) -> Any:
    _check_args(
        arguments,
        {"include_done": bool, "state": str, "project": str, "thread_key": str},
    )
    tasks = TaskStore(root).list(**arguments)
    return [task.to_dict() for task in tasks]


def _show_task(root: Path, arguments: _Json) -> Any:
    _check_args(arguments, {"task_id": str}, required=("task_id",))
    return TaskStore(root).get(arguments["task_id"]).to_dict()


def _update_task_state(root: Path, arguments: _Json) -> Any:
    _check_args(
        arguments,
        {
            "task_id": str,
            "state": str,
            "status": str,
            "clear_status": bool,
            "ask": str,
            "expected_updated_at": str,
            "expected_thread_key": str,
        },
        required=("task_id",),
    )
    kwargs: _Json = {
        k: arguments[k] for k in ("state", "status", "ask") if k in arguments
    }
    if arguments.get("clear_status", False):
        if "status" in arguments:
            raise ValidationError("clear_status cannot be combined with status")
        kwargs["status"] = None
    if not kwargs:
        raise ValidationError(
            "update_task_state requires state, status, clear_status, or ask"
        )
    events: list[TaskEvent] = []
    TaskStore(root, on_event=events.append).update(
        arguments["task_id"],
        expected_updated_at=arguments.get("expected_updated_at"),
        expected_thread_key=arguments.get("expected_thread_key"),
        **kwargs,
    )
    return events[-1].to_dict()


_TOOLS: dict[str, tuple[str, _Json, _Handler]] = {
    "list_tasks": (
        "List tasks with optional filters (hides done tasks by default).",
        _schema(
            {
                "include_done": {
                    "type": "boolean",
                    "description": "Include done tasks.",
                },
                "state": _state("Filter by task state."),
                "project": _string("Filter by project label."),
                "thread_key": _string("Filter by thread key."),
            }
        ),
        _list_tasks,
    ),
    "show_task": (
        "Show one task by ID.",
        _schema({"task_id": _TASK_ID}, required=("task_id",)),
        _show_task,
    ),
    "update_task_state": (
        "Update only state, status (or clear_status), and ask on an existing task.",
        _schema(
            {
                "task_id": _TASK_ID,
                "state": _state("New task state."),
                "status": _string("Replacement one-line status."),
                "clear_status": {
                    "type": "boolean",
                    "description": "Clear status when true.",
                },
                "ask": _string("One-line ask (required when entering blocked)."),
                "expected_updated_at": _string(
                    "Require the task's current updated_at to match before updating."
                ),
                "expected_thread_key": _string(
                    "Require the task's current thread_key to match before updating."
                ),
            },
            required=("task_id",),
        ),
        _update_task_state,
    ),
}


def _tool_result(text: str, *, is_error: bool) -> _Json:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _call_tool(root: Path, params: _Json) -> _Json:
    name = params.get("name")
    if not isinstance(name, str) or name not in _TOOLS:
        raise _RpcError(_INVALID_PARAMS, f"unknown tool: {name!r}")
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict):
        raise _RpcError(_INVALID_PARAMS, "arguments must be an object")
    try:
        payload = _TOOLS[name][2](root, arguments)
    except (AnytaskError, OSError) as exc:
        return _tool_result(str(exc), is_error=True)
    return _tool_result(json.dumps(payload, ensure_ascii=False), is_error=False)


def _dispatch(root: Path, method: str, message: _Json) -> _Json:
    if method not in ("initialize", "ping", "tools/list", "tools/call"):
        raise _RpcError(_METHOD_NOT_FOUND, "Method not found")
    if method == "tools/call":
        params = message.get("params")
    else:
        params = message.get("params", {})
    if not isinstance(params, dict):
        raise _RpcError(_INVALID_PARAMS, "params must be an object")
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": _server_version()},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        tools = [
            {"name": name, "description": desc, "inputSchema": schema}
            for name, (desc, schema, _) in _TOOLS.items()
        ]
        return {"tools": tools}
    return _call_tool(root, params)


def _valid_id(value: Any) -> bool:
    return value is None or (
        isinstance(value, str | int) and not isinstance(value, bool)
    )


def _error(req_id: Any, code: int, message: str) -> _Json:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _handle(root: Path, message: Any) -> _Json | None:
    if not isinstance(message, dict):
        return _error(None, _INVALID_REQUEST, "Invalid Request")
    has_id = "id" in message
    req_id = message["id"] if has_id and _valid_id(message["id"]) else None
    method = message.get("method")
    if (
        message.get("jsonrpc") != "2.0"
        or not isinstance(method, str)
        or (has_id and not _valid_id(message["id"]))
    ):
        return _error(req_id, _INVALID_REQUEST, "Invalid Request")
    if not has_id:
        return None
    try:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": _dispatch(root, method, message),
        }
    except _RpcError as exc:
        return _error(req_id, exc.code, str(exc))


def _handle_line(root: Path, line: bytes) -> Any:
    try:
        payload = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _error(None, _PARSE_ERROR, "Parse error")
    if not isinstance(payload, list):
        return _handle(root, payload)
    if not payload:
        return _error(None, _INVALID_REQUEST, "Invalid Request")
    replies = [reply for item in payload if (reply := _handle(root, item)) is not None]
    return replies or None


def _encode(reply: Any) -> bytes:
    try:
        return json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n"
    except UnicodeEncodeError:
        return json.dumps(reply).encode("ascii") + b"\n"


def serve_state_mcp(
    root: Path, *, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None
) -> None:
    reader = sys.stdin.buffer if stdin is None else stdin
    writer = sys.stdout.buffer if stdout is None else stdout
    while line := reader.readline():
        if not line.strip():
            continue
        reply = _handle_line(root, line)
        if reply is not None:
            writer.write(_encode(reply))
            writer.flush()
