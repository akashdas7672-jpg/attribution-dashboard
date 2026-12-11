"""scripts/db_master_backup.py — the verification must CATCH a bad copy, and a
failed backup must never destroy the good one.

WHY THIS FILE EXISTS. A backup is only worth the verification behind it. An
unverified copy is worse than no copy, because it is the thing someone reaches
for during a restore — the moment when being wrong costs the most. So every
check is exercised in the FAILING direction here, not just the passing one:

  * a good copy passes            (the negative control — without it, every
                                   assertion below could be satisfied by a
                                   verifier that simply rejects everything)
  * a row-count mismatch fails
  * a CONTENT mismatch with IDENTICAL row counts fails — the case row counting
    alone would wave through, and the one that matters, because the differing
    content is the human review decisions
  * a missing table fails
  * a truncated file fails
  * a failed verification leaves the existing master BYTE-IDENTICAL

No network, no pytest.

    ./.venv/bin/python tests/web/test_db_master_backup_verify.py
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

TMP = Path(tempfile.mkdtemp(prefix="masterbk_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(TMP / "attribution.db")
os.environ["USAGE_DB_PATH"] = str(TMP / "usage.db")

from db import db  # noqa: E402

import db_master_backup as MB  # noqa: E402

FAILED = 0


def check(name, got, want):
    global FAILED
    ok = got == want
    if not ok:
        FAILED += 1
    print(f"  {'ok' if ok else 'FAIL'}: {name}" + ("" if ok else f" — got {got!r}, want {want!r}"))


db.init_db()
c = db.get_connection()
for i in range(5):
    c.execute("INSERT INTO content(content_id,origin,pipeline,clickup_status,title,title_hook,"
              "platform,date_done,clickup_task_id) VALUES(?,'clickup','main','complete',?,?,"
              "'instagram','2026-05-20',?)", ("c%d" % i, "t%d" % i, "t%d" % i, "T%d" % i))
    c.execute("INSERT INTO link_suggestions(suggestion_id,content_id,post_id,post_key,permalink,"
              "score,band,rank,status,proposed_at,decided_by) VALUES(?,?,?,?,?,0.9,'suggested',"
              "0,?,'2026-10-05T00:00:00+00:00',?)",
              ("c%d::p" % i, "c%d" % i, "air:IG:p%d" % i, "air:IG:p%d" % i,
               "https://www.instagram.com/p/sc%d/" % i,
               "affirmed" if i < 2 else "pending", "a@b.com" if i < 2 else None))
c.commit(); c.close()

LIVE = Path(os.environ["ATTRIBUTION_DB_PATH"])
LIVE_SIZE = LIVE.stat().st_size
with db.get_connection() as conn:
    COUNTS = MB.table_counts(conn)
    FPS = {t: MB.fingerprint(conn, q) for t, q in MB.FINGERPRINT.items()}


def fresh_copy(dest: Path) -> Path:
    with db.get_connection() as conn:
        conn.execute("VACUUM INTO ?", (str(dest),))
    return dest


print("NEGATIVE CONTROL — a good copy must PASS, or nothing below means anything:")
good = fresh_copy(TMP / "good.db")
check("a VACUUM INTO copy of the live db verifies clean",
      MB.verify(COUNTS, FPS, good, LIVE_SIZE), [])

print()
print("EACH CHECK, EXERCISED IN THE FAILING DIRECTION:")

# row count
rc = fresh_copy(TMP / "rowcount.db")
x = sqlite3.connect(rc)
x.execute("DELETE FROM link_suggestions WHERE suggestion_id = 'c4::p'")
x.commit(); x.close()
fails = MB.verify(COUNTS, FPS, rc, LIVE_SIZE)
check("a deleted row is caught", any("rows live" in f for f in fails), True)

# CONTENT differs, row counts IDENTICAL — what counting alone would miss
ct = fresh_copy(TMP / "content.db")
x = sqlite3.connect(ct)
x.execute("UPDATE link_suggestions SET decided_by = 'someone.else@x.com' "
          "WHERE suggestion_id = 'c0::p'")
x.commit(); x.close()
fails = MB.verify(COUNTS, FPS, ct, LIVE_SIZE)
check("a changed human decision is caught EVEN THOUGH every row count matches",
      any("fingerprint differs" in f for f in fails), True)
x = sqlite3.connect(ct)
same = MB.table_counts(x) == COUNTS
x.close()
check("...and the row counts really were identical, so only the fingerprint caught it",
      same, True)

# missing table
mt = fresh_copy(TMP / "missing.db")
x = sqlite3.connect(mt)
x.execute("DROP TABLE link_suggestions")
x.commit(); x.close()
check("a dropped table is caught",
      any("missing from the copy" in f for f in MB.verify(COUNTS, FPS, mt, LIVE_SIZE)), True)

# truncated
tr = TMP / "trunc.db"
shutil.copy(good, tr)
with open(tr, "r+b") as fh:
    fh.truncate(1024)
check("a truncated file is caught",
      MB.verify(COUNTS, FPS, tr, LIVE_SIZE) != [], True)

# absent
check("a copy that was never created is caught",
      MB.verify(COUNTS, FPS, TMP / "nope.db", LIVE_SIZE),
      ["the copy was not created"])

print()
print("A CORRECT COPY IS SMALLER THAN THE LIVE FILE — that must not be an error:")
check("VACUUM INTO produced a file no larger than the live database",
      good.stat().st_size <= LIVE_SIZE, True)
check("...and it still verifies", MB.verify(COUNTS, FPS, good, LIVE_SIZE), [])

print()
print("A FAILED BACKUP MUST NOT DESTROY THE GOOD MASTER:")
master = LIVE.parent / MB.MASTER_NAME
shutil.copy(good, master)
before = hashlib.sha256(master.read_bytes()).hexdigest()
# Force the VACUUM INTO to fail by leaving a DIRECTORY where the .new must go.
tmp_new = master.with_suffix(".db.new")
tmp_new.mkdir()
try:
    rc_exit = MB.main(["db_master_backup.py", "--apply"])
except Exception as exc:  # noqa: BLE001 — a raise is an acceptable refusal too
    rc_exit = "raised %s" % type(exc).__name__
after = hashlib.sha256(master.read_bytes()).hexdigest()
check("the master is byte-identical after a failed run", after, before)
check("...and the run did not report success", rc_exit != 0, True)
tmp_new.rmdir()

print()
print("AND THE HAPPY PATH STILL REPLACES IT ATOMICALLY:")
# make the live db differ from the master so a real replacement is observable
cc = db.get_connection()
cc.execute("INSERT INTO content(content_id,origin,pipeline,clickup_status,title,title_hook,"
           "platform,date_done,clickup_task_id) VALUES('cNEW','clickup','main','complete',"
           "'n','n','instagram','2026-05-20','TNEW')")
cc.commit(); cc.close()
check("a stale master is reported stale, not sound",
      MB.main(["db_master_backup.py", "--verify-only"]), 1)
check("--apply refreshes it", MB.main(["db_master_backup.py", "--apply"]), 0)
check("...and it verifies current afterwards",
      MB.main(["db_master_backup.py", "--verify-only"]), 0)
check("...and the file changed", hashlib.sha256(master.read_bytes()).hexdigest() != before, True)
check("no .new sibling is left behind", tmp_new.exists(), False)

shutil.rmtree(TMP, ignore_errors=True)
print()
print("ALL PASSED" if not FAILED else f"{FAILED} CHECK(S) FAILED")
sys.exit(1 if FAILED else 0)
