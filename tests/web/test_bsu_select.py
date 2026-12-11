"""Tests for web/bsu_select.py — BSU Cue v0 candidate selection.

No network, no pytest. Run directly:
    ./.venv/bin/python tests/web/test_bsu_select.py

Builds a synthetic corpus in a temp DB (via ATTRIBUTION_DB_PATH) and proves:
  1. The corpus predicate: threads/@founderhq only — the @founderprime quote-library handle,
     other platforms and non-flagship handles are all excluded.
  2. Class-(a) shape filters reject URLs / @-mentions / hashtags, and DO NOT reject "#1".
  3. ATTACK — censor variant: `f*cking` on threads is blocked by `fucking` on FB main.
     Without the fold this walks straight through, so the test also proves the unfolded pass fails.
  4. ATTACK — unicode punctuation: a curly apostrophe and an ASCII one normalize identically,
     so a smart-quoted repost cannot slip the window.
  5. The 30-day window is a real boundary: 29 days blocks, 31 days does not.
  6. ATTACK — empty/whitespace text (including unicode NBSP) never becomes a candidate.
  7. Ranking is by impressions, survivors keep their raw rank, and every rejection is reported.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="bsu_select_test_")
os.environ["ATTRIBUTION_DB_PATH"] = str(Path(_TMP) / "test.db")

from db import db  # noqa: E402
from web import bsu_select as bs  # noqa: E402

NOW = datetime(2026, 7, 27, 12, 0, 0, tzinfo=timezone.utc)
CAP = "2026-07-27T00:00:00+00:00"

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{(' — ' + detail) if detail and not cond else ''}")
    if not cond:
        failures.append(name)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def add_post(conn, pid, text, impressions, *, platform="threads", handle="founderhq",
             fmt="THREADS_POST", days_ago=5.0, source="sprout"):
    cid = f"c:{pid}"
    conn.execute("INSERT INTO content(content_id, title) VALUES(?,?)", (cid, text))
    conn.execute(
        "INSERT INTO posts(post_id, content_id, platform, handle, handle_type, post_format, "
        "source, published_at, permalink) VALUES(?,?,?,?,'alt',?,?,?,?)",
        (pid, cid, platform, handle, fmt, source, _iso(days_ago),
         f"https://example.invalid/{pid}"))
    if impressions is not None:
        conn.execute(
            "INSERT INTO post_metrics(post_id, captured_at, source_system, impressions) "
            "VALUES(?,?,'sprout',?)", (pid, CAP, impressions))


def build_fixture():
    path = Path(os.environ["ATTRIBUTION_DB_PATH"])
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(path) + suffix)
        if p.exists():
            p.unlink()
    db.init_db()
    conn = db.get_connection()

    # --- Clean class-(a) quotes on the source handle, descending impressions. ---
    add_post(conn, "t:clean1", "Gratitude is the cure", 900_000)
    add_post(conn, "t:clean2", "Complaining is easy. Executing is hard.", 800_000)
    # (2) internal ASCII apostrophe — must survive as a candidate, unmodified.
    add_post(conn, "t:apos", "If you're 30, you still have so much time.", 700_000)
    # (2) unicode curly apostrophe + ellipsis — must survive as a candidate.
    add_post(conn, "t:uni", "Success isn’t paper or things, it’s joy…", 690_000)
    # "#1" is ordinary English, NOT a hashtag — must survive.
    add_post(conn, "t:hash1", "Being the #1 option is not the goal", 680_000)

    # --- Shape rejects. ---
    add_post(conn, "t:url", "Go read it at https://founderhq.com now", 950_000)
    add_post(conn, "t:www", "Details on www.agency.com today", 940_000)
    add_post(conn, "t:bare", "Everything is on founderhq.com friends", 930_000)
    add_post(conn, "t:mention", "Big shout out to @teamfounderhq for this", 920_000)
    add_post(conn, "t:tag", "Keep pushing #gratitude #hustle", 910_000)

    # --- (6) empty / whitespace-only, including unicode NBSP. ---
    add_post(conn, "t:empty", "", 999_000)
    add_post(conn, "t:blank", "   ", 998_000)
    add_post(conn, "t:nbsp", "  ", 997_000)

    # --- (3) ATTACK: censor variant. Threads carries the starred spelling; FB main ran the
    #     uncensored one 5 days ago. The fold must collapse them to the same normalized text. ---
    add_post(conn, "t:censor", "Whose f*cking permission are you waiting for?", 600_000)
    add_post(conn, "fb:censor", "Whose fucking permission are you waiting for?", 10_000,
             platform="facebook", handle="Founder Prime", fmt="FACEBOOK_POST", days_ago=5)

    # --- (4) ATTACK: unicode punctuation repost. Threads has the straight apostrophe; FB main
    #     ran the smart-quoted form 3 days ago. Normalization strips both. ---
    add_post(conn, "t:smart", "Don't let them tell you it's over", 590_000)
    add_post(conn, "fb:smart", "Don’t let them tell you it’s over", 10_000,
             platform="facebook", handle="Founder Prime", fmt="FACEBOOK_POST", days_ago=3)

    # --- (5) Window boundary. 29 days blocks; 31 days does not. ---
    add_post(conn, "t:in29", "Kindness matters in business and in life.", 580_000)
    add_post(conn, "fb:in29", "Kindness matters in business and in life.", 10_000,
             platform="facebook", handle="Founder Prime", fmt="FACEBOOK_POST", days_ago=29)
    add_post(conn, "t:out31", "Empathy for yourself matters the most.", 570_000)
    add_post(conn, "fb:out31", "Empathy for yourself matters the most.", 10_000,
             platform="facebook", handle="Founder Prime", fmt="FACEBOOK_POST", days_ago=31)

    # --- (1) Corpus predicate: none of these may ever appear as candidates. ---
    #     The @founderprime quote library (report.md §5a) — a DIFFERENT handle, quote format.
    add_post(conn, "t:lib", '"Humility is a super power." - @founderhq', 5_000_000,
             handle="founderprime")
    #     Right handle, wrong platform.
    add_post(conn, "x:tweet", "You wanna win in life? Fall in love with losing.", 4_000_000,
             platform="x", handle="Founder Prime", fmt="TWEET")
    #     Right platform, non-flagship handle.
    add_post(conn, "t:intl", "La gratitud es la cura", 3_000_000, handle="founderhqespanol")
    #     Right handle+platform, wrong source system.
    add_post(conn, "t:notsprout", "This came from somewhere else", 2_000_000, source="publer")
    #     Right everything but no impressions row — the ranking key may never be fabricated.
    add_post(conn, "t:nometric", "No metric row exists for this one", None)

    conn.commit()
    conn.close()


def run():
    build_fixture()
    res = bs.select_candidates(limit=100, as_of=NOW)
    survivors = {c.post_id: c for c in res.survivors}
    rejected = {r.post_id: r for r in res.rejections}

    print("\nselection report:", res.survival_report())
    print("repost corpus size:", res.repost_corpus_size)

    print("\n1. corpus predicate — only threads/@founderhq/sprout with impressions")
    for pid, why in [("t:lib", "@founderprime quote library"), ("x:tweet", "wrong platform"),
                     ("t:intl", "non-flagship handle"), ("t:notsprout", "wrong source"),
                     ("t:nometric", "no impressions row")]:
        check(f"excluded {pid} ({why})", pid not in survivors and pid not in rejected)
    check("clean quote selected", "t:clean1" in survivors)

    print("\n2. class-(a) shape filters")
    for pid, reason in [("t:url", "url"), ("t:www", "url"), ("t:bare", "url"),
                        ("t:mention", "mention"), ("t:tag", "hashtag")]:
        got = rejected.get(pid)
        check(f"{pid} rejected as {reason}", got is not None and got.reason == reason,
              f"got {got.reason if got else 'SURVIVED'}")
    check('"#1" is not a hashtag — survives', "t:hash1" in survivors)

    print("\n3. ATTACK — censor variant must not slip the repost window")
    got = rejected.get("t:censor")
    check("f*cking blocked by fucking on FB main",
          got is not None and got.reason == "repost_30d",
          f"got {got.reason if got else 'SURVIVED'}")
    check("...and it is the FOLD that catches it (unfolded, the two differ)",
          bs.norm("Whose f*cking permission are you waiting for?", fold=False)
          != bs.norm("Whose fucking permission are you waiting for?", fold=False))
    check("...folded, the two are identical",
          bs.norm("Whose f*cking permission are you waiting for?", fold=True)
          == bs.norm("Whose fucking permission are you waiting for?", fold=True))

    print("\n4. ATTACK — unicode punctuation")
    got = rejected.get("t:smart")
    check("smart-quoted FB repost blocks the straight-quoted candidate",
          got is not None and got.reason == "repost_30d",
          f"got {got.reason if got else 'SURVIVED'}")
    check("curly and ASCII apostrophes normalize identically",
          bs.norm("Don’t stop", True) == bs.norm("Don't stop", True))
    check("apostrophe candidate survives UNMODIFIED",
          "t:apos" in survivors
          and survivors["t:apos"].text == "If you're 30, you still have so much time.")
    check("unicode candidate survives UNMODIFIED",
          "t:uni" in survivors
          and survivors["t:uni"].text == "Success isn’t paper or things, it’s joy…")

    print("\n5. repost window is a real 30-day boundary")
    got = rejected.get("t:in29")
    check("29 days ago blocks", got is not None and got.reason == "repost_30d",
          f"got {got.reason if got else 'SURVIVED'}")
    check("31 days ago does NOT block", "t:out31" in survivors)

    print("\n6. ATTACK — empty/whitespace never becomes a candidate")
    for pid in ("t:empty", "t:blank", "t:nbsp"):
        check(f"{pid} is not a survivor", pid not in survivors)
    check("no survivor has empty text", all(c.text.strip() for c in res.survivors))
    # SQL trim() drops '' and '   '; the Python guard is what catches the NBSP row.
    got = rejected.get("t:nbsp")
    check("NBSP-only row is rejected as 'empty' by the Python guard",
          got is not None and got.reason == "empty", f"got {got.reason if got else 'SURVIVED'}")

    print("\n7. ranking + reporting")
    ranks = [c.rank for c in res.survivors]
    check("survivors keep ascending raw rank", ranks == sorted(ranks))
    imps = [c.impressions for c in res.survivors]
    check("survivors are impression-ordered", imps == sorted(imps, reverse=True))
    check("every considered row is either survivor or reported rejection",
          len(res.survivors) + len(res.rejections) == res.raw_considered)
    check("report totals agree",
          res.survival_report()["survived"] == len(res.survivors))

    print("\n8. flagship guard is live")
    try:
        bs._assert_flagship()
        check("SOURCE_HANDLE is in web.api.FOUNDER_MAIN_HANDLES", True)
    except RuntimeError as e:  # pragma: no cover
        check("SOURCE_HANDLE is in web.api.FOUNDER_MAIN_HANDLES", False, str(e))

    print(f"\n{'=' * 62}")
    if failures:
        print(f"FAILED {len(failures)}: {failures}")
        return 1
    print("ALL BSU SELECT TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
