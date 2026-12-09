"""AST-based architectural boundary and scope-exclusion guard tests."""
from __future__ import annotations

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = PROJECT_ROOT / "src"
PACKAGE_ROOT = SRC_ROOT / "git_py_cli"

FORBIDDEN_QT_PACKAGES = frozenset({"PySide6", "PyQt5", "PyQt6"})
FORBIDDEN_UI_PACKAGES = frozenset({"textual", "rich"})
EXCLUDED_MODULES = frozenset(
    {
        "ai_client.py",
        "ai_config.py",
        "ai_conflicts.py",
        "staged_diff.py",
        "conflict_resolution.py",
        "diff_parser.py",
        "file_diff.py",
        "file_edit.py",
        "file_history.py",
        "blame.py",
    },
)


def _iter_python_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*.py") if p.is_file())


def _resolve_relative_base(py_file: Path, level: int, src_root: Path) -> list[str]:
    """Return package parts for a relative import of *level* inside *py_file*."""
    rel = py_file.relative_to(src_root)
    package_parts = list(rel.parent.parts)
    # level == 1 means current package; each additional dot ascends one level.
    ascend = level - 1
    if ascend > len(package_parts):
        return []
    return package_parts[: len(package_parts) - ascend]


def _collect_imported_modules(py_file: Path, src_root: Path = SRC_ROOT) -> list[tuple[int, str]]:
    """Parse *py_file* with ``ast`` and return ``(lineno, full_module_name)`` entries."""
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))
    imports: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base_parts = _resolve_relative_base(py_file, node.level, src_root)
                module_parts = node.module.split(".") if node.module else []
                prefix_parts = base_parts + module_parts
                if prefix_parts:
                    imports.append((node.lineno, ".".join(prefix_parts)))
                for alias in node.names:
                    if alias.name != "*":
                        imports.append((node.lineno, ".".join(prefix_parts + [alias.name])))
            else:
                module = node.module or ""
                if module:
                    imports.append((node.lineno, module))
                for alias in node.names:
                    if alias.name != "*":
                        full = f"{module}.{alias.name}" if module else alias.name
                        imports.append((node.lineno, full))
    return imports


def _top_level_package(module_name: str) -> str:
    return module_name.split(".", 1)[0]


def _git_py_cli_subpackage(module_name: str) -> str | None:
    parts = module_name.split(".")
    if len(parts) >= 2 and parts[0] == "git_py_cli":
        return parts[1]
    return None


def test_no_qt_imports_anywhere_in_package() -> None:
    violations: list[str] = []
    for py_file in _iter_python_files(PACKAGE_ROOT):
        for lineno, module_name in _collect_imported_modules(py_file):
            if _top_level_package(module_name) in FORBIDDEN_QT_PACKAGES:
                rel = py_file.relative_to(PROJECT_ROOT)
                violations.append(f"{rel}:{lineno}: forbidden Qt import '{module_name}'")
    assert not violations, "\n".join(violations)


def test_lower_layers_never_import_textual_or_rich() -> None:
    violations: list[str] = []
    for layer in ("core", "utils", "viewmodels"):
        for py_file in _iter_python_files(PACKAGE_ROOT / layer):
            for lineno, module_name in _collect_imported_modules(py_file):
                if _top_level_package(module_name) in FORBIDDEN_UI_PACKAGES:
                    rel = py_file.relative_to(PROJECT_ROOT)
                    violations.append(
                        f"{rel}:{lineno}: layer '{layer}' must not import '{module_name}'",
                    )
    assert not violations, "\n".join(violations)


def test_core_never_imports_viewmodels_or_tui() -> None:
    violations: list[str] = []
    forbidden_subpackages = frozenset({"viewmodels", "tui"})
    for py_file in _iter_python_files(PACKAGE_ROOT / "core"):
        for lineno, module_name in _collect_imported_modules(py_file):
            if _git_py_cli_subpackage(module_name) in forbidden_subpackages:
                rel = py_file.relative_to(PROJECT_ROOT)
                violations.append(f"{rel}:{lineno}: core must not import '{module_name}'")
    assert not violations, "\n".join(violations)


def test_utils_and_viewmodels_never_import_tui() -> None:
    violations: list[str] = []
    for layer in ("utils", "viewmodels"):
        for py_file in _iter_python_files(PACKAGE_ROOT / layer):
            for lineno, module_name in _collect_imported_modules(py_file):
                if _git_py_cli_subpackage(module_name) == "tui":
                    rel = py_file.relative_to(PROJECT_ROOT)
                    violations.append(
                        f"{rel}:{lineno}: layer '{layer}' must not import '{module_name}'",
                    )
    assert not violations, "\n".join(violations)


def test_excluded_modules_do_not_exist() -> None:
    present = [
        str(py_file.relative_to(PROJECT_ROOT))
        for py_file in _iter_python_files(PACKAGE_ROOT)
        if py_file.name in EXCLUDED_MODULES
    ]
    assert not present, f"Excluded modules found in repository: {present}"


def test_pyproject_has_no_qt_dependency() -> None:
    pyproject_text = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for pkg in FORBIDDEN_QT_PACKAGES:
        assert pkg.lower() not in pyproject_text.lower(), f"Forbidden dependency {pkg} in pyproject"


def test_ast_import_collector_detects_absolute_and_relative_imports(tmp_path: Path) -> None:
    fake_src = tmp_path / "src"
    sample = fake_src / "git_py_cli" / "core" / "sample.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "\n".join(
            [
                "import PySide6.QtCore",
                "from textual.app import App",
                "from git_py_cli import tui",
                "from ..viewmodels.main_viewmodel import MainViewModel",
            ],
        ),
        encoding="utf-8",
    )

    modules = {name for _, name in _collect_imported_modules(sample, src_root=fake_src)}
    assert "PySide6.QtCore" in modules
    assert "textual.app" in modules
    assert "git_py_cli.tui" in modules
    assert "git_py_cli.viewmodels.main_viewmodel" in modules
