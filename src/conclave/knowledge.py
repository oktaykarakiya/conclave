"""Knowledge: what a project's agents know about it, kept in Conclave and in the repository.

A knowledge item is a titled Markdown note for every agent of the project (``agents: ["*"]``)
or for those named; a workflow node may add items for its own step (``WorkflowNode.knowledge``).
Each dispatch gets the active items for its agent and step in its prompt's REPO KNOWLEDGE
section, whole (prompt content is never cut; the sizes are bounded when saved instead). A
post-mortem's lessons arrive as *proposed* items that reach no agent until a person approves
them. :mod:`conclave.conclave_dir` keeps the repository's ``.conclave/`` copy.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .db import Database, KnowledgeItem
from .db import repositories as repo

MAX_ITEMS = 100
MAX_BODY_CHARS = 20_000
_NAME = r"^[a-z0-9][a-z0-9_-]{0,63}$"
_AGENT = re.compile(r"^(\*|[A-Za-z0-9][A-Za-z0-9_.-]{0,63})$")

KnowledgeName = Annotated[str, StringConstraints(strip_whitespace=True, pattern=_NAME)]


class KnowledgeError(ValueError):
    """A knowledge request that cannot be honoured; ``status`` is its HTTP status."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


class KnowledgeInput(BaseModel):
    """A knowledge item's content: who it is for (``*`` every agent) and what it says."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=MAX_BODY_CHARS)
    agents: list[str] = Field(default_factory=lambda: ["*"], min_length=1, max_length=30)

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("a title is needed")
        return value

    @field_validator("agents")
    @classmethod
    def _agents(cls, value: list[str]) -> list[str]:
        clean = list(dict.fromkeys(a.strip() for a in value))
        for agent in clean:
            if not _AGENT.match(agent):
                raise ValueError(f"{agent!r} is not an agent name (or * for every agent)")
        return ["*"] if "*" in clean else clean


class KnowledgeCreate(KnowledgeInput):
    name: KnowledgeName


async def create_item(
    db: Database, project_id: str, body: KnowledgeCreate, *, status: str = "active",
    source: str = "operator", task_id: str | None = None,
) -> KnowledgeItem:
    if await repo.get_knowledge(db, project_id, body.name) is not None:
        raise KnowledgeError(f"a knowledge item named {body.name!r} exists", status=409)
    if len(await repo.list_knowledge(db, project_id)) >= MAX_ITEMS:
        raise KnowledgeError(f"a project holds at most {MAX_ITEMS} knowledge items", status=409)
    return await repo.save_knowledge(
        db, project_id, body.name, title=body.title, body=body.body, agents=body.agents,
        status=status, source=source, task_id=task_id,
    )


async def update_item(
    db: Database, project_id: str, name: str, body: KnowledgeInput
) -> KnowledgeItem:
    item = await repo.get_knowledge(db, project_id, name)
    if item is None:
        raise KnowledgeError(f"no knowledge item named {name!r}", status=404)
    return await repo.save_knowledge(
        db, project_id, name, title=body.title, body=body.body, agents=body.agents,
        status=item.status, source=item.source, task_id=item.task_id,
    )


async def approve_item(db: Database, project_id: str, name: str) -> KnowledgeItem:
    """Make a proposed item active: from now on its agents get it."""
    item = await repo.get_knowledge(db, project_id, name)
    if item is None:
        raise KnowledgeError(f"no knowledge item named {name!r}", status=404)
    if item.status != "proposed":
        raise KnowledgeError(f"{name!r} is not a proposal", status=409)
    return await repo.save_knowledge(
        db, project_id, name, title=item.title, body=item.body, agents=item.agents,
        status="active", source=item.source, task_id=item.task_id,
    )


def knowledge_text(items: Iterable[KnowledgeItem], agent: str, extra: Iterable[str] = ()) -> str:
    """The REPO KNOWLEDGE an *agent*'s dispatch gets: the active items for it, then the step's
    *extra* items (by name) it did not get already, each under its title."""
    active = [i for i in items if i.status == "active"]
    wanted = set(extra)
    chosen = [i for i in active if i.applies_to(agent) or i.name in wanted]
    return "\n\n".join(f"### {i.title}\n{i.body.strip()}" for i in chosen)


async def knowledge_for(
    db: Database, project_id: str, agent: str, extra: Iterable[str] = ()
) -> str:
    return knowledge_text(await repo.list_knowledge(db, project_id, "active"), agent, extra)


_LESSONS = re.compile(r"^\s*#*\s*\**LESSONS FOR THE TEAM\**:?\s*$", re.IGNORECASE | re.MULTILINE)


def lessons_of(analysis: str) -> str | None:
    """The post-mortem's ``LESSONS FOR THE TEAM`` section, or ``None`` when it has none (or
    says none)."""
    match = _LESSONS.search(analysis)
    if match is None:
        return None
    lessons = analysis[match.end():].strip()
    if not lessons or lessons.lower().strip(" .`*-") in ("none", "n/a", "no lessons"):
        return None
    return lessons[:MAX_BODY_CHARS]


async def propose_lessons(
    db: Database, project_id: str, task_id: str, task_title: str, analysis: str
) -> KnowledgeItem | None:
    """Store a post-mortem's lessons as a proposed item for every agent (none when it has
    none, or the project already holds :data:`MAX_ITEMS`)."""
    lessons = lessons_of(analysis)
    if lessons is None or len(await repo.list_knowledge(db, project_id)) >= MAX_ITEMS:
        return None
    title = f"Lessons from: {task_title or task_id[:8]}"[:200]
    return await repo.save_knowledge(
        db, project_id, f"lesson-{task_id[:12]}", title=title, body=lessons, agents=["*"],
        status="proposed", source="postmortem", task_id=task_id,
    )
