from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

FAMILY = frozenset(
    {"anyagent", "anyhelper", "anytask", "anychat", "anymemory", "anyreview"}
)
ALLOWED_IMPORTS = frozenset({"anytask"})
ALLOWED_NAMES = frozenset({"anytask"})

FORBIDDEN_IMPORTS = FAMILY - ALLOWED_IMPORTS
FORBIDDEN_NAMES = (FAMILY - ALLOWED_NAMES) | frozenset({"T3CODE_THREAD_ID"})

SHIPPED_DIRS = ("src", "skills", "plugins", "hooks")
FILE_ALLOWED_NAMES: dict[str, frozenset[str]] = {
    "src/anytask/helper_plugin.py": frozenset({"anyhelper"}),
}

KNOWN_VIOLATIONS: dict[str, frozenset[str]] = {
    "skills/anytask/SKILL.md": frozenset({"name:T3CODE_THREAD_ID", "name:anychat"}),
}

SKIP_DIRS = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pyrefly",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "build",
        "dist",
    }
)

_CANONICAL_NAMES = {name.lower(): name for name in FORBIDDEN_NAMES}
_FORBIDDEN_NAME_RE = re.compile(
    r"\b(" + "|".join(re.escape(name) for name in sorted(FORBIDDEN_NAMES)) + r")\b",
    re.IGNORECASE,
)
_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _skipped(relative: Path) -> bool:
    return any(
        part in SKIP_DIRS or part.endswith(".egg-info") for part in relative.parts
    )


def _iter_shipped_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for dirname in SHIPPED_DIRS:
        base = root / dirname
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            if _skipped(path.relative_to(root)):
                continue
            files.append(path)
    return sorted(files)


def _string_arg(call: ast.Call, pos: int, kw_name: str) -> str | None:
    expr: ast.expr | None = None
    if len(call.args) > pos:
        expr = call.args[pos]
    else:
        for kw in call.keywords:
            if kw.arg == kw_name:
                expr = kw.value
                break
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    return None


def _forbidden_imports_in_python(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    nodes = list(ast.walk(tree))
    found: set[str] = set()

    importlib_names = {"importlib"}
    import_module_names = {"import_module"}
    builtins_names = {"builtins"}
    dunder_import_names = {"__import__"}

    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top in FORBIDDEN_IMPORTS:
                    found.add(f"import:{top}")
                if alias.name == "importlib":
                    importlib_names.add(alias.asname or "importlib")
                elif alias.name == "builtins":
                    builtins_names.add(alias.asname or "builtins")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".", 1)[0]
            if top in FORBIDDEN_IMPORTS:
                found.add(f"import:{top}")
            if node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_names.add(alias.asname or "import_module")
            elif node.module == "builtins":
                for alias in node.names:
                    if alias.name == "__import__":
                        dunder_import_names.add(alias.asname or "__import__")

    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_import_module = (
            isinstance(func, ast.Attribute)
            and func.attr == "import_module"
            and isinstance(func.value, ast.Name)
            and func.value.id in importlib_names
        ) or (isinstance(func, ast.Name) and func.id in import_module_names)
        is_dunder_import = (
            isinstance(func, ast.Attribute)
            and func.attr == "__import__"
            and isinstance(func.value, ast.Name)
            and func.value.id in builtins_names
        ) or (isinstance(func, ast.Name) and func.id in dunder_import_names)

        if not (is_import_module or is_dunder_import):
            continue

        target = _string_arg(node, 0, "name")
        if target and not target.startswith("."):
            top = target.split(".", 1)[0]
            if top in FORBIDDEN_IMPORTS:
                found.add(f"import:{top}")
        elif is_import_module and target and target.startswith("."):
            package = _string_arg(node, 1, "package")
            if package:
                top = package.split(".", 1)[0]
                if top in FORBIDDEN_IMPORTS:
                    found.add(f"import:{top}")

    return found


def _forbidden_pyproject_deps(root: Path) -> set[str]:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return set()
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, dict):
        return set()

    specs: list[str] = []
    deps = project.get("dependencies")
    if isinstance(deps, list):
        specs.extend(item for item in deps if isinstance(item, str))
    opt_deps = project.get("optional-dependencies")
    if isinstance(opt_deps, dict):
        for group in opt_deps.values():
            if isinstance(group, list):
                specs.extend(item for item in group if isinstance(item, str))

    found: set[str] = set()
    for spec in specs:
        match = _PEP508_NAME_RE.match(spec)
        if not match:
            continue
        pkg = re.sub(r"[-_.]+", "-", match.group(1)).lower()
        if pkg in FORBIDDEN_IMPORTS:
            found.add(f"dep:{pkg}")
    return found


def _forbidden_names_in_text(path: Path, rel_path: str) -> set[str]:
    raw = path.read_bytes()
    if b"\0" in raw[:8192]:
        return set()
    text = raw.decode("utf-8", errors="replace")
    allowed = FILE_ALLOWED_NAMES.get(rel_path, frozenset())
    found: set[str] = set()
    for match in _FORBIDDEN_NAME_RE.finditer(text):
        token = _CANONICAL_NAMES[match.group(1).lower()]
        if token not in allowed:
            found.add(f"name:{token}")
    return found


def collect_violations(root: Path) -> dict[str, frozenset[str]]:
    found: dict[str, set[str]] = {}

    deps = _forbidden_pyproject_deps(root)
    if deps:
        found.setdefault("pyproject.toml", set()).update(deps)

    for path in _iter_shipped_files(root):
        rel = path.relative_to(root).as_posix()
        hits = _forbidden_names_in_text(path, rel)
        if path.suffix == ".py" and rel.startswith("src/"):
            hits |= _forbidden_imports_in_python(path)
        if hits:
            found.setdefault(rel, set()).update(hits)

    return {rel: frozenset(hits) for rel, hits in sorted(found.items())}


def assert_layering(
    root: Path, known: Mapping[str, frozenset[str]] = KNOWN_VIOLATIONS
) -> None:
    actual = collect_violations(root)
    expected = {rel: frozenset(hits) for rel, hits in known.items()}
    if actual == expected:
        return

    unexpected: list[str] = []
    stale: list[str] = []
    for rel in sorted(actual.keys() | expected.keys()):
        act = actual.get(rel, frozenset())
        exp = expected.get(rel, frozenset())
        extra = sorted(act - exp)
        missing = sorted(exp - act)
        if extra:
            unexpected.append(f"  {rel}: {', '.join(extra)}")
        if missing:
            stale.append(f"  {rel}: {', '.join(missing)}")
        elif rel in expected and not exp:
            stale.append(f"  {rel}: (empty entry)")

    parts: list[str] = []
    if unexpected:
        parts.append("Unexpected layering violations:\n" + "\n".join(unexpected))
    if stale:
        parts.append(
            "Stale KNOWN_VIOLATIONS entries (remove them):\n" + "\n".join(stale)
        )
    raise AssertionError("\n".join(parts))


def test_repo_respects_layering_boundaries() -> None:
    assert_layering(REPO_ROOT, KNOWN_VIOLATIONS)


def test_rejects_static_and_dynamic_family_imports(tmp_path: Path) -> None:
    src = tmp_path / "src" / "anytask"
    src.mkdir(parents=True)

    (src / "static_imp.py").write_text(
        "import anychat\nfrom anyhelper.plugin import x\n", encoding="utf-8"
    )
    (src / "dyn_imp.py").write_text(
        "import importlib\n"
        'importlib.import_module("anyagent.cli")\n'
        '__import__("anymemory")\n',
        encoding="utf-8",
    )

    with pytest.raises(AssertionError) as exc_info:
        assert_layering(tmp_path, {})

    msg = str(exc_info.value)
    assert "src/anytask/static_imp.py" in msg
    assert "import:anychat" in msg
    assert "import:anyhelper" in msg
    assert "src/anytask/dyn_imp.py" in msg
    assert "import:anyagent" in msg
    assert "import:anymemory" in msg


def test_rejects_forbidden_pyproject_dependencies(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "anytask"\ndependencies = ["anyagent>=0.1"]\n'
        '[project.optional-dependencies]\nextra = ["anyreview[all]"]\n',
        encoding="utf-8",
    )

    with pytest.raises(AssertionError) as exc_info:
        assert_layering(tmp_path, {})

    msg = str(exc_info.value)
    assert "pyproject.toml" in msg
    assert "dep:anyagent" in msg
    assert "dep:anyreview" in msg


def test_rejects_forbidden_names_and_allows_helper_plugin_prose(tmp_path: Path) -> None:
    skill = tmp_path / "skills" / "anytask"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "Use anychat or T3CODE_THREAD_ID here.\n", encoding="utf-8"
    )

    src = tmp_path / "src" / "anytask"
    src.mkdir(parents=True)
    plugin = src / "helper_plugin.py"
    plugin.write_text('"""Protocol plugin for anyhelper."""\n', encoding="utf-8")

    with pytest.raises(AssertionError) as exc_info:
        assert_layering(tmp_path, {})

    msg = str(exc_info.value)
    assert "skills/anytask/SKILL.md" in msg
    assert "name:anychat" in msg
    assert "name:T3CODE_THREAD_ID" in msg
    assert "helper_plugin.py" not in msg

    plugin.write_text("import anyhelper\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="import:anyhelper"):
        assert_layering(tmp_path, {})


def test_rejects_stale_known_violations(tmp_path: Path) -> None:
    stale = {"skills/anytask/SKILL.md": frozenset({"name:anychat"})}
    with pytest.raises(AssertionError, match="Stale KNOWN_VIOLATIONS"):
        assert_layering(tmp_path, stale)
