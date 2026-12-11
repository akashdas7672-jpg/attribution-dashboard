"""Seed the publer_seats seat->person mappings that CANNOT be auto-mapped.

The ingest auto-maps a seat on first sight only when its email local-part is an
existing people.person_id (corey.knight@agency.com -> corey.knight).
Personal-email seats need this explicit, human-blessed mapping — held as DATA
(this script is the audit trail), never hardcoded in classifier logic.

DELIBERATELY NOT MAPPED (their posts surface as 'unmapped seat'):
  * "Team FounderHQ" (support@founderprime.com) — the shared owner seat. The
    org's confirmed rule detects Perplexity by SIGNATURE, not by seat; mapping
    the owner seat to perplexity-computers is a one-row data decision the org
    can make later (the backfill report quantifies exactly what it would move).
  * Other personal-email seats (Vivek, Jason) — no confirmed person yet.

Idempotent; only fills person_id where NULL (never overwrites a human-set row).
    ./.venv/bin/python -m scripts.seed_publer_seats
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import db  # noqa: E402

# (email, person_id, note)
MAPPINGS = [
    ("jufreelance@example.com", "julia.fenn",
     "confirmed 2026-07-09 (FVVE recon; personal gmail seat)"),
]


def main() -> int:
    db.init_db()
    conn = db.get_connection()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        for email, person_id, note in MAPPINGS:
            person = conn.execute("SELECT 1 FROM people WHERE person_id = ?",
                                  (person_id,)).fetchone()
            if not person:
                print(f"  SKIP {email}: people row '{person_id}' does not exist")
                continue
            cur = conn.execute(
                "UPDATE publer_seats SET person_id = ?, note = ?, updated_at = ? "
                "WHERE email = ? AND person_id IS NULL",
                (person_id, note, now, email))
            state = "mapped" if cur.rowcount else "already mapped / seat not synced yet"
            print(f"  {email} -> {person_id}: {state}")
        conn.commit()
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
