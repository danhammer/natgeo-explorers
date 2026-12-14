"""End-to-end flow without any API calls: ingest -> deep dive (stub) -> review -> commit -> log."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from explorer_profiles import fields as fieldmod
from explorer_profiles.api import create_app
from explorer_profiles.config import Paths
from explorer_profiles.editing import EditError, apply_edit
from explorer_profiles.fields import FieldSpec, Schema
from explorer_profiles.ingest import ingest
from explorer_profiles.models import ProposedEdit, Source
from explorer_profiles.research import build_prompt
from explorer_profiles.sessions import SessionError, SessionService
from explorer_profiles.store import ChangeLog, ProfileStore, VersionConflict

SEED = """Name,Title,Affiliation,Countries,Bio
Ada Example,Marine Biologist,Old University,Kenya; Tanzania,Studies reefs at Old University.
Ben Sample,Photographer,,Peru,Photographs glaciers.
Ada Example,Archaeologist,Museum X,Egypt,Digs.
"""


def stub_researcher(profile, schema, prior, on_suggestion, on_activity):
    src = [Source(url="https://example.org/a", quote="q")]
    on_suggestion(ProposedEdit(field="affiliation", op="set", current_value=str(profile.data.get("affiliation") or ""),
                               proposed_value="New University", category="update", rationale="moved",
                               confidence="high", sources=src))
    on_suggestion(ProposedEdit(field="countries", op="append", current_value="", proposed_value="Mozambique",
                               category="enrichment", rationale="new fieldwork", confidence="medium", sources=src))
    on_suggestion(ProposedEdit(field="title", op="set", current_value="", proposed_value="Wrong Title",
                               category="correction", rationale="?", confidence="low", sources=src))
    return "done", {"stub": True}


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(tmp_path).ensure()
    seed = tmp_path / "seed.csv"
    seed.write_text(SEED)
    ingest(seed, p)
    schema = fieldmod.load(p.fields)
    schema.get("countries").separator = "; "
    fieldmod.save(schema, p.fields)
    return p


def test_ingest(paths: Paths):
    store = ProfileStore(paths)
    assert store.ids() == ["ada-example", "ada-example-2", "ben-sample"]
    assert store.get("ben-sample").data["affiliation"] is None
    schema = fieldmod.load(paths.fields)
    assert schema.display_name_field == "name"
    assert "bio" in schema.names()
    with pytest.raises(FileExistsError):
        ingest(paths.root / "seed.csv", paths)


def test_apply_edit():
    schema = Schema(fields=[FieldSpec(name="tags", type="list"), FieldSpec(name="c", separator="; "),
                            FieldSpec(name="locked", editable=False), FieldSpec(name="n", type="number")])
    d, _, new = apply_edit({"tags": ["a"]}, schema, "tags", "append", "b")
    assert new == ["a", "b"]
    d, old, new = apply_edit({"c": "Kenya; Peru"}, schema, "c", "remove", "Kenya")
    assert new == "Peru"
    d, _, new = apply_edit({}, schema, "n", "set", "3")
    assert new == 3
    d, _, new = apply_edit({"x": ""}, schema, "x", "append", "first")
    assert new == "first"
    with pytest.raises(EditError):
        apply_edit({"locked": "v"}, schema, "locked", "set", "w")
    with pytest.raises(EditError):
        apply_edit({"x": "one"}, schema, "x", "append", "two")


def test_session_commit_and_changelog(paths: Paths):
    svc = SessionService(paths, researcher=stub_researcher)
    s = svc.run(svc.start("ada-example").session_id)
    assert s.status == "ready" and len(s.suggestions) == 3
    a, b, c = s.suggestions
    svc.decide(s.session_id, a.suggestion_id, "edited", final_value="New University (Marine Lab)")
    svc.decide(s.session_id, b.suggestion_id, "accepted")
    svc.decide(s.session_id, c.suggestion_id, "rejected", note="title is right")

    result = svc.commit(s.session_id, reviewer="tester")
    p = result["profile"]
    assert p.version == 2
    assert p.data["affiliation"] == "New University (Marine Lab)"
    assert p.data["countries"] == "Kenya; Tanzania; Mozambique"
    assert p.data["title"] == "Marine Biologist"
    assert ProfileStore(paths).history("ada-example")[0].version == 1

    log = ChangeLog(paths).read("ada-example")
    assert sorted(r.decision for r in log) == ["accepted", "edited", "rejected"]
    assert all(r.reviewer == "tester" for r in log)
    with pytest.raises(SessionError):
        svc.commit(s.session_id)

    # Rejections are passed back to Claude next time.
    prompt = build_prompt(p, fieldmod.load(paths.fields), log)
    assert "previously_rejected" in prompt and "Wrong Title" in prompt


def test_version_conflict(paths: Paths):
    svc = SessionService(paths, researcher=stub_researcher)
    s1 = svc.run(svc.start("ben-sample").session_id)
    s2 = svc.run(svc.start("ben-sample").session_id)
    for s in (s1, s2):
        svc.decide(s.session_id, s.suggestions[0].suggestion_id, "accepted")
    svc.commit(s1.session_id)
    with pytest.raises(VersionConflict):
        svc.commit(s2.session_id)


def test_failed_research_is_reported(paths: Paths):
    def broken(*a, **k):
        raise RuntimeError("boom")
    svc = SessionService(paths, researcher=broken)
    s = svc.run(svc.start("ben-sample").session_id)
    assert s.status == "failed" and "boom" in s.error


def test_api(paths: Paths):
    client = TestClient(create_app(paths, researcher=stub_researcher))
    assert client.get("/api/explorers", params={"q": "ben"}).json()["total"] == 1
    s = client.post("/api/explorers/ben-sample/deep-dive").json()
    sid = s["session_id"]
    body = client.get(f"/api/sessions/{sid}/events").text  # background task has run by now
    assert body.count("event: suggestion") == 3 and "event: status" in body
    sugs = client.get(f"/api/sessions/{sid}").json()["suggestions"]
    for sug in sugs:
        r = client.post(f"/api/sessions/{sid}/suggestions/{sug['suggestion_id']}", json={"decision": "accepted"})
        assert r.status_code == 200
    preview = client.post(f"/api/sessions/{sid}/preview", json={}).json()
    assert preview["data"]["affiliation"] == "New University"
    r = client.post(f"/api/sessions/{sid}/commit",
                    json={"reviewer": "t", "manual_edits": [{"field": "bio", "value": "Photographs glaciers and ice."}]})
    assert r.status_code == 200, r.text
    assert r.json()["profile"]["version"] == 2
    hist = client.get("/api/explorers/ben-sample/history").json()
    assert {c["decision"] for c in hist["changes"]} == {"accepted", "manual"}
    assert client.get("/api/explorers/nobody").status_code == 404


def test_changelog_by_reviewer_and_bio_warning(paths: Paths):
    schema = fieldmod.load(paths.fields)
    schema.get("bio").type = "text"  # the bio check applies to long-text fields
    fieldmod.save(schema, paths.fields)
    client = TestClient(create_app(paths, researcher=stub_researcher))
    store = ProfileStore(paths)
    p = store.get("ada-example")
    store.write(p.model_copy(update={"data": {**p.data, "bio": "Studies reefs at Old University."}}))

    for reviewer, eid in (("alice", "ada-example"), ("bob", "ben-sample")):
        sid = client.post(f"/api/explorers/{eid}/deep-dive").json()["session_id"]
        client.get(f"/api/sessions/{sid}/events")
        sug = client.get(f"/api/sessions/{sid}").json()["suggestions"][0]  # affiliation -> New University
        client.post(f"/api/sessions/{sid}/suggestions/{sug['suggestion_id']}", json={"decision": "accepted"})
        if reviewer == "alice":
            pv = client.post(f"/api/sessions/{sid}/preview", json={}).json()
            assert pv["warnings"] and pv["warnings"][0]["field"] == "bio"
            assert "Old University" in pv["warnings"][0]["message"]
        assert client.post(f"/api/sessions/{sid}/commit", json={"reviewer": reviewer}).status_code == 200

    log = client.get("/api/changelog", params={"reviewer": "alice"}).json()
    assert log["total"] == 1 and log["items"][0]["explorer_name"] == "Ada Example"
    assert {r["name"] for r in log["reviewers"]} == {"alice", "bob"}
    assert client.get("/api/changelog").json()["total"] == 2
    assert client.get("/api/changelog", params={"explorer_id": "ben-sample"}).json()["items"][0]["reviewer"] == "bob"


def test_page_routes_serve_the_app(paths: Paths):
    client = TestClient(create_app(paths, researcher=stub_researcher))
    for path in ("/", "/log", "/log?reviewer=alice", "/explorers/ada-example", "/explorers/ada-example/history",
                 "/explorers/ada-example/log?decision=rejected", "/explorers/ada-example/sessions/ses_x"):
        r = client.get(path)
        assert r.status_code == 200 and "<!DOCTYPE html>" in r.text, path
        assert 'src="/app.js"' in r.text
    assert client.get("/app.js").headers["content-type"].startswith(("text/javascript", "application/javascript"))
    assert client.get("/api/explorers/ada-example").json()["explorer_id"] == "ada-example"
    assert client.get("/api/explorers/nobody").status_code == 404


def test_store_sees_changes_made_by_another_process(paths: Paths):
    a, b = ProfileStore(paths), ProfileStore(paths)
    a.all()  # warm a's cache
    p = b.get("ben-sample")
    import time; time.sleep(0.01)
    b.write(p.model_copy(update={"data": {**p.data, "geolocation": {"latitude": 1, "longitude": 2}}}))
    assert a.get("ben-sample").data["geolocation"]["latitude"] == 1
    assert any(x.data.get("geolocation") for x in a.all())


def _commit_affiliation(client, value: str, reviewer: str) -> None:
    sid = client.post("/api/explorers/ben-sample/deep-dive").json()["session_id"]
    client.get(f"/api/sessions/{sid}/events")
    r = client.post(f"/api/sessions/{sid}/commit", json={
        "reviewer": reviewer, "manual_edits": [{"field": "affiliation", "value": value}]})
    assert r.status_code == 200, r.text


def test_revert_restores_field_and_hides_undone_changes(paths: Paths):
    client = TestClient(create_app(paths, researcher=lambda *a: None))
    original = client.get("/api/explorers/ben-sample").json()["data"]["affiliation"]
    _commit_affiliation(client, "First U", "a")    # v2
    _commit_affiliation(client, "Second U", "b")   # v3
    log = client.get("/api/changelog", params={"explorer_id": "ben-sample"}).json()["items"]
    first = next(c for c in log if c["new_value"] == "First U")

    # Revert the first change: the field goes back to v1, and both later changes to it are undone.
    r = client.post(f"/api/changelog/{first['change_id']}/revert", json={"reviewer": "c"})
    assert r.status_code == 200, r.text
    assert r.json()["profile"]["version"] == 4
    assert client.get("/api/explorers/ben-sample").json()["data"]["affiliation"] == original

    res = client.get("/api/changelog", params={"explorer_id": "ben-sample"}).json()
    assert [c["decision"] for c in res["items"]] == ["reverted"] and res["reverted"] == 2
    assert res["items"][0]["new_value"] == original and res["items"][0]["old_value"] == "Second U"
    full = client.get("/api/changelog", params={"explorer_id": "ben-sample", "include_reverted": True}).json()
    assert sum(1 for c in full["items"] if c["reverted_by"]) == 2
    assert [c["decision"] for c in client.get("/api/explorers/ben-sample/history").json()["changes"]] == ["reverted"]

    # Reverting a reverted change, or a revert to the current value, is refused.
    assert client.post(f"/api/changelog/{first['change_id']}/revert", json={}).status_code == 409
    assert client.post("/api/changelog/chg_nope/revert", json={}).status_code == 404

    # A revert can itself be reverted, which brings back "Second U".
    rev = res["items"][0]
    assert client.post(f"/api/changelog/{rev['change_id']}/revert", json={"reviewer": "c"}).status_code == 200
    assert client.get("/api/explorers/ben-sample").json()["data"]["affiliation"] == "Second U"


def test_location_revision_and_awards(paths: Paths):
    """propose_location replaces the whole point (type tag optional); propose_award adds records
    marked before or after explorer_since."""
    from explorer_profiles.research import award_to_edit, location_to_edit, submit

    schema = fieldmod.load(paths.fields)
    schema.fields += [FieldSpec(name="geolocation", type="geo"), FieldSpec(name="awards", type="awards"),
                      FieldSpec(name="explorer_since", type="date", editable=False)]
    fieldmod.save(schema, paths.fields)
    store = ProfileStore(paths)
    p = store.get("ada-example")
    data = {**p.data, "explorer_since": "2016-05-01",
            "geolocation": {"latitude": 0.0, "longitude": 37.0, "place": "Kenya", "precision": "country",
                            "confidence": "low", "locationType": "base"}}
    store.update("ada-example", data, expected_version=p.version)
    src = [{"url": "https://example.org/a", "title": "A", "publisher": "", "published_date": "", "quote": "q"}]

    def researcher(profile, schema, prior, on_suggestion, on_activity):
        submit(location_to_edit({"place": "Nairobi, Kenya", "city": "Nairobi", "region": "", "country": "Kenya",
                                 "country_code": "ke", "latitude": -1.2921, "longitude": 36.8219,
                                 "precision": "city", "location_type": "", "rationale": "r",
                                 "confidence": "high", "sources": src}, profile.data["geolocation"]),
               on_suggestion, on_activity)
        for name, year in [("Early Prize", "2012"), ("Big Medal", "2019"), ("Big Medal", "2019"), ("Joined Prize", "2016")]:
            submit(award_to_edit({"name": name, "awarding_body": "Society", "year": year, "date": "",
                                  "description": "", "rationale": "r", "confidence": "high", "sources": src},
                                 profile.data), on_suggestion, on_activity)
        submit(award_to_edit({"name": "No Year", "awarding_body": "", "year": "", "date": "", "description": "",
                              "rationale": "r", "confidence": "low", "sources": src}, profile.data),
               on_suggestion, on_activity)
        return "done", {}

    svc = SessionService(paths, researcher=researcher)
    s = svc.run(svc.start("ada-example").session_id)
    assert [x.field for x in s.suggestions] == ["geolocation", "awards", "awards", "awards"]  # duplicate and no-year bounced
    for x in s.suggestions:
        svc.decide(s.session_id, x.suggestion_id, "accepted")
    svc.decide(s.session_id, s.suggestions[0].suggestion_id, "edited", final_value="Nairobi (city centre)")
    out = svc.commit(s.session_id, reviewer="T")
    g = out["profile"].data["geolocation"]
    assert (g["latitude"], g["place"], g["countryCode"], g["basis"]) == (-1.2921, "Nairobi (city centre)", "KE", "research")
    assert "locationType" not in g
    awards = {a["name"]: a["timing"] for a in out["profile"].data["awards"]}
    assert awards == {"Early Prize": "before", "Big Medal": "after", "Joined Prize": "same_year"}


def test_ask_chat_demo(paths: Paths):
    """The Ask tab's tools search every profile; demo mode streams an answer with no API call."""
    import json as _json

    from explorer_profiles.chat import ChatService
    svc = ChatService(ProfileStore(paths), mode="demo")
    out, summary, ok = svc.index.run("search_explorers", {"text": "", "sections": [], "limit": 10, "offset": 0})
    assert ok and out["total"] == 3
    out, _, ok = svc.index.run("search_explorers", {"text": "(", "sections": [], "limit": 10, "offset": 0})
    assert not ok and "regular expression" in out
    out, _, ok = svc.index.run("count_explorers", {"group_by": "country", "text": "", "sections": [], "top": 5})
    assert ok and out["total_explorers"] == 3
    out, _, ok = svc.index.run("get_explorer", {"id": "nobody"})
    assert not ok

    client = TestClient(create_app(paths, researcher=stub_researcher, mode="demo"))
    r = client.post("/api/chat", json={"question": "Who mentions Ada?"})
    events = [_json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert events[0]["type"] == "chat" and events[-1]["type"] == "done"
    assert any(e["type"] == "tool" for e in events)
    assert client.post("/api/chat", json={"question": "  "}).status_code == 422
