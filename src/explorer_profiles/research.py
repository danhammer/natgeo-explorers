"""The deep dive: Claude searches the web and news, then proposes cited edits one at a time.

Claude uses Anthropic's server-side web_search and web_fetch tools, and reports each
edit through our propose_edit tool as soon as it has a source for it. Each call is
validated and handed to `on_suggestion`, so the front-end can show suggestions while
the research is still running.
"""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Callable, Protocol

import anthropic
from pydantic import ValidationError

from .config import EFFORT, MODEL
from .editing import EditError
from .fields import Schema
from .models import AwardItem, ChangeRecord, GeoItem, LinkItem, Profile, ProposedEdit, Session, Source

MAX_TURNS = 30  # model turns, counting pause_turn resumptions

SYSTEM = """\
You are a research editor helping National Geographic Society staff keep explorer profiles \
accurate and current. You are given one explorer's current profile record and the field \
schema. Research the explorer with web search and web fetch. Propose corrections and \
updates to profile fields with propose_edit, add external content about the explorer \
with propose_link, revise their location with propose_location, and record awards with \
propose_award.

Sources, in rough order of preference: National Geographic Society and National Geographic \
media; the explorer's own institutional or project pages; peer-reviewed publications; \
reputable news coverage. Search news for recent work, awards, expeditions, publications \
and role changes.

Rules:
- Support every edit with at least one source you actually read this session, with a short \
verbatim quote (under 40 words) from it. Do not propose edits from memory alone.
- Confirm that each source is about this explorer, not someone with a similar name: check \
field of work, affiliation or location against the profile.
- For facts that change (affiliation, title, current projects, base location), prefer the \
most recent source and give its published date when the page shows one.
- category: "correction" if the profile is wrong; "update" if it was right but is out of \
date; "enrichment" if it fills an empty field or adds detail; "new_field" for useful \
information that has no field in the schema (name the field in snake_case).
- Use schema field names exactly, and never edit fields marked editable: false. \
current_value is the field's present value as shown in the profile ("" if empty). For list \
fields, or fields with a separator, use append or remove with one item per call; otherwise \
use set with the complete new value.
- Match the profile's existing style: third person, factual, no promotional language.
- Do not repeat an edit a reviewer already rejected unless you have new evidence; if you \
do, say what is new in the rationale.
- Leave out private personal information: home addresses, personal phone numbers or \
emails, and family details the explorer or National Geographic has not published.
- Call propose_edit as soon as each edit is supported; don't save them for the end. \
Proposing nothing for a field is fine when the profile is already right.

External links (propose_link). Enrich the profile with the best content by or about the \
explorer that a reader would want to follow: news reports and features; talks and lectures \
(TED, National Geographic Live, Nat Geo events, conference keynotes, university lectures); \
interviews and podcast episodes; documentaries and video; and articles the explorer wrote. \
- Search specifically for these ("<name> talk", "<name> interview", "<name> podcast", news \
about their project), and favour the last few years and National Geographic coverage.
- Open each link with web fetch before proposing it, to confirm it is about this explorer and \
still live. Prefer the original page (the TED or publisher page) over reposts and aggregators; \
skip paywalled pages you could not read, social media posts, and press releases that only \
mention the explorer in passing.
- description: two or three factual sentences on what the content covers and the explorer's \
part in it (speaker, subject, interviewee, author), written so a reader can decide whether to \
open it. Describe only what you read on the page.
- Aim for the five to ten strongest links rather than everything you find, and don't propose \
links already in the profile (including profile_url) or that a reviewer rejected.

Location (propose_location). The profile's geolocation is a point for where the explorer is \
based. Unless its basis is "research", it is an unverified best guess made from the profile text \
alone. Check it against what you read: if their current institution or city is elsewhere, or you \
can make a vague point (country or region precision) more precise, propose one revised location. \
- Give the coordinates of the city or institution to four decimal places, and the precision \
they support. Don't propose a location that only restates the current one. \
- location_type is optional: "base" for where they live or work, "fieldwork" for the centre of \
their main field site, or "" when the sources don't make it clear. \
- Support it with a source that names the place, like any other edit.

Awards (propose_award). Record notable awards, prizes, fellowships and honours the explorer has \
received, from any time in their career: e.g. the Whitley Award, Rolex Award, Pew or MacArthur \
fellowships, Goldman Prize, Time 100, national honours, and National Geographic awards such as \
Emerging Explorer, Explorer of the Year or the Hubbard Medal. Leave out National Geographic \
grants (they are in grants), nominations and shortlists, and minor student prizes. \
- One call per award, with the year it was given (and the full date if the page shows it). \
Give the award's official name and who gives it. We work out whether it came before or after \
the explorer's explorer_since date; you don't need to. \
- Don't propose awards already in the profile's awards field. Search for awards specifically \
("<name> award", "<name> prize").

A reviewer watches your progress live: before each search or page, note in a line what \
you are checking and why, so they can follow along.

When you are done, reply with two or three sentences: what you checked, what you found, \
and anything you could not verify."""

PROPOSE_EDIT_TOOL = {
    "name": "propose_edit",
    "description": (
        "Propose one edit to the explorer's profile, with the sources that support it. "
        "Call once per edit, as soon as it is supported. The reviewer accepts or rejects each one."
    ),
    "strict": True,
    "eager_input_streaming": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "field": {"type": "string", "description": "Schema field name, or a new snake_case name for category new_field."},
            "op": {"type": "string", "enum": ["set", "append", "remove"]},
            "current_value": {"type": "string", "description": "The field's present value as shown in the profile; empty string if empty."},
            "proposed_value": {"type": "string", "description": "The full new value for set; the single item for append or remove."},
            "category": {"type": "string", "enum": ["correction", "update", "enrichment", "new_field"]},
            "rationale": {"type": "string", "description": "One or two sentences on why, for the reviewer."},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "sources": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "title": {"type": "string"},
                        "publisher": {"type": "string"},
                        "published_date": {"type": "string", "description": "YYYY-MM-DD, YYYY-MM or YYYY; empty if unknown."},
                        "quote": {"type": "string", "description": "Verbatim passage under 40 words."},
                    },
                    "required": ["url", "title", "publisher", "published_date", "quote"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["field", "op", "current_value", "proposed_value", "category", "rationale", "confidence", "sources"],
        "additionalProperties": False,
    },
}

LINKS_FIELD = "external_links"

PROPOSE_LINK_TOOL = {
    "name": "propose_link",
    "description": (
        f"Propose one external link to add to the profile's {LINKS_FIELD}: a news report, talk, interview, "
        "podcast, video or article by or about the explorer, with a description of its content. "
        "Open the page with web_fetch first. Call once per link."
    ),
    "strict": True,
    "eager_input_streaming": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "The page's canonical URL."},
            "title": {"type": "string", "description": "The page's own title."},
            "kind": {"type": "string", "enum": ["news", "talk", "video", "podcast", "interview", "article", "publication", "other"]},
            "publisher": {"type": "string", "description": "Outlet or host, e.g. \"TED\", \"The Guardian\", \"National Geographic\"."},
            "date": {"type": "string", "description": "YYYY-MM-DD, YYYY-MM or YYYY; empty if unknown."},
            "description": {"type": "string", "description": "Two or three factual sentences: what it covers and the explorer's part in it."},
            "quote": {"type": "string", "description": "Verbatim passage under 40 words from the page that shows it concerns this explorer."},
            "rationale": {"type": "string", "description": "One sentence on why this link is worth adding."},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"],
                           "description": "How sure you are that the page is about this explorer."},
        },
        "required": ["url", "title", "kind", "publisher", "date", "description", "quote", "rationale", "confidence"],
        "additionalProperties": False,
    },
}

GEO_FIELD = "geolocation"
AWARDS_FIELD = "awards"

PROPOSE_LOCATION_TOOL = {
    "name": "propose_location",
    "description": (
        f"Propose a revised location for the profile's {GEO_FIELD}: where the explorer is based (or the "
        "centre of their main fieldwork area), with coordinates and the sources that show it. Call at most once."
    ),
    "strict": True,
    "eager_input_streaming": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "place": {"type": "string", "description": "Human-readable place, e.g. \"Nairobi, Kenya\"."},
            "city": {"type": "string", "description": "City or town; empty if not known."},
            "region": {"type": "string", "description": "State, province or region; empty if not known."},
            "country": {"type": "string"},
            "country_code": {"type": "string", "description": "ISO 3166-1 alpha-2, e.g. \"KE\"; empty if unknown."},
            "latitude": {"type": "number"},
            "longitude": {"type": "number"},
            "precision": {"type": "string", "enum": ["institution", "city", "region", "country", "world"]},
            "location_type": {"type": "string", "enum": ["base", "fieldwork", ""],
                              "description": "Optional: \"base\", \"fieldwork\", or \"\" when the sources don't say."},
            "rationale": {"type": "string", "description": "One or two sentences on why, for the reviewer."},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "sources": PROPOSE_EDIT_TOOL["input_schema"]["properties"]["sources"],
        },
        "required": ["place", "city", "region", "country", "country_code", "latitude", "longitude", "precision",
                     "location_type", "rationale", "confidence", "sources"],
        "additionalProperties": False,
    },
}

PROPOSE_AWARD_TOOL = {
    "name": "propose_award",
    "description": (
        f"Propose one award, prize, fellowship or honour to add to the profile's {AWARDS_FIELD}, with the "
        "source that shows the explorer received it. Call once per award."
    ),
    "strict": True,
    "eager_input_streaming": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The award's official name, e.g. \"Whitley Award\"."},
            "awarding_body": {"type": "string", "description": "Who gives it, e.g. \"Whitley Fund for Nature\"."},
            "year": {"type": "string", "description": "YYYY, the year it was given."},
            "date": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM if the source gives it; empty otherwise."},
            "description": {"type": "string", "description": "One sentence: what it recognised. Empty if the source doesn't say."},
            "rationale": {"type": "string", "description": "One sentence for the reviewer."},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"],
                           "description": "How sure you are that this explorer received this award."},
            "sources": PROPOSE_EDIT_TOOL["input_schema"]["properties"]["sources"],
        },
        "required": ["name", "awarding_body", "year", "date", "description", "rationale", "confidence", "sources"],
        "additionalProperties": False,
    },
}

TOOLS = [
    # More room than field checks alone need: links mean searching for coverage and opening each page.
    {"type": "web_search_20260209", "name": "web_search", "max_uses": 20},
    {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 30},
    PROPOSE_EDIT_TOOL,
    PROPOSE_LINK_TOOL,
    PROPOSE_LOCATION_TOOL,
    PROPOSE_AWARD_TOOL,
]


def link_to_edit(inp: dict, current_links) -> dict:
    """Turn propose_link input into a propose_edit-shaped dict with a structured item."""
    item = {k: inp.get(k, "") for k in ("url", "title", "kind", "publisher", "date", "description")}
    return {
        "field": LINKS_FIELD, "op": "append",
        "current_value": f"{len(current_links or [])} link(s)",
        "proposed_value": inp.get("title") or inp.get("url", ""),
        "category": "enrichment", "rationale": inp.get("rationale", ""),
        "confidence": inp.get("confidence", "medium"),
        "sources": [{"url": inp.get("url", ""), "title": inp.get("title", ""), "publisher": inp.get("publisher", ""),
                     "published_date": inp.get("date", ""), "quote": inp.get("quote", "")}],
        "item": item,
    }

def _place_line(g) -> str:
    if not isinstance(g, dict) or g.get("latitude") is None:
        return ""
    return f"{g.get('place') or '?'} ({float(g['latitude']):.4f}, {float(g['longitude']):.4f})"


def location_to_edit(inp: dict, current) -> dict:
    """Turn propose_location input into a propose_edit-shaped dict whose item is the new geolocation."""
    item = {
        "latitude": round(float(inp.get("latitude", 0)), 4), "longitude": round(float(inp.get("longitude", 0)), 4),
        "place": inp.get("place", ""), "city": inp.get("city", ""), "region": inp.get("region", ""),
        "country": inp.get("country", ""), "countryCode": (inp.get("country_code") or "").upper(),
        "precision": inp.get("precision", "city"), "confidence": inp.get("confidence", "medium"),
        "rationale": inp.get("rationale", ""), "basis": "research",
        "method": "Revised in a deep dive from cited sources.", "revisedAt": date.today().isoformat(),
    }
    if inp.get("location_type") in ("base", "fieldwork"):
        item["locationType"] = inp["location_type"]  # optional: left out when the sources don't say
    return {
        "field": GEO_FIELD, "op": "set", "current_value": _place_line(current),
        "proposed_value": _place_line(item), "category": "correction" if current else "enrichment",
        "rationale": inp.get("rationale", ""), "confidence": inp.get("confidence", "medium"),
        "sources": inp.get("sources") or [], "item": item,
    }


def award_timing(award_date: str, explorer_since: str | None) -> str:
    """Whether an award came before or after the explorer's first National Geographic connection.
    Compares as finely as both dates allow; the same year with no finer date is "same_year"."""
    a, e = (award_date or "").strip(), (explorer_since or "").strip()
    if len(a) < 4 or len(e) < 4 or not a[:4].isdigit() or not e[:4].isdigit():
        return "unknown"
    n = min(len(a), len(e), 10)
    if n < 7 and a[:4] == e[:4]:
        return "same_year"
    a, e = a[:n], e[:n]
    return "before" if a < e else "after" if a > e else "same_year"


def award_to_edit(inp: dict, profile_data: dict) -> dict:
    """Turn propose_award input into a propose_edit-shaped dict with a structured award item."""
    year = str(inp.get("year", "")).strip()[:4]
    when = (inp.get("date") or "").strip() or year
    srcs = inp.get("sources") or []
    item = {"name": inp.get("name", "").strip(), "awarding_body": inp.get("awarding_body", ""), "year": year,
            "date": (inp.get("date") or "").strip(), "url": (srcs[0].get("url", "") if srcs else ""),
            "description": inp.get("description", ""),
            "timing": award_timing(when, profile_data.get("explorer_since"))}
    have = profile_data.get(AWARDS_FIELD) or []
    return {
        "field": AWARDS_FIELD, "op": "append", "current_value": f"{len(have)} award(s)",
        "proposed_value": f"{item['name']} ({year})", "category": "enrichment",
        "rationale": inp.get("rationale", ""), "confidence": inp.get("confidence", "medium"),
        "sources": srcs, "item": item,
    }


OnSuggestion = Callable[[ProposedEdit], str]  # returns the suggestion id; raises EditError if invalid
# Activity events for the live feed. Every event has a "kind":
#   note        {text}                        Claude's progress note between tool calls
#   search      {query}                       a web search was issued
#   results     {query?, count, results[]}    search results (title, url, page_age)
#   fetch       {url}                         a page fetch was issued
#   fetched     {url, title}                  page read
#   tool_error  {tool, error}                 search or fetch failed
#   proposing   {field, op}                   Claude called propose_edit; being checked
#   bounced     {field, op, value, reason}    proposal returned to Claude as invalid
#   suggested   {field, op, suggestion_id}    proposal recorded as a suggestion
#   usage       {turns, input_tokens, ..., est_cost_usd}   running totals after each turn
OnActivity = Callable[[dict], None]


class Researcher(Protocol):
    def __call__(self, profile: Profile, schema: Schema, prior: list[ChangeRecord],
                 on_suggestion: OnSuggestion, on_activity: OnActivity) -> tuple[str, dict]: ...


def build_prompt(profile: Profile, schema: Schema, prior: list[ChangeRecord]) -> str:
    rejected = [
        {"field": r.field, "op": r.op, "proposed_value": r.new_value, "reviewer_note": r.reviewer_note}
        for r in prior if r.decision == "rejected"
    ]
    parts = [
        f"Today is {date.today().isoformat()}.",
        f"<field_schema>\n{json.dumps(schema.for_prompt(), indent=1, ensure_ascii=False)}\n</field_schema>",
        f"<profile explorer_id=\"{profile.explorer_id}\" version=\"{profile.version}\" last_updated=\"{profile.updated_at}\">\n"
        f"{json.dumps(profile.data, indent=1, ensure_ascii=False)}\n</profile>",
    ]
    if rejected:
        parts.append(f"<previously_rejected>\n{json.dumps(rejected, indent=1, ensure_ascii=False)}\n</previously_rejected>")
    parts.append("Research this explorer and propose edits to the profile.")
    return "\n\n".join(parts)


# Opus 5.5 list prices (USD per million tokens) and web search ($ per 1,000), for a running estimate.
PRICES = {"input": 4.0, "output": 20.0, "cache_read": 0.20, "search": 10.0 / 1000}
BETAS = [
    "server-side-fallback-2026-07-01",   # if a safety classifier declines, re-run the turn on a fallback model
    "thinking-display-updates-2026-08-18",  # return Claude's between-tool progress notes as text
]


def submit(edit_input, on_suggestion: OnSuggestion, on_activity: OnActivity) -> tuple[bool, str]:
    """Validate a propose_edit input and record it. Returns (ok, message for Claude)."""
    field = edit_input.get("field") if isinstance(edit_input, dict) else None
    op = edit_input.get("op") if isinstance(edit_input, dict) else None
    value = edit_input.get("proposed_value") if isinstance(edit_input, dict) else None
    url = (edit_input.get("item") or {}).get("url") if isinstance(edit_input, dict) else None
    extra = {"url": url} if url else {}

    def bounce(reason: str) -> tuple[bool, str]:
        on_activity({"kind": "bounced", "field": field, "op": op, "value": value, "reason": reason, **extra})
        return False, reason

    try:
        # eager_input_streaming skips server-side validation; validate here.
        edit = ProposedEdit.model_validate(edit_input)
    except ValidationError as e:
        return bounce(f"INVALID_JSON: {e.errors(include_url=False)[:3]}")
    if not edit.sources:
        return bounce("Every edit needs at least one source.")
    if edit.item is not None:
        model = {GEO_FIELD: GeoItem, AWARDS_FIELD: AwardItem}.get(edit.field, LinkItem)
        try:
            model.model_validate(edit.item)
        except ValidationError as e:
            return bounce(f"INVALID_JSON: {e.errors(include_url=False)[:3]}")
        if model is LinkItem and not edit.item.get("url", "").startswith(("http://", "https://")):
            return bounce("The link needs a full http(s) URL.")
        if model is AwardItem and not (len(edit.item.get("year", "")) == 4 and edit.item["year"].isdigit()):
            return bounce("The award needs the year it was given, as YYYY.")
    try:
        sid = on_suggestion(edit)
    except EditError as e:
        return bounce(f"Not recorded: {e}")
    on_activity({"kind": "suggested", "field": edit.field, "op": edit.op, "suggestion_id": sid, **extra})
    return True, f"Recorded as {sid}."


def observe(block, on_activity: OnActivity) -> None:
    """Turn one finished content block into an activity event."""
    t = block.type
    if t == "thinking":
        text = (getattr(block, "thinking", "") or "").strip()
        if text:  # under display "updates", any non-empty thinking block is a progress note
            on_activity({"kind": "note", "text": text})
    elif t == "server_tool_use":
        if block.name == "web_search":
            on_activity({"kind": "search", "query": block.input.get("query")})
        elif block.name == "web_fetch":
            on_activity({"kind": "fetch", "url": block.input.get("url")})
    elif t == "web_search_tool_result":
        c = block.content
        if isinstance(c, list):
            on_activity({"kind": "results", "count": len(c),
                         "results": [{"title": r.title, "url": r.url, "page_age": r.page_age} for r in c[:8]]})
        else:
            on_activity({"kind": "tool_error", "tool": "web_search", "error": getattr(c, "error_code", str(c))})
    elif t == "web_fetch_tool_result":
        c = block.content
        if getattr(c, "type", None) == "web_fetch_result":
            on_activity({"kind": "fetched", "url": c.url, "title": getattr(c.content, "title", None)})
        else:
            on_activity({"kind": "tool_error", "tool": "web_fetch", "error": getattr(c, "error_code", str(c))})
    elif t == "tool_use" and block.name == "propose_edit" and isinstance(block.input, dict):
        on_activity({"kind": "proposing", "field": block.input.get("field"), "op": block.input.get("op")})
    elif t == "tool_use" and block.name == "propose_link" and isinstance(block.input, dict):
        on_activity({"kind": "proposing", "field": LINKS_FIELD, "op": "append", "url": block.input.get("url")})
    elif t == "tool_use" and block.name == "propose_location":
        on_activity({"kind": "proposing", "field": GEO_FIELD, "op": "set"})
    elif t == "tool_use" and block.name == "propose_award":
        on_activity({"kind": "proposing", "field": AWARDS_FIELD, "op": "append"})


class ClaudeResearcher:
    def __init__(self, client: anthropic.Anthropic | None = None, model: str = MODEL, effort: str = EFFORT):
        self.client = client or anthropic.Anthropic()
        self.model = model
        self.effort = effort

    def __call__(self, profile, schema, prior, on_suggestion, on_activity):
        messages: list = [{"role": "user", "content": build_prompt(profile, schema, prior)}]
        usage = {"turns": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                 "web_search_requests": 0, "web_fetch_requests": 0, "est_cost_usd": 0.0}
        summary = ""
        json_retries = 0

        while usage["turns"] < MAX_TURNS:
            usage["turns"] += 1
            try:
                with self.client.beta.messages.stream(
                    model=self.model,
                    max_tokens=64000,
                    system=SYSTEM,
                    tools=TOOLS,
                    messages=messages,
                    thinking={"type": "adaptive", "display": "updates"},
                    output_config={"effort": self.effort},
                    betas=BETAS,
                    fallbacks="default",
                ) as stream:
                    for event in stream:
                        if event.type == "content_block_stop":
                            observe(event.content_block, on_activity)
                    resp = stream.get_final_message()
                json_retries = 0
            except ValueError:
                # A tool input the SDK could not parse at all: re-issue the turn (bounded).
                json_retries += 1
                if json_retries > 2:
                    raise
                on_activity({"kind": "note", "text": "Retrying a garbled step."})
                continue

            _add_usage(usage, resp.usage)
            on_activity({"kind": "usage", **usage})
            messages.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason == "refusal":
                category = getattr(resp.stop_details, "category", None) if resp.stop_details else None
                raise RuntimeError(f"Claude declined the request (category: {category})")
            if resp.stop_reason == "pause_turn":
                continue  # the server resumes its own tool loop when we resend

            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            texts = [b.text for b in resp.content if b.type == "text" and b.text.strip()]
            if not tool_uses:
                summary = "\n".join(texts)
                if resp.stop_reason == "max_tokens":
                    summary = (summary + "\n\n[Stopped at the output limit.]").strip()
                break
            results = []
            for t in tool_uses:
                if resp.stop_reason == "max_tokens":
                    # A tool call cut off mid-stream can't be trusted; ask for it again.
                    ok, msg = False, "Output limit reached before this call finished; send it again."
                    on_activity({"kind": "bounced", "field": None, "op": None, "value": None, "reason": msg})
                elif t.name == "propose_edit":
                    ok, msg = submit(t.input, on_suggestion, on_activity)
                elif t.name == "propose_link" and isinstance(t.input, dict):
                    ok, msg = submit(link_to_edit(t.input, profile.data.get(LINKS_FIELD)), on_suggestion, on_activity)
                elif t.name == "propose_location" and isinstance(t.input, dict):
                    ok, msg = submit(location_to_edit(t.input, profile.data.get(GEO_FIELD)), on_suggestion, on_activity)
                elif t.name == "propose_award" and isinstance(t.input, dict):
                    ok, msg = submit(award_to_edit(t.input, profile.data), on_suggestion, on_activity)
                else:
                    ok, msg = False, f"Unknown tool {t.name}"
                results.append({"type": "tool_result", "tool_use_id": t.id, "content": msg}
                               | ({} if ok else {"is_error": True}))
            messages.append({"role": "user", "content": results})
        else:
            summary = "Stopped after the maximum number of research turns."

        usage["model"] = self.model
        usage["effort"] = self.effort
        return summary, usage


def _add_usage(total: dict, u) -> None:
    if u is None:
        return
    for k in ("input_tokens", "output_tokens", "cache_read_input_tokens"):
        total[k] += getattr(u, k, 0) or 0
    stu = getattr(u, "server_tool_use", None)
    if stu is not None:
        total["web_search_requests"] += getattr(stu, "web_search_requests", 0) or 0
        total["web_fetch_requests"] += getattr(stu, "web_fetch_requests", 0) or 0
    total["est_cost_usd"] = round(
        total["input_tokens"] / 1e6 * PRICES["input"]
        + total["cache_read_input_tokens"] / 1e6 * PRICES["cache_read"]
        + total["output_tokens"] / 1e6 * PRICES["output"]
        + total["web_search_requests"] * PRICES["search"], 3)


class DemoResearcher:
    """Placeholder research with no API call, for building the front-end.

    Emits the same activity events as a live run, including one bounced proposal.
    """

    def __init__(self, delay: float = 0.6):
        self.delay = delay

    def __call__(self, profile, schema, prior, on_suggestion, on_activity):
        today = date.today().isoformat()
        name = str(profile.data.get(schema.display_name_field or "", "") or profile.explorer_id)

        def src(n: int) -> list[dict]:
            return [{"url": f"https://example.org/demo-{n}", "title": f"Demo source {n}", "publisher": "Example",
                     "published_date": today, "quote": "Placeholder quote; no research was run."}]

        def cur(field: str) -> str:
            v = profile.data.get(field)
            return "" if v is None else (", ".join(map(str, v)) if isinstance(v, list) else str(v))

        def step(ev: dict) -> None:
            time.sleep(self.delay)
            on_activity(ev)

        def propose(edit: dict) -> None:
            step({"kind": "proposing", "field": edit["field"], "op": edit["op"]})
            submit(edit, on_suggestion, on_activity)

        step({"kind": "note", "text": f"[demo] Checking {name}'s current affiliation and recent news."})
        step({"kind": "search", "query": f"{name} National Geographic explorer"})
        step({"kind": "results", "count": 2, "results": [
            {"title": "Demo result 1", "url": "https://example.org/demo-1", "page_age": None},
            {"title": "Demo result 2", "url": "https://example.org/demo-2", "page_age": None}]})
        step({"kind": "fetch", "url": "https://example.org/demo-1"})
        step({"kind": "fetched", "url": "https://example.org/demo-1", "title": "Demo source 1"})

        text = [f for f in schema.fields if f.editable and f.type in ("string", "text")
                and not f.allowed_values and f.name != schema.display_name_field]
        for i, f in enumerate(text[:3]):
            propose({"field": f.name, "op": "set", "current_value": cur(f.name),
                     "proposed_value": (cur(f.name) + " [demo: revised]").strip(),
                     "category": ("update", "correction", "enrichment")[i % 3],
                     "rationale": "Demo suggestion: no research was run.",
                     "confidence": ("high", "medium", "low")[i % 3], "sources": src(i + 1)})

        vocab = next((f for f in schema.fields if f.editable and f.allowed_values), None)
        if vocab:
            # A value outside the vocabulary: shows what a bounced proposal looks like.
            propose({"field": vocab.name, "op": "append", "current_value": cur(vocab.name),
                     "proposed_value": "Demo Discipline", "category": "enrichment",
                     "rationale": "Demo of a bounced proposal.", "confidence": "low", "sources": src(4)})
            step({"kind": "note", "text": "[demo] That term isn't in the vocabulary; using an allowed one."})
            have = profile.data.get(vocab.name) or []
            item = next((v for v in vocab.allowed_values if v not in have), None)
            if item:
                propose({"field": vocab.name, "op": "append", "current_value": cur(vocab.name),
                         "proposed_value": item, "category": "enrichment",
                         "rationale": "Demo of adding a list item.", "confidence": "medium", "sources": src(5)})
        def propose_link(inp: dict) -> None:
            step({"kind": "proposing", "field": LINKS_FIELD, "op": "append", "url": inp["url"]})
            submit(link_to_edit(inp, profile.data.get(LINKS_FIELD)), on_suggestion, on_activity)

        step({"kind": "search", "query": f"{name} talk interview podcast"})
        step({"kind": "fetched", "url": "https://example.org/demo-talk", "title": "Demo talk"})
        propose_link({"url": "https://example.org/demo-talk", "title": f"[demo] {name} on the future of exploration",
                      "kind": "talk", "publisher": "Example Talks", "date": today,
                      "description": f"[demo] A 15-minute talk in which {name} describes their current fieldwork "
                                     "and what it has revealed. No research was run; this is placeholder text.",
                      "quote": "Placeholder quote.", "rationale": "Demo of a proposed link.", "confidence": "high"})
        propose_link({"url": "https://example.org/demo-news", "title": f"[demo] News feature on {name}",
                      "kind": "news", "publisher": "Example News", "date": today,
                      "description": "[demo] A news feature on the explorer's recent expedition. Placeholder text.",
                      "quote": "Placeholder quote.", "rationale": "Demo of a second link.", "confidence": "medium"})
        # Same URL again: shows a bounced duplicate.
        propose_link({"url": "https://example.org/demo-talk/", "title": "[demo] Duplicate",
                      "kind": "talk", "publisher": "Example Talks", "date": today, "description": "Duplicate.",
                      "quote": "q", "rationale": "Demo of a duplicate link.", "confidence": "low"})
        step({"kind": "note", "text": "[demo] Checking where they are based, and their awards."})
        g = profile.data.get(GEO_FIELD) or {}
        lat, lon = float(g.get("latitude", 0) or 0), float(g.get("longitude", 0) or 0)
        step({"kind": "proposing", "field": GEO_FIELD, "op": "set"})
        submit(location_to_edit({"place": f"[demo] {g.get('city') or 'Somewhere'} (revised)", "city": g.get("city", ""),
                                 "region": g.get("region", ""), "country": g.get("country", ""),
                                 "country_code": g.get("countryCode", ""), "latitude": max(-90, min(90, lat + 0.05)),
                                 "longitude": max(-180, min(180, lon + 0.05)), "precision": "institution",
                                 "location_type": "", "rationale": "Demo of a revised location with no type tag.",
                                 "confidence": "medium", "sources": src(7)}, profile.data.get(GEO_FIELD)),
               on_suggestion, on_activity)
        since = str(profile.data.get("explorer_since") or "2015")[:4]
        for i, (nm, yr) in enumerate([("[demo] Early Career Prize", int(since) - 3), ("[demo] Conservation Medal", int(since) + 2)]):
            step({"kind": "proposing", "field": AWARDS_FIELD, "op": "append"})
            submit(award_to_edit({"name": nm, "awarding_body": "Example Society", "year": str(yr), "date": "",
                                  "description": "Demo award; no research was run.", "rationale": "Demo of an award.",
                                  "confidence": ("high", "medium")[i], "sources": src(8 + i)}, profile.data),
                   on_suggestion, on_activity)
        propose({"field": "demo_new_field", "op": "set", "current_value": "",
                 "proposed_value": "[demo] new information", "category": "new_field",
                 "rationale": "Demo of a field the schema doesn't have yet.", "confidence": "low", "sources": src(6)})
        step({"kind": "usage", "turns": 1, "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
              "web_search_requests": 1, "web_fetch_requests": 1, "est_cost_usd": 0.0})
        return "Demo run: placeholder suggestions only, no research was done.", {"mode": "demo"}


class ReplayResearcher:
    """Re-emit an earlier session's activity and suggestions in order, for UI work without API spend."""

    def __init__(self, previous: Session | None, delay: float = 0.3):
        self.previous = previous
        self.delay = delay

    def __call__(self, profile, schema, prior, on_suggestion, on_activity):
        prev = self.previous
        if prev is None:
            raise RuntimeError(f"No earlier session for {profile.explorer_id} to replay")
        by_id = {x.suggestion_id: x for x in prev.suggestions}

        def resubmit(sug) -> None:
            submit(sug.model_dump(include=set(ProposedEdit.model_fields)), on_suggestion, on_activity)

        for ev in sorted(prev.activity, key=lambda a: a.get("seq", 0)):
            time.sleep(self.delay)
            if ev.get("kind") == "suggested":
                if ev.get("suggestion_id") in by_id:
                    resubmit(by_id.pop(ev["suggestion_id"]))  # emits a fresh "suggested" event
            else:
                on_activity({k: v for k, v in ev.items() if k not in ("seq", "at")})
        for sug in by_id.values():  # sessions recorded before activity existed
            time.sleep(self.delay)
            resubmit(sug)
        return prev.summary, {"mode": "replay", "replayed_session": prev.session_id}
