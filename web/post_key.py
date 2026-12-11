"""post_key — the permalink -> stable, platform-qualified id key.

Extracted from web/api.py (unchanged behaviour) so that db/db.py can register it
as a SQLite UDF during migration WITHOUT importing the web app: `web` is a
namespace package and this module pulls only `re` + `urlparse`, so importing it
costs nothing and creates no cycle. `web.api` re-exports the name, so every
existing `from web.api import post_key` keeps working.

THE INVARIANT: two URL formats for the SAME post must produce the SAME key, and
two different posts must NEVER produce the same key. Where a URL form cannot be
reduced to a canonical id, this ABSTAINS (returns None) rather than guessing —
a known miss beats a false credit. Ids from disjoint id spaces are tagged
(fb:p: vs fb:v:, li:ugc: vs li:share: vs li:activity:) so they can never
cross-join.
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlparse


def post_key(url: Optional[str]) -> Optional[str]:
    """Reduce a published-post URL to a stable, platform-qualified id key, so a ClickUp
    Live Link matches a Sprout permalink regardless of URL FORMAT.

    Returns "<platform>:<post_id>" or None. The SAME function runs on BOTH sides (as a
    SQLite UDF), so format variants collapse to one key:
      youtu.be/<id> == youtube.com/watch?v=<id> == youtube.com/shorts/<id>   -> yt:<id>
      instagram.com/p/<code> == instagram.com/reel/<code>  (+ ?igsh=/?hl=)   -> ig:<code>

    Platform is detected from the HOST (lowercased) — never a substring, so x.com can't
    false-trigger. The id's CASE IS PRESERVED (IG shortcodes / YT video ids are
    case-sensitive); only the host is lowercased. The key is platform-prefixed so a
    numeric TikTok id can't collide with a Twitter id.

    ABSTAINS (None) when no platform pattern matches or the id can't be extracted — there
    is NO fuzzy/substring fallback. Facebook keys ONLY its stable numeric shapes, in two
    space-qualified forms (fb:p:<story_id> / fb:v:<video_id> — a reel's video id never
    equals its story id, so the spaces must not cross-join); opaque FB forms (pfbid,
    /share/ slugs, photo fbids, fb.watch) still abstain: a known miss beats a false credit.
    """
    if not url:
        return None
    try:
        u = urlparse(url.strip())
    except (ValueError, TypeError):
        return None
    host = u.netloc.lower().split("@")[-1].split(":")[0]
    for prefix in ("www.", "m.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix):]
            break
    path, query = u.path or "", u.query or ""

    if host == "instagram.com":
        # /p/<code>, /reel/<code>, /tv/<code> are posts. BUT /reels/audio/<id> is an AUDIO
        # page (a music/original-audio listing), not a post — the regex would capture the
        # literal "audio" as a shortcode, false-keying many distinct reels to ig:audio. Real
        # shortcodes are 11-char base64-ish, never "audio", so abstain on it. (Hardened after
        # the comment-permalink dry-run surfaced /reels/audio/ across 10 tickets.)
        m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", path)
        if not m or m.group(1) == "audio":
            return None
        return f"ig:{m.group(1)}"
    if host == "youtube.com":
        m = re.search(r"(?:^|&)v=([A-Za-z0-9_-]{6,})", query)
        if m:
            return f"yt:{m.group(1)}"
        m = re.search(r"/(?:shorts|embed|live)/([A-Za-z0-9_-]{6,})", path)
        return f"yt:{m.group(1)}" if m else None
    if host == "youtu.be":
        seg = path.strip("/").split("/")[0] if path else ""
        return f"yt:{seg}" if seg else None
    if host == "tiktok.com":
        m = re.search(r"/video/(\d+)", path)
        return f"tt:{m.group(1)}" if m else None
    if host in ("twitter.com", "x.com"):
        m = re.search(r"/status/(\d+)", path)
        return f"x:{m.group(1)}" if m else None
    if host in ("threads.net", "threads.com"):  # threads.com is the live domain; .net is legacy — same post-id space
        m = re.search(r"/(?:post|t)/([A-Za-z0-9_-]+)", path)
        return f"th:{m.group(1)}" if m else None
    if host == "linkedin.com":
        # LinkedIn identifies one post under THREE urn types and they are NOT
        # interchangeable — the same content carries different numeric ids as a
        # ugcPost, a share, and an activity. So the key is space-qualified, exactly
        # like Facebook's fb:p:/fb:v: split: li:ugc:/li:share:/li:activity: never
        # cross-join. Keying on the trailing digits alone would silently merge three
        # id spaces and mint false credits.
        #   /feed/update/urn:li:ugcPost:<id>   -> li:ugc:<id>      (our Sprout shape)
        #   /feed/update/urn:li:share:<id>     -> li:share:<id>    (our Sprout shape)
        #   /posts/<slug>-activity-<id>-<hash> -> li:activity:<id> (public share URL)
        # A public /posts/ URL therefore does NOT join a Sprout ugcPost permalink —
        # they are genuinely different ids, and bridging them needs a LinkedIn API
        # resolve we do not have. That stays an honest abstain, not a guess.
        m = re.search(r"urn:li:(ugcPost|share|activity):(\d+)", path + "?" + query)
        if m:
            space = {"ugcPost": "ugc", "share": "share", "activity": "activity"}[m.group(1)]
            return f"li:{space}:{m.group(2)}"
        m = re.search(r"-activity-(\d+)-", path)
        if m:
            return f"li:activity:{m.group(1)}"
        return None
    if host == "facebook.com":
        # Facebook permalinks carry ids from TWO disjoint id spaces, so the key is
        # space-qualified — same-shape URLs join, cross-shape URLs can never false-join:
        #   fb:p:<story_id>   /<page-or-vanity>/posts/<story_id>, plus numeric
        #                     story_fbid= query forms (story.php / permalink.php).
        #                     The story id is the stable join key (it equals
        #                     native_post_id's post part on 4,352/4,352 live Sprout
        #                     rows); the URL's page segment is a DIFFERENT id
        #                     namespace than the Graph page id (0/4,352 match across
        #                     every page) and is NEVER part of the key.
        #   fb:v:<video_id>   /reel/<id> and /<page>/videos/<id>. A reel URL's video
        #                     id never equals its story id (0/5,135), hence the tag.
        # Opaque forms KEEP ABSTAINING: pfbid ids are non-canonical (Meta mints
        # multiple pfbid strings for one post — equality is not identity), /share/
        # slugs and fb.watch shortlinks need an HTTP resolve, photo fbids are a third
        # id space that joins nothing. A known miss beats a false credit.
        m = re.search(r"/posts/(\d+)", path)
        if m:
            return f"fb:p:{m.group(1)}"
        m = re.search(r"(?:^|&)story_fbid=(\d+)(?:&|$)", query)
        if m:
            return f"fb:p:{m.group(1)}"
        m = re.search(r"/reel/(\d+)", path)
        if m:
            return f"fb:v:{m.group(1)}"
        # /videos/<id> and the legacy titled form /videos/<title-slug>/<id>/ — the
        # optional slug group backtracks to zero on the plain form (keys unchanged).
        m = re.search(r"/videos/(?:[^/]+/)?(\d+)", path)
        if m:
            return f"fb:v:{m.group(1)}"
        # Desktop watch-player forms carry the same video-space id in the query.
        # Scoped to the watch/video.php endpoints so a v= on unrelated FB paths
        # can never false-key.
        if re.match(r"^/(?:watch/?|video\.php)$", path):
            m = re.search(r"(?:^|&)v=(\d+)(?:&|$)", query)
            if m:
                return f"fb:v:{m.group(1)}"
        return None
    # fb.watch (opaque shortlink), linkedin, and anything else -> abstain.
    return None


