import asyncio
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
import random
import string
import time

import database
from database import init_db, close_db
from cache import init_cache, close_cache
from logger_config import setup_logger
from routers import (
    questions,
    quizzes,
    session_answers,
    sessions,
    organizations,
    forms,
    form_definitions,
)

logger = setup_logger()

COMPRESS_MIN_THRESHOLD = 1000  # if more than 1000 bytes (~1KB), compress

# How many requests each worker works on at once; the rest wait their turn. Without a limit,
# when a whole hall presses End Test together a worker juggles hundreds of requests and
# finishes all of them late. Keep it below redis_max_connections (10).
MAX_REQUESTS_AT_ONCE = 8


async def wait_for_a_turn(request: Request):
    """Holds a turn only while the endpoint runs, not while the body arrives or the response
    is sent, so a student on a slow connection doesn't hold up the others."""
    async with request.app.state.turns:
        yield


@asynccontextmanager
async def lifespan(app):
    app.state.turns = asyncio.Semaphore(MAX_REQUESTS_AT_ONCE)
    init_db()
    # Verify connectivity — fail fast on bad credentials/DNS/network
    await database._client.admin.command("ping")
    # Best-effort Redis init with a bounded connection deadline
    await init_cache()
    yield
    await close_cache()
    await close_db()


def create_app():
    app = FastAPI(lifespan=lifespan)

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        """
        Intercepts all http requests and logs their details like
        path, method, IP, device, time taken by request etc.

        Each request is assigned a random id (rid) which is used
        to track the request in logs.
        """
        # random id for request so that we can track it in logs
        idem = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        logger.info(
            f"rid={idem} start request path={request.url.path} method={request.method} "
            f"ip={request.headers.get('x-forwarded-for')} device={request.headers.get('user-agent')}"
        )
        start_time = time.time()
        response = await call_next(request)
        process_time = (time.time() - start_time) * 1000
        formatted_process_time = "{0:.2f}".format(process_time)
        logger.info(
            f"rid={idem} completed_in={formatted_process_time}ms status_code={response.status_code}"
        )

        return response

    origins = [
        "http://localhost:8080",
        "http://localhost:8081",
        "https://staging-quiz.avantifellows.org",
        "https://quiz.avantifellows.org",
        "http://localhost:3000",
        "https://staging-gurukul.avantifellows.org",
        "https://gurukul.avantifellows.org",
    ]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.add_middleware(
        GZipMiddleware,
        minimum_size=COMPRESS_MIN_THRESHOLD,
    )

    for router in (
        questions.router,
        quizzes.router,
        forms.router,
        form_definitions.router,
        sessions.router,
        session_answers.router,
        organizations.router,
    ):
        app.include_router(router, dependencies=[Depends(wait_for_a_turn)])

    @app.get("/health", tags=["Health"])
    async def health_check():
        """Lightweight health check endpoint for ALB."""
        return {"status": "healthy"}

    return app


app = create_app()
