from __future__ import annotations

import errno
import os
import secrets
import stat
import sys
from pathlib import Path

from anytask._types import ValidationError, _has_surrogate

LOCAL_START = "<!-- anytask:local-start -->"
LOCAL_END = "<!-- anytask:local-end -->"
_MAX_TMP_ATTEMPTS = 128


def default_template_path() -> Path:
    path = Path(__file__).resolve().parents[2] / "skills" / "anytask" / "SKILL.md"
    if not path.is_file():
        raise ValidationError(
            f"default skill template not found: {path}; pass --template"
        )
    return path


def read_text_arg(raw: str, what: str) -> str:
    try:
        if raw == "-":
            return sys.stdin.read()
        return Path(raw).read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"{what} is not valid UTF-8") from exc
    except OSError as exc:
        raise ValidationError(f"cannot read {what}: {exc}") from exc


def render_skill(template: str, local: str) -> str:
    if "\x00" in local or _has_surrogate(local):
        raise ValidationError("local text must not contain NUL or lone surrogates")
    cleaned = local.strip()
    if not cleaned:
        raise ValidationError("local text must be non-empty")
    for marker in (LOCAL_START, LOCAL_END):
        count = template.count(marker)
        if count != 1:
            raise ValidationError(
                f"template must contain {marker} exactly once (found {count})"
            )
    start = template.index(LOCAL_START)
    end = template.index(LOCAL_END)
    if end < start:
        raise ValidationError(f"{LOCAL_END} must come after {LOCAL_START}")
    head_end = template.find("\n", start)
    if head_end == -1 or head_end > end:
        raise ValidationError("local markers must be on separate lines")
    tail_start = template.rfind("\n", 0, end) + 1
    return template[: head_end + 1] + cleaned + "\n" + template[tail_start:]


def write_atomic(path: Path, text: str) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        old_st: os.stat_result | None = os.lstat(path)
    except FileNotFoundError:
        old_st = None
    if old_st is not None and not stat.S_ISREG(old_st.st_mode):
        raise ValidationError(f"output must be a regular file, not a symlink: {path}")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    for _ in range(_MAX_TMP_ATTEMPTS):
        tmp = parent / f".{path.name}.anytask-tmp-{secrets.token_hex(8)}"
        try:
            fd = os.open(tmp, flags, 0o666)
            break
        except FileExistsError:
            continue
    else:
        raise OSError(errno.EEXIST, "failed to allocate temporary output file")
    try:
        with os.fdopen(fd, "wb") as handle:
            if old_st is not None:
                os.fchmod(handle.fileno(), stat.S_IMODE(old_st.st_mode))
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        # os.replace swaps the directory entry and never writes through a symlink.
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def run_render_skill(
    *,
    local: str | None,
    local_file: str | None,
    template: str | None,
    output: str | None,
) -> None:
    if local is None:
        assert local_file is not None
        local = read_text_arg(local_file, "local file")
    template_path = default_template_path() if template is None else Path(template)
    rendered = render_skill(read_text_arg(str(template_path), "template"), local)
    if output is None:
        sys.stdout.write(rendered)
    else:
        write_atomic(Path(output), rendered)
