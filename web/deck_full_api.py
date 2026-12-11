"""The full multi-platform deck (LinkedIn + Threads + X) as an endpoint a human can drive.

Everything upstream of this file already existed and was verified: `web/deck_full.py`
composes the three sections into one token set, `web/deck_full_template.py` holds the 376-box
master template, and `web/deck_full_generate.py` clones-and-fills it and can read every token
back. Nothing called any of it. This module is the wire.

WHY A SEPARATE FILE FROM `web/deck.py`. The IG/FB/YT deck is one deck type whose PLATFORM is a
filter — one template, one token contract, re-pointed at a different platform's rows. This is a
second deck TYPE: a different template (`DECK_FULL_TEMPLATE_ID`, deliberately not
`DECK_TEMPLATE_ID`), a different token contract, and three platforms at once rather than one.
Folding it into `deck.py` would mean branching a 1,900-line module on which deck is being built;
keeping it here means the existing deck path is not edited at all to add this one.

WHAT THIS FILE ADDS THAT ITS UPSTREAM DOES NOT. `generate_full_deck()` enforces the three ways
the template/assembler JOIN can be wrong (a value with no box, a box with no value, an
undeclared token). It does NOT read the deck back — `verify()` is a separate call, and the
Slice 3 proof script ran it as a second step. So the read-back is wired HERE, and a deck that
does not verify 361/361 by cell address FAILS THE JOB. It is never returned as a link. An
unverified deck presented as a finished deck is the exact failure this endpoint exists to
prevent: the reader cannot tell a checked deck from an unchecked one by looking at it.

READ-ONLY, LIKE EVERY OTHER SURFACE HERE. The master template is only ever the SOURCE of a
`drive.files.copy`; no code path in this module or its upstream can write to it.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import FastAPI, HTTPException, Query, Request

# The generated deck's own name. The week is appended so a Drive folder of these is
# self-describing, and `label` prefixes a marker (e.g. a throwaway verification run) so a
# deck that is not the real weekly deck says so in its own title rather than in someone's memory.
DECK_NAME = "FounderHQ Full Weekly Deck {week} — LinkedIn · Threads · X"


def _deck_name(week: str, label: Optional[str]) -> str:
    base = DECK_NAME.format(week=week)
    lab = (label or "").strip()
    return f"{lab} — {base}" if lab else base


def _assemble_full(conn, api, week: Optional[str]) -> dict[str, Any]:
    """The whole full deck as data. `deck_full.assemble` takes the `web.deck` MODULE (it reads
    that module's week helpers), so this is where the two are joined."""
    from web import deck as web_deck          # noqa: PLC0415 — request-time, no import cycle
    from web import deck_full as full         # noqa: PLC0415

    conn.create_function("post_key", 1, api.post_key, deterministic=True)
    return full.assemble(conn, api, web_deck, week)


def _payload(d: dict[str, Any]) -> dict[str, Any]:
    """The preview-facing view of an assembled full deck.

    `sections` is dropped — it is the three section modules' entire internal payloads, megabytes
    of nested rows the preview does not render. Everything the panel shows is kept VERBATIM as
    the assembler produced it: the coverage statement, the notes and the warnings are the
    assembler's own strings, and no caller re-words or re-formats them. One source for the
    honesty text means the screen and the slide cannot drift apart.
    """
    return {
        "deck": d["deck"],
        "title": d["title"],
        "platforms": d["platforms"],
        "coverage_statement": d["coverage_statement"],
        "week": d["week"], "week_start": d["week_start"], "week_end": d["week_end"],
        "week_range": d["week_range"],
        "default_week": d["default_week"], "weeks": d["weeks"],
        "slides": [{"n": s["n"], "section": s["section"], "id": s["id"],
                    "title": s["title"], "module": s["module"]} for s in d["slides"]],
        "slide_count": len(d["slides"]),
        "token_count": len(d["tokens"]),
        "notes": d["notes"], "warnings": d["warnings"],
    }


# --------------------------------------------------------------------------- #
def attach(app: FastAPI, db_conn: Callable) -> None:
    """Wire GET /api/deck/full + POST /api/deck/full/generate.

    There is deliberately NO new status route: `deckjob` is one registry keyed by uuid4, so
    the existing GET /api/deck/generate/status polls these jobs correctly already. A second
    poll endpoint over the same registry would be a second thing to keep true.
    """

    @app.get("/api/deck/full")
    def deck_full_preview(
        week: Optional[str] = Query(None, description="Sun–Sat week, e.g. 2026-W30 (default: "
                                                     "latest complete)"),
    ) -> dict[str, Any]:
        """The full deck as data — what generating it would say, before it is generated.

        No platform parameter: this deck covers LinkedIn, Threads and X by construction, and
        states its own coverage (including the platform it does NOT cover) on its title slide.
        """
        from web import api  # noqa: PLC0415 — request-time: one source of truth, no cycle

        try:
            with db_conn() as conn:
                return _payload(_assemble_full(conn, api, week))
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — sqlite OR an assembler assertion -> clean 503
            raise HTTPException(status_code=503, detail=f"full deck unavailable: {exc}")

    @app.post("/api/deck/full/generate")
    def deck_full_generate(
        week: Optional[str] = Query(None, description="Sun–Sat week (default: latest complete)"),
        label: Optional[str] = Query(None, description="optional name prefix, e.g. a throwaway "
                                                       "marker — rides in the deck's own title"),
        request: Request = None,
    ) -> dict[str, Any]:
        """Build the real full deck, ASYNCHRONOUSLY — the same job_id + poll pattern the
        per-platform deck uses, so a long Slides build can never trip Cloudflare's ~100s edge
        timeout (a 524 while the origin is still working). Poll
        GET /api/deck/generate/status?job_id until done|failed.

        PREFLIGHT BEFORE ANY JOB EXISTS: a missing template id or missing Drive auth is a 503
        naming the missing thing, raised here — never a job that starts, copies the template,
        and dies half-way leaving an orphaned deck in Drive.

        Slides writes go to a COPY. The master template is only ever a copy SOURCE.
        """
        from web import api  # noqa: PLC0415
        from ingest import drive  # noqa: PLC0415
        from web import deck_full_template as tpl  # noqa: PLC0415
        from web import deckjob  # noqa: PLC0415

        template_id = tpl.configured_full_template_id()
        if not template_id:
            raise HTTPException(status_code=503, detail="full-deck generation not configured: no "
                                "DECK_FULL_TEMPLATE_ID (build the template with `python -m "
                                "web.deck_full_template create`, then set the variable).")
        if not drive.drive_write_available():
            raise HTTPException(status_code=503, detail="Google Slides auth unavailable on this "
                                "deployment (no write-capable token.json).")
        from web import deck_parent  # noqa: PLC0415
        if not deck_parent.configured_deck_parent_id():
            raise HTTPException(status_code=503, detail="full-deck generation not configured: "
                                "DECK_PARENT_FOLDER_ID is unset — generated decks are created "
                                "in the shared team folder, never the OAuth identity's My Drive "
                                "root (see docs/deck-folder-parent-2026-08-03/).")

        # Assembly stays SYNCHRONOUS, exactly as the per-platform deck does it: it is a
        # sub-second local-SQLite read, its clean 503 is worth keeping, and it means no SQLite
        # connection crosses onto the build thread (the thread sees only these plain dicts).
        try:
            with db_conn() as conn:
                d = _assemble_full(conn, api, week)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — assembly runs BEFORE any Slides write, so a
            # failure here must be a clean error, never a 500 stack and never a half-built deck.
            raise HTTPException(status_code=503, detail=f"full deck data assembly failed: {exc}")

        tokens = d["tokens"]
        name = _deck_name(d["week"], label)
        started_by = api._session_email(request) or "unknown"   # audit trail, like the sync button
        # `platform` on the job registry is an operator-facing label; this deck has no single
        # platform, so it carries the deck TYPE. Nothing keys off the value.
        return deckjob.start(
            lambda: run_full_build(template_id, tokens, name, d),
            platform="full", week=d["week"], started_by=started_by)


# --------------------------------------------------------------------------- #
# The network-heavy Slides build (runs on the deckjob daemon thread)
# --------------------------------------------------------------------------- #
def run_full_build(template_id: str, tokens: dict[str, str], name: str,
                   d: dict[str, Any], session=None) -> dict[str, Any]:
    """Clone the template, fill all 361 tokens, then READ EVERY ONE BACK before calling it done.

    The read-back is not a formality and not a sample: `verify()` compares each token's rendered
    text to the value the assembler produced at the exact shape or table cell `slots()`
    addresses — not by searching the deck for the string, which would pass on a value rendered
    on the wrong slide. Anything short of every token matching raises, so the job FAILS and the
    caller gets the reason instead of a link. The URL rides in the failure message because the
    copy already exists by then: a failure that orphans a Drive file without naming it leaves
    someone hunting for it.

    Takes only plain dicts (no DB handle) so nothing crosses threads. `session` is injectable
    for tests; production builds its own.
    """
    from ingest import drive  # noqa: PLC0415
    from web import deck_full_generate as gen  # noqa: PLC0415

    if session is None:
        try:
            session = drive._authorized_session(write=True)
        except Exception as exc:  # noqa: BLE001 — no deck exists yet -> the job fails cleanly
            raise RuntimeError(f"Google Slides auth failed: {exc}") from exc

    out = gen.generate_full_deck(session, template_id, tokens, name)
    v = gen.verify(session, out["id"], tokens)

    problems: list[str] = []
    if v["failed"]:
        problems.append(f"{len(v['failed'])} token(s) rendered the WRONG value: " + "; ".join(
            f"{f['token']} (slide {f['slide']}) want={f['want']!r} got={f['got']!r}"
            for f in v["failed"][:6]))
    if v["missing"]:
        problems.append(f"{len(v['missing'])} token(s) had NO slot to read back: " + "; ".join(
            f"{m['token']} ({m['why']})" for m in v["missing"][:6]))
    if v["residual"]:
        problems.append(f"{len(v['residual'])} unfilled {{{{token}}}} box(es) survived: "
                        + ", ".join(sorted({r['token'] for r in v['residual']})[:6]))
    if v["ok"] != v["checked"] and not problems:
        # Belt and braces: a count mismatch with no itemised cause is still a failed check.
        problems.append(f"only {v['ok']} of {v['checked']} tokens verified, cause unreported")
    if problems:
        raise RuntimeError(
            f"the deck was created but did NOT verify ({v['ok']}/{v['checked']} tokens matched) "
            "— it is not a finished deck and is not being presented as one. "
            + " | ".join(problems)
            + f" The unverified deck this run created is {out['url']} — delete it.")

    return {
        "url": out["url"], "presentation_id": out["id"], "name": name,
        "deck": "full", "platform": "full",
        "week": d["week"], "week_range": d["week_range"],
        "platforms": d["platforms"],
        # The proof, surfaced: the human sees the deck was CHECKED, not merely made.
        "tokens_verified": v["ok"], "tokens_checked": v["checked"],
        "occurrences": out["occurrences"],
        # Honest states, carried through unreformatted. `truncated` names every value that could
        # not fit its box even at the readability floor — a shortened caption the reader cannot
        # tell is shortened is a quotation the deck never verified, so it is reported, never
        # folded into the pass count.
        "truncated": out["truncated"], "shrunk": len(out["shrunk"]),
        "coverage_statement": d["coverage_statement"],
        "notes": d["notes"], "warnings": d["warnings"],
    }
