"""Backup status — is there an off-site copy, and how old is it.

READ-ONLY. Same auth gate as every other /api route.

This endpoint exists because a backup you cannot see is a backup you will
assume. `/api/diag/backup` answers, from R2 itself rather than from any local
marker: is it configured, when did the newest one land, how big was it, and how
many are retained. `stale` is computed here so the answer is a verdict, not a
number the reader has to judge.
"""
from __future__ import annotations

from typing import Callable

from fastapi import FastAPI

STALE_AFTER_HOURS = 36.0


def attach(app: FastAPI, _db_conn: Callable | None = None) -> None:

    @app.get("/api/diag/backup")
    def backup_status() -> dict:
        """Off-site backup freshness, read live from R2."""
        from ingest import backup_r2  # noqa: PLC0415 — optional boto3 path

        st = backup_r2.status()
        age = st.get("age_hours")
        st["stale_after_hours"] = STALE_AFTER_HOURS
        # An unconfigured or unreadable backup is STALE, not unknown. Defaulting
        # a missing answer to "fine" is how a missing backup stays missing.
        st["stale"] = (
            not st["configured"]
            or bool(st.get("disabled"))
            or bool(st.get("error"))
            or age is None
            or age >= STALE_AFTER_HOURS
        )
        return st
