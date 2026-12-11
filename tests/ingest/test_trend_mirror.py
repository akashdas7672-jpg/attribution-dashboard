"""Tests for the report-mirror ingest + brief-items adapter (ingest/trend_mirror.py).

Proves, against the REAL packaged sample (pulse/report-2026-07-13.json):
validation (v1 only; higher versions refused honestly, never guess-mapped),
thumbnail caching + URL rewrite (miss keeps the original URL — honest degrade),
idempotency (no-op only when source_modified_time AND payload_hash both match),
the signed-off adapter semantics (momentum mapping + omission, big_one.breaking
dedupe-with-logging, keywords passthrough), id-continuity adoption, and THE
RECONCILIATION ORDERING PIN: a manual contract drop beats the adapter's file
for the same date because auto_trend_report_* sorts before trend_report_* in
the sweep — if either filename prefix ever changes, this test and the module
docstring must change in the same commit. No pytest. Run directly:
    ./.venv/bin/python tests/ingest/test_trend_mirror.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="trend_mirror_test_"))
DROP = _TMP / "drop"           # contract drop dir (adapter output + manual files)
MIRROR = _TMP / "mirror"       # mirror-file dir for sweep tests
THUMBS = _TMP / "thumbs"
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["TREND_REPORTS_DIR"] = str(DROP)
os.environ["TREND_MIRROR_DIR"] = str(MIRROR)
os.environ["TREND_THUMBS_DIR"] = str(THUMBS)

from db import db  # noqa: E402
from ingest import trend_mirror as tm  # noqa: E402
from ingest import trend_report as tr  # noqa: E402

db.init_db()

SAMPLE_PATH = ROOT / "pulse" / "report-2026-07-13.json"
SAMPLE_BYTES = SAMPLE_PATH.read_bytes()
SAMPLE = json.loads(SAMPLE_BYTES.decode("utf-8"))

PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)  # bytes are opaque to the cache


def sample(**over) -> dict:
    obj = json.loads(SAMPLE_BYTES.decode("utf-8"))
    obj.update(over)
    return obj


def fetch_ok(url):
    return (PNG, "image/png")


def fetch_none(url):
    return None


def fresh_conn():
    return db.get_connection()


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def test_sample_validates():
    assert tm.validate_mirror(SAMPLE) == [], tm.validate_mirror(SAMPLE)


def test_wrong_schema_refused():
    errs = tm.validate_mirror(sample(schema="something-else"))
    assert errs and "schema must be" in errs[0], errs


def test_higher_version_refused_and_flagged():
    # Pinned to max(KNOWN_MIRROR_VERSIONS) + 1 (same discipline as
    # tests/ingest/test_trend_pull.py) so this never needs updating when the
    # ceiling moves again.
    too_new = max(tm.KNOWN_MIRROR_VERSIONS) + 1
    payload = sample(schema_version=too_new)
    errs = tm.validate_mirror(payload)
    assert errs and "refuses to guess-map" in errs[0], errs
    assert tm.newer_version(payload) == too_new
    assert tm.newer_version(SAMPLE) is None


def test_v2_accepted_with_linkedin_and_founder_radar_present():
    v2 = sample(schema_version=2, linkedin={"domains": [], "trends": []},
               founder_radar={"platforms": [], "own_channel_top": [], "spikes": []})
    assert tm.validate_mirror(v2) == [], tm.validate_mirror(v2)
    assert tm.newer_version(v2) is None  # known version, never flagged as "new"


def test_v2_missing_new_sections_refused_by_name():
    no_linkedin = sample(schema_version=2, founder_radar={})
    errs = tm.validate_mirror(no_linkedin)
    assert errs and "missing v2 section(s): linkedin" in errs[0], errs

    no_founder_radar = sample(schema_version=2, linkedin={})
    errs2 = tm.validate_mirror(no_founder_radar)
    assert errs2 and "missing v2 section(s): founder_radar" in errs2[0], errs2

    neither = sample(schema_version=2)
    errs3 = tm.validate_mirror(neither)
    assert errs3 and "linkedin" in errs3[0] and "founder_radar" in errs3[0], errs3


def test_v2_inner_fields_are_never_validated():
    # Presence-only: garbage inner shapes still pass — the RENDERER is where
    # missing/extra fields degrade, never the validator's job.
    v2 = sample(schema_version=2, linkedin="not even an object", founder_radar=None)
    assert tm.validate_mirror(v2) == [], tm.validate_mirror(v2)


def test_v3_accepted_with_today_news_and_topic_watch_present():
    v3 = sample(schema_version=3, linkedin={}, founder_radar={},
                today={}, news={}, topic_watch={})
    assert tm.validate_mirror(v3) == [], tm.validate_mirror(v3)
    assert tm.newer_version(v3) is None  # known version, never flagged as "new"


def test_v3_missing_new_sections_refused_by_name():
    # v3 carries the v2 sections forward, so a v3 payload missing only the new
    # three is named for exactly those — not re-flagged for linkedin/founder_radar.
    missing_all = sample(schema_version=3, linkedin={}, founder_radar={})
    errs = tm.validate_mirror(missing_all)
    assert errs and "missing v3 section(s)" in errs[0], errs
    assert all(s in errs[0] for s in ("today", "news", "topic_watch")), errs

    no_news = sample(schema_version=3, linkedin={}, founder_radar={},
                     today={}, topic_watch={})
    errs2 = tm.validate_mirror(no_news)
    assert errs2 and "missing v3 section(s): news" in errs2[0], errs2


def test_v3_inner_fields_are_never_validated():
    # Presence-only, same contract as v2: garbage inner shapes still pass.
    v3 = sample(schema_version=3, linkedin={}, founder_radar={},
                today="not even an object", news=None, topic_watch=[])
    assert tm.validate_mirror(v3) == [], tm.validate_mirror(v3)


def test_v1_fixture_validation_is_unaffected_by_v2_support():
    # The real packaged v1 sample must keep validating clean now that v2
    # exists — v1 days must render byte-identically to today.
    assert tm.validate_mirror(SAMPLE) == [], tm.validate_mirror(SAMPLE)
    assert SAMPLE["schema_version"] == 1


_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)


def _live_bundle_modules() -> list[Path]:
    """Every module the live ui-next bundle actually imports — parsed from
    main.jsx's own sequential `await import('./X')` list (the Vite entry's
    real, complete dependency graph: no other file in web/ui-next has an
    import/require of its own — confirmed by grep), not hand-maintained, so a
    screen added later is automatically covered without remembering to update
    a second list here."""
    ui = Path(__file__).resolve().parent.parent.parent / "web" / "ui-next"
    main_src = (ui / "main.jsx").read_text(encoding="utf-8")
    names = re.findall(r"await import\('\./([\w.\-]+)'\)", main_src)
    assert names, ("no `await import('./X')` statements parsed from main.jsx — "
                   "did the entry point's shape change?")
    return [ui / n for n in names]


def test_no_stale_schema_version_guard_anywhere_in_the_live_bundle():
    # Not just screens-trends.jsx, not just the first match: every
    # `schema_version > N` comparison in every module the live bundle
    # actually imports must equal max(KNOWN_MIRROR_VERSIONS) — a guard added
    # later, in ANY file, with a stale threshold must fail here, and a guard
    # silently deleted must fail here too (found_any). Comments stripped
    # first (same discipline as tests/web/test_nav_routes.py's ARCHIVE_CODE)
    # so a stale prose mention of the old ceiling can't false-fail this.
    ceiling = max(tm.KNOWN_MIRROR_VERSIONS)
    found_any = False
    for f in _live_bundle_modules():
        code = _COMMENT_RE.sub("", f.read_text(encoding="utf-8"))
        for m in re.finditer(r"schema_version\s*>\s*(\d+)", code):
            found_any = True
            threshold = int(m.group(1))
            assert threshold == ceiling, (
                f"{f.name}: found `schema_version > {threshold}` in the live bundle "
                f"but the backend's max(KNOWN_MIRROR_VERSIONS) is {ceiling} — bump "
                "both in the same commit")
    assert found_any, (
        "no `schema_version > N` comparison found anywhere in the live bundle "
        "(main.jsx's await-imported modules) — did the renderer's refusal check "
        "move, get reworded, or get deleted?")


def test_missing_section_refused():
    broken = sample()
    del broken["x_trends"]
    errs = tm.validate_mirror(broken)
    assert errs and "x_trends" in errs[0], errs


def test_bad_dates_refused():
    assert tm.validate_mirror(sample(report_date="13/07/2026"))
    assert tm.validate_mirror(sample(report_date="2026-02-30"))
    assert tm.validate_mirror(sample(quiet_day="yes"))
    assert tm.validate_mirror([1, 2]) == ["payload is not a JSON object"]


def test_quiet_day_with_empty_sections_is_valid():
    quiet = sample(quiet_day=True, tiktok_sounds=[], tiktok_hashtags=[],
                   x_trends=[], big_one={}, instagram={})
    assert tm.validate_mirror(quiet) == [], tm.validate_mirror(quiet)


# --------------------------------------------------------------------------- #
# Adapter: ids + momentum + derivation (signed-off semantics, 2026-07-16)
# --------------------------------------------------------------------------- #
def test_kebab_ids():
    assert tm.kebab("#kaicenat") == "kaicenat"
    assert tm.kebab("Sam Neill / Jurassic Park") == "sam-neill-jurassic-park"
    assert tm.kebab("Kai Cenat's Streamer University 2026") == "kai-cenat-streamer-university-2026"
    assert tm.kebab("Kai Cenat’s show") == "kai-cenat-show"  # unicode possessive
    assert tm.kebab("Hip-hop / R&B cluster") == "hip-hop-r-b-cluster"
    # non-Latin names keep a stable non-empty id — they must not vanish
    assert tm.kebab("#日本代表") == "日本代表"
    assert tm.kebab("Волейбол финал") == "волейбол-финал"
    assert tm.kebab("🔥🔥🔥") == ""  # emoji-only: nothing to key on


def test_momentum_vocabulary_matches_plays():
    # The adapter EMITS what plays INTERPRETS. plays.py is deliberately not
    # imported by the adapter (it pulls the matcher package), so this parity
    # pin is where drift breaks — loudly, in CI, not silently in act-now.
    from ingest.plays import MOMENTUM_WEIGHTS  # noqa: PLC0415
    assert set(tm.MOMENTUM_RANK) == set(MOMENTUM_WEIGHTS), (
        "adapter momentum vocabulary drifted from ingest/plays.py MOMENTUM_WEIGHTS")
    ranked = sorted(tm.MOMENTUM_RANK, key=tm.MOMENTUM_RANK.get)
    weighted = sorted(MOMENTUM_WEIGHTS, key=MOMENTUM_WEIGHTS.get)
    assert ranked == weighted, "adapter momentum ORDER drifted from plays weights"


def test_non_latin_trends_flow_and_emoji_only_is_visible():
    p = sample()
    p["tiktok_hashtags"].append({"rank": 26, "hashtag": "#日本代表", "direction": "up",
                                 "url": "https://www.tiktok.com/tag/x", "note": "CJK tag"})
    p["tiktok_hashtags"].append({"rank": 27, "hashtag": "🔥🔥🔥", "direction": "up",
                                 "url": "https://www.tiktok.com/tag/fire", "note": "emoji only"})
    trends, notes = tm.derive_trends(p)
    by_id = {t["id"]: t for t in trends}
    assert "日本代表" in by_id and by_id["日本代表"]["momentum"] == "building"
    assert any("'🔥🔥🔥' yields no usable id — dropped" in n for n in notes), notes


def test_momentum_mapping():
    assert tm._hashtag_momentum({"direction": "up", "momentum": 82.1}) == "spiking"
    assert tm._hashtag_momentum({"direction": "up", "momentum": 79.9}) == "building"
    assert tm._hashtag_momentum({"direction": "up"}) == "building"
    assert tm._hashtag_momentum({"direction": "down"}) == "fading"
    assert tm._hashtag_momentum({"direction": "stable"}) == "sustained"
    assert tm._hashtag_momentum({"direction": "sideways"}) is None
    assert tm._hashtag_momentum({}) is None
    # booleans are not numbers here
    assert tm._hashtag_momentum({"direction": "up", "momentum": True}) == "building"


def test_derivation_on_the_real_sample():
    trends, notes = tm.derive_trends(SAMPLE)
    by_id = {t["id"]: t for t in trends}
    assert len(trends) == len(by_id) == 17, sorted(by_id)  # 9 hashtags + 6 x + 2 pillars

    # hashtags carry the direction-derived momentum
    assert by_id["nolanwells"]["momentum"] == "spiking"      # up + 82.1
    assert by_id["haaland"]["momentum"] == "building"        # up, no momentum number
    assert by_id["catinthehat"]["momentum"] == "fading"      # down
    assert by_id["kaicenat"]["platforms"] == ["tiktok"]

    # x_trends: breaking -> spiking, everything else asserts nothing
    sam = by_id["sam-neill-jurassic-park"]
    assert sam["momentum"] == "spiking" and sam["platforms"] == ["x"]
    assert len(sam["evidence_links"]) == 3                   # url + secondary + source
    assert "momentum" not in by_id["nascar"], by_id["nascar"]
    assert "momentum" not in by_id["house-of-the-dragon"]

    # pillars inherit the STRONGEST derived momentum of their evidence tags
    kai = by_id["kai-cenat-streamer-university-2026"]
    assert kai["momentum"] == "spiking"                      # via #nolanwells in evidence
    assert by_id["world-cup-peaks-on-haaland-norway"]["momentum"] == "building"

    # why_now is the verbatim note/read; never empty-string
    assert by_id["kaicenat"]["why_now"].startswith("Streamer University 2026 anchor")
    # Sam Neill has an x_trends counterpart -> NO breaking-without-counterpart note
    assert not any("no x_trends counterpart" in n for n in notes), notes


def test_breaking_without_counterpart_is_logged_not_emitted():
    p = sample()
    p["big_one"]["breaking"] = [{"platform": "x", "label": "Zebra Stampede in Ohio",
                                 "read": "novel", "url": "https://x.com/x"}]
    trends, notes = tm.derive_trends(p)
    assert not any("zebra" in t["id"] for t in trends)
    assert any("Zebra Stampede in Ohio" in n and "no x_trends counterpart" in n
               for n in notes), notes


def test_shape_drift_is_named_in_the_notes():
    # The real 2026-07-15 file kept schema_version=1 but renamed x_trends fields
    # (no `name`). We never guess-map — the receipt must say what happened.
    p = sample()
    p["x_trends"] = [{"cluster": "MLB All-Star Game", "lead": "AL shutout",
                      "most_tweeted_score": 489}]
    trends, notes = tm.derive_trends(p)
    assert not any(t["platforms"] == ["x"] for t in trends)
    assert any("x_trends: 1 row(s), 0 derivable" in n and "shape drift" in n
               for n in notes), notes
    # pillars are drift-watched too (they feed the chain like the other two)
    p2 = sample()
    p2["big_one"]["pillars"] = [{"platform": "tiktok", "heading": "renamed away", "evidence": []}]
    _, notes2 = tm.derive_trends(p2)
    assert any("big_one.pillars: 1 row(s), 0 derivable" in n for n in notes2), notes2


def test_keywords_survive_a_cross_section_merge():
    p = sample()
    # hashtag emits 'haaland' with no keywords; a later pillar with the same id
    # carries them — the merge must keep the additive field for Slice C.
    p["big_one"]["pillars"].append({"platform": "tiktok", "label": "#haaland",
                                    "read": "dup", "evidence": [],
                                    "keywords": ["haaland", "world cup"]})
    trends, _ = tm.derive_trends(p)
    t = next(t for t in trends if t["id"] == "haaland")
    assert t["keywords"] == ["haaland", "world cup"], t


def test_keywords_ride_along():
    p = sample()
    p["tiktok_hashtags"][0]["keywords"] = ["haaland", "world cup", "fomo"]
    trends, _ = tm.derive_trends(p)
    t = next(t for t in trends if t["id"] == "haaland")
    assert t["keywords"] == ["haaland", "world cup", "fomo"]


def test_duplicate_id_across_sections_merges():
    p = sample()
    # a pillar whose label kebabs to an existing hashtag id
    p["big_one"]["pillars"].append({"platform": "tiktok", "label": "#haaland",
                                    "read": "dup", "evidence": []})
    trends, notes = tm.derive_trends(p)
    hits = [t for t in trends if t["id"] == "haaland"]
    assert len(hits) == 1
    assert any("merged duplicate id 'haaland'" in n for n in notes), notes


def test_contract_payload_passes_the_contract_validator():
    contract, _ = tm.derive_contract(sample())
    assert tr.validate_payload(contract) == [], tr.validate_payload(contract)
    quiet = sample(quiet_day=True, tiktok_sounds=[], tiktok_hashtags=[],
                   x_trends=[], big_one={}, instagram={})
    qc, _ = tm.derive_contract(quiet)
    assert qc["quiet_day"] is True and qc["unmatched_trends"] == []
    assert tr.validate_payload(qc) == [], tr.validate_payload(qc)


# --------------------------------------------------------------------------- #
# Id-continuity adoption
# --------------------------------------------------------------------------- #
def _seed_items(conn, report_date: str, ids: list[str]) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO trend_reports (report_date, schema_version, quiet_day,"
        " briefs_count, trends_count, source_file, ingested_at)"
        " VALUES (?,1,0,0,?,?,?)", (report_date, len(ids), "seed.json", "now"))
    for i in ids:
        conn.execute(
            "INSERT OR REPLACE INTO trend_report_items (report_date, trend_id, kind,"
            " trend_name, platforms, why_now, momentum, evidence_links, raw)"
            " VALUES (?,?, 'trend', ?, '[]', NULL, NULL, '[]', '{}')",
            (report_date, i, i))
    conn.commit()


def test_adoption_takes_the_handcurated_id():
    conn = fresh_conn()
    try:
        _seed_items(conn, "2026-07-10", ["catinthehat-animation", "bb28-big-brother"])
        trends = [{"id": "catinthehat", "trend_name": "#catinthehat",
                   "platforms": ["tiktok"], "evidence_links": []}]
        log = tm.adopt_ids(conn, "2026-07-13", trends)
        assert trends[0]["id"] == "catinthehat-animation", trends
        assert any("adopted" in line for line in log), log
    finally:
        conn.execute("DELETE FROM trend_report_items")
        conn.execute("DELETE FROM trend_reports")
        conn.commit()
        conn.close()


def test_adoption_never_rewrites_a_candidate_with_its_own_history():
    conn = fresh_conn()
    try:
        # 'haaland' has its own history AND a superset id exists — it must stay itself.
        _seed_items(conn, "2026-07-12", ["haaland", "world-cup-peaks-on-haaland-norway"])
        trends = [{"id": "haaland", "trend_name": "#haaland",
                   "platforms": ["tiktok"], "evidence_links": []}]
        tm.adopt_ids(conn, "2026-07-13", trends)
        assert trends[0]["id"] == "haaland", trends
    finally:
        conn.execute("DELETE FROM trend_report_items")
        conn.execute("DELETE FROM trend_reports")
        conn.commit()
        conn.close()


def test_adoption_ambiguity_keeps_mechanical_ids():
    conn = fresh_conn()
    try:
        # two existing ids both token-match the candidate -> no adoption
        _seed_items(conn, "2026-07-12", ["world-cup-soccer", "world-cup-final"])
        trends = [{"id": "world-cup", "trend_name": "World Cup",
                   "platforms": ["x"], "evidence_links": []}]
        tm.adopt_ids(conn, "2026-07-13", trends)
        assert trends[0]["id"] == "world-cup", trends

        # adopting would collide with another item's id this day -> skipped, logged
        _seed_items(conn, "2026-07-12", ["haaland"])
        trends = [{"id": "haaland", "trend_name": "#haaland", "platforms": ["tiktok"],
                   "evidence_links": []},
                  {"id": "haaland-norway", "trend_name": "Haaland / Norway",
                   "platforms": ["x"], "evidence_links": []}]
        log = tm.adopt_ids(conn, "2026-07-13", trends)
        assert trends[1]["id"] == "haaland-norway", trends
        assert any("collide" in line for line in log), log
    finally:
        conn.execute("DELETE FROM trend_report_items")
        conn.execute("DELETE FROM trend_reports")
        conn.commit()
        conn.close()


def test_adoption_lookback_window_is_bounded():
    conn = fresh_conn()
    try:
        _seed_items(conn, "2026-06-01", ["catinthehat-animation"])  # 42 days before
        trends = [{"id": "catinthehat", "trend_name": "#catinthehat",
                   "platforms": ["tiktok"], "evidence_links": []}]
        tm.adopt_ids(conn, "2026-07-13", trends)
        assert trends[0]["id"] == "catinthehat", trends  # too old to adopt
    finally:
        conn.execute("DELETE FROM trend_report_items")
        conn.execute("DELETE FROM trend_reports")
        conn.commit()
        conn.close()


# --------------------------------------------------------------------------- #
# Thumbnails
# --------------------------------------------------------------------------- #
def test_thumbs_cached_and_urls_rewritten():
    import shutil
    shutil.rmtree(THUMBS / "2026-07-13", ignore_errors=True)
    rewritten, cached, missed, notes = tm.cache_thumbs(SAMPLE, "2026-07-13",
                                                       thumbs_dir=THUMBS, fetch=fetch_ok)
    # sample: 1 lead_preview + 6 sounds + 5 reels = 12 jobs
    assert cached == 12 and missed == 0, (cached, missed, notes)
    lead = rewritten["big_one"]["lead_preview"]["image_url"]
    assert lead.startswith("/api/trends/thumb/2026-07-13/"), lead
    for s in rewritten["tiktok_sounds"]:
        assert s["thumbnail_url"].startswith("/api/trends/thumb/2026-07-13/")
    for r in rewritten["instagram"]["reels"]:
        assert r["thumbnail_url"].startswith("/api/trends/thumb/2026-07-13/")
    files = list((THUMBS / "2026-07-13").glob("*.png"))
    # 12 jobs but the lead preview URL duplicates sound #5's -> 11 unique files
    assert len(files) == 11, len(files)
    # the ORIGINAL payload was not mutated
    assert SAMPLE["big_one"]["lead_preview"]["image_url"].startswith("https://")
    # video/reel links are NEVER rewritten (image URLs only — Slice C ask #1)
    assert rewritten["tiktok_sounds"][0]["video_url"].startswith("https://www.tiktok.com/")


def test_thumb_miss_keeps_original_url():
    import shutil
    shutil.rmtree(THUMBS / "2026-07-13", ignore_errors=True)  # isolate from other tests
    rewritten, cached, missed, notes = tm.cache_thumbs(SAMPLE, "2026-07-13",
                                                       thumbs_dir=THUMBS, fetch=fetch_none)
    assert cached == 0 and missed == 12
    assert rewritten["big_one"]["lead_preview"]["image_url"].startswith("https://")
    assert len(notes) == 12 and all("thumb miss" in n for n in notes)


def test_reingest_reuses_disk_cache_instead_of_regressing():
    # Day ingests with live URLs -> cached. Hours later a correction re-ingests
    # after the signed URLs EXPIRED: the on-disk bytes must be reused, never
    # regressed back to dead CDN links.
    import shutil
    shutil.rmtree(THUMBS / "2026-07-13", ignore_errors=True)
    _, cached1, _, _ = tm.cache_thumbs(SAMPLE, "2026-07-13", thumbs_dir=THUMBS, fetch=fetch_ok)
    assert cached1 == 12
    rewritten, cached2, missed2, _ = tm.cache_thumbs(SAMPLE, "2026-07-13",
                                                     thumbs_dir=THUMBS, fetch=fetch_none)
    assert cached2 == 12 and missed2 == 0, (cached2, missed2)  # all reused from disk
    assert rewritten["big_one"]["lead_preview"]["image_url"].startswith("/api/trends/thumb/")


def test_additive_image_fields_are_cached_too():
    # An additive v1 section growing a thumbnail_url must be cached like the
    # documented three families — expiring URLs must never ship uncounted.
    import shutil
    shutil.rmtree(THUMBS / "2026-07-13", ignore_errors=True)
    p = sample()
    p["x_trends"][0]["thumbnail_url"] = "https://p16-sign.example/novel-section.webp"
    rewritten, cached, missed, _ = tm.cache_thumbs(p, "2026-07-13",
                                                   thumbs_dir=THUMBS, fetch=fetch_ok)
    assert cached == 13 and missed == 0
    assert rewritten["x_trends"][0]["thumbnail_url"].startswith("/api/trends/thumb/2026-07-13/")


# --------------------------------------------------------------------------- #
# Reconciliation: THE ORDERING PIN
# --------------------------------------------------------------------------- #
def test_adapter_prefix_sorts_before_manual_prefix():
    # The sweep is sorted()-by-name, last-file-wins per report_date. The manual
    # prefix MUST therefore sort AFTER the adapter prefix. If this assert ever
    # fires you are renaming a landed-file prefix: update ingest/trend_mirror.py's
    # docstring and the reconciliation rules in the same commit.
    a = f"{tm.ADAPTER_PREFIX}2026-07-13.json"
    m = f"{tm.MANUAL_PREFIX}2026-07-13.json"
    assert sorted([m, a]) == [a, m]


def test_manual_drop_beats_adapter_in_the_sweep():
    DROP.mkdir(parents=True, exist_ok=True)
    contract, _ = tm.derive_contract(sample())
    outcome, path = tm.write_adapter_file(contract, drop_dir=DROP)
    assert outcome == "written" and path.name == "auto_trend_report_2026-07-13.json"

    manual = {"schema_version": 1, "report_date": "2026-07-13", "quiet_day": False,
              "briefs": [], "unmatched_trends": [
                  {"id": "hand-curated-cluster", "trend_name": "Hand Curated",
                   "platforms": ["x"], "evidence_links": []}]}
    (DROP / "trend_report_2026-07-13.json").write_text(json.dumps(manual), encoding="utf-8")

    reports, _stats = tr.build_reports(DROP)
    _report, items = reports["2026-07-13"]
    ids = {i["trend_id"] for i in items}
    assert ids == {"hand-curated-cluster"}, ids  # the manual drop won

    for f in DROP.glob("*.json"):
        f.unlink()


def test_adapter_skips_when_manual_file_exists():
    DROP.mkdir(parents=True, exist_ok=True)
    (DROP / "trend_report_2026-07-13.json").write_text("{}", encoding="utf-8")
    contract, _ = tm.derive_contract(sample())
    outcome, path = tm.write_adapter_file(contract, drop_dir=DROP)
    assert outcome == "skipped_manual_present" and path is None
    assert not (DROP / "auto_trend_report_2026-07-13.json").exists()
    (DROP / "trend_report_2026-07-13.json").unlink()


def test_any_non_adapter_file_beats_the_adapter_regardless_of_name():
    # The precedence rule is STRUCTURAL (adapter files yield in iter_payloads'
    # sort key), not alphabetical: even a hand-dropped file whose name sorts
    # BEFORE auto_trend_report_* must win its date.
    DROP.mkdir(parents=True, exist_ok=True)
    contract, _ = tm.derive_contract(sample())
    tm.write_adapter_file(contract, drop_dir=DROP)
    hand = {"schema_version": 1, "report_date": "2026-07-13", "quiet_day": False,
            "briefs": [], "unmatched_trends": [
                {"id": "analyst-cluster", "trend_name": "Analyst Cluster",
                 "platforms": ["x"], "evidence_links": []}]}
    # 'analyst_fix_…' sorts BEFORE 'auto_trend_report_…' — the old alphabetic
    # accident would have let the adapter win here.
    (DROP / "analyst_fix_2026-07-13.json").write_text(json.dumps(hand), encoding="utf-8")
    reports, _stats = tr.build_reports(DROP)
    _report, items = reports["2026-07-13"]
    assert {i["trend_id"] for i in items} == {"analyst-cluster"}
    for f in DROP.glob("*.json"):
        f.unlink()


def test_empty_correction_supersedes_the_earlier_auto_file():
    # A same-day correction that derives ZERO trends must retract the earlier
    # derivation: the auto file is rewritten empty and the sweep empties the
    # day's items — never keeps re-landing a disowned derivation.
    DROP.mkdir(parents=True, exist_ok=True)
    conn = fresh_conn()
    try:
        r1 = tm.ingest_bytes(SAMPLE_BYTES, "report-2026-07-13.json", conn,
                             source_modified_time="t1", thumbs_dir=THUMBS,
                             drop_dir=DROP, fetch=fetch_none)
        assert r1["adapter_outcome"] == "written" and r1["adapted_trends"] == 17
        assert tr.run(drop_dir=DROP, only_dates={"2026-07-13"}) == 0
        n1 = conn.execute("SELECT COUNT(*) FROM trend_report_items "
                          "WHERE report_date='2026-07-13'").fetchone()[0]
        assert n1 == 17

        drifted = sample()  # x_trends/hashtags/pillars all shape-drifted -> derives 0
        drifted["tiktok_hashtags"] = [{"tag_renamed": "#x"}]
        drifted["x_trends"] = [{"cluster": "y"}]
        drifted["big_one"] = {"title": "t", "summary": "s", "pillars": [], "breaking": []}
        drifted["instagram"] = {"reels": [], "divergences": []}
        r2 = tm.ingest_bytes(json.dumps(drifted).encode("utf-8"), "report-2026-07-13.json",
                             conn, source_modified_time="t2", thumbs_dir=THUMBS,
                             drop_dir=DROP, fetch=fetch_none)
        assert r2["adapter_outcome"] == "written" and r2["adapted_trends"] == 0
        assert any("EMPTY on a non-quiet day" in n for n in r2["notes"]), r2["notes"]
        assert tr.run(drop_dir=DROP, only_dates={"2026-07-13"}) == 0
        n2 = conn.execute("SELECT COUNT(*) FROM trend_report_items "
                          "WHERE report_date='2026-07-13'").fetchone()[0]
        assert n2 == 0, n2  # the retraction landed
    finally:
        conn.execute("DELETE FROM trend_report_items")
        conn.execute("DELETE FROM trend_reports")
        conn.execute("DELETE FROM trend_report_mirror")
        conn.commit()
        conn.close()
    for f in DROP.glob("*.json"):
        f.unlink()


def test_batch_backfill_adopts_ids_across_its_own_days():
    # THE 7/13->7/14 rename, as a batch: day 2's 'Sam Neill' must adopt day 1's
    # 'sam-neill-jurassic-park' even when both days land in ONE --sweep run —
    # the per-file scoped sweep lands day 1's items before day 2 derives.
    MIRROR.mkdir(parents=True, exist_ok=True)
    d1 = sample(report_date="2026-07-01")
    d1["x_trends"] = [{"name": "Sam Neill / Jurassic Park", "url": "https://x.com/s",
                       "category": "breaking", "note": "day one"}]
    d1["tiktok_hashtags"], d1["big_one"] = [], {}
    d1["instagram"] = {"reels": [], "divergences": []}
    d2 = sample(report_date="2026-07-02")
    d2["x_trends"] = [{"name": "Sam Neill", "url": "https://x.com/s",
                       "category": "breaking", "note": "day two, renamed"}]
    d2["tiktok_hashtags"], d2["big_one"] = [], {}
    d2["instagram"] = {"reels": [], "divergences": []}
    (MIRROR / "report-2026-07-01.json").write_text(json.dumps(d1), encoding="utf-8")
    (MIRROR / "report-2026-07-02.json").write_text(json.dumps(d2), encoding="utf-8")

    conn = fresh_conn()
    try:
        rc, receipts = tm.sweep_dir(MIRROR, fetch=fetch_none, thumbs_dir=THUMBS,
                                    drop_dir=DROP)
        assert rc == 0 and all(r["ok"] for r in receipts), receipts
        ids_d2 = {r[0] for r in conn.execute(
            "SELECT trend_id FROM trend_report_items WHERE report_date='2026-07-02'")}
        assert ids_d2 == {"sam-neill-jurassic-park"}, ids_d2  # adopted, not fragmented
    finally:
        conn.execute("DELETE FROM trend_report_items")
        conn.execute("DELETE FROM trend_reports")
        conn.execute("DELETE FROM trend_report_mirror")
        conn.commit()
        conn.close()
    for f in list(MIRROR.glob("*.json")) + list(DROP.glob("*.json")):
        f.unlink()


def test_adapter_staging_leaves_no_leftovers():
    DROP.mkdir(parents=True, exist_ok=True)
    contract, _ = tm.derive_contract(sample())
    tm.write_adapter_file(contract, drop_dir=DROP)
    leftovers = [p.name for p in DROP.iterdir() if p.name.startswith(".staging_")]
    assert leftovers == [], leftovers
    for f in DROP.glob("*.json"):
        f.unlink()


# --------------------------------------------------------------------------- #
# Ingest end-to-end (mirror row + adapter + contract sweep)
# --------------------------------------------------------------------------- #
def test_ingest_end_to_end_and_idempotency():
    MIRROR.mkdir(parents=True, exist_ok=True)
    mf = MIRROR / "report-2026-07-13.json"
    mf.write_bytes(SAMPLE_BYTES)

    rc, receipts = tm.run_paths([mf], fetch=fetch_ok, thumbs_dir=THUMBS, drop_dir=DROP)
    assert rc == 0 and len(receipts) == 1
    r = receipts[0]
    assert r["ok"] and r["adapter_outcome"] == "written" and r["adapted_trends"] == 17
    assert r["thumbs_cached"] == 12 and r["thumbs_missed"] == 0

    conn = fresh_conn()
    try:
        row = conn.execute("SELECT * FROM trend_report_mirror WHERE report_date='2026-07-13'").fetchone()
        assert row is not None and row["schema_version"] == 1
        stored = json.loads(row["payload"])
        assert stored["big_one"]["lead_preview"]["image_url"].startswith("/api/trends/thumb/")
        # keywords[]-style unknown fields survive storage verbatim
        assert stored["preview_note"] == SAMPLE["preview_note"]

        # the contract sweep landed the adapter's items
        ids = {x["trend_id"] for x in conn.execute(
            "SELECT trend_id FROM trend_report_items WHERE report_date='2026-07-13'")}
        assert "kai-cenat-streamer-university-2026" in ids and len(ids) == 17, ids

        # second run, unchanged file -> already-current, nothing re-done
        rc2, receipts2 = tm.run_paths([mf], fetch=fetch_none, thumbs_dir=THUMBS, drop_dir=DROP)
        assert rc2 == 0 and receipts2[0].get("skipped") == "already-current"

        # a same-day CORRECTION (new bytes) re-ingests
        corrected = sample()
        corrected["meta"]["headline"] = "corrected headline"
        mf.write_bytes(json.dumps(corrected, ensure_ascii=False).encode("utf-8"))
        rc3, receipts3 = tm.run_paths([mf], fetch=fetch_none, thumbs_dir=THUMBS, drop_dir=DROP)
        assert rc3 == 0 and receipts3[0]["ok"] and "skipped" not in receipts3[0]
        row2 = conn.execute("SELECT payload FROM trend_report_mirror WHERE report_date='2026-07-13'").fetchone()
        assert json.loads(row2["payload"])["meta"]["headline"] == "corrected headline"
    finally:
        conn.execute("DELETE FROM trend_report_items")
        conn.execute("DELETE FROM trend_reports")
        conn.execute("DELETE FROM trend_report_mirror")
        conn.commit()
        conn.close()
    for f in DROP.glob("*.json"):
        f.unlink()
    mf.unlink()


def test_refusals_are_receipts_not_crashes():
    conn = fresh_conn()
    try:
        r = tm.ingest_bytes(b"not json", "junk.json", conn)
        assert not r["ok"] and "not valid UTF-8 JSON" in r["errors"][0]

        too_new = max(tm.KNOWN_MIRROR_VERSIONS) + 1
        blob = json.dumps(sample(schema_version=too_new)).encode("utf-8")
        r2 = tm.ingest_bytes(blob, "too-new.json", conn)
        assert not r2["ok"] and r2.get("refused_version") == too_new
        n = conn.execute("SELECT COUNT(*) FROM trend_report_mirror").fetchone()[0]
        assert n == 0  # refused payloads never land
    finally:
        conn.close()


def test_sweep_dir_skips_foreign_names_and_refuses_junk_honestly():
    MIRROR.mkdir(parents=True, exist_ok=True)
    (MIRROR / "notes.json").write_text("{}", encoding="utf-8")          # not report-*.json -> skipped
    (MIRROR / "report-2026-13-99.json").write_text("{}", encoding="utf-8")  # date-shaped junk -> refused, visibly
    rc, receipts = tm.sweep_dir(MIRROR, dry_run=True)
    assert rc == 0 and len(receipts) == 1, receipts
    assert not receipts[0]["ok"] and receipts[0]["source_file"] == "report-2026-13-99.json"
    (MIRROR / "notes.json").unlink()
    (MIRROR / "report-2026-13-99.json").unlink()


def main() -> int:
    tests = [
        test_sample_validates,
        test_wrong_schema_refused,
        test_higher_version_refused_and_flagged,
        test_v2_accepted_with_linkedin_and_founder_radar_present,
        test_v2_missing_new_sections_refused_by_name,
        test_v2_inner_fields_are_never_validated,
        test_v3_accepted_with_today_news_and_topic_watch_present,
        test_v3_missing_new_sections_refused_by_name,
        test_v3_inner_fields_are_never_validated,
        test_v1_fixture_validation_is_unaffected_by_v2_support,
        test_no_stale_schema_version_guard_anywhere_in_the_live_bundle,
        test_missing_section_refused,
        test_bad_dates_refused,
        test_quiet_day_with_empty_sections_is_valid,
        test_kebab_ids,
        test_momentum_vocabulary_matches_plays,
        test_non_latin_trends_flow_and_emoji_only_is_visible,
        test_momentum_mapping,
        test_derivation_on_the_real_sample,
        test_breaking_without_counterpart_is_logged_not_emitted,
        test_shape_drift_is_named_in_the_notes,
        test_keywords_survive_a_cross_section_merge,
        test_keywords_ride_along,
        test_duplicate_id_across_sections_merges,
        test_contract_payload_passes_the_contract_validator,
        test_adoption_takes_the_handcurated_id,
        test_adoption_never_rewrites_a_candidate_with_its_own_history,
        test_adoption_ambiguity_keeps_mechanical_ids,
        test_adoption_lookback_window_is_bounded,
        test_thumbs_cached_and_urls_rewritten,
        test_thumb_miss_keeps_original_url,
        test_reingest_reuses_disk_cache_instead_of_regressing,
        test_additive_image_fields_are_cached_too,
        test_adapter_prefix_sorts_before_manual_prefix,
        test_manual_drop_beats_adapter_in_the_sweep,
        test_adapter_skips_when_manual_file_exists,
        test_any_non_adapter_file_beats_the_adapter_regardless_of_name,
        test_empty_correction_supersedes_the_earlier_auto_file,
        test_batch_backfill_adopts_ids_across_its_own_days,
        test_adapter_staging_leaves_no_leftovers,
        test_ingest_end_to_end_and_idempotency,
        test_refusals_are_receipts_not_crashes,
        test_sweep_dir_skips_foreign_names_and_refuses_junk_honestly,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  PASS: {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
