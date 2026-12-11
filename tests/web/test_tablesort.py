"""QA for the ONE table-sort comparator (web/ui-next/tablesort.js).

Every table header in Pulse is now click-to-sort, and a sort control nobody
has run against a null, a mixed-type column or a tie is a control nobody has
actually checked. This file runs the real comparator under node and asserts the
rules the module docstring states.

The two rules that are easy to get wrong, and that the two hand-rolled sorts
this replaced BOTH got wrong, are:
  * missing values sort LAST in ascending order too (an ascending click must not
    float a column of "—" rows to the top);
  * ties are broken deterministically, so clicking the same column twice does
    not reshuffle rows that compare equal.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "web" / "ui-next" / "tablesort.js"

# The file is loaded into a fresh VM context rather than `require`d: web/ui-next
# is a `"type": "module"` package, so node treats a bare .js there as ESM and a
# CommonJS require returns an empty object. Reading + evaluating the real source
# keeps this a test OF the shipped file, not of a copy.
HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const ctx = { module: { exports: {} }, console };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const S = ctx.VD_SORT;
const out = {};

const rows = [
  { h: 'alpha', v: 5,    p: 3 },
  { h: 'bravo', v: null, p: 1 },
  { h: 'delta', v: 120,  p: 9 },
  { h: 'echo',  v: '20', p: 4 },   // numeric STRING — must compare as a number
  { h: 'gamma', v: 5,    p: 7 },   // ties with alpha
  { h: 'hotel', v: '',   p: 2 },   // empty string is missing
  { h: 'india', v: undefined, p: 6 },
];
const by = (s, o) => S.sortRows(rows, s, null, o).map(r => r.h);

out.desc          = by({ key: 'v', dir: 'desc' }, { tiebreak: 'h' });
out.asc           = by({ key: 'v', dir: 'asc'  }, { tiebreak: 'h' });
out.desc_no_tb    = by({ key: 'v', dir: 'desc' });
out.desc_again    = by({ key: 'v', dir: 'desc' });
out.str_asc       = by({ key: 'h', dir: 'asc'  });
out.no_key        = S.sortRows(rows, { key: null, dir: 'desc' }).map(r => r.h);
out.empty         = S.sortRows([], { key: 'v', dir: 'desc' });
out.null_rows     = S.sortRows(null, { key: 'v', dir: 'desc' });
out.input_untouched = rows.map(r => r.h);

// nextSort: same column flips, a new column starts desc
out.flip      = S.nextSort({ key: 'v', dir: 'desc' }, 'v');
out.flip_back = S.nextSort({ key: 'v', dir: 'asc'  }, 'v');
out.switch    = S.nextSort({ key: 'v', dir: 'asc'  }, 'h');
out.from_none = S.nextSort(null, 'v');

// accents and case fold together rather than splitting the alphabet
out.accents = S.sortRows(
  [{ n: 'Zoe' }, { n: 'ángel' }, { n: 'Angel' }, { n: 'bravo' }],
  { key: 'n', dir: 'asc' }).map(r => r.n);

// a boolean column is a real column (the Channels "from A.I.R." flag)
out.bools = S.sortRows(
  [{ k: 'f', b: false }, { k: 't', b: true }, { k: 'u', b: undefined }],
  { key: 'b', dir: 'desc' }).map(r => r.k);

process.stdout.write(JSON.stringify(out));
"""


def main() -> int:
    node = shutil.which("node")
    if not node:
        print("SKIP: node not on PATH — the comparator ships as plain JS and is "
              "exercised wherever node exists (dev machines, the Vite build image).")
        return 0
    if not SRC.exists():
        print(f"FAIL: {SRC} missing")
        return 1
    proc = subprocess.run([node, "-e", HARNESS, str(SRC)],
                          capture_output=True, text=True, cwd=str(ROOT))
    if proc.returncode != 0:
        print("FAIL: harness did not run\n" + proc.stderr)
        return 1
    r = json.loads(proc.stdout)

    fails: list[str] = []

    def check(name: str, got, want) -> None:
        if got != want:
            fails.append(f"{name}: got {got!r}, want {want!r}")

    # 120 > 20 > 5 == 5; the three missing values (null, '', undefined) last.
    check("desc", r["desc"], ["delta", "echo", "alpha", "gamma", "bravo", "hotel", "india"])
    # Ascending flips the REAL values only — missing stays at the bottom.
    check("asc", r["asc"], ["alpha", "gamma", "echo", "delta", "bravo", "hotel", "india"])
    # A tie with no tiebreak falls back to the original order, and is stable
    # across repeated clicks.
    check("stable", r["desc_no_tb"], r["desc_again"])
    check("alpha before gamma on tie", r["desc_no_tb"].index("alpha") < r["desc_no_tb"].index("gamma"), True)
    check("strings", r["str_asc"], ["alpha", "bravo", "delta", "echo", "gamma", "hotel", "india"])
    check("no key is a no-op", r["no_key"], r["input_untouched"])
    check("empty list", r["empty"], [])
    check("null list", r["null_rows"], [])
    # sortRows must COPY: React state handed straight in must not be mutated.
    check("input not mutated", r["input_untouched"],
          ["alpha", "bravo", "delta", "echo", "gamma", "hotel", "india"])

    check("flip to asc", r["flip"], {"key": "v", "dir": "asc"})
    check("flip back", r["flip_back"], {"key": "v", "dir": "desc"})
    check("new column starts desc", r["switch"], {"key": "h", "dir": "desc"})
    check("no prior sort", r["from_none"], {"key": "v", "dir": "desc"})

    # "ángel" and "Angel" compare EQUAL (sensitivity "base"), so they group
    # together ahead of "bravo" and the tie holds input order — they must not
    # split the alphabet with the accented form exiled after "Zoe".
    check("accents fold together", r["accents"], ["ángel", "Angel", "bravo", "Zoe"])
    check("booleans", r["bools"], ["t", "f", "u"])

    if fails:
        print("FAIL\n  " + "\n  ".join(fails))
        return 1
    print(f"  ok: {SRC.name} — missing-last in both directions, stable ties, "
          "numeric strings, accents, booleans, immutable input")
    return 0


if __name__ == "__main__":
    sys.exit(main())
