"""The Gate 3 re-key plan, rendered — READ-ONLY (ingest/rekey_to_air.plan).

What the operator reads before AIR_REKEY_ENABLED is set: how many Sprout-held keys
become A.I.R. identities, how many merge into an A.I.R. row already held under another
key, and — the number that gates Gate 4 — how many ticket-linked posts A.I.R. does NOT
hold (`gap_linked`, listed). Also the ingest's cross-platform duplicate link rows.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI, HTTPException, Query

SAMPLES = 50


def attach(app: FastAPI, db_conn: Callable) -> None:
    @app.get("/api/diag/rekey-plan")
    def rekey_plan(samples: int = Query(SAMPLES, ge=0, le=500)) -> dict:
        from ingest import rekey_to_air as RK  # noqa: PLC0415 — psycopg2 path, request-time only

        dsn = RK._dsn()  # noqa: SLF001
        if not dsn:
            raise HTTPException(status_code=503, detail="AIR_DATABASE_URL not set")
        key_map = RK.air_key_map(RK._fetch_posts(dsn, RK.DEFAULT_SINCE))  # noqa: SLF001
        with db_conn() as conn:
            p = RK.plan(conn, key_map)
        return {
            "READ_ONLY": "the plan; nothing is written until AIR_REKEY_ENABLED and a sync of 'rekey_to_air'",
            "air_keys": len(key_map),
            "summary": p["summary"],
            "gap_linked": p["gap_linked"][:samples],
            "gap_unlinked_sample": p["gap_unlinked"][:samples],
            "clickup_dupes_sample": p["clickup_dupes"][:samples],
            "rekey_sample": p["rekey"][:10],
            "merge_sample": p["merge"][:10],
        }
