"""
app/core/config.py
──────────────────
Centralised configuration management via Pydantic BaseSettings.
All values can be overridden with environment variables or a .env file.
"""

from __future__ import annotations

import re
from decimal import Decimal
from functools import lru_cache
from typing import Annotated

import httpx
from pydantic import AfterValidator, Field, SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def validate_action_example_api_url(value: str) -> str:
    value = value.strip()
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("Invalid action example API URL") from None
    if url.scheme != "https" or not url.host or url.userinfo or "?" in value or "#" in value:
        raise ValueError("Action example API URL must be an HTTPS base URL without credentials, query or fragment")
    return str(url).rstrip("/")


class Settings(BaseSettings):
    """Application-wide settings loaded from environment / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Project meta ─────────────────────────────────────────────────────────
    APP_NAME: str = "SearchTrust V2.2 Backend"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False

    # ── SerpAPI ───────────────────────────────────────────────────────────────
    SERPAPI_KEY: str = Field(default="", description="SerpAPI key")
    SERPAPI_KEY_SECONDARY: str = Field(
        default="",
        description="Secondary SerpAPI key used after the primary key is unavailable",
    )
    SERPAPI_KEY_TERTIARY: str = Field(
        default="",
        description="Tertiary SerpAPI key used after the primary and secondary keys are unavailable",
    )
    SERPAPI_BASE_URL: str = "https://serpapi.com/search"
    V22_SERPAPI_QUOTA_BUFFER_MULTIPLIER: Decimal = Field(default=Decimal("1.5"), ge=1, le=5)
    SERPAPI_LOCATIONS_URL: str = "https://serpapi.com/locations.json"
    # v13 identity discovery only; never enables the legacy preflight path.
    V22_IDENTITY_GBP_INCREMENTAL_ENABLED: bool = False

    # ── Site collection ───────────────────────────────────────────────────────
    FIRECRAWL_API_KEY: str = Field(default="")
    FIRECRAWL_API_URL: str = Field(default="https://api.firecrawl.dev/v2")

    # ── V2.2 task event streaming ─────────────────────────────────────────────
    TASK_STREAM_TIMEOUT: Annotated[int, Field(ge=60, le=3600)] = Field(default=1260)
    TASK_STREAM_HEARTBEAT_INTERVAL: Annotated[int, Field(ge=5, le=60)] = Field(default=20)

    # ── v2.2 durable jobs ────────────────────────────────────────────────────
    # Empty connection/auth values leave public liveness available while the
    # optional durable runtime stays disabled.
    V22_ANALYZE_ENABLED: bool = False
    V22_VERIFIED_ANALYSIS_ENABLED: bool = False
    V22_CAPABILITY_EXECUTION_ENABLED: bool = False
    V22_CAPABILITY_INTAKE_ENABLED: bool = False
    V22_COMPARISONS_ENABLED: bool = False
    V22_FIRST_SERVICE_DISCOVERY_ENABLED: bool = False
    V22_GSC_SYNC_ENABLED: bool = False
    V22_COMPARISON_COLLECTIONS_ENABLED: bool = False
    V22_GA4_COMPARISON_COLLECTIONS_ENABLED: bool = False
    V22_GA4_SESSION_SNAPSHOT_READING_ENABLED: bool = False
    V22_PAGE_CHECKS_ENABLED: bool = False
    V22_REVIEW_EVIDENCE_WORKSPACE_ENABLED: bool = False
    V22_REVIEW_DECISIONS_WORKSPACE_ENABLED: bool = False
    V22_REVIEW_GENERATION_ENABLED: bool = False
    V22_MULTI_ROUND_REVIEWS_ENABLED: bool = False
    V22_GA4_SYNC_ENABLED: bool = False
    V22_GBP_SYNC_ENABLED: bool = False
    V22_GOOGLE_BROKER_ORIGIN: str = ""
    V22_GOOGLE_BROKER_SECRET: SecretStr = Field(default="", repr=False)
    V22_REDIS_URL: SecretStr = Field(default="", repr=False)
    V22_REDIS_PREFIX: str = Field(default="searchtrust:v22", min_length=1, max_length=100)
    V22_IMPLEMENTATION_ATTACHMENT_CLEANUP_ENABLED: bool = False
    V22_QUEUE_NAME: str = Field(default="searchtrust:v22:queue", min_length=1, max_length=100)
    V22_INTERNAL_API_TOKEN: SecretStr = Field(default="", repr=False)
    V22_CALLBACK_URL: str = Field(default="")
    V22_CALLBACK_SECRET: SecretStr = Field(default="", repr=False)
    V22_DIFY_API_KEY: SecretStr = Field(default="", repr=False)
    V22_DIFY_API_URL: str = Field(default="https://api.dify.ai/v1")
    V22_DIFY_COPY_MODEL_VERSION: str = Field(
        default="dify-controlled-copy-v1",
        min_length=1,
        max_length=120,
    )
    V22_DIFY_TIMEOUT_SECONDS: Annotated[int, Field(ge=10, le=600)] = 180
    V22_SUPABASE_URL: str = Field(default="")
    V22_SUPABASE_SERVICE_ROLE_KEY: SecretStr = Field(default="", repr=False)
    V22_RESULT_PERSISTENCE_TIMEOUT_SECONDS: Annotated[int, Field(ge=5, le=120)] = 30
    V22_FREEZE_ARCHIVE_KEY: SecretStr = Field(default="", repr=False)
    V22_FREEZE_ARCHIVE_WRITE: bool = False
    V22_FREEZE_SERIALIZE_BYTES: Annotated[int, Field(ge=0)] = 8_000_000
    V22_CAPABILITY_FREEZE_MAX_INPUT_BYTES: Annotated[int, Field(ge=1)] = 40_000_000
    V22_CALLBACK_CLOCK_SKEW_SECONDS: Annotated[int, Field(ge=30, le=900)] = 300
    V22_CALLBACK_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=30)] = 5
    V22_JOB_MAX_ATTEMPTS: Annotated[int, Field(ge=1, le=10)] = 3
    V22_WORKER_CONCURRENCY: Annotated[int, Field(ge=1, le=100)] = 5
    V22_JOB_TIMEOUT_SECONDS: Annotated[int, Field(ge=60, le=7200)] = 1200
    V22_JOB_STATE_TTL_SECONDS: Annotated[int, Field(ge=3600, le=2592000)] = 604800
    V22_JOB_HEARTBEAT_SECONDS: Annotated[int, Field(ge=5, le=300)] = 30
    V22_JOB_STALE_SECONDS: Annotated[int, Field(ge=30, le=3600)] = 180
    V22_JOB_LEASE_SECONDS: Annotated[int, Field(ge=30, le=600)] = 180
    V22_PROVIDER_CIRCUIT_FAILURE_THRESHOLD: Annotated[int, Field(ge=1, le=20)] = 5
    V22_PROVIDER_CIRCUIT_WINDOW_SECONDS: Annotated[int, Field(ge=10, le=600)] = 60

    # ── v2.2 internal provider pricing ───────────────────────────
    # Prices are integer microdollars and are telemetry only. Missing means
    # explicitly unknown; it must never be interpreted as a known zero cost.
    V22_TARGET_KEYWORDS_ENABLED: bool = False
    V22_GBP_COMPARISON_ENABLED: bool = False
    V22_CUSTOMER_GBP_REVIEWS_ENABLED: bool = False
    V26_ACCOUNT_IDS: str = ""
    V22_CUSTOMER_NARRATIVE_ENABLED: bool = False
    V22_LANDING_PAGE_COMPARISON_ENABLED: bool = False
    V22_COMPARISON_REASONS_ENABLED: bool = False
    V22_LOCAL_ENTITY_COVERAGE_ENABLED: bool = False
    V22_ACTION_EXAMPLE_COPY_ENABLED: bool = False
    V22_ACTION_EXAMPLE_API_URL: Annotated[str, AfterValidator(validate_action_example_api_url)] = "https://api.openai.com/v1"
    V22_ACTION_EXAMPLE_MODEL: str = Field(default="gpt-6-luna", min_length=1)
    V22_ACTION_EXAMPLE_REASONING_EFFORT: str = ""
    OPENAI_API_KEY: SecretStr = Field(default="", repr=False)
    V22_COST_PRICING_REVISION: Annotated[int, Field(ge=1, le=1_000_000)] = 1
    V22_COST_SERPAPI_REQUEST_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_FIRECRAWL_REQUEST_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_JINA_REQUEST_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_PAGESPEED_REQUEST_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_GSC_REQUEST_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_GA4_REQUEST_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_GBP_REQUEST_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_DIFY_REQUEST_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_DIFY_INPUT_MTOK_USD_MICROS: Annotated[int | None, Field(ge=0)] = None
    V22_COST_DIFY_OUTPUT_MTOK_USD_MICROS: Annotated[int | None, Field(ge=0)] = None

    # ── v2.2 preflight ──────────────────────────────────────────────────────
    V22_PREFLIGHT_ENABLED: bool = False
    V22_PREFLIGHT_CACHE_TTL_SECONDS: Annotated[int, Field(ge=60, le=3600)] = 900
    V22_PREFLIGHT_CONNECT_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=30)] = 5
    V22_PREFLIGHT_READ_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=60)] = 10
    V22_PREFLIGHT_TOTAL_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=120)] = 15
    V22_PREFLIGHT_MAX_REDIRECTS: Annotated[int, Field(ge=0, le=10)] = 3
    V22_PREFLIGHT_MAX_RESPONSE_BYTES: Annotated[int, Field(ge=65536, le=10_000_000)] = 2_000_000
    PAGESPEED_API_KEY: SecretStr = Field(default="", repr=False)

    # ── v2.2 site inventory ─────────────────────────────────────────────────
    V22_SITE_INVENTORY_CONCURRENCY: Annotated[int, Field(ge=1, le=20)] = 10
    V22_SITE_INVENTORY_REQUESTS_PER_SECOND: Annotated[int, Field(ge=1, le=20)] = 5
    V22_SITE_INVENTORY_CONNECT_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=30)] = 5
    V22_SITE_INVENTORY_READ_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=60)] = 15
    V22_SITE_INVENTORY_TOTAL_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=120)] = 30
    V22_SITE_INVENTORY_MAX_REDIRECTS: Annotated[int, Field(ge=0, le=10)] = 5
    V22_SITE_INVENTORY_STRUCTURAL_BYTES: Annotated[int, Field(ge=65_536, le=1_000_000)] = 256_000
    V22_SITE_INVENTORY_DEEP_BYTES: Annotated[int, Field(ge=262_144, le=5_000_000)] = 2_000_000
    V22_SITE_INVENTORY_SITEMAP_BYTES: Annotated[int, Field(ge=65_536, le=5_000_000)] = 2_000_000
    V22_SITE_INVENTORY_SITEMAP_DECOMPRESSED_BYTES: Annotated[
        int, Field(ge=262_144, le=50_000_000)
    ] = 10_000_000
    V22_SITE_INVENTORY_SITEMAP_INDEX_DEPTH: Annotated[int, Field(ge=0, le=5)] = 2
    V22_SITE_INVENTORY_SITEMAP_FILES: Annotated[int, Field(ge=1, le=100)] = 20
    V22_SITE_INVENTORY_BATCH_SIZE: Annotated[int, Field(ge=1, le=100)] = 25
    V22_SITE_INVENTORY_FIRECRAWL_ENABLED: bool = True
    V22_SITE_RENDER_FALLBACK_ENABLED: bool = False

    # ── v2.2 SERP market ───────────────────────────────────────────────────
    V22_SERP_MARKET_CONNECT_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=30)] = 5
    V22_SERP_MARKET_READ_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=60)] = 30
    V22_SERP_MARKET_TOTAL_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=120)] = 45
    V22_SERP_MARKET_MAX_RESPONSE_BYTES: Annotated[
        int, Field(ge=65_536, le=5_000_000)
    ] = 2_000_000

    # ── v2.2 competitor discovery and public collection ────────────────────
    V22_LOCAL_GRID_ENABLED: bool = False
    V22_COMPETITOR_DISCOVERY_ENABLED: bool = False
    V22_COMPETITOR_MARKET_TTL_SECONDS: Annotated[int, Field(ge=60, le=86_400)] = 86_400
    V22_COMPETITOR_STATE_TTL_SECONDS: Annotated[int, Field(ge=3600, le=604_800)] = 604_800
    V22_COMPETITOR_CONNECT_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=30)] = 5
    V22_COMPETITOR_READ_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=60)] = 30
    V22_COMPETITOR_TOTAL_TIMEOUT_SECONDS: Annotated[int, Field(ge=1, le=120)] = 45
    V22_COMPETITOR_MAX_RESPONSE_BYTES: Annotated[
        int, Field(ge=65_536, le=5_000_000)
    ] = 2_000_000

    # ── CORS ──────────────────────────────────────────────────────────────────
    CORS_ORIGINS: list[str] = Field(
        default=[
            "https://trysearchtrust.com",
            "https://www.trysearchtrust.com",
        ],
    )

    # ── Validators ────────────────────────────────────────────────────────────
    @field_validator("V22_FREEZE_ARCHIVE_WRITE")
    @classmethod
    def require_archive_key(cls, enabled: bool, info: ValidationInfo) -> bool:
        secret = info.data.get("V22_FREEZE_ARCHIVE_KEY")
        if enabled and (not secret or not re.fullmatch("[0-9a-f]{64}", secret.get_secret_value())):
            raise ValueError("Archived writes require a dedicated 32-byte lowercase hex key")
        return enabled

    @field_validator(
        "V22_CALLBACK_URL",
        "V22_DIFY_API_URL",
        mode="before",
    )
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        return str(v).rstrip("/")


def v22_verified_execution_ready(configured: Settings) -> bool:
    """One acceptance predicate shared by the API and Verified Worker."""

    callback_secret = configured.V22_CALLBACK_SECRET
    secret = (
        callback_secret.get_secret_value()
        if isinstance(callback_secret, SecretStr)
        else str(callback_secret)
    )
    return bool(
        configured.V22_VERIFIED_ANALYSIS_ENABLED
        and configured.V22_CALLBACK_URL
        and secret
    )


def v22_capability_execution_ready(configured: Settings) -> bool:
    """Separate, default-closed frozen-input worker; not paid intake readiness."""
    return bool(configured.V22_CAPABILITY_EXECUTION_ENABLED and configured.V22_SUPABASE_URL
        and configured.V22_SUPABASE_SERVICE_ROLE_KEY.get_secret_value()
        and configured.V22_CALLBACK_URL and configured.V22_CALLBACK_SECRET.get_secret_value())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings: Settings = get_settings()
