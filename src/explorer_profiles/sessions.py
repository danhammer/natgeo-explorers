"""Deep-dive sessions: start research, record review decisions, commit to the profile.

Lifecycle:  running -> ready -> committed   (or running -> failed)

- start():   creates the session, based on the profile's current version.
- run():     runs the researcher; each suggestion is saved as it arrives.
- decide():  accept / reject / edit one suggestion (allowed while research is running).
- commit():  applies accepted and edited suggestions plus any manual edits as one new
             profile version, and appends every decision, rejections included, to the
             change log.
"""

from __future__ import annotations

import os
import threading
from typing import Literal

from . import fields as fieldmod
from .config import EFFORT, MODEL, Paths
from .editing import EditError, _norm_url, apply_edit, award_key
from .models import ChangeRecord, ManualEdit, Profile, ProposedEdit, Session, Suggestion, now
from .research import ClaudeResearcher, DemoResearcher, ReplayResearcher, Researcher
from .store import ChangeLog, ProfileStore, VersionConflict


class SessionError(Exception):
    pass


def _same(a: ProposedEdit, b: ProposedEdit) -> bool:
    if a.item is not None and b.item is not None:
        if a.field != b.field:
            return False
        if "latitude" in a.item:  # a location: same point
            return (round(float(a.item["latitude"]), 3), round(float(a.item["longitude"]), 3)) == \
                   (round(float(b.item.get("latitude", 0)), 3), round(float(b.item.get("longitude", 0)), 3))
        if "year" in a.item:  # an award
            return award_key(a.item) == award_key(b.item)
    return (a.field, a.op, a.proposed_value.strip()) == (b.field, b.op, b.proposed_value.strip())


class SessionService:
    def __init__(self, paths: Paths, researcher: Researcher | None = None, mode: str | None = None):
        self.paths = paths.ensure()
        self.profiles = ProfileStore(paths)
        self.changelog = ChangeLog(paths)
        # Read at construction, not import, so `serve --mode` always applies.
        self.mode = mode or os.environ.get("EXPLORERS_RESEARCH_MODE", "live")
        if self.mode not in ("live", "replay", "demo"):
            raise ValueError(f"Unknown research mode {self.mode!r}")
        self._researcher = researcher
        self._live: dict[str, Session] = {}
        self._lock = threading.RLock()
        self._mark_interrupted()

    def _mark_interrupted(self) -> None:
        """Research runs in this process, so a session still 'running' at startup was cut off."""
        for f in self.paths.sessions.glob("*.json"):
            s = Session.model_validate_json(f.read_text())
            if s.status == "running":
                s.status, s.finished_at = "failed", now()
                s.error = "Interrupted: the server restarted while research was running. Run the deep dive again."
                self._save(s)

    # ---------- storage ----------

    def _file(self, session_id: str):
        return self.paths.sessions / f"{session_id}.json"

    def _save(self, s: Session) -> None:
        self._file(s.session_id).write_text(s.model_dump_json(indent=2))

    def get(self, session_id: str) -> Session:
        with self._lock:
            if session_id in self._live:
                return self._live[session_id].model_copy(deep=True)
        f = self._file(session_id)
        if not f.exists():
            raise KeyError(session_id)
        return Session.model_validate_json(f.read_text())

    def list(self, explorer_id: str | None = None) -> list[Session]:
        out = [Session.model_validate_json(p.read_text()) for p in self.paths.sessions.glob("*.json")]
        if explorer_id:
            out = [s for s in out if s.explorer_id == explorer_id]
        return sorted(out, key=lambda s: s.started_at, reverse=True)

    def _mutate(self, session_id: str, fn) -> Session:
        with self._lock:
            s = self._live.get(session_id) or self.get(session_id)
            fn(s)
            self._save(s)
            return s.model_copy(deep=True)

    # ---------- research ----------

    def _pick_researcher(self, explorer_id: str) -> Researcher:
        if self._researcher is not None:
            return self._researcher
        if self.mode == "demo":
            return DemoResearcher()
        if self.mode == "replay":
            prev = next((s for s in self.list(explorer_id) if s.suggestions and s.mode == "live"), None)
            return ReplayResearcher(prev)
        return ClaudeResearcher()

    def start(self, explorer_id: str) -> Session:
        profile = self.profiles.get(explorer_id)
        s = Session(explorer_id=explorer_id, base_version=profile.version, mode=self.mode,
                    model=MODEL if self.mode == "live" else None, effort=EFFORT if self.mode == "live" else None)
        with self._lock:
            self._live[s.session_id] = s
            self._save(s)
        return s.model_copy(deep=True)

    def run(self, session_id: str) -> Session:
        s = self.get(session_id)
        profile = self.profiles.get(s.explorer_id)
        schema = fieldmod.load(self.paths.fields)
        prior = self.changelog.read(s.explorer_id)
        researcher = self._pick_researcher(s.explorer_id)

        def on_suggestion(edit: ProposedEdit) -> str:
            # Dry run against the schema; an EditError goes back to Claude as a tool error.
            apply_edit(profile.data, schema, edit.field, edit.op, edit.proposed_value, edit.item)
            current = self.get(session_id)
            if any(_same(edit, x) for x in current.suggestions):
                raise EditError("Already suggested in this session")
            sug = Suggestion(**edit.model_dump())
            self._mutate(session_id, lambda x: x.suggestions.append(sug))
            return sug.suggestion_id

        def on_activity(event: dict) -> None:
            def add(x: Session):
                x.activity.append({**event, "seq": len(x.activity), "at": now()})
                if event.get("kind") == "usage":
                    x.usage = {k: v for k, v in event.items() if k != "kind"}
            self._mutate(session_id, add)

        try:
            summary, usage = researcher(profile, schema, prior, on_suggestion, on_activity)

            def finish(x: Session):
                x.status, x.summary, x.finished_at = "ready", summary, now()
                x.usage = {**x.usage, **usage}
            return self._mutate(session_id, finish)
        except Exception as e:  # surface any failure to the front-end
            def fail(x: Session):
                x.status, x.error, x.finished_at = "failed", f"{type(e).__name__}: {e}", now()
            return self._mutate(session_id, fail)
        finally:
            with self._lock:
                self._live.pop(session_id, None)

    # ---------- review ----------

    def decide(self, session_id: str, suggestion_id: str,
               decision: Literal["accepted", "rejected", "edited", "pending"],
               final_value: str | None = None, note: str = "") -> Suggestion:
        if decision == "edited" and final_value is None:
            raise SessionError("An edited decision needs final_value")

        def fn(s: Session):
            if s.status == "committed":
                raise SessionError("Session is already committed")
            sug = next((x for x in s.suggestions if x.suggestion_id == suggestion_id), None)
            if sug is None:
                raise KeyError(suggestion_id)
            sug.status = decision
            sug.final_value = final_value if decision == "edited" else None
            sug.reviewer_note = note
            sug.decided_at = None if decision == "pending" else now()

        s = self._mutate(session_id, fn)
        return next(x for x in s.suggestions if x.suggestion_id == suggestion_id)

    def preview(self, session_id: str, manual_edits: list[ManualEdit] | None = None) -> dict:
        """The profile as it would be after commit, without saving anything."""
        s = self.get(session_id)
        profile = self.profiles.get(s.explorer_id)
        data, applied, errors = self._apply(s, profile, manual_edits or [])
        return {"data": data, "errors": errors, "warnings": self._consistency(profile.data, data, applied)}

    def _consistency(self, before: dict, after: dict, applied) -> list[dict]:
        """Flag long-text fields (e.g. the bio) that still mention a value an accepted edit replaced."""
        schema = fieldmod.load(self.paths.fields)
        text_fields = [f.name for f in schema.fields if f.type == "text"]
        warnings = []
        for item, old, new in applied:
            if item.field in text_fields or not isinstance(old, str) or len(old.strip()) < 4 or item.op != "set":
                continue
            for tf in text_fields:
                body = after.get(tf)
                if isinstance(body, str) and old.strip().lower() in body.lower():
                    rewritten = before.get(tf) != body
                    warnings.append({
                        "field": tf, "changed_field": item.field, "old_value": old, "new_value": new,
                        "message": f"{tf.replace('_', ' ')} still mentions "
                                   f"\"{old}\", which you replaced in {item.field.replace('_', ' ')}"
                                   + ("" if rewritten else "; edit the biography too, or add a manual edit."),
                    })
        return warnings

    def _apply(self, s: Session, profile: Profile, manual: list[ManualEdit]):
        schema = fieldmod.load(self.paths.fields)
        data = profile.data
        applied: list[tuple[Suggestion | ManualEdit, object, object]] = []
        errors: list[dict] = []
        for sug in s.suggestions:
            if sug.status not in ("accepted", "edited"):
                continue
            value = sug.final_value if sug.status == "edited" else sug.proposed_value
            item = sug.item
            if item is not None and sug.status == "edited":
                # The reviewer's edit is the link's description, the location's place name, or the award's name.
                key = "place" if "latitude" in item else "name" if "year" in item else "description"
                item, value = {**item, key: sug.final_value}, sug.proposed_value
            try:
                data, old, new = apply_edit(data, schema, sug.field, sug.op, value, item)
                applied.append((sug, old, new))
            except EditError as e:
                errors.append({"suggestion_id": sug.suggestion_id, "field": sug.field, "error": str(e)})
        for m in manual:
            try:
                data, old, new = apply_edit(data, schema, m.field, m.op, m.value)
                applied.append((m, old, new))
            except EditError as e:
                errors.append({"manual_edit": m.model_dump(), "error": str(e)})
        return data, applied, errors

    EFFECTIVE = ("accepted", "edited", "manual", "reverted")  # decisions that changed the profile

    def revert(self, change_id: str, reviewer: str = "", note: str = "", expected_version: int | None = None) -> dict:
        """Restore one field to its value just before `change_id`, as a new profile version.

        Every visible change to that field from that change on is marked as reverted (hidden from
        the log by default) by the new "reverted" row, which records what was undone."""
        with self._lock:
            records = self.changelog.read()
            target = next((r for r in records if r.change_id == change_id), None)
            if target is None:
                raise KeyError(change_id)
            hidden = self.changelog.reverted_by(records)
            if change_id in hidden:
                raise SessionError("This change has already been reverted")
            if target.decision not in self.EFFECTIVE or target.profile_version_after is None:
                raise SessionError("Only changes that were written to the profile can be reverted")

            eid, fld = target.explorer_id, target.field
            current = self.profiles.get(eid)
            if expected_version is not None and current.version != expected_version:
                raise VersionConflict(eid, expected_version, current.version)
            before = self.profiles.version(eid, target.profile_version_before)
            restored = before.data.get(fld)
            if restored == current.data.get(fld):
                raise SessionError(f"{fld} already has the value it had in v{before.version}")

            undone = [r.change_id for r in records
                      if r.explorer_id == eid and r.field == fld and r.decision in self.EFFECTIVE
                      and r.change_id not in hidden and (r.profile_version_after or 0) >= target.profile_version_after]
            data = dict(current.data)
            if fld not in before.data:
                data.pop(fld, None)
            else:
                data[fld] = restored
            new_profile = self.profiles.update(eid, data, expected_version=current.version)
            rec = ChangeRecord(explorer_id=eid, session_id=None, suggestion_id=None, field=fld, op="set",
                               old_value=current.data.get(fld), new_value=restored, decision="reverted",
                               reviewer=reviewer, reviewer_note=note,
                               rationale=f"Restored to the value in v{before.version}.",
                               profile_version_before=current.version, profile_version_after=new_profile.version,
                               reverted_change_id=change_id, reverts=undone)
            self.changelog.append([rec])
            return {"profile": new_profile, "change": rec}

    def commit(self, session_id: str, reviewer: str = "", manual_edits: list[ManualEdit] | None = None) -> dict:
        with self._lock:
            s = self.get(session_id)
            if s.status == "committed":
                raise SessionError("Session is already committed")
            if s.status == "running":
                raise SessionError("Research is still running")
            profile = self.profiles.get(s.explorer_id)
            data, applied, errors = self._apply(s, profile, manual_edits or [])
            if errors:
                raise SessionError({"message": "Some edits could not be applied", "errors": errors})

            new_profile = profile
            if applied:
                # Raises VersionConflict if the profile changed since the session started.
                new_profile = self.profiles.update(s.explorer_id, data, expected_version=s.base_version)

            records: list[ChangeRecord] = []
            for item, old, new in applied:
                if isinstance(item, Suggestion) and item.item is not None and item.op == "append":
                    old, new = None, new[-1]  # log the link that was added, not the whole list
                common = dict(explorer_id=s.explorer_id, session_id=s.session_id, field=item.field, op=item.op,
                              old_value=old, new_value=new, reviewer=reviewer,
                              profile_version_before=profile.version, profile_version_after=new_profile.version)
                if isinstance(item, Suggestion):
                    records.append(ChangeRecord(**common, suggestion_id=item.suggestion_id, decision=item.status,
                                                category=item.category, confidence=item.confidence,
                                                rationale=item.rationale, sources=item.sources,
                                                reviewer_note=item.reviewer_note, model=s.model))
                else:
                    records.append(ChangeRecord(**common, suggestion_id=None, decision="manual",
                                                reviewer_note=item.note))
            for sug in s.suggestions:
                if sug.status == "rejected":
                    records.append(ChangeRecord(
                        explorer_id=s.explorer_id, session_id=s.session_id, suggestion_id=sug.suggestion_id,
                        field=sug.field, op=sug.op,
                        old_value=None if sug.item is not None else profile.data.get(sug.field),
                        new_value=sug.item if sug.item is not None else sug.proposed_value, decision="rejected", category=sug.category,
                        confidence=sug.confidence, rationale=sug.rationale, sources=sug.sources,
                        reviewer=reviewer, reviewer_note=sug.reviewer_note, model=s.model,
                        profile_version_before=profile.version, profile_version_after=None))
            self.changelog.append(records)

            def done(x: Session):
                x.status, x.committed_at = "committed", now()
            self._mutate(session_id, done)
            pending = sum(1 for x in s.suggestions if x.status == "pending")
            return {"profile": new_profile, "changes": records, "unreviewed": pending}
