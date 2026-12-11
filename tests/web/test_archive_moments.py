"""Tests for the archive lane (web/archive_moments.py) — anchor selection, the
two evidence classes, the guardrail gate, and the endpoint. A tiny synthetic gz
fixture stands in for the 167MB corpus, so this is fast and hermetic.

Replaced tests/web/test_titleideas.py: the AI generation lane it covered is gone
(deleted 2026-07-16 — the surface must not produce words Founder didn't say), so
there is no generation path left to test. What IS tested instead is that no such
path can return: the module must never import Vertex/analyze's model endpoint.

Run: ./.venv/bin/python tests/web/test_archive_moments.py
"""
from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="archive_moments_test_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["TITLE_INDEX_DIR"] = str(_TMP / "idx")
os.environ["TREND_CORPUS_INDEX_DB"] = str(_TMP / "corpus_index.db")
os.environ["USAGE_DB_PATH"] = str(_TMP / "usage.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "RAILWAY_ENVIRONMENT", "WRITE_ENABLED"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web import archive_moments as AM  # noqa: E402
from web.api import app  # noqa: E402

# Synthetic corpus. Video ids are ELEVEN chars because that is what a real
# YouTube id is — source lineage is resolved by exact id, and a short stub id
# would silently skip the very rule under test.
V_SRC, V_FLIP, V_HUSTLE, V_SCAM = "srcAAAAAAAA", "flipBBBBBBB", "hustCCCCCCC", "scamDDDDDDD"

# "garage sales" is the distinctive topic (4 videos); "people/many/there" is
# filler smeared across 13 of the 17 videos. That SEPARATION is the thing being
# tested — see _FIXTURE_* below for why the caps are rescaled to it.
PASSAGES = [
    [V_SRC, 30, "Here is the thing about flipping at garage sales, it taught me everything."],
    [V_SRC, 90, "And people ask me about it every single day of my life."],
    [V_FLIP, 12, "I was doing garage sales every weekend and people thought I was crazy."],
    [V_HUSTLE, 45, "You want leverage? Go do garage sales for a summer and learn to sell."],
    [V_SCAM, 40, "Flip your savings into bitcoin at garage sales, guaranteed returns to the moon."],
]
VIDEOS = [
    [V_SRC, "The Source Video", "20260215"],
    [V_FLIP, "Flipping 101", "20240115"],
    [V_HUSTLE, "On Hustle", "20221101"],
    [V_SCAM, "Money Moves", "20250101"],
]
for _i in range(12):   # filler videos: enough to push the filler tokens over the cap
    _v = "noise%06d" % _i
    PASSAGES.append([_v, 5, "So many people out there, many people everywhere, people all day."])
    VIDEOS.append([_v, "Crowd Noise %d" % _i, "20230101"])

# The production caps are absolute video counts measured against the FROZEN
# 9,764-video index (see test_caps_match_the_corpus_measurement). This fixture
# has 17 videos, so the same constants would call everything distinctive. We
# rescale them to the fixture's proportions to test the RULE (filler over the
# cap, topic vocabulary under it); the constants themselves are pinned separately.
_FIXTURE_TOKEN_DF_CAP = 8    # people/many/there = 13 videos (filler) vs garage = 4 (topic)
_FIXTURE_GRAM_DF_CAP = 8
_FIXTURE_SINGLE_DF_CAP = 6


def _seed_index():
    d = Path(os.environ["TITLE_INDEX_DIR"])
    d.mkdir(parents=True, exist_ok=True)
    with gzip.open(d / "passages.jsonl.gz", "wt", encoding="utf-8") as f:
        for p in PASSAGES:
            f.write(json.dumps(p) + "\n")
    with gzip.open(d / "videos.jsonl.gz", "wt", encoding="utf-8") as f:
        for v in VIDEOS:
            f.write(json.dumps(v) + "\n")
    (d / "index_meta.json").write_text(json.dumps({"index_version": 3, "passages": len(PASSAGES)}))
    cache = Path(os.environ["TREND_CORPUS_INDEX_DB"])
    if cache.exists():
        cache.unlink()
    from matcher.trend_corpus.corpus_index import CorpusIndex
    CorpusIndex().ensure().close()   # synchronous build for a deterministic test
    AM._tok_df_cache.clear()
    AM._hooks_cache.update(at=0.0, hooks=None)
    AM._state.update(state="ready", error=None)
    AM.TOKEN_DF_CAP = _FIXTURE_TOKEN_DF_CAP
    AM.GRAM_DF_CAP = _FIXTURE_GRAM_DF_CAP
    AM.SINGLE_DF_CAP = _FIXTURE_SINGLE_DF_CAP


def _seed_db():
    db.init_db()
    conn = db.get_connection()
    conn.execute("INSERT OR REPLACE INTO content (content_id, title) VALUES ('c1','Flipping at garage sales is the whole lesson')")
    conn.execute("INSERT OR REPLACE INTO posts (post_id, content_id, platform, source, native_post_id) "
                 "VALUES ('p_src','c1','youtube','sprout',?)", (V_SRC,))
    # A past packaging row on the same topic, WITH ticket lineage.
    conn.execute("INSERT OR REPLACE INTO content (content_id, title, clickup_task_id, clickup_url, source_drive_url, went_live_at) "
                 "VALUES ('c2','Old post about garage sales','TK1','https://app.clickup.com/t/TK1','https://drive.google.com/file/d/X/view','2026-01-02')")
    # ...and one without, to prove ticketed rows are ordered first.
    conn.execute("INSERT OR REPLACE INTO content (content_id, title, went_live_at) "
                 "VALUES ('c3','Another garage sales caption','2026-03-03')")
    # A non-YouTube winner with no lineage -> other-videos only.
    conn.execute("INSERT OR REPLACE INTO content (content_id, title) VALUES ('c4','garage sales taught me to sell')")
    conn.execute("INSERT OR REPLACE INTO posts (post_id, content_id, platform, source) VALUES ('p_ig','c4','instagram','sprout')")
    # A winner whose caption has no distinctive anchor -> abstain.
    conn.execute("INSERT OR REPLACE INTO content (content_id, title) VALUES ('c5','so many people out there people')")
    conn.execute("INSERT OR REPLACE INTO posts (post_id, content_id, platform, source) VALUES ('p_dull','c5','instagram','sprout')")
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------- #
def test_anchors_keep_distinctive_drop_filler():
    _seed_index()
    kept, tried = AM.extract_anchors("Flipping at garage sales is the whole lesson")
    phrases = [k["phrase"] for k in kept]
    assert any("garage sales" in p for p in phrases), phrases
    # "people" is pure filler here: an anchor must carry a distinctive term.
    kept2, tried2 = AM.extract_anchors("so many people out there people")
    assert not kept2, [k["phrase"] for k in kept2]
    assert tried2, "the abstain must still show what it tried"
    assert all(t["kept"] is False for t in tried2)
    print("  ok: distinctive grams kept; filler-only caption yields no anchor (with a tried record)")


def test_tried_record_is_honest_about_not_probing():
    _seed_index()
    _kept, tried = AM.extract_anchors("so many people out there people")
    nd = [t for t in tried if t["drop_reason"] == "no_distinctive_term"]
    assert nd, tried
    # Pruned-before-probe anchors must report None, not a fabricated 0 videos.
    assert all(t["n_videos"] is None for t in nd), nd
    print("  ok: anchors pruned before probing report n_videos=None, never a made-up 0")


def test_two_evidence_classes_split_by_lineage_and_gate_blocks():
    _seed_index()
    _seed_db()
    conn = db.get_connection()
    kept, _tried = AM.extract_anchors("Flipping at garage sales is the whole lesson")
    src = AM.source_video(conn, "p_src")
    assert src and src["vid"] == V_SRC and src["in_corpus"], src

    from matcher.trend_corpus.anchors import load_alias_table
    same, other = AM.collect_moments(kept, src["vid"], load_alias_table())
    assert same and all(m["vid"] == V_SRC for m in same), same
    assert other and all(m["vid"] != V_SRC for m in other), other
    # The BLOCK (investment) passage never reaches either class.
    assert all(m["vid"] != V_SCAM for m in same + other), "BLOCK passage leaked"
    # Archival labelling is by upload year, and the receipt link is exact.
    hustle = next(m for m in other if m["vid"] == V_HUSTLE)
    assert hustle["archival"] is True and hustle["year"] == "2022"
    assert same[0]["watch_url"] == f"https://www.youtube.com/watch?v={V_SRC}&t=30s", same[0]
    assert next(m for m in other if m["vid"] == V_FLIP)["archival"] is True
    print("  ok: same-video vs other-video split by lineage; BLOCK dropped; archival labelled")


def test_highlight_spans_cover_the_matched_phrase():
    _seed_index()
    _seed_db()
    conn = db.get_connection()
    kept, _ = AM.extract_anchors("Flipping at garage sales is the whole lesson")
    from matcher.trend_corpus.anchors import load_alias_table
    same, _other = AM.collect_moments(kept, V_SRC, load_alias_table())
    m = same[0]
    assert m["spans"], m
    s, e = m["spans"][0]
    # The span must land on the anchor's own words in the excerpt actually shown.
    assert m["excerpt"][s:e].lower().replace(" ", "") == m["anchor"].replace(" ", ""), (
        m["excerpt"][s:e], m["anchor"])
    print("  ok: highlight spans index the excerpt and cover exactly the matched phrase")


def test_moments_lead_with_the_most_specific_anchor_not_the_newest():
    """Regression: the first cut sorted other-videos by upload_date (copied from
    the matcher, where recency is right). On real winners that filled all 8 slots
    with the WEAKEST anchors — the "climb the empire state" winner led with
    "held accountable" (52 videos) while "empire state" (7) fell off the bottom,
    and the "$100 to $1000" winner buried its own source videos under recent raw
    footage. Specificity leads; recency only breaks ties."""
    _seed_index()
    _seed_db()
    from matcher.trend_corpus.anchors import load_alias_table
    # "garage sales" (4 videos, specific) vs "many people" (13, filler-ish): the
    # filler match here is the NEWEST, so a date sort would put it first.
    kept, _ = AM.extract_anchors("garage sales and many people")
    # rescale so the filler anchor survives extraction and can compete on date
    strong = next(a for a in kept if a["phrase"] == "garage sales")
    weak = {"phrase": "many people", "tokens": ("many", "people"), "source": "caption",
            "n_videos": 13, "n_distinctive": 0,
            "by_vid": AM._gram_hits(("many", "people"))[0]}
    same, other = AM.collect_moments([weak, strong], None, load_alias_table())
    assert other, other
    assert other[0]["anchor"] == "garage sales", (
        f"led with {other[0]['anchor']!r} ({other[0]['upload_date']}) — the most "
        "specific anchor must lead, not the most recent video")
    assert other[0]["anchor_videos"] == 4 and other[0]["anchor_distinctive"] >= 1
    print("  ok: moments lead with the most specific anchor; recency only breaks ties")


def test_packaging_excludes_self_and_puts_ticketed_first():
    _seed_index()
    _seed_db()
    conn = db.get_connection()
    kept, _ = AM.extract_anchors("Flipping at garage sales is the whole lesson")
    pkg = AM.collect_packaging(conn, kept, "Flipping at garage sales is the whole lesson", "c1")
    ids = [p["content_id"] for p in pkg]
    assert "c1" not in ids, "the winner's own caption is not evidence for itself"
    assert ids and ids[0] == "c2", ids   # ticketed row leads
    assert pkg[0]["has_ticket"] and pkg[0]["clickup_url"]
    print("  ok: packaging drops the post's own row and orders ticketed lineage first")


def test_packaging_drops_the_winners_own_creative_under_another_content_id():
    """Regression, caught on a real winner: the same creative reaches the caption
    corpus twice (the ClickUp ticket row carries the full caption, the post row a
    trimmed half), so content_id + leading-token dedupe both miss it and the lane
    showed the post its own caption as 'we've packaged this before'."""
    _seed_index()
    _seed_db()
    conn = db.get_connection()
    # c9 = the winner's own caption with one extra leading sentence (the twin).
    conn.execute("INSERT OR REPLACE INTO content (content_id, title, went_live_at) VALUES "
                 "('c9','Folding after a bad day is why most people lose. Flipping at garage "
                 "sales is the whole lesson','2026-04-04')")
    conn.commit()
    AM._hooks_cache.update(at=0.0, hooks=None)   # content changed; re-tokenize
    kept, _ = AM.extract_anchors("Flipping at garage sales is the whole lesson")
    pkg = AM.collect_packaging(conn, kept, "Flipping at garage sales is the whole lesson", "c1")
    ids = [p["content_id"] for p in pkg]
    assert "c9" not in ids, (
        f"the winner's own creative came back as its own past packaging: {ids}")
    assert "c2" in ids, ("a genuinely different post on the same topic must survive "
                         f"the near-duplicate filter: {ids}")
    print("  ok: packaging drops the winner's own creative filed under another content_id")


def test_endpoint_shapes_and_abstain_is_first_class():
    _seed_index()
    _seed_db()
    client = TestClient(app)

    r = client.get("/api/archive-moments", params={"post_id": "p_src"})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["index_state"] == "ready", b
    assert b["coverage_through"] == "2026-03-31", b        # frozen-index note travels
    assert b["same_video"] and b["other_videos"], b
    assert b["abstain"] is None
    assert all("Money Moves" != m["title"] for m in b["other_videos"])  # BLOCK never served

    # No lineage -> no source class, but the topic still matches elsewhere.
    r2 = client.get("/api/archive-moments", params={"post_id": "p_ig"}).json()
    assert r2["source_video"] is None and r2["same_video"] == [], r2
    assert r2["other_videos"], r2

    # Nothing distinctive -> abstain WITH the anchors it tried. Never padded.
    r3 = client.get("/api/archive-moments", params={"post_id": "p_dull"}).json()
    assert r3["abstain"] == {"reason": "no_anchor"}, r3
    assert r3["same_video"] == [] and r3["other_videos"] == [] and r3["packaging"] == []
    assert r3["anchors"], "an abstain must still show what it tried"

    assert client.get("/api/archive-moments", params={"post_id": "nope"}).status_code == 404
    print("  ok: endpoint serves both classes, honors lineage, abstains with its tried anchors")


def test_spans_are_utf16_offsets_so_emoji_dont_shift_the_highlight():
    """Regression (found on real data): _spans emitted Python code-point offsets
    while the client highlights with String.slice, which counts UTF-16 units. Each
    emoji before a span is 1 Python char but 2 UTF-16 units, so the <mark> slid
    left one place per emoji — 7 of 8 packaging highlights in one real request
    marked the wrong words. 4.2% of our captions carry emoji. A highlight that
    points at text which did not match is the lane lying about its own evidence."""
    text = "2021 Lisini Brunello di Montalcino 🍷🍷 — a Tuscan Sangiovese you need"
    spans = AM._spans(text, ("tuscan", "sangiovese"))
    assert spans, spans
    s, e = spans[0]
    # emulate String.prototype.slice(s, e) exactly: index UTF-16 code units
    rendered = text.encode("utf-16-le")[s * 2:e * 2].decode("utf-16-le")
    assert rendered == "Tuscan Sangiovese", (
        f"browser would highlight {rendered!r} — offsets must be UTF-16, not code points")
    # ...and with no astral chars the two indexings must agree.
    plain = "a Tuscan Sangiovese you need"
    ps = AM._spans(plain, ("tuscan", "sangiovese"))[0]
    assert plain[ps[0]:ps[1]] == "Tuscan Sangiovese", plain[ps[0]:ps[1]]
    print("  ok: highlight spans are UTF-16 offsets — emoji can't shift the mark")


def test_boilerplate_captions_abstain_instead_of_mining_the_bio():
    """Regression (found on real data): a YouTube caption is usually the channel's
    standard bio (546 of 5,948 YT posts start with it). Un-stripped, the lane mined
    "chairman of agency" / "leading global minds" out of it and served 8 confident
    moments for a topic the post was never about. Boilerplate is DERIVED from
    repetition across our own corpus, never hardcoded."""
    _seed_index()
    _seed_db()
    conn = db.get_connection()
    # a template that rides on many posts -> boilerplate by repetition
    boiler_sentence = "Thanks for watching this channel about garage sales trivia."
    for i in range(AM.BOILERPLATE_DF + 5):
        conn.execute("INSERT OR REPLACE INTO content (content_id, title) VALUES (?,?)",
                     (f"bp{i}", f"{boiler_sentence} Unique body number {i} here."))
    conn.commit()
    AM._hooks_cache.update(at=0.0, hooks=None, boiler=None)
    _hooks, boiler = AM._hooks_and_boiler(conn)
    key = " ".join(AM.tokenize(boiler_sentence))
    assert key in boiler, f"repeated template not detected as boilerplate: {sorted(boiler)[:3]}"

    # the template alone leaves nothing to search on -> strip empties it
    assert AM.strip_boilerplate(boiler_sentence, boiler) == ""
    # ...but a real sentence beside it survives, and the template is gone
    mixed = f"{boiler_sentence} Flipping at garage sales is the whole lesson."
    left = AM.strip_boilerplate(mixed, boiler)
    assert "Flipping at garage sales" in left and "Thanks for watching" not in left, left

    conn.execute("INSERT OR REPLACE INTO content (content_id, title) VALUES ('c_bp',?)",
                 (boiler_sentence,))
    conn.execute("INSERT OR REPLACE INTO posts (post_id, content_id, platform, source) "
                 "VALUES ('p_bp','c_bp','youtube','sprout')")
    conn.commit()
    conn.close()
    AM._hooks_cache.update(at=0.0, hooks=None, boiler=None)
    r = TestClient(app).get("/api/archive-moments", params={"post_id": "p_bp"}).json()
    assert r["abstain"] == {"reason": "boilerplate_caption"}, r
    assert r["other_videos"] == [] and r["packaging"] == [], r
    print("  ok: an all-boilerplate caption abstains instead of mining the template")


def test_caps_match_the_corpus_measurement():
    """The caps are not taste — they were measured, and loosening them is how a
    lane like this starts lying. Video-df on the frozen 9,764-video index:
        filler  people 7327 · here 4714 · content 3295 · game 3007 · facebook 2329 · listen 1455
        topic   flip 929 · hustle 881 · patience 855 · skills 705 · garage 543 · empire 296 · resilience 49
    TOKEN_DF_CAP sits in that gap. Moving one of these means re-measuring on the
    real corpus and re-running the winner recon — not nudging a number to fill
    the lane (the abstain rate is the design, ~half of winners by measurement).
    """
    import importlib
    fresh = importlib.import_module("web.archive_moments")
    src = (ROOT / "web" / "archive_moments.py").read_text(encoding="utf-8")
    for name, want in (("TOKEN_DF_CAP", 1000), ("GRAM_DF_CAP", 120), ("SINGLE_DF_CAP", 80)):
        # read from source, not the module: _seed_index() rescales the live
        # constants to this fixture's 17-video corpus.
        line = next(ln for ln in src.splitlines() if ln.startswith(name))
        got = int(line.split("=")[1].split("#")[0].strip())
        assert got == want, (
            f"{name} is {got}, was measured at {want} — if this is deliberate, re-measure "
            "the token-df gap on the real corpus and re-run the winner recon first"
        )
    assert fresh.SINGLE_MIN_LEN == 6
    print("  ok: distinctiveness caps still match what was measured on the real corpus")


def test_no_generation_path_survives():
    src = (ROOT / "web" / "archive_moments.py").read_text(encoding="utf-8")
    for banned in ("MODEL_URL", "_sa_token", "generationConfig", "responseSchema"):
        assert banned not in src, (
            f"{banned!r} is in archive_moments.py — this surface is retrieval only; "
            "the generative lane was deleted, not disabled"
        )
    assert not (ROOT / "web" / "titleideas.py").exists(), "the AI lane module is back"
    print("  ok: no generation path in the module; the old Lane B module stays deleted")


def main() -> int:
    tests = [test_anchors_keep_distinctive_drop_filler,
             test_tried_record_is_honest_about_not_probing,
             test_two_evidence_classes_split_by_lineage_and_gate_blocks,
             test_highlight_spans_cover_the_matched_phrase,
             test_moments_lead_with_the_most_specific_anchor_not_the_newest,
             test_packaging_excludes_self_and_puts_ticketed_first,
             test_packaging_drops_the_winners_own_creative_under_another_content_id,
             test_endpoint_shapes_and_abstain_is_first_class,
             test_spans_are_utf16_offsets_so_emoji_dont_shift_the_highlight,
             test_boilerplate_captions_abstain_instead_of_mining_the_bio,
             test_caps_match_the_corpus_measurement,
             test_no_generation_path_survives]
    failed = 0
    print("Archive moments tests")
    print("=" * 50)
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 50)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
