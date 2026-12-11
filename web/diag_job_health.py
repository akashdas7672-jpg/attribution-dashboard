"""Read-only verdict on whether each sync phase is actually doing its job.

web/job_health holds the logic; this is the surface. Deliberately a diag route
like the other thirteen, not a new subsystem: one endpoint, no writes, no
scheduling of its own.
"""
from __future__ import annotations


def attach(app, db_conn) -> None:
    @app.get("/api/diag/job-health")
    def job_health() -> dict:
        """FAILED / STALE / EMPTY / OK / UNKNOWN per expected phase.

        EMPTY is the one worth reading: a phase that SUCCEEDED, is supposed to do
        work, and did zero. That state rendered as a clean success for months.
        """
        from web import job_health as JH  # noqa: PLC0415

        with db_conn() as conn:
            return JH.report(conn)
