# natgeo-explorers

Keep National Geographic explorer profiles accurate and current. Start from the existing
record of explorers (the seed dataset). For any one explorer, a **deep dive** has Claude
search the web and news and propose cited edits. A reviewer accepts, edits or rejects each
one. Committing saves a new version of the profile and writes every decision to a separate
change log.

```
seed dataset ──ingest──▶ profiles/ (v1)
                             │
          [Deep dive] ──▶ Claude + web_search + web_fetch ──▶ propose_edit (one call per edit, with sources)
                             │                                      │ streamed to the page as found
                             ▼                                      ▼
                         reviewer: accept / edit / reject each suggestion (+ manual edits)
                             │
                          commit ──▶ profiles/ (v2), history/ (v1)
                                 └─▶ changelog/changelog.jsonl (accepted, edited, rejected, manual)
```

## Quick start

```bash
uv sync
uv run explorers ingest path/to/seed.csv      # also .xlsx .json .jsonl .parquet .tsv
#   --id-column <col>     stable id column, if the seed has one (else ids come from names)
#   --name-column <col>   display name column, if it isn't name / full_name
$EDITOR config/fields.yaml                    # add field descriptions; lock fields; set separators
uv run explorers list

ant auth login                                # or: export ANTHROPIC_API_KEY=...
uv run explorers research <explorer_id>       # one deep dive in the terminal
uv run explorers serve                        # API for the front-end, http://127.0.0.1:8000
uv run explorers log                          # the change log
uv run explorers export --format csv          # data/exports/profiles.csv, changelog.csv
uv run pytest
```

## Working on the front-end without spending tokens

```bash
uv run explorers serve --port 8010 --mode demo --reload   # dev server: placeholder suggestions, no API key
uv run explorers serve --mode replay                      # re-streams the explorer's last live deep dive
```

The starter UI is plain HTML/CSS/JS in `web/` (no build step): edit and refresh the browser.
Each explorer and view has its own URL, e.g. `/explorers/<id>/log` or `/log?reviewer=<name>`;
see [docs/api.md](docs/api.md#page-urls).
`--reload` restarts the server when Python files change.

Both stream suggestions through exactly the same endpoints as a live run.

## Layout

| Path | Role |
|---|---|
| `src/explorer_profiles/ingest.py` | Seed → one JSON profile per explorer; drafts `config/fields.yaml` from the columns |
| `src/explorer_profiles/fields.py` | Field schema: type, description, editable, list separator |
| `src/explorer_profiles/research.py` | The deep dive: system prompt, tools, the Claude loop; demo and replay stand-ins |
| `src/explorer_profiles/chat.py` | Ask tab: Claude answers questions about the whole dataset with local search and count tools |
| `src/explorer_profiles/sessions.py` | Session lifecycle: start → suggestions → decisions → commit |
| `src/explorer_profiles/editing.py` | Applies `set` / `append` / `remove` to a profile |
| `src/explorer_profiles/store.py` | Profiles, version history, append-only change log (plain files) |
| `src/explorer_profiles/api.py` | FastAPI endpoints, including the server-sent event stream; contract in [docs/api.md](docs/api.md) |
| `src/explorer_profiles/cli.py` | `explorers` command |
| `data/` | All data; git-ignored ([data/README.md](data/README.md)) |
| `web/` | Your front-end goes here |

## Design choices

- **The schema comes from the seed.** No column names are hard-coded. `ingest` infers the
  fields, and `config/fields.yaml` is where you describe them for Claude, mark fields
  `editable: false` (ids, anything set by NGS staff only), and give multi-value text fields
  a `separator`. Claude can also propose `new_field` edits for information the schema lacks.
- **Every suggestion needs evidence.** Each edit carries at least one source: URL, title,
  publisher, date and a verbatim quote. The prompt asks Claude to check that a source is
  about this explorer and not someone with a similar name.
- **Suggestions arrive as they are found.** Claude calls `propose_edit` as soon as an
  edit is supported, and each call is validated and saved right away. The front-end can
  show suggestions, and reviewers can decide on them, while research continues.
- **Links to coverage and talks.** The deep dive also looks for news reports, talks, interviews,
  podcasts and videos by or about the explorer. It opens each one and proposes it for
  `external_links` with a short description of its content. Reviewers can rewrite the
  description before accepting.
- **Location and awards.** The deep dive checks the explorer's point on the map against its
  sources and can propose a revised location (`propose_location`); whether it is a home base
  or a fieldwork area is optional. It also records awards and honours (`propose_award`) in an
  `awards` field, each marked as won before or after the explorer's `explorer_since` date.
- **Rejections are kept.** Rejected suggestions go in the change log and are passed back
  to Claude on the next deep dive, so it doesn't propose them again without new evidence.
- **One commit makes one version.** Each commit checks the profile version the session
  started from. If someone else saved a change in between, the commit is refused, not merged.
- **Model:** `claude-opus-5-5` at effort `high` (`EXPLORERS_MODEL`, `EXPLORERS_EFFORT`), with
  Anthropic's server-side web search and fetch. Refusal fallback (`fallbacks: "default"`)
  is on, so if a safety classifier declines a turn, the API retries it on a fallback model.
  Token and search counts are saved on each session.

## Next steps

- [ ] Drop in the seed dataset and tune `config/fields.yaml`
- [ ] Run a few live deep dives and tune the prompt in `research.py` against what reviewers accept
- [ ] Check each quote against the page text Claude fetched (mark suggestions `quote_verified`)
- [ ] Reviewer identity and auth in front of the API
- [ ] Batch mode: queue deep dives for explorers whose profiles haven't been updated recently
- [ ] Move `store.py` to a database if several reviewers will edit at once
