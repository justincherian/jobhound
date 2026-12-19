"""On-disk HTTP cache, 24 h TTL (SPEC §4).

Key = sha256(method, url, request body). Only 200s and 3xx redirects are stored.
A fresh entry is served without any request, even on "Run now".
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class CacheEntry:
    url: str
    status: int
    content_type: str | None
    etag: str | None
    last_modified: str | None
    fetched_at: dt.datetime
    body: bytes
    location: str | None = None  # cached 3xx redirects


class HttpCache:
    def __init__(self, root: Path, ttl: dt.timedelta) -> None:
        self.root = root
        self.ttl = ttl
        root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key(method: str, url: str, body: bytes | None = None) -> str:
        h = hashlib.sha256()
        h.update(method.upper().encode())
        h.update(b"\0")
        h.update(url.encode())
        h.update(b"\0")
        h.update(body or b"")
        return h.hexdigest()

    def _paths(self, key: str) -> tuple[Path, Path]:
        d = self.root / key[:2]
        return d / f"{key}.json", d / f"{key}.body"

    def get(self, key: str) -> CacheEntry | None:
        meta_p, body_p = self._paths(key)
        try:
            meta = json.loads(meta_p.read_text())
            body = body_p.read_bytes()
        except (OSError, ValueError):
            return None
        return CacheEntry(
            url=meta["url"],
            status=meta["status"],
            content_type=meta.get("content_type"),
            etag=meta.get("etag"),
            last_modified=meta.get("last_modified"),
            fetched_at=dt.datetime.fromisoformat(meta["fetched_at"]),
            body=body,
            location=meta.get("location"),
        )

    def is_fresh(self, entry: CacheEntry, now: dt.datetime) -> bool:
        return now - entry.fetched_at < self.ttl

    def put(self, key: str, entry: CacheEntry) -> None:
        meta_p, body_p = self._paths(key)
        meta_p.parent.mkdir(parents=True, exist_ok=True)
        tmp = body_p.with_suffix(".tmp")
        tmp.write_bytes(entry.body)
        os.replace(tmp, body_p)
        self.touch(key, entry)

    def touch(self, key: str, entry: CacheEntry) -> None:
        meta_p, _ = self._paths(key)
        meta_p.parent.mkdir(parents=True, exist_ok=True)
        tmp = meta_p.with_suffix(".jtmp")
        tmp.write_text(
            json.dumps(
                {
                    "url": entry.url,
                    "status": entry.status,
                    "content_type": entry.content_type,
                    "etag": entry.etag,
                    "last_modified": entry.last_modified,
                    "fetched_at": entry.fetched_at.isoformat(),
                    "location": entry.location,
                }
            )
        )
        os.replace(tmp, meta_p)
