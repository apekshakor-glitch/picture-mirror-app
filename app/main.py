"""Main FastAPI application entrypoint for DaRI AI Picture Mirror.

Initializes the application lifecycle, middleware, error handlers, and routers.
Designed for execution on AWS ECS Fargate behind an Application Load Balancer.
"""

from contextlib import asynccontextmanager
import logging
import os
from typing import AsyncGenerator

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from app.api.routes.ai import router as ai_router
from app.api.routes.auth import router as auth_router
from app.api.routes.challenges import router as challenges_router
from app.api.routes.health import router as health_router
from app.api.routes.pictures import router as pictures_router
from app.api.routes.players import router as players_router
from app.api.routes.tournaments import router as tournaments_router
from app.core.config import Settings, get_settings
from app.core.logging import setup_logging
from app.core.security import get_current_player, is_verified_founder_admin
from app.db.session import engine, get_db

# Initialize settings and logging
settings = get_settings()
logger = setup_logging(settings.LOG_LEVEL)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan context manager handling startup and shutdown events."""
    # Startup phase
    logger.info("Starting %s in [%s] environment", settings.APP_NAME, settings.APP_ENV)
    logger.info("Configured target S3 bucket: %s (Region: %s)", settings.S3_BUCKET_NAME, settings.AWS_REGION)
    logger.info("Configured database target: %s", settings.get_safe_database_uri_for_logging())
    logger.info("Swagger documentation available at /docs")

    yield

    # Shutdown phase
    logger.info("Shutting down %s gracefully...", settings.APP_NAME)
    engine.dispose()
    logger.info("Database connection pools closed cleanly.")


def create_application() -> FastAPI:
    """Application factory for DaRI AI Picture Mirror backend."""
    is_production = (settings.APP_ENV or "").strip().lower() == "production"
    app = FastAPI(
        title=settings.APP_NAME,
        description=(
            "Production-ready FastAPI backend skeleton for DaRI AI Picture Mirror. "
            "Integrates with AWS ECS Fargate, private RDS PostgreSQL, and private Amazon S3."
        ),
        version="0.1.0",
        docs_url=None if is_production else "/docs",
        redoc_url=None if is_production else "/redoc",
        openapi_url=None if is_production else "/openapi.json",
        lifespan=lifespan,
    )

    # CORS Middleware configuration (never use wildcard origins in production)
    configured_origins = [o.strip() for o in settings.CORS_ORIGINS if o.strip()] if settings.CORS_ORIGINS else []
    if is_production:
        cors_origins = [o for o in configured_origins if o != "*"] or ["https://dariai.in"]
    else:
        cors_origins = configured_origins or [
            "http://localhost:8000",
            "http://127.0.0.1:8000",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # Prevent browser caching of the root HTML page to guarantee fresh frontend deployments
    @app.middleware("http")
    async def add_cache_control_header(request: Request, call_next):
        response = await call_next(request)
        if request.url.path in ("/", "/index.html"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # Global Exception Handler to prevent leakage of internal tracebacks or secrets
    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "Unhandled server exception on %s %s: %s",
            request.method,
            request.url.path,
            type(exc).__name__,
            exc_info=True,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error"},
        )

    # Register API routers
    app.include_router(health_router)
    app.include_router(challenges_router)
    app.include_router(pictures_router)
    app.include_router(auth_router)
    app.include_router(ai_router)
    app.include_router(players_router)
    app.include_router(tournaments_router)

    @app.get("/auth/google")
    def auth_google_redirect():
        """Graceful redirect for OAuth flows back to the application root."""
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/", status_code=302)

    # Mount static files for the Arcade Web App
    # Resolves www relative to project root
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    www_dir = os.path.join(base_dir, "www")

    @app.api_route("/privacy-policy", methods=["GET", "HEAD"], include_in_schema=False)
    def privacy_policy_page():
        """Serve the public Privacy Policy page without requiring authentication."""
        return FileResponse(os.path.join(www_dir, "privacy-policy.html"))

    @app.api_route("/terms-of-service", methods=["GET", "HEAD"], include_in_schema=False)
    def terms_of_service_page():
        """Serve the public Terms of Service page without requiring authentication."""
        return FileResponse(os.path.join(www_dir, "terms-of-service.html"))

    @app.api_route("/challenges.html", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/challenges", methods=["GET", "HEAD"], include_in_schema=False)
    def vault_page(
        request: Request,
        db: Session = Depends(get_db),
        app_settings: Settings = Depends(get_settings),
    ):
        """Serve the Vault page strictly to the verified founder administrator."""
        try:
            current_player = get_current_player(request, db=db, settings=app_settings)
        except HTTPException as exc:
            denied_html = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>DaRI AI — Sign In Required</title></head>"
                "<body style='background:#16110a;color:#f6ead2;font-family:sans-serif;padding:48px;text-align:center;'>"
                "<h1>Authentication Required</h1>"
                "<p>Vault access requires signing in with the verified DaRI AI founder account.</p>"
                "<p><a href='/' style='color:#d89d3a;'>&larr; Back to DaRI AI</a></p>"
                "</body></html>"
            )
            return HTMLResponse(
                content=denied_html,
                status_code=exc.status_code,
                headers={"Cache-Control": "no-store, private"},
            )

        if not is_verified_founder_admin(current_player, app_settings):
            forbidden_html = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>DaRI AI — Access Denied</title></head>"
                "<body style='background:#16110a;color:#f6ead2;font-family:sans-serif;padding:48px;text-align:center;'>"
                "<h1>403 — Access Denied</h1>"
                "<p>Permission denied: Vault is restricted exclusively to the verified DaRI AI founder administrator.</p>"
                "<p><a href='/' style='color:#d89d3a;'>&larr; Back to DaRI AI</a></p>"
                "</body></html>"
            )
            return HTMLResponse(
                content=forbidden_html,
                status_code=status.HTTP_403_FORBIDDEN,
                headers={"Cache-Control": "no-store, private"},
            )

        return FileResponse(
            os.path.join(www_dir, "challenges.html"),
            media_type="text/html",
            headers={"Cache-Control": "no-store, private"},
        )

    if os.path.exists(www_dir):
        app.mount("/", StaticFiles(directory=www_dir, html=True), name="static")
        logger.info("Mounted static web arcade from %s to /", www_dir)
    else:
        logger.warning("Static www directory not found at %s", www_dir)

    return app


app = create_application()
