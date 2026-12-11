"""Tests for the Weekly Performance Update slide (slide 8) — web/deck_summary.

No network, no pytest. Run:
    ./.venv/bin/python tests/web/test_deck_summary.py

The summary panels are reconstructed from the EXISTING deck payload (deck["wow"] + the followers
block) — no new compute. Covers:
  1. summary_metrics pulls the four metrics; a metric a platform doesn't report (avail) or that is a
     DATA GAP (current week sums to 0 — sparse FB reach / YT impressions) is OMITTED (None), never 0.
  2. The renderers produce valid PNGs; an empty metric bar -> None.
  3. resolve_summary_cards maps only the slots it can draw; inject replaceImages those and DELETES
     the rest (never leaves a stale Sprout screenshot for a metric we couldn't reconstruct).
  4. The wow_reach TEXT token degrades to the em-dash no-data blank on a sparse-FB
     0-reach week (no false -100%, and no trailing-colon orphan around an empty value).
  5. temp Drive files cleaned; master never referenced.
"""
from __future__ import annotations

import io
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from web import deck_summary as ds  # noqa: E402
from web import deck_generate as dg  # noqa: E402

ALL_AVAIL = {"reach": True, "impressions": True, "interactions": True, "views": True}


def _deck(*, followers=None, reach=None, impressions=None, interactions=None, avail=None):
    """A minimal deck payload carrying only what summary_metrics / build_token_values read."""
    def block(cur, pct):
        return {"current": cur, "prior": None, "delta": None, "pct": pct}
    return {
        "platform_label": "Instagram", "week_start": "2026-06-15", "week_end": "2026-06-21",
        "prev_week_start": "2026-06-08", "prev_week_end": "2026-06-14",
        "title": {"followers": followers},
        "available_metrics": avail if avail is not None else ALL_AVAIL,
        "wow": {
            "followers": block(followers, 1.5) if followers else None,
            "reach": block(reach, -55.4),
            "impressions": block(impressions, -18.9),
            "interactions": block(interactions, -40.7),
        },
    }


# --------------------------------------------------------------------------- #
def test_summary_metrics_full():
    m = ds.summary_metrics(_deck(followers=11_700_000, reach=8_760_029,
                                 impressions=15_072_706, interactions=346_633))
    assert m["followers"]["value"] == 11_700_000 and m["followers"]["label"] == "Followers", m
    assert m["reach"]["value"] == 8_760_029 and m["reach"]["label"] == "Accounts Reached", m
    assert m["views"]["value"] == 15_072_706 and m["views"]["label"] == "Views (Impressions)", m
    assert m["interactions"]["value"] == 346_633, m
    print("  ok: all four summary metrics pulled off the deck payload with the right labels")


def test_reach_gap_omitted():
    # FB-style: the platform reports reach (avail) but the week sums to 0 -> a DATA GAP -> None.
    m = ds.summary_metrics(_deck(followers=7_900_000, reach=0,
                                 impressions=21_140_529, interactions=979_780))
    assert m["reach"] is None, "a 0-reach week (reach reported) is a gap -> omitted, never 0"
    assert m["views"]["value"] == 21_140_529 and m["followers"]["value"] == 7_900_000, m
    print("  ok: FB sparse reach (0 with reach reported) omitted as a data gap")


def test_unreported_metric_omitted():
    # YT-style: impressions not reported -> Views (Impressions) omitted; reach not reported -> omitted.
    m = ds.summary_metrics(_deck(followers=4_820_000, reach=0, impressions=0, interactions=21_387,
                                 avail={"reach": False, "impressions": False, "interactions": True}))
    assert m["views"] is None and m["reach"] is None, "unreported metrics omitted (not zeroed)"
    assert m["interactions"]["value"] == 21_387 and m["followers"]["value"] == 4_820_000, m
    print("  ok: YouTube omits Views(Impressions) + Accounts Reached (unreported)")


def test_renderers_png_and_empty_bar():
    from PIL import Image  # noqa: PLC0415
    bar = ds.render_metric_bar([{"label": "Views", "value": 15_000_000, "pct": -18.9},
                                {"label": "Interactions", "value": 347_000, "pct": -40.7}])
    spot = ds.render_spotlight({"label": "Followers", "value": 11_700_000, "pct": 0.13})
    for png in (bar, spot):
        assert png and len(png) > 1000, "renderer must produce real PNG bytes"
        Image.open(io.BytesIO(png)).verify()
    assert ds.render_metric_bar([]) is None, "an empty metric bar -> None (slot then deleted)"
    assert ds.render_metric_bar([None, None]) is None, "all-None bar -> None"
    print("  ok: bar + spotlight render valid PNGs; an empty bar returns None")


def test_resolve_maps_present_slots():
    cards = ds.resolve_summary_cards(_deck(followers=11_700_000, reach=8_760_029,
                                           impressions=15_072_706, interactions=346_633))
    assert set(cards) == {ds.BAR_SLOT, ds.FOLLOWERS_SLOT, ds.REACH_SLOT}, set(cards)
    # FB reach gap -> the reach spotlight is absent from the resolved set
    fb = ds.resolve_summary_cards(_deck(followers=7_900_000, reach=0,
                                        impressions=21_140_529, interactions=979_780))
    assert ds.REACH_SLOT not in fb and ds.BAR_SLOT in fb and ds.FOLLOWERS_SLOT in fb, set(fb)
    print("  ok: resolve maps only drawable slots (FB reach-gap drops the reach spotlight)")


class FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload or {}, text

    def json(self):
        return self._p


class FakeSession:
    def __init__(self):
        self.calls: list = []
        self.deleted_files: list = []
        self._n = 0
        self._lock = threading.Lock()         # uploads now run concurrently -> unique ids safely

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if "upload/drive" in url:
            with self._lock:
                self._n += 1
                n = self._n
            return FakeResp(200, {"id": f"tmp{n}"})
        if "/permissions" in url:
            return FakeResp(200, {"id": "perm"})
        if ":batchUpdate" in url:
            return FakeResp(200, {"replies": [{} for _ in kw["json"]["requests"]]})
        return FakeResp(200, {})

    def delete(self, url, **kw):
        self.deleted_files.append(url.rstrip("/").split("/")[-1])
        return FakeResp(204)

    def replaced(self):
        out = {}
        for m, u, kw in self.calls:
            if m == "POST" and ":batchUpdate" in u:
                for r in kw["json"]["requests"]:
                    if "replaceImage" in r:
                        out[r["replaceImage"]["imageObjectId"]] = r["replaceImage"]["url"]
        return out

    def deleted_objs(self):
        out = []
        for m, u, kw in self.calls:
            if m == "POST" and ":batchUpdate" in u:
                for r in kw["json"]["requests"]:
                    if "deleteObject" in r:
                        out.append(r["deleteObject"]["objectId"])
        return out


def test_inject_replaces_present_deletes_absent():
    # FB: bar + followers fill; the reach spotlight (gap) is DELETED, never left as a stale shot.
    s = FakeSession()
    res = ds.inject_summary(s, "COPY_8", _deck(followers=7_900_000, reach=0,
                                               impressions=21_140_529, interactions=979_780))
    rep = s.replaced()
    assert ds.BAR_SLOT in rep and ds.FOLLOWERS_SLOT in rep, rep
    assert ds.REACH_SLOT in res["deleted"] and ds.REACH_SLOT not in res["filled"], res
    assert ds.REACH_SLOT in s.deleted_objs(), "the absent reach slot must be DELETED (no stale sample)"
    assert sorted(s.deleted_files) == ["tmp1", "tmp2"], f"both panel temps cleaned: {s.deleted_files}"
    print("  ok: inject fills present panels + DELETES the absent reach slot (no stale screenshot)")


def test_inject_master_never_referenced():
    s = FakeSession()
    ds.inject_summary(s, "COPY_8", _deck(followers=11_700_000, reach=8_760_029,
                                         impressions=15_072_706, interactions=346_633))
    for _m, url, _kw in s.calls:
        assert dg.MASTER_TEMPLATE_ID not in url, f"master referenced: {url}"
    print("  ok: summary injection only touches the copy; master never referenced")


def test_wow_reach_token_degrades_on_gap():
    # The text token must NOT show a false -100% when FB reach is a 0-sum gap.
    gap = dg.build_token_values(_deck(followers=7_900_000, reach=0,
                                      impressions=21_140_529, interactions=979_780))
    assert gap["wow_reach"] == "—", f"sparse-FB 0-reach -> the — no-data blank, got {gap['wow_reach']!r}"
    # a real reach week still shows its %
    real = dg.build_token_values(_deck(followers=11_700_000, reach=8_760_029,
                                       impressions=15_072_706, interactions=346_633))
    assert real["wow_reach"] == "-55.4%", f"real reach keeps its %, got {real['wow_reach']!r}"
    print("  ok: wow_reach degrades to blank on the FB reach gap; real weeks keep the %")


def main() -> int:
    tests = [
        test_summary_metrics_full,
        test_reach_gap_omitted,
        test_unreported_metric_omitted,
        test_renderers_png_and_empty_bar,
        test_resolve_maps_present_slots,
        test_inject_replaces_present_deletes_absent,
        test_inject_master_never_referenced,
        test_wow_reach_token_degrades_on_gap,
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
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
