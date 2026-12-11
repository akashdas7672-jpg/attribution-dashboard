/* ============================================================
   tablesort.js — the ONE table-sort comparator.

   WHY ITS OWN FILE
   ----------------
   Two independent sort-header implementations had already grown here — `SortTh`
   in screens-events.jsx and `TrdSortHeader` in screens-trends.jsx — with
   different arrow glyphs, different state shapes ({key,dir} vs {field,dir}) and
   different rules for where a missing value lands. That is the same
   second-copy drift this codebase keeps paying for elsewhere. One comparator
   lives here; lib.jsx wraps it in the one header component; every table uses
   that.

   It is a PLAIN .js file with no JSX and no React so `node` can load and
   exercise it directly — which is what tests/web/test_tablesort.py does. A
   sort control that has never been run against a null, a mixed-type column or
   a tie is a sort control nobody has actually checked.

   THE RULES, stated once:
     * dir is "desc" or "asc"; a fresh column starts "desc" (the interesting end
       of a metric column is the big end), and clicking the active column flips.
     * MISSING IS ALWAYS LAST. null, undefined, "" and NaN sort to the bottom in
       BOTH directions. A column of "—" rows floating to the top on an ascending
       click is the single most common way a sortable table lies about its data.
     * numbers compare numerically, strings compare case-insensitively with
       localeCompare (so "Ángel" files next to "Angel", not after "Zoe").
     * the sort is STABLE and fully determined: equal values fall back to the
       tiebreak key, then to the row's original index, so re-clicking a column
       never reshuffles rows that tied.
   ============================================================ */
(function (global) {
  "use strict";

  function isMissing(v) {
    return v === null || v === undefined || v === ""
      || (typeof v === "number" && Number.isNaN(v));
  }

  /* Compare two non-missing values. Numbers numerically, everything else as a
     case-insensitive string. A numeric string ("120") coming from an API that
     stringifies counts compares as a NUMBER, because a column of numbers that
     sorts 1, 10, 120, 2 is a bug report waiting to happen. */
  function compareValues(a, b) {
    var an = typeof a === "number" ? a : (typeof a === "string" && a.trim() !== "" && !Number.isNaN(Number(a)) ? Number(a) : null);
    var bn = typeof b === "number" ? b : (typeof b === "string" && b.trim() !== "" && !Number.isNaN(Number(b)) ? Number(b) : null);
    if (an !== null && bn !== null) return an < bn ? -1 : (an > bn ? 1 : 0);
    if (typeof a === "boolean" || typeof b === "boolean") {
      return (a ? 1 : 0) - (b ? 1 : 0);
    }
    return String(a).localeCompare(String(b), undefined, { sensitivity: "base", numeric: true });
  }

  /* rows  : array
     sort  : { key, dir }
     get   : (row, key) => value   — defaults to row[key]
     opts  : { tiebreak }          — key consulted when the sorted values tie */
  function sortRows(rows, sort, get, opts) {
    var list = (rows || []).slice();
    if (!sort || !sort.key) return list;
    var read = get || function (r, k) { return r ? r[k] : undefined; };
    var mult = sort.dir === "asc" ? 1 : -1;
    var tb = (opts && opts.tiebreak) || null;
    var idx = new Map();
    list.forEach(function (r, i) { idx.set(r, i); });
    list.sort(function (x, y) {
      var a = read(x, sort.key), b = read(y, sort.key);
      var am = isMissing(a), bm = isMissing(b);
      // Missing last in BOTH directions — so this comparison ignores `mult`.
      if (am && bm) return tieBreak(x, y);
      if (am) return 1;
      if (bm) return -1;
      var c = compareValues(a, b);
      if (c !== 0) return c * mult;
      return tieBreak(x, y);
    });
    function tieBreak(x, y) {
      if (tb) {
        var a = read(x, tb), b = read(y, tb);
        if (!isMissing(a) && !isMissing(b)) {
          var c = compareValues(a, b);
          if (c !== 0) return c;   // tiebreak is ALWAYS ascending, never flipped
        }
      }
      return idx.get(x) - idx.get(y);   // stable: original order wins
    }
    return list;
  }

  /* The next {key,dir} for a click on `key`. Same column flips; a new column
     starts at `startDir` (default "desc"). */
  function nextSort(sort, key, startDir) {
    var s = sort || {};
    if (s.key === key) return { key: key, dir: s.dir === "desc" ? "asc" : "desc" };
    return { key: key, dir: startDir || "desc" };
  }

  var API = { sortRows: sortRows, nextSort: nextSort, compareValues: compareValues, isMissing: isMissing };
  if (typeof module !== "undefined" && module.exports) module.exports = API;
  if (global) global.VD_SORT = API;
})(typeof window !== "undefined" ? window : globalThis);
