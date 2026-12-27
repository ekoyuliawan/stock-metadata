"""Fixed verification commands with short output. Run from anywhere with the project's Python.

    python scripts/check.py                      lint, types, JS tests, then the full pytest suite
    python scripts/check.py fast                 the same without pytest
    python scripts/check.py test [pytest args]   selected pytest tests
    python scripts/check.py repeat N [args]      run the same pytest selection N times to expose flakiness
    python scripts/check.py postgres [args]      temporary PostgreSQL 18: migration round trip, then pytest args
    python scripts/check.py redis [args]         temporary Redis 8, then pytest args
    python scripts/check.py server               start the Production Mode stack and process one Batch in it

Add --full before the command to see untrimmed output.
"""

import argparse
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from server_check.steps import check_server

ROOT = Path(__file__).resolve().parents[1]
CODE_PATHS = ["app", "tests", "alembic", "scripts"]
TYPED_PATHS = ["app", "tests", "scripts"]
TAIL_LINES = 80
POSTGRES_IMAGE = "postgres:18-alpine"
POSTGRES_PASSWORD = "throwaway"
REDIS_IMAGE = "redis:8-alpine"  # the version in docker-compose.prod.yml


def python_module(*args: str) -> list[str]:
    return [sys.executable, "-m", *args]


def pytest_command(args: Sequence[str]) -> list[str]:
    return python_module("pytest", "-q", "--tb=short", *args)


def run(name: str, command: Sequence[str], *, full: bool, env: dict[str, str] | None = None) -> bool:
    """Run one step: a single line when it passes, the end of its output when it fails."""
    started = time.monotonic()
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    lines = result.stdout.rstrip().splitlines()
    passed = result.returncode == 0
    if full:
        print(result.stdout.rstrip())
    elif not passed:
        if len(lines) > TAIL_LINES:
            print(f"... {len(lines) - TAIL_LINES} earlier lines hidden (--full shows them)")
        print("\n".join(lines[-TAIL_LINES:]))
    summary = f" | {lines[-1]}" if passed and lines and "pytest" in command else ""
    print(f"{'PASS' if passed else 'FAIL'} {name} ({time.monotonic() - started:.0f}s){summary}", flush=True)
    return passed


def check_fast(*, full: bool) -> bool:
    steps = [
        ("ruff", python_module("ruff", "check", *CODE_PATHS)),
        ("mypy", python_module("mypy", *TYPED_PATHS)),
    ]
    js_tests = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests" / "js").glob("*.test.mjs"))
    if js_tests:
        node = shutil.which("node")
        if node is None:
            print("FAIL node: not found on PATH")
            return False
        steps.append(("node --test", [node, "--test", *js_tests]))
    # Every step runs so one call reports them all.
    results = [run(name, command, full=full) for name, command in steps]
    return all(results)


def repeat(times: int, args: Sequence[str], *, full: bool) -> bool:
    failed: list[int] = []
    for attempt in range(1, times + 1):
        # Only the first failure prints its output; later ones are usually the same.
        command = pytest_command(args)
        if not failed:
            if not run(f"run {attempt}/{times}", command, full=full):
                failed.append(attempt)
        elif subprocess.run(command, cwd=ROOT, stdout=subprocess.DEVNULL, check=False).returncode != 0:
            failed.append(attempt)
    print(f"{len(failed)} of {times} runs failed" + (f": {failed}" if failed else ""))
    return not failed


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, encoding="utf-8", errors="replace", check=False)


def wait_until_ready(container: str, probe: Sequence[str]) -> bool:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if docker("exec", container, *probe).returncode == 0:
            return True
        time.sleep(1)
    return False


@contextmanager
def temporary_server(
    name: str, image: str, port: int, probe: Sequence[str], *, options: Sequence[str] = ()
) -> Iterator[str | None]:
    """A throwaway container on a free local port. Yields its address, or None after saying what failed."""
    if shutil.which("docker") is None:
        print(f"FAIL {name}: docker is not installed")
        yield None
        return
    container = f"stockmeta-check-{uuid.uuid4().hex[:8]}"
    started = docker("run", "-d", "--rm", "--name", container, *options, "-p", f"127.0.0.1::{port}", image)
    try:
        if started.returncode != 0:
            print(f"FAIL {name}: {started.stderr.strip()}")
            yield None
        elif not wait_until_ready(container, probe):
            print(f"FAIL {name}: server did not become ready in 60s")
            yield None
        else:
            yield docker("port", container, f"{port}/tcp").stdout.strip().splitlines()[0]
    finally:
        docker("rm", "-f", container)


def redis(args: Sequence[str], *, full: bool) -> bool:
    with temporary_server("redis", REDIS_IMAGE, 6379, ["redis-cli", "ping"]) as address:
        if address is None:
            return False
        env = {**os.environ, "TEST_REDIS_URL": f"redis://{address}/0"}
        return run("pytest with Redis", pytest_command(args), full=full, env=env)


def postgres(args: Sequence[str], *, full: bool) -> bool:
    # -h: the image's first-boot server listens on the socket only, so ask over TCP.
    with temporary_server(
        "postgres",
        POSTGRES_IMAGE,
        5432,
        ["pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
        options=["-e", f"POSTGRES_PASSWORD={POSTGRES_PASSWORD}"],
    ) as address:
        if address is None:
            return False
        url = f"postgresql+asyncpg://postgres:{POSTGRES_PASSWORD}@{address}/postgres"
        env = {**os.environ, "DATABASE_URL": url, "TEST_DATABASE_URL": url}
        for direction, revision in (("upgrade", "head"), ("downgrade", "base"), ("upgrade", "head")):
            command = python_module("alembic", direction, revision)
            if not run(f"alembic {direction} {revision}", command, full=full, env=env):
                return False
        return not args or run("pytest on PostgreSQL", pytest_command(args), full=full, env=env)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--full", action="store_true", help="print untrimmed output")
    commands = ["all", "fast", "test", "repeat", "postgres", "redis", "server"]
    parser.add_argument("command", nargs="?", default="all", choices=commands)
    parser.add_argument("args", nargs=argparse.REMAINDER, help="passed to pytest (repeat: N first)")
    options = parser.parse_args()
    args: list[str] = options.args

    match options.command:
        case "all":
            passed = check_fast(full=options.full) and run("pytest", pytest_command([]), full=options.full)
        case "fast":
            if args:
                parser.error("fast takes no arguments")
            passed = check_fast(full=options.full)
        case "test":
            passed = run("pytest", pytest_command(args), full=options.full)
        case "repeat":
            if not args or not args[0].isdigit() or int(args[0]) < 1:
                parser.error("repeat needs a positive count first, e.g. repeat 20 tests/test_x.py")
            passed = repeat(int(args[0]), args[1:], full=options.full)
        case "server":
            if args:
                parser.error("server takes no arguments")
            passed = check_server(full=options.full)
        case "redis":
            passed = redis(args, full=options.full)
        case _:
            passed = postgres(args, full=options.full)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
