"""Paths and settings. Everything lives under one root so tests can point at a temp dir."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOT = Path(os.environ.get("EXPLORERS_HOME", Path(__file__).resolve().parents[2]))


def _load_dotenv(path: Path) -> None:
    """Read KEY=VALUE lines from .env (git-ignored). Variables already set in the shell win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_dotenv(Path(__file__).resolve().parents[2] / ".env")

MODEL = os.environ.get("EXPLORERS_MODEL", "claude-opus-5-5")
# Opus 5.5 defaults to "medium"; a deep dive is research-heavy, so ask for more.
EFFORT = os.environ.get("EXPLORERS_EFFORT", "high")
# Research mode comes from EXPLORERS_RESEARCH_MODE (or `serve --mode`), read when the server starts:
# live: call Claude. replay: re-emit the explorer's last live session (free; for UI work).
# demo: placeholder research (free; no API key needed).


@dataclass(frozen=True)
class Paths:
    root: Path = DEFAULT_ROOT

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def seed(self) -> Path:
        return self.data / "seed"  # the input you provide; never modified

    @property
    def profiles(self) -> Path:
        return self.data / "profiles"  # current profile, one JSON file per explorer

    @property
    def history(self) -> Path:
        return self.data / "history"  # every superseded profile version

    @property
    def sessions(self) -> Path:
        return self.data / "sessions"  # deep-dive runs and the review state of their suggestions

    @property
    def changelog(self) -> Path:
        return self.data / "changelog" / "changelog.jsonl"  # append-only, separate dataset

    @property
    def exports(self) -> Path:
        return self.data / "exports"

    @property
    def fields(self) -> Path:
        return self.root / "config" / "fields.yaml"

    def ensure(self) -> "Paths":
        for p in (self.seed, self.profiles, self.history, self.sessions,
                  self.changelog.parent, self.exports, self.fields.parent):
            p.mkdir(parents=True, exist_ok=True)
        return self
