import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1.router import api_router
from app.core.config import Settings, get_settings
from app.core.constants import (
    PROCESS_TIME_HEADER,
    REQUEST_ID_HEADER,
    AppEnv,
)
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware
from app.core.openapi import configure_openapi
from app.db.session import create_database_engine
from app.services.cache import create_redis_client

logger = logging.getLogger(__name__)


def create_lifespan(
    explicit_settings: Settings | None = None,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings = explicit_settings or get_settings()
        configure_logging(
            log_level=settings.log_level,
            log_format=settings.log_format,
        )
        engine = create_database_engine(settings.database_url.get_secret_value())
        app.state.session_factory = async_sessionmaker(engine, expire_on_commit=False)
        redis_client = (
            create_redis_client(settings.redis_url) if settings.redis_url else None
        )
        app.state.redis_client = redis_client
        try:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            logger.info(
                "Application started (env=%s, redis_enabled=%s)",
                settings.app_env,
                redis_client is not None,
            )
            yield
        finally:
            if redis_client is not None:
                await redis_client.aclose()
            await engine.dispose()
            logger.info("Application shut down")

    return lifespan


lifespan = create_lifespan()


def create_app(settings: Settings | None = None) -> FastAPI:
    active_settings = settings or get_settings()
    is_production = active_settings.app_env == AppEnv.PRODUCTION

    application = FastAPI(
        title=active_settings.app_name,
        version=active_settings.app_version,
        lifespan=create_lifespan(settings),
        docs_url=None if is_production else "/docs",
        redoc_url=None if is_production else "/redoc",
        openapi_url=None if is_production else "/openapi.json",
        swagger_ui_parameters={"persistAuthorization": True},
    )

    # Outer CORSMiddleware wraps RequestContextMiddleware so all API responses
    # (including 500 errors) receive CORS, X-Request-ID, and X-Process-Time headers.
    application.add_middleware(RequestContextMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=active_settings.cors_origins,
        allow_credentials=active_settings.cors_allow_credentials,
        allow_methods=active_settings.cors_allow_methods,
        allow_headers=active_settings.cors_allow_headers,
        expose_headers=[REQUEST_ID_HEADER, PROCESS_TIME_HEADER],
    )

    register_exception_handlers(application)
    application.include_router(api_router, prefix="/api/v1")
    configure_openapi(application)
    return application


app = create_app()
