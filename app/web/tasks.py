"""Background tasks with live status for the UI (Justin, 2026-12-20: "status / progress bars and
animations for ongoing tasks").

Every click that takes a while (cover letter, tailoring, resume parse, search suggestion, Score now,
job searches) starts a background task and returns at once. The page shows a live card that polls
/tasks/<id>/card; the top bar shows a pill with the number of running tasks. In memory only: the DB
(llm_queue, run_log, cover_letter...) stays the source of truth; after a restart the cards are gone.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

STAGES = {
    "queued": "Queued",
    "checking_gpu": "Checking the GPU PC",
    "waking_gpu": "Waking the GPU PC (~30 s)",
    "running": "Working",
    "writing": "Writing",
    "rewriting": "Rewriting after the checks",
    "checking": "Checking for invented facts",
    "parsing": "Reading the resume",
    "suggesting": "Suggesting a search",
    "scoring": "Scoring",
    "tailoring": "Proposing edits",
    "scraping": "Searching job sources",
    "matching": "Ranking against the resume",
    "detecting": "Finding each company's job board",
    "done": "Done",
    "failed": "Failed",
    "waiting": "Waiting for the GPU PC",
}


@dataclass
class Task:
    id: str
    kind: str
    label: str
    stage: str = "queued"
    done: int = 0
    total: int = 0
    started: float = field(default_factory=time.time)
    finished: float | None = None
    ok: bool | None = None
    message: str = ""
    result_url: str | None = None
    result_label: str = "Open"
    refresh: bool = False  # reload the page when done (e.g. review page after a parse)
    woke: bool = False
    retry: Any = None  # callable that starts the same work again (in-memory)

    @property
    def running(self) -> bool:
        return self.finished is None

    @property
    def elapsed(self) -> int:
        return int((self.finished or time.time()) - self.started)

    @property
    def stage_label(self) -> str:
        base = STAGES.get(self.stage, self.stage.replace("_", " ").capitalize())
        if self.woke and self.stage in ("writing", "parsing", "suggesting", "scoring", "tailoring") and self.elapsed < 60:
            base += " (the GPU PC is waking up first)"
        return base

    @property
    def percent(self) -> int | None:
        return int(100 * self.done / self.total) if self.total else None

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "label": self.label, "stage": self.stage, "done": self.done,
                "total": self.total, "running": self.running, "ok": self.ok, "message": self.message,
                "result_url": self.result_url, "elapsed": self.elapsed}


class TaskRegistry:
    KEEP = 40

    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}

    def start(self, kind: str, label: str, *, refresh: bool = False) -> Task:
        t = Task(id=uuid.uuid4().hex[:12], kind=kind, label=label, refresh=refresh)
        self.tasks[t.id] = t
        if len(self.tasks) > self.KEEP:
            for old in sorted(self.tasks.values(), key=lambda x: x.started)[: len(self.tasks) - self.KEEP]:
                if not old.running:
                    self.tasks.pop(old.id, None)
        return t

    def get(self, tid: str) -> Task | None:
        return self.tasks.get(tid)

    def stage(self, tid: str, stage: str, *, done: int | None = None, total: int | None = None) -> None:
        t = self.tasks.get(tid)
        if t is None or not t.running:
            return
        t.stage = stage
        if stage == "waking_gpu":
            t.woke = True
        if done is not None:
            t.done = done
        if total is not None:
            t.total = total

    def finish(self, tid: str, *, ok: bool, message: str = "", result_url: str | None = None,
               result_label: str = "Open", stage: str | None = None) -> None:
        t = self.tasks.get(tid)
        if t is None:
            return
        t.finished = time.time()
        t.ok = ok
        t.message = message
        t.result_url = result_url
        t.result_label = result_label
        t.stage = stage or ("done" if ok else "failed")
        if t.total:
            t.done = t.total if ok else t.done

    def recent(self) -> list[Task]:
        return sorted(self.tasks.values(), key=lambda x: (not x.running, -x.started))

    def running_count(self) -> int:
        return sum(1 for t in self.tasks.values() if t.running)
