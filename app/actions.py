import asyncio
from datetime import UTC, date, datetime, time, timedelta
from email.message import EmailMessage
import json
import logging
import secrets
import smtplib
from time import monotonic
from typing import Literal
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from . import zapier
from .config import settings
from .security import Session, fingerprint, guard
from .storage import database

router = APIRouter()
log = logging.getLogger("assistant.actions")
MEETINGS = {
    "hr_screening": ("HR screening", 30),
    "technical_interview": ("Technical interview", 60),
    "part_time": ("Part-time employment discussion", 30),
    "discovery": ("Freelance project discovery", 30),
    "requirements": ("Project requirements discussion", 60),
    "consulting": ("Technical consultation", 30),
    "collaboration": ("Business collaboration", 30),
    "general": ("General professional meeting", 30),
}
OPPORTUNITIES = {
    "full_time": "Full-time employment",
    "part_time": "Part-time employment",
    "freelance": "Freelance project",
    "contract": "Contract engagement",
    "consulting": "Technical consultation",
    "maintenance_support": "Software maintenance and support",
    "collaboration": "Business collaboration",
    "other": "General inquiry",
}


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    company: str = Field("", max_length=120)
    email: EmailStr
    description: str = Field(min_length=1, max_length=3000)


class Opportunity(Contact):
    title: str = Field(min_length=1, max_length=120)
    requirements: str = Field("", max_length=1500)
    budget: str = Field("", max_length=120)
    timeline: str = Field("", max_length=120)
    arrangement: str = Field("", max_length=120)
    notes: str = Field("", max_length=1500)


class Booking(Contact):
    start: datetime
    zone: str = Field(max_length=80)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: str = Field(pattern=r"^[0-9a-f]{32}$")
    confirmed: Literal[True]
    consent: Literal[True]
    verification: str = Field("", max_length=2048)


def timezone(name):
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        raise HTTPException(422, "Unknown timezone.") from None


def types(meetings):
    if meetings:
        return {kind: f"{label} ({duration(kind)} min)" for kind, (label, _) in MEETINGS.items()}
    return OPPORTUNITIES


def duration(kind):
    if kind not in MEETINGS:
        raise HTTPException(422, "Unknown meeting type.")
    return settings.calendar_durations.get(kind, MEETINGS[kind][1])


async def calendar_token(client):
    reply = await client.post("https://oauth2.googleapis.com/token", data={
        "client_id": settings.google_client_id, "client_secret": settings.google_client_secret,
        "refresh_token": settings.google_refresh_token, "grant_type": "refresh_token",
    })
    reply.raise_for_status()
    return {"Authorization": f"Bearer {reply.json()['access_token']}"}


def calendar_enabled():
    if settings.zapier_mcp_url:
        return bool(settings.calendar_id)
    return all([settings.calendar_id, settings.google_client_id,
                settings.google_client_secret, settings.google_refresh_token])


async def busy_intervals(client, start, end):
    if settings.ai_demo:
        return []
    if not calendar_enabled():
        raise HTTPException(503, "Online scheduling is currently unavailable.")
    ids = list(dict.fromkeys([settings.calendar_id, *settings.calendar_busy_ids]))
    try:
        if settings.zapier_mcp_url:
            groups = await asyncio.gather(*(zapier.busy_periods(client, key, start, end) for key in ids))
            return [interval for group in groups for interval in group]
        reply = await client.post("https://www.googleapis.com/calendar/v3/freeBusy",
                                  headers=await calendar_token(client), json={
                                      "timeMin": start.isoformat(), "timeMax": end.isoformat(),
                                      "items": [{"id": key} for key in ids],
                                  })
        reply.raise_for_status()
        calendars = reply.json()["calendars"]
        if any(key not in calendars or calendars[key].get("errors") for key in ids):
            raise ValueError("Calendar failed")
        return [(datetime.fromisoformat(item["start"]), datetime.fromisoformat(item["end"]))
                for key in ids for item in calendars[key]["busy"]]
    except (httpx.HTTPError, KeyError, ValueError):
        raise HTTPException(503, "Calendar availability is temporarily unavailable.") from None


def candidate_slots(day, zone, kind, now):
    minutes = timedelta(minutes=duration(kind))
    local_start = datetime.combine(day, time.min, zone).astimezone(UTC)
    local_end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
    office = timezone(settings.calendar_zone)
    earliest = now + timedelta(hours=settings.calendar_notice_hours)
    latest = now + timedelta(days=settings.calendar_window_days)
    if local_end <= earliest or local_start >= latest:
        return []
    office_day = local_start.astimezone(office).date()
    results = []
    while datetime.combine(office_day, time.min, office).astimezone(UTC) < local_end:
        if office_day.weekday() < 5:
            current = datetime.combine(office_day, time(settings.calendar_open_hour), office).astimezone(UTC)
            close = datetime.combine(office_day, time(settings.calendar_close_hour), office).astimezone(UTC)
            while current + minutes <= close:
                if local_start <= current < local_end and earliest <= current and current + minutes <= latest:
                    results.append((current, current + minutes))
                current += timedelta(minutes=30)
        office_day += timedelta(days=1)
    return results


def overlaps(start, end, intervals):
    buffer = timedelta(minutes=settings.calendar_buffer_minutes)
    return any(start < stop + buffer and end > begin - buffer for begin, stop in intervals)


def local_intervals(db, start, end):
    buffer = timedelta(minutes=settings.calendar_buffer_minutes)
    rows = db.execute("""
        SELECT start,end FROM actions WHERE category='booking' AND start < ? AND end > ?
            AND status IN ('pending','confirmed','uncertain')
    """, ((end + buffer).isoformat(), (start - buffer).isoformat()))
    return [(datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])) for row in rows]


async def available(client, day, zone, kind):
    today = datetime.now(UTC).astimezone(zone).date()
    if not today <= day <= today + timedelta(days=settings.calendar_window_days + 1):
        return []
    slots = candidate_slots(day, zone, kind, datetime.now(UTC))
    if not slots:
        return []
    first, last = slots[0][0], slots[-1][1]
    buffer = timedelta(minutes=settings.calendar_buffer_minutes)
    busy = await busy_intervals(client, first - buffer, last + buffer)
    with database() as db:
        busy.extend(local_intervals(db, first, last))
    return [start for start, end in slots if not overlaps(start, end, busy)]


def prepare(session, category, record, summary):
    now = monotonic()
    session.intents = {key: item for key, item in session.intents.items() if now - item[0] < 900}
    if len(session.intents) >= 10:
        raise HTTPException(429, "Please wait before preparing another request.", {"Retry-After": "900"})
    intent = secrets.token_hex(16)
    session.intents[intent] = now, category, record
    return {"intent": intent, "summary": summary}


def summary(record, label):
    return {
        "Type": label, "Name": record.name, "Company": record.company, "Email": record.email,
        "Purpose or description": record.description,
    }


@router.get("/scheduler/types")
async def meeting_types(session: Session = Depends(guard.session)):
    return {
        "types": types(True), "demo": settings.ai_demo, "site_key": settings.turnstile_site_key,
        "notice_hours": settings.calendar_notice_hours, "window_days": settings.calendar_window_days,
    }


@router.get("/opportunities/types")
async def opportunity_types(session: Session = Depends(guard.session)):
    return {"types": types(False), "demo": settings.ai_demo, "site_key": settings.turnstile_site_key}


@router.get("/scheduler/availability")
async def availability(request: Request, kind: str, date: date, zone: str,
                       session: Session = Depends(guard.session)):
    return {"slots": [slot.isoformat() for slot in await available(
        request.app.state.http, date, timezone(zone), kind)]}


@router.post("/scheduler/booking-intent")
async def booking_intent(body: Booking, request: Request, session: Session = Depends(guard.session)):
    minutes = duration(body.kind)
    zone = timezone(body.zone)
    if not body.start.tzinfo:
        raise HTTPException(422, "Choose an available time.")
    body.start = body.start.astimezone(UTC)
    if body.start not in await available(request.app.state.http, body.start.astimezone(zone).date(), zone, body.kind):
        raise HTTPException(409, "That time is no longer available.")
    return prepare(session, "booking", body, {
        **summary(body, MEETINGS[body.kind][0]),
        "Starts at": body.start.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z"),
        "Duration": f"{minutes} minutes",
    })


@router.post("/opportunities/booking-intent")
async def opportunity_intent(body: Opportunity, session: Session = Depends(guard.session)):
    if body.kind not in OPPORTUNITIES:
        raise HTTPException(422, "Unknown opportunity type.")
    return prepare(session, "opportunity", body, {
        **summary(body, OPPORTUNITIES[body.kind]), "Title": body.title, "Requirements": body.requirements,
        "Budget": body.budget, "Timeline": body.timeline, "Arrangement": body.arrangement, "Notes": body.notes,
    })


async def verify(client, token, address, category):
    if settings.ai_demo:
        return
    if not settings.turnstile_secret_key or not settings.turnstile_site_key:
        raise HTTPException(503, "Online submissions are currently unavailable.")
    if not token:
        raise HTTPException(422, "Complete the verification challenge.")
    try:
        reply = await client.post("https://challenges.cloudflare.com/turnstile/v0/siteverify", data={
            "secret": settings.turnstile_secret_key, "response": token, "remoteip": address,
        })
        reply.raise_for_status()
        result = reply.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "Verification is temporarily unavailable.") from None
    allowed_hosts = {urlsplit(origin).hostname for origin in settings.ai_origins}
    if (not result.get("success") or result.get("hostname") not in allowed_hosts
            or result.get("action") != category):
        raise HTTPException(422, "Verification expired or failed. Please retry.")


def create_reservation(intent, category, record, start, end):
    key = fingerprint(json.dumps(record.model_dump(mode="json"), sort_keys=True).casefold())
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT id,status FROM actions WHERE fingerprint=?", (key,)).fetchone()
        if previous:
            if previous["id"] == intent and previous["status"] == "confirmed":
                return False
            raise HTTPException(409, "A matching request has already been received.")
        if start and overlaps(start, end, local_intervals(db, start, end)):
            raise HTTPException(409, "That time is no longer available.")
        db.execute("INSERT INTO actions (id,fingerprint,category,start,end,record,status) VALUES (?,?,?,?,?,?,?)", (
            intent, key, category, start.isoformat() if start else None, end.isoformat() if end else None,
            record.model_dump_json() if not settings.ai_demo else "{}", "pending",
        ))
    return True


async def create_event(client, intent, record, end):
    if settings.zapier_mcp_url:
        await zapier.create_event(client, intent, MEETINGS[record.kind][0], record.start, end, record.email)
        return
    url = "https://www.googleapis.com/calendar/v3/calendars/" + quote(settings.calendar_id, safe="") + "/events"
    headers = await calendar_token(client)
    reply = await client.post(url, headers=headers, params={"sendUpdates": "all"}, json={
        "id": intent, "summary": MEETINGS[record.kind][0],
        "start": {"dateTime": record.start.isoformat()},
        "end": {"dateTime": end.isoformat()},
        "attendees": [{"email": record.email}],
        "visibility": "private",
    })
    reply.raise_for_status()


def notify_owner(identifier):
    if not settings.smtp_host or not settings.inquiry_recipient:
        return
    message = EmailMessage()
    message["Subject"] = "New BuiltByNicko inquiry"
    message["From"] = settings.smtp_username
    message["To"] = settings.inquiry_recipient
    message.set_content(f"A professional inquiry was recorded. Reference: {identifier}")
    with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=8) as smtp:
        smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(message)


def update_status(intent, status):
    with database() as db:
        db.execute("UPDATE actions SET status=? WHERE id=?", (status, intent))


async def confirm(body, request, session, category):
    item = session.intents.get(body.intent)
    if not item or item[1] != category or monotonic() - item[0] >= 900:
        raise HTTPException(409, "This review expired. Please review your details again.")
    record = item[2]
    client = request.app.state.http
    start = record.start if category == "booking" else None
    end = start + timedelta(minutes=duration(record.kind)) if start else None
    with database() as db:
        previous = db.execute("SELECT status FROM actions WHERE id=?", (body.intent,)).fetchone()
    if previous and previous["status"] != "confirmed":
        raise HTTPException(409, "This request is pending review. Please contact Nicko before retrying.")
    if not previous:
        if not start and not settings.ai_demo and settings.zapier_mcp_url and not settings.inquiry_recipient:
            raise HTTPException(503, "Inquiry delivery is currently unavailable.")
        address = request.client.host if request.client else ""
        guard.throttle(("identity", fingerprint(str(record.email).casefold()), category), monotonic(), True)
        await verify(client, body.verification, address, category)
        if start and start not in await available(client, start.astimezone(timezone(record.zone)).date(),
                                                  timezone(record.zone), record.kind):
            raise HTTPException(409, "That time is no longer available.")
        created = create_reservation(body.intent, category, record, start, end)
        if created:
            if start and not settings.ai_demo:
                try:
                    await create_event(client, body.intent, record, end)
                except (httpx.HTTPError, ValueError, KeyError):
                    update_status(body.intent, "uncertain")
                    log.warning("booking_uncertain reference=%s", body.intent)
                    raise HTTPException(503, "Calendar confirmation is unavailable. Contact Nicko before retrying.") from None
            if not start and not settings.ai_demo and settings.zapier_mcp_url:
                try:
                    await zapier.send_inquiry(client, body.intent)
                except ValueError:
                    update_status(body.intent, "uncertain")
                    log.warning("inquiry_notification_uncertain reference=%s", body.intent)
                    raise HTTPException(503, "Inquiry delivery could not be confirmed. Contact Nicko before retrying.") from None
            update_status(body.intent, "confirmed")
            if not start and not settings.ai_demo and not settings.zapier_mcp_url:
                try:
                    await asyncio.to_thread(notify_owner, body.intent)
                except (OSError, ValueError, smtplib.SMTPException):
                    log.warning("inquiry_notification_failed reference=%s", body.intent)
            log.info("action_confirmed kind=%s reference=%s demo=%s", category, body.intent, settings.ai_demo)
    if settings.ai_demo:
        message = "Demo review completed. No calendar event or inquiry was sent."
    else:
        message = "Appointment confirmed." if start else "Your inquiry was submitted for Nicko’s review."
    return {"id": body.intent, "message": message, "start": start}


@router.post("/scheduler/confirm")
async def confirm_booking(body: Confirmation, request: Request, session: Session = Depends(guard.session)):
    return await confirm(body, request, session, "booking")


@router.post("/opportunities/confirm")
async def confirm_opportunity(body: Confirmation, request: Request, session: Session = Depends(guard.session)):
    return await confirm(body, request, session, "opportunity")
