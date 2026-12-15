"""Deterministic AST checks enforcing CODING_STANDARDS.md ARCH-1 & DATA-1 invariants."""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_ROOT = REPO_ROOT / "app"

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


def _resolve_import_from(path: Path, node: ast.ImportFrom) -> str:
    """Resolve absolute or relative ImportFrom target to a dotted module path."""
    if node.level == 0:
        return node.module or ""
    parts = list(path.relative_to(REPO_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    base = parts[: max(0, len(parts) - node.level)]
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _iter_imported_targets(path: Path, tree: ast.AST) -> list[tuple[int, str, list[tuple[str, str]]]]:
    """Return (lineno, module_name, [(name, bound_name), ...]) for every Import/ImportFrom."""
    out: list[tuple[int, str, list[tuple[str, str]]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend((node.lineno, alias.name, [(alias.name, alias.asname or alias.name)]) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_import_from(path, node)
            names = [(alias.name, alias.asname or alias.name) for alias in node.names]
            out.append((node.lineno, resolved, names))
    return out


def _matches_prefix(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in prefixes)


def test_domain_layer_has_zero_io_or_outer_layer_imports() -> None:
    forbidden_app_prefixes = tuple(f"app.{pkg}" for pkg in _FORBIDDEN_DOMAIN_APP_SUBPACKAGES)
    violations: list[str] = []
    for path in sorted((APP_ROOT / "domain").rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for lineno, module, names in _iter_imported_targets(path, tree):
            if _matches_prefix(module, _FORBIDDEN_DOMAIN_IO_PREFIXES) or _matches_prefix(
                module, forbidden_app_prefixes
            ):
                violations.append(f"{rel}:{lineno} imports forbidden module '{module}'")
            elif module == "app":
                bad = [name for name, _ in names if name in _FORBIDDEN_DOMAIN_APP_SUBPACKAGES]
                if bad:
                    violations.append(f"{rel}:{lineno} imports forbidden app subpackages {bad}")
    assert violations == [], "ARCH-1 domain purity violations:\n" + "\n".join(violations)


def test_routers_do_not_import_repositories() -> None:
    violations: list[str] = []
    for router_dir in (APP_ROOT / "api", APP_ROOT / "web"):
        for path in sorted(router_dir.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for lineno, module, names in _iter_imported_targets(path, tree):
                if module == "app.repositories" or module.startswith("app.repositories."):
                    violations.append(f"{rel}:{lineno} imports '{module}'")
                elif module == "app" and any(name == "repositories" for name, _ in names):
                    violations.append(f"{rel}:{lineno} imports 'repositories' from 'app'")
    assert violations == [], "ARCH-1 router layer violations:\n" + "\n".join(violations)


def test_sqlalchemy_statements_confined_to_repositories() -> None:
    allowed_paths = {
        (APP_ROOT / "db" / "seed.py").resolve(),
    }
    repos_dir = (APP_ROOT / "repositories").resolve()
    violations: list[str] = []

    for path in sorted(APP_ROOT.rglob("*.py")):
        resolved = path.resolve()
        if resolved in allowed_paths or repos_dir in resolved.parents:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        sa_aliases: set[str] = set()
        for lineno, module, names in _iter_imported_targets(path, tree):
            if not _matches_prefix(module, ("sqlalchemy",)):
                continue
            bad = [name for name, _ in names if name in _SQLALCHEMY_DML_NAMES]
            if bad:
                violations.append(f"{rel}:{lineno} imports SQLAlchemy statements {bad}")
            for name, bound in names:
                if name == module or name == "sql":
                    sa_aliases.add(bound.split(".", 1)[0])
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


def _iter_assignment_targets(target: ast.expr) -> list[ast.expr]:
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[ast.expr] = []
        for elt in target.elts:
            out.extend(_iter_assignment_targets(elt))
        return out
    if isinstance(target, ast.Starred):
        return _iter_assignment_targets(target.value)
    return [target]


def test_credit_balance_not_mutated_via_attribute_assignment() -> None:
    violations: list[str] = []
    for root in (APP_ROOT, REPO_ROOT / "tests"):
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    targets = [t for raw in node.targets for t in _iter_assignment_targets(raw)]
                elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                    targets = _iter_assignment_targets(node.target)
                else:
                    targets = []
                violations.extend(
                    f"{rel}:{target.lineno} assigns directly to '.credit_balance'"
                    for target in targets
                    if isinstance(target, ast.Attribute) and target.attr == "credit_balance"
                )
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "setattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "credit_balance"
                ):
                    violations.append(f"{rel}:{node.lineno} mutates 'credit_balance' via setattr()")
    assert violations == [], (
        "DATA-1 credit ledger violations (mutate credit_balance only via credit_repo):\n" + "\n".join(violations)
    )
