"""Resolve opaque Facebook Live Links so an ALREADY-HUMAN-VERIFIED link can be read.

THE CASE THIS EXISTS FOR
------------------------
Measured on production 2026-08-21: of the 512 `complete` tickets sitting in
`needs_link`, 62 are `present_unresolved` — the editor DID find the post and DID
paste the URL into ClickUp, and Pulse cannot read it. Twenty-eight of those are
Facebook, and every one is an opaque URL form:

    https://www.facebook.com/share/p/15EmU0CRDl/
    https://m.facebook.com/story.php?story_fbid=pfbid0FakeFakeFake052...
    https://fb.watch/GO5Tqt_Q3w/

`web/post_key.py` abstains on all three, and that abstention is CORRECT — none of
those strings contains the real post id, and a guess would manufacture a false
credit against a real editor. The fix is not to loosen the key. It is to resolve
the URL to its canonical form and key THAT.

This is the cheapest work in the whole backlog: no matcher, no confidence
threshold, no human verification. A human already chose the link. We are only
failing to read it.

WHAT IT DOES, AND WHAT IT REFUSES TO DO
---------------------------------------
Follows the redirect (`/share/…`, `fb.watch/…` are genuine 30x redirects) and
keys the FINAL url. If the final url keys, the key is written and the canonical
url is recorded alongside it. If it does not key, NOTHING is written and the
reason is counted. There is no fallback that guesses.

pfbid IS NOT PROMISED. `story.php?story_fbid=pfbid…` carries an opaque encoded
id; a redirect may or may not expose a numeric `story_fbid`. Those rows are
attempted like any other and simply land in `unresolved` when the final url still
abstains — they are not special-cased into a guess. Anything better needs a Graph
lookup with page context, and that is a separate piece of work with its own
verification, not a quiet addition here.

WRITES: our own SQLite only, and only two fields on the ticket's own `posts` row
— `permalink_canonical` and `post_key`. THE CLICKUP FIELD IS NEVER TOUCHED. The
editor's link stays exactly as they typed it; `permalink` keeps the original for
provenance, so the resolution is always auditable and reversible.

Because a set `permalink_canonical` is the ONLY way a key can arrive on one of
these rows, provenance is implicit: canonical set means the key came from here,
not from the URL the editor pasted.

POLITE BY CONSTRUCTION: one request at a time with a delay, a per-run cap, and a
short timeout. This talks to facebook.com on behalf of a real account; hammering
it is both rude and the fastest way to get the traffic blocked.

OFF BY DEFAULT: FB_RESOLVE_ENABLED must be truthy to write. Counting is never
gated — a dry run reports exactly what it would do, because looking before
deciding is the point.

Usage:
  python -m ingest.fb_link_resolve --dry-run
  python -m ingest.fb_link_resolve --limit 50
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from typing import Optional
from urllib.parse import urlparse

from db import db
from web.post_key import post_key

# The opaque forms post_key abstains on. Matched on the permalink we hold.
_OPAQUE = re.compile(
    r"(fb\.watch/)|(facebook\.com/share/)|(story_fbid=pfbid)|(/permalink/pfbid)",
    re.I,
)

# A resolved url that lands on any of these is a wall, not a post. Treating a
# login redirect as "the canonical url" is how you key every unresolved row to
# the same garbage.
_WALLS = ("/login", "/checkpoint", "/recover", "consent", "/privacy_mutation")

DEFAULT_LIMIT = 100
REQUEST_DELAY_S = 1.5
REQUEST_TIMEOUT_S = 15


def enabled() -> bool:
    return (os.environ.get("FB_RESOLVE_ENABLED") or "").strip().lower() in (
        "1", "true", "yes", "on")


def is_opaque(url: Optional[str]) -> bool:
    """True for a Facebook permalink whose id is not in the string."""
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    if not (host.endswith("facebook.com") or host.endswith("fb.watch")
            or host == "fb.watch"):
        return False
    return bool(_OPAQUE.search(url))


def is_wall(url: Optional[str]) -> bool:
    low = (url or "").lower()
    return any(w in low for w in _WALLS)


def _follow(url: str, timeout: int = REQUEST_TIMEOUT_S) -> Optional[str]:
    """The final url after redirects, or None on any transport failure.

    Import-local so the module (and its dry run) works without `requests`
    reachable, and so tests can stub this one function rather than the network.
    """
    import requests  # noqa: PLC0415

    try:
        resp = requests.get(url, allow_redirects=True, timeout=timeout,
                            headers={"User-Agent": "Mozilla/5.0 (compatible; Pulse/1.0)"})
        return str(resp.url) if resp is not None else None
    except Exception:  # noqa: BLE001 — one dead link must not stop the sweep
        return None


def pending(conn, limit: int = DEFAULT_LIMIT) -> list:
    """Ticket link-rows whose permalink is opaque and therefore unkeyed.

    Scoped to `source='clickup'` — these are Live Links a human entered. A Sprout
    or A.I.R. row is never resolved here; those come from an API that already
    told us the id.
    """
    rows = conn.execute(
        "SELECT post_id, content_id, permalink FROM posts "
        " WHERE source = 'clickup' AND post_key IS NULL AND permalink IS NOT NULL "
        " AND permalink_canonical IS NULL "
        " ORDER BY post_id"
    ).fetchall()
    return [r for r in rows if is_opaque(r["permalink"])][:limit]


def run(limit: int = DEFAULT_LIMIT, dry_run: bool = False) -> dict:
    """Resolve opaque Facebook Live Links. Returns a stats dict."""
    stats: dict = {"dry_run": dry_run, "enabled": enabled(), "considered": 0,
                   "resolved": 0, "unresolved": 0, "walled": 0, "unreachable": 0,
                   "by_reason": {}, "samples": [], "skipped": None}
    if not dry_run and not enabled():
        stats["skipped"] = "FB_RESOLVE_ENABLED is not set"
        print("[fb_resolve] FB_RESOLVE_ENABLED is not set — skipping (nothing written).",
              file=sys.stderr)
        return stats

    conn = db.get_connection()
    try:
        todo = pending(conn, limit)
        stats["considered"] = len(todo)
        print(f"[fb_resolve] opaque ticket links to resolve: {len(todo)}", file=sys.stderr)

        for i, r in enumerate(todo):
            if i:
                time.sleep(REQUEST_DELAY_S)  # polite: this is someone else's server
            final = _follow(r["permalink"])
            if not final:
                stats["unreachable"] += 1
                stats["by_reason"]["unreachable"] = stats["by_reason"].get("unreachable", 0) + 1
                continue
            if is_wall(final):
                # A login/consent redirect is NOT the post. Keying it would give
                # every walled row the same key.
                stats["walled"] += 1
                stats["by_reason"]["login_wall"] = stats["by_reason"].get("login_wall", 0) + 1
                continue
            key = post_key(final)
            if not key:
                stats["unresolved"] += 1
                stats["by_reason"]["still_opaque"] = stats["by_reason"].get("still_opaque", 0) + 1
                if len(stats["samples"]) < 5:
                    stats["samples"].append({"from": r["permalink"][:90],
                                             "to": final[:90], "keyed": False})
                continue
            stats["resolved"] += 1
            if len(stats["samples"]) < 5:
                stats["samples"].append({"from": r["permalink"][:90],
                                         "to": final[:90], "keyed": True, "key": key})
            if dry_run:
                continue
            # The editor's own `permalink` is left EXACTLY as typed.
            conn.execute(
                "UPDATE posts SET permalink_canonical = ?, post_key = ? WHERE post_id = ?",
                (final, key, r["post_id"]),
            )
        if not dry_run:
            conn.commit()
    finally:
        conn.close()

    verb = "would resolve" if dry_run else "resolved"
    print("=" * 60, file=sys.stderr)
    print(f"[fb_resolve] considered   : {stats['considered']}", file=sys.stderr)
    print(f"[fb_resolve] {verb:<12}: {stats['resolved']}", file=sys.stderr)
    print(f"[fb_resolve] still opaque : {stats['unresolved']}", file=sys.stderr)
    print(f"[fb_resolve] login wall   : {stats['walled']}", file=sys.stderr)
    print(f"[fb_resolve] unreachable  : {stats['unreachable']}", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    ap.add_argument("--dry-run", action="store_true", help="resolve + report, write nothing")
    args = ap.parse_args()
    run(limit=args.limit, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
