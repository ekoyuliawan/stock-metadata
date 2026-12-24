"""Local ephemeral transit storage backends (shared tmpfs / local directory and test memory)."""

import asyncio
import os
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from app.core.config import Settings
from app.core.exceptions import StorageError
from app.core.logging import get_logger
from app.domain.temporary_preview import resolve_transit_path

log = get_logger("transit_storage")


class TransitStorage(Protocol):
    async def put(self, key: str, content: bytes, content_type: str) -> None: ...

    async def get(self, key: str) -> bytes | None: ...

    async def delete(self, key: str) -> None: ...

    async def sweep_orphans(self, max_age: timedelta) -> int: ...

    async def ping(self) -> bool: ...


class LocalTransitStorage:
    """Shared local filesystem/tmpfs transit store with atomic writes and TTL orphan sweeping."""

    def __init__(self, root_dir: str | Path) -> None:
        self.root = Path(root_dir).resolve()

    async def put(self, key: str, content: bytes, content_type: str) -> None:
        _ = content_type
        target = resolve_transit_path(self.root, key)
        await asyncio.to_thread(self._put_sync, target, content)

    async def get(self, key: str) -> bytes | None:
        target = resolve_transit_path(self.root, key)
        return await asyncio.to_thread(self._get_sync, target)

    async def delete(self, key: str) -> None:
        target = resolve_transit_path(self.root, key)
        await asyncio.to_thread(self._delete_sync, target)

    async def sweep_orphans(self, max_age: timedelta) -> int:
        return await asyncio.to_thread(self._sweep_orphans_sync, max_age)

    async def ping(self) -> bool:
        return await asyncio.to_thread(self._ping_sync)

    def _put_sync(self, target: Path, content: bytes) -> None:
        tmp_path = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tmp_path.open("wb") as fh:
                fh.write(content)
            os.replace(tmp_path, target)
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            log.warning("local_transit_put_failed", error_type=type(exc).__name__)
            raise StorageError("Failed to store temporary preview in local transit.") from exc

    def _get_sync(self, target: Path) -> bytes | None:
        try:
            return target.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            log.warning("local_transit_get_failed", error_type=type(exc).__name__)
            raise StorageError("Failed to read temporary preview from local transit.") from exc

    def _delete_sync(self, target: Path) -> None:
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("local_transit_delete_failed", error_type=type(exc).__name__)
            raise StorageError("Failed to delete temporary preview from local transit.") from exc
        parent = target.parent
        while parent != self.root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    def _sweep_orphans_sync(self, max_age: timedelta) -> int:
        if not self.root.exists():
            return 0
        cutoff = time.time() - max_age.total_seconds()
        removed = 0
        for dirpath, dirnames, filenames in os.walk(self.root, topdown=False):
            current = Path(dirpath)
            for name in filenames:
                path = current / name
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    continue
            for name in dirnames:
                try:
                    (current / name).rmdir()
                except OSError:
                    continue
        return removed

    def _ping_sync(self) -> bool:
        probe = self.root / f".probe_{uuid.uuid4().hex}.tmp"
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            probe.write_bytes(b"ok")
            probe.unlink(missing_ok=True)
            return True
        except OSError as exc:
            probe.unlink(missing_ok=True)
            log.warning("local_transit_ping_failed", error_type=type(exc).__name__)
            return False


class MemoryTransitStorage:
    """In-process ephemeral transit store for isolated unit/integration tests."""

    def __init__(self) -> None:
        self._items: dict[str, tuple[bytes, float]] = {}

    @property
    def objects(self) -> dict[str, bytes]:
        return {k: v[0] for k, v in self._items.items()}

    async def put(self, key: str, content: bytes, content_type: str) -> None:
        _ = content_type
        self._items[key] = (content, time.time())

    async def get(self, key: str) -> bytes | None:
        entry = self._items.get(key)
        return entry[0] if entry is not None else None

    async def delete(self, key: str) -> None:
        self._items.pop(key, None)

    async def sweep_orphans(self, max_age: timedelta) -> int:
        cutoff = time.time() - max_age.total_seconds()
        expired_keys = [k for k, (_, ts) in self._items.items() if ts < cutoff]
        for key in expired_keys:
            self._items.pop(key, None)
        return len(expired_keys)

    async def ping(self) -> bool:
        return True


def build_storage(settings: Settings) -> TransitStorage:
    backend = settings.storage_backend.strip().lower()
    if backend == "memory":
        return MemoryTransitStorage()
    if backend == "local":
        return LocalTransitStorage(settings.transit_storage_dir)
    raise StorageError(f"Unsupported storage backend: {settings.storage_backend}")
