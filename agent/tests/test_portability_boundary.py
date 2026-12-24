"""Enforces agent/CLAUDE.md's portability rule: only platform/windows.py may import
Windows-specific modules (pywinauto, win32*, bettercam/comtypes for DirectX Desktop
Duplication). Everything else — engine/, tools/, transport/, media/, security/ — must
stay OS-agnostic and talk only to PlatformController.

Static AST scan rather than a runtime import check: it also catches lazy imports done
inside function bodies (which is how windows.py itself imports bettercam/pywinauto, so
the scanner has to see through that too, not just module-level imports).
"""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_MODULES = {"bettercam", "pywinauto", "comtypes"}
_FORBIDDEN_PREFIXES = ("win32", "pywintypes", "pythoncom")

_SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "remote_agent"
_WINDOWS_PY = _SRC_ROOT / "platform" / "windows.py"


def _agent_source_files() -> list[Path]:
    return sorted(_SRC_ROOT.rglob("*.py"))


def _imported_top_level_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def _is_forbidden(name: str) -> bool:
    return name in _FORBIDDEN_MODULES or name.startswith(_FORBIDDEN_PREFIXES)


class TestPortabilityBoundary:
    def test_no_windows_specific_imports_outside_windows_py(self):
        violations: dict[str, set[str]] = {}
        for path in _agent_source_files():
            if path == _WINDOWS_PY:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            forbidden = {n for n in _imported_top_level_names(tree) if _is_forbidden(n)}
            if forbidden:
                violations[str(path.relative_to(_SRC_ROOT))] = forbidden

        assert not violations, (
            f"Windows-specific imports found outside platform/windows.py: {violations}"
        )

    def test_scan_is_not_vacuous(self):
        # Guard against the test above silently passing because windows.py stopped
        # referencing these modules (e.g. after a future refactor) rather than because
        # the boundary genuinely held.
        #
        # `comtypes` rather than `pywinauto` is the UI Automation witness now. Screen
        # understanding (`get_screen_elements`) drives UIA through comtypes directly
        # instead of pywinauto's wrappers, because the whole feature depends on a single
        # `IUIAutomationCacheRequest` bulk fetch — pywinauto's element objects read each
        # property as its own cross-process call, which measured ~3.1s per window against
        # ~0.12s cached. The boundary being tested is unchanged; only which Windows-only
        # module sits behind it has moved.
        tree = ast.parse(_WINDOWS_PY.read_text(encoding="utf-8"), filename=str(_WINDOWS_PY))
        found = {n for n in _imported_top_level_names(tree) if _is_forbidden(n)}
        assert "bettercam" in found
        assert "comtypes" in found
