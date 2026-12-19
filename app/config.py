"""Settings from `.env` / the process environment (SPEC §1, §2).

Secrets (LLM_API_KEY, SMTP_PASS) are SecretStr and never printed.
Politeness limits may only be tightened relative to SPEC §4 (see
app/fetch/limits.py); a looser value fails validation at startup.
"""

from __future__ import annotations

import datetime as dt
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.fetch import limits as L

QUIET_START = dt.time(0, 0)
QUIET_END = dt.time(5, 30)
# A window must leave room to finish before quiet hours start (a batch also stops at 00:00).
WINDOW_LATEST = dt.time(23, 0)


def in_quiet_hours(t: dt.time) -> bool:
    """True if local time t is inside 00:00-05:30 (SPEC §1)."""
    return QUIET_START <= t < QUIET_END


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- runtime ---
    jobhound_data_dir: Path = Path(".data")
    local_tz: str = "America/Los_Angeles"
    bind_host: str = "0.0.0.0"
    bind_port: int = 8085

    # --- identity / seed placeholders (§11) ---
    contact_email: str = "<CONTACT_EMAIL>"
    current_employer: str = "<CURRENT_EMPLOYER>"

    # --- LLM (§1) ---
    llm_base_url: str = "http://192.168.8.214:8080/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = "auto"
    llm_timeout_s: float = 300.0
    llm_max_tokens: int = 2000
    llm_daily_window: dt.time = dt.time(7, 20)
    llm_max_calls_per_window: int = Field(60, ge=1, le=60)
    llm_max_auto_wakes_per_day: int = Field(1, ge=0, le=1)  # SPEC §14: at most one automatic wake a day
    llm_max_calls_per_click: int = Field(60, ge=1, le=200)
    # Justin, 2026-12-19: things you click (parse, score now, tailor, cover letter) may wake Ryzenous
    # during quiet hours. Automatic work (the daily window) never runs in quiet hours, whatever this says.
    llm_user_actions_in_quiet_hours: bool = True

    # --- scraping (§4) ---
    scraping_enabled: bool = True
    # Optional tightenings of the hard limits; None = use the hard limit.
    budget_ats_per_day: int | None = None
    budget_aggregator_per_day: int | None = None
    budget_watchlist_per_day: int | None = None
    global_concurrency: int | None = None
    cache_ttl_hours: float | None = None

    # --- embeddings / scoring (§6) ---
    embed_model: str = "BAAI/bge-small-en-v1.5"
    embed_top_k: int = 40
    embed_threshold: float = 0.55
    rank_llm_weight: float = 0.7
    rank_embed_weight: float = 30.0

    # --- official job-search APIs (Justin, 2026-12-20); each source stays off until its key is set ---
    adzuna_app_id: str = ""
    adzuna_app_key: SecretStr = SecretStr("")
    careeronestop_user_id: SecretStr = SecretStr("")
    careeronestop_token: SecretStr = SecretStr("")
    usajobs_api_key: SecretStr = SecretStr("")
    # discovery: employers seen in API results that use a supported ATS are added automatically
    discovery_max_new_per_day: int = Field(25, ge=0, le=100)

    # --- cover letters (§8) ---
    banned_phrases: list[str] = [
        "I am writing to express my interest", "passionate", "thrilled", "perfect fit", "synergy",
        "fast-paced environment", "hit the ground running",
    ]
    letter_min_words: int = 250
    letter_max_words: int = 350

    # --- email (§9), disabled until configured ---
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_pass: SecretStr = SecretStr("")
    smtp_from: str = ""
    smtp_to: str = ""
    smtp_starttls: bool = True

    # ---------------- validators ----------------
    @field_validator("llm_daily_window")
    @classmethod
    def _window_not_quiet(cls, v: dt.time) -> dt.time:
        if in_quiet_hours(v):
            raise ValueError("LLM_DAILY_WINDOW must be outside quiet hours 00:00-05:30")
        if v >= WINDOW_LATEST:
            raise ValueError("LLM_DAILY_WINDOW must start before 23:00 so a batch can't run into quiet hours")
        return v

    @field_validator("llm_timeout_s")
    @classmethod
    def _timeout_min(cls, v: float) -> float:
        if v < 300:
            raise ValueError("LLM_TIMEOUT_S must be >= 300 (wake takes ~30 s, SPEC §1)")
        return v

    @field_validator("local_tz")
    @classmethod
    def _tz_valid(cls, v: str) -> str:
        ZoneInfo(v)
        return v

    @model_validator(mode="after")
    def _limits_only_downward(self) -> "Settings":
        checks = [
            ("BUDGET_ATS_PER_DAY", self.budget_ats_per_day, L.BUDGET_PER_DAY["ats"]),
            ("BUDGET_AGGREGATOR_PER_DAY", self.budget_aggregator_per_day, L.BUDGET_PER_DAY["aggregator"]),
            ("BUDGET_WATCHLIST_PER_DAY", self.budget_watchlist_per_day, L.BUDGET_PER_DAY["watchlist"]),
            ("GLOBAL_CONCURRENCY", self.global_concurrency, L.GLOBAL_CONCURRENCY),
        ]
        for name, val, hard in checks:
            if val is not None and not (1 <= val <= hard):
                raise ValueError(f"{name}={val} exceeds the SPEC §4 hard limit {hard} (only lower values allowed)")
        if self.cache_ttl_hours is not None and self.cache_ttl_hours < L.CACHE_TTL.total_seconds() / 3600:
            raise ValueError("CACHE_TTL_HOURS may not be shorter than the 24 h hard limit")
        return self

    # ---------------- derived ----------------
    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.local_tz)

    @property
    def data_dir(self) -> Path:
        return self.jobhound_data_dir

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobhound.db"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    @property
    def user_agent(self) -> str:
        return f"JobHound/1.0 (personal job search; contact: {self.contact_email})"

    def budget_for(self, kind: str) -> int:
        override = {
            "ats": self.budget_ats_per_day,
            "aggregator": self.budget_aggregator_per_day,
            "watchlist": self.budget_watchlist_per_day,
        }[kind]
        return override if override is not None else L.BUDGET_PER_DAY[kind]

    @property
    def effective_global_concurrency(self) -> int:
        return self.global_concurrency or L.GLOBAL_CONCURRENCY

    @property
    def effective_cache_ttl(self) -> dt.timedelta:
        if self.cache_ttl_hours is None:
            return L.CACHE_TTL
        return dt.timedelta(hours=self.cache_ttl_hours)

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_from and self.smtp_to)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
