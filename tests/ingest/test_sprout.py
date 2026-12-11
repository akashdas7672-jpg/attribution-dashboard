"""Synthetic-fixture verification for ingest/sprout.py.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_sprout.py

Uses a temp DB via ATTRIBUTION_DB_PATH (real attribution.db untouched) and a fake
SproutClient that serves canned analytics pages by exercising the REAL _post ->
analytics_page (metric pruning) -> iter_profile_posts (pagination) path. Covers:
  1. mapping: network->platform (fb_instagram_account->instagram, twitter->x),
     post_format stored, guid->native id, perma_link, metric column mapping,
     engagement_rate derivation, tolerance of missing metric fields
  2. cursor-less pagination across 2 pages
  3. metric auto-pruning (unauthorized metric dropped, request retried)
  4. append-only post_metrics snapshots + PK idempotency
  5. dry-run writes nothing
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="sprout_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test_attribution.db")
os.environ.setdefault("SPROUT_API_TOKEN", "test-token")
os.environ.setdefault("SPROUT_CUSTOMER_ID", "2829409")

from db import db  # noqa: E402
from ingest import sprout  # noqa: E402


# --------------------------------------------------------------------------- #
# Fixtures + fake client
# --------------------------------------------------------------------------- #
def fb_reel(i: int) -> dict:
    return {
        "guid": f"p:133191284_12211214{i:04d}",
        "perma_link": f"https://www.facebook.com/reel/33788173{i:04d}/",
        "text": "#founderhq #motivation",
        "post_type": "FACEBOOK_REEL",
        "network": "FACEBOOK",
        "content_category": "VIDEO",
        "created_time": "2026-06-02T15:03:19Z",
        "metrics": {
            "lifetime.impressions": 364, "lifetime.impressions_unique": 340,
            "lifetime.video_views": 189, "lifetime.engagements": 9,
            "lifetime.likes": 4, "lifetime.comments_count": 3,
            "lifetime.shares_count": 0, "lifetime.reactions": 4,
        },
    }


def ig_post(i: int) -> dict:
    return {
        "guid": f"ig:1784{i:06d}",
        "perma_link": f"https://www.instagram.com/p/ABC{i}/",
        "text": "carousel test",
        "post_type": "carousel",
        "network": "INSTAGRAM",
        # ALBUM is real: it is what Sprout serves for IG/Threads multi-image posts.
        # It is NOT in the LinkedIn 5-value vocabulary — the column must take it anyway.
        "content_category": "ALBUM",
        "created_time": "2026-06-01T10:00:00Z",
        "metrics": {"lifetime.impressions": 1000, "lifetime.likes": 50},  # sparse
    }


def tweet(i: int) -> dict:
    return {
        "guid": f"tweet:188{i:07d}",
        "perma_link": f"https://x.com/u/status/188{i:07d}",
        "post_type": "TWEET",
        "network": "TWITTER",
        "content_category": "TEXT",
        "created_time": "2026-05-30T08:00:00Z",
        "metrics": {"lifetime.impressions": 500, "lifetime.engagements": 25},
    }


class FakeResponse:
    def __init__(self, status: int, payload: dict):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers: dict = {}

    def json(self):
        return self._payload


class FakeSproutClient(sprout.SproutClient):
    """Serves canned pages; rejects `unauthorized` metrics once to exercise the
    prune-and-retry path. Records each posted metric list for assertions.

    `reject_fields` mimics Sprout's real invalid-field rejection: HTTP 400 with the
    body {"error": "Requested invalid fields"} — which names NOTHING, exactly as the
    live API does (verified 2026-07-27). Records served to a client that rejected a
    field have that key stripped, as the real API would."""

    def __init__(self, pages: list[list[dict]], unauthorized: set[str] | None = None,
                 reject_fields: set[str] | None = None):
        self._customer_id = "2829409"
        self._pages = pages
        self._unauthorized = unauthorized or set()
        self._reject_fields = reject_fields or set()
        self.metric_requests: list[list[str]] = []
        self.field_requests: list[list[str]] = []

    def _post(self, path, body):  # noqa: D401 - test override
        metrics = body["metrics"]
        fields = body["fields"]
        page = body["page"]
        self.metric_requests.append(list(metrics))
        self.field_requests.append(list(fields))
        if self._reject_fields & set(fields):
            # Anonymous, exactly like the live API — the caller cannot learn which field.
            return FakeResponse(400, {"error": "Requested invalid fields"})
        bad = self._unauthorized & set(metrics)
        if bad:
            return FakeResponse(403, {"error": f"Unauthorized metrics in request: [{', '.join(sorted(bad))}]"})
        records = self._pages[page - 1] if 0 <= page - 1 < len(self._pages) else []
        served = [{k: v for k, v in r.items() if k in set(fields) | {"metrics"}} for r in records]
        return FakeResponse(200, {"data": served, "paging": {"total_pages": len(self._pages)}})


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def reset_db():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    if path.exists():
        path.unlink()
    db.init_db()


def fetch_one(query, params=()):
    conn = db.get_connection()
    try:
        row = conn.execute(query, params).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def count(query, params=()):
    conn = db.get_connection()
    try:
        return conn.execute(query, params).fetchone()[0]
    finally:
        conn.close()


PROFILE_IG = {"id": "7540725", "network": "fb_instagram_account", "name": "Alt IG", "link": ""}
PROFILE_FB = {"id": "7539099", "network": "facebook", "name": "Motivating Pod Clips", "link": ""}
PROFILE_TW = {"id": "7540948", "network": "twitter", "name": "Alt X", "link": ""}


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
def test_mapping_and_metrics():
    reset_db()
    client = FakeSproutClient([[fb_reel(1)]])
    sprout.run(client=client, profiles=[PROFILE_FB], dry_run=False)

    p = fetch_one("SELECT * FROM posts WHERE permalink LIKE ?", ("%facebook.com/reel%",))
    assert p is not None, "fb post not written"
    assert p["platform"] == "facebook"
    assert p["post_format"] == "FACEBOOK_REEL"
    assert p["handle"] == "Motivating Pod Clips"
    assert p["handle_type"] == "alt"
    assert p["native_post_id"] == "133191284_122112140001"
    assert p["source"] == "sprout"
    assert p["published_at"] == "2026-06-02T15:03:19Z"

    m = fetch_one("SELECT * FROM post_metrics WHERE post_id = ?", (p["post_id"],))
    assert m is not None, "metrics not written"
    assert m["source_system"] == "sprout"
    assert m["impressions"] == 364
    assert m["views"] == 189          # lifetime.video_views -> views
    assert m["reach"] == 340          # lifetime.impressions_unique -> reach
    assert m["likes"] == 4 and m["comments"] == 3 and m["shares"] == 0
    assert m["engagements"] == 9
    assert abs(m["engagement_rate"] - (9 / 364)) < 1e-6
    # content row is standalone, pipeline alt, origin sprout
    c = fetch_one("SELECT * FROM content WHERE content_id = ?", (p["content_id"],))
    assert c is not None and c["origin"] == "sprout" and c["pipeline"] == "alt"
    print("  ok: fb mapping, metric columns, engagement_rate, standalone content")


def test_network_platform_mapping():
    reset_db()
    sprout.run(client=FakeSproutClient([[ig_post(1)]]), profiles=[PROFILE_IG], dry_run=False)
    sprout.run(client=FakeSproutClient([[tweet(1)]]), profiles=[PROFILE_TW], dry_run=False)
    ig = fetch_one("SELECT platform, post_format FROM posts WHERE permalink LIKE ?", ("%instagram%",))
    tw = fetch_one("SELECT platform FROM posts WHERE permalink LIKE ?", ("%x.com%",))
    assert ig and ig["platform"] == "instagram", f"fb_instagram_account should map to instagram: {ig}"
    assert ig["post_format"] == "carousel"
    assert tw and tw["platform"] == "x", f"twitter should map to x: {tw}"
    # sparse metrics tolerated: ig has only impressions+likes
    igm = fetch_one("SELECT * FROM post_metrics LIMIT 1")
    assert igm is not None
    print("  ok: fb_instagram_account->instagram, twitter->x, sparse metrics tolerated")


def test_pagination_two_pages():
    reset_db()
    client = FakeSproutClient([[fb_reel(1), fb_reel(2)], [fb_reel(3)]])
    sprout.run(client=client, profiles=[PROFILE_FB], dry_run=False)
    assert count("SELECT COUNT(*) FROM posts") == 3, "all 3 posts across 2 pages should be written"
    # pages 1 and 2 were both requested
    assert len(client.metric_requests) >= 2
    print("  ok: pagination across 2 pages wrote all records")


def test_metric_pruning():
    reset_db()
    # First request will 403 on an unauthorized metric; client retries pruned set.
    client = FakeSproutClient([[fb_reel(1)]], unauthorized={"lifetime.post_content_clicks"})
    sprout.run(client=client, profiles=[PROFILE_FB], dry_run=False)
    assert count("SELECT COUNT(*) FROM posts") == 1, "post should still be written after pruning"
    # first attempt included the unauthorized metric; a later attempt did not
    assert any("lifetime.post_content_clicks" in req for req in client.metric_requests)
    assert any("lifetime.post_content_clicks" not in req for req in client.metric_requests)
    print("  ok: unauthorized metric pruned, request retried, post written")


def test_append_only_snapshots_and_pk_idempotency():
    reset_db()
    plan = sprout.build_plan(fb_reel(1), PROFILE_FB, "2026-06-04T00:00:00+00:00")
    conn = db.get_connection()
    try:
        sprout.write_plan(conn, plan)
        sprout.write_plan(conn, plan)  # same captured_at -> PK no-op
        conn.commit()
        assert count("SELECT COUNT(*) FROM post_metrics WHERE post_id = ?", (plan["post_id"],)) == 1, \
            "same (post_id, captured_at, source_system) must not duplicate"
        # a later snapshot appends a second row (growth tracking)
        plan2 = sprout.build_plan(fb_reel(1), PROFILE_FB, "2026-06-05T00:00:00+00:00")
        sprout.write_plan(conn, plan2)
        conn.commit()
        assert count("SELECT COUNT(*) FROM post_metrics WHERE post_id = ?", (plan["post_id"],)) == 2, \
            "a new captured_at must append a snapshot"
        # only one posts row though (COALESCE upsert)
        assert count("SELECT COUNT(*) FROM posts WHERE post_id = ?", (plan["post_id"],)) == 1
    finally:
        conn.close()
    print("  ok: append-only snapshots, PK idempotency, single posts row")


def test_content_category_captured():
    """The whole point of the capture: Sprout's format class lands on posts, verbatim,
    for every platform — including values outside LinkedIn's 5 (ALBUM)."""
    reset_db()
    client = FakeSproutClient([[fb_reel(1), ig_post(1), tweet(1)]])
    sprout.run(client=client, profiles=[PROFILE_FB], dry_run=False)
    got = {
        r["post_id"]: r["content_category"]
        for r in db.get_connection().execute("SELECT post_id, content_category FROM posts")
    }
    assert len(got) == 3, f"expected 3 posts, got {len(got)}"
    assert sorted(got.values()) == ["ALBUM", "TEXT", "VIDEO"], \
        f"content_category must be stored as served, got {sorted(got.values())}"
    # It was actually REQUESTED — not accidentally present.
    assert all("content_category" in req for req in client.field_requests), \
        "content_category must be in the requested field list on every call"
    print("  ok: content_category captured verbatim (incl. ALBUM, outside LI's 5 values)")


def test_content_category_absent_is_null_not_crash():
    """A record with no content_category (pruned profile, or a network that stops
    serving it) must map to NULL, not blow up and not invent a value."""
    reset_db()
    rec = dict(fb_reel(1))
    rec.pop("content_category")
    plan = sprout.build_plan(rec, PROFILE_FB, "2026-06-04T00:00:00+00:00")
    assert plan["post"]["content_category"] is None, "missing field must map to None"
    conn = db.get_connection()
    try:
        sprout.write_plan(conn, plan)
        conn.commit()
    finally:
        conn.close()
    row = fetch_one("SELECT content_category FROM posts WHERE post_id = ?", (plan["post_id"],))
    assert row["content_category"] is None
    print("  ok: absent content_category -> NULL, no crash, no invented value")


def test_content_category_not_blanked_by_a_pull_without_it():
    """COALESCE precedence: once a value is stored, a later pull that does NOT carry
    the field (a pruned profile) must NOT wipe it. This is also what makes the
    backfill safely re-runnable."""
    reset_db()
    conn = db.get_connection()
    try:
        first = sprout.build_plan(fb_reel(1), PROFILE_FB, "2026-06-04T00:00:00+00:00")
        sprout.write_plan(conn, first)
        conn.commit()
        assert fetch_one("SELECT content_category FROM posts WHERE post_id = ?",
                         (first["post_id"],))["content_category"] == "VIDEO"
        stripped = dict(fb_reel(1))
        stripped.pop("content_category")
        second = sprout.build_plan(stripped, PROFILE_FB, "2026-06-05T00:00:00+00:00")
        sprout.write_plan(conn, second)
        conn.commit()
    finally:
        conn.close()
    row = fetch_one("SELECT content_category FROM posts WHERE post_id = ?", (first["post_id"],))
    assert row["content_category"] == "VIDEO", \
        f"a pull without the field must not blank a stored value, got {row['content_category']!r}"
    print("  ok: a later pull without the field does not blank a stored value")


def test_non_string_content_category_fails_closed():
    """Sprout schema drift must not abort the pull. build_plan raises no exception that
    run() can catch (AttributeError is not a SproutPageError), so a non-string value
    would take down every remaining profile — it must degrade to None instead."""
    reset_db()
    for bad in (123, {"x": 1}, ["VIDEO"], True):
        rec = dict(fb_reel(1))
        rec["content_category"] = bad
        plan = sprout.build_plan(rec, PROFILE_FB, "2026-06-04T00:00:00+00:00")
        assert plan["post"]["content_category"] is None, \
            f"non-string {type(bad).__name__} must fail closed to None, got {plan['post']['content_category']!r}"
    # A real string still works, and whitespace is still trimmed.
    rec = dict(fb_reel(1))
    rec["content_category"] = "  VIDEO  "
    assert sprout.build_plan(rec, PROFILE_FB, "2026-06-04T00:00:00+00:00")["post"]["content_category"] == "VIDEO"
    print("  ok: non-string content_category fails closed to None; strings still trimmed")


def test_field_prune_and_metric_prune_compose():
    """Both prunes on one profile: the field rejection resolves first, then the metric
    pruning proceeds on its own untouched budget. Neither starves the other."""
    reset_db()
    client = FakeSproutClient([[fb_reel(1)]],
                              unauthorized={"lifetime.post_content_clicks"},
                              reject_fields={"content_category"})
    sprout.run(client=client, profiles=[PROFILE_FB], dry_run=False)
    assert count("SELECT COUNT(*) FROM posts") == 1, "the post must survive BOTH prunes"
    assert count("SELECT COUNT(*) FROM posts WHERE content_category IS NULL") == 1
    assert any("lifetime.post_content_clicks" not in r for r in client.metric_requests), \
        "the metric must still have been pruned after the field prune"
    assert client.field_requests[-1] == sprout.ANALYTICS_FIELDS
    print("  ok: field prune and metric prune compose on one profile")


def test_optional_field_rejection_degrades_that_profile_only():
    """A network that rejects content_category must lose ONLY that column — not its
    entire pull. Before the optional/required split this 400 killed the profile."""
    reset_db()
    client = FakeSproutClient([[fb_reel(1), fb_reel(2)]], reject_fields={"content_category"})
    sprout.run(client=client, profiles=[PROFILE_FB], dry_run=False)
    assert count("SELECT COUNT(*) FROM posts") == 2, \
        "posts must still be written after the optional field is pruned"
    assert count("SELECT COUNT(*) FROM posts WHERE content_category IS NULL") == 2, \
        "the rejected column is NULL, everything else still ingests"
    assert count("SELECT COUNT(*) FROM post_metrics") == 2, "metrics still written"
    # Attempt 1 asked for it; the retry did not, and dropped ONLY the optional set.
    assert "content_category" in client.field_requests[0]
    assert "content_category" not in client.field_requests[1]
    assert client.field_requests[1] == sprout.ANALYTICS_FIELDS, \
        f"the prune must drop only the optional set, got {client.field_requests[1]}"
    print("  ok: rejected optional field degrades that profile only (column NULL, rows intact)")


def test_required_field_rejection_still_fails_loudly():
    """The prune must NEVER swallow a required field. A network rejecting `guid` (which
    builds post_id) must fail the profile — loudly and in bounded time, not silently
    write garbage and not spin."""
    reset_db()
    client = FakeSproutClient([[fb_reel(1)]], reject_fields={"guid"})
    sprout.run(client=client, profiles=[PROFILE_FB], dry_run=False)
    assert count("SELECT COUNT(*) FROM posts") == 0, "a required-field rejection must write nothing"
    # Bounded: one attempt with the optional set, one without, then it gives up.
    assert len(client.field_requests) == 2, \
        f"must not retry forever on a required-field rejection, got {len(client.field_requests)} attempts"
    print("  ok: required-field rejection fails loudly and terminates (2 attempts, 0 rows)")


def test_dry_run_writes_nothing():
    reset_db()
    client = FakeSproutClient([[fb_reel(1), ig_post(1)]])
    sprout.run(client=client, profiles=[PROFILE_FB], dry_run=True)
    assert count("SELECT COUNT(*) FROM posts") == 0
    assert count("SELECT COUNT(*) FROM post_metrics") == 0
    print("  ok: dry-run wrote nothing")


def main() -> int:
    tests = [
        test_mapping_and_metrics,
        test_network_platform_mapping,
        test_pagination_two_pages,
        test_metric_pruning,
        test_append_only_snapshots_and_pk_idempotency,
        test_content_category_captured,
        test_content_category_absent_is_null_not_crash,
        test_content_category_not_blanked_by_a_pull_without_it,
        test_non_string_content_category_fails_closed,
        test_field_prune_and_metric_prune_compose,
        test_optional_field_rejection_degrades_that_profile_only,
        test_required_field_rejection_still_fails_loudly,
        test_dry_run_writes_nothing,
    ]
    failed = 0
    for t in tests:
        print(f"\n{t.__name__}:")
        try:
            t()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
