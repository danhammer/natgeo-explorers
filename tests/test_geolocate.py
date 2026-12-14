"""Geolocation: parsing, caching, and writing to the seed and profiles (no API calls)."""

import json
from types import SimpleNamespace as NS

import pytest

from explorer_profiles import geolocate as geo
from explorer_profiles.config import Paths
from explorer_profiles.ingest import ingest
from explorer_profiles.store import ProfileStore

SEED = [{"slug": "ada", "fullName": "Ada", "primaryAffiliation": "University of Nairobi", "grants": []},
        {"slug": "ben", "fullName": "Ben", "grants": [{"title": "Reefs", "location": "Belize", "summary": "x" * 900}]}]
ANSWER = {"place": "Nairobi, Kenya", "city": "Nairobi", "region": "", "country": "Kenya", "country_code": "ke",
          "latitude": -1.2795, "longitude": 36.8167, "location_type": "base", "precision": "institution",
          "basis": "affiliation", "confidence": "high", "rationale": "Primary affiliation: University of Nairobi."}


def msg(payload, stop="end_turn"):
    return NS(stop_reason=stop, content=[NS(type="thinking", thinking=""), NS(type="text", text=json.dumps(payload))],
              usage=NS(input_tokens=1000, output_tokens=100))


class FakeClient:
    def __init__(self):
        self.messages = NS(create=self.create)
        self.seen = []

    def create(self, **kw):
        self.seen.append(kw)
        if "Belize" in kw["messages"][0]["content"]:
            return msg({**ANSWER, "latitude": 123.0})  # out of range -> recorded as an error
        return msg(ANSWER)


@pytest.fixture
def paths(tmp_path):
    p = Paths(tmp_path).ensure()
    seed = tmp_path / "natgeo.json"
    seed.write_text(json.dumps(SEED))
    ingest(seed, p)
    return p


def test_prompt_input_trims_grants(paths):
    data = ProfileStore(paths).get("ben").data
    text = geo.profile_text(data)
    assert "Belize" in text and "x" * 401 not in text
    params = geo.request_params(data)
    assert params["output_config"]["format"]["schema"] is geo.SCHEMA and params["output_config"]["effort"] == "low"


def test_run_cache_and_apply(paths):
    store = ProfileStore(paths)
    client = FakeClient()
    recs = geo.run_sync(paths, store.all(), client=client)
    assert [("geo" in r) for r in recs] == [True, False]
    assert geo.todo(paths, store.all())[0].explorer_id == "ben"  # only the failed one is pending

    seed = paths.seed / "natgeo.json"
    other = paths.root / "copy.json"
    other.write_text(seed.read_text())
    report = geo.apply_results(paths, [seed, other])
    rows = {r["slug"]: r for r in json.loads(seed.read_text())}
    g = rows["ada"]["geolocation"]
    assert g["latitude"] == -1.2795 and g["countryCode"] == "KE" and "not verified" in g["method"]
    assert "geolocation" not in rows["ben"]
    assert json.loads((paths.seed / "natgeo.pre-geo.json").read_text()) == SEED  # original kept
    assert "geolocation" in {r["slug"]: r for r in json.loads(other.read_text())}["ada"]

    p = ProfileStore(paths).get("ada")
    assert p.data["geolocation"]["place"] == "Nairobi, Kenya" and p.version == 1
    assert report["profiles_updated"] == 1

    # Applying again doesn't overwrite the original backup.
    geo.apply_results(paths, [seed])
    assert json.loads((paths.seed / "natgeo.pre-geo.json").read_text()) == SEED
