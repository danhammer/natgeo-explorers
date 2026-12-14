# API contract for the front-end

Base URL: `http://127.0.0.1:8000` (`uv run explorers serve`). JSON everywhere. CORS is open.

## Page URLs

The server returns the front-end for each of these paths; the page reads the path and shows
that view. Links can be bookmarked and shared, and the browser's Back button works.

| URL | Shows |
|---|---|
| `/explorers/{id}` | The explorer's profile (and reopens an unsaved review, if any) |
| `/explorers/{id}/history` | The profile's History tab: versions, changes, links to each deep dive |
| `/explorers/{id}/log` | The explorer page's **Edit log** tab; add `?reviewer=`, `?decision=`, `?show_reverted=1` |
| `/explorers/{id}/sessions/{session_id}` | One deep dive and its review (read-only once saved) |
| `/log` | Edit log for everyone; `?reviewer=Name` for one reviewer (`?reviewer=` empty = no name), `?decision=accepted\|edited\|manual\|rejected` |
| `/` | Home: every explorer on a 3D globe, with floating search; `?focus={id}` flies to one explorer (`/globe` redirects here) |
| `/ask` | Home, second tab: ask questions about the whole dataset in a chat |

## Browse

| Method | Path | Returns |
|---|---|---|
| GET | `/api/health` | `{ok, mode, profiles}` |
| GET | `/api/schema` | Field schema: `{id_field, display_name_field, fields: [{name, type, description, editable, separator}]}` |
| GET | `/api/explorers?q=&limit=50&offset=0` | `{total, items: [{explorer_id, name, version, updated_at}]}` |
| GET | `/api/explorers/{id}` | `Profile`: `{explorer_id, version, updated_at, data: {field: value}}` |
| GET | `/api/geo` | `{count, points: [{id, name, title, headshot, lat, lon, place, confidence, precision, type}]}` for the globe |
| GET | `/api/changelog?reviewer=&explorer_id=&decision=&include_reverted=false&limit=200&offset=0` | Edit log, newest first: `{total, reverted, reviewers: [{name, count}], items: [ChangeRecord + explorer_name + reverted_by]}`. `reviewer=` (empty) matches commits saved without a name. Changes undone by a revert are left out unless `include_reverted=true`; `reverted` counts them |
| POST | `/api/changelog/{change_id}/revert` | Body `{reviewer, note?, expected_version?}`. Puts that change's field back to its value in `profile_version_before`, as a new profile version, and logs a `reverted` row whose `reverts` lists the changes it undid (that change and every later visible change to the same field). 409 if already reverted, the value is unchanged, or the version moved |
| GET | `/api/explorers/{id}/history` | `{versions: [Profile], changes: [ChangeRecord], sessions: [Session without suggestions]}` |

## Ask (chat over the dataset)

```
POST /api/chat   {"question": "How many explorers work with chimpanzees?", "chat_id": null}
     -> application/x-ndjson, one event per line
```

Claude answers from the current profiles only, through three local tools: `search_explorers`
(a case-insensitive regular expression over name, role, disciplines, biography, grants, awards
and links, plus filters for discipline, country and explorer_since year; returns the total and a
page of matches with snippets), `count_explorers` (the same filters, grouped by a field) and
`get_explorer`. Explorers are linked in the answer as `[Name](/explorers/<id>)`.

| `type` | Fields | Meaning |
|---|---|---|
| `chat` | `chat_id` | Always first. Send it back with the next question to follow up |
| `turn` | | A model turn begins |
| `text` | `text` | Answer text, streamed (Markdown) |
| `tool` | `name`, `input`, `summary`, `ok` | A tool ran; `summary` is e.g. "65 explorers". Text streamed earlier in the same turn was a progress note, not the answer |
| `error` | `error` | Something failed |
| `done` | `usage` | Last: turns, tokens, `est_cost_usd` |

Conversations are kept in server memory, so they're lost on restart. In demo and replay mode
the answer is a keyword search with no API call. `EXPLORERS_CHAT_EFFORT` (default `medium`) sets the
effort.

## Deep dive (the button)

```
POST /api/explorers/{id}/deep-dive            -> 202 Session {session_id, status: "running", base_version, ...}
GET  /api/sessions/{session_id}/events        -> text/event-stream
GET  /api/sessions/{session_id}               -> Session (poll instead of SSE if you prefer)
```

The event stream sends, as they happen: `activity` events for each research step,
`suggestion` events for each recorded suggestion, and one final `status` event:

```
event: suggestion
data: {"suggestion_id": "sug_…", "field": "affiliation", "op": "set",
       "current_value": "Old University", "proposed_value": "New University",
       "category": "update", "confidence": "high", "rationale": "…",
       "sources": [{"url": "…", "title": "…", "publisher": "…", "published_date": "2026-05", "quote": "…"}],
       "status": "pending", "final_value": null, "reviewer_note": "", ...}

event: status
data: {"status": "ready" | "failed", "summary": "…", "error": null, "usage": {…}}
```

```
event: activity
data: {"kind": "search", "query": "…", "seq": 3, "at": "2026-12-03T18:01:12+00:00"}
```

| `kind` | Fields | Meaning |
|---|---|---|
| `note` | `text` | Claude's progress note between steps ("Checking her current affiliation…") |
| `search` | `query` | A web search was issued |
| `results` | `count`, `results[]` (`title`, `url`, `page_age`) | What the search returned (first 8) |
| `fetch` | `url` | A page fetch was issued |
| `fetched` | `url`, `title` | The page was read |
| `tool_error` | `tool`, `error` | A search or fetch failed (e.g. `url_not_accessible`) |
| `proposing` | `field`, `op`, `url`? | Claude called `propose_edit`, `propose_link` (with `url`), `propose_location` or `propose_award`; the proposal is being checked |
| `suggested` | `field`, `op`, `suggestion_id` | The proposal passed and is now a suggestion |
| `bounced` | `field`, `op`, `value`, `reason`, `url`? | The proposal failed validation (locked field, value outside a vocabulary, duplicate, malformed or source-less input) and went back to Claude to fix |
| `usage` | `turns`, `input_tokens`, `output_tokens`, `web_search_requests`, `web_fetch_requests`, `est_cost_usd` | Running totals after each model turn |

Every `proposing` is followed by either `suggested` or `bounced` for the same field. The
full feed is also saved on the session as `activity[]`.

In the browser, `new EventSource(url)` with listeners for `activity`, `suggestion` and `status`.
Close it on `status`. Reconnecting replays every event from the start, so key suggestions by
`suggestion_id` and activity by `seq`.

- **Links.** Suggestions for the `external_links` field (type `links`) carry an `item`:
  `{url, title, kind, publisher, date, description}`, where `kind` is one of news, talk, video,
  podcast, interview, article, publication, other. `proposed_value` is the link's title and
  `sources[0]` is the page itself, with a quote. For these, `decision: "edited"` with
  `final_value` replaces the link's **description**. The change log records the link
  record itself as `new_value` (`old_value` is null).
- **Location.** A suggestion for `geolocation` (type `geo`, from `propose_location`) is `op: "set"`
  with an `item` holding the whole new point, in the seed's shape: `{latitude, longitude, place,
  city, region, country, countryCode, precision, confidence, rationale, basis: "research", method,
  revisedAt}` plus `locationType` (`base` | `fieldwork`) **only when the sources say which**.
  `current_value` and `proposed_value` are one-line summaries ("place (lat, lon)").
  `decision: "edited"` with `final_value` replaces the **place name**; the point stays.
- **Awards.** Suggestions for `awards` (type `awards`, from `propose_award`) are `op: "append"`
  with an `item`: `{name, awarding_body, year, date, url, description, timing}`. `timing` is
  `before` | `after` | `same_year` | `unknown` relative to the profile's `explorer_since`,
  worked out by the server (as finely as both dates allow; the same year with no month is
  `same_year`). One award per name and year. `decision: "edited"` replaces the award's **name**.
- `op`: `set` replaces the value; `append` / `remove` add or drop one item in a list field
  (or a string field with a `separator` in the schema).
- `category`: `correction` | `update` | `enrichment` | `new_field` (a field not yet in the schema).
- A deep dive usually takes a few minutes. Reviewers can decide on suggestions while it runs.

## Review

```
POST /api/sessions/{session_id}/suggestions/{suggestion_id}
     {"decision": "accepted" | "rejected" | "edited" | "pending", "final_value": "…", "note": "…"}
```

`edited` means accepted with the reviewer's own wording in `final_value`. `pending` undoes
a decision. Returns the updated suggestion. Returns 409 once the session is committed.

## Save

```
POST /api/sessions/{session_id}/preview   {"manual_edits": [...]}            -> {data, errors, warnings}
POST /api/sessions/{session_id}/commit    {"reviewer": "name", "manual_edits": [
                                             {"field": "bio", "op": "set", "value": "…", "note": "…"}]}
     -> {profile: Profile (new version), changes: [ChangeRecord], unreviewed: n}
```

`warnings` flags long-text fields (the biography) that still mention a value an accepted edit
replaced, e.g. the old affiliation. They don't block saving.

To reopen a review after a page reload, take the newest entry in
`GET /api/explorers/{id}/history` → `sessions`; if its status is `running` or `ready`, attach to
its event stream (which replays everything).

Commit applies every accepted and edited suggestion, plus any manual edits, as **one new
profile version**. The previous version moves to `data/history/`. Every decision, rejections
included, is appended to the change log. Suggestions still `pending` are left out and not
logged.

Errors: 409 if research is still running, the session is already committed, an edit can't
be applied (`detail.errors` lists which), or someone else committed a change to this profile
after the session started (re-run the deep dive).

## ChangeRecord (one row of the change log)

`change_id, explorer_id, session_id, suggestion_id, field, op, old_value, new_value,
decision (accepted|edited|rejected|manual), category, confidence, rationale, sources[],
reviewer, reviewer_note, model, profile_version_before, profile_version_after, committed_at`

For rejected rows, `new_value` is what was proposed and `profile_version_after` is null.

## Reverting

The change log file stays append-only: a revert adds one `decision: "reverted"` row; the rows it
undid stay on disk and are hidden when the log is read (`include_reverted=true`, or "show reverted"
in the UI, brings them back, dimmed). A revert is itself a change, so it can be reverted too.
