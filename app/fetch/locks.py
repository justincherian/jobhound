"""Cross-process locks (fcntl) so the §4 limits hold even when the server, the scheduler and
a CLI run (`pct exec ... jobhound run-profile`) scrape at the same time.

- one lock file per domain: held across budget check, delay and the request (concurrency 1,
  atomic budget check-then-send, delays/cooldowns read from the DB under the lock);
- N slot files for the global concurrency (3).
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

POLL_S = 0.05


def _try_lock(path: Path) -> int | None:
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None


def _release(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class FileLocks:
    def __init__(self, root: Path, global_slots: int) -> None:
        self.root = root
        self.global_slots = global_slots
        root.mkdir(parents=True, exist_ok=True)

    def _domain_path(self, domain: str) -> Path:
        return self.root / f"domain-{hashlib.sha256(domain.encode()).hexdigest()[:16]}.lock"

    @asynccontextmanager
    async def domain(self, domain: str) -> AsyncIterator[None]:
        path = self._domain_path(domain)
        while (fd := _try_lock(path)) is None:
            await asyncio.sleep(POLL_S)  # real time: waiting on another process
        try:
            yield
        finally:
            _release(fd)

    @asynccontextmanager
    async def global_slot(self) -> AsyncIterator[None]:
        while True:
            for i in range(self.global_slots):
                fd = _try_lock(self.root / f"global-{i}.lock")
                if fd is not None:
                    try:
                        yield
                    finally:
                        _release(fd)
                    return
            await asyncio.sleep(POLL_S)
