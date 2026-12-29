"""Start the real Production Mode stack, push one Batch through it, and wait for the real scheduler.

Run with `python scripts/check.py server`. Standard library only, so CI needs no dependency install.
"""

import base64
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from server_check.fake_provider import METADATA, MODEL_ID, PORT

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = ["docker-compose.prod.yml", "scripts/server_check/compose.override.yml"]
LOG_SERVICES = ["migrate", "stock-metadata-web", "worker", "scheduler"]
TAIL_LINES = 80
TRANSIT_DIR = "/var/tmp/stock-metadata-transit"
TRIAL_CREDITS = 20
LITE_COST = 2
BATCH_SECONDS = 90
# Docker gives its first verdict within the start period plus three 30-second intervals.
HEALTH_SECONDS = 150
HEALTH_TEMPLATE = "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}"
# The most frequent cron is every 5 minutes.
SCHEDULER_SECONDS = 360
# What the worker logs when its child process dies or a task blows up.
WORKER_FAULTS = [
    "is dead. Scheduling reload",
    "restarted with pid",
    "Exception found while executing function",
    "is not found. Maybe you forgot to import it",
]
# A `batch` event is also sent when processing starts; only these statuses end a Batch.
FINAL_BATCH_STATUSES = {"completed", "partial_failure", "failed", "canceled"}
# A valid 1x1 JPEG.
JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5"
    "PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="
)


class CheckFailed(Exception):
    pass


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailed(message)


def wait_for(what: str, seconds: float, ready: Callable[[], bool]) -> None:
    deadline = time.monotonic() + seconds
    while not ready():
        expect(time.monotonic() < deadline, f"no {what} after {seconds:.0f}s")
        time.sleep(2)


class Stack:
    """A throwaway Compose project with generated settings, apart from `.env`, port 8000 and existing volumes."""

    def __init__(self, work_dir: Path, *, full: bool) -> None:
        self.full = full
        self.project = f"stockmeta-server-{uuid.uuid4().hex[:8]}"
        self.settings = {
            "POSTGRES_USER": "metadata",
            "POSTGRES_PASSWORD": secrets.token_hex(16),
            "POSTGRES_DB": "metadata",
            "REDIS_PASSWORD": secrets.token_hex(16),
            "SECRET_KEY": secrets.token_hex(32),
            "ENCRYPTION_KEY": secrets.token_hex(32),
            "COOKIE_SECURE": "true",
            "ALLOW_PRIVATE_BYOK_URLS": "false",
            "ALLOW_REGISTRATION_WITHOUT_TURNSTILE": "true",
            "BOOTSTRAP_ADMIN_EMAIL": "admin@example.com",
            "BOOTSTRAP_ADMIN_USERNAME": "admin",
            "BOOTSTRAP_ADMIN_PASSWORD": secrets.token_hex(16),
            "SERVER_CHECK_PROVIDER_KEY": secrets.token_hex(16),
            # The override replaces the image, but Compose fills in each file's variables before it merges them.
            "IMAGE_TAG": "server-check",
        }
        self.env_file = work_dir / "server-check.env"
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in self.settings.items()), encoding="utf-8")
        # Also passed as process variables: a variable set in the caller's shell would win over --env-file.
        self.env = {**os.environ, **self.settings, "SERVER_CHECK_ENV_FILE": str(self.env_file)}
        self.backup_dir = work_dir / "backups"
        # The full path: on Windows a bare "bash" starts the WSL launcher in System32, even with Git Bash on PATH.
        self.bash = shutil.which("bash") or "bash"

    def run(self, command: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=ROOT,
            env=env or self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def compose_command(self, *args: str) -> list[str]:
        files = [part for name in COMPOSE_FILES for part in ("-f", name)]
        return ["docker", "compose", "-p", self.project, "--env-file", str(self.env_file), *files, *args]

    def script_env(self) -> dict[str, str]:
        """Point the plain `docker compose` calls of `scripts/*.sh` at this stack."""
        return {
            **self.env,
            "COMPOSE_PROJECT_NAME": self.project,
            "COMPOSE_FILE": os.pathsep.join(COMPOSE_FILES),
            "COMPOSE_ENV_FILES": str(self.env_file),
            "BACKUP_DIR": self.backup_dir.as_posix(),
        }

    def output(self, command: list[str], *, show: bool = False, env: dict[str, str] | None = None) -> str:
        result = self.run(command, env=env)
        if show and self.full:
            print(result.stdout.rstrip())
        if result.returncode != 0:
            tail = "\n".join(result.stdout.rstrip().splitlines()[-TAIL_LINES:])
            raise CheckFailed(f"`{' '.join(command[:2])}` exited with {result.returncode}\n{tail}")
        return result.stdout.strip()

    def compose(self, *args: str, show: bool = False) -> str:
        return self.output(self.compose_command(*args), show=show)

    def container_state(self, service: str, template: str) -> str:
        container = self.compose("ps", "-a", "-q", service)
        expect(bool(container), f"{service} has no container")
        return self.output(["docker", "inspect", "-f", template, container])

    def print_logs(self) -> None:
        tail = [] if self.full else ["--tail", str(TAIL_LINES)]
        print(self.run(self.compose_command("logs", "--no-color", *tail, *LOG_SERVICES)).stdout.rstrip())

    def down(self) -> bool:
        result = self.run(self.compose_command("down", "-v", "--remove-orphans"))
        if result.returncode != 0:
            print(result.stdout.rstrip())
            print(f"FAIL clean up: remove the Compose project {self.project} by hand")
        return result.returncode == 0


class ServerCheck:
    """The steps, in order. Each one builds on the ones before it."""

    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.base_url = ""
        self.admin_token = ""
        self.token = ""
        self.model_row_id = ""
        self.batch_id = ""
        self.account: dict[str, str] = {}
        # Never send these requests through a proxy from the caller's environment.
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def open(
        self,
        path: str,
        *,
        token: str = "",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        method: str = "",
    ) -> Any:
        sent = dict(headers or {})
        if token:
            sent["Authorization"] = f"Bearer {token}"
        return self.http.open(
            urllib.request.Request(self.base_url + path, data=body, headers=sent, method=method or None), timeout=30
        )

    def call(
        self, path: str, *, token: str = "", payload: object = None, body: bytes | None = None, method: str = ""
    ) -> Any:
        """GET, or POST when there is a payload or a body, unless `method` says otherwise. Returns the decoded JSON."""
        headers = {"Content-Type": "application/octet-stream"}
        if payload is not None:
            body, headers = json.dumps(payload).encode(), {"Content-Type": "application/json"}
        try:
            with self.open(path, token=token, body=body, headers=headers, method=method) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            reason = exc.read().decode(errors="replace")[:500]
            raise CheckFailed(f"{path} answered {exc.code}: {reason}") from exc

    def transit_files(self) -> list[str]:
        # The readiness probe writes and removes `.probe_*` files.
        find = ["find", TRANSIT_DIR, "-type", "f", "!", "-name", ".probe_*"]
        found = self.stack.compose("exec", "-T", "stock-metadata-web", *find)
        return found.splitlines()

    def start(self) -> None:
        self.stack.compose("build", "migrate", show=True)
        self.stack.compose("up", "-d", show=True)
        exit_code = self.stack.container_state("migrate", "{{.State.ExitCode}}")
        expect(exit_code == "0", f"migrate exited with {exit_code}")
        self.wait_until_ready()

    def wait_until_ready(self) -> None:
        # Docker gives the web container a new port each time it starts.
        self.base_url = f"http://{self.stack.compose('port', 'stock-metadata-web', '8000').splitlines()[-1]}"

        # Not `worker`: it follows its last beat, and the `worker watch` step takes that away.
        def ready() -> bool:
            try:
                _, body = self.readiness()
            except (OSError, ValueError):
                return False
            return all(body.get(part) is True for part in ("db", "storage", "redis"))

        wait_for("ready answer from /readyz", 90, ready)

    def readiness(self) -> tuple[int, dict[str, Any]]:
        try:
            with self.open("/readyz") as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:  # A degraded answer is a 503 with the same body.
            return exc.code, json.load(exc)

    def set_up(self) -> None:
        settings = self.stack.settings
        login = {"identifier": settings["BOOTSTRAP_ADMIN_USERNAME"], "password": settings["BOOTSTRAP_ADMIN_PASSWORD"]}
        self.admin_token = self.call("/api/v1/auth/login", payload=login)["access_token"]
        provider = self.call(
            "/api/v1/admin/providers",
            token=self.admin_token,
            payload={
                "slug": "server-check",
                "name": "Server check",
                "protocol": "openai_compatible",
                "base_url": f"http://fake-provider:{PORT}/v1",
                "peak_rpm": 60,
            },
        )
        self.call(
            f"/api/v1/admin/providers/{provider['id']}/keys",
            token=self.admin_token,
            payload={"raw_key": settings["SERVER_CHECK_PROVIDER_KEY"]},
        )
        model = self.call(
            "/api/v1/admin/models",
            token=self.admin_token,
            payload={"provider_id": provider["id"], "model_id": MODEL_ID, "label": "Server check", "tier": "lite"},
        )
        self.model_row_id = model["id"]
        # The Contributor of this check signs up by email, which brings no Trial Credits by default.
        self.call(
            "/api/v1/admin/settings",
            token=self.admin_token,
            payload={"trial_credits_google_only": False},
            method="PUT",
        )

    def balance(self) -> int:
        return int(self.call("/api/v1/auth/me", token=self.token)["credit_balance"])

    def submit_batch(self) -> None:
        self.account = {"email": "first@example.com", "username": "contributor", "password": secrets.token_hex(16)}
        self.token = self.call("/api/v1/auth/register", payload=self.account)["access_token"]
        balance = self.balance()
        expect(balance == TRIAL_CREDITS, f"a new Contributor has {balance} Credits, not {TRIAL_CREDITS}")
        asset = self.call("/api/v1/assets", token=self.token, body=JPEG)
        files = self.transit_files()
        expect(len(files) == 1, f"expected one Temporary Preview in Transit, found {files}")
        batch = {"input_mode": "media", "model_row_id": self.model_row_id, "asset_ids": [asset["id"]]}
        self.batch_id = self.call("/api/v1/batches", token=self.token, payload=batch)["id"]

    def progress_stream(self) -> None:
        # `item` events reach the web process only through Redis, so they prove the worker is connected to it.
        deadline = time.monotonic() + BATCH_SECONDS
        item_events = 0
        with self.open(f"/api/v1/batches/{self.batch_id}/events", token=self.token) as stream:
            for line in stream:
                expect(time.monotonic() < deadline, f"the Batch did not finish in {BATCH_SECONDS}s")
                if not line.startswith(b"data:"):
                    continue
                event = json.loads(line[len(b"data:") :])
                if event["type"] == "item":
                    item_events += 1
                elif event["type"] == "batch" and event["status"] in FINAL_BATCH_STATUSES:
                    expect(event["status"] == "completed", f"the Batch ended as {event['status']}")
                    expect(item_events > 0, "no `item` event arrived before the Batch ended")
                    return
        raise CheckFailed("the progress stream closed before the Batch ended")

    def result(self) -> None:
        item = self.call(f"/api/v1/batches/{self.batch_id}", token=self.token)["items"][0]
        for field in ("title", "keywords", "category"):
            expect(item[field] == METADATA[field], f"Item {field} is {item[field]!r}, not {METADATA[field]!r}")

    def credits(self) -> None:
        balance = self.balance()
        expect(balance == TRIAL_CREDITS - LITE_COST, f"the balance is {balance}, not {TRIAL_CREDITS - LITE_COST}")

    def purge(self) -> None:
        files = self.transit_files()
        expect(not files, f"Temporary Previews left in Transit: {files}")

    def redis(self, *args: str) -> str:
        return self.stack.compose("exec", "-T", "redis", "redis-cli", *args)

    def scheduler(self) -> None:
        def handled() -> bool:
            # Recovery also runs at worker startup and in the web watchdog, but never through the stream.
            if "recover_stale_jobs" not in self.redis("XRANGE", "taskiq", "-", "+"):
                return False
            groups = json.loads(self.redis("--json", "XINFO", "GROUPS", "taskiq"))
            return any(g["name"] == "taskiq" and g["pending"] == 0 and g["lag"] == 0 for g in groups)

        wait_for("scheduled task handled by the worker", SCHEDULER_SECONDS, handled)

    def worker_watch(self) -> None:
        status, body = self.readiness()
        expect(status == 200 and body.get("worker") is True, f"with a worker /readyz answered {status}: {body}")
        # Stands in for the 12 minutes without finished work after which the key expires.
        self.redis("DEL", "worker:alive")
        status, body = self.readiness()
        expect(status == 503 and body.get("worker") is False, f"without a beat /readyz answered {status}: {body}")

    def container_health(self) -> None:
        # A health check that does not fit the service leaves it "unhealthy" after about two minutes.
        for service, expected in (("stock-metadata-web", "healthy"), ("worker", "none"), ("scheduler", "none")):
            self.expect_health(service, expected)

    def expect_health(self, service: str, expected: str) -> None:
        def settled() -> bool:
            return self.stack.container_state(service, HEALTH_TEMPLATE) != "starting"

        wait_for(f"health verdict for {service}", HEALTH_SECONDS, settled)
        health = self.stack.container_state(service, HEALTH_TEMPLATE)
        expect(health == expected, f"{service} health is '{health}', not '{expected}'")

    def clean_run(self) -> None:
        # A running container is not enough: `taskiq worker` restarts dead child processes by itself.
        for service in ("stock-metadata-web", "worker", "scheduler"):
            state = self.stack.container_state(service, "{{.State.Status}} {{.RestartCount}}")
            expect(state == "running 0", f"{service} is '{state}' (status, restarts), not 'running 0'")
        worker_log = self.stack.compose("logs", "--no-color", "worker")
        faults = [fault for fault in WORKER_FAULTS if fault in worker_log]
        expect(not faults, f"the worker log contains {faults}")
        rows = self.call("/api/v1/admin/logs?limit=500", token=self.admin_token)["items"]
        failed = [row["message"] for row in rows if row["message"].startswith("Periodic sweep failed")]
        expect(not failed, f"the Admin log has {failed}")

    def memory_limits(self) -> None:
        # The server also hosts other sites, so no container may take all of its memory.
        for service in self.stack.compose("config", "--services").splitlines():
            if service == "fake-provider":  # Only part of this check, not of the deployment.
                continue
            state = self.stack.container_state(service, "{{.HostConfig.Memory}} {{.State.OOMKilled}}")
            limit, oom_killed = state.split()
            expect(int(limit) > 0, f"{service} has no memory limit")
            expect(oom_killed == "false", f"{service} ran out of memory")

    def can_log_in(self, account: dict[str, str]) -> bool:
        login = {"identifier": account["username"], "password": account["password"]}
        try:
            self.call("/api/v1/auth/login", payload=login)
        except CheckFailed as exc:
            if "answered 401" not in str(exc):
                raise
            return False
        return True

    def contributor_data(self) -> tuple[list[dict[str, Any]], int]:
        return self.call(f"/api/v1/batches/{self.batch_id}", token=self.token)["items"], self.balance()

    def databases(self) -> list[str]:
        query = 'psql -U "$POSTGRES_USER" -d postgres -tAc "SELECT datname FROM pg_database"'
        return self.stack.compose("exec", "-T", "postgres", "sh", "-c", query).splitlines()

    def backup_and_restore(self) -> None:
        backups = self.stack.backup_dir
        backups.mkdir()
        expired = backups / "metadata_2000-01-01_000000.dump"

        def age_a_backup() -> None:
            expired.write_bytes(b"an old backup")
            os.utime(expired, (0, 0))

        def script(*args: str) -> str:
            return self.stack.output([self.stack.bash, *args], show=True, env=self.stack.script_env())

        def files() -> list[Path]:
            return sorted(backups.iterdir())

        age_a_backup()
        script("scripts/backup.sh")
        made = files()
        expect(len(made) == 1 and made[0].suffix == ".dump" and made[0] != expired, f"after a backup: {made}")
        dump = made[0]

        age_a_backup()
        no_stack = {**self.stack.script_env(), "COMPOSE_PROJECT_NAME": f"{self.stack.project}-missing"}
        failed = self.stack.run([self.stack.bash, "scripts/backup.sh"], env=no_stack)
        expect(failed.returncode != 0 and "GAGAL" in failed.stdout, f"a backup without a database: {failed.stdout}")
        expect(files() == [expired, dump], f"after a failed backup: {files()}")

        before = self.contributor_data()
        later = {"email": "later@example.com", "username": "later", "password": secrets.token_hex(16)}
        self.call("/api/v1/auth/register", payload=later)

        script("scripts/restore.sh", dump.as_posix())
        expect(self.can_log_in(later), "a restore without --switch changed the live database")

        script("scripts/restore.sh", dump.as_posix(), "--switch")
        self.wait_until_ready()
        expect(self.can_log_in(self.account), "the Contributor cannot log in after the swap")
        expect(self.contributor_data() == before, "the Batch or the Credits changed with the swap")
        expect(not self.can_log_in(later), "the Contributor registered after the backup survived the swap")
        kept = [name for name in self.databases() if name.startswith("metadata_before_")]
        expect(len(kept) == 1, f"expected the old database to be kept, found {kept}")

        damaged = backups / "damaged.dump"
        damaged.write_bytes(dump.read_bytes()[: dump.stat().st_size // 2])
        swap = [self.stack.bash, "scripts/restore.sh", damaged.as_posix(), "--switch"]
        refused = self.stack.run(swap, env=self.stack.script_env())
        expect(refused.returncode != 0 and "tertinggal" in refused.stdout, f"a damaged dump: {refused.stdout}")
        self.wait_until_ready()
        expect(self.contributor_data() == before, "a damaged dump changed the live database")
        still_kept = [name for name in self.databases() if name.startswith("metadata_before_")]
        expect(still_kept == kept, f"a damaged dump swapped databases: {still_kept}")

    def has_bash(self) -> bool:
        if shutil.which("bash") is None:
            return False
        # The `bash` that only starts WSL does not receive these variables.
        probe = [self.stack.bash, "-c", 'test -n "$COMPOSE_PROJECT_NAME" && docker compose version']
        return self.stack.run(probe, env=self.stack.script_env()).returncode == 0

    def run_steps(self) -> bool:
        steps = [
            ("start: build, migrate, /readyz", self.start),
            ("set up Provider, API key and Model", self.set_up),
            ("upload a Temporary Preview and submit a Batch", self.submit_batch),
            ("progress stream", self.progress_stream),
            ("generated metadata", self.result),
            ("Credits charged", self.credits),
            ("Temporary Preview purged", self.purge),
            ("scheduler sends a task and the worker finishes it", self.scheduler),
            ("/readyz follows the worker's beat", self.worker_watch),
            ("container health", self.container_health),
            ("clean run: no restarts or failed sweeps", self.clean_run),
            ("memory limits, and no container out of memory", self.memory_limits),
        ]
        # Only Windows may lack Bash. Anywhere else a missing Bash has to fail the step.
        if os.name != "nt" or self.has_bash():
            steps.append(("back up, restore and swap the database", self.backup_and_restore))
        else:
            print("SKIP back up, restore and swap the database: no Bash")
        for name, step in steps:
            started = time.monotonic()
            try:
                step()
            except Exception as exc:
                reason = str(exc) if isinstance(exc, CheckFailed) else f"{type(exc).__name__}: {exc}"
                print(reason)
                print(f"FAIL {name} ({time.monotonic() - started:.0f}s)", flush=True)
                self.stack.print_logs()
                return False
            print(f"PASS {name} ({time.monotonic() - started:.0f}s)", flush=True)
        return True


def check_server(*, full: bool) -> bool:
    if shutil.which("docker") is None:
        print("FAIL server: docker is not installed")
        return False
    # Docker prints characters that a redirected Windows console cannot encode.
    sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
    with tempfile.TemporaryDirectory(prefix="stockmeta-server-") as work_dir:
        stack = Stack(Path(work_dir), full=full)
        try:
            passed = ServerCheck(stack).run_steps()
        finally:
            cleaned = stack.down()
    return passed and cleaned
