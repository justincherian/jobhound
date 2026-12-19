"""Master JSON <-> HTML form fields for the review screen and the master editor.

Field names: basics.name, summary, work.0.title, work.0.highlights (one bullet per line), ...
Bullet ids are kept by position; new lines get new ids from normalize_master. Empty entries
(the blank "add another" rows) are dropped."""

from __future__ import annotations

from typing import Any, Mapping

from app.resume.schema import normalize_master

LIST_FIELDS = {
    "work": ("company", "title", "start", "end", "location"),
    "education": ("institution", "degree", "area", "start", "end"),
    "projects": ("name", "description"),
    "certifications": ("name", "issuer", "date"),
    "skills": ("category",),
}
HAS_BULLETS = ("work", "projects")


def form_to_master(form: Mapping[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
    base = base or {}
    out: dict[str, Any] = {"basics": {k: (form.get(f"basics.{k}") or "").strip()
                                      for k in ("name", "email", "phone", "location")},
                           "summary": (form.get("summary") or "").strip()}
    links = [l.strip() for l in (form.get("basics.links") or "").splitlines() if l.strip()]
    out["basics"]["links"] = [{"label": "", "url": u} for u in links]
    for sec, fields in LIST_FIELDS.items():
        items = []
        for i in range(200):
            keys = [f"{sec}.{i}.{f}" for f in fields] + [f"{sec}.{i}.highlights", f"{sec}.{i}.items"]
            if not any(k in form for k in keys):
                break
            entry: dict[str, Any] = {f: (form.get(f"{sec}.{i}.{f}") or "").strip() or None for f in fields}
            old = (base.get(sec) or [])[i] if i < len(base.get(sec) or []) else {}
            if sec in HAS_BULLETS:
                lines = [l.strip() for l in (form.get(f"{sec}.{i}.highlights") or "").splitlines() if l.strip()]
                old_ids = [b.get("id") for b in old.get("highlights") or []] if old else []
                entry["highlights"] = [{"id": old_ids[j] if j < len(old_ids) else "", "text": t}
                                       for j, t in enumerate(lines)]
                if old and old.get("id"):
                    entry["id"] = old["id"]
            if sec == "skills":
                entry["items"] = [x.strip() for x in (form.get(f"{sec}.{i}.items") or "").split(",") if x.strip()]
                entry["category"] = entry["category"] or "Skills"
            required = {"work": ("company", "title"), "education": ("institution",), "projects": ("name",),
                        "certifications": ("name",), "skills": ()}[sec]
            if sec == "skills":
                if entry["items"]:
                    items.append(entry)
            elif all(entry.get(r) for r in required):
                items.append(entry)
        out[sec] = items
    return normalize_master(out)


def rows(master: dict[str, Any] | None, sec: str, blank: int = 1) -> list[dict[str, Any]]:
    """List entries plus `blank` empty ones for the form."""
    items = list((master or {}).get(sec) or [])
    return items + [{} for _ in range(blank)]
