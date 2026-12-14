"""Apply one edit (set / append / remove) to a profile's data. Pure functions, no I/O."""

from __future__ import annotations

import copy
from typing import Any

from .fields import Schema


class EditError(ValueError):
    pass


def _coerce(value: str, ftype: str) -> Any:
    if ftype == "number":
        try:
            f = float(value)
            return int(f) if f.is_integer() else f
        except ValueError as e:
            raise EditError(f"{value!r} is not a number") from e
    if ftype == "boolean":
        v = value.strip().lower()
        if v in ("true", "yes", "1"):
            return True
        if v in ("false", "no", "0"):
            return False
        raise EditError(f"{value!r} is not a boolean")
    return value


def _norm_url(u: str) -> str:
    return u.strip().lower().split("#")[0].rstrip("/").removeprefix("https://").removeprefix("http://").removeprefix("www.")


def award_key(a: dict) -> str:
    """Same award: same name (case and spacing ignored) in the same year."""
    return " ".join(str(a.get("name", "")).lower().split()) + "|" + str(a.get("year", "")).strip()


def _apply_records(out: dict, field: str, op: str, value: str, item: dict | None,
                   kind: str = "links") -> tuple[dict, Any, Any]:
    """Lists of records: links (one per URL) or awards (one per name and year)."""
    key, need, tool = ((lambda x: _norm_url(x.get("url", ""))), "url", "propose_link") if kind == "links" \
        else (award_key, "name", "propose_award")
    old = out.get(field)
    recs = [dict(x) for x in (old or [])]
    if op == "append":
        if not item or not item.get(need):
            raise EditError(f"{field!r} takes {kind} records; propose them with {tool}")
        if any(key(x) == key(item) for x in recs):
            raise EditError(f"{item.get('url') or item.get('name')} is already in {field!r}")
        recs.append(dict(item))
    elif op == "remove":
        keep = [x for x in recs if key(x) != (_norm_url(value) if kind == "links" else value)
                and x.get("name") != value]
        if len(keep) == len(recs):
            raise EditError(f"{value!r} is not in {field!r}")
        recs = keep
    else:
        raise EditError(f"Use append or remove for {field!r}")
    out[field] = recs
    return out, old, recs


def _apply_link(out: dict, field: str, op: str, value: str, item: dict | None) -> tuple[dict, Any, Any]:
    return _apply_records(out, field, op, value, item, "links")


def apply_edit(data: dict, schema: Schema, field: str, op: str, value: str,
               item: dict | None = None) -> tuple[dict, Any, Any]:
    """Return (new_data, old_value, new_value). Unknown fields are created (new_field suggestions)."""
    spec = schema.get(field)
    if spec is not None and not spec.editable:
        raise EditError(f"Field {field!r} is not editable")
    ftype = spec.type if spec else "string"
    if ftype == "geo":
        # The whole point is replaced; propose it with propose_location.
        if op != "set" or not item or item.get("latitude") is None or item.get("longitude") is None:
            raise EditError(f"{field!r} takes a whole location; propose it with propose_location")
        out = copy.deepcopy(data)
        old = out.get(field)
        out[field] = dict(item)
        return out, old, out[field]
    if ftype == "awards":
        return _apply_records(copy.deepcopy(data), field, op, value, item, "awards")
    if ftype == "links" or (spec is None and item is not None):
        return _apply_link(copy.deepcopy(data), field, op, value, item)
    if spec and spec.allowed_values and op != "remove" and value not in spec.allowed_values:
        raise EditError(f"{value!r} is not an allowed value for {field!r}")
    sep = spec.separator if spec else None
    out = copy.deepcopy(data)
    old = out.get(field)

    if op == "set":
        new = _coerce(value, ftype)
    elif op == "append" and old in (None, "") and ftype != "list" and not sep:
        new = _coerce(value, ftype)  # appending to an empty single-value field is just a set
    elif op in ("append", "remove"):
        if isinstance(old, list) or ftype == "list":
            items = list(old or [])
        elif sep:
            items = [s.strip() for s in str(old).split(sep.strip())] if old else []
            items = [s for s in items if s]
        else:
            raise EditError(f"Field {field!r} holds a single value; use 'set', or give it a separator in fields.yaml")
        if op == "append":
            if value not in items:
                items.append(value)
        else:
            if value not in items:
                raise EditError(f"{value!r} is not in {field!r}")
            items.remove(value)
        new = items if (isinstance(old, list) or ftype == "list") else sep.join(items)
    else:
        raise EditError(f"Unknown op {op!r}")

    out[field] = new
    return out, old, new
