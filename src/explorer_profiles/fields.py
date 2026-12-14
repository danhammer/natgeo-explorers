"""The field schema: which profile fields exist, what they hold, and which Claude may edit.

`explorers ingest` writes a first draft of config/fields.yaml from the seed's columns.
Edit it by hand afterwards: add descriptions (Claude reads them), mark fields
`editable: false`, set list separators, and choose the display-name field.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

# "links": a list of link records {url, title, kind, publisher, date, description}.
# "geo": a point {latitude, longitude, place, precision, confidence, ...} (see geolocate.py).
# "awards": a list of award records {name, awarding_body, year, date, url, description, timing}.
FieldType = Literal["string", "text", "number", "boolean", "list", "url", "date", "links", "geo", "awards"]


class FieldSpec(BaseModel):
    name: str
    type: FieldType = "string"
    description: str = ""
    editable: bool = True
    # For string fields that hold several values ("Kenya; Tanzania"), the separator
    # lets append/remove work item by item.
    separator: str | None = None
    # A controlled vocabulary: edits (or list items) must be one of these.
    allowed_values: list[str] | None = None


class Schema(BaseModel):
    id_field: str = "explorer_id"
    display_name_field: str | None = None
    # Extra fields returned in list results (e.g. title, affiliation, photo) for the browse view.
    summary_fields: list[str] = Field(default_factory=list)
    fields: list[FieldSpec] = Field(default_factory=list)

    def get(self, name: str) -> FieldSpec | None:
        return next((f for f in self.fields if f.name == name), None)

    def names(self) -> list[str]:
        return [f.name for f in self.fields]

    def for_prompt(self) -> list[dict]:
        return [f.model_dump(exclude_none=True) for f in self.fields]


def load(path: Path) -> Schema:
    if not path.exists():
        return Schema()
    return Schema.model_validate(yaml.safe_load(path.read_text()) or {})


def save(schema: Schema, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(schema.model_dump(exclude_none=True), sort_keys=False, allow_unicode=True))
