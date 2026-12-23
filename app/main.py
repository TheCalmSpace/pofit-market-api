from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware

from app.models import HealthResponse

from app.routers import (
    alpha,
    daily_top_picks,
    financial_history,
    financials,
    historical,
    internal,
    metrics,
    quote,
    radar,
    score,
    search,
    subscription,
)

from app.scheduler import start_scheduler, shutdown_scheduler, automation_status


API_VERSION = "1.0.0"


@asynccontextmanager
async def lifespan(app: FastAPI):
    start_scheduler()
    try:
        yield
    finally:
        shutdown_scheduler()


def create_app() -> FastAPI:

    application = FastAPI(
        title="POFIT Market API",
        description="Market data API for the POFIT stock analysis platform.",
        version=API_VERSION,
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    application.include_router(
        quote.router
    )

    application.include_router(
        search.router
    )

    application.include_router(
        historical.router
    )

    application.include_router(
        financials.router
    )

    application.include_router(
        financial_history.router
    )

    application.include_router(
        internal.router
    )

    application.include_router(
        metrics.router
    )

    application.include_router(
        score.router
    )

    application.include_router(
        daily_top_picks.router
    )

    application.include_router(
        subscription.router
    )

    application.include_router(
        radar.router
    )

    from app.routers import alpha

    application.include_router(
        alpha.router
    )

    @application.get(
        "/",
        response_model=HealthResponse,
        tags=["Health"],
    )
    def health_check() -> HealthResponse:

        return HealthResponse(
            status="POFIT Market API is running",
            version=API_VERSION,
        )

    @application.get("/health/automation", tags=["Health"])
    def automation_health(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return automation_status()

    return application


app = create_app()