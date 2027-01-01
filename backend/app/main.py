import os

# Prevent OpenBLAS from pre-allocating excessive virtual memory on Windows
# when geoalchemy2/shapely load numpy.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging

settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("Starting Drone-A-Charya API", extra={"env": settings.app_env})
    if settings.app_env.lower() == "production":
        if not settings.auth_secret_key or len(settings.auth_secret_key) < 32:
            logger.warning(
                "Production startup check: AUTH_SECRET_KEY is missing or shorter than 32 bytes; "
                "authenticated endpoints will fail closed (503)."
            )
        if "*" in settings.cors_origin_list:
            logger.warning(
                "Production startup check: wildcard '*' CORS origin configured with credentials enabled."
            )
    yield
    logger.info("Shutting down Drone-A-Charya API")


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-CSRF-Token",
            "Range",
            "Accept",
            "X-Requested-With",
        ],
        expose_headers=["ETag", "Content-Range", "Accept-Ranges", "Content-Length", "Retry-After"],
    )

    @app.middleware("http")
    async def security_headers_middleware(request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), camera=(), microphone=()")
        if request.url.path.startswith(f"{settings.api_v1_prefix}/auth") or request.url.path.startswith(
            f"{settings.api_v1_prefix}/admin"
        ):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        if settings.app_env.lower() == "production":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    register_exception_handlers(app)
    app.include_router(api_router, prefix=settings.api_v1_prefix)

    @app.get("/health", tags=["health"])
    def health_check() -> dict[str, str]:
        return {"status": "ok", "service": settings.app_name}

    @app.get("/ready", tags=["health"])
    def readiness_check():
        from fastapi.responses import JSONResponse
        from sqlalchemy import text
        from app.db.session import SessionLocal

        checks: dict[str, str] = {}
        try:
            with SessionLocal() as db:
                db.execute(text("SELECT 1"))
            checks["database"] = "ok"
        except Exception as exc:
            logger.warning("Readiness DB check failed", extra={"error": str(exc)})
            checks["database"] = "unavailable"

        overall_ok = all(value == "ok" for value in checks.values())
        return JSONResponse(
            status_code=200 if overall_ok else 503,
            content={"status": "ready" if overall_ok else "degraded", "checks": checks},
        )

    return app


app = create_app()
