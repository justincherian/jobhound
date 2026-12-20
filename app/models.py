"""SQLAlchemy 2.x models (SPEC §3 plus operational tables).

All datetimes are naive UTC (app/timeutil.utcnow).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.timeutil import utcnow


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


# ---------------------------------------------------------------- sources
class Source(Base):
    __tablename__ = "source"
    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(32))  # greenhouse|lever|ashby|workday|indeed|watchlist_html
    name: Mapped[str] = mapped_column(String(200))
    domain: Mapped[str | None] = mapped_column(String(253), index=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(32), default="ok")
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    paused_until: Mapped[dt.datetime | None] = mapped_column(DateTime)
    run_count: Mapped[int] = mapped_column(Integer, default=0)


class Company(Base):
    __tablename__ = "company"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    normalized_name: Mapped[str] = mapped_column(String(200), unique=True)
    careers_url: Mapped[str | None] = mapped_column(Text)
    ats_type: Mapped[str | None] = mapped_column(String(32))
    ats_slug: Mapped[str | None] = mapped_column(String(200))
    on_watchlist: Mapped[bool] = mapped_column(Boolean, default=False)
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    origin: Mapped[str | None] = mapped_column(String(16))  # seed|user|bulk|discovered
    discovered_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


# ---------------------------------------------------------------- jobs
class Job(Base):
    __tablename__ = "job"
    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(40), unique=True)
    canonical_url: Mapped[str | None] = mapped_column(Text, index=True)
    title: Mapped[str] = mapped_column(String(300))
    company_id: Mapped[int | None] = mapped_column(ForeignKey("company.id"), index=True)
    location_raw: Mapped[str | None] = mapped_column(String(300))
    location_norm: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    remote_type: Mapped[str] = mapped_column(String(16), default="unknown")
    salary_min: Mapped[float | None] = mapped_column(Float)
    salary_max: Mapped[float | None] = mapped_column(Float)
    currency: Mapped[str | None] = mapped_column(String(8))
    seniority: Mapped[str | None] = mapped_column(String(32))
    description_text: Mapped[str | None] = mapped_column(Text)
    posted_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    first_seen_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # operational
    data_source_type: Mapped[str | None] = mapped_column(String(32))  # whose data won (ATS > aggregator)
    flags: Mapped[list[Any]] = mapped_column(JSON, default=list)  # e.g. ["suspicious_text", "salary_unknown"]


class JobSource(Base):
    __tablename__ = "job_source"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), index=True)
    source_url: Mapped[str | None] = mapped_column(Text)
    last_seen_run: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("job_id", "source_id", name="uq_job_source"),)


class JobEmbedding(Base):
    __tablename__ = "job_embedding"
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"), primary_key=True)
    model: Mapped[str] = mapped_column(String(100), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    vector: Mapped[bytes] = mapped_column(LargeBinary)


# ---------------------------------------------------------------- resumes
class Resume(Base):
    __tablename__ = "resume"
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(200))
    master: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    original_file: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(16), default="confirmed")  # pending_review|parsing|confirmed
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # user-chosen order
    file_kind: Mapped[str | None] = mapped_column(String(8))  # pdf|docx
    source_text: Mapped[str | None] = mapped_column(Text)  # extracted text, shown on the review screen
    draft: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # LLM parse awaiting Confirm
    draft_warnings: Mapped[list[Any] | None] = mapped_column(JSON)
    template_file: Mapped[str | None] = mapped_column(Text)  # the uploaded DOCX, kept as a template


class ResumeVersion(Base):
    __tablename__ = "resume_version"
    id: Mapped[int] = mapped_column(primary_key=True)
    resume_id: Mapped[int] = mapped_column(ForeignKey("resume.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("job.id", ondelete="SET NULL"))
    json: Mapped[dict[str, Any]] = mapped_column(JSON)
    diff: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft|accepted|master_history
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class SearchProfile(Base):
    __tablename__ = "search_profile"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    resume_id: Mapped[int | None] = mapped_column(ForeignKey("resume.id", ondelete="SET NULL"))
    filters: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    keywords: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    schedule_cron: Mapped[str | None] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    temporary: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # user-chosen order


class Match(Base):
    __tablename__ = "match"
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"), primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("search_profile.id", ondelete="CASCADE"), primary_key=True)
    embed_score: Mapped[float | None] = mapped_column(Float)
    llm_score: Mapped[float | None] = mapped_column(Float)
    rationale: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="new")  # new|seen|saved|applied|rejected|hidden
    scored_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    passed_filters: Mapped[bool] = mapped_column(Boolean, default=True)
    filter_notes: Mapped[list[Any]] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class CoverLetter(Base):
    __tablename__ = "cover_letter"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"), index=True)
    resume_version_id: Mapped[int | None] = mapped_column(ForeignKey("resume_version.id", ondelete="SET NULL"))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSON)


# ---------------------------------------------------------------- operations
class FetchLog(Base):
    __tablename__ = "fetch_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(253))
    url: Mapped[str] = mapped_column(Text)
    method: Mapped[str] = mapped_column(String(8), default="GET")
    kind: Mapped[str] = mapped_column(String(16))
    status_code: Mapped[int] = mapped_column(Integer)  # -1 robots-disallowed, 0 transport error
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    from_cache: Mapped[bool] = mapped_column(Boolean, default=False)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str | None] = mapped_column(String(100))
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (Index("ix_fetch_log_domain_ts", "domain", "ts"),)


class DomainState(Base):
    __tablename__ = "domain_state"
    domain: Mapped[str] = mapped_column(String(253), primary_key=True)
    consecutive_blocks: Mapped[int] = mapped_column(Integer, default=0)
    paused_until: Mapped[dt.datetime | None] = mapped_column(DateTime)
    pause_history: Mapped[list[Any]] = mapped_column(JSON, default=list)  # ISO timestamps of pauses
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    last_request_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    cooldown_until: Mapped[dt.datetime | None] = mapped_column(DateTime)  # backoff (429/503), cross-process


class Notification(Base):
    __tablename__ = "notification"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class AppSetting(Base):
    __tablename__ = "app_setting"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)


class RunLog(Base):
    __tablename__ = "run_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))  # profile|source|llm_window|digest
    profile_id: Mapped[int | None] = mapped_column(Integer)
    source_id: Mapped[int | None] = mapped_column(Integer)
    trigger: Mapped[str] = mapped_column(String(16), default="schedule")  # schedule|manual
    started_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default="running")
    jobs_fetched: Mapped[int] = mapped_column(Integer, default=0)
    jobs_new: Mapped[int] = mapped_column(Integer, default=0)
    jobs_merged: Mapped[int] = mapped_column(Integer, default=0)
    blocked_domains: Mapped[list[Any]] = mapped_column(JSON, default=list)
    error_class: Mapped[str | None] = mapped_column(String(100))


class LlmQueue(Base):
    __tablename__ = "llm_queue"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))  # score|tailor|cover_letter|parse_resume
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    origin: Mapped[str] = mapped_column(String(8), default="auto")  # auto|user
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)  # queued|running|done|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(200))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class LlmCall(Base):
    __tablename__ = "llm_call"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(32))
    origin: Mapped[str] = mapped_column(String(8), default="auto")
    prompt_name: Mapped[str] = mapped_column(String(64))
    prompt_hash: Mapped[str] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(200))
    latency_s: Mapped[float] = mapped_column(Float, default=0.0)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    status_code: Mapped[int] = mapped_column(Integer, default=0)
    parse_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    error_class: Mapped[str | None] = mapped_column(String(100))


class WakeEvent(Base):
    """A request sent while the gateway reported the host asleep (counts as a wake)."""

    __tablename__ = "wake_event"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    origin: Mapped[str] = mapped_column(String(8))  # auto|user
