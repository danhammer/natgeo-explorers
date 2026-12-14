"""Command line: ingest the seed, run deep dives without the front-end, serve the API, export."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import typer

from . import fields as fieldmod
from .config import Paths
from .ingest import ingest as do_ingest
from .sessions import SessionService
from .store import ChangeLog, ProfileStore

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command()
def ingest(
    seed: Path = typer.Argument(..., exists=True, help="CSV, TSV, XLSX, JSON, JSONL or Parquet"),
    id_column: str = typer.Option(None, help="Column holding a stable explorer id"),
    name_column: str = typer.Option(None, help="Column holding the explorer's display name"),
    force: bool = typer.Option(False, help="Rebuild profiles even if some exist"),
):
    """Load the seed dataset into data/profiles/ and draft config/fields.yaml."""
    paths = Paths()
    n, schema = do_ingest(seed, paths, id_column, name_column, force)
    typer.echo(f"Ingested {n} explorers into {paths.profiles}")
    typer.echo(f"Field schema ({len(schema.fields)} fields) -> {paths.fields}; review and add descriptions.")


@app.command()
def fields():
    """Show the field schema."""
    for f in fieldmod.load(Paths().fields).fields:
        flag = "" if f.editable else "  (locked)"
        typer.echo(f"{f.name:32} {f.type:8} {f.description}{flag}")


@app.command("list")
def list_(q: str = typer.Argument("", help="Filter by name or id")):
    """List explorers."""
    paths = Paths()
    schema = fieldmod.load(paths.fields)
    for p in ProfileStore(paths).all():
        name = str(p.data.get(schema.display_name_field or "", ""))
        if q.lower() in (name + p.explorer_id).lower():
            typer.echo(f"{p.explorer_id:40} v{p.version:<3} {name}")


@app.command()
def research(
    explorer_id: str,
    mode: str = typer.Option("live", help="live | replay | demo"),
):
    """Run a deep dive from the terminal and print the suggestions (saved as a session)."""
    svc = SessionService(Paths(), mode=mode)
    s = svc.start(explorer_id)
    typer.echo(f"Session {s.session_id} ({mode}) ...")
    s = svc.run(s.session_id)
    for sug in s.suggestions:
        typer.echo(f"\n[{sug.category}/{sug.confidence}] {sug.field} {sug.op}: {sug.proposed_value}")
        typer.echo(f"  was: {sug.current_value or '(empty)'}")
        typer.echo(f"  why: {sug.rationale}")
        for src in sug.sources:
            typer.echo(f"  - {src.url}  \"{src.quote}\"")
    typer.echo(f"\nStatus: {s.status}. {s.error or s.summary}")
    typer.echo(f"Usage: {json.dumps(s.usage)}")


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
    mode: str = typer.Option(None, help="live | replay | demo (default: $EXPLORERS_RESEARCH_MODE or live)"),
    reload: bool = typer.Option(False, help="Restart when Python files change (development)"),
):
    """Serve the API, plus the front-end in web/ (static files are re-read on every request)."""
    import os

    import uvicorn

    if mode:
        os.environ["EXPLORERS_RESEARCH_MODE"] = mode  # read by config at import, also in reload workers
    uvicorn.run("explorer_profiles.api:create_app", factory=True, host=host, port=port, reload=reload,
                reload_dirs=[str(Path(__file__).resolve().parent)] if reload else None)


@app.command()
def export(fmt: str = typer.Option("csv", "--format", help="csv | parquet | jsonl")):
    """Write the current profiles and the change log as flat datasets under data/exports/."""
    paths = Paths().ensure()
    profiles = pd.DataFrame([{"explorer_id": p.explorer_id, "profile_version": p.version,
                              "profile_updated_at": p.updated_at,
                              **{k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in p.data.items()}}
                             for p in ProfileStore(paths).all()])
    changes = pd.DataFrame([{**r.model_dump(exclude={"sources"}),
                             "old_value": json.dumps(r.old_value), "new_value": json.dumps(r.new_value),
                             "sources": json.dumps([s.model_dump() for s in r.sources])}
                            for r in ChangeLog(paths).read()])
    for name, df in (("profiles", profiles), ("changelog", changes)):
        out = paths.exports / f"{name}.{fmt}"
        if fmt == "csv":
            df.to_csv(out, index=False)
        elif fmt == "parquet":
            df.to_parquet(out, index=False)
        elif fmt == "jsonl":
            df.to_json(out, orient="records", lines=True, force_ascii=False)
        else:
            raise typer.BadParameter(fmt)
        typer.echo(f"{len(df):>6} rows -> {out}")


geo_app = typer.Typer(help="Best-guess point location for every explorer (Claude, from the profile text).")
app.add_typer(geo_app, name="geolocate")


def _geo_targets(limit: int | None, ids: list[str] | None):
    from . import geolocate as geo
    paths = Paths()
    store = ProfileStore(paths)
    profiles = [store.get(i) for i in ids] if ids else store.all()
    pending = geo.todo(paths, profiles)
    return paths, (pending[:limit] if limit else pending)


@geo_app.command("pilot")
def geo_pilot(n: int = typer.Option(25, help="How many explorers"), sample: bool = typer.Option(True, help="Spread across the list")):
    """Run a few explorers one at a time and print results, usage and a cost estimate for the rest."""
    from . import geolocate as geo
    paths, pending = _geo_targets(None, None)
    picks = pending[:: max(1, len(pending) // n)][:n] if sample else pending[:n]
    recs = geo.run_sync(paths, picks)
    tin = sum(r.get("usage", {}).get("input_tokens", 0) for r in recs)
    tout = sum(r.get("usage", {}).get("output_tokens", 0) for r in recs)
    for r in recs:
        g = r.get("geo")
        typer.echo(f"{r['explorer_id'][:34]:34} " + (f"{g['place'][:34]:34} {g['latitude']:9.4f} {g['longitude']:9.4f} "
                   f"{g['location_type']:9} {g['precision']:11} {g['confidence']:6} {g['rationale'][:70]}" if g else f"ERROR {r.get('error')}"))
    per_in, per_out = tin / max(1, len(recs)), tout / max(1, len(recs))
    rest = len(pending) - len(recs)
    est = rest * (per_in * 4 + per_out * 20) / 1e6 / 2  # Opus 5.5 list price, batch = half
    typer.echo(f"\n{len(recs)} done; avg {per_in:.0f} in / {per_out:.0f} out tokens. "
               f"{rest} left: batch estimate ~${est:.2f}")


@geo_app.command("submit")
def geo_submit(limit: int = typer.Option(None, help="Only the first N pending")):
    """Submit every explorer without a current result as one Message Batch."""
    from . import geolocate as geo
    paths, pending = _geo_targets(limit, None)
    if not pending:
        typer.echo("Nothing to do: every explorer has a current result.")
        raise typer.Exit()
    bid = geo.submit_batch(paths, pending)
    typer.echo(f"Submitted {len(pending)} requests as batch {bid}. Collect with: explorers geolocate collect {bid}")


@geo_app.command("collect")
def geo_collect(batch_id: str):
    """Fetch a finished batch's results into data/geo/geolocations.jsonl."""
    from . import geolocate as geo
    typer.echo(json.dumps(geo.collect_batch(Paths(), batch_id)))


@geo_app.command("apply")
def geo_apply(also: list[Path] = typer.Option(None, help="Another copy of the seed file to update too")):
    """Write the results into the seed file(s) as `geolocation` and into the profiles."""
    from . import geolocate as geo
    paths = Paths()
    seeds = sorted(p for p in paths.seed.glob("*.json") if not p.name.endswith(".pre-geo.json"))
    typer.echo(json.dumps(geo.apply_results(paths, seeds + list(also or [])), indent=1))


@app.command()
def log(explorer_id: str = typer.Argument(None)):
    """Print the change log, optionally for one explorer."""
    for r in ChangeLog(Paths()).read(explorer_id):
        typer.echo(f"{r.committed_at}  {r.explorer_id:30} {r.decision:8} {r.field}: {r.old_value!r} -> {r.new_value!r}")


if __name__ == "__main__":
    app()
