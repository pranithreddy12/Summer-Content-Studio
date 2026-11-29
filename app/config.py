"""Application configuration using pydantic-settings."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Application
    APP_ENV: str = "development"
    LOG_LEVEL: str = "INFO"

    # Database
    DATABASE_URL: str = "sqlite:///./data/app.db"

    # Anthropic / Claude
    ANTHROPIC_API_KEY: Optional[SecretStr] = None
    CLAUDE_MODEL: str = "claude-opus-5-5"
    CLAUDE_EFFORT: str = "medium"
    CLAUDE_MAX_TOKENS: int = 16000
    CLAUDE_TIMEOUT_SECONDS: float = 120.0
    CLAUDE_MAX_RETRIES: int = 2

    # Mistral (alternative / fallback provider)
    MISTRAL_API_KEY: Optional[SecretStr] = None
    MISTRAL_MODEL: str = "ministral-8b-latest"
    MISTRAL_MAX_TOKENS: int = 2048
    # auto = Anthropic if configured (Mistral as fallback on provider failure), else Mistral
    LLM_PROVIDER: str = "auto"

    # Image input: show the AI the asset (images; frames from videos via ffmpeg)
    ENABLE_IMAGE_INPUT: bool = True
    FFMPEG_PATH: Optional[str] = None  # default: ffmpeg on PATH
    MAX_FRAMES: int = 3

    # Media
    MEDIA_UPLOAD_DIR: Path = Path("./data/media")
    MEDIA_SYNC_DIR: Optional[Path] = None
    MAX_IMAGE_MB: int = 25
    MAX_VIDEO_MB: int = 500

    # ---- Phase 2: publishing modes + platforms ----
    # THE only publishing switch (PLAN_PHASE2 §2/§5). off / reminders / dry_run / live.
    PUBLISHING_MODE: str = "off"
    PUBLIC_BASE_URL: Optional[str] = None  # https:// URL; required for live + OAuth
    TOKEN_ENCRYPTION_KEY: Optional[SecretStr] = None  # Fernet.generate_key() output
    MEDIA_URL_SECRET: Optional[SecretStr] = None  # HMAC key for /m/{token} public media URLs

    INSTAGRAM_APP_ID: Optional[str] = None
    INSTAGRAM_APP_SECRET: Optional[SecretStr] = None
    INSTAGRAM_CONFIG_ID: Optional[str] = None  # Facebook Login for Business configuration id (not secret)
    TIKTOK_CLIENT_KEY: Optional[str] = None
    TIKTOK_CLIENT_SECRET: Optional[SecretStr] = None
    TIKTOK_POST_MODE: str = "inbox"  # inbox | direct (direct = mock-only until audited)
    AUTO_DRAFT_MEDIA: str = "any"  # any | video | image: what the planner's automatic drafts are made from (TikTok: always video)
    AUTO_DRAFT_INCLUDE_USED: bool = False  # automatic drafts may reuse media that was already used
    AUTO_DRAFT_ALL_PLATFORMS: bool = False  # each automatic Instagram draft comes as a set: Instagram + TikTok + Fanvue
    AUTO_DRAFT_FANVUE_TWIN: bool = False  # every automatic Instagram draft is also copied as a Fanvue draft (same text)
    AUTO_DRAFT_BOTH_PLATFORMS: bool = False  # automatic Instagram drafts from a video also make the TikTok twin
    NO_POST_WEEKDAYS: str = ""  # comma list of mon..sun: nothing is planned, reminded or posted on those days
    MAX_POSTS_PER_DAY: int = 0  # 0 = no cap; otherwise at most this many automatic posts/reminders a day, all platforms
    AUTO_APPROVE_AFTER_HOURS: int = 0  # 0 = off; else an unanswered automatic draft is approved after this many hours
    AUTO_APPROVE_PLATFORMS: str = ""  # comma list: new automatic drafts for these platforms are approved without a human
    ENABLED_PLATFORMS: str = "instagram,tiktok,fanvue"  # comma list; a platform not listed gets no reminders/posts/planning

    # Worker
    WORKER_INTERVAL_SECONDS: int = 60
    PUBLISH_MAX_ATTEMPTS: int = 3
    PLATFORM_TIMEOUT_SECONDS: float = 60.0

    # Planner
    AUTO_PLAN_ENABLED: bool = False
    AUTO_SCHEDULE_ON_APPROVE: bool = True  # approving gives the post its slot at once (else: next daily planner run)
    PLANNER_RUN_HOUR: int = 6
    PLANNER_LEAD_MINUTES: int = 30
    PLANNER_MAX_TOPUP_PER_DAY: int = 3

    # Notifications (credentials live only in env - never logged/returned)
    NOTIFY_PROVIDER: str = "none"  # none | telegram | ntfy | pushover
    NOTIFY_NEW_DRAFTS: bool = True  # one push per new draft (with an Approve button on Telegram)
    NOTIFY_PUBLISHED: bool = True  # one push after a post goes live
    TELEGRAM_BOT_TOKEN: Optional[SecretStr] = None
    TELEGRAM_CHAT_ID: Optional[str] = None
    NTFY_SERVER: str = "https://ntfy.sh"
    NTFY_TOPIC: Optional[SecretStr] = None
    PUSHOVER_APP_TOKEN: Optional[SecretStr] = None
    PUSHOVER_USER_KEY: Optional[SecretStr] = None

    # Dropbox sync disk guard
    MIN_FREE_DISK_GB: float = 2.0

    # Dropbox folder link (pull random media on demand, no bulk sync); all four needed to turn it on
    DROPBOX_FOLDER_URL: Optional[str] = None
    DROPBOX_APP_KEY: Optional[str] = None
    DROPBOX_APP_SECRET: Optional[SecretStr] = None
    DROPBOX_REFRESH_TOKEN: Optional[SecretStr] = None

    # ---- Phase 3: Fanvue (PLAN_PHASE3 §4) ----
    FANVUE_CLIENT_ID: Optional[str] = None
    FANVUE_CLIENT_SECRET: Optional[SecretStr] = None
    FANVUE_API_VERSION: str = "2025-06-26"
    # Never write:creator (prices/promotions/payouts stay in Fanvue's own app, H10)
    FANVUE_SCOPES: str = ("read:self read:creator read:post write:post read:media write:media "
                          "read:chat write:chat read:fan read:insights read:tracking_links write:tracking_links")
    FANVUE_INBOX_POLL_SECONDS: int = 120
    FANVUE_PPV_MIN_CENTS: int = 300
    FANVUE_PPV_MAX_CENTS: int = 5000
    FAN_DATA_RETENTION_DAYS: int = 90
    FANVUE_REPORT_WEEKDAY: int = 0  # Monday, in APP_TIMEZONE
    FANVUE_REPORT_HOUR: int = 9

    @field_validator("PUBLISHING_MODE")
    @classmethod
    def validate_publishing_mode(cls, v: str) -> str:
        if v not in ("off", "reminders", "dry_run", "live"):
            raise ValueError("PUBLISHING_MODE must be 'off', 'reminders', 'dry_run' or 'live'")
        return v

    @field_validator("TIKTOK_POST_MODE")
    @classmethod
    def validate_tiktok_post_mode(cls, v: str) -> str:
        if v not in ("inbox", "direct"):
            raise ValueError("TIKTOK_POST_MODE must be 'inbox' or 'direct'")
        return v

    @field_validator("NOTIFY_PROVIDER")
    @classmethod
    def validate_notify_provider(cls, v: str) -> str:
        if v not in ("none", "telegram", "ntfy", "pushover"):
            raise ValueError("NOTIFY_PROVIDER must be 'none', 'telegram', 'ntfy' or 'pushover'")
        return v

    @field_validator("PUBLIC_BASE_URL")
    @classmethod
    def validate_public_base_url(cls, v: Optional[str]) -> Optional[str]:
        if v in (None, ""):
            return None
        v = str(v).rstrip("/")
        if not v.startswith("https://"):
            raise ValueError("PUBLIC_BASE_URL must start with https://")
        return v

    @field_validator("PLANNER_RUN_HOUR", "PLANNER_LEAD_MINUTES")
    @classmethod
    def validate_non_negative_int(cls, v: int) -> int:
        if v < 0:
            raise ValueError("must be >= 0")
        return v

    @field_validator(
        "TOKEN_ENCRYPTION_KEY", "MEDIA_URL_SECRET", "INSTAGRAM_APP_ID", "INSTAGRAM_APP_SECRET", "INSTAGRAM_CONFIG_ID",
        "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
        "NTFY_TOPIC", "PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY",
        "FANVUE_CLIENT_ID", "FANVUE_CLIENT_SECRET",
        "DROPBOX_FOLDER_URL", "DROPBOX_APP_KEY", "DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN", mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, v):
        # `KEY=` (copied from .env.example, or blanked by tests) means "not configured"
        return None if isinstance(v, str) and v.strip() == "" else v

    @field_validator("FANVUE_SCOPES")
    @classmethod
    def validate_fanvue_scopes(cls, v: str) -> str:
        if "write:creator" in v.split():
            raise ValueError("FANVUE_SCOPES must not include write:creator (prices and payouts stay in Fanvue)")
        return " ".join(v.split())

    @field_validator("WORKER_INTERVAL_SECONDS", "FANVUE_INBOX_POLL_SECONDS", "FANVUE_PPV_MIN_CENTS", "FANVUE_PPV_MAX_CENTS",
                     "FAN_DATA_RETENTION_DAYS")
    @classmethod
    def validate_positive_int(cls, v: int) -> int:
        if v < 1:
            raise ValueError("must be >= 1")
        return v

    @field_validator("FANVUE_REPORT_WEEKDAY")
    @classmethod
    def validate_weekday(cls, v: int) -> int:
        if not 0 <= v <= 6:
            raise ValueError("FANVUE_REPORT_WEEKDAY must be 0 (Monday) to 6 (Sunday)")
        return v

    @field_validator("PLANNER_RUN_HOUR", "FANVUE_REPORT_HOUR")
    @classmethod
    def validate_hour(cls, v: int) -> int:
        if not 0 <= v <= 23:
            raise ValueError("must be 0-23")
        return v

    @model_validator(mode="after")
    def validate_ppv_range(self) -> "Settings":
        if self.FANVUE_PPV_MIN_CENTS > self.FANVUE_PPV_MAX_CENTS:
            raise ValueError("FANVUE_PPV_MIN_CENTS must be <= FANVUE_PPV_MAX_CENTS")
        return self

    @field_validator("MEDIA_SYNC_DIR", mode="before")
    @classmethod
    def _coerce_empty_sync_dir(cls, v):
        # Treat an explicitly-empty value as unset so the sync endpoint can
        # report MEDIA_SYNC_DIR not configured.
        if v is None:
            return None
        s = str(v).strip()
        if s == "" or s == ".":
            return None
        return Path(s)

    # Timezone for display (IANA zone name)
    APP_TIMEZONE: str = "UTC"

    # Optional Basic Auth for dashboard
    DASHBOARD_USERNAME: Optional[str] = None
    DASHBOARD_PASSWORD: Optional[SecretStr] = None

    # Rate limiting
    GENERATION_RATE_LIMIT_PER_MINUTE: int = 10
    UPLOAD_RATE_LIMIT_PER_MINUTE: int = 20

    @field_validator("APP_ENV")
    @classmethod
    def validate_env(cls, v: str) -> str:
        if v not in ("development", "production"):
            raise ValueError("APP_ENV must be 'development' or 'production'")
        return v

    @field_validator("LLM_PROVIDER")
    @classmethod
    def validate_provider(cls, v: str) -> str:
        if v not in ("auto", "anthropic", "mistral"):
            raise ValueError("LLM_PROVIDER must be 'auto', 'anthropic', or 'mistral'")
        return v

    @field_validator("CLAUDE_EFFORT")
    @classmethod
    def validate_effort(cls, v: str) -> str:
        if v not in ("low", "medium", "high"):
            raise ValueError("CLAUDE_EFFORT must be 'low', 'medium', or 'high'")
        return v

    @field_validator("APP_TIMEZONE")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        # Validate it's a valid IANA timezone
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(v)
        except Exception as e:
            raise ValueError(f"Invalid APP_TIMEZONE: {v}. Must be a valid IANA timezone.") from e
        return v

    @property
    def claude_configured(self) -> bool:
        """Check if Anthropic API key is configured."""
        return self.ANTHROPIC_API_KEY is not None and self.ANTHROPIC_API_KEY.get_secret_value() != ""

    @property
    def mistral_configured(self) -> bool:
        return self.MISTRAL_API_KEY is not None and self.MISTRAL_API_KEY.get_secret_value() != ""

    def production_problems(self) -> list[str]:
        """Reasons this configuration must not run with APP_ENV=production (the app is then public-facing)."""
        problems = []
        if not self.basic_auth_enabled:
            problems.append("DASHBOARD_USERNAME and DASHBOARD_PASSWORD must both be set (Basic auth is mandatory)")
        elif len(self.DASHBOARD_PASSWORD.get_secret_value()) < 12:
            problems.append("DASHBOARD_PASSWORD must be at least 12 characters")
        return problems

    @property
    def basic_auth_enabled(self) -> bool:
        """Check if basic auth is enabled (both username and password set)."""
        return (
            self.DASHBOARD_USERNAME is not None
            and self.DASHBOARD_USERNAME != ""
            and self.DASHBOARD_PASSWORD is not None
            and self.DASHBOARD_PASSWORD.get_secret_value() != ""
        )

    @property
    def notify_configured(self) -> bool:
        """True when the chosen provider has its credentials."""
        if self.NOTIFY_PROVIDER == "telegram":
            return self.TELEGRAM_BOT_TOKEN is not None and bool(self.TELEGRAM_CHAT_ID)
        if self.NOTIFY_PROVIDER == "ntfy":
            return self.NTFY_TOPIC is not None
        if self.NOTIFY_PROVIDER == "pushover":
            return self.PUSHOVER_APP_TOKEN is not None and self.PUSHOVER_USER_KEY is not None
        return False

    def quiet_weekday(self, weekday: int) -> bool:
        """weekday: Monday = 0."""
        return ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[weekday] in {p.strip() for p in self.NO_POST_WEEKDAYS.split(",")}

    def auto_approve(self, platform: str) -> bool:
        return platform in {p.strip() for p in self.AUTO_APPROVE_PLATFORMS.split(",")}

    def platform_enabled(self, platform: str) -> bool:
        return platform in {p.strip() for p in self.ENABLED_PLATFORMS.split(",")}

    @property
    def live_publishing_ready(self) -> bool:
        """Prerequisites for PUBLISHING_MODE=live (worker refuses without them, PLAN §2)."""
        return (
            self.PUBLIC_BASE_URL is not None
            and self.TOKEN_ENCRYPTION_KEY is not None
            and self.MEDIA_URL_SECRET is not None
        )


@lru_cache(maxsize=1)
def _env_settings() -> Settings:
    return Settings()


_OVERRIDES = {"engine": None, "at": 0.0, "value": {}}
_OVERRIDES_TTL = 5.0  # seconds: the worker (another process) picks up a Settings-page change within this time


def _studio_overrides() -> dict:
    """Values saved on the studio Settings page (table app_settings) win over .env. Only reads an engine that is
    already open (never creates one: get_engine() itself calls get_settings()); no table / no database = .env only."""
    import time

    from app import db as _db

    engine = _db._engine
    if engine is None:
        return {}
    c = _OVERRIDES
    if c["engine"] is engine and time.monotonic() - c["at"] < _OVERRIDES_TTL:
        return c["value"]
    try:
        from sqlalchemy import text

        from app.settings_spec import SECRET_KEYS, decode

        with engine.connect() as conn:
            rows = conn.execute(text("SELECT key, value FROM app_settings")).all()
        value = decode(rows)
        for key, stored in rows:  # API keys saved on the Settings page: Fernet-encrypted with TOKEN_ENCRYPTION_KEY
            if key in SECRET_KEYS:
                try:
                    from cryptography.fernet import Fernet

                    fernet = Fernet(_env_settings().TOKEN_ENCRYPTION_KEY.get_secret_value().encode())
                    value[key] = SecretStr(fernet.decrypt(json.loads(stored).encode()).decode())
                except Exception:  # no / wrong encryption key: fall back to the .env key
                    pass
    except Exception:  # table missing (migrations not run yet) or database unreachable
        value = {}
    c.update(engine=engine, at=time.monotonic(), value=value)
    return value


def get_settings() -> Settings:
    """Settings = .env (cached) with the studio Settings page values on top (re-read every few seconds)."""
    base = _env_settings()
    overrides = _studio_overrides()
    return base.model_copy(update=overrides) if overrides else base


def clear_settings_cache() -> None:
    """Clear the settings cache (tests, and right after the Settings page saves)."""
    _env_settings.cache_clear()
    _OVERRIDES["engine"] = None


get_settings.cache_clear = clear_settings_cache  # the old lru_cache API


def publishing_mode() -> str:
    """The one publishing switch (PLAN_PHASE2 rule 12).

    Every code path that could post checks the mode through this helper.
    """
    return get_settings().PUBLISHING_MODE