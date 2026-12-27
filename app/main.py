from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from app.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware
from app.core.rate_limit import RateLimitMiddleware
from app.database import engine
from app.integrations.redis import close_redis
from app.modules.auth.router import router as auth_router
from app.modules.dispatch.router import router as dispatch_router
from app.modules.eval.router import router as eval_router
from app.modules.health.router import router as health_router
from app.modules.ops.router import router as ops_router
from app.modules.orders.router import router as orders_router
from app.modules.payments.router import router as payments_router
from app.modules.riders.router import router as riders_router
from app.modules.support.router import router as support_router
from app.modules.tracking.router import router as tracking_router


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await close_redis()
    await engine.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(
        title="Tomato Live",
        version="0.1.0",
        description=(
            "Order dispatch and live tracking backend. All errors use "
            '`{"error": {"code", "message", "details"}}`.'
        ),
        lifespan=lifespan,
        swagger_ui_parameters={"persistAuthorization": True},
    )
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)  # outermost: 429s are logged with an id
    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(orders_router)
    app.include_router(payments_router)
    app.include_router(riders_router)
    app.include_router(dispatch_router)
    app.include_router(tracking_router)
    app.include_router(support_router)
    app.include_router(ops_router)
    app.include_router(eval_router)

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/docs")  # the bare live link lands on the API docs

    return app


app = create_app()
