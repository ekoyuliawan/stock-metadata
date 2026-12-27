"""Fixed verification commands with short output. Run from anywhere with the project's Python.

    python scripts/check.py                      lint, types, JS tests, then the full pytest suite
    python scripts/check.py fast                 the same without pytest
    python scripts/check.py test [pytest args]   selected pytest tests
    python scripts/check.py repeat N [args]      run the same pytest selection N times to expose flakiness
    python scripts/check.py postgres [args]      temporary PostgreSQL 18: migration round trip, then pytest args
    python scripts/check.py redis [args]         temporary Redis 8, then pytest args
    python scripts/check.py server               start the Production Mode stack and process one Batch in it
    python scripts/check.py shots PATH... [--worst] [--out DIR]
                                                 screenshots of those pages in Local Mode with demo data

Add --full before the command to see untrimmed output.
"""

import argparse
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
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


def alpine_copy(work: Path) -> dict[str, str] | None:
    """The Alpine file the pages load from a CDN that cloud threads refuse, taken from npm instead."""
    base = (ROOT / "app" / "templates" / "base.html").read_text(encoding="utf-8")
    match = re.search(r"https://cdn\.jsdelivr\.net/npm/alpinejs@([\d.]+)/dist/cdn\.min\.js", base)
    if match is None:
        return None
    tarball = f"https://registry.npmjs.org/alpinejs/-/alpinejs-{match[1]}.tgz"
    with urllib.request.urlopen(tarball, timeout=30) as response:
        archive = io.BytesIO(response.read())
    with tarfile.open(fileobj=archive) as tar:
        member = tar.extractfile("package/dist/cdn.min.js")
        assert member is not None
        target = work / "alpine.min.js"
        target.write_bytes(member.read())
    return {"url": match[0], "file": str(target)}


def app_environment(work: Path, password: str) -> dict[str, str]:
    """Settings for a throwaway Local Mode server. It runs in `work`, so no `.env` is read."""
    return {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "APP_ENV": "development",
        "DATABASE_URL": f"sqlite+aiosqlite:///{(work / 'shots.db').as_posix()}",
        "TASK_QUEUE_BACKEND": "inprocess",
        "STORAGE_BACKEND": "local",
        "TRANSIT_STORAGE_DIR": str(work / "transit"),
        "SECRET_KEY": secrets.token_hex(32),
        "ENCRYPTION_KEY": secrets.token_hex(32),
        "BOOTSTRAP_ADMIN_EMAIL": "admin@example.com",
        "BOOTSTRAP_ADMIN_USERNAME": "admin",
        "BOOTSTRAP_ADMIN_PASSWORD": password,
        "COOKIE_SECURE": "false",
        "SMTP_HOST": "",
        "CORS_ORIGINS": "",
        "LOG_LEVEL": "WARNING",
        # The demo data is the seed; seeding again would put back the Providers it removed.
        "SEED_ON_STARTUP": "false",
    }


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def answers(url: str, server: subprocess.Popen[bytes]) -> bool:
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and server.poll() is None:
        try:
            with direct.open(url, timeout=2):
                return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    return False


def capture(node: str, work: Path, out: Path, paths: Sequence[str], *, worst: bool) -> bool:
    password = secrets.token_urlsafe(18)
    env = app_environment(work, password)
    seed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "demo_data.py"), *(["--worst"] if worst else [])],
        cwd=work,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if seed.returncode != 0:
        print(seed.stdout + seed.stderr)
        print("FAIL shots: the demo data could not be written")
        return False
    accounts = json.loads(seed.stdout.strip().splitlines()[-1])
    try:
        alpine = alpine_copy(work)
    except (OSError, KeyError, tarfile.TarError) as exc:
        print(f"FAIL shots: Alpine could not be downloaded from registry.npmjs.org ({exc})")
        return False

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    config = work / "shots.json"
    config.write_text(
        json.dumps(
            {
                **accounts,
                "password": password,
                "baseUrl": base_url,
                "outDir": str(out),
                "paths": list(paths),
                "alpine": alpine,
            }
        ),
        encoding="utf-8",
    )
    log_path = work / "server.log"
    command = python_module("uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port))
    command += ["--log-level", "warning"]
    with log_path.open("wb") as log:
        server = subprocess.Popen(command, cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            passed = answers(f"{base_url}/healthz", server)
            if passed:
                script = str(ROOT / "scripts" / "shots.cjs")
                passed = subprocess.run([node, script, str(config)], cwd=ROOT, check=False).returncode == 0
            else:
                print("FAIL shots: the app did not start")
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
    server_output = log_path.read_text(encoding="utf-8", errors="replace").strip()
    if not passed and server_output:
        print("\n".join(server_output.splitlines()[-TAIL_LINES:]))
    return passed


def shots(args: Sequence[str]) -> bool:
    parser = argparse.ArgumentParser(prog="check.py shots")
    parser.add_argument("paths", nargs="+", help="pages to capture, e.g. / /history /admin/users")
    parser.add_argument("--worst", action="store_true", help="fill the app with worst-case data")
    parser.add_argument("--out", type=Path, help="folder for the images (default: a new temporary one)")
    options = parser.parse_args(args)
    for path in options.paths:
        if not path.startswith("/"):
            parser.error(f"a path starts with /: {path}")
    node = shutil.which("node")
    if node is None or subprocess.run(
        [node, "-e", "require.resolve('playwright')"], cwd=ROOT, capture_output=True, check=False
    ).returncode != 0:
        print("FAIL shots: Playwright for Node is not installed (cloud threads have it)")
        return False
    started = time.monotonic()
    out: Path = options.out.resolve() if options.out else Path(tempfile.mkdtemp(prefix="stockmeta-shots-"))
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="stockmeta-app-", ignore_cleanup_errors=True) as work:
        passed = capture(node, Path(work), out, options.paths, worst=options.worst)
    print(f"{'PASS' if passed else 'FAIL'} shots ({time.monotonic() - started:.0f}s) | images: {out}")
    return passed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--full", action="store_true", help="print untrimmed output")
    commands = ["all", "fast", "test", "repeat", "postgres", "redis", "server", "shots"]
    parser.add_argument("command", nargs="?", default="all", choices=commands)
    parser.add_argument("args", nargs=argparse.REMAINDER, help="passed to pytest, or to shots; repeat: N first")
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
        case "shots":
            passed = shots(args)
        case "redis":
            passed = redis(args, full=options.full)
        case _:
            passed = postgres(args, full=options.full)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
