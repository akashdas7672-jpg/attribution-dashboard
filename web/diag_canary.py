"""Token-gated canary surface for the scheduled check.

Thin on purpose: all logic lives in web/canary, server-side and persisted-free,
so if GitHub Actions has a bad hour the only consequence is a late check, never
lost state. Gated by CANARY_TOKEN; with no token configured the route does not
exist at all rather than answering openly.
"""
from __future__ import annotations

import hmac
import os

from fastapi import HTTPException, Request


def attach(app, db_conn) -> None:
    @app.get("/api/internal/canary")
    def canary(request: Request) -> dict:
        token = os.environ.get("CANARY_TOKEN") or ""
        if not token:
            raise HTTPException(status_code=404, detail="not found")
        got = request.headers.get("X-Canary-Token") or ""
        # compare_digest: a token check that leaks timing is still a token check,
        # but this one costs nothing to do properly.
        if not hmac.compare_digest(got, token):
            raise HTTPException(status_code=401, detail="bad token")
        from web import canary as C  # noqa: PLC0415

        with db_conn() as conn:
            return C.run(conn)
