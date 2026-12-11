"""Assign a post to a ClickUp ticket — the Posts browser's write.

THE DIRECTION THIS ADDS. The Review Queue and the suggestions surface both run
TICKET -> POST ("here is an unlinked ticket, which post is it?"). The Posts
browser runs the inverse: a human looking at a post that no ticket claims, who
knows which ticket it belongs to. Same end state, same field, opposite entrance.

NOTHING NEW IS WRITTEN HERE. Every moving part already exists and is imported,
not copied:

  claimed_by_other_ticket   web.review — the candidate-availability guard whose
                            own docstring says copying it into a second entrance
                            "is exactly the drift the live-link work exists to
                            remove". This IS a second entrance, so it calls it.
  set_live_link / verify    ingest.clickup_write — the write, then the READ-BACK.
                            The set response is not trusted; only the read is.
  record_accepted_link      web.writethrough — mirrors the published post row and
                            the link-state flip exactly as the next ingest would,
                            so the browser reflects the assignment immediately
                            instead of at the next sync.

REASSIGNMENT IS REFUSED, DELIBERATELY. If another ticket already claims the post
this returns 409 and NAMES that ticket. Re-pointing a post silently steals the
attribution the other ticket earned — `make_post_id` keys on the permalink and
the upsert's content_id is last-writer-wins, so ownership would oscillate on
every later sync. Moving a post between tickets is a two-step act (unlink, then
assign) on purpose: the destructive half should be chosen, not implied.

Behind require_writes() (WRITE_ENABLED) exactly like every other ClickUp write.
"""
from __future__ import annotations

from typing import Callable, Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel


class AssignInputs(BaseModel):
    post_id: str
    clickup_task_id: str


def attach(app: FastAPI, db_conn: Callable, require_writes: Callable,
           writes_enabled: Callable, session_email: Optional[Callable] = None) -> None:

    def _who(request) -> str:
        try:
            return (session_email(request) if session_email else None) or "anonymous"
        except Exception:      # noqa: BLE001 — an audit stamp never fails the write
            return "anonymous"

    @app.get("/api/posts/assign/targets")
    def assign_targets(q: str = "", limit: int = 20) -> dict:
        """Tickets a post can be assigned to: `complete`-ish tickets whose Live Link
        is still EMPTY. Searched by name, because that is what a human knows.

        Only unlinked tickets are offered — a ticket that already has a live post is
        not a target for a second one from this surface (that is the cross-posted
        case the Review Queue handles per-platform, with its own evidence)."""
        needle = f"%{(q or '').strip().lower()}%"
        with db_conn() as conn:
            rows = conn.execute(
                "SELECT c.content_id, c.clickup_task_id, c.title, c.clickup_status, c.clickup_url "
                "  FROM content c "
                " WHERE c.clickup_task_id IS NOT NULL "
                "   AND LOWER(COALESCE(c.title, '')) LIKE ? "
                "   AND NOT EXISTS (SELECT 1 FROM posts pk WHERE pk.content_id = c.content_id "
                "                     AND pk.source = 'clickup' AND pk.permalink IS NOT NULL) "
                " ORDER BY c.went_live_at DESC NULLS LAST, c.created_at DESC "
                " LIMIT ?", (needle, max(1, min(int(limit or 20), 50)))).fetchall()
        return {"count": len(rows), "rows": [dict(r) for r in rows]}

    @app.post("/api/posts/assign")
    def assign_post(inputs: AssignInputs, request: Request = None) -> dict:
        require_writes()
        with db_conn() as conn:
            post = conn.execute(
                "SELECT post_id, permalink, platform FROM posts WHERE post_id = ?",
                (inputs.post_id,)).fetchone()
            if not post:
                raise HTTPException(status_code=404, detail="post not found")
            if not post["permalink"]:
                raise HTTPException(status_code=422, detail=(
                    "this post has no permalink, so there is no URL to write into the "
                    "ticket's Live Link"))
            target = conn.execute(
                "SELECT content_id, clickup_task_id, title FROM content WHERE clickup_task_id = ?",
                (inputs.clickup_task_id,)).fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="ticket not found")

            # THE SHARED GUARD, not a local re-check.
            from web.review import claimed_by_other_ticket  # noqa: PLC0415
            err = claimed_by_other_ticket(conn, post["permalink"], target["content_id"])
            if err:
                raise HTTPException(status_code=409, detail=err)

        from ingest import clickup_write as cw  # noqa: PLC0415
        try:
            cfg = cw.load_write_config()
        except cw.WriteConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        client = cw.shared_client(cfg["token"])
        try:
            cw.set_live_link(client, target["clickup_task_id"], post["permalink"])
            verification = cw.verify_live_link(client, target["clickup_task_id"], post["permalink"])
        except Exception as exc:      # noqa: BLE001 — surface it; never swallow a failed write
            raise HTTPException(status_code=502, detail=f"ClickUp error: {exc}")

        who = _who(request)
        mirrored = False
        try:
            from web import writethrough  # noqa: PLC0415
            mirrored = writethrough.record_accepted_link(
                target["content_id"], post["permalink"],
                platform=(post["platform"] or "instagram"), accepted_by=who)
        except Exception as exc:      # noqa: BLE001
            # The ClickUp field IS written at this point. A mirror failure must be
            # REPORTED, not raised: raising would read as "the assignment failed"
            # when the external system already has it, and the next sync heals the
            # local copy anyway.
            mirrored = False
            verification = {**(verification or {}), "mirror_error": str(exc)}

        return {
            "assigned": True,
            "post_id": post["post_id"],
            "content_id": target["content_id"],
            "clickup_task_id": target["clickup_task_id"],
            "ticket_title": target["title"],
            "live_link": post["permalink"],
            "assigned_by": who,
            "verification": verification,
            "mirrored": mirrored,
        }
