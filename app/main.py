import asyncio
from contextlib import asynccontextmanager
import logging
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from .actions import router as actions, MEETINGS, timezone
from .chat import router as chat
from .config import settings
from .storage import initialize, database

log = logging.getLogger("assistant")


@asynccontextmanager
async def lifespan(app):
    if settings.zapier_mcp_url:
        # HTTPX logs full request URLs at INFO, including Zapier's query token.
        logging.getLogger("httpx").setLevel(logging.WARNING)
    if not settings.ai_origins or any(
        urlsplit(origin).scheme not in {"http", "https"} or not urlsplit(origin).hostname
        or urlsplit(origin).path or urlsplit(origin).username or urlsplit(origin).query
        or urlsplit(origin).fragment
        for origin in settings.ai_origins
    ):
        raise RuntimeError("AI_ORIGINS must contain exact HTTP or HTTPS origins.")
    initialize()
    timezone(settings.calendar_zone)
    if settings.calendar_open_hour >= settings.calendar_close_hour:
        raise RuntimeError("Calendar opening hour must precede closing hour.")
    if any(kind not in MEETINGS or not 15 <= value <= 180
           for kind, value in settings.calendar_durations.items()):
        raise RuntimeError("Invalid calendar duration configuration.")
    if not settings.ai_demo:
        if not settings.openai_api_key or not settings.ai_model.startswith("openai:"):
            raise RuntimeError("Live mode requires an OpenAI model and API key.")
        with database() as db:
            if db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0:
                raise RuntimeError("Index the reviewed public knowledge base before starting live mode.")
        import tiktoken

        await asyncio.to_thread(tiktoken.get_encoding, "o200k_base")
    async with httpx.AsyncClient(timeout=10) as client:
        app.state.http = client
        yield


class LimitBody:
    limit = 16_384

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        chunks = bytearray()
        request = Request(scope, receive)
        try:
            async for chunk in request.stream():
                if len(chunks) + len(chunk) > self.limit:
                    await JSONResponse({"detail": "Request body is too large."}, status_code=413)(scope, receive, send)
                    return
                chunks.extend(chunk)
        except ClientDisconnect:
            return

        async def replay():
            if chunks is None:
                return await receive()
            return consume()

        def consume():
            nonlocal chunks
            event = {"type": "http.request", "body": bytes(chunks), "more_body": False}
            chunks = None
            return event

        await self.app(scope, replay, send)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(LimitBody)
app.add_middleware(
    CORSMiddleware, allow_origins=settings.ai_origins, allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Session"], expose_headers=["X-Session", "Retry-After"],
)


@app.exception_handler(RequestValidationError)
async def bad_input(request, error):
    log.info("validation_rejected")
    return JSONResponse({"detail": "Check the required fields and length limits."}, status_code=422)


@app.get("/api/v1/health")
async def health():
    return {"status": "ok", "mode": "demo" if settings.ai_demo else "live"}


app.include_router(chat, prefix="/api/v1")
app.include_router(actions, prefix="/api/v1")
