import argparse
import asyncio
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, field_validator

from .config import settings
from .storage import database, initialize

PUBLIC_FILE = Path(__file__).resolve().parents[1] / "data" / "knowledge_base.json"
DEMO_FILE = PUBLIC_FILE.with_name("demo_knowledge.json")
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")]
SENSITIVE = re.compile(
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b(?:sk-[\w-]{12,}|recruiter_private|"
    r"password\s*[:=]|salary expectations|home address|private key)\b|"
    r"(?:\+\d{1,3}[ -]?)?(?:\d[ ().-]?){10,15}", re.I,
)


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: Slug
    category: Slug
    title: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=1400)
    source: str = Field(min_length=1, max_length=150)
    url: HttpUrl | None = None
    project: str | None = Field(None, max_length=120)
    technologies: list[str] = Field(default_factory=list, max_length=25)
    employer: str | None = Field(None, max_length=120)
    updated: date | None = None

    @field_validator("url")
    @classmethod
    def public_link(cls, value):
        if value and (value.scheme != "https" or value.username or value.password or value.query
                      or value.host not in {"builtbynicko.com", "www.builtbynicko.com",
                                            "admin.builtbynicko.com", "github.com"}):
            raise ValueError("Use an approved public HTTPS portfolio URL")
        return value


class Knowledge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    documents: list[Document] = Field(min_length=1, max_length=2000)

    @field_validator("documents")
    @classmethod
    def review(cls, docs):
        if len({doc.id for doc in docs}) != len(docs):
            raise ValueError("Duplicate document identifiers")
        for doc in docs:
            if SENSITIVE.search(" ".join([doc.title, doc.text, doc.source, doc.employer or "",
                                           doc.project or "", *doc.technologies])):
                raise ValueError(f"Potential sensitive information in document {doc.id}")
        return docs


def load_public_knowledge():
    data = json.loads(PUBLIC_FILE.read_bytes())
    if "documents" in data:
        return Knowledge.model_validate(data)

    def document(category, title, text, *, identity=None, **metadata):
        slug = re.sub(r"[^a-z0-9]+", "-", (identity or title).lower()).strip("-")
        return dict(id=f"{category}-{slug}"[:80], category=category, title=title,
                    text=text, source="BuiltByNicko knowledge base", **metadata)

    profile = data["profile"]
    overview = profile["summary"].split(". ", 1)[0].rstrip(".")
    docs = [document("profile", profile["name"],
                     f'{profile["name"]} is a {overview[0].lower()}{overview[1:]}.',
                     url="https://builtbynicko.com/")]
    specializations = profile["specializations"]
    if specializations:
        docs.append(document("specializations", "Technology specializations",
                             f'{profile["name"]} specializes in {", ".join(specializations)}.',
                             technologies=specializations))
    skills = data["technical_skills"]
    stack = {}
    for technology in [
        *specializations,
        *(skill["technology"] for skill in skills["experience_years"]),
        *skills["additional_technologies"],
        *(technology for project in data["projects"] for technology in project["technologies"]),
    ]:
        stack.setdefault(technology.casefold(), technology)
    if stack:
        docs.append(document("stack", "Technology stack", ", ".join(stack.values())))
    for skill in skills["experience_years"]:
        technology = skill["technology"]
        years = skill["years"]
        unit = "year" if years == 1 else "years"
        docs.append(document("skill", technology,
                             f'Nicko reports {years} {unit} of experience with {technology}.',
                             technologies=[technology]))
    technical = data["technical_knowledge"]
    definitions = {
        **technical["AWS"], "React hooks": technical["react_hooks"]
    }
    for technology, explanation in definitions.items():
        docs.append(document("definition", technology, explanation, technologies=[technology]))
    for job in data["employment_history"]:
        company = job.get("company")
        title = f'{job["title"]} at {company}' if company else job["title"]
        facts = [*job["responsibilities"], *(job.get("achievements") or [])]
        text = "\n".join([f"{title} ({job['start']} to {job['end'] or 'present'})",
                          *(f"- {fact.rstrip('.')}." for fact in facts)])
        docs.append(document("employment", title, text, identity=f'{job["start"]} {title}', employer=company))
    for project in data["projects"]:
        docs.append(document("project", project["name"], project["description"],
                             project=project["name"], employer=project.get("company"),
                             technologies=project["technologies"]))
    for entry in data["education"]:
        docs.append(document("education", entry["degree"],
                             f'{entry["degree"]}, {entry["institution"]}.'))
    for entry in data["faq"]:
        docs.append(document("faq", entry["question"], entry["answer"]))
    return Knowledge.model_validate({"documents": docs})


def terms(value):
    return set(re.findall(r"[\w.+#-]{2,}", value.casefold()))


def document_text(doc):
    return " ".join(filter(None, [doc.title, doc.category, doc.project, doc.employer,
                                  *doc.technologies, doc.text]))


async def embed(client, texts):
    response = await client.post(
        "https://api.openai.com/v1/embeddings",
        headers={"Authorization": f"Bearer {settings.openai_api_key}"},
        json={"model": settings.embedding_model, "input": texts},
    )
    response.raise_for_status()
    return [item["embedding"] for item in sorted(response.json()["data"], key=lambda item: item["index"])]


async def ingest(client):
    docs = load_public_knowledge().documents
    with database() as db:
        known = dict(db.execute("SELECT id,digest FROM documents").fetchall())
    changed = []
    for doc in docs:
        record = doc.model_dump_json()
        digest = hashlib.sha256((settings.embedding_model + record).encode()).hexdigest()
        if known.get(doc.id) != digest:
            changed.append((doc, digest, record))
    updates = []
    for offset in range(0, len(changed), 32):
        batch = changed[offset:offset + 32]
        vectors = await embed(client, [document_text(doc) for doc, *_ in batch])
        for (doc, digest, record), vector in zip(batch, vectors, strict=True):
            updates.append((doc.id, digest, record, json.dumps(vector)))
    with database() as db:
        db.executemany("INSERT OR REPLACE INTO documents VALUES (?,?,?,?)", updates)
        db.executemany("DELETE FROM documents WHERE id=?", [(key,) for key in known.keys() - {d.id for d in docs}])
    return len(updates)


def cosine(a, b):
    if len(a) != len(b):
        return 0
    denominator = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b)) / denominator if denominator else 0


async def retrieve(client, query, category=None):
    if settings.ai_demo:
        knowledge = (load_public_knowledge() if PUBLIC_FILE.exists()
                     else Knowledge.model_validate_json(DEMO_FILE.read_bytes()))
        docs = knowledge.documents
        return [doc for doc in docs if not category or doc.category == category]
    with database() as db:
        rows = db.execute("SELECT record, vector FROM documents").fetchall()
    if not rows:
        return []
    vector, = await embed(client, [query])
    query_terms = terms(query)
    matches = []
    for row in rows:
        doc = Document.model_validate_json(row["record"])
        if category and doc.category != category:
            continue
        exact = any(terms(name) <= query_terms for name in
                    [doc.title, doc.project, doc.employer, *doc.technologies] if name and terms(name))
        score = cosine(vector, json.loads(row["vector"]))
        if exact or score >= settings.ai_similarity:
            matches.append((score + int(exact), doc))
    selected, size = [], 0
    for _, doc in sorted(matches, key=lambda match: (-match[0], match[1].id)):
        size += len(document_text(doc))
        if size > settings.ai_context_chars:
            break
        selected.append(doc)
    return selected[:settings.ai_retrieval_limit]


async def main(check):
    if check:
        count = len(load_public_knowledge().documents)
        print(f"Validated {count} public documents")
        return
    if settings.ai_demo or not settings.openai_api_key:
        raise SystemExit("Configure live mode and an OpenAI key before embedding.")
    initialize()
    async with httpx.AsyncClient(timeout=30) as client:
        print(f"Updated {await ingest(client)} documents")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    asyncio.run(main(parser.parse_args().check))
