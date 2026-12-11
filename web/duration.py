"""The ONE duration rule, and the master field map for every surface that carries one.

WHY THIS MODULE EXISTS
----------------------
Clip length is close to an identity — A.I.R. weights a +/-2s agreement at 0.10 for
FounderHQ (link_posts.py:204) — and it is the matcher's strongest NON-TEXT signal.
It is also the quantity most surfaces spell differently, so before 2026-09-26 the
same normalisation rule was implemented THREE times:

    ingest.air_posts.air_duration       float(raw), >0 else None
    matcher.ticket_adapter._num         float(raw), >0 else None   <- byte-identical
    ingest.drive.parse_duration_millis  float(raw)/1000, >0 else None

Three copies of one rule is the defect shape that produced four bugs in a single
day (DATA-STANDARDS rule 8, ONE RULE ONE PLACE): a fix lands in one copy and the
other two keep the old behaviour, and nothing fails loudly — the duration signal
just silently scores 0.0 and the matcher looks wired while contributing nothing.

MASTER FIELD MAP — every name this quantity travels under, and its unit
----------------------------------------------------------------------
Five spellings is not sloppiness: three of them are FOREIGN contracts we do not
get to rename. Stated once here so no caller has to re-derive it, and so a new
surface is added to a table instead of to a guess.

  SURFACE                              FIELD                  UNIT     NORMALISE WITH
  Google Drive files.get               videoMediaMetadata
                                        .durationMillis       millis   from_millis()
                                                              (a STRING: "42137")
  A.I.R. post_performance (Postgres)   duration_seconds       seconds  secs()
  A.I.R. served matcher payload        duration_seconds       seconds  secs()
  Pulse posts (ours)                 duration_secs          seconds  secs()
  Pulse content / tickets (ours)     drive_duration_secs    seconds  secs()

Two more spellings exist in this repo and are deliberately NOT in scope, because
they are different quantities in different subsystems — folding them in would be
the bug, not the fix:

  web/analyze.py, web/moment_pairs.py  duration_s             seconds  (Gemini/EDL
      media-analysis path: grounding cut points against media length, not matching)
  scripts/fetch_transcripts.py         duration_sec           seconds  (the
      transcript JSON file contract, validated by import_transcript_backfill.py)

AND ONE NEAR-MISS THAT MUST STAY SEPARATE
-----------------------------------------
`ingest.sprout._num` looks like the same function and is NOT: it KEEPS zero,
because zero followers or zero impressions is a real measurement. Duration drops
zero, because a zero-second clip does not exist and a zero means Drive or A.I.R.
does not know. Merging them would break zero-honesty on metrics in one direction
and invent false duration evidence in the other. Measured 2026-09-26, the two
columns agree on scale (ticket median 39.7s, post median 39.0s), which is the
check that proves no unit leak: a millis leak would show a 1000x split.

NULL IS NOT ZERO
----------------
Every function here returns None for absent, zero, negative and unparseable.
A.I.R. uses TWO sentinels that are not durations: the column defaults to 0
("never populated", db_adapter.py:1027) and the FB/TT backfills write -1 for
"probe attempted and failed" (backfill_fb_video_duration.py:580). Carrying either
through as a number is worse than carrying nothing, because the scorer's
duration_bonus treats a PRESENT value as evidence — two "zero-second" clips would
read as a perfect length match. Drive is the same story from the other end: it
populates durationMillis only after its own media processing completes and only
for recognised video mime types, so absent is the common case, not the error case.

Stdlib only, no imports from this project — a leaf both `ingest/` and `matcher/`
can import, which matters because those two packages import each other.
"""
from __future__ import annotations

from typing import Any, Optional

# --------------------------------------------------------------------------- #
# The rule
# --------------------------------------------------------------------------- #


def secs(raw: Any) -> Optional[float]:
    """A duration already in SECONDS -> positive float, or None.

    None for absent, empty, zero, negative and unparseable. See NULL IS NOT ZERO
    above for why zero and -1 must not survive.
    """
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def from_millis(raw: Any) -> Optional[float]:
    """A duration in MILLISECONDS -> positive float SECONDS, or None.

    Drive serialises `durationMillis` as a STRING ("42137"), so a naive read hands
    the matcher a str, `duration_bonus` degrades it to 0.0, and the signal appears
    wired while silently never firing. Converted here, once, at the boundary.
    """
    try:
        ms = float(raw)
    except (TypeError, ValueError):
        return None
    return secs(ms / 1000.0)


# --------------------------------------------------------------------------- #
# Why a probe found nothing — the vocabulary behind content.drive_probe_note
# --------------------------------------------------------------------------- #
# `drive_probed_at` records THAT a probe happened; without a reason beside it, a
# miss produced by broken code is indistinguishable from a genuine one. That cost
# real time on 2026-09-26: 393 tickets were stamped in a single run on 2026-08-24
# by a version that read only `source_drive_url` and could not resolve a folder
# link, and telling those 375 wrong misses apart from honest "this asset is a
# JPEG" misses required 30 live re-probes. With a note it is a GROUP BY.
#
# RECHECK_DAYS then re-probes everything eventually, so a wrong miss self-heals —
# but only after the window, and only if someone knows to look. The note is what
# makes it visible in the meantime.

MISS_NO_VIDEO_METADATA = "no_video_metadata"
"""Drive returned the file and it carries no durationMillis — a static image, a
Doc, or a video Drive has not finished processing. The honest, expected miss."""

MISS_FOLDER_NO_CHILD = "folder_no_child"
"""The asset link is a FOLDER and it contains no video child to probe. Measured
2026-09-26: 28 of 36 folder links encountered. Usually a stills-only folder."""

MISS_FOLDER_CHILD_NO_DURATION = "folder_child_no_duration"
"""The folder resolved to a video child, but Drive had no duration for THAT file.
Distinct from folder_no_child: the resolution worked, the probe still came back
empty, so the folder resolver is not what needs fixing."""

MISS_UNRESOLVABLE = "unresolvable"
"""No Drive file id could be derived from any of the three fields a ticket can
carry it in. Nothing was asked of Drive."""

HIT = "ok"
"""A duration was found. Stored so a row's note always says what happened, rather
than leaving 'no note' to mean either 'hit' or 'never probed'."""

MISS_HTTP_GONE = "http_gone"
"""Drive answered 404 (the file is deleted) or 403 (we will never be granted
access). Measured 2026-09-26: 67 of these across one full-corpus pass, and 4 rows
spun on them for five consecutive passes doing nothing -- because an error was
never stamped, so a PERMANENT failure was retried exactly like a transient one,
forever, every night.

The error/miss distinction was right; it was just too coarse. A 429 or a 5xx must
stay unstamped so it retries. A 404 is an ANSWER: this file will never have a
duration. It is stamped, so it leaves the pending set and stops costing a Drive
call per run."""


def http_error_is_permanent(error: str | None) -> bool:
    """True when a `get_file_duration_secs` error will never resolve on retry.

    404 = the file is gone. 403 = we lack access and a bounded background pass is
    not going to acquire it. Everything else -- 429, 5xx, timeouts, transport
    errors -- is transient by assumption, which is the safe default: a wrongly
    "transient" error costs one retry per RECHECK_DAYS, while a wrongly
    "permanent" one silently drops a ticket that would have resolved.
    """
    e = (error or "").strip().lower()
    return e in ("http_404", "http_403")


MISS_REASONS = (
    HIT,
    MISS_NO_VIDEO_METADATA,
    MISS_FOLDER_NO_CHILD,
    MISS_FOLDER_CHILD_NO_DURATION,
    MISS_UNRESOLVABLE,
    MISS_HTTP_GONE,
)
"""Every value `content.drive_probe_note` may hold. An HTTP error is NOT here on
purpose: an error leaves the row unstamped and un-noted so it retries, which is
the existing contract in drive_durations.run() and must not change — a transient
Drive failure recorded as a miss would exclude the ticket for RECHECK_DAYS."""
