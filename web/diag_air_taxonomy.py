"""A.I.R.'s live Portfolio->Brand->Handle matrix, as Pulse sees it — READ-ONLY.

The question this answers: is the dashboard's tiering actually coming from
A.I.R. right now, or from a cache, or from the bootstrap seed? That is not
something to deduce from whether the numbers look plausible — a seeded answer
and a live answer look identical until the day A.I.R. changes something.

`?force=1` bypasses the TTL and re-reads A.I.R., which is also how you confirm
the token + Cloudflare service-token wiring after a variable change.
`?handles=1` additionally pulls A.I.R.'s handle roster and reports how Pulse's
own channel names line up with it — the Gate-4 reconciliation view, computed
from A.I.R.'s answer instead of a checked-in CSV.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, Query


def attach(app: FastAPI, db_conn: Callable) -> None:
    @app.get("/api/diag/air-taxonomy")
    def air_taxonomy_diag(force: bool = Query(False), handles: bool = Query(False)) -> dict:
        from web import air_taxonomy as AT  # noqa: PLC0415 — requests dep, request-time only

        if force:
            AT.brands(force=True)
        out: dict = {
            "READ_ONLY": "reads A.I.R.'s /api/internal/brands + /api/internal/handles; writes nothing",
            "taxonomy": AT.status(),
        }
        if not handles:
            return out

        # A.I.R.'s handle roster, and what Pulse's own posts call those channels.
        try:
            body = AT._get(AT.HANDLES_PATH)  # noqa: SLF001
            rows = body.get("handles") or []
        except Exception as exc:  # noqa: BLE001
            out["handles"] = {"error": f"{type(exc).__name__}: {exc}"}
            return out

        # A.I.R. speaks Sprout network types; Pulse speaks platform names.
        TYPE_TO_PLATFORM = {
            "facebook": "facebook", "fb_instagram_account": "instagram",
            "tiktok": "tiktok", "youtube": "youtube", "threads": "threads",
            "twitter": "x", "linkedin": "linkedin",
        }
        air_by_sprout: dict = {}
        by_brand: dict = {}
        for r in rows:
            plat = TYPE_TO_PLATFORM.get(r.get("type") or "")
            if not plat:
                continue
            sid = str(r.get("sprout_id") or "").strip()
            if sid:
                air_by_sprout[sid] = {"platform": plat, "handle": r.get("handle"),
                                      "brand": r.get("category"), "native_id": r.get("native_id")}
            by_brand[r.get("category") or "?"] = by_brand.get(r.get("category") or "?", 0) + 1

        with db_conn() as conn:
            vd = conn.execute(
                "SELECT platform, handle, brand, COUNT(*) AS posts FROM posts "
                "WHERE handle IS NOT NULL GROUP BY platform, handle, brand"
            ).fetchall()
        with_brand = sum(1 for r in vd if r["brand"])
        out["handles"] = {
            "air_handles": len(rows),
            "air_handles_with_sprout_id": len(air_by_sprout),
            "air_handles_by_brand": dict(sorted(by_brand.items(), key=lambda kv: -kv[1])),
            "pulse_channels": len(vd),
            "pulse_channels_with_air_brand": with_brand,
            "pulse_channels_without_air_brand": len(vd) - with_brand,
            "note": ("A channel without an A.I.R. brand is a row the replica has not "
                     "reached — not necessarily a handle A.I.R. lacks. Match on the "
                     "Sprout profile id, never on the display name."),
        }
        return out
