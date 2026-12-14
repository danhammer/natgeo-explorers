"""File-backed storage: current profiles, their version history, and the change log.

Plain JSON files keep every profile readable and diffable. Swap this module for a
database later without touching the API: the rest of the code only uses these classes.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .config import Paths
from .models import ChangeRecord, Profile, now

_lock = threading.Lock()


class ProfileStore:
    def __init__(self, paths: Paths):
        self.paths = paths
        # explorer_id -> (file mtime_ns, Profile). Re-read whenever the file changes on disk, so
        # writes from another process (a CLI batch job) are never overwritten with a stale copy.
        self._cache: dict[str, tuple[int, Profile]] = {}

    def _file(self, explorer_id: str) -> Path:
        return self.paths.profiles / f"{explorer_id}.json"

    def ids(self) -> list[str]:
        return sorted(p.stem for p in self.paths.profiles.glob("*.json"))

    def exists(self, explorer_id: str) -> bool:
        return self._file(explorer_id).exists()

    def get(self, explorer_id: str) -> Profile:
        f = self._file(explorer_id)
        try:
            mtime = f.stat().st_mtime_ns
        except FileNotFoundError:
            self._cache.pop(explorer_id, None)
            raise KeyError(explorer_id)
        hit = self._cache.get(explorer_id)
        if hit and hit[0] == mtime:
            return hit[1]
        profile = Profile.model_validate_json(f.read_text())
        self._cache[explorer_id] = (mtime, profile)
        return profile

    def all(self) -> list[Profile]:
        return [self.get(i) for i in self.ids()]

    def write(self, profile: Profile) -> None:
        self.paths.profiles.mkdir(parents=True, exist_ok=True)
        f = self._file(profile.explorer_id)
        f.write_text(profile.model_dump_json(indent=2))
        self._cache[profile.explorer_id] = (f.stat().st_mtime_ns, profile)

    def update(self, explorer_id: str, data: dict, expected_version: int) -> Profile:
        """Write a new version, keeping the old one under data/history/<id>/v<n>.json."""
        with _lock:
            current = self.get(explorer_id)
            if current.version != expected_version:
                raise VersionConflict(explorer_id, expected_version, current.version)
            hist = self.paths.history / explorer_id
            hist.mkdir(parents=True, exist_ok=True)
            (hist / f"v{current.version}.json").write_text(current.model_dump_json(indent=2))
            new = Profile(explorer_id=explorer_id, version=current.version + 1, updated_at=now(), data=data)
            self.write(new)
            return new

    def version(self, explorer_id: str, n: int) -> Profile:
        current = self.get(explorer_id)
        if n == current.version:
            return current
        f = self.paths.history / explorer_id / f"v{n}.json"
        if not f.exists():
            raise KeyError(f"{explorer_id} v{n}")
        return Profile.model_validate_json(f.read_text())

    def history(self, explorer_id: str) -> list[Profile]:
        hist = self.paths.history / explorer_id
        files = sorted(hist.glob("v*.json"), key=lambda p: int(p.stem[1:])) if hist.exists() else []
        return [Profile.model_validate_json(p.read_text()) for p in files]


class VersionConflict(Exception):
    def __init__(self, explorer_id: str, expected: int, actual: int):
        super().__init__(f"{explorer_id}: profile is at v{actual}, session was based on v{expected}")
        self.expected, self.actual = expected, actual


class ChangeLog:
    """Append-only JSON Lines file, one ChangeRecord per line."""

    def __init__(self, paths: Paths):
        self.file = paths.changelog

    def append(self, records: list[ChangeRecord]) -> None:
        if not records:
            return
        self.file.parent.mkdir(parents=True, exist_ok=True)
        with _lock, self.file.open("a") as f:
            for r in records:
                f.write(r.model_dump_json() + "\n")

    def read(self, explorer_id: str | None = None) -> list[ChangeRecord]:
        if not self.file.exists():
            return []
        out = []
        for line in self.file.read_text().splitlines():
            if line.strip():
                rec = ChangeRecord.model_validate(json.loads(line))
                if explorer_id is None or rec.explorer_id == explorer_id:
                    out.append(rec)
        return out

    @staticmethod
    def reverted_by(records: list[ChangeRecord]) -> dict[str, str]:
        """change_id -> the change_id of the revert that undid it. The log stays append-only;
        reverted rows are hidden when read, not deleted."""
        out: dict[str, str] = {}
        for r in records:
            for cid in r.reverts:
                out[cid] = r.change_id
        return out
