"""Retroactive AGC re-parenting batch — USER-APPROVED 2026-07-16.

Moves the legacy Ask FounderHQ containers onto the dated-parent convention the
events detector reads: parents "YYYY-MM-DD | Ask FounderHQ Ep NNN", each dated
by the CLIPPING RUN that produced its stubs (the child's creation day — never
original air dates, which would land era=archive), then top-level re-parent
moves of the lane stubs / episode tickets. Two runs of the same episode are
two events by design. Clips stay nested under their stubs/episodes — the
ingest's 2-hop walk_top_level_parent re-derives their event attribution on
the next sync. Approved scope lives in APPROVED_DAYS below.

Contract (mirrors the repo's write discipline):
  * PLAN is pure reads: live ClickUp subtrees of the two legacy parents,
    cross-checked against the local DB copy; any drift is REPORTED and any
    unexpected child is left untouched (out of scope).
  * APPLY is idempotent: a dated parent that already exists (exact-name,
    top-level, PE list) is reused, never duplicated; a ticket already under
    its target parent is a no-op.
  * EVERY write is read back (GET the task again) before being called done;
    parents additionally round-trip the detector (parse_event_name -> live).
  * Failures are COLLECTED, never halt the batch.
  * The batch record (old parent per ticket, created parent ids, every
    verification) is written to backups/ — `--revert` replays the moves
    backwards from that record (created parents are left in place, empty).

Usage:
    ./.venv/bin/python scripts/agc_reparent.py --plan            # reads only
    ./.venv/bin/python scripts/agc_reparent.py --apply           # WRITES ClickUp
    ./.venv/bin/python scripts/agc_reparent.py --revert RECORD   # WRITES ClickUp
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ingest.clickup import PARENT_EVENTS_LIST_ID, parse_event_name  # noqa: E402
from ingest.clickup_write import WriteClient, load_write_config, find_monthly_parent  # noqa: E402

# The two legacy containers (recon 2026-07-16).
LARRY_PARENT = "86e274c2v"      # "[Ask FounderHQ Clipping]"
CLICKBOT_PARENT = "86dze7gpv"   # "Old Ask FounderHQ Episodes"

# APPROVED SCOPE. Each child is dated by ITS OWN creation day (= the clipping
# run; two runs of one episode are two events by design — user 2026-07-16
# follow-up approval: eps 226/271 got 2026-01-24 parents in batch 1 AND get
# their own per-run parents here, never merged). Days outside this map are
# out-of-scope and left untouched pending approval.
#   batch 1 (2026-07-16): ClickBot 2026-01-24 (8 tickets) + Larry 2026-07-07
#     (8 stubs) — EXECUTED, 0 failures.
#   batch 2 (2026-07-16 follow-up): Larry's Jul 8-12 daily runs (40 stubs).
APPROVED_DAYS = {
    LARRY_PARENT: {"2026-07-07", "2026-07-08", "2026-07-09", "2026-07-10",
                   "2026-07-11", "2026-07-12"},
    CLICKBOT_PARENT: {"2026-01-24"},
}

# Episode number out of a stub/episode ticket name: "#AskFounderHQ 242",
# "#AskFounderHQ Episode 223", "#ASKFOUNDERHQ 272", "| AskFounderHQ 274".
EP_RE = re.compile(r"#?\s*ask\s*founderhq\s*(?:episode\s*|show\s*)?#?\s*(\d{1,4})", re.IGNORECASE)

DB_COPY = str(ROOT / "attribution.db")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_children(client: WriteClient, parent_id: str) -> list[dict]:
    """The parent's DIRECT subtasks via GET /task?include_subtasks=true.

    Not the list-paging route: ClickBot's episode tickets are nested under a
    PE-list parent but HOMED in a different list, so GET /list/{PE}/task never
    returns them (the 2026-07-16 plan run missed all 8 that way)."""
    task = client.get(f"/task/{parent_id}", params=[("include_subtasks", "true")])
    return list(task.get("subtasks") or [])


def _created_day(task: dict) -> str:
    ms = task.get("date_created")
    if not ms:
        return "?"
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def build_plan(client: WriteClient) -> dict:
    """Pure reads: enumerate both legacy subtrees and compose the batch plan."""
    plan = {"built_at": _now(), "parents": [], "moves": [], "out_of_scope": [],
            "legacy": {}}
    for legacy_id in (LARRY_PARENT, CLICKBOT_PARENT):
        legacy_task = client.get(f"/task/{legacy_id}")
        plan["legacy"][legacy_id] = legacy_task.get("name")
        children = fetch_children(client, legacy_id)
        for t in children:
            name = (t.get("name") or "").strip()
            day = _created_day(t)
            if day not in APPROVED_DAYS[legacy_id]:
                plan["out_of_scope"].append(
                    {"task_id": t["id"], "name": name, "parent": legacy_id,
                     "created_day": day,
                     "reason": f"created {day} — outside the approved runs; "
                               "separate approval needed"})
                continue
            m = EP_RE.search(name)
            if not m:
                plan["out_of_scope"].append(
                    {"task_id": t["id"], "name": name, "parent": legacy_id,
                     "reason": "no episode number parseable — left untouched"})
                continue
            ep = int(m.group(1))
            parent_name = f"{day} | Ask FounderHQ Ep {ep}"
            plan["moves"].append({
                "task_id": str(t["id"]), "name": name, "episode": ep,
                "old_parent": legacy_id, "target_parent_name": parent_name,
            })
    seen = {}
    for mv in plan["moves"]:
        seen.setdefault(mv["target_parent_name"], []).append(mv["task_id"])
    for pname, tids in sorted(seen.items()):
        parsed = parse_event_name(pname)
        plan["parents"].append({
            "name": pname, "tickets": tids,
            "detector_valid": bool(parsed and parsed["era"] == "live"),
        })
    return plan


def check_against_db_copy(plan: dict, db_path: str) -> list[str]:
    """Cross-check the live plan against the local prod copy (may be stale —
    drift is reported, not fatal)."""
    notes = []
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    expected = {}
    for r in conn.execute(
            "SELECT clickup_task_id, title FROM content WHERE parent_event IN "
            "('[Ask FounderHQ Clipping]', 'Old Ask FounderHQ Episodes')"):
        expected[str(r["clickup_task_id"])] = r["title"]
    plan_ids = {mv["task_id"] for mv in plan["moves"]}
    for tid in sorted(expected.keys() - plan_ids):
        notes.append(f"DB copy has direct child {tid} ({expected[tid][:60]!r}) "
                     "not in the live plan")
    for tid in sorted(plan_ids - expected.keys()):
        mv = next(m for m in plan["moves"] if m["task_id"] == tid)
        notes.append(f"live plan has {tid} ({mv['name'][:60]!r}) not in the "
                     "(9-day-stale) DB copy")
    n_clips = conn.execute(
        "SELECT COUNT(*) FROM content WHERE top_level_parent IN (?, ?) "
        "AND clickup_task_id NOT IN (SELECT clickup_task_id FROM content "
        "WHERE parent_event IN ('[Ask FounderHQ Clipping]', 'Old Ask FounderHQ Episodes'))",
        (LARRY_PARENT, CLICKBOT_PARENT)).fetchone()[0]
    notes.append(f"DB copy: {len(expected)} direct children, {n_clips} nested clips "
                 f"riding along (move with their stubs; untouched by the batch)")
    conn.close()
    return notes


def verify_parent_task(client: WriteClient, task_id: str, expected_name: str) -> dict:
    task = client.get(f"/task/{task_id}")
    name = (task.get("name") or "").strip()
    parsed = parse_event_name(name)
    ok = (name == expected_name and bool(parsed) and parsed["era"] == "live"
          and not task.get("parent"))
    return {"verified": ok, "persisted_name": name,
            "top_level": not task.get("parent"),
            "detector_live": bool(parsed and parsed["era"] == "live")}


def verify_move(client: WriteClient, task_id: str, expected_parent: str) -> dict:
    task = client.get(f"/task/{task_id}")
    persisted = str(task.get("parent") or "")
    return {"verified": persisted == expected_parent, "persisted_parent": persisted or None}


def apply_plan(client: WriteClient, plan: dict, record_path: Path) -> dict:
    """The writes. Idempotent; failures collected; record written even on error."""
    record = {"started_at": _now(), "plan": plan, "created_parents": [],
              "moves": [], "failures": []}
    parent_ids: dict[str, str] = {}
    try:
        for p in plan["parents"]:
            pname = p["name"]
            try:
                existing = find_monthly_parent(client, pname)  # exact-name, top-level, PE list
                if existing:
                    parent_ids[pname] = str(existing["id"])
                    record["created_parents"].append(
                        {"name": pname, "task_id": str(existing["id"]),
                         "created": False, "verification": {"verified": True,
                                                            "reused_existing": True}})
                    print(f"  reuse  {pname} -> {existing['id']}")
                    continue
                created = client.post(f"/list/{PARENT_EVENTS_LIST_ID}/task", {"name": pname})
                tid = str(created.get("id"))
                ver = verify_parent_task(client, tid, pname)
                parent_ids[pname] = tid
                record["created_parents"].append(
                    {"name": pname, "task_id": tid, "created": True, "verification": ver})
                print(f"  create {pname} -> {tid} verified={ver['verified']}")
                if not ver["verified"]:
                    record["failures"].append({"op": "create_parent", "name": pname,
                                               "task_id": tid, "verification": ver})
            except Exception as exc:  # noqa: BLE001 — collect, never halt
                record["failures"].append({"op": "create_parent", "name": pname,
                                           "error": repr(exc)})
                print(f"  FAIL   create {pname}: {exc!r}")

        for mv in plan["moves"]:
            pname = mv["target_parent_name"]
            target = parent_ids.get(pname)
            entry = {**mv, "target_parent_id": target}
            if not target:
                entry["skipped"] = "target parent unavailable (creation failed above)"
                record["moves"].append(entry)
                record["failures"].append({"op": "move", "task_id": mv["task_id"],
                                           "error": "no target parent id"})
                print(f"  SKIP   move {mv['task_id']} — no parent for {pname}")
                continue
            try:
                pre = client.get(f"/task/{mv['task_id']}")
                entry["old_parent_readback"] = str(pre.get("parent") or "")
                if entry["old_parent_readback"] == target:
                    entry["verification"] = {"verified": True, "already_there": True}
                    record["moves"].append(entry)
                    print(f"  noop   {mv['task_id']} already under {pname}")
                    continue
                client.put(f"/task/{mv['task_id']}", {"parent": target})
                ver = verify_move(client, mv["task_id"], target)
                entry["verification"] = ver
                record["moves"].append(entry)
                print(f"  move   {mv['task_id']} ({mv['name'][:45]!r}) -> {pname} "
                      f"verified={ver['verified']}")
                if not ver["verified"]:
                    record["failures"].append({"op": "move", "task_id": mv["task_id"],
                                               "verification": ver})
            except Exception as exc:  # noqa: BLE001
                entry["error"] = repr(exc)
                record["moves"].append(entry)
                record["failures"].append({"op": "move", "task_id": mv["task_id"],
                                           "error": repr(exc)})
                print(f"  FAIL   move {mv['task_id']}: {exc!r}")
    finally:
        record["finished_at"] = _now()
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(json.dumps(record, indent=2))
        print(f"\nbatch record -> {record_path}")
    return record


def revert(client: WriteClient, record: dict) -> None:
    """Move every verified-moved ticket back to its recorded old parent.
    Created parents are left in place (empty, harmless, reusable)."""
    for mv in record["moves"]:
        old = mv.get("old_parent_readback") or mv.get("old_parent")
        ver = (mv.get("verification") or {})
        if not ver.get("verified") or ver.get("already_there"):
            continue
        try:
            client.put(f"/task/{mv['task_id']}", {"parent": old})
            back = verify_move(client, mv["task_id"], old)
            print(f"  revert {mv['task_id']} -> {old} verified={back['verified']}")
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL   revert {mv['task_id']}: {exc!r}")


def main() -> int:
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--revert", metavar="RECORD_JSON")
    ap.add_argument("--db-copy", default=DB_COPY)
    args = ap.parse_args()

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    cfg = load_write_config()
    client = WriteClient(cfg["token"])

    if args.revert:
        revert(client, json.loads(Path(args.revert).read_text()))
        return 0

    plan = build_plan(client)
    print(f"plan: {len(plan['parents'])} dated parents, {len(plan['moves'])} moves, "
          f"{len(plan['out_of_scope'])} out-of-scope children")
    for p in plan["parents"]:
        print(f"  parent {p['name']}  (detector_valid={p['detector_valid']}, "
              f"{len(p['tickets'])} ticket(s))")
    for o in plan["out_of_scope"]:
        print(f"  OUT-OF-SCOPE: {o['task_id']} {o['name'][:60]!r} — {o['reason']}")
    print("\nDB-copy cross-check:")
    for note in check_against_db_copy(plan, args.db_copy):
        print(f"  {note}")

    if args.plan:
        out = ROOT / "backups" / f"agc-reparent-plan-{_now().replace(':', '')}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(plan, indent=2))
        print(f"\nplan (no writes) -> {out}")
        return 0

    bad = [p for p in plan["parents"] if not p["detector_valid"]]
    if bad:
        print(f"\nREFUSING --apply: {len(bad)} composed parent name(s) fail the detector")
        return 1
    record_path = ROOT / "backups" / f"agc-reparent-{_now().replace(':', '')}.json"
    record = apply_plan(client, plan, record_path)
    n_fail = len(record["failures"])
    print(f"\nAPPLY DONE: {len(record['created_parents'])} parents, "
          f"{len(record['moves'])} move entries, {n_fail} failure(s)")
    return 0 if n_fail == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
