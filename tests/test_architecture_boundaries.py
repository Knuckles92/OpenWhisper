"""Architectural boundary checks for package layering and runtime decoupling."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NON_UI_PACKAGES = ("services", "meeting", "transcriber")


def _iter_python_files(package: str) -> list[Path]:
    base = ROOT / package
    if not base.exists():
        return []
    return sorted(
        p for p in base.rglob("*.py") if "__pycache__" not in p.parts
    )


def _is_ui_qt_target(name: str) -> bool:
    return name == "ui_qt" or name.startswith("ui_qt.")


def _find_ui_qt_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    violations: list[str] = []
    rel = path.relative_to(ROOT).as_posix()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_ui_qt_target(alias.name):
                    violations.append(f"{rel}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if _is_ui_qt_target(mod):
                names = ", ".join(a.name for a in node.names)
                violations.append(f"{rel}:{node.lineno}: from {mod} import {names}")
        elif isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name in ("import_module", "__import__") and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    if _is_ui_qt_target(arg0.value):
                        violations.append(
                            f"{rel}:{node.lineno}: {func_name}({arg0.value!r})"
                        )
    return violations


def test_non_ui_packages_never_import_ui_qt():
    """Enforce one-way dependency direction: ui_qt -> services/meeting/transcriber."""
    violations: list[str] = []
    for package in NON_UI_PACKAGES:
        for path in _iter_python_files(package):
            violations.extend(_find_ui_qt_imports(path))
    assert violations == [], (
        "Non-UI packages must not import ui_qt:\n" + "\n".join(violations)
    )


def test_ui_controller_delegates_process_lifecycle_to_services_lifecycle():
    """UIController must stay a Qt adapter rather than owning low-level updater/process logic."""
    path = ROOT / "ui_qt" / "ui_controller.py"
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    forbidden_modules = {
        "services.update.app_update_apply",
        "services.update.app_update_macos",
        "services.update.update_contract",
        "services.lifecycle.code_identity",
        "services.storage.backup_startup",
    }
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "") in forbidden_modules:
            violations.append(f"ui_qt/ui_controller.py:{node.lineno}: from {node.module} import ...")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in forbidden_modules:
                    violations.append(f"ui_qt/ui_controller.py:{node.lineno}: import {alias.name}")
    assert violations == [], (
        "UIController should delegate update/process lifecycle to services.lifecycle:\n"
        + "\n".join(violations)
    )


def test_runtimes_depend_on_narrow_protocols_not_application_controller():
    """Runtimes must use narrow Protocol collaborators rather than importing ApplicationController."""
    runtime_dir = ROOT / "services" / "runtime"
    violations: list[str] = []
    for path in sorted(runtime_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        rel = path.relative_to(ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "") == "services.application_controller":
                violations.append(f"{rel}:{node.lineno}: from services.application_controller import ...")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "services.application_controller":
                        violations.append(f"{rel}:{node.lineno}: import services.application_controller")
    assert violations == [], (
        "Runtime modules should type collaborators via services.runtime.protocols:\n"
        + "\n".join(violations)
    )


def test_mypy_has_no_union_attr_suppression():
    """Runtime protocol narrowing removes the need to silence mypy union-attr."""
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'disable_error_code = ["union-attr"]' not in pyproject


def test_services_root_stays_domain_organized():
    """New service modules belong in a domain package, not loose in services/."""
    loose = sorted(
        p.name for p in (ROOT / "services").glob("*.py")
    )
    assert loose == ["__init__.py", "application_controller.py"]
