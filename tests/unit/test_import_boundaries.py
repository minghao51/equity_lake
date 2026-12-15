"""Import boundary tests.

Ensure core modules don't depend on CLI, dashboard, or provider-specific code,
and that every top-level package/module obeys its declared dependency direction.
"""

import ast
import importlib
import pkgutil
import sys
from pathlib import Path

import pytest


def _walk_submodules(package_name: str) -> list[str]:
    """Return all sub-module names under a package."""
    try:
        pkg = importlib.import_module(package_name)
    except ImportError:
        return []
    mods = [package_name]
    if not hasattr(pkg, "__path__"):
        return mods
    for _importer, modname, _ispkg in pkgutil.walk_packages(pkg.__path__, prefix=f"{package_name}."):
        mods.append(modname)
    return mods


def _can_import_without(module_name: str, forbidden: set[str]) -> tuple[bool, str]:
    """Try importing a module after removing forbidden modules from sys.modules."""
    saved = {}
    for key in list(sys.modules):
        for f in forbidden:
            if key == f or key.startswith(f + "."):
                saved[key] = sys.modules.pop(key)
    try:
        importlib.import_module(module_name)
        return True, ""
    except ImportError as exc:
        return False, str(exc)
    finally:
        sys.modules.update(saved)


CORE_MODULES = _walk_submodules("equity_lake.core")

FORBIDDEN_PREFIXES = {
    "equity_lake.cli",
    "equity_lake.dashboard",
    "equity_lake.sources",
}


@pytest.mark.parametrize("module_name", CORE_MODULES, ids=CORE_MODULES)
def test_core_has_no_cli_or_provider_deps(module_name: str) -> None:
    ok, err = _can_import_without(module_name, FORBIDDEN_PREFIXES)
    assert ok, f"{module_name} should not depend on CLI/dashboard/sources: {err}"


def test_domain_tree_does_not_exist() -> None:
    from pathlib import Path

    import equity_lake

    pkg_path = getattr(equity_lake, "__path__", [])
    for p in pkg_path if isinstance(pkg_path, list) else [pkg_path]:
        assert not (Path(p) / "domain").exists(), "domain/ tree should have been removed"


@pytest.mark.parametrize(
    "module_name",
    [
        "equity_lake.run_pipeline",
        "equity_lake.feature_jobs",
        "equity_lake.ml_jobs",
        "equity_lake.cli.backtest",
    ],
)
def test_legacy_module_shims_are_absent(module_name: str) -> None:
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module_name)


# =============================================================================
# Static (AST-based) layer boundary enforcement
#
# The runtime ``_can_import_without`` helper above cannot actually block an
# import whose target exists on disk (Python re-imports it after eviction from
# sys.modules). These tests parse each module's AST and assert that no source
# file in a given layer imports a forbidden top-level package. This is the only
# technique that deterministically catches boundary violations.
# =============================================================================


def _package_parts(file_path: str) -> tuple[str, ...]:
    """Return the importable package containing ``file_path``.

    An ``__init__.py`` file *is* its containing package (``core/__init__.py``
    belongs to ``equity_lake.core``), while a regular module's filename is not
    part of its own ``__package__``. Anchor on the last ``equity_lake`` path
    component: a checkout directory can share the package name, and trimming at
    the first one would leave ``src`` in front of the resolved module path.
    """
    path = Path(file_path)
    parts = path.parent.parts if path.name == "__init__.py" else path.with_suffix("").parts[:-1]
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] == "equity_lake":
            return parts[index:]
    return parts


def _imported_top_packages(source: str, file_path: str) -> set[str]:
    """Return equity_lake second-level packages referenced by ``source``.

    Covers absolute imports, relative imports resolved against ``file_path``,
    and literal-string ``importlib.import_module`` / ``__import__`` calls.
    Runtime-computed module names cannot be resolved statically.
    """
    try:
        tree = ast.parse(source, filename=file_path)
    except SyntaxError:
        return set()

    package_parts = _package_parts(file_path)

    packages: set[str] = set()

    def add(module: str | None) -> None:
        if module:
            parts = module.split(".")
            if len(parts) >= 2 and parts[0] == "equity_lake" and parts[1]:
                packages.add(parts[1])

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # level=1 is the containing package itself; each extra dot
                # climbs one further package level.
                base = package_parts[: max(0, len(package_parts) - node.level + 1)]
                if node.module:
                    base = (*base, *node.module.split("."))
                add(".".join(base))
            else:
                add(node.module)
        elif isinstance(node, ast.Call):
            func = node.func
            is_dynamic = (isinstance(func, ast.Attribute) and func.attr in {"import_module", "__import__"}) or (
                isinstance(func, ast.Name) and func.id == "__import__"
            )
            if is_dynamic and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                add(node.args[0].value)
    return packages


# All top-level importable names under src/equity_lake (18 packages, the
# namespace `config` package, and the root `pipeline` module). Keep this list
# explicit: the coverage test below fails when a new package is not classified.
TOP_LEVEL_LAYERS = frozenset(
    {
        "api",
        "backtesting",
        "catalog",
        "cli",
        "config",
        "core",
        "dashboard",
        "devtools",
        "features",
        "findings",
        "ingestion",
        "ml",
        "monitoring",
        "pipeline",
        "portfolio",
        "sentiment",
        "signals",
        "sources",
        "storage",
        "validation",
    }
)

# Layer -> forbidden top-level packages (upward / cross-cutting edges).
# ADR-0002: core is the stable base. ADR-0005/0012: cli and dashboard are
# composition surfaces; inner layers never import them. ADR-0010: no source
# imports in core. ADR-0013: ml never imports signals (signals -> ml is legal).
LAYER_BOUNDARIES: dict[str, set[str]] = {
    "api": {"cli", "dashboard", "pipeline", "sources"},
    "backtesting": {"cli", "dashboard", "pipeline", "sources", "api"},
    "catalog": {"cli", "dashboard", "pipeline", "sources", "api"},
    # The CLI is the outer composition root: it may import every inner layer.
    "cli": set(),
    "config": {"cli", "dashboard", "pipeline", "sources", "api"},
    "core": set(TOP_LEVEL_LAYERS - {"core"}),
    "dashboard": {"cli", "pipeline", "sources", "api"},
    "devtools": {"cli", "dashboard", "pipeline", "sources", "api"},
    "features": {"cli", "dashboard", "pipeline", "sources", "api", "backtesting"},
    "findings": {"cli", "dashboard", "pipeline", "sources", "api"},
    "ingestion": {"cli", "dashboard", "pipeline", "api"},
    "ml": {"cli", "dashboard", "pipeline", "sources", "api", "signals"},
    "monitoring": {"cli", "dashboard", "pipeline", "sources", "api"},
    "pipeline": {"cli", "dashboard", "sources"},
    "portfolio": {"cli", "dashboard", "sources", "ml", "signals", "pipeline", "api"},
    "sentiment": {"cli", "dashboard", "pipeline", "sources", "api"},
    "signals": {"cli", "dashboard", "pipeline", "sources", "api"},
    # Fetchers are leaves: they reach core/config/sentiment and the legacy
    # ingestion.parallel runner (whitelisted below), never storage or policies.
    "sources": {
        "api",
        "backtesting",
        "catalog",
        "cli",
        "dashboard",
        "devtools",
        "features",
        "findings",
        "ingestion",
        "ml",
        "monitoring",
        "pipeline",
        "portfolio",
        "signals",
        "storage",
        "validation",
    },
    "storage": {"cli", "dashboard", "pipeline", "sources", "api"},
    "validation": {"cli", "dashboard", "pipeline", "sources", "api"},
}

# Existing edges that the direction rules above would otherwise reject. Each
# entry is (layer, source path, forbidden package) -> reason; the second test
# below fails if an entry becomes stale.
IMPORT_EXCEPTIONS: dict[tuple[str, str, str], str] = {
    ("devtools", "devtools/inventory_h00_bundles.py", "dashboard"): "H00 bundle inventory inspects the publisher's dashboard artifact.",
    ("devtools", "devtools/verify_h00_release.py", "dashboard"): "H00 release verifier reads the dashboard publisher's artifact constants.",
    ("features", "features/engineering.py", "backtesting"): (
        "point_in_time_adjustment_boundaries lives in backtesting/data_loader today; "
        "the import is lazy inside the ADR-0032 computation and shares the adjustment contract."
    ),
    ("sources", "sources/news.py", "ingestion"): "Fetcher reuses the rate-limited parallel runner still housed in ingestion/parallel.py.",
    ("sources", "sources/sentiment.py", "ingestion"): "Fetcher reuses the rate-limited parallel runner still housed in ingestion/parallel.py.",
}


def _layer_paths(pkg_root: Path, layer: str) -> list[Path]:
    """Source files owned by a top-level package or root module."""
    module = pkg_root / f"{layer}.py"
    if module.is_file():
        return [module]
    directory = pkg_root / layer
    return sorted(directory.rglob("*.py")) if directory.is_dir() else []


def test_boundary_coverage_includes_every_top_level_package() -> None:
    import equity_lake

    pkg_root = Path(equity_lake.__file__).parent
    discovered = {path.name for path in pkg_root.iterdir() if path.is_dir() and not path.name.startswith("_")}
    discovered |= {path.stem for path in pkg_root.glob("*.py") if not path.name.startswith("_")}
    assert discovered == TOP_LEVEL_LAYERS
    assert set(LAYER_BOUNDARIES) == TOP_LEVEL_LAYERS


def test_boundary_coverage_resolves_relative_and_dynamic_imports() -> None:
    source = """
from ..core.instruments import IDENTITY_COLUMNS
from ..ingestion.types import SourceStatus
from . import local_helper
import importlib
importlib.import_module("equity_lake.cli.commands.ingest")
__import__("equity_lake.dashboard.exporter")
"""
    # The intra-package `from . import ...` resolves to features itself; self-edges
    # are harmless because no layer forbids itself.
    assert _imported_top_packages(source, "src/equity_lake/features/probe.py") == {
        "features",
        "core",
        "ingestion",
        "cli",
        "dashboard",
    }


@pytest.mark.parametrize(
    ("file_path", "source", "expected"),
    [
        (
            "src/equity_lake/core/__init__.py",
            "from ..dashboard import export\nfrom ..cli import app\nfrom . import sibling\n",
            {"core", "dashboard", "cli"},
        ),
        (
            "src/equity_lake/signals/generators/__init__.py",
            "from ...dashboard import export\nfrom ...core import settings\nfrom ..backtest import run\n",
            {"signals", "dashboard", "core"},
        ),
        ("src/equity_lake/__init__.py", "from .core import settings\nfrom .dashboard import export\n", {"core", "dashboard"}),
    ],
)
def test_boundary_resolves_relative_imports_in_package_initializers(file_path: str, source: str, expected: set[str]) -> None:
    assert _imported_top_packages(source, file_path) == expected


def test_boundary_resolves_initializer_imports_from_absolute_checkout_paths() -> None:
    import equity_lake

    pkg_root = Path(equity_lake.__file__).parent
    # The checkout directory is also named ``equity_lake``: the resolver must
    # anchor on the package directory under ``src``, not the checkout root.
    cases = [
        ("core/__init__.py", "from ..dashboard import export\n", {"dashboard"}),
        ("cli/commands/__init__.py", "from ...dashboard import export\n", {"dashboard"}),
        ("__init__.py", "from .dashboard import export\n", {"dashboard"}),
    ]
    for rel_path, source, expected in cases:
        py_file = pkg_root / rel_path
        assert py_file.is_file(), f"missing initializer: {rel_path}"
        assert _imported_top_packages(source, str(py_file)) == expected, rel_path


def test_boundary_coverage_exceptions_are_documented_and_live() -> None:
    import equity_lake

    pkg_root = Path(equity_lake.__file__).parent
    for (layer, rel_path, package), reason in IMPORT_EXCEPTIONS.items():
        assert reason.strip(), f"{rel_path}: exception needs a reason"
        assert package in LAYER_BOUNDARIES[layer], f"{rel_path}: {package} is not forbidden for {layer}"
        py_file = pkg_root / rel_path
        assert py_file.is_file(), f"missing exception source file: {rel_path}"
        assert package in _imported_top_packages(py_file.read_text(), str(py_file)), f"stale exception: {rel_path} -> {package}"


@pytest.mark.parametrize("layer,forbidden", sorted(LAYER_BOUNDARIES.items()))
def test_layer_does_not_import_forbidden_packages(layer: str, forbidden: set[str]) -> None:
    import equity_lake

    pkg_root = Path(equity_lake.__file__).parent
    files = _layer_paths(pkg_root, layer)
    assert files, f"no source files found for {layer}"

    violations: list[str] = []
    for py_file in files:
        imported = _imported_top_packages(py_file.read_text(), str(py_file))
        rel = py_file.relative_to(pkg_root).as_posix()
        bad = {package for package in imported & forbidden if (layer, rel, package) not in IMPORT_EXCEPTIONS}
        if bad:
            violations.append(f"{rel}: imports {sorted(bad)}")

    assert not violations, f"{layer} must not import forbidden packages:\n" + "\n".join(violations)
