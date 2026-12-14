"""Best-guess point location for every explorer, inferred by Claude from the profile text.

The point is where the explorer is based (home institution or city). When the profile gives
no base, it falls back to the centre of their main fieldwork area, and says so in
`location_type`. No web search: this reads only the record, so it is cheap enough to run on
every explorer through the Message Batches API (half price, results within about an hour).

Results are cached in data/geo/geolocations.jsonl (one line per explorer, last write wins),
so a rerun only fills gaps. `apply_results` writes them into the seed file and the profiles.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import date
from pathlib import Path
from typing import Iterable, Literal

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from pydantic import BaseModel, Field, ValidationError

from .config import MODEL, Paths
from .models import Profile, now
from .store import ProfileStore

FIELD = "geolocation"
EFFORT = "low"  # a reading task, not a research task
PROMPT_VERSION = "geo-v1"

SYSTEM = """\
You place National Geographic explorers on a map. From one explorer's profile record, give \
the single best-guess point for where they are based, with coordinates.

- Base location first: the city of their current primary affiliation or employer, or where \
the bio says they live or work. Prefer current information over past.
- Only if the record gives no base, use the centre of their main fieldwork area (from the bio \
or grant locations) and set location_type to "fieldwork".
- If you can only tell the country, use a representative point (the capital, or the centre of \
the region named) and set precision to "country".
- Use your own knowledge for the coordinates of a named city or institution; give them to \
four decimal places. Do not invent a precise point the record does not support: lower the \
precision and confidence instead.
- rationale: one short sentence naming the evidence (e.g. "Primary affiliation: University \
of Nairobi.").
- If the record has no location evidence at all, set confidence to "none" and give your best \
point anyway, with precision "country" or "world" as fits."""

SCHEMA = {
    "type": "object",
    "properties": {
        "place": {"type": "string", "description": "Human-readable place, e.g. \"Nairobi, Kenya\"."},
        "city": {"type": "string", "description": "City or town; empty if not known."},
        "region": {"type": "string", "description": "State, province or region; empty if not known."},
        "country": {"type": "string"},
        "country_code": {"type": "string", "description": "ISO 3166-1 alpha-2, e.g. \"KE\"; empty if unknown."},
        "latitude": {"type": "number"},
        "longitude": {"type": "number"},
        "location_type": {"type": "string", "enum": ["base", "fieldwork"]},
        "precision": {"type": "string", "enum": ["institution", "city", "region", "country", "world"]},
        "basis": {"type": "string", "enum": ["affiliation", "title", "bio", "grant_location", "several", "none"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low", "none"]},
        "rationale": {"type": "string"},
    },
    "required": ["place", "city", "region", "country", "country_code", "latitude", "longitude",
                 "location_type", "precision", "basis", "confidence", "rationale"],
    "additionalProperties": False,
}


class Geo(BaseModel):
    place: str
    city: str = ""
    region: str = ""
    country: str = ""
    country_code: str = ""
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    location_type: Literal["base", "fieldwork"]
    precision: Literal["institution", "city", "region", "country", "world"]
    basis: Literal["affiliation", "title", "bio", "grant_location", "several", "none"]
    confidence: Literal["high", "medium", "low", "none"]
    rationale: str


# ---------- input ----------

PROFILE_KEYS = ("full_name", "title", "primary_affiliation", "self_described_discipline", "main_title",
                "explorer_connection_points", "web_biography")


def profile_text(data: dict) -> str:
    rec = {k: data.get(k) for k in PROFILE_KEYS if data.get(k)}
    grants = []
    for g in (data.get("grants") or [])[:12]:
        grants.append({k: g.get(k) for k in ("title", "location", "focusArea", "start", "end") if g.get(k)}
                      | ({"summary": g["summary"][:400]} if g.get("summary") else {}))
    if grants:
        rec["grants"] = grants
    return json.dumps(rec, ensure_ascii=False, indent=1)


def input_hash(data: dict) -> str:
    return hashlib.sha256((PROMPT_VERSION + profile_text(data)).encode()).hexdigest()[:16]


def request_params(data: dict) -> dict:
    return {
        "model": MODEL,
        "max_tokens": 4000,  # thinking counts toward this; the answer itself is ~150 tokens
        "system": SYSTEM,
        "output_config": {"effort": EFFORT, "format": {"type": "json_schema", "schema": SCHEMA}},
        "messages": [{"role": "user", "content": f"<profile>\n{profile_text(data)}\n</profile>"}],
    }


def parse(message) -> Geo:
    if message.stop_reason == "refusal":
        raise ValueError("refused")
    if message.stop_reason == "max_tokens":
        raise ValueError("hit max_tokens")
    text = next((b.text for b in message.content if b.type == "text"), "")
    return Geo.model_validate(json.loads(text))


# ---------- cache ----------

def cache_file(paths: Paths) -> Path:
    return paths.data / "geo" / "geolocations.jsonl"


def load_cache(paths: Paths) -> dict[str, dict]:
    f = cache_file(paths)
    out: dict[str, dict] = {}
    if f.exists():
        for line in f.read_text().splitlines():
            if line.strip():
                rec = json.loads(line)
                out[rec["explorer_id"]] = rec
    return out


def append_cache(paths: Paths, records: Iterable[dict]) -> int:
    f = cache_file(paths)
    f.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with f.open("a") as fh:
        for r in records:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            n += 1
    return n


def _record(explorer_id: str, data: dict, geo: Geo | None, message=None, error: str | None = None) -> dict:
    rec = {"explorer_id": explorer_id, "input_hash": input_hash(data), "prompt_version": PROMPT_VERSION,
           "model": MODEL, "generated_at": now()}
    if geo is not None:
        rec["geo"] = geo.model_dump()
    if error:
        rec["error"] = error
    if message is not None and getattr(message, "usage", None) is not None:
        u = message.usage
        rec["usage"] = {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens}
    return rec


def todo(paths: Paths, profiles: list[Profile]) -> list[Profile]:
    """Profiles with no cached result for their current text."""
    cache = load_cache(paths)
    return [p for p in profiles
            if not (c := cache.get(p.explorer_id)) or "geo" not in c or c["input_hash"] != input_hash(p.data)]


# ---------- run ----------

def run_sync(paths: Paths, profiles: list[Profile], client: anthropic.Anthropic | None = None) -> list[dict]:
    """One request at a time; for small pilots."""
    client = client or anthropic.Anthropic()
    recs = []
    for p in profiles:
        try:
            msg = client.messages.create(**request_params(p.data))
            recs.append(_record(p.explorer_id, p.data, parse(msg), msg))
        except (ValueError, ValidationError) as e:
            recs.append(_record(p.explorer_id, p.data, None, error=str(e)[:300]))
    append_cache(paths, recs)
    return recs


def submit_batch(paths: Paths, profiles: list[Profile], client: anthropic.Anthropic | None = None) -> str:
    client = client or anthropic.Anthropic()
    reqs = [Request(custom_id=p.explorer_id[:64], params=MessageCreateParamsNonStreaming(**request_params(p.data)))
            for p in profiles]
    batch = client.messages.batches.create(requests=reqs)
    log = paths.data / "geo" / "batches.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as fh:
        fh.write(json.dumps({"batch_id": batch.id, "submitted_at": now(), "count": len(reqs),
                             "ids": [p.explorer_id for p in profiles]}) + "\n")
    return batch.id


def collect_batch(paths: Paths, batch_id: str, client: anthropic.Anthropic | None = None) -> dict:
    """Write a finished batch's results to the cache. Returns counts."""
    client = client or anthropic.Anthropic()
    batch = client.messages.batches.retrieve(batch_id)
    if batch.processing_status != "ended":
        return {"status": batch.processing_status, "counts": batch.request_counts.model_dump()}
    store = ProfileStore(paths)
    by_custom = {p.explorer_id[:64]: p for p in store.all()}
    recs, counts = [], {"ok": 0, "failed": 0}
    for res in client.messages.batches.results(batch_id):
        p = by_custom.get(res.custom_id)
        if p is None:
            continue
        if res.result.type == "succeeded":
            try:
                recs.append(_record(p.explorer_id, p.data, parse(res.result.message), res.result.message))
                counts["ok"] += 1
                continue
            except (ValueError, ValidationError) as e:
                err = str(e)[:300]
        else:
            err = res.result.type
        recs.append(_record(p.explorer_id, p.data, None, error=err))
        counts["failed"] += 1
    append_cache(paths, recs)
    return {"status": "ended", **counts}


# ---------- write ----------

def seed_value(rec: dict) -> dict:
    g = rec["geo"]
    return {
        "latitude": round(g["latitude"], 4), "longitude": round(g["longitude"], 4),
        "place": g["place"], "city": g["city"], "region": g["region"], "country": g["country"],
        "countryCode": g["country_code"].upper(), "locationType": g["location_type"],
        "precision": g["precision"], "basis": g["basis"], "confidence": g["confidence"],
        "rationale": g["rationale"],
        "method": f"Best guess by {rec['model']} from the profile text ({rec['prompt_version']}); not verified.",
        "generatedAt": rec["generated_at"][:10],
    }


def apply_results(paths: Paths, seed_files: list[Path]) -> dict:
    """Add `geolocation` to each seed file (original kept as *.pre-geo.json) and to each profile."""
    cache = load_cache(paths)
    ok = {k: v for k, v in cache.items() if "geo" in v}
    report: dict = {"with_geo": len(ok)}

    for seed in seed_files:
        rows = json.loads(seed.read_text())
        backup = seed.with_name(seed.stem + ".pre-geo.json")
        if not backup.exists():
            shutil.copy2(seed, backup)
        n = 0
        for row in rows:
            rec = ok.get(row.get("slug"))
            if rec:
                row["geolocation"] = seed_value(rec)
                n += 1
        tmp = seed.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1))
        tmp.replace(seed)
        report[str(seed)] = {"rows": len(rows), "geolocated": n, "backup": str(backup)}

    # Profiles: same value under the same snake_case name ingest would give it. This is seed-level
    # data, not a reviewed edit, so the profile version is unchanged and no change-log rows are written.
    store = ProfileStore(paths)
    n = 0
    for p in store.all():
        rec = ok.get(p.explorer_id)
        if rec:
            store.write(p.model_copy(update={"data": {**p.data, FIELD: seed_value(rec)}}))
            n += 1
    report["profiles_updated"] = n
    return report
