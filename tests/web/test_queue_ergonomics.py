"""Moment Pairing queue ergonomics (2026-08-19 slice).

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_queue_ergonomics.py

What this pins, and why each one exists:
  1. CLUSTER ADJACENCY — a cluster's pairs are contiguous in the served
     order. Score order scattered 13 of 49 multi-pair clusters across a
     50-row page (measured on the live pending set), which is how one leg of
     a cross-product gets decided without sight of its siblings.
  2. TOTAL + STABLE ORDER — the cursor pager positions by index, so the
     order must not depend on input order or vary between requests.
  3. PAGES END ON A CLUSTER EDGE — a page that halves a cluster re-creates
     the split the ordering removes.
  4. SIBLING VERDICTS ARE SERVED — counts alone cannot stop an inconsistent
     verdict; the decided sibling's decision must travel with the row.
  5. NO RECLASSIFICATION — deciding one pair touches exactly that pair.
     These rows feed attribution (second_chances reads decision='confirmed').
  6. 'undecidable' IS LEGAL AND TERMINAL; 'unsure' STAYS LEGAL so the one
     historical row is never rewritten.
  7. THE UI CONTRACT (static pins): no autoplay parameters, a single-active
     store, the evidence guard on both mouse and keyboard paths.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="queue_ergo_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "t.db")

from web.moment_pairs import (  # noqa: E402
    DECISIONS, _components, _extend_to_cluster_edge, cluster_ordered,
)

JSX = (ROOT / "web" / "ui-next" / "screens-moment-pairs.jsx").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "ui-next" / "styles.css").read_text(encoding="utf-8")


def P(pair_id, a, b, score=1.0):
    return {"pair_id": pair_id, "post_a": a, "post_b": b, "score": score}


# A deliberately adversarial fixture: cluster X's pairs carry scores that
# interleave with cluster Y's under pure score ordering.
FIXTURE = [
    P(1, "x1", "x2", 1.00),
    P(2, "y1", "y2", 0.99),
    P(3, "x2", "x3", 0.98),   # same cluster as pair 1, weaker score
    P(4, "z1", "z2", 0.97),
    P(5, "y2", "y3", 0.96),   # same cluster as pair 2
]


def _runs(order, pairs):
    roots = _components(pairs)
    byid = {p["pair_id"]: p for p in pairs}
    seq = [roots[byid[pid]["post_a"]] for pid in order]
    runs, prev = [], object()
    for r in seq:
        if r != prev:
            runs.append(r)
            prev = r
    return seq, runs


def test_clusters_are_contiguous():
    order = cluster_ordered(FIXTURE)
    seq, runs = _runs(order, FIXTURE)
    assert len(runs) == len(set(seq)), (
        f"a cluster was split across the order: {order} -> runs {runs}"
    )
    # pair 3 must follow pair 1 despite pairs 2 and 4 scoring higher
    assert order.index(3) == order.index(1) + 1, order
    assert order.index(5) == order.index(2) + 1, order


def test_order_is_total_stable_and_score_led():
    order = cluster_ordered(FIXTURE)
    assert sorted(order) == [1, 2, 3, 4, 5], "order must be a permutation of the input"
    assert order[0] == 1, "the strongest pair still opens the queue"
    import random
    for seed in (1, 2, 3):
        shuffled = FIXTURE[:]
        random.Random(seed).shuffle(shuffled)
        assert cluster_ordered(shuffled) == order, (
            "order depends on input order — the positional cursor would skip rows"
        )


def test_null_scores_do_not_crash_the_order():
    pairs = [P(1, "a", "b", None), P(2, "b", "c", 0.5), P(3, "d", "e", None)]
    order = cluster_ordered(pairs)
    assert sorted(order) == [1, 2, 3]
    # a null score sorts BELOW 0.5, so pair 2 leads its cluster; what must hold
    # is contiguity, not which member leads
    assert abs(order.index(2) - order.index(1)) == 1, (
        f"cluster split by a null score: {order}")


def test_pages_end_on_a_cluster_edge():
    rows = [{"pair_id": 1, "cluster_key": "A"}, {"pair_id": 2, "cluster_key": "B"},
            {"pair_id": 3, "cluster_key": "B"}, {"pair_id": 4, "cluster_key": "B"},
            {"pair_id": 5, "cluster_key": "C"}]
    page = _extend_to_cluster_edge(rows, 2)
    assert [r["pair_id"] for r in page] == [1, 2, 3, 4], (
        "the page cut cluster B in half instead of running to its edge"
    )
    assert _extend_to_cluster_edge(rows, 99) == rows
    # an unresolvable row (no cluster_key) must terminate the page, not extend it
    odd = [{"pair_id": 1, "cluster_key": "A"}, {"pair_id": 2, "cluster_key": None},
           {"pair_id": 3, "cluster_key": None}]
    assert len(_extend_to_cluster_edge(odd, 1)) == 1


def _seeded_db():
    """A real DB with the app's schema + a decided/pending mix."""
    from db import db as dbmod
    dbmod.init_db()
    conn = dbmod.get_connection()
    conn.execute("DELETE FROM moment_pairs")
    rows = [
        (10, "p1", "p2", 1.0, "machine", "confirmed", "someone@x", "2026-08-01T00:00:00Z"),
        (11, "p1", "p3", 1.0, "machine", "rejected", "someone@x", "2026-08-01T00:00:00Z"),
        (12, "p2", "p3", 1.0, "machine", None, None, None),
        (13, "q1", "q2", 0.9, "machine", None, None, None),
        (14, "s1", "s2", 1.0, "machine", "unsure", "someone@x", "2026-08-02T00:00:00Z"),
    ]
    conn.executemany(
        "INSERT INTO moment_pairs (pair_id, post_a, post_b, score, provenance, decision,"
        " decided_by, decided_at, created_at) VALUES (?,?,?,?,?,?,?,?,'2026-07-01T00:00:00Z')",
        rows)
    conn.commit()
    return conn


def test_siblings_carry_the_decided_verdict():
    """Exercises the PRODUCT function, not a hand-written query beside it."""
    from web import moment_pairs as mp
    conn = _seeded_db()
    try:
        rows = [{"pair_id": 12, "_post_a": "p2", "_post_b": "p3", "score": 1.0},
                {"pair_id": 13, "_post_a": "q1", "_post_b": "q2", "score": 0.9}]
        mp._attach_cluster_context(conn, rows)
        row = rows[0]
        verdicts = {s_["pair_id"]: s_["decision"] for s_ in row["siblings"]}
        assert verdicts == {10: "confirmed", 11: "rejected"}, verdicts
        assert row["cluster"]["posts"] == 2 and row["cluster"]["decided_siblings"] == 2
        assert row["cluster_key"], "the pager groups on cluster_key"
        # a pair whose posts touch nothing else gets an explicit empty list
        assert rows[1]["siblings"] == [], rows[1]["siblings"]
    finally:
        conn.close()


def test_endpoint_decide_reclassifies_nothing_else():
    """Drives the REAL endpoint: deciding one pair must touch exactly that row."""
    client, ids = _e2e_client()
    from db import db as dbmod

    def snapshot():
        c = dbmod.get_connection()
        try:
            return {r["pair_id"]: (r["decision"], r["decided_by"], r["decided_at"])
                    for r in c.execute("SELECT pair_id, decision, decided_by,"
                                       " decided_at FROM moment_pairs")}
        finally:
            c.close()

    before = snapshot()
    r = client.post("/api/moment-pairs/decide",
                    json={"pair_id": ids["x_weak"], "decision": "confirmed"})
    assert r.status_code == 200, r.text
    after = snapshot()
    assert after[ids["x_weak"]][0] == "confirmed"
    for pid, was in before.items():
        if pid == ids["x_weak"]:
            continue
        assert after[pid] == was, (
            f"pair {pid} changed while deciding another pair — the 184 confirmed /"
            f" 42 rejected / 1 unsure rows must be untouchable from this path")


def test_endpoint_refuses_to_silently_overwrite_a_decided_pair():
    """The stale-view hazard: ~151 human-decided rows were rewritable with 200."""
    client, ids = _e2e_client()
    blind = client.post("/api/moment-pairs/decide",
                        json={"pair_id": ids["x_decided"], "decision": "confirmed"})
    assert blind.status_code == 409, (
        f"a decided pair was overwritten without acknowledging its verdict: {blind.text}")
    assert "already decided" in blind.json()["detail"]
    deliberate = client.post("/api/moment-pairs/decide",
                             json={"pair_id": ids["x_decided"], "decision": "confirmed",
                                   "expect": "rejected"})
    assert deliberate.status_code == 200, (
        f"a deliberate, acknowledged change must still be possible: {deliberate.text}")
    wrong = client.post("/api/moment-pairs/decide",
                        json={"pair_id": ids["x_decided"], "decision": "rejected",
                              "expect": "undecidable"})
    assert wrong.status_code == 409, "a WRONG expectation must not be honoured"


def test_stats_survives_every_decision_value():
    """The first 'undecidable' press 500'd the calibration strip (review F1),
    and the client swallows that error, so the strip silently froze."""
    client, ids = _e2e_client()
    for pid, verdict in ((ids["y_mid"], "undecidable"), (ids["x_weak"], "confirmed")):
        assert client.post("/api/moment-pairs/decide",
                           json={"pair_id": pid, "decision": verdict}).status_code == 200
        r = client.get("/api/moment-pairs/stats")
        assert r.status_code == 200, f"stats 500'd after a '{verdict}' decision: {r.text}"
        body = r.json()
        assert body["totals"].get("undecidable") is not None, (
            "the strip has no counter for undecidable — a pair would vanish from "
            "pending and appear nowhere")


def test_cursor_reset_is_announced():
    """A lost cursor pages from the top; it must say so rather than silently
    resending page 1 (standing rule 1: failures survive where we control them)."""
    client, ids = _e2e_client()
    assert client.post("/api/moment-pairs/decide",
                       json={"pair_id": ids["y_mid"], "decision": "rejected"}).status_code == 200
    body = client.get("/api/moment-pairs/queue",
                      params={"limit": 50, "after_id": ids["y_mid"]}).json()
    assert body["cursor_reset"] is True, "a lost cursor restarted page 1 in silence"
    fresh = client.get("/api/moment-pairs/queue", params={"limit": 50}).json()
    assert fresh["cursor_reset"] is False


def test_decision_allowlist():
    assert "undecidable" in DECISIONS, "the honest terminal state is not accepted"
    assert "unsure" in DECISIONS, (
        "'unsure' was removed from the allowlist — the one historical row would "
        "become unwritable/illegal; it is retired from the UI only"
    )
    assert "confirmed" in DECISIONS and "rejected" in DECISIONS


def test_ui_playback_contract():
    for banned in ("autoplay=1", "autoplay=true", "autoplay=0", "muted=1",
                   "mute=1", "autoPlay"):
        assert banned not in JSX, f"{banned!r} is back — players must load paused (#66)"
    assert "ACTIVE_PAIR" in JSX and "useActivePair" in JSX, (
        "the single-active store is gone — scrolling could leave players running"
    )
    assert re.search(r"if \(!active\) \{", JSX), (
        "players no longer gate on the active pair"
    )


def test_ui_guard_waits_for_the_embed_to_load():
    assert "const [framed, setFramed]" in JSX, "the iframe-load signal is gone"
    assert re.search(r"s\.embed_url \? \(active && framed\)", JSX), (
        "the evidence guard unlocks on SELECTION again — an embed side must "
        "wait for its iframe to fire load, or the guard is decoration"
    )
    assert "onLoad={onFramed}" in JSX, "the iframe no longer reports its load"


def test_ui_focus_advances_after_a_decision():
    assert re.search(r"const next = at >= 0 \?", JSX), (
        "focus is not advanced at decide time — a stale focusId made the next "
        "keypress jump to the top of the queue, onto an unexamined pair"
    )
    assert re.search(r"!visibleRows\.some\(\(r\) => r\.pair_id === focusId\)", JSX), (
        "a dangling focusId is no longer resolved"
    )
    assert "if (busy !== null) return;" in JSX, (
        "the keyboard path ignores `busy` — key auto-repeat fires N decides"
    )
    assert "setActivePair(null)" in JSX, (
        "ACTIVE_PAIR survives unmount — a re-entered screen would show an "
        "enabled verdict on a pair nobody selected"
    )


def test_ui_evidence_guard_covers_mouse_and_keyboard():
    assert JSX.count("|| !ready}") >= 3, (
        "a verdict button lost its evidence guard"
    )
    assert re.search(r"if \(!ready\[row\.pair_id\]\)", JSX), (
        "the KEYBOARD path lost the evidence guard — a shortcut must not become "
        "a way to decide a pair whose evidence never rendered"
    )
    assert "undecidable" in JSX and "Can't decide from records" in JSX
    assert "mpq-btn unsure" not in JSX, "the retired 'unsure' button is back in the UI"


def test_ui_cluster_strip_shows_verdicts():
    assert "ClusterStrip" in JSX and "mpq-sib" in JSX
    assert re.search(r"decided\.map\(", JSX), (
        "the cluster strip stopped rendering decided siblings' verdicts"
    )
    for cls in (".mpq-cluster", ".mpq-sib", ".mpq-guard", ".mpq-keys"):
        assert cls in CSS, f"{cls} has no styling — the strip would render unstyled"


# --------------------------------------------------------------------------- #
# End-to-end: the ENDPOINT serves cluster order + sibling verdicts, not just
# the pure helpers. Uses the house fixture shape from test_moment_pairs.py.
# --------------------------------------------------------------------------- #

def _e2e_client():
    import json as _json
    from fastapi.testclient import TestClient
    from db import db as dbmod
    from web.api import app

    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    dbmod.init_db()
    c = dbmod.get_connection()

    def add_post(post_id, caption):
        c.execute("INSERT INTO content(content_id, origin, title) VALUES(?, 'sprout', ?)",
                  ("sprout:" + post_id, caption))
        c.execute(
            "INSERT INTO posts(post_id, content_id, platform, handle, post_format, "
            "permalink, native_post_id, source, published_at) "
            "VALUES(?,?, 'tiktok', 'FounderHQ', 'TIKTOK_VIDEO', ?, ?, 'sprout', "
            "'2026-06-01T12:00:00Z')",
            (post_id, "sprout:" + post_id, f"https://www.tiktok.com/@founderhq/video/{post_id}",
             post_id))
        c.execute("INSERT INTO post_metrics(post_id, captured_at, source_system, views) "
                  "VALUES(?, '2026-07-28T00:00:00Z', 'sprout', 10)", (post_id,))

    def add_pair(a, b, score, decision=None):
        a, b = sorted((a, b))
        c.execute(
            "INSERT INTO moment_pairs (post_a, post_b, score, signals, provenance, "
            "decision, decided_by, decided_at, created_at) VALUES (?,?,?,?, 'machine', ?,?,?,?)",
            (a, b, score, _json.dumps(["caption_trigram"]), decision,
             "someone@x" if decision else None,
             "2026-08-01T00:00:00Z" if decision else None, "2026-07-28T00:00:00Z"))
        return c.execute("SELECT pair_id FROM moment_pairs WHERE post_a=? AND post_b=?",
                         (a, b)).fetchone()[0]

    for pid in ("x1", "x2", "x3", "y1", "y2"):
        add_post(pid, "shared family caption " + pid[0])
    ids = {
        "x_strong": add_pair("x1", "x2", 1.00),
        "y_mid": add_pair("y1", "y2", 0.99),
        "x_weak": add_pair("x2", "x3", 0.98),
        "x_decided": add_pair("x1", "x3", 1.00, decision="rejected"),
    }
    c.commit()
    c.close()
    return TestClient(app), ids


def test_endpoint_serves_cluster_order_and_sibling_verdicts():
    client, ids = _e2e_client()
    r = client.get("/api/moment-pairs/queue", params={"limit": 50})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ready"] and body.get("order") == "cluster", body.get("order")
    served = [row["pair_id"] for row in body["rows"]]
    assert served == [ids["x_strong"], ids["x_weak"], ids["y_mid"]], (
        f"cluster order not served: {served}"
    )
    row = next(r_ for r_ in body["rows"] if r_["pair_id"] == ids["x_strong"])
    assert "_post_a" not in row and "_post_b" not in row, "internal keys leaked to the client"
    assert row["cluster"]["posts"] == 3, row["cluster"]
    verdicts = {s["pair_id"]: s["decision"] for s in row["siblings"]}
    assert verdicts.get(ids["x_decided"]) == "rejected", (
        f"the decided sibling's verdict did not reach the row: {verdicts}"
    )
    assert ids["x_weak"] in verdicts and verdicts[ids["x_weak"]] is None, (
        "a pending sibling must be listed too (as pending)"
    )


def test_endpoint_page_does_not_split_a_cluster():
    client, ids = _e2e_client()
    body = client.get("/api/moment-pairs/queue", params={"limit": 1}).json()
    served = [r["pair_id"] for r in body["rows"]]
    assert served == [ids["x_strong"], ids["x_weak"]], (
        f"limit=1 split cluster X instead of running to its edge: {served}"
    )
    nxt = client.get("/api/moment-pairs/queue",
                     params={"limit": 50, "after_id": served[-1]}).json()
    assert [r["pair_id"] for r in nxt["rows"]] == [ids["y_mid"]], (
        "the cursor did not resume exactly after the extended page"
    )


def test_endpoint_accepts_undecidable_and_leaves_the_queue():
    client, ids = _e2e_client()
    before = client.get("/api/moment-pairs/queue", params={"limit": 50}).json()["pending"]
    r = client.post("/api/moment-pairs/decide",
                    json={"pair_id": ids["y_mid"], "decision": "undecidable"})
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "undecidable"
    after = client.get("/api/moment-pairs/queue", params={"limit": 50}).json()
    assert after["pending"] == before - 1
    assert ids["y_mid"] not in [row["pair_id"] for row in after["rows"]], (
        "an undecidable pair is still being served as pending"
    )
    bad = client.post("/api/moment-pairs/decide",
                      json={"pair_id": ids["x_strong"], "decision": "definitely"})
    assert bad.status_code == 422, "the allowlist stopped rejecting unknown decisions"


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  PASS: {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
