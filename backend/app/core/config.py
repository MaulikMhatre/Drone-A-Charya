from functools import lru_cache
from typing import List

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # App
    app_name: str = "Drone-A-Charya API"
    app_env: str = "development"
    api_v1_prefix: str = "/api/v1"
    log_level: str = "INFO"
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    # Auth (HS256 JWT compatibility + server-managed HttpOnly cookie sessions)
    auth_secret_key: str = ""
    auth_token_ttl_seconds: int = 3600
    session_cookie_name: str = "dac_session"
    csrf_cookie_name: str = "dac_csrf"
    session_ttl_seconds: int = 12 * 3600  # 12 hours default
    session_remember_ttl_seconds: int = 14 * 24 * 3600  # 14 days when remember_me=True
    session_cookie_secure: bool | None = None  # None = auto (True in production)
    session_cookie_samesite: str = "lax"
    session_cookie_domain: str | None = None
    password_reset_ttl_seconds: int = 3600  # 1 hour
    email_verification_ttl_seconds: int = 24 * 3600  # 24 hours
    auth_max_failed_logins: int = 5
    auth_lockout_seconds: int = 15 * 60  # 15 minutes
    auth_allow_self_registration: bool = True
    auth_require_email_verification_for_login: bool = False  # Set True when SMTP is configured in prod
    public_app_url: str = "http://localhost:3000"

    # Rate Limiting (Redis-backed with graceful local fallback for tests)
    rate_limit_enabled: bool = True
    rate_limit_login_per_minute: int = 15
    rate_limit_register_per_minute: int = 10
    rate_limit_reset_per_minute: int = 8

    # Email Delivery (optional SMTP; dev/test writes non-password link preview only in dev mode)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from_email: str = "noreply@drone-a-charya.local"
    smtp_use_tls: bool = True
    dev_expose_action_tokens: bool = False  # True ONLY in explicit local dev/test without SMTP

    # OIDC / SSO Extensibility (disabled until configured)
    oidc_enabled: bool = False
    oidc_provider_name: str = ""
    oidc_issuer_url: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_redirect_uri: str = ""

    # Internal tile upstream URLs for authenticated backend proxy
    titiler_internal_url: str = ""
    martin_internal_url: str = ""

    # Database
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/drone_acharya"

    # Redis / Celery
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/1"

    # Object Storage (MinIO / S3)
    s3_endpoint_url: str = "http://localhost:9000"
    s3_public_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_region: str = "us-east-1"
    s3_bucket_raw: str = "drone-raw"
    s3_bucket_cog: str = "drone-cog"
    s3_bucket_published: str = "drone-published"
    s3_presign_expiry_seconds: int = 3600

    # Stage 4 / Phase F: Versioned PMTiles Publication
    pmtiles_min_zoom: int = 12
    pmtiles_max_zoom: int = 20
    pmtiles_max_tiles: int = 5000

    # Multipart uploads
    multipart_part_size_bytes: int = 16 * 1024 * 1024  # 16 MB
    max_upload_size_bytes: int = 10 * 1024 * 1024 * 1024  # 10 GB

    # Worker scratch & Stage 1 validation
    worker_tmp_dir: str = "/tmp/drone_work"
    max_dsm_resolution_ratio: float = 2.0
    max_raster_dimension: int = 200_000

    # TiTiler
    titiler_public_url: str = "http://localhost:8080"

    # Stage 2: Martin Vector Tiles & ONNX Inference
    martin_public_url: str = "http://localhost:3001"
    onnx_model_path: str = "/app/models/alphacadastral_fp32.onnx"
    onnx_model_fallback_path: str = ""
    onnx_expected_sha256: str | None = None
    ai_tile_size: int = 512
    ai_tile_stride: int = 384
    ai_max_stitch_pixels: int = 36_000_000
    ai_rgb_normalization: str = "unit_scale"
    ai_dsm_normalization: str = "global_minmax"
    ai_max_tile_retries: int = 2
    # Configurable metric minimum polygon areas (m²); None falls back to pixel-count defaults
    ai_min_parcel_area_sqm: float | None = None
    ai_min_building_area_sqm: float | None = None
    ai_min_road_area_sqm: float | None = None

    # Multi-Source Reference Data Integration (Phase 1)
    reference_data_dir: str = ".."
    reference_max_geojson_bytes: int = 50 * 1024 * 1024  # 50 MiB
    reference_max_features_per_run: int = 50_000
    reference_max_tiles_per_run: int = 256
    reference_tile_clip_tolerance: int = 2  # Heuristic edge units (not conclusive clipping proof)
    reference_max_prop_bytes: int = 64 * 1024
    reference_max_prop_depth: int = 8

    # Multi-Source Reconciliation Engine (Phase 2)
    reconcile_algorithm_version: str = "reconcile_v1.0"
    reconcile_max_pairs_per_category: int = 10_000

    @field_validator("multipart_part_size_bytes")
    @classmethod
    def validate_part_size(cls, value: int) -> int:
        min_s3_part_size = 5 * 1024 * 1024
        if value < min_s3_part_size:
            raise ValueError("multipart_part_size_bytes must be at least 5 MiB for S3/MinIO")
        return value

    @property
    def cors_origin_list(self) -> List[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
