"""Data shapes shared by the store, the research step and the API."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


Op = Literal["set", "append", "remove"]
Category = Literal["correction", "update", "enrichment", "new_field"]
Confidence = Literal["high", "medium", "low"]
Status = Literal["pending", "accepted", "edited", "rejected"]
Decision = Literal["accepted", "edited", "rejected", "manual", "reverted"]


class Profile(BaseModel):
    explorer_id: str
    version: int = 1
    updated_at: str = Field(default_factory=now)
    data: dict[str, Any]


class Source(BaseModel):
    url: str
    title: str = ""
    publisher: str = ""
    published_date: str = ""
    quote: str = ""


class ProposedEdit(BaseModel):
    """What Claude submits through the propose_edit tool."""

    field: str
    op: Op
    current_value: str
    proposed_value: str
    category: Category
    rationale: str
    confidence: Confidence
    sources: list[Source]
    # For "links" fields: the link record to append (proposed_value then holds its title).
    item: dict[str, Any] | None = None


LinkKind = Literal["news", "talk", "video", "podcast", "interview", "article", "publication", "other"]


class LinkItem(BaseModel):
    """One external link on a profile: coverage of, or content by, the explorer."""

    url: str
    title: str
    kind: LinkKind
    publisher: str = ""
    date: str = ""
    description: str  # what the content covers and the explorer's part in it


class GeoItem(BaseModel):
    """A revised location, proposed in a deep dive (stored in the seed's camelCase shape).
    locationType is optional: leave it out when the sources don't say whether this is a base or fieldwork."""

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    place: str
    city: str = ""
    region: str = ""
    country: str = ""
    countryCode: str = ""
    locationType: Literal["base", "fieldwork"] | None = None
    precision: Literal["institution", "city", "region", "country", "world"]
    confidence: Confidence
    rationale: str = ""
    basis: str = "research"
    method: str = ""
    revisedAt: str = ""


AwardTiming = Literal["before", "after", "same_year", "unknown"]


class AwardItem(BaseModel):
    """One award, prize, fellowship or honour. `timing` is relative to explorer_since, computed by us."""

    name: str
    awarding_body: str = ""
    year: str  # YYYY
    date: str = ""  # YYYY-MM-DD or YYYY-MM when the source gives it
    url: str = ""
    description: str = ""
    timing: AwardTiming = "unknown"


class Suggestion(ProposedEdit):
    """A proposed edit plus its review state."""

    suggestion_id: str = Field(default_factory=lambda: new_id("sug"))
    status: Status = "pending"
    final_value: str | None = None  # the reviewer's version, when status == "edited"
    reviewer_note: str = ""
    decided_at: str | None = None
    created_at: str = Field(default_factory=now)


class Session(BaseModel):
    """One deep dive on one explorer, from research through commit."""

    session_id: str = Field(default_factory=lambda: new_id("ses"))
    explorer_id: str
    base_version: int
    status: Literal["running", "ready", "failed", "committed"] = "running"
    mode: str = "live"
    model: str | None = None
    effort: str | None = None
    started_at: str = Field(default_factory=now)
    finished_at: str | None = None
    committed_at: str | None = None
    summary: str = ""
    error: str | None = None
    suggestions: list[Suggestion] = Field(default_factory=list)
    # Live research feed: searches, pages read, progress notes, bounced proposals, usage.
    # Each event has "kind", "seq" and "at"; see research.OnActivity for the kinds.
    activity: list[dict[str, Any]] = Field(default_factory=list)
    usage: dict[str, Any] = Field(default_factory=dict)


class ManualEdit(BaseModel):
    """An edit the reviewer makes directly, not from a suggestion."""

    field: str
    op: Op = "set"
    value: str
    note: str = ""


class ChangeRecord(BaseModel):
    """One row of the change log. Rejections are logged too, so later runs don't repeat them."""

    change_id: str = Field(default_factory=lambda: new_id("chg"))
    explorer_id: str
    session_id: str | None
    suggestion_id: str | None
    field: str
    op: Op
    old_value: Any
    new_value: Any  # value proposed (rejected) or written (accepted / edited / manual)
    decision: Decision
    category: str | None = None
    confidence: str | None = None
    rationale: str = ""
    sources: list[Source] = Field(default_factory=list)
    reviewer: str = ""
    reviewer_note: str = ""
    model: str | None = None
    profile_version_before: int
    profile_version_after: int | None
    committed_at: str = Field(default_factory=now)
    # decision "reverted": the field was restored to its value in profile_version_before of the
    # change `reverted_change_id`; `reverts` lists every logged change that restore undid.
    reverted_change_id: str | None = None
    reverts: list[str] = Field(default_factory=list)
