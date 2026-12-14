"""Load the seed dataset into one JSON profile per explorer, and draft the field schema.

The seed can be CSV, TSV, Excel, JSON (array of records), JSON Lines or Parquet.
Column names are normalised to snake_case; the seed file itself is copied untouched
to data/seed/.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pandas as pd

from . import fields as fieldmod
from .config import Paths
from .fields import FieldSpec, Schema
from .models import Profile
from .store import ProfileStore

ID_CANDIDATES = ("explorer_id", "id", "uid", "slug")
NAME_CANDIDATES = ("name", "full_name", "explorer_name", "display_name")


def snake(s: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(s))  # fullName -> full_Name
    return re.sub(r"[^0-9a-zA-Z]+", "_", s).strip("_").lower() or "field"


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-") or "explorer"


def read_records(path: Path) -> tuple[list[str], list[dict]]:
    """Return (columns in first-seen order, rows). JSON is read directly so nested values survive."""
    suffix = path.suffix.lower()
    if suffix in (".json", ".jsonl"):
        if suffix == ".json":
            rows = json.loads(path.read_text())
            if isinstance(rows, dict):  # {"explorers": [...]} style wrapper
                rows = next(v for v in rows.values() if isinstance(v, list))
        else:
            rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        cols: dict[str, None] = {}
        for r in rows:
            cols.update(dict.fromkeys(r))
        return list(cols), rows
    df = read_table(path)
    return [str(c) for c in df.columns], records(df)


def read_table(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
    if suffix == ".tsv":
        return pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, na_values=[""])
    if suffix in (".xlsx", ".xls"):
        return pd.read_excel(path, dtype=str)
    if suffix == ".jsonl":
        return pd.read_json(path, lines=True)
    if suffix == ".json":
        return pd.read_json(path)
    if suffix == ".parquet":
        return pd.read_parquet(path)
    raise ValueError(f"Unsupported seed format: {suffix}")


def records(df: pd.DataFrame) -> list[dict]:
    # JSON round trip turns NaN into None and numpy scalars into plain Python values.
    return json.loads(df.to_json(orient="records", date_format="iso", force_ascii=False))


def infer_type(values: list) -> str:
    vals = [v for v in values if v not in (None, "")]
    if not vals:
        return "string"
    if all(isinstance(v, list) for v in vals):
        return "list"
    if all(isinstance(v, bool) for v in vals):
        return "boolean"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
        return "number"
    strs = [str(v) for v in vals]
    if sum(s.startswith(("http://", "https://")) for s in strs) / len(strs) > 0.8:
        return "url"
    if sorted(len(s) for s in strs)[len(strs) // 2] > 200:
        return "text"
    return "string"


def ingest(
    seed_path: Path,
    paths: Paths,
    id_column: str | None = None,
    name_column: str | None = None,
    force: bool = False,
) -> tuple[int, Schema]:
    paths.ensure()
    store = ProfileStore(paths)
    if store.ids() and not force:
        raise FileExistsError(
            f"{paths.profiles} already holds profiles. Pass --force to rebuild them from the seed "
            "(this discards accepted edits; the change log is kept)."
        )

    raw_cols, raw_rows = read_records(seed_path)
    columns = [snake(c) for c in raw_cols]
    if len(set(columns)) != len(columns):
        dupes = sorted({c for c in columns if columns.count(c) > 1})
        raise ValueError(f"Columns collide after snake_casing: {dupes}")
    rename = dict(zip(raw_cols, columns))
    rows = [{rename[k]: v for k, v in r.items()} for r in raw_rows]

    id_col = snake(id_column) if id_column else next((c for c in ID_CANDIDATES if c in columns), None)
    name_col = snake(name_column) if name_column else next((c for c in NAME_CANDIDATES if c in columns), None)
    if id_col and id_col not in columns:
        raise ValueError(f"No column {id_col!r} in seed")
    if not id_col and not name_col:
        raise ValueError("Seed needs an id column or a name column; pass --id-column or --name-column")

    if force:
        for p in paths.profiles.glob("*.json"):
            p.unlink()

    seen: dict[str, int] = {}
    for row in rows:
        raw = row.get(id_col) if id_col else row.get(name_col)
        base = slugify(raw) if raw not in (None, "") else "explorer"
        n = seen.get(base, 0) + 1
        seen[base] = n
        explorer_id = base if n == 1 else f"{base}-{n}"
        store.write(Profile(explorer_id=explorer_id, data=row))

    shutil.copy2(seed_path, paths.seed / seed_path.name)

    old = fieldmod.load(paths.fields)
    specs = []
    for col in columns:
        prev = old.get(col)
        specs.append(prev or FieldSpec(name=col, type=infer_type([r.get(col) for r in rows]),
                                       editable=col != id_col))
    schema = Schema(id_field=id_col or "explorer_id", display_name_field=name_col or old.display_name_field,
                    fields=specs)
    fieldmod.save(schema, paths.fields)
    return len(rows), schema
