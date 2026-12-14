# data/

Everything here except this file is git-ignored, because the profiles hold personal information.

| Path | What | Written by |
|---|---|---|
| `seed/` | The original seed file, copied as provided | `explorers ingest` |
| `profiles/<explorer_id>.json` | **Current profile**: `{explorer_id, version, updated_at, data}` | ingest, then each commit |
| `history/<explorer_id>/v<n>.json` | Every superseded version | commit |
| `changelog/changelog.jsonl` | **Change log**: one decision per line, append-only | commit |
| `sessions/<session_id>.json` | Each deep dive: suggestions, review state, summary, token usage | deep dive and review |
| `exports/` | Flat `profiles.*` and `changelog.*` tables | `explorers export` |
