"""A.I.R.'s Portfolio -> Brand -> Handle matrix, READ LIVE. Pulse defines none of it.

WHY THIS EXISTS (operator direction, 2026-09-24)
------------------------------------------------
    "would prefer to set up direct pipelines/syncs using shared infra vs. replica
     entities if we can avoid in practice ... know that AIR web app will continue
     to evolve and want that de facto flowing downstream to Pulse automatically
     drift/dissonance-free reliably"

PR #116 made the dashboard's four tiers mean A.I.R.'s four FounderHQ brands, which
was the right definition — but it encoded that mapping as a dict of brand ids and
names in `web/handles.py`. A hand-maintained copy of another system's taxonomy is
the same shape of thing as the transcribed scorer this repo deleted in September:
correct on the day it is written, and silently wrong the day A.I.R. renames a
brand, re-seeds its ids, or adds a fifth. Nothing would fail; a column would just
quietly read zero, which is exactly how the PREVIOUS tiering stayed broken.

A.I.R. already publishes the matrix for this purpose. From its admin_routes.py:

    "Companion endpoints to /api/internal/handles. Together they let downstream
     products (Cross-Poster, future apps) treat A.I.R. as the master Portfolio->
     Brand->Handle matrix instead of maintaining divergent local copies."

So this module reads it instead of restating it.

WHAT IS A CACHE AND WHAT IS A REPLICA
-------------------------------------
The distinction this module is built around, because it is the one that decides
whether something drifts:

  * a REPLICA is a local DEFINITION that Pulse re-derives answers from. It
    drifts, because nothing makes two definitions of a moving thing stay equal.
  * a CACHE is A.I.R.'s OWN ANSWER, held briefly, refreshed on a clock, and
    stamped with when it was fetched. It goes STALE, which is a different and
    much better failure: it is bounded, it is visible (`age_s`, `source`), and
    the next refresh repairs it without anyone noticing a discrepancy first.

Everything here is a cache. `_SEED` below is the one exception and is a BOOTSTRAP
ONLY — the answer for a cold container that has never reached A.I.R. Every read
reports which of the three answered, so "we are running on the seed" is a fact
someone can see rather than a thing to deduce.

READ-ONLY against A.I.R., like every other call this repo makes to it.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Optional

from matcher.air_client import AirScorerError, config as _air_config
from web.handles import (
    TIER_ALT, TIER_FOUNDER_MAIN, TIER_INTERNATIONAL, TIER_ORDER, TIER_OTHER,
    TIER_VIDEO_EXPERIENCE, norm_brand,
)

# A.I.R.'s hierarchy is Portfolio -> Brand -> Handle, and Pulse adopts it whole
# (operator, 2026-09-24). DEFAULT_PORTFOLIOS is only what the dashboard SELECTS on
# first load; the replica and this module carry every portfolio A.I.R. has, so
# selecting another is a filter change and never a re-ingest.
PORTFOLIO = "FounderHQ"                    # legacy single-portfolio callers
DEFAULT_PORTFOLIOS: tuple[str, ...] = ("FounderHQ",)
PORTFOLIOS_PATH = "/api/internal/portfolios"
BRANDS_PATH = "/api/internal/brands"
HANDLES_PATH = "/api/internal/handles"
TIMEOUT_SECS = 30
TTL_SECS = int(os.environ.get("AIR_TAXONOMY_TTL_S") or 3600)

# Which TIER SLOT each A.I.R. brand fills. Keyed on A.I.R.'s brand SLUG, which is
# the most stable thing it publishes: `name` carries decoration that has already
# changed once ("FounderHQ™"), and `id` is explicitly called out by A.I.R. as
# unsafe for downstream bridging. A brand A.I.R. has that is not named here is
# NOT dropped — it is reported as drift and tiered `alt`, so a new brand shows up
# as a number somebody has to explain rather than as data that vanished.
SLUG_TIERS: dict[str, str] = {
    "founderhq": TIER_FOUNDER_MAIN,
    "fv-video-experience": TIER_VIDEO_EXPERIENCE,
    "fv-international": TIER_INTERNATIONAL,
    "fv-unofficial": TIER_ALT,
}

# BOOTSTRAP ONLY — what a container that has never reached A.I.R. answers with.
# Not a definition: the first successful fetch replaces it and the cache file
# keeps it replaced across restarts. Kept deliberately small for that reason.
_SEED = [
    {"name": "FounderHQ™", "slug": "founderhq", "tier": TIER_FOUNDER_MAIN, "portfolio": "FounderHQ"},
    {"name": "FV Video Experience", "slug": "fv-video-experience",
     "tier": TIER_VIDEO_EXPERIENCE, "portfolio": "FounderHQ"},
    {"name": "FV International", "slug": "fv-international",
     "tier": TIER_INTERNATIONAL, "portfolio": "FounderHQ"},
    {"name": "FV Unofficial", "slug": "fv-unofficial", "tier": TIER_ALT, "portfolio": "FounderHQ"},
]

_lock = threading.Lock()
_mem: dict = {"fetched_at": 0.0, "brands": None, "source": None, "drift": []}


def cache_path() -> Path:
    """Last-good on the Railway volume, so a cold start during an A.I.R. outage
    still renders A.I.R.'s answer rather than falling back to the seed."""
    override = os.environ.get("AIR_TAXONOMY_CACHE_PATH")
    if override:
        return Path(override).expanduser()
    base = Path("/data") if Path("/data").is_dir() else Path(__file__).resolve().parent.parent / "var"
    return base / "air_taxonomy.json"


def _get(path: str, params: Optional[dict] = None) -> dict:
    """GET a token-gated A.I.R. endpoint. Same auth the matcher client uses."""
    import requests  # noqa: PLC0415 — keep this module importable without the dep

    cfg = _air_config()
    base = (os.environ.get("AIR_BASE_URL") or "https://air.agency.app").rstrip("/")
    headers = {
        "Accept": "application/json",
        "User-Agent": "pulse-taxonomy/1.0 (read-only)",
        "X-Internal-Token": cfg["token"],
        "CF-Access-Client-Id": cfg["cf_id"],
        "CF-Access-Client-Secret": cfg["cf_secret"],
    }
    try:
        resp = requests.get(base + path, params=params or {}, headers=headers,
                            timeout=TIMEOUT_SECS)
    except Exception as exc:  # noqa: BLE001 — every transport failure is one event here
        raise AirScorerError(f"A.I.R. unreachable for {path}: {type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise AirScorerError(f"A.I.R. answered {resp.status_code} for {path}: {resp.text[:200]}")
    try:
        return resp.json()
    except ValueError as exc:
        raise AirScorerError(f"A.I.R. answered non-JSON for {path}") from exc


def fetch_brands() -> tuple[list[dict], list[str]]:
    """EVERY brand A.I.R. has, in every portfolio, each carrying its portfolio.

    Not scoped to FounderHQ. A.I.R. is the ground truth for the whole hierarchy and
    Pulse reflects it; which portfolios a given VIEW shows is a filter applied
    downstream, not a question asked of A.I.R. That separation is what makes
    "also show me Willow Market" a checkbox instead of a backfill.

    `tier` is a FOUNDERHQ-ONLY legacy field: the dashboard's four historic columns
    are that portfolio's four brands. Brands in other portfolios get tier None —
    they are not "alt", they are simply not on that axis, and forcing them onto
    it is the exact mistake ("Willow Market mixed into FounderHQ") this replaces.

    Returns (brands, drift). Raises AirScorerError if A.I.R. cannot be reached —
    the caller decides whether to fall back, never this function.
    """
    body = _get(BRANDS_PATH)
    rows = body.get("brands")
    if not isinstance(rows, list) or not rows:
        raise AirScorerError("A.I.R. returned no brands")
    out, drift = [], []
    for r in rows:
        slug = (r.get("slug") or "").strip().lower()
        portfolio = (r.get("portfolio_name") or "").strip()
        # Outside the FounderHQ portfolio the four-tier axis does not apply, and the
        # brand must still be IN the map — a brand missing from it falls through
        # to the name heuristic, which is exactly how ValleyPals ended up in
        # FounderHQ's `alt` column.
        tier = SLUG_TIERS.get(slug) if portfolio == PORTFOLIO else TIER_OTHER
        if portfolio == PORTFOLIO and tier is None:
            tier = TIER_ALT
            drift.append(
                f"A.I.R. brand {r.get('name')!r} (slug {slug!r}, id {r.get('id')}) is in the "
                f"{PORTFOLIO} portfolio but has no tier slot in SLUG_TIERS — counted under '{TIER_ALT}'")
        out.append({"id": r.get("id"), "name": r.get("name"), "slug": slug, "tier": tier,
                    "portfolio": portfolio,
                    "portfolio_slug": (r.get("portfolio_slug") or "").strip().lower(),
                    "handle_count": r.get("handle_count"),
                    "restriction": r.get("publishing_restriction") or "standard"})
    for tier in TIER_ORDER:
        if not any(b["tier"] == tier for b in out):
            drift.append(f"no A.I.R. {PORTFOLIO} brand fills the {tier!r} tier — that column will read zero")
    return out, drift


_refreshing = False


def _refresh_async() -> None:
    """Refresh the cache OFF the request path, one refresher at a time.

    SINGLE-FLIGHT matters more than it looks: without the guard, every request
    arriving during a slow A.I.R. fetch would start its own, so one slow upstream
    becomes a thread stampede against it.
    """
    global _refreshing
    with _lock:
        if _refreshing:
            return
        _refreshing = True

    def _work():
        global _refreshing
        try:
            rows, drift = fetch_brands()
            with _lock:
                _mem.update(brands=rows, fetched_at=time.time(), source="air", drift=drift)
            _write_cache(rows, time.time(), drift)
        except Exception:  # noqa: BLE001 — a failed refresh keeps the stale value
            pass
        finally:
            with _lock:
                _refreshing = False

    threading.Thread(target=_work, name="air-taxonomy-refresh", daemon=True).start()


def brands(force: bool = False) -> dict:
    """The brand list, cached. Never raises: a caller rendering a dashboard must
    get an answer plus an honest account of where it came from.

    Returns {brands, source, fetched_at, age_s, drift, error} where `source` is
    'air' (just fetched), 'cache' (in-process, still inside the TTL), 'file'
    (last-good from the volume) or 'seed' (never reached A.I.R.).
    """
    now = time.time()
    with _lock:
        fresh = (_mem["brands"] is not None and not force
                 and (now - _mem["fetched_at"]) < TTL_SECS)
        if fresh:
            return {"brands": _mem["brands"], "source": "cache", "drift": _mem["drift"],
                    "fetched_at": _mem["fetched_at"], "age_s": round(now - _mem["fetched_at"]),
                    "error": None}
        stale = _mem["brands"] if not force else None
    # STALE-WHILE-REVALIDATE. A user request must never block on an upstream
    # fetch. Measured 2026-10-01: p50 was 300ms and p95/p99 reached 14-30s,
    # because TTL expiry made the NEXT request pay a 30s-timeout A.I.R. call --
    # and with several gunicorn workers each holding its own _mem, every worker
    # stalled a user independently. Serving the stale list and refreshing behind
    # the request keeps the brand picker correct within a TTL while removing the
    # cliff entirely. Only a COLD cache (nothing to serve) still blocks.
    if stale is not None:
        _refresh_async()
        return {"brands": stale, "source": "stale", "drift": _mem["drift"],
                "fetched_at": _mem["fetched_at"],
                "age_s": round(now - _mem["fetched_at"]), "error": None}
    error = None
    try:
        rows, drift = fetch_brands()
        with _lock:
            _mem.update(brands=rows, fetched_at=now, source="air", drift=drift)
        _write_cache(rows, now, drift)
        return {"brands": rows, "source": "air", "drift": drift, "fetched_at": now,
                "age_s": 0, "error": None}
    except Exception as exc:  # noqa: BLE001 — fall back, but say so
        error = f"{type(exc).__name__}: {exc}"
    cached = _read_cache()
    if cached:
        rows = cached["brands"]
        with _lock:
            # Hold it in memory but leave `fetched_at` at the FILE's timestamp, so
            # age_s keeps telling the truth and the next call retries A.I.R.
            _mem.update(brands=rows, fetched_at=cached["fetched_at"], source="file",
                        drift=cached.get("drift") or [])
        return {"brands": rows, "source": "file", "drift": cached.get("drift") or [],
                "fetched_at": cached["fetched_at"],
                "age_s": round(now - cached["fetched_at"]), "error": error}
    return {"brands": list(_SEED), "source": "seed", "drift": [], "fetched_at": None,
            "age_s": None, "error": error}


def _write_cache(rows: list[dict], fetched_at: float, drift: list[str]) -> None:
    p = cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"fetched_at": fetched_at, "brands": rows, "drift": drift}))
        tmp.replace(p)   # atomic: a reader never sees a half-written file
    except OSError:
        pass             # the cache is an optimisation; losing it is not an error


def _read_cache() -> Optional[dict]:
    try:
        d = json.loads(cache_path().read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d.get("brands"), list) and d["brands"] else None


def portfolios(force: bool = False) -> list[dict]:
    """A.I.R.'s portfolios, each with its brands, in A.I.R.'s own order.

    This IS the hierarchy the dashboard renders and filters by. Derived from the
    brand answer rather than fetched separately, so the two can never disagree
    about which brand belongs to which portfolio.
    """
    ans = brands(force=force)
    out: dict = {}
    for b in ans["brands"]:
        name = b.get("portfolio") or "Unattributed"
        pf = out.setdefault(name, {"name": name, "slug": b.get("portfolio_slug") or "",
                                   "brands": []})
        pf["brands"].append({"name": b.get("name"), "slug": b.get("slug"),
                             "tier": b.get("tier"), "handle_count": b.get("handle_count")})
    # A.I.R.'s own ordering is by portfolio name then brand name; the DEFAULT
    # portfolio leads, because it is what the dashboard opens on.
    ordered = sorted(out.values(), key=lambda p: (p["name"] not in DEFAULT_PORTFOLIOS, p["name"]))
    return ordered


def brand_portfolio_map(force: bool = False) -> dict:
    """{normalised brand name -> portfolio name}. How a post row's `brand` column
    resolves to a portfolio when the row predates the portfolio-aware replica."""
    ans = brands(force=force)
    return {norm_brand(b["name"]): (b.get("portfolio") or "")
            for b in ans["brands"] if b.get("name")}


def tier_map(force: bool = False) -> dict:
    """{normalised brand name -> tier}, built from A.I.R.'s answer.

    Normalised because `posts.brand` stores A.I.R.'s brand NAME, and
    `web.handles.norm_brand` is the one function that says what two brand names
    being 'the same' means.
    """
    ans = brands(force=force)
    return {norm_brand(b["name"]): b["tier"] for b in ans["brands"]
            if b.get("name") and b.get("tier")}   # non-FounderHQ brands carry TIER_OTHER


def status() -> dict:
    """What answered, how old it is, and what drifted — for the diagnostic."""
    ans = brands()
    return {
        "portfolio": PORTFOLIO,
        "source": ans["source"],
        "age_s": ans["age_s"],
        "ttl_s": TTL_SECS,
        "error": ans["error"],
        "drift": ans["drift"],
        "cache_path": str(cache_path()),
        "portfolios": [
            {"name": p["name"], "slug": p["slug"],
             "brands": [{"name": b["name"], "tier": b["tier"], "handles": b["handle_count"]}
                        for b in p["brands"]]}
            for p in portfolios()
        ],
        "default_selected": list(DEFAULT_PORTFOLIOS),
        "brand_count": len(ans["brands"]),
        "tier_slots_filled": sorted({b["tier"] for b in ans["brands"] if b.get("tier")}),
    }


def refresh() -> dict:
    """Force a fetch. Called by the daily sync so the cache is warm and the
    volume's last-good is current before anyone opens the dashboard."""
    ans = brands(force=True)
    return {"source": ans["source"], "count": len(ans["brands"]),
            "drift": ans["drift"], "error": ans["error"]}
