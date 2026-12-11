"""Pure-function tests for web.api.post_key — the per-platform post-id matcher key.

No DB, no network. Run: ./.venv/bin/python tests/web/test_post_key.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from web.api import post_key  # noqa: E402


def eq(a, b, msg=""):
    assert a == b, f"{msg}: {a!r} != {b!r}"


def test_instagram_format_variants():
    code = "DZ6oMxcXFFE"
    for url in (
        f"https://www.instagram.com/p/{code}/",
        f"https://instagram.com/reel/{code}/",
        f"https://www.instagram.com/p/{code}/?igsh=MEN1m7Kc",
        f"https://www.instagram.com/reel/{code}/?hl=en",
        f"http://m.instagram.com/tv/{code}",
    ):
        eq(post_key(url), f"ig:{code}", url)
    print("  ok: instagram /p /reel /tv + query params -> one ig:<code> key")


def test_mixed_case_id_preserved_host_lowercased():
    # The id keeps its case (IG shortcodes are case-sensitive); ONLY the host is lowercased.
    k = post_key("HTTPS://WWW.INSTAGRAM.COM/p/DZ6oMxcXFFE/")
    eq(k, "ig:DZ6oMxcXFFE", "host lowercased, id case preserved")
    assert k != "ig:dy9zdgydnyy", "id must NOT be lowercased"
    print("  ok: mixed-case id preserved (ig:DZ6oMxcXFFE) while host is case-insensitive")


def test_youtube_format_variants():
    vid = "QFakeFak050"
    for url in (
        f"https://youtu.be/{vid}?si=Be8Ay8jU",
        f"https://www.youtube.com/watch?v={vid}",
        f"https://www.youtube.com/watch?v={vid}&t=10s",
        f"https://youtube.com/shorts/{vid}",
        f"https://www.youtube.com/embed/{vid}",
    ):
        eq(post_key(url), f"yt:{vid}", url)
    print("  ok: youtube youtu.be / watch?v= / shorts / embed -> one yt:<id> key")


def test_tiktok_x_threads():
    eq(post_key("https://www.tiktok.com/@founderhq/video/7599999999999999004"), "tt:7599999999999999004")
    eq(post_key("https://twitter.com/founderhq/status/1790000000000000001"), "x:1790000000000000001")
    eq(post_key("https://x.com/founderhq/status/1790000000000000001"), "x:1790000000000000001")
    eq(post_key("https://www.threads.net/@founderhq/post/C1wiqLFlyhr"), "th:C1wiqLFlyhr")
    print("  ok: tiktok /video, x|twitter /status, threads /post")


def test_facebook_story_shapes_one_key():
    # fb:p:<story_id> — the URL's page segment is a DIFFERENT id namespace per source
    # (Sprout permalink-space vs Graph native-space vs vanity), so every page segment
    # for one story id MUST collapse to the same key. The story id alone is the key.
    sid = "1899999999999002"
    for url in (
        f"https://www.facebook.com/649999999999006/posts/{sid}",       # permalink-space page id
        f"https://www.facebook.com/139999999999037/posts/{sid}",       # native-space page id
        f"https://www.facebook.com/founder/posts/{sid}",                  # vanity segment
        f"https://www.facebook.com/179999999999999022/posts/{sid}?substory_index=1667",
        f"https://m.facebook.com/story.php?story_fbid={sid}&id=119999999999024",
        f"https://www.facebook.com/permalink.php?story_fbid={sid}&id=678",
    ):
        eq(post_key(url), f"fb:p:{sid}", url)
    print("  ok: facebook /posts/ + numeric story_fbid forms -> one fb:p:<story_id> key")


def test_facebook_video_shapes_one_key_distinct_space():
    # fb:v:<video_id> — /reel/, /videos/ (plain + legacy titled-slug), and the desktop
    # watch-player query forms all carry video-space ids. A reel's video id NEVER
    # equals its story id (0/5,135 live), so the two spaces must never cross-join.
    vid = "3799999999999014"
    for url in (
        f"https://www.facebook.com/reel/{vid}/",
        f"https://www.facebook.com/reel/{vid}",
        f"https://www.facebook.com/249999999999010/videos/{vid}",
        f"https://www.facebook.com/FounderHQ/videos/marketing-wins/{vid}/",  # titled slug
        f"https://www.facebook.com/watch/?v={vid}",
        f"https://www.facebook.com/watch?v={vid}&t=10",
        f"https://www.facebook.com/video.php?v={vid}",
    ):
        eq(post_key(url), f"fb:v:{vid}", url)
    # v= is scoped to the watch/video.php endpoints — it must NOT key elsewhere
    eq(post_key(f"https://www.facebook.com/some/page?v={vid}"), None, "v= off-watch abstains")
    eq(post_key("https://www.facebook.com/watch/?v=pfbid0FakeFak057"), None, "non-numeric v=")
    n = "1899999999999002"
    assert post_key(f"https://www.facebook.com/reel/{n}/") != \
        post_key(f"https://www.facebook.com/x/posts/{n}"), \
        "video-space and story-space ids must NOT collide even when numerically equal"
    print("  ok: facebook /reel /videos -> fb:v:<id>, space-tagged apart from fb:p:")


def test_facebook_opaque_still_abstains():
    for url in (
        "https://www.facebook.com/founder/posts/pfbid0FakeFakeFakeFakeFakeFakeFakeFakeFakeFak053",
        "https://m.facebook.com/story.php?story_fbid=pfbid0FakeFakeFakeFakeFa056&id=119999999999024",
        "https://www.facebook.com/share/p/15EmU0CRDl/",
        "https://www.facebook.com/share/r/19bQGbC66c/",
        "https://www.facebook.com/photo/?fbid=1799999999999031&set=a.299999999999028",
        "https://fb.watch/GO5Tqt_Q3w/",
        "https://www.facebook.com/founderhq",
    ):
        eq(post_key(url), None, f"opaque facebook form must abstain: {url}")
    print("  ok: facebook opaque forms (pfbid / share slugs / photo fbid / fb.watch) -> None")


def test_linkedin_urn_spaces():
    """LinkedIn keys are SPACE-QUALIFIED, like Facebook's fb:p:/fb:v: split.

    One post carries different numeric ids as a ugcPost, a share and an activity.
    Collapsing them onto the bare digits would merge three disjoint id spaces and
    mint false credits, so each space keeps its own tag. Added 2026-08-20 after the
    A.I.R. coverage probe measured ALL 1,918 LinkedIn rows as unkeyable: post_key
    had no LinkedIn branch at all, so every LinkedIn ticket was structurally
    unlinkable (0 of 0 joined).
    """
    eq(post_key("https://linkedin.com/feed/update/urn:li:ugcPost:7699999999999999018"),
       "li:ugc:7699999999999999018", "ugcPost urn (our Sprout shape)")
    eq(post_key("https://linkedin.com/feed/update/urn:li:share:7499999999999999019"),
       "li:share:7499999999999999019", "share urn (our Sprout shape)")
    eq(post_key("https://www.linkedin.com/posts/founderprime_slug-activity-7399999999999999009-AbCd"),
       "li:activity:7399999999999999009", "public /posts/ share URL")
    eq(post_key("https://www.linkedin.com/feed/update/urn:li:activity:7399999999999999009"),
       "li:activity:7399999999999999009", "activity urn in feed form")

    # THE GUARD: the same trailing digits under different urn types must NOT collide.
    same_digits = "7000000000000000001"
    keys = {
        post_key(f"https://linkedin.com/feed/update/urn:li:ugcPost:{same_digits}"),
        post_key(f"https://linkedin.com/feed/update/urn:li:share:{same_digits}"),
        post_key(f"https://linkedin.com/feed/update/urn:li:activity:{same_digits}"),
    }
    eq(len(keys), 3, "three urn spaces with identical digits must yield three keys")

    # www./m. host normalisation applies to LinkedIn like every other platform.
    eq(post_key("https://www.linkedin.com/feed/update/urn:li:share:1"),
       post_key("https://linkedin.com/feed/update/urn:li:share:1"), "host prefix normalised")
    print("  ok: linkedin ugc/share/activity keyed in disjoint spaces")


def test_no_id_or_unknown_abstains():
    for url in (
        "https://www.instagram.com/founderhq/",        # profile, no /p/
        "https://vm.tiktok.com/ZMabc/",              # short link, no /video/<id>
        "https://www.linkedin.com/company/agency/",  # linkedin, but no post urn
        "https://example.com/p/whatever",            # unknown host
        "not a url", "", None,
    ):
        eq(post_key(url), None, f"must abstain: {url!r}")
    print("  ok: no extractable id / unknown host / junk -> None (no fuzzy fallback)")


def test_instagram_audio_page_abstains():
    # /reels/audio/<id> is an AUDIO page, not a post. It must NOT key to ig:audio (which
    # would false-collapse every reel that uses that audio into one bogus post). Hardened
    # after the comment-permalink dry-run found it across 10 tickets.
    for url in (
        "https://www.instagram.com/reels/audio/269999999999029?igsh=MHW8IRgo",
        "https://www.instagram.com/reels/audio/1699999999999032/?hl=en",
        "https://instagram.com/reels/audio/1699999999999033/",
    ):
        eq(post_key(url), None, f"audio page must abstain (not ig:audio): {url}")
    # a real reel/post on the SAME handle still keys normally
    eq(post_key("https://www.instagram.com/reel/DFakeFak042/"), "ig:DFakeFak042")
    print("  ok: /reels/audio/ abstains (not ig:audio); real reels still key")


def test_cross_platform_id_no_collision():
    # The same numeric id on TikTok vs X must NOT collide (platform-prefixed key).
    n = "1790000000000000001"
    assert post_key(f"https://tiktok.com/@u/video/{n}") != post_key(f"https://x.com/u/status/{n}")
    print("  ok: platform-prefixed keys prevent cross-platform id collision")


def test_threads_com_equals_net():
    # threads.com (current domain) and threads.net (legacy) share one post-id space:
    # both must produce the SAME th:<code> so a .com post matches a .net post.
    code = "DFakeFak047"
    eq(post_key(f"https://www.threads.net/@founderhq/post/{code}"), f"th:{code}", "legacy .net")
    eq(post_key(f"https://www.threads.com/@founderhq/post/{code}"), f"th:{code}", "current .com")
    # the SAME post on either domain collapses to one key (the whole point of the fix)
    assert post_key(f"https://www.threads.net/@a/post/{code}") == post_key(f"https://www.threads.com/@b/post/{code}")
    # query-string junk is stripped (real Sprout/Publer shape)
    eq(post_key("https://www.threads.com/@founderhq/post/DFakeFak049?xmt=AQG0&slof=1"), "th:DFakeFak049")
    # m. subdomain + /t/ short form still key; hyphen/underscore codes preserved
    eq(post_key("https://m.threads.com/t/DXUdqxEnG30"), "th:DXUdqxEnG30")
    eq(post_key("https://www.threads.com/@founderhq/post/DFakeFak048"), "th:DFakeFak048")
    print("  ok: threads.com == threads.net -> identical th:<code>; query stripped; .com/.net parity")


def main() -> int:
    tests = [
        test_instagram_format_variants,
        test_mixed_case_id_preserved_host_lowercased,
        test_youtube_format_variants,
        test_tiktok_x_threads,
        test_threads_com_equals_net,
        test_facebook_story_shapes_one_key,
        test_facebook_video_shapes_one_key_distinct_space,
        test_facebook_opaque_still_abstains,
        test_linkedin_urn_spaces,
        test_no_id_or_unknown_abstains,
        test_instagram_audio_page_abstains,
        test_cross_platform_id_no_collision,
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
