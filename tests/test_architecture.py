"""Deterministic AST checks enforcing CODING_STANDARDS.md ARCH-1 layer boundaries."""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_ROOT = REPO_ROOT / "app"
TESTS_ROOT = REPO_ROOT / "tests"

_FORBIDDEN_DOMAIN_IO_PREFIXES = (
    "sqlalchemy",
    "httpx",
    "httpcore",
    "fastapi",
    "starlette",
    "redis",
    "taskiq",
    "aiosqlite",
    "asyncpg",
)
_FORBIDDEN_DOMAIN_APP_SUBPACKAGES = (
    "api",
    "web",
    "services",
    "repositories",
    "db",
    "worker",
    "container",
    "main",
)
_SQLALCHEMY_DML_NAMES = frozenset({"select", "update", "delete", "insert"})


def _iter_imported_targets(tree: ast.AST) -> list[tuple[int, str, list[str]]]:
    """Return (lineno, module_name, imported_names) for every Import/ImportFrom in tree."""
    out: list[tuple[int, str, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend((node.lineno, alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.append((node.lineno, node.module, [alias.name for alias in node.names]))
    return out


def _matches_prefix(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in prefixes)


def test_domain_layer_has_zero_io_or_outer_layer_imports() -> None:
    forbidden_app_prefixes = tuple(f"app.{pkg}" for pkg in _FORBIDDEN_DOMAIN_APP_SUBPACKAGES)
    violations: list[str] = []
    for path in sorted((APP_ROOT / "domain").rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for lineno, module, names in _iter_imported_targets(tree):
            if _matches_prefix(module, _FORBIDDEN_DOMAIN_IO_PREFIXES) or _matches_prefix(
                module, forbidden_app_prefixes
            ):
                violations.append(f"{rel}:{lineno} imports forbidden module '{module}'")
            elif module == "app":
                bad = [n for n in names if n in _FORBIDDEN_DOMAIN_APP_SUBPACKAGES]
                if bad:
                    violations.append(f"{rel}:{lineno} imports forbidden app subpackages {bad}")
    assert violations == [], "ARCH-1 domain purity violations:\n" + "\n".join(violations)


def test_routers_do_not_import_repositories() -> None:
    violations: list[str] = []
    for router_dir in (APP_ROOT / "api", APP_ROOT / "web"):
        for path in sorted(router_dir.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for lineno, module, names in _iter_imported_targets(tree):
                if module == "app.repositories" or module.startswith("app.repositories."):
                    violations.append(f"{rel}:{lineno} imports '{module}'")
                elif module == "app" and "repositories" in names:
                    violations.append(f"{rel}:{lineno} imports 'repositories' from 'app'")
    assert violations == [], "ARCH-1 router layer violations:\n" + "\n".join(violations)


def test_sqlalchemy_statements_confined_to_repositories() -> None:
    allowed_paths = {
        (APP_ROOT / "db" / "seed.py").resolve(),
    }
    repos_dir = (APP_ROOT / "repositories").resolve()
    violations: list[str] = []

    for root in (APP_ROOT, TESTS_ROOT):
        for path in sorted(root.rglob("*.py")):
            resolved = path.resolve()
            if resolved in allowed_paths or repos_dir in resolved.parents:
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            sa_aliases: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "sqlalchemy":
                            sa_aliases.add(alias.asname or alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module and (
                    node.module == "sqlalchemy" or node.module.startswith("sqlalchemy.")
                ):
                    bad = [a.name for a in node.names if a.name in _SQLALCHEMY_DML_NAMES]
                    if bad:
                        violations.append(f"{rel}:{node.lineno} imports SQLAlchemy statements {bad}")
            if sa_aliases:
                violations.extend(
                    f"{rel}:{node.lineno} accesses '{node.value.id}.{node.attr}'"
                    for node in ast.walk(tree)
                    if (
                        isinstance(node, ast.Attribute)
                        and isinstance(node.value, ast.Name)
                        and node.value.id in sa_aliases
                        and node.attr in _SQLALCHEMY_DML_NAMES
                    )
                )

    assert violations == [], "ARCH-1 SQLAlchemy statement confinement violations:\n" + "\n".join(violations)
