"""Ask: a chat over the whole explorer dataset.

Claude answers questions ("How many explorers work with chimpanzees?") by calling three local
tools over every current profile: search_explorers (text and filters, with snippets),
count_explorers (group and count), and get_explorer (one full profile). Nothing is sent to the
web. The conversation (tool calls included) is kept in memory per chat_id, so follow-up
questions work until the server restarts.

`ChatService.ask` yields events for the page, one dict each:
  {"type": "chat", "chat_id"}                 first, always
  {"type": "turn"}                            a new model turn begins
  {"type": "text", "text"}                    streamed answer text (of the current turn)
  {"type": "tool", "name", "input", "summary"} a tool ran; text so far in this turn was a note
  {"type": "done", "usage"} | {"type": "error", "error"}
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections import Counter
from typing import Iterator, Literal

import anthropic
from pydantic import BaseModel, Field, ValidationError

from .config import MODEL
from .store import ProfileStore

CHAT_EFFORT = os.environ.get("EXPLORERS_CHAT_EFFORT", "medium")
MAX_TURNS = 12
MAX_CHATS = 200
PRICES = {"input": 4.0, "output": 20.0}

SECTIONS = ("name", "role", "disciplines", "bio", "grants", "awards", "links")
GROUPS = ("scientific_discipline", "technical_discipline", "country", "explorer_since_year",
          "location_type", "grant_focus_area", "affiliation", "connection_point")

SYSTEM = """\
You answer questions about the National Geographic Society's directory of active Explorers: \
{n} profiles, each with name, current title and affiliation, self-described discipline, \
scientific and technical disciplines (fixed vocabularies), explorer_since date, a web \
biography, National Geographic grants (title, focus area, location, summary), awards, external \
links, and a geolocation point (a best guess from the profile text unless a deep dive revised \
it). Answer only from this data, using the tools; never from memory about people.

How to answer:
- Search before you answer. Use regular-expression stems that catch variants and synonyms \
(e.g. `chimp|bonobo` or `coral ?reef`), and run several searches when one term could miss \
people (common names, Latin names, related words).
- A text match is not proof. Read the snippets and count only explorers whose work genuinely \
fits the question; say how many matched the search and how many you counted, and what you \
searched. If there are more matches than one page shows, page with offset before counting.
- For "how many by X" questions use count_explorers. For details about one person, get_explorer.
- Link every explorer you name to their profile as a Markdown link: [Full Name](/explorers/<id>).
- Be concise: lead with the answer (the number, or the short list), then a brief list of the \
explorers with a few words on each, then one line on method or caveats. Use Markdown lists; \
use a table only for counts by category. Don't narrate your tool calls in the final answer.
- Locations are approximate and may be a home base or a fieldwork area. The directory covers \
active explorers only."""

_FILTERS = {
    "scientific_discipline": {"type": ["string", "null"], "description": "Exact value from the scientific_disciplines vocabulary, e.g. Ecologist."},
    "technical_discipline": {"type": ["string", "null"], "description": "Exact value from the technical_disciplines vocabulary, e.g. Photographer."},
    "country": {"type": ["string", "null"], "description": "Country of the explorer's geolocation (name or ISO code)."},
    "since_from": {"type": ["integer", "null"], "description": "Earliest explorer_since year, inclusive."},
    "since_to": {"type": ["integer", "null"], "description": "Latest explorer_since year, inclusive."},
}

TOOLS = [
    {
        "name": "search_explorers",
        "description": (
            "Find explorers whose profile text matches a case-insensitive regular expression, optionally "
            "filtered. Returns the total number of matching explorers and one page of them, each with id, "
            "name, role, country and up to three snippets showing the match. Text may be empty to list by "
            "filters alone."),
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Python regular expression, case-insensitive. Empty for none."},
                "sections": {"type": "array", "items": {"type": "string", "enum": list(SECTIONS)},
                             "description": "Where to look; empty means everywhere. role = title and affiliation."},
                **_FILTERS,
                "limit": {"type": "integer", "description": "Page size, 1-60."},
                "offset": {"type": "integer", "description": "Skip this many matches (for paging)."},
            },
            "required": ["text", "sections", *_FILTERS, "limit", "offset"],
            "additionalProperties": False,
        },
    },
    {
        "name": "count_explorers",
        "description": (
            "Count explorers grouped by a field, after the same text and filters as search_explorers. "
            "Returns the total and the top groups with counts. List fields count each value once per explorer."),
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "group_by": {"type": "string", "enum": list(GROUPS)},
                "text": {"type": "string", "description": "Optional regular expression, as in search_explorers. Empty for none."},
                "sections": {"type": "array", "items": {"type": "string", "enum": list(SECTIONS)}},
                **_FILTERS,
                "top": {"type": "integer", "description": "How many groups to return, 1-100."},
            },
            "required": ["group_by", "text", "sections", *_FILTERS, "top"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_explorer",
        "description": "One explorer's full profile: role, disciplines, biography, grants, awards, links and location.",
        "strict": True,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "The explorer id (slug) from a search result."}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
]


class _Filters(BaseModel):
    text: str = ""
    sections: list[Literal[SECTIONS]] = []  # type: ignore[valid-type]
    scientific_discipline: str | None = None
    technical_discipline: str | None = None
    country: str | None = None
    since_from: int | None = None
    since_to: int | None = None


class SearchIn(_Filters):
    limit: int = Field(25, ge=1, le=60)
    offset: int = Field(0, ge=0)


class CountIn(_Filters):
    group_by: Literal[GROUPS]  # type: ignore[valid-type]
    top: int = Field(30, ge=1, le=100)


class GetIn(BaseModel):
    id: str


# ---------- the index ----------

def _s(v) -> str:
    return v if isinstance(v, str) else ""


def _entry(p) -> dict:
    d = p.data
    g = d.get("geolocation") if isinstance(d.get("geolocation"), dict) else {}
    grants = [x for x in d.get("grants") or [] if isinstance(x, dict)]
    awards = [x for x in d.get("awards") or [] if isinstance(x, dict)]
    links = [x for x in d.get("external_links") or [] if isinstance(x, dict)]
    sci = [x for x in d.get("scientific_disciplines") or [] if isinstance(x, str)]
    tech = [x for x in d.get("technical_disciplines") or [] if isinstance(x, str)]
    since = _s(d.get("explorer_since"))
    e = {
        "id": p.explorer_id,
        "name": _s(d.get("full_name")) or p.explorer_id,
        "title": _s(d.get("title")),
        "affiliation": _s(d.get("primary_affiliation")),
        "since": int(since[:4]) if since[:4].isdigit() else None,
        "sci": sci, "tech": tech,
        "country": _s(g.get("country")), "cc": _s(g.get("countryCode")),
        "place": _s(g.get("place")), "ltype": _s(g.get("locationType")),
        "focus_areas": sorted({_s(x.get("focusArea")) for x in grants if x.get("focusArea")}),
        "points": [x.strip() for x in _s(d.get("explorer_connection_points")).split(",") if x.strip()],
        "text": {
            "name": _s(d.get("full_name")),
            "role": " · ".join(filter(None, [_s(d.get("title")), _s(d.get("primary_affiliation")), _s(d.get("main_title"))])),
            "disciplines": " · ".join(filter(None, [_s(d.get("self_described_discipline")), *sci, *tech])),
            "bio": _s(d.get("web_biography")),
            "grants": "\n".join(" · ".join(filter(None, [_s(x.get(k)) for k in ("title", "focus", "focusArea", "location", "summary")])) for x in grants),
            "awards": "\n".join(" · ".join(filter(None, [_s(x.get(k)) for k in ("name", "awarding_body", "year", "description")])) for x in awards),
            "links": "\n".join(" · ".join(filter(None, [_s(x.get(k)) for k in ("title", "publisher", "description")])) for x in links),
        },
    }
    e["all"] = "\n".join(e["text"].values())  # one quick test before looking section by section
    return e


class Index:
    """Flat, searchable view of every current profile, rebuilt per profile when its version changes."""

    def __init__(self, profiles: ProfileStore):
        self.profiles = profiles
        self._cache: dict[str, tuple[int, dict]] = {}
        self._lock = threading.Lock()
        self._entries: list[dict] = []
        self._at = 0.0

    def entries(self) -> list[dict]:
        """Every profile, re-checked against disk at most every few seconds (a check stats 5k files)."""
        with self._lock:
            if self._entries and time.monotonic() - self._at < 5:
                return self._entries
            out = []
            for p in self.profiles.all():
                hit = self._cache.get(p.explorer_id)
                if not hit or hit[0] != p.version:
                    hit = (p.version, _entry(p))
                    self._cache[p.explorer_id] = hit
                out.append(hit[1])
            self._entries, self._at = out, time.monotonic()
            return out

    # --- tools ---

    def _match(self, f: _Filters) -> list[tuple[dict, list[str]]]:
        rx = re.compile(f.text, re.I) if f.text.strip() else None
        sections = f.sections or list(SECTIONS)
        country = (f.country or "").strip().lower()
        out = []
        for e in self.entries():
            if f.scientific_discipline and f.scientific_discipline.lower() not in (x.lower() for x in e["sci"]):
                continue
            if f.technical_discipline and f.technical_discipline.lower() not in (x.lower() for x in e["tech"]):
                continue
            if country and country not in (e["country"].lower(), e["cc"].lower()):
                continue
            if f.since_from and (e["since"] is None or e["since"] < f.since_from):
                continue
            if f.since_to and (e["since"] is None or e["since"] > f.since_to):
                continue
            snippets: list[str] = []
            if rx:
                if not rx.search(e["all"]):
                    continue
                for sec in sections:
                    t = e["text"][sec]
                    for m in rx.finditer(t):
                        if len(snippets) >= 3:
                            break
                        a, b = max(0, m.start() - 90), min(len(t), m.end() + 90)
                        snippets.append(f"[{sec}] " + ("…" if a else "") + t[a:b].replace("\n", " ") + ("…" if b < len(t) else ""))
                    if len(snippets) >= 3:
                        break
                if not snippets:
                    continue
            out.append((e, snippets))
        out.sort(key=lambda t: t[0]["name"].lower())
        return out

    def search(self, inp: SearchIn) -> dict:
        hits = self._match(inp)
        page = hits[inp.offset: inp.offset + inp.limit]
        return {"total": len(hits), "offset": inp.offset, "returned": len(page),
                "explorers": [{"id": e["id"], "name": e["name"],
                               "role": " · ".join(filter(None, [e["title"], e["affiliation"]])),
                               "country": e["country"], "since": e["since"], "snippets": sn}
                              for e, sn in page]}

    def count(self, inp: CountIn) -> dict:
        hits = self._match(inp)
        c: Counter = Counter()
        for e, _ in hits:
            keys = {
                "scientific_discipline": e["sci"] or ["(none)"],
                "technical_discipline": e["tech"] or ["(none)"],
                "country": [e["country"] or "(unknown)"],
                "explorer_since_year": [str(e["since"]) if e["since"] else "(unknown)"],
                "location_type": [e["ltype"] or "(not stated)"],
                "grant_focus_area": e["focus_areas"] or ["(no grants)"],
                "affiliation": [e["affiliation"] or "(none)"],
                "connection_point": e["points"] or ["(none)"],
            }[inp.group_by]
            c.update(set(keys))
        return {"total_explorers": len(hits), "distinct_groups": len(c),
                "groups": [{"value": k, "count": v} for k, v in c.most_common(inp.top)]}

    def get(self, inp: GetIn) -> dict:
        p = self.profiles.get(inp.id)  # KeyError if missing
        d = p.data
        g = d.get("geolocation") if isinstance(d.get("geolocation"), dict) else {}
        return {
            "id": p.explorer_id, "name": d.get("full_name"), "title": d.get("title"),
            "affiliation": d.get("primary_affiliation"), "explorer_since": d.get("explorer_since"),
            "self_described_discipline": d.get("self_described_discipline"),
            "scientific_disciplines": d.get("scientific_disciplines"), "technical_disciplines": d.get("technical_disciplines"),
            "connection_points": d.get("explorer_connection_points"),
            "location": {k: g.get(k) for k in ("place", "locationType", "precision", "confidence")} if g else None,
            "biography": d.get("web_biography"),
            "grants": [{k: (x.get(k) or "")[:500] if k == "summary" else x.get(k) for k in ("title", "focusArea", "location", "start", "summary")}
                       for x in d.get("grants") or [] if isinstance(x, dict)],
            "awards": [{k: x.get(k) for k in ("name", "awarding_body", "year", "timing")} for x in d.get("awards") or [] if isinstance(x, dict)],
            "links": [{k: x.get(k) for k in ("title", "kind", "publisher", "date")} for x in d.get("external_links") or [] if isinstance(x, dict)][:15],
        }

    def run(self, name: str, raw) -> tuple[dict | str, str, bool]:
        """Run one tool. Returns (result, one-line summary for the page, ok)."""
        try:
            if name == "search_explorers":
                inp = SearchIn.model_validate(raw)
                r = self.search(inp)
                return r, f"{r['total']:,} explorer{'' if r['total'] == 1 else 's'}", True
            if name == "count_explorers":
                inp = CountIn.model_validate(raw)
                r = self.count(inp)
                return r, f"{r['total_explorers']:,} explorers in {r['distinct_groups']:,} groups", True
            if name == "get_explorer":
                r = self.get(GetIn.model_validate(raw))
                return r, r.get("name") or r["id"], True
            return f"Unknown tool {name}", "unknown tool", False
        except ValidationError as e:
            return f"Invalid input: {e.errors()[:3]}", "invalid input", False
        except re.error as e:
            return f"Invalid regular expression: {e}", "invalid pattern", False
        except KeyError:
            return f"No explorer with that id: {raw.get('id') if isinstance(raw, dict) else raw!r}", "not found", False


# ---------- conversations ----------

def describe(name: str, inp: dict) -> dict:
    """The tool input the page shows (drops empty filters)."""
    return {k: v for k, v in (inp or {}).items() if v not in (None, "", []) and not (k == "offset" and v == 0)}


class ChatService:
    def __init__(self, profiles: ProfileStore, mode: str = "live", client: anthropic.Anthropic | None = None):
        self.index = Index(profiles)
        self.mode = mode
        self._client = client
        self.chats: dict[str, dict] = {}
        self._lock = threading.Lock()

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic()
        return self._client

    def _chat(self, chat_id: str | None) -> tuple[str, dict]:
        with self._lock:
            if chat_id and chat_id in self.chats:
                return chat_id, self.chats[chat_id]
            if len(self.chats) >= MAX_CHATS:
                oldest = min(self.chats, key=lambda k: self.chats[k]["at"])
                del self.chats[oldest]
            cid = chat_id or "chat_" + secrets.token_hex(6)
            self.chats[cid] = {"messages": [], "at": time.time(), "busy": False}
            return cid, self.chats[cid]

    def ask(self, question: str, chat_id: str | None = None) -> Iterator[dict]:
        cid, chat = self._chat(chat_id)
        yield {"type": "chat", "chat_id": cid}
        if chat["busy"]:
            yield {"type": "error", "error": "This chat is still answering the last question."}
            return
        chat["busy"] = True
        chat["at"] = time.time()
        try:
            gen = self._demo(question) if self.mode != "live" else self._live(question, chat["messages"])
            yield from gen
        except anthropic.APIError as e:
            yield {"type": "error", "error": f"Claude API error: {getattr(e, 'message', str(e))}"}
        except Exception as e:  # noqa: BLE001 - report anything to the page rather than drop the stream
            yield {"type": "error", "error": f"{type(e).__name__}: {e}"}
        finally:
            chat["busy"] = False

    def _live(self, question: str, history: list) -> Iterator[dict]:
        messages = history + [{"role": "user", "content": question}]
        system = SYSTEM.format(n=f"{len(self.index.entries()):,}")
        usage = {"turns": 0, "input_tokens": 0, "output_tokens": 0}
        while usage["turns"] < MAX_TURNS:
            usage["turns"] += 1
            yield {"type": "turn"}
            with self.client.messages.stream(
                model=MODEL, max_tokens=16000, system=system, tools=TOOLS, messages=messages,
                thinking={"type": "adaptive"}, output_config={"effort": CHAT_EFFORT},
            ) as stream:
                for ev in stream:
                    if ev.type == "content_block_delta" and ev.delta.type == "text_delta":
                        yield {"type": "text", "text": ev.delta.text}
                resp = stream.get_final_message()
            for k in ("input_tokens", "output_tokens"):
                usage[k] += getattr(resp.usage, k, 0) or 0
            messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason == "refusal":
                yield {"type": "error", "error": "Claude declined to answer that."}
                break
            if resp.stop_reason == "pause_turn":
                continue
            uses = [b for b in resp.content if b.type == "tool_use"]
            if not uses:
                if resp.stop_reason == "max_tokens":
                    yield {"type": "text", "text": "\n\n*[Stopped at the output limit.]*"}
                break
            results = []
            for u in uses:
                if resp.stop_reason == "max_tokens":
                    out, summary, ok = "Output limit reached before this call finished; send it again.", "cut off", False
                else:
                    out, summary, ok = self.index.run(u.name, u.input)
                yield {"type": "tool", "name": u.name, "input": describe(u.name, u.input if isinstance(u.input, dict) else {}),
                       "summary": summary, "ok": ok}
                results.append({"type": "tool_result", "tool_use_id": u.id,
                                "content": out if isinstance(out, str) else _json(out)} | ({} if ok else {"is_error": True}))
            messages.append({"role": "user", "content": results})
        else:
            yield {"type": "text", "text": "\n\n*[Stopped after the maximum number of steps.]*"}
        history[:] = messages  # keep the whole exchange, tool calls included, for follow-ups
        usage["est_cost_usd"] = round(usage["input_tokens"] / 1e6 * PRICES["input"] + usage["output_tokens"] / 1e6 * PRICES["output"], 3)
        usage["model"] = MODEL
        yield {"type": "done", "usage": usage}

    def _demo(self, question: str) -> Iterator[dict]:
        """No API call: search the longest word of the question and list the matches."""
        yield {"type": "turn"}
        words = [w for w in re.findall(r"[a-zA-Z]{4,}", question) if w.lower() not in _STOP]
        term = max(words, key=len).lower() if words else ""
        stem = term[:-1] if term.endswith("s") and len(term) > 4 else term
        inp = {"text": re.escape(stem), "sections": [], "limit": 10, "offset": 0}
        out, summary, ok = self.index.run("search_explorers", inp)
        time.sleep(0.4)
        yield {"type": "tool", "name": "search_explorers", "input": describe("search_explorers", inp), "summary": summary, "ok": ok}
        time.sleep(0.3)
        if not stem or not ok or not out["total"]:
            text = f"No explorer profiles mention “{stem or question}”. *(Demo mode: a keyword search, no Claude.)*"
        else:
            lines = [f"**{out['total']:,}** explorer profiles mention “{stem}”.", ""]
            lines += [f"- [{e['name']}](/explorers/{e['id']}) — {e['role'] or e['country'] or 'Explorer'}" for e in out["explorers"]]
            if out["total"] > len(out["explorers"]):
                lines.append(f"- …and {out['total'] - len(out['explorers']):,} more")
            lines += ["", "*Demo mode: a keyword search only. In live mode Claude reads the matches and counts the ones that fit.*"]
            text = "\n".join(lines)
        for i in range(0, len(text), 24):
            yield {"type": "text", "text": text[i:i + 24]}
            time.sleep(0.01)
        yield {"type": "done", "usage": {"turns": 1, "model": None, "est_cost_usd": 0}}


_STOP = {"many", "explorers", "explorer", "which", "what", "with", "work", "works", "working", "does", "have",
         "who", "that", "there", "their", "they", "from", "about", "show", "list", "most", "study", "studies"}


def _json(o) -> str:
    return json.dumps(o, ensure_ascii=False)
