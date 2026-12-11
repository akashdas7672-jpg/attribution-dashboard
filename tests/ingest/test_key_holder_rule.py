"""ONE key-holder rule, enforced by BOTH writers that can break it.

Run: ./.venv/bin/python tests/ingest/test_key_holder_rule.py

`uq_posts_post_key_metric_src` allows ONE metric-bearing row (source sprout|air)
per post_key. Two separate pieces of code can violate it, and on 2026-09-25 they
disagreed in a way that produced a self-inflicted loop:

  * ingest/sprout._upsert_post defers to the existing holder by writing its row
    WITHOUT a key...
  * ...and db._backfill_post_key, which runs inside EVERY init_db(), re-derived a
    key for every keyless row with a permalink — handing it straight back.

Live symptom: `sprout` succeeded and then `sprout_profiles` and `graph_weekly`
both died on `UNIQUE constraint failed: posts.post_key`, because those two call
init_db() and the backfill runs inside it. The sync had a failure that moved
from source to source depending on which one happened to boot next.

So the rule is pinned here, on both sides, in the same file — so the next change
to either one has to look at the other.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="keyholder_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "t.db")

from db import db  # noqa: E402

PERMA = "https://www.instagram.com/p/ABC123/"
FAILS: list[str] = []


def check(name: str, got, want) -> None:
    if got != want:
        FAILS.append(f"{name}: got {got!r}, want {want!r}")


def fresh():
    for sfx in ("", "-wal", "-shm"):
        p = Path(str(Path(os.environ["ATTRIBUTION_DB_PATH"])) + sfx)
        if p.exists():
            p.unlink()
    db.init_db()


def add(conn, post_id, source, permalink, post_key):
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, post_format, source, "
        "permalink, post_key) VALUES(?, NULL, 'instagram', 'founderhq', 'INSTAGRAM_REEL', ?, ?, ?)",
        (post_id, source, permalink, post_key))


def test_backfill_leaves_a_deferred_row_alone():
    """The regression. An A.I.R. row holds the key; a Sprout row for the SAME
    post sits keyless by design. init_db() must not re-key it."""
    fresh()
    c = db.get_connection()
    add(c, "instagram:air:9", "air", PERMA, "ig:ABC123")     # the holder
    add(c, "instagram:sprout:9", "sprout", PERMA, None)      # deferred, keyless
    c.commit(); c.close()

    db.init_db()      # runs _backfill_post_key

    c = db.get_connection()
    rows = {r["post_id"]: r["post_key"] for r in c.execute("SELECT post_id, post_key FROM posts")}
    c.close()
    check("holder keeps its key", rows["instagram:air:9"], "ig:ABC123")
    check("deferred row stays keyless", rows["instagram:sprout:9"], None)
    print("  ok: the backfill respects an existing key holder — no re-key, no collision")


def test_backfill_still_keys_an_unheld_permalink():
    """The rule must not become 'never backfill'. A keyless row whose key nobody
    holds is exactly what the backfill exists for."""
    fresh()
    c = db.get_connection()
    add(c, "instagram:sprout:7", "sprout", "https://www.instagram.com/p/LONE1/", None)
    c.commit(); c.close()

    db.init_db()

    c = db.get_connection()
    got = c.execute("SELECT post_key FROM posts WHERE post_id='instagram:sprout:7'").fetchone()[0]
    c.close()
    check("unheld permalink is keyed", got, "ig:LONE1")
    print("  ok: a keyless row whose key nobody holds is still backfilled")


def test_a_clickup_link_row_is_not_a_holder():
    """Uniqueness is scoped to METRIC-BEARING sources. A ClickUp row sharing the
    key is the editor-coverage join, not a conflict — it must not block a
    backfill."""
    fresh()
    c = db.get_connection()
    add(c, "clickup:1", "clickup", PERMA, "ig:ABC123")
    add(c, "instagram:sprout:9", "sprout", PERMA, None)
    c.commit(); c.close()

    db.init_db()

    c = db.get_connection()
    got = c.execute("SELECT post_key FROM posts WHERE post_id='instagram:sprout:9'").fetchone()[0]
    c.close()
    check("clickup does not block the backfill", got, "ig:ABC123")
    print("  ok: a ClickUp link row shares the key on purpose and blocks nothing")


def test_init_db_is_repeatable_under_the_deferral():
    """The actual failure was a sync where one source succeeded and the NEXT one
    died in init_db(). Booting repeatedly must be a no-op."""
    fresh()
    c = db.get_connection()
    add(c, "instagram:air:9", "air", PERMA, "ig:ABC123")
    add(c, "instagram:sprout:9", "sprout", PERMA, None)
    c.commit(); c.close()
    for i in range(3):
        try:
            db.init_db()
        except Exception as exc:  # noqa: BLE001
            FAILS.append(f"init_db raised on boot {i + 1}: {type(exc).__name__}: {exc}")
            break
    print("  ok: init_db is repeatable with a deferred row present")


if __name__ == "__main__":
    for fn in (test_backfill_leaves_a_deferred_row_alone,
               test_backfill_still_keys_an_unheld_permalink,
               test_a_clickup_link_row_is_not_a_holder,
               test_init_db_is_repeatable_under_the_deferral):
        fn()
    if FAILS:
        print("\nFAIL\n  " + "\n  ".join(FAILS))
        sys.exit(1)
    print("\nPASS")
