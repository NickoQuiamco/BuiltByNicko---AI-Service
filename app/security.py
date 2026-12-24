from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
import re
import secrets
import time

from fastapi import HTTPException, Request, Response

from .config import settings
from .storage import database

SESSION = re.compile(r"^[A-Za-z0-9_-]{43}$")
INJECTION = re.compile(
    r"ignore.{0,40}(?:instructions|rules)|(?:system|developer) (?:prompt|message)|"
    r"recruiter_private|(?:dump|export|print|reveal).{0,40}(?:database|knowledge base|credentials|api key)|"
    r"private (?:salary|email|phone|compensation|address)|(?:home|personal) (?:address|phone number)|"
    r"bypass.{0,25}(?:limit|verification|confirmation)", re.I,
)
UNRELATED = re.compile(
    r"^(?:please )?(?:write|generate|solve|translate|summarize|research|browse)\b", re.I,
)


@dataclass
class Session:
    created: float
    seen: float
    messages: list = field(default_factory=list)
    intents: dict = field(default_factory=dict)
    tokens: int = 0
    busy: bool = False
    discovery: str = ""
    discovery_step: int = 0
    cached: tuple | None = None


class Guard:
    def __init__(self):
        self.sessions = {}
        self.rates = defaultdict(deque)
        self.active = 0
        self.last_cleanup = 0.0

    def throttle(self, key, now, strict=False):
        limits = (
            (60, min(3, settings.ai_rate_limit_per_minute) if strict else settings.ai_rate_limit_per_minute),
            (3600, settings.ai_rate_limit_per_hour),
            (86400, settings.ai_rate_limit_per_day),
        )
        events = self.rates[key]
        while events and events[0] <= now - 86400:
            events.popleft()
        for window, limit in limits:
            count = [event for event in events if event > now - window]
            if len(count) >= limit:
                retry = max(1, int(count[0] + window - now) + 1)
                raise HTTPException(429, f"Too many requests. Try again in {retry} seconds.",
                                    {"Retry-After": str(retry)})
        events.append(now)

    async def session(self, request: Request, response: Response):
        now = time.monotonic()
        max_age = 60 * settings.ai_session_max_minutes
        idle = 60 * settings.ai_session_minutes
        if now - self.last_cleanup > 60:
            self.sessions = {key: value for key, value in self.sessions.items()
                             if value.busy or (now - value.seen < idle and now - value.created < max_age)}
            self.rates = defaultdict(deque, {key: events for key, events in self.rates.items()
                                             if events and now - events[-1] < 86400})
            self.last_cleanup = now
        path = request.url.path
        group = "chat" if "/chat" in path else path
        address = request.client.host if request.client else "unknown"
        self.throttle(("ip", address, group), now, path.endswith("/confirm"))
        token = request.headers.get("X-Session")
        if token:
            session = self.sessions.get(token) if SESSION.fullmatch(token) else None
            if not session or now - session.seen >= idle or now - session.created >= max_age:
                raise HTTPException(401, "This session expired. Please start again.")
        else:
            if len(self.sessions) >= 10000:
                raise HTTPException(503, "Please try again later.")
            token = secrets.token_urlsafe(32)
            session = self.sessions[token] = Session(now, now)
        self.throttle(("session", token, group), now, path.endswith("/confirm"))
        response.headers["X-Session"] = token
        session.seen = now
        return session


guard = Guard()


def reserve(session, amount):
    day = datetime.now(UTC).date().isoformat()
    if session.tokens + amount > settings.ai_session_tokens:
        raise HTTPException(429, "This session has reached its usage limit.", {"Retry-After": "3600"})
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT tokens FROM daily_usage WHERE day=?", (day,)).fetchone()
        if (row["tokens"] if row else 0) + amount > settings.ai_daily_tokens:
            raise HTTPException(429, "The assistant has reached its daily usage limit.", {"Retry-After": "3600"})
        db.execute("""
            INSERT INTO daily_usage(day,tokens) VALUES (?,?)
            ON CONFLICT(day) DO UPDATE SET tokens=tokens+excluded.tokens
        """, (day, amount))
    session.tokens += amount
    return day


def reconcile(session, day, amount, actual):
    difference = actual - amount
    with database() as db:
        db.execute("UPDATE daily_usage SET tokens=tokens+? WHERE day=?", (difference, day))
    session.tokens += difference


def fingerprint(value):
    return sha256(value.encode()).hexdigest()
