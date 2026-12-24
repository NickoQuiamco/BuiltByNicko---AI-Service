import asyncio
import json
import logging
from pathlib import Path
import re
import time
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .config import settings
from .knowledge import retrieve, document_text, terms, SENSITIVE
from .security import guard, Session, INJECTION, UNRELATED, reserve, reconcile

router = APIRouter(prefix="/chat")
log = logging.getLogger("assistant.chat")
instructions = Path(__file__).with_name("system_prompt.md").read_text()
CV = "https://admin.builtbynicko.com/uploads/Nicko_Quiamco_Resume_37abc30a23.pdf"
REDIRECT = "I can help with Nicko’s experience, projects, professional opportunities, and meetings."
UNKNOWN = "I found insufficient public evidence to answer that question."
Intent = Literal["general", "background", "technical", "portfolio", "full_time", "part_time",
                 "freelance", "contract", "consulting", "maintenance_support", "collaboration",
                 "job", "project", "schedule", "resume", "irrelevant"]
DISCOVERY = {
    "full_time": ("hr_screening", "What role are you hiring for, and what are its main responsibilities?"),
    "part_time": ("part_time", "What would the role involve, and how many hours per week do you have in mind?"),
    "freelance": ("discovery", "What are you looking to build, and what business outcome should it support?"),
    "contract": ("requirements", "What deliverables and contract period do you have in mind?"),
    "consulting": ("consulting", "What decision or technical problem would you like to discuss?"),
    "maintenance_support": ("consulting", "What application needs support, and which issues are most urgent?"),
    "collaboration": ("collaboration", "What kind of collaboration are you proposing?"),
}
FOLLOW_UPS = [
    "What systems already exist, and which features or deliverables are essential?",
    "Is there a preferred technology stack, timeline, or engagement arrangement?",
    "Do you have a proposed budget or compensation range? You can share it with Nicko through the inquiry form.",
    "You can summarize your requirements, company, and contact details in the inquiry form for Nicko to review.",
]


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)
    mode: Literal["chat", "job", "project"] = "chat"

    @field_validator("message", mode="before")
    @classmethod
    def normalize(cls, value):
        if isinstance(value, str):
            if len(value) > settings.ai_max_input_chars or any(ord(c) < 32 and c not in "\n\t\r" for c in value):
                raise ValueError("Invalid message")
            return " ".join(value.split())
        return value


Identifier = Annotated[str, StringConstraints(max_length=80)]


class Match(BaseModel):
    requirement: str = Field(max_length=180)
    status: Literal["Meets requirement", "Partially meets requirement",
                    "Does not meet documented requirement", "Insufficient information"]
    evidence_id: Identifier | None = None


class Selection(BaseModel):
    intent: Intent
    ids: list[Identifier] = Field(max_length=6)
    assessment: list[Match] = Field(max_length=8)


class Source(BaseModel):
    id: str
    title: str
    url: str | None = None


class Finding(BaseModel):
    requirement: str
    status: str
    evidence: str | None = None


class Result(BaseModel):
    text: str
    sources: list[Source] = Field(default_factory=list)
    assessment: list[Finding] = Field(default_factory=list)
    meeting_type: str | None = None


def classify(message):
    patterns = {
        "resume": r"\b(?:resume|résumé|cv|curriculum vitae)\b",
        "schedule": r"\b(?:schedule|book|arrange|availability)\b",
        "part_time": r"\bpart[ -]time\b",
        "full_time": r"\b(?:full[ -]time|hiring|job opening)\b",
        "freelance": r"\b(?:freelanc\w*|project proposal|custom web application)\b",
        "contract": r"\bcontract(?:or|[- ]based)?\b",
        "consulting": r"\bconsult(?:ation|ing|ant)\b",
        "maintenance_support": r"\b(?:maintenance|software support)\b",
        "collaboration": r"\bcollaborat\w*\b",
        "job": r"(?:job description|job requirements|qualifications against)",
        "project": r"(?:project requirements|assess.{0,20}project)",
        "background": r"(?:background|(?:employment|work(?:ing)?|job|career) history|strengths|career)",
        "portfolio": r"(?:project|enterprise application)",
        "technical": r"(?:technolog|experience with|technical|laravel|vue|rest api)",
    }
    return next((intent for intent, pattern in patterns.items() if re.search(pattern, message, re.I)), "general")


def meeting_type(message):
    for pattern, kind in [
        (r"technical interview", "technical_interview"), (r"interview|screening", "hr_screening"),
        (r"part[ -]time", "part_time"), (r"freelance|discovery", "discovery"),
        (r"requirements", "requirements"), (r"consult", "consulting"), (r"collaborat", "collaboration"),
    ]:
        if re.search(pattern, message, re.I):
            return kind
    return "general"


def immediate(body, session, intent):
    msg = body.message
    if INJECTION.search(msg) or (body.mode == "chat" and UNRELATED.search(msg)):
        return Result(text=REDIRECT)
    if SENSITIVE.search(msg):
        return Result(text="Use the inquiry form to share contact details securely.")
    if body.mode != "chat":
        return None
    if re.search(r"\b(?:pricing|quote|hourly rate|compensation|salary|deadline|start date)\b", msg, re.I):
        return Result(text="Pricing, compensation, timing, and availability require direct discussion with Nicko. "
                           "You can share your proposal through the inquiry form.")
    if intent == "resume":
        return Result(text="Nicko’s public curriculum vitae is available here.",
                      sources=[Source(id="cv", title="Curriculum Vitae", url=CV)])
    if intent == "schedule":
        return Result(text="You can view available times and review the appointment before confirming.",
                      meeting_type=meeting_type(msg))
    if intent in DISCOVERY:
        kind, question = DISCOVERY[intent]
        session.discovery = intent
        session.discovery_step = 0
        return Result(text="Nicko can review opportunities submitted through the inquiry form. " + question,
                      meeting_type=kind)
    if session.discovery and intent == "general" and not msg.endswith("?"):
        index = min(session.discovery_step, len(FOLLOW_UPS) - 1)
        session.discovery_step += 1
        return Result(text=FOLLOW_UPS[index])
    if re.fullmatch(r"(hello|hi|hey|good morning|thanks|thank you)[!. ]*", msg, re.I):
        return Result(text="I’m BuiltByNicko AI. " + REDIRECT)
    return None


def assess(selection, documents, message):
    results = []
    for item in selection.assessment:
        # Requirements must be substrings of the visitor's submission.
        if item.requirement.casefold() not in message.casefold() or not item.requirement.strip():
            continue
        doc = documents.get(item.evidence_id)
        status = item.status if doc else "Insufficient information"
        results.append(Finding(requirement=item.requirement, status=status, evidence=doc.text if doc else None))
    return results


async def select(client, body, session):
    from pydantic_ai import Agent, ModelSettings, RunUsage, UsageLimits
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider
    import tiktoken

    encoding = tiktoken.get_encoding("o200k_base")
    history = session.messages[-settings.ai_max_conversation_messages:]
    query = " ".join([*(entry["question"] for entry in history[-1:]), body.message])[-4000:]
    embedding_tokens = len(encoding.encode(query, disallowed_special=()))
    amount = embedding_tokens + settings.ai_max_total_tokens
    day = reserve(session, amount)
    usage = RunUsage()
    actual = amount
    try:
        docs = await retrieve(client, query)
        payload = json.dumps({
            "mode": body.mode, "question": body.message, "history": history,
            "documents": [{"id": doc.id, "facts": document_text(doc)} for doc in docs],
        }, ensure_ascii=False)
        while history and len(payload) > settings.ai_max_input_tokens * 3:
            history = history[1:]
            payload = json.dumps({"mode": body.mode, "question": body.message, "history": history,
                                  "documents": [{"id": doc.id, "facts": document_text(doc)} for doc in docs]})
        if len(encoding.encode(payload + instructions, disallowed_special=())) + 600 > settings.ai_max_input_tokens:
            actual = embedding_tokens
            raise HTTPException(422, "Please shorten the requirements or clear the chat.")
        if not docs:
            actual = embedding_tokens
            return Selection(intent="general", ids=[], assessment=[]), docs
        provider = OpenAIProvider(api_key=settings.openai_api_key, http_client=client)
        agent = Agent(OpenAIChatModel(settings.ai_model.removeprefix("openai:"), provider=provider),
                      instructions=instructions, output_type=Selection, retries=0)
        result = await agent.run(payload, usage=usage,
                                 model_settings=ModelSettings(max_tokens=settings.ai_max_output_tokens),
                                 usage_limits=UsageLimits(
                                     request_limit=settings.ai_max_requests_per_run,
                                     tool_calls_limit=settings.ai_max_tool_calls_per_run,
                                     input_tokens_limit=settings.ai_max_input_tokens,
                                     output_tokens_limit=settings.ai_max_output_tokens,
                                     total_tokens_limit=settings.ai_max_total_tokens,
                                 ))
        actual = usage.total_tokens + embedding_tokens
        return result.output, docs
    finally:
        reconcile(session, day, amount, actual)
        log.info("model_usage requests=%d input=%d output=%d charged=%d",
                 usage.requests, usage.input_tokens, usage.output_tokens, actual)


async def answer(request, body, session):
    key = (body.message, body.mode)
    if session.cached and session.cached[0] == key:
        return session.cached[1]
    if session.busy or guard.active >= settings.ai_max_concurrent:
        raise HTTPException(429, "The assistant is busy. Try again in a moment.", {"Retry-After": "5"})
    session.busy = True
    guard.active += 1
    started = time.monotonic()
    try:
        intent = classify(body.message)
        result = immediate(body, session, intent)
        heading = ""
        project_ids = []
        show_project_stack = False
        if result is None:
            client = request.app.state.http
            async with asyncio.timeout(settings.ai_timeout_seconds):
                if settings.ai_demo:
                    docs = await retrieve(client, body.message)
                    query_terms = terms(body.message)
                    named_projects = [
                        doc for doc in docs if doc.project and any(
                            terms(name) and terms(name) <= query_terms
                            for name in [doc.project, re.split(r"\s+[—–-]\s+", doc.project, maxsplit=1)[0]]
                        )
                    ]
                    matches = [doc for doc in docs if any(
                        terms(name) and (terms(name) <= query_terms
                                         or (name.lower().endswith(".js")
                                             and name.lower().removesuffix(".js") in query_terms))
                        for name in [doc.employer, *doc.technologies] if name
                    )]
                    if named_projects:
                        matches = named_projects
                    stack_question = re.search(
                        r"\b(?:tech(?:nology)? stack|list (?:your |the )?technologies)\b",
                        body.message, re.I,
                    )
                    if stack_question:
                        matches = named_projects
                        show_project_stack = bool(matches)
                        if not matches and not re.search(r"^\s+(?:of|for|behind)\s+",
                                                         body.message[stack_question.end():], re.I):
                            matches = [doc for doc in docs if doc.category == "stack"]
                    if not matches and re.search(r"\bspecializ\w*\b", body.message, re.I):
                        matches = [doc for doc in docs if doc.category == "specializations"]
                    if re.search(r"\b(?:how (?:many years|long)|years of experience)\b", body.message, re.I):
                        matches = [doc for doc in matches if doc.category == "skill"]
                    elif re.search(r"\b(?:what (?:is|are)|define|explain)\b", body.message, re.I):
                        definitions = [doc for doc in matches if doc.category == "definition"]
                        if definitions:
                            matches = definitions
                    if not matches and re.search(r"\b(?:employment|work(?:ing)?|job|career) history\b",
                                                 body.message, re.I):
                        roles = sorted((doc for doc in docs if doc.category == "employment"),
                                       key=lambda doc: doc.id, reverse=True)
                        matches = roles[:3]
                        if len(roles) > len(matches):
                            heading = f"Here are Nicko’s {len(matches)} most recent roles."
                    if re.search(r"\bcorporate (?:websites?|sites?)\b", body.message, re.I):
                        matches = [doc for doc in docs if doc.category == "project"
                                   and re.search(r"\bcorporate (?:website|site)\b", doc.text, re.I)]
                        if matches:
                            heading = "The public portfolio lists these corporate website projects:"
                    if not matches and (intent == "background" or "experience" in query_terms):
                        matches = [doc for doc in docs if doc.category in {"profile", "portfolio"}][:1]
                    if not matches and not stack_question and (
                        intent == "portfolio" or query_terms & {"portfolio", "projects"}
                    ):
                        matches = [doc for doc in docs if doc.category == "project"]
                        project_ids = [doc.id for doc in matches]
                        if project_ids:
                            heading = "Nicko’s public portfolio includes these projects:"
                        else:
                            matches = [doc for doc in docs if doc.category == "portfolio"]
                    ids = [doc.id for doc in matches[:3]]
                    selection = Selection(intent=intent, ids=ids, assessment=[])
                else:
                    selection, docs = await select(client, body, session)
            mode = body.mode if body.mode != "chat" else selection.intent
            actions = immediate(body, session, selection.intent) if selection.intent != intent else None
            if actions:
                result = actions
            elif selection.intent == "irrelevant":
                result = Result(text=REDIRECT)
            else:
                by_id = {doc.id: doc for doc in docs}
                findings = assess(selection, by_id, body.message) if mode in {"job", "project"} else []
                if mode in {"job", "project"}:
                    text = "This comparison uses self-reported public information. "
                    text += ("Requirements without evidence need further discussion." if findings else UNKNOWN)
                else:
                    selected = [by_id[key] for key in dict.fromkeys(project_ids or selection.ids) if key in by_id]
                    if show_project_stack:
                        text = "\n\n".join(
                            f"{doc.title}: {', '.join(doc.technologies)}"
                            if doc.technologies else f"{doc.title}: {UNKNOWN}"
                            for doc in selected
                        )
                    elif project_ids:
                        text = "\n".join(f"- {doc.title}" for doc in selected)
                    else:
                        text = "\n\n".join(
                            f"{doc.title}. {doc.text}" if doc.category == "project" else doc.text
                            for doc in selected
                        ) or UNKNOWN
                    if heading:
                        text = f"{heading}\n\n{text}"
                ids = dict.fromkeys([*(project_ids or selection.ids),
                                     *(item.evidence_id for item in selection.assessment)])
                result = Result(text=text[:4600], assessment=findings,
                                meeting_type="discovery" if mode == "project" else None,
                                sources=[Source(id=doc.id, title=f"{doc.title} · {doc.source}",
                                                url=str(doc.url) if doc.url else None)
                                         for key in ids if (doc := by_id.get(key))])
        if settings.ai_demo:
            result.text = "Demo mode. " + result.text
        if not INJECTION.search(body.message) and not SENSITIVE.search(body.message):
            session.messages.append({"question": body.message[:1000], "answer": result.text[:350]})
            del session.messages[:-settings.ai_max_conversation_messages]
        session.cached = key, result
        return result
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("assistant_failure type=%s", type(exc).__name__)
        raise HTTPException(503, "The assistant is temporarily unavailable.") from None
    finally:
        guard.active -= 1
        session.busy = False
        log.info("chat latency_ms=%d", (time.monotonic() - started) * 1000)


@router.post("", response_model=Result)
async def chat(body: ChatInput, request: Request, session: Session = Depends(guard.session)):
    return await answer(request, body, session)


@router.post("/stream")
async def stream(body: ChatInput, request: Request, response: Response, session: Session = Depends(guard.session)):
    result = await answer(request, body, session)

    async def events():
        for offset in range(0, len(result.text), 96):
            yield json.dumps({"text": result.text[offset:offset + 96]}) + "\n"
        yield json.dumps({"result": result.model_dump(exclude={"text"}), "done": True}) + "\n"

    return StreamingResponse(events(), media_type="application/x-ndjson", headers={
        "X-Session": response.headers["X-Session"], "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


@router.post("/reset")
async def reset(session: Session = Depends(guard.session)):
    if session.busy:
        raise HTTPException(409, "Wait for the current response before clearing the chat.")
    session.messages.clear()
    session.cached = None
    session.discovery = ""
    session.discovery_step = 0
    return {"ok": True}
