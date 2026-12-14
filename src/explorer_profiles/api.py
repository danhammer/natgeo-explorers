"""HTTP API for the front-end. See docs/api.md for the contract."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import fields as fieldmod
from .chat import ChatService
from .config import Paths
from .models import ManualEdit
from .research import Researcher
from .sessions import SessionError, SessionService
from .store import VersionConflict


class DecisionIn(BaseModel):
    decision: Literal["accepted", "rejected", "edited", "pending"]
    final_value: str | None = None
    note: str = ""


class RevertIn(BaseModel):
    reviewer: str = ""
    note: str = ""
    expected_version: int | None = None


class AskIn(BaseModel):
    question: str
    chat_id: str | None = None


class CommitIn(BaseModel):
    reviewer: str = ""
    manual_edits: list[ManualEdit] = []


def create_app(paths: Paths | None = None, researcher: Researcher | None = None,
               mode: str | None = None) -> FastAPI:
    paths = paths or Paths()
    svc = SessionService(paths, researcher=researcher, mode=mode)
    app = FastAPI(title="Explorer profiles")
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    @app.middleware("http")
    async def revalidate_assets(request, call_next):
        # The page's JS and CSS change often during development: make browsers check for a new
        # copy every time (a cheap 304 when unchanged) instead of running a stale cached one.
        resp = await call_next(request)
        if not request.url.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-cache")
        return resp
    app.state.service = svc
    chat = ChatService(svc.profiles, mode=svc.mode)
    app.state.chat = chat
    threading.Thread(target=chat.index.entries, daemon=True, name="chat-index").start()  # warm the search index

    def not_found(kind: str, key: str):
        return HTTPException(404, f"{kind} {key!r} not found")

    @app.get("/api/health")
    def health():
        return {"ok": True, "mode": svc.mode, "profiles": len(svc.profiles.ids())}

    @app.get("/api/schema")
    def schema():
        return fieldmod.load(paths.fields)

    @app.get("/api/explorers")
    def list_explorers(q: str = "", limit: int = 50, offset: int = 0, full_text: bool = False):
        sch = fieldmod.load(paths.fields)
        ql = q.lower().strip()
        hits = []
        for p in svc.profiles.all():
            name = str(p.data.get(sch.display_name_field or "", "") or "")
            if ql and ql not in name.lower() and ql not in p.explorer_id:
                if not full_text or ql not in json.dumps(p.data, ensure_ascii=False).lower():
                    continue
            hits.append((name, p))
        hits.sort(key=lambda t: t[0].lower())
        items = [{"explorer_id": p.explorer_id, "name": name, "version": p.version, "updated_at": p.updated_at,
                  **{f: p.data.get(f) for f in sch.summary_fields}}
                 for name, p in hits[offset: offset + limit]]
        return {"total": len(hits), "items": items}

    @app.get("/api/explorers/{explorer_id}")
    def get_explorer(explorer_id: str):
        try:
            return svc.profiles.get(explorer_id)
        except KeyError:
            raise not_found("Explorer", explorer_id)

    @app.get("/api/explorers/{explorer_id}/history")
    def explorer_history(explorer_id: str):
        if not svc.profiles.exists(explorer_id):
            raise not_found("Explorer", explorer_id)
        return {"versions": svc.profiles.history(explorer_id),
                "changes": visible(svc.changelog.read(explorer_id)),
                "sessions": [s.model_dump(exclude={"suggestions", "activity"}) for s in svc.list(explorer_id)]}

    def visible(records):
        hidden = svc.changelog.reverted_by(records)
        return [r for r in records if r.change_id not in hidden]

    @app.get("/api/geo")
    def geo_points():
        """Every explorer with a `geolocation`, compact, for the globe."""
        sch = fieldmod.load(paths.fields)
        pts = []
        for p in svc.profiles.all():
            g = p.data.get("geolocation")
            if not isinstance(g, dict) or g.get("latitude") is None:
                continue
            pts.append({"id": p.explorer_id, "name": p.data.get(sch.display_name_field or "") or p.explorer_id,
                        "title": p.data.get("title") or p.data.get("main_title") or "",
                        "headshot": p.data.get("headshot_url") or "",
                        "lat": g["latitude"], "lon": g["longitude"], "place": g.get("place", ""),
                        "confidence": g.get("confidence", ""), "precision": g.get("precision", ""),
                        "type": g.get("locationType") or g.get("location_type") or ""})
        return {"count": len(pts), "points": pts}

    @app.get("/api/changelog")
    def changelog(reviewer: str | None = None, explorer_id: str | None = None, decision: str | None = None,
                  include_reverted: bool = False, limit: int = 200, offset: int = 0):
        """The change log, newest first, filterable by reviewer, explorer and decision.
        `reviewers` lists everyone who has committed changes, with counts, for a filter menu.
        Changes undone by a revert are left out unless include_reverted (then marked `reverted_by`)."""
        sch = fieldmod.load(paths.fields)
        records = svc.changelog.read()
        hidden = svc.changelog.reverted_by(records)
        n_reverted = sum(1 for r in records if r.change_id in hidden
                         and (not explorer_id or r.explorer_id == explorer_id))
        if not include_reverted:
            records = [r for r in records if r.change_id not in hidden]
        counts: dict[str, int] = {}
        for r in records:
            counts[r.reviewer or ""] = counts.get(r.reviewer or "", 0) + 1
        if reviewer is not None:
            records = [r for r in records if (r.reviewer or "") == reviewer]
        if explorer_id:
            records = [r for r in records if r.explorer_id == explorer_id]
        if decision:
            records = [r for r in records if r.decision == decision]
        records.sort(key=lambda r: r.committed_at, reverse=True)

        def name(eid: str) -> str:
            try:
                return str(svc.profiles.get(eid).data.get(sch.display_name_field or "", "") or eid)
            except KeyError:
                return eid

        items = [{**r.model_dump(), "explorer_name": name(r.explorer_id), "reverted_by": hidden.get(r.change_id)}
                 for r in records[offset: offset + limit]]
        return {"total": len(records), "reverted": n_reverted,
                "reviewers": [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])],
                "items": items}

    @app.post("/api/explorers/{explorer_id}/deep-dive", status_code=202)
    def deep_dive(explorer_id: str):
        try:
            s = svc.start(explorer_id)
        except KeyError:
            raise not_found("Explorer", explorer_id)
        # A daemon thread, not a FastAPI background task: a server restart (e.g. --reload) must not
        # wait minutes for research to finish. An interrupted session is marked failed on next start.
        threading.Thread(target=svc.run, args=(s.session_id,), daemon=True, name=f"research-{s.session_id}").start()
        return s

    @app.get("/api/sessions/{session_id}")
    def get_session(session_id: str):
        try:
            return svc.get(session_id)
        except KeyError:
            raise not_found("Session", session_id)

    @app.get("/api/sessions/{session_id}/events")
    async def session_events(session_id: str):
        """Server-sent events, in order of arrival:
        `activity` (one per research step), `suggestion` (one per recorded suggestion),
        then a final `status` event."""
        try:
            svc.get(session_id)
        except KeyError:
            raise not_found("Session", session_id)

        async def gen():
            sent_sug = sent_act = 0
            while True:
                s = svc.get(session_id)
                # Suggestions first, so an activity event never refers to one the page hasn't seen.
                for sug in s.suggestions[sent_sug:]:
                    yield f"event: suggestion\ndata: {sug.model_dump_json()}\n\n"
                sent_sug = len(s.suggestions)
                for ev in s.activity[sent_act:]:
                    yield f"event: activity\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                sent_act = len(s.activity)
                if s.status != "running":
                    payload = json.dumps({"status": s.status, "summary": s.summary, "error": s.error, "usage": s.usage})
                    yield f"event: status\ndata: {payload}\n\n"
                    return
                yield ": keep-alive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/sessions/{session_id}/suggestions/{suggestion_id}")
    def decide(session_id: str, suggestion_id: str, body: DecisionIn):
        try:
            return svc.decide(session_id, suggestion_id, body.decision, body.final_value, body.note)
        except KeyError as e:
            raise not_found("Session or suggestion", str(e))
        except SessionError as e:
            raise HTTPException(409, str(e))

    @app.post("/api/sessions/{session_id}/preview")
    def preview(session_id: str, body: CommitIn):
        try:
            return svc.preview(session_id, body.manual_edits)
        except KeyError:
            raise not_found("Session", session_id)

    @app.post("/api/chat")
    def ask(body: AskIn):
        """Ask a question about the whole dataset. Streams NDJSON events (see chat.py); pass the
        returned chat_id back to ask a follow-up in the same conversation."""
        q = body.question.strip()
        if not q:
            raise HTTPException(422, "Empty question")

        def gen():
            for ev in chat.ask(q, body.chat_id):
                yield json.dumps(ev, ensure_ascii=False) + "\n"

        return StreamingResponse(gen(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/changelog/{change_id}/revert")
    def revert(change_id: str, body: RevertIn):
        """Put the change's field back to its value before that change, as a new profile version."""
        try:
            return svc.revert(change_id, body.reviewer, body.note, body.expected_version)
        except KeyError:
            raise not_found("Change", change_id)
        except VersionConflict as e:
            raise HTTPException(409, str(e))
        except SessionError as e:
            raise HTTPException(409, e.args[0])

    @app.post("/api/sessions/{session_id}/commit")
    def commit(session_id: str, body: CommitIn):
        try:
            return svc.commit(session_id, body.reviewer, body.manual_edits)
        except KeyError:
            raise not_found("Session", session_id)
        except VersionConflict as e:
            raise HTTPException(409, str(e))
        except SessionError as e:
            raise HTTPException(409, e.args[0])

    web = Path(__file__).resolve().parents[2] / "web"
    if (web / "index.html").exists():
        # Page URLs (see web/app.js routes) all serve the single-page app; it reads the path.
        #   /explorers/{id}                  profile
        #   /explorers/{id}/history          profile, History tab
        #   /explorers/{id}/log              edit log for that explorer (?reviewer=&decision=)
        #   /explorers/{id}/sessions/{sid}   one deep dive and its review
        #   /                                the globe (home); ?focus={id}
        #   /ask                             chat over the whole dataset (home, second tab)
        #   /log                             edit log for everyone (?reviewer=&decision=)
        #   /globe                           every explorer's location on a globe (old address, redirects to /)
        @app.get("/explorers/{rest:path}", include_in_schema=False)
        @app.get("/log", include_in_schema=False)
        @app.get("/ask", include_in_schema=False)
        @app.get("/globe", include_in_schema=False)
        def page(rest: str = ""):
            return FileResponse(web / "index.html", headers={"Cache-Control": "no-cache"})

        app.mount("/", StaticFiles(directory=web, html=True), name="web")
    return app
