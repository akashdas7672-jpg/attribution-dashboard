"""Facebook weekly deck — its OWN route. `/api/deck?platform=facebook` is a live,
UI-reachable generic surface and stays byte-untouched; this deck is a second TYPE at
`/api/deck/facebook`, mirroring `web/deck_full_api.py`'s attach + deckjob pattern
(one registry, one status poll: GET /api/deck/generate/status).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import FastAPI, HTTPException, Query, Request


def _payload_summary(d: dict) -> dict:
    """The GET response: the deck as data. `hit_rate` rides along basis_pending — three
    variants, no side picked (spec S2 open question); the renderer prints none of them."""
    return {"week": d["week"], "week_start": d["week_start"], "week_end": d["week_end"],
            "platform": d["platform"], "asof": d["asof"], "counts": d["counts"],
            "unclassified": d["unclassified"], "hit_rate": d["hit_rate"],
            "crossings": {"cards": d["crossings"]["cards"],
                          "blind": d["crossings"]["blind"],
                          "pool": d["crossings"]["pool"]},
            "tokens": d["tokens"], "absent": d["absent"],
            "performers": {k: {b: [{kk: p.get(kk) for kk in
                                    ("post_id", "permalink", "date_label", "impressions",
                                     "reach", "likes", "shares")}
                                   for p in d["performers"][k][b]]
                               for b in ("top", "bottom")}
                           for k in ("video", "static")}}


def attach(app: FastAPI, db_conn: Callable) -> None:
    """Wire GET /api/deck/facebook + POST /api/deck/facebook/generate."""

    @app.get("/api/deck/facebook")
    def deck_facebook_preview(
        week: Optional[str] = Query(None, description="Sun–Sat ET week, e.g. 2026-W30 "
                                                      "(default: latest complete)"),
    ) -> dict[str, Any]:
        from web import deck_facebook as fb  # noqa: PLC0415
        from datetime import datetime  # noqa: PLC0415
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        wk = week or fb.fb_default_week(datetime.now(ZoneInfo("America/New_York")).date())
        try:
            with db_conn() as conn:
                return _payload_summary(fb.build_fb_week(conn, wk))
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — bad week label or sqlite -> clean 503
            raise HTTPException(status_code=503, detail=f"facebook deck unavailable: {exc}")

    @app.post("/api/deck/facebook/generate")
    def deck_facebook_generate(
        week: Optional[str] = Query(None, description="Sun–Sat ET week (default: latest "
                                                      "complete)"),
        request: Request = None,
    ) -> dict[str, Any]:
        """Async build (deckjob job_id + poll — the 524-proof pattern). Preflight failures
        are clean 503s BEFORE any job exists or any Drive file is created."""
        from web import api  # noqa: PLC0415 — request-time: no import cycle
        from ingest import drive  # noqa: PLC0415
        from web import deck_facebook as fb  # noqa: PLC0415
        from web import deck_facebook_render as fbr  # noqa: PLC0415
        from web import deckjob  # noqa: PLC0415
        from datetime import datetime  # noqa: PLC0415
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        template_id = fbr.configured_fb_template_id()
        if not template_id:
            raise HTTPException(status_code=503, detail="facebook deck generation not "
                                "configured: DECK_FB_TEMPLATE_ID is unset (see "
                                "docs/fb-deck-build-2026-08-02/token-map.md).")
        if template_id in fbr.SOURCE_DECK_IDS:
            raise HTTPException(status_code=503, detail="DECK_FB_TEMPLATE_ID is the team's "
                                "live source deck — refusing before any job exists.")
        if not drive.drive_available():
            raise HTTPException(status_code=503, detail="Google Slides auth unavailable on "
                                "this deployment (no write-capable token.json).")
        from web import deck_parent  # noqa: PLC0415
        if not deck_parent.configured_deck_parent_id():
            raise HTTPException(status_code=503, detail="facebook deck generation not "
                                "configured: DECK_PARENT_FOLDER_ID is unset — generated decks "
                                "are created in the shared team folder, never the OAuth "
                                "identity's My Drive root (see "
                                "docs/deck-folder-parent-2026-08-03/).")

        wk = week or fb.fb_default_week(datetime.now(ZoneInfo("America/New_York")).date())
        try:
            with db_conn() as conn:
                payload = fb.build_fb_week(conn, wk)
        except Exception as exc:  # noqa: BLE001 — before any Slides write: clean error
            raise HTTPException(status_code=503, detail=f"facebook deck assembly failed: {exc}")

        started_by = api._session_email(request) or "unknown"
        return deckjob.start(
            lambda: fbr.run_fb_render(payload, template_id),
            platform="facebook-deck", week=wk, started_by=started_by)
