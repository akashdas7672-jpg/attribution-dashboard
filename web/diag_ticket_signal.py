"""What signal do the unlinked tickets actually carry? — READ-ONLY, no network.

THE QUESTION THIS ANSWERS
-------------------------
1,244 complete ClickUp tickets have no Live Link. 394 of them have an
A.I.R.-scored candidate; roughly 850 have none. "Why?" is the operator's
question, and it splits into two very different answers:

  * the ticket carried nothing to match ON — no hook text, no Drive asset, no
    date to window against. A matcher cannot help; the FIX IS UPSTREAM, in how
    the ticket is filled in.
  * the ticket was rich and still matched nothing. That is a matcher or a
    coverage problem, and it is the interesting population.

`/api/diag/suggest-preview` answers this exactly but calls A.I.R.'s matcher ONCE
PER TICKET, so it is network-bound — twelve tickets exceed a 45s budget. This
census is pure SQL over the same orphan query the suggestion pass uses, so it
runs in one pass and can cover every ticket.

WHAT IT CANNOT TELL YOU, AND SAYS SO. Whether A.I.R. found candidates and
admitted none is a scoring outcome and is NOT determinable here. This measures
the ticket's INPUT signal only. A ticket counted `rich` here can still have
matched nothing — that is the point of separating them.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, Query


def attach(app: FastAPI, db_conn: Callable) -> None:
    @app.get("/api/diag/ticket-signal")
    def ticket_signal(samples: int = Query(8, ge=0, le=50)) -> dict:
        from web import vocab  # noqa: PLC0415
        from ingest.title_candidates import matchable_orphans  # noqa: PLC0415
        from matcher import suggest_links as SL  # noqa: PLC0415

        with db_conn() as conn:
            rows = matchable_orphans(conn, vocab.SCOPE_PILOT)
            scored = {r[0] for r in conn.execute(
                "SELECT DISTINCT content_id FROM link_suggestions")}

            buckets: dict = {}
            fields: dict = {"hook": 0, "asset_file": 0, "asset_folder": 0,
                            "date": 0, "month": 0, "platform": 0, "tags": 0,
                            "duration": 0}
            rich_unscored: list = []
            for o in rows:
                hook = bool((SL._col(o, "title_hook") or "").strip())      # noqa: SLF001
                fid, _ = SL.asset_file_id(o)
                folder = bool(SL._col(o, "source_drive_url")) and not fid  # noqa: SLF001
                date = bool(SL._col(o, "date_done") or SL._col(o, "title_month"))  # noqa: SLF001
                plat = bool(SL._eff_platform(o))                           # noqa: SLF001
                fields["hook"] += hook
                fields["asset_file"] += bool(fid)
                fields["asset_folder"] += folder
                fields["date"] += date
                fields["month"] += bool(SL._col(o, "title_month"))         # noqa: SLF001
                fields["platform"] += plat
                fields["tags"] += bool(SL._col(o, "clickup_tags"))         # noqa: SLF001
                fields["duration"] += bool(SL._col(o, "drive_duration_secs"))  # noqa: SLF001

                # The two signals A.I.R. can actually score a draft on: TEXT and
                # an IMAGE. Everything else corroborates; neither of these and
                # there is nothing to match with.
                if not date:
                    b = "no_date_to_window"      # cannot even pick a candidate set
                elif hook and fid:
                    b = "rich_text_and_image"
                elif fid:
                    b = "image_only"
                elif hook:
                    b = "text_only"
                elif folder:
                    b = "folder_link_only"       # a Drive FOLDER has no poster frame
                else:
                    b = "barren"                 # no hook, no asset, nothing
                buckets[b] = buckets.get(b, 0) + 1

                cid = SL._col(o, "content_id")   # noqa: SLF001
                if b == "rich_text_and_image" and cid not in scored and len(rich_unscored) < samples:
                    rich_unscored.append({
                        "content_id": cid,
                        "title": (SL._col(o, "title") or "")[:90],          # noqa: SLF001
                        "platform": SL._eff_platform(o),                    # noqa: SLF001
                        "date": SL._col(o, "date_done"),                    # noqa: SLF001
                    })

        total = len(rows)
        return {
            "READ_ONLY": "pure SQL over the suggestion pass's own orphan query; "
                         "no A.I.R. call, nothing written",
            "scope": "complete tickets with no Live Link (vocab.SCOPE_PILOT)",
            "tickets": total,
            "with_a_scored_suggestion": sum(1 for o in rows
                                            if SL._col(o, "content_id") in scored),  # noqa: SLF001
            # The headline split: could a matcher ever have helped?
            "signal_buckets": dict(sorted(buckets.items(), key=lambda kv: -kv[1])),
            "field_presence": fields,
            # Tickets that carry BOTH signals and still have no suggestion — the
            # population worth investigating, as opposed to the barren ones.
            "rich_but_unscored_samples": rich_unscored,
            "note": ("This measures the ticket's INPUT signal. Whether A.I.R. found "
                     "candidates and admitted none is a scoring outcome and is not "
                     "determinable here — see /api/diag/suggest-preview for that, "
                     "which is network-bound and slow by nature."),
        }
