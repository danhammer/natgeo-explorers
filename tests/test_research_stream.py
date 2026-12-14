"""The live research loop and activity feed, with a fake Anthropic client (no API calls)."""

from types import SimpleNamespace as NS

import pytest

from explorer_profiles import fields as fieldmod
from explorer_profiles.config import Paths
from explorer_profiles.ingest import ingest
from explorer_profiles.research import ClaudeResearcher, DemoResearcher, ReplayResearcher
from explorer_profiles.sessions import SessionService

SEED = '[{"slug": "ada", "fullName": "Ada Example", "title": "Biologist", "scientificDisciplines": ["Ecologist"]}]'

GOOD = {"field": "title", "op": "set", "current_value": "Biologist", "proposed_value": "Senior Biologist",
        "category": "update", "rationale": "promoted", "confidence": "high",
        "sources": [{"url": "https://u.edu/a", "title": "A", "publisher": "U", "published_date": "2026", "quote": "q"}]}
BAD = {**GOOD, "field": "scientific_disciplines", "op": "append", "proposed_value": "Wizard"}


def block(**kw):
    return NS(**kw)


class FakeStream:
    def __init__(self, blocks, stop_reason):
        self.blocks, self.stop_reason = blocks, stop_reason

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for b in self.blocks:
            yield NS(type="content_block_stop", content_block=b)

    def get_final_message(self):
        usage = NS(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0,
                   server_tool_use=NS(web_search_requests=1, web_fetch_requests=1))
        return NS(content=self.blocks, stop_reason=self.stop_reason, stop_details=None, usage=usage)


class FakeClient:
    """Turn 1: note, search, results, fetch, two proposals (one invalid). Turn 2: summary."""

    def __init__(self):
        self.calls = []
        self.turns = [
            ([block(type="thinking", thinking="Checking her current role."),
              block(type="server_tool_use", name="web_search", input={"query": "Ada Example biologist"}),
              block(type="web_search_tool_result",
                    content=[NS(title="Ada at U", url="https://u.edu/a", page_age=None)]),
              block(type="server_tool_use", name="web_fetch", input={"url": "https://u.edu/a"}),
              block(type="web_fetch_tool_result",
                    content=NS(type="web_fetch_result", url="https://u.edu/a", content=NS(title="Ada at U"))),
              block(type="tool_use", id="t1", name="propose_edit", input=GOOD),
              block(type="tool_use", id="t2", name="propose_edit", input=BAD)], "tool_use"),
            ([block(type="text", text="Checked U; title updated.")], "end_turn"),
        ]
        self.beta = NS(messages=NS(stream=self._stream))

    def _stream(self, **kw):
        self.calls.append(kw)
        blocks, stop = self.turns[len(self.calls) - 1]
        return FakeStream(blocks, stop)


@pytest.fixture
def svc_factory(tmp_path):
    paths = Paths(tmp_path).ensure()
    seed = tmp_path / "seed.json"
    seed.write_text(SEED)
    ingest(seed, paths)
    schema = fieldmod.load(paths.fields)
    schema.get("scientific_disciplines").allowed_values = ["Ecologist", "Botanist"]
    fieldmod.save(schema, paths.fields)
    return lambda researcher, mode="live": SessionService(paths, researcher=researcher, mode=mode)


def test_live_loop_streams_activity(svc_factory):
    client = FakeClient()
    svc = svc_factory(ClaudeResearcher(client=client))
    s = svc.run(svc.start("ada").session_id)
    assert s.status == "ready", s.error
    kinds = [a["kind"] for a in s.activity]
    assert kinds[:5] == ["note", "search", "results", "fetch", "fetched"]
    assert kinds.count("proposing") == 2
    assert "suggested" in kinds and "bounced" in kinds and "usage" in kinds
    bounced = next(a for a in s.activity if a["kind"] == "bounced")
    assert bounced["field"] == "scientific_disciplines" and "allowed" in bounced["reason"]
    assert [x.field for x in s.suggestions] == ["title"]
    assert s.summary == "Checked U; title updated."
    assert s.usage["web_search_requests"] == 2 and s.usage["est_cost_usd"] > 0

    # Request shape: progress notes on, fallbacks on; the bounced call went back to Claude as an error.
    first = client.calls[0]
    assert first["thinking"] == {"type": "adaptive", "display": "updates"}
    assert "thinking-display-updates-2026-08-18" in first["betas"]
    results = client.calls[1]["messages"][2]["content"]  # user, assistant, tool results
    assert results[0].get("is_error") is None and results[1]["is_error"] is True


def test_demo_and_replay_emit_activity(svc_factory):
    svc = svc_factory(DemoResearcher(delay=0))
    s = svc.run(svc.start("ada").session_id)
    kinds = {a["kind"] for a in s.activity}
    assert {"note", "search", "fetched", "proposing", "bounced", "suggested"} <= kinds

    live = svc_factory(ClaudeResearcher(client=FakeClient()))
    orig = live.run(live.start("ada").session_id)
    rep = svc_factory(ReplayResearcher(orig, delay=0))
    r = rep.run(rep.start("ada").session_id)
    assert [a["kind"] for a in r.activity] == [a["kind"] for a in orig.activity]
    assert [x.proposed_value for x in r.suggestions] == [x.proposed_value for x in orig.suggestions]


LINK = {"url": "https://www.ted.com/talks/ada_reefs", "title": "Ada Example: Reefs at night", "kind": "talk",
        "publisher": "TED", "date": "2025-04", "description": "Ada describes night dives on Kenyan reefs.",
        "quote": "Ada Example studies reefs", "rationale": "Her main public talk.", "confidence": "high"}


class LinkClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.turns = [
            ([block(type="tool_use", id="l1", name="propose_link", input=LINK),
              block(type="tool_use", id="l2", name="propose_link", input={**LINK, "url": "http://ted.com/talks/ada_reefs/"}),
              block(type="tool_use", id="l3", name="propose_link", input={**LINK, "url": "ted.com/no-scheme"})], "tool_use"),
            ([block(type="text", text="Added her TED talk.")], "end_turn"),
        ]


def test_links_proposed_reviewed_and_logged(svc_factory):
    svc = svc_factory(ClaudeResearcher(client=LinkClient()))
    s = svc.run(svc.start("ada").session_id)
    assert s.status == "ready", s.error
    assert len(s.suggestions) == 1
    sug = s.suggestions[0]
    assert sug.field == "external_links" and sug.item["publisher"] == "TED" and sug.sources[0].url == LINK["url"]
    bounced = [a["reason"] for a in s.activity if a["kind"] == "bounced"]
    assert any("Already suggested" in r for r in bounced) and any("http" in r for r in bounced)
    assert all(a.get("url") for a in s.activity if a["kind"] in ("proposing", "suggested", "bounced"))

    # The reviewer rewrites the description; the saved link carries it.
    svc.decide(s.session_id, sug.suggestion_id, "edited", final_value="A TED talk on night dives in Kenya.")
    res = svc.commit(s.session_id, reviewer="r")
    links = res["profile"].data["external_links"]
    assert links == [{"url": LINK["url"], "title": LINK["title"], "kind": "talk", "publisher": "TED",
                      "date": "2025-04", "description": "A TED talk on night dives in Kenya."}]
    rec = res["changes"][0]
    assert rec.old_value is None and rec.new_value["url"] == LINK["url"]

    # Next deep dive: the same link is now a duplicate of the saved profile.
    svc2 = svc_factory(ClaudeResearcher(client=LinkClient()))
    s2 = svc2.run(svc2.start("ada").session_id)
    assert not s2.suggestions
    assert any("already in" in a["reason"] for a in s2.activity if a["kind"] == "bounced")
