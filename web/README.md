# Attribution Dashboard (web)

A local, **read-only** dashboard over `attribution.db`:

- **Backend** — `web/api.py`, a FastAPI app that serves JSON. It opens the DB in
  read-only mode (`sqlite … mode=ro`), so it can never write. **All** logic —
  format-aware ranking, reply/retweet exclusion, main-vs-alt classification —
  lives here, not in the frontend.
- **Frontend** — `web/ui/`, a small React (Vite) app. One self-contained
  component per panel, each fetching one endpoint, so panels can be added or
  deepened in isolation.

## Run it

You need **two** processes: the API and the UI dev server.

### 1. API (from the repo root)

```bash
# deps (once): pip install -r requirements.txt
./.venv/bin/python -m uvicorn web.api:app --reload --port 8000
```

Sanity check: <http://localhost:8000/api/health> · interactive docs at
<http://localhost:8000/api/docs>.

Point it at a different DB with `ATTRIBUTION_DB_PATH=/path/to.db`.

### 2. UI (in `web/ui/`)

```bash
cd web/ui
npm install     # once
npm run dev     # http://localhost:5173
```

The Vite dev server proxies `/api` → `http://localhost:8000`, so there's no CORS
to configure. If your API runs elsewhere, set `VITE_API_TARGET`:

```bash
VITE_API_TARGET=http://localhost:9000 npm run dev
```

Open <http://localhost:5173>.

### Production-ish build (optional)

```bash
cd web/ui && npm run build      # outputs web/ui/dist/
```

Serve `dist/` from any static host and set `VITE_API_BASE` at build time to the
API origin (the app otherwise calls same-origin `/api`).

## Panels

| Panel | Endpoint | What it shows |
|-------|----------|---------------|
| A/B Overview | `GET /api/split` (View A) · `GET /api/pipeline` (View B) | A/B toggle: View A = Sprout-handle reach grid; View B = ClickUp pipeline hygiene (funnel + Live-Link coverage) — see below |
| Editor Impact Tracker | `GET /api/editors` | one row per editor — content count (solid) + summed metrics across linked content, with a per-editor coverage indicator |
| Channels | `GET /api/channels` | handles ranked by total views + impressions |
| Post detail | `GET /api/post/{id}` | full metrics + history, permalink, and the content's drive link + editor (the "who made it" path) |

> The post-level top-posts ranking is still served at `GET /api/leaderboard` (same
> filters) for drill-in/future use, but the primary left panel is now the editor tracker.

### A/B Overview — two lenses (View A reach · View B hygiene)

The Overview has an **A/B toggle** over two different questions:

- **View A — Sprout handles** (`GET /api/split`, default): published **reach** by handle —
  a 2×3 grid (Main / Alt × Posts / Views / Impressions). Main = the `MAIN_HANDLES` Sprout
  display-name segment; the live, metric-driven segment used everywhere else (byte-identical
  to the original endpoint). **Honors the dashboard's platform/date filters.**
- **View B — ClickUp pipeline** (`GET /api/pipeline`): production-pipeline **hygiene**, not
  performance — "what's in the pipeline, and how clean is it?"

View B is a **counts-and-coverage** panel (no metrics join):

1. **The production funnel** — Standby → In Progress → Ready to Post → Complete, with ticket
   counts. "What's in the pipeline and where."
2. **The headline hygiene metric** — **% of completed tickets that have a Live Link**, with
   the **N completed tickets missing a Live Link** worklist directly beneath it. That gap is
   what the Live-Link push exists to close, and N is literally the worklist size.

`Ready to Post = scheduled` and `Complete = published`, so the published/scheduled split
lives naturally in the funnel rather than as separate metrics. (That mapping is the pluggable
`ingest/clickup.resolve_post_state` — ClickUp status now, a Publer state field later — and is
also persisted per-post on `posts.post_state`, the granular layer under the funnel aggregate.)

**Why hygiene, not metrics:** the pipeline has almost no metrics of its own (a ClickUp post
only gains metrics once its Live Link matches a Sprout post). Performance is already View A's
job and the editor tracker's job, so View B measures pipeline *state* instead.

**Data source — the `pipeline_funnel` snapshot.** The funnel + Live-Link coverage derive from
the ClickUp **status** + **Live Link field** the sync already streams: each full `clickup.py`
sync tallies every in-scope ticket by status (and whether it carries a Live Link) and replaces
the tiny `pipeline_funnel` table. The panel then reads four rows — no live streaming, no
metrics join. Refresh standalone with `clickup.sync_pipeline_funnel()`.

**Not filtered.** View B is intentionally **global** pipeline state — it ignores the
dashboard's platform/date filters (those scope View A). The headline "% of completed tickets"
is a whole-pipeline number, not a per-platform slice. (A platform pill set to e.g. Facebook
rescopes View A only.)

### Editor Impact Tracker — coverage is honest

For each editor it shows **name, email, content count, and summed metrics**
(impressions, reach, engagement, views). The link path is:

```
editor → their credited ClickUp content → that content's Live Link (permalink)
       → the SAME permalink on a Sprout post → that post's metrics
```

Most ClickUp tickets have **no Live Link yet**, so coverage is deliberately sparse —
often **0 of N** today. The `metrics linked: X of N items` indicator makes that subset
explicit, so the metric sums are never mistaken for an editor's whole output. As Live
Links are added upstream, the match happens on the next sync and coverage fills in
**automatically — no rebuild**. The metric sums are date-range-reactive; the content
count is the solid all-time denominator.

Editors are **discovered purely from ClickUp assignees** (`ingest/attribute.py`) — no
hardcoded roster. The resolver merges the same human across a corporate and a personal
email by their full display name (e.g. `julia.fenn@agency.com` ==
`jufreelance@example.com` → one person), and excludes **only bots** (ClickBot,
`*.clickup.com`, any negative-id automation user). Newly-assigned people appear
automatically.

**Empty-assignee fallback (low confidence).** Some tickets have no assignee but still had
a human drop the final asset in a comment (a Drive link or an image). Running
`attribute.py --resolve-asset-fallback` (opt-in — one comment fetch per empty-assignee
ticket, so default runs stay fast) recovers that person as the editor, flagged
`attribution_method = 'asset_provider_fallback'`. The assignee always wins: a real
assignee supersedes a prior fallback. The UI shows the confidence on every credit —
an **`assigned`** badge vs a low-confidence **`via asset drop`** badge — and the editor
tracker shows each editor's fallback count. A fallback credit is a polite "this ticket
is missing its assignee" signal for the diligence loop, never a final answer.

## Filters are global and date-reactive

There is **one** filter bar (platform, format, From/To date, include-replies). It is
owned by `App` and passed to **every** panel — changing any filter (especially the
date range) recomputes the **split cards, channels, AND editor tracker together**. No
panel ever shows all-time numbers while another is filtered.

- `GET /api/split`, `/api/channels`, `/api/editors`, `/api/leaderboard` all accept the
  same `platform` / `format` / `start` / `end` / `include_replies` params and filter
  server-side. Date comparison is on the `YYYY-MM-DD` prefix, so `end` is inclusive
  of the whole day. (On the editor tracker the date range filters the metric sums;
  the content count stays all-time.)
- `GET /api/filters` returns `date_min` / `date_max`; on load the UI defaults the
  range to `max(date_min, date_max − 90d) … date_max` so it always shows data.

## Handle icons

Sprout exposes no per-handle avatar, so each handle is marked with a **per-platform
badge** (`PlatformIcon`) — a brand-coloured inline glyph, no external image requests —
shown next to handles in the Channels panel. The editor tracker (editors aren't
platform-specific) uses a derived **initials avatar** instead.

## The knobs (edit in `web/api.py`)

All near the top of the file, under **EDITABLE CONFIG**:

- `MAIN_HANDLES` — the set of "main" Founder handles; everything else is "alt".
- `EXCLUDED_FORMATS` — formats kept out of default rankings (`TWITTER_REPLY`,
  `RETWEET_COMMENT`); still queryable with `?include_replies=true`.
- `VIDEO_FORMAT_TOKENS` — substrings that mark a format as video (ranked by
  views); everything else ranks by impressions.

## Data notes

- Metric-driven panels read the `v_post_metrics_latest` view (most-recent
  snapshot per post), collapsed to one row per post.
- Currently only Sprout writes metrics, so the panels reflect Sprout-tracked
  posts. Posts without a metrics snapshot are excluded from rankings but remain
  visible via post detail.
- The editor tracker links an editor's ClickUp content to Sprout metrics by matching
  the content's **Live Link** to a Sprout post's **permalink** (scheme/`www.`/trailing
  slash normalized, case preserved for case-sensitive ids). Until Live Links exist that
  match is empty by design.
