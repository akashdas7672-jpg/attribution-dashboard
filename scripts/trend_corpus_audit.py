"""Precision audit for the trend->corpus matcher — the gate that keeps it downstream-dark.

Runs the matcher over the GOLD SET (the 9 real fixture trends + ~50 hand-picked historical
trends) against the real frozen corpus + real content, and emits:

  1. audit_cards.json          — every trend's tier + claim + full evidence bundle
  2. trend_corpus_labeling.html — a self-contained labeling console for a human to work
                                   through: accept/reject each Tier A/B claim ("would a
                                   producer trust 'Founder has material on this' from this
                                   evidence?") and spot-check abstains for false negatives
  3. abstention_spotcheck.json  — the abstained trends to hand-search

Then, once labelled and exported:

  python -m scripts.trend_corpus_audit --gate labels.json

computes Tier A precision (gate >= 0.90), Tier B precision (gate >= 0.80), and the
abstention false-negative rate. Nothing surfaces in any UI until the gates hold.

READ-ONLY: reads our own DB (content) + the frozen index; writes only local artifact files.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from db import db  # noqa: E402
from matcher.trend_corpus.anchors import load_alias_table  # noqa: E402
from matcher.trend_corpus.corpus_index import CorpusIndex, coverage_through, load_content_hooks  # noqa: E402
from matcher.trend_corpus.match import match_trend  # noqa: E402

A_THRESHOLD = 0.90
B_THRESHOLD = 0.80

_FIXTURE = ROOT / "tests" / "fixtures" / "trend_report_2026-07-10.json"
_GOLD = ROOT / "matcher" / "trend_corpus" / "gold_trends.json"


# --------------------------------------------------------------------------- #
# gold set + matching
# --------------------------------------------------------------------------- #
def load_gold(fixture_path: Path = _FIXTURE, gold_path: Path = _GOLD) -> List[dict]:
    """The audit inputs: 9 real fixture trends (source='fixture') + curated historical
    trends (source='historical'). Inputs only — never pre-labelled."""
    trends: List[dict] = []
    try:
        fx = json.loads(fixture_path.read_text())
        for t in fx.get("unmatched_trends", []):
            trends.append({"id": t["id"], "trend_name": t["trend_name"],
                           "category": "fixture", "source": "fixture"})
    except Exception as exc:  # noqa: BLE001
        print(f"[audit] fixture load failed ({exc}) — continuing with gold only", file=sys.stderr)
    try:
        gold = json.loads(gold_path.read_text())
        for t in gold.get("trends", []):
            trends.append({"id": t["id"], "trend_name": t["trend_name"],
                           "category": t.get("category", ""), "source": "historical"})
    except Exception as exc:  # noqa: BLE001
        print(f"[audit] gold load failed ({exc})", file=sys.stderr)
    return trends


def run_gold(trends: List[dict], index: CorpusIndex, hooks, table) -> List[dict]:
    """Match every gold trend into a card dict (id + input + tier + claim + evidence)."""
    cards = []
    for t in trends:
        r = match_trend(t["trend_name"], index, hooks, table)
        cards.append({
            "id": t["id"], "trend_name": t["trend_name"],
            "category": t["category"], "source": t["source"],
            "tier": r.tier, "abstain_reason": r.abstain_reason, "claim": r.claim,
            "anchors": r.anchors, "evidence": r.evidence_bundle(),
            "coverage_through": r.coverage_through,
        })
    return cards


# --------------------------------------------------------------------------- #
# gate computation
# --------------------------------------------------------------------------- #
def compute_gates(cards: List[dict], labels: dict) -> dict:
    """labels = {"claims": {id: 'accept'|'reject'|'unsure'},
                 "abstention": {id: {"found_material": bool, "note": str}}}.
    A tier gate holds only when its precision meets the threshold AND every card of that
    tier is decided (no unsure, no unlabelled) — 'nothing surfaces until I've labelled and
    the gates hold'."""
    claims = labels.get("claims", {})
    abst = labels.get("abstention", {})

    def summarize(tier: str):
        group = [c for c in cards if c["tier"] == tier]
        acc = sum(1 for c in group if claims.get(c["id"]) == "accept")
        rej = sum(1 for c in group if claims.get(c["id"]) == "reject")
        uns = sum(1 for c in group if claims.get(c["id"]) == "unsure")
        unl = len(group) - acc - rej - uns
        decided = acc + rej
        precision = (acc / decided) if decided else None
        return {"n": len(group), "accept": acc, "reject": rej, "unsure": uns,
                "unlabelled": unl, "precision": precision}

    def gate(s, thr):
        if s["n"] == 0:
            return True  # vacuous — no cards of this tier to surface
        return (s["precision"] is not None and s["precision"] >= thr
                and s["unsure"] == 0 and s["unlabelled"] == 0)

    ra, rb = summarize("A"), summarize("B")
    absc = [c for c in cards if c["tier"] == "abstain"]
    checked = [c for c in absc if c["id"] in abst]
    found = [c for c in checked if abst[c["id"]].get("found_material")]
    fn_rate = (len(found) / len(checked)) if checked else None

    return {
        "tier_a": {**ra, "threshold": A_THRESHOLD, "pass": gate(ra, A_THRESHOLD)},
        "tier_b": {**rb, "threshold": B_THRESHOLD, "pass": gate(rb, B_THRESHOLD)},
        "abstention": {"total": len(absc), "checked": len(checked),
                       "found_material": len(found), "fn_rate": fn_rate,
                       "missed": [c["id"] for c in found]},
        "gates_hold": gate(ra, A_THRESHOLD) and gate(rb, B_THRESHOLD),
    }


def _print_gate_report(rep: dict) -> None:
    def line(name, s):
        p = "n/a" if s["precision"] is None else f"{s['precision']:.2f}"
        mark = "PASS" if s["pass"] else "FAIL"
        print(f"  {name}: n={s['n']} accept={s['accept']} reject={s['reject']} "
              f"unsure={s['unsure']} unlabelled={s['unlabelled']} "
              f"precision={p} (>= {s['threshold']}) -> {mark}")
    print("Precision gates:")
    line("Tier A", rep["tier_a"])
    line("Tier B", rep["tier_b"])
    ab = rep["abstention"]
    fn = "n/a" if ab["fn_rate"] is None else f"{ab['fn_rate']:.2f}"
    print(f"  Abstention spot-check: checked={ab['checked']}/{ab['total']} "
          f"found_material={ab['found_material']} false-negative-rate={fn}")
    print(f"\nGATES {'HOLD — matcher is eligible to surface' if rep['gates_hold'] else 'DO NOT HOLD — stays downstream-dark'}.")


# --------------------------------------------------------------------------- #
# labeling artifact (self-contained HTML)
# --------------------------------------------------------------------------- #
def build_labeling_html(cards: List[dict]) -> str:
    counts = {"A": 0, "B": 0, "abstain": 0}
    for c in cards:
        counts[c["tier"]] = counts.get(c["tier"], 0) + 1
    meta = {
        "coverage_through": coverage_through(),
        "a_threshold": A_THRESHOLD, "b_threshold": B_THRESHOLD,
        "counts": counts, "total": len(cards),
    }
    # ensure_ascii=True -> the injected data is pure ASCII (\uXXXX escapes), so transcript
    # curly quotes / em-dashes render correctly no matter what charset the host declares.
    return (_HTML_TEMPLATE
            .replace("__CARDS_JSON__", json.dumps(cards, ensure_ascii=True))
            .replace("__META_JSON__", json.dumps(meta, ensure_ascii=True)))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build(out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    trends = load_gold()
    if not trends:
        print("[audit] no gold trends loaded — aborting", file=sys.stderr)
        return 1
    try:
        index = CorpusIndex().ensure()
    except FileNotFoundError as exc:
        print(f"[audit] transcript index unavailable ({exc})", file=sys.stderr)
        return 1
    conn = db.get_connection()
    try:
        hooks = load_content_hooks(conn)
    finally:
        conn.close()
    table = load_alias_table()
    cards = run_gold(trends, index, hooks, table)
    index.close()

    (out_dir / "audit_cards.json").write_text(json.dumps(cards, ensure_ascii=False, indent=2))
    absc = [{"id": c["id"], "trend_name": c["trend_name"], "anchors": c["anchors"],
             "abstain_reason": c["abstain_reason"]} for c in cards if c["tier"] == "abstain"]
    (out_dir / "abstention_spotcheck.json").write_text(json.dumps(absc, ensure_ascii=False, indent=2))
    (out_dir / "trend_corpus_labeling.html").write_text(build_labeling_html(cards))

    counts = {"A": 0, "B": 0, "abstain": 0}
    for c in cards:
        counts[c["tier"]] = counts.get(c["tier"], 0) + 1
    print(f"audit: {len(cards)} trends -> {counts['A']} Tier A / {counts['B']} Tier B / "
          f"{counts['abstain']} abstain")
    print(f"  wrote {out_dir/'audit_cards.json'}")
    print(f"  wrote {out_dir/'abstention_spotcheck.json'}")
    print(f"  wrote {out_dir/'trend_corpus_labeling.html'}  (publish this to label)")
    return 0


def _gate(cards_path: Path, labels_path: Path) -> int:
    cards = json.loads(cards_path.read_text())
    labels = json.loads(labels_path.read_text())
    rep = compute_gates(cards, labels)
    _print_gate_report(rep)
    return 0 if rep["gates_hold"] else 2


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Trend->corpus matcher precision audit.")
    ap.add_argument("--out", default=str(ROOT / "var" / "trend_corpus_audit"),
                    help="output dir for cards + labeling artifact")
    ap.add_argument("--gate", dest="labels", default=None,
                    help="compute gates from an exported labels.json (uses --cards)")
    ap.add_argument("--cards", default=None, help="audit_cards.json for --gate (default: <out>/audit_cards.json)")
    args = ap.parse_args(argv)
    out = Path(args.out)
    if args.labels:
        cards_path = Path(args.cards) if args.cards else out / "audit_cards.json"
        return _gate(cards_path, Path(args.labels))
    return _build(out)


# --------------------------------------------------------------------------- #
# HTML template (self-contained; __CARDS_JSON__ / __META_JSON__ injected)
# --------------------------------------------------------------------------- #
_HTML_TEMPLATE = r"""<div id="app"></div>
<style>
:root{
  --ground:#f6f6f3; --surface:#ffffff; --surface-2:#efefea; --ink:#1b1d1f; --muted:#63666b;
  --line:#e2e2dc; --accent:#0d7d74; --accent-ink:#0a5f58;
  --good:#15803d; --good-bg:#e7f4ec; --bad:#c02626; --bad-bg:#fbeaea;
  --warn:#b45309; --warn-bg:#fbf0df; --info:#1d4ed8;
  --radius:10px; --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;
  --sans:ui-sans-serif,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
}
@media (prefers-color-scheme:dark){:root{
  --ground:#161719; --surface:#1e2022; --surface-2:#26292c; --ink:#e9e9e6; --muted:#9a9ea3;
  --line:#31343700; --line:#313437; --accent:#3fb9ad; --accent-ink:#63d0c4;
  --good:#4ade80; --good-bg:#12301f; --bad:#f87171; --bad-bg:#33191a;
  --warn:#fbbf24; --warn-bg:#33280f; --info:#93b4ff;
}}
:root[data-theme="dark"]{
  --ground:#161719; --surface:#1e2022; --surface-2:#26292c; --ink:#e9e9e6; --muted:#9a9ea3;
  --line:#313437; --accent:#3fb9ad; --accent-ink:#63d0c4;
  --good:#4ade80; --good-bg:#12301f; --bad:#f87171; --bad-bg:#33191a;
  --warn:#fbbf24; --warn-bg:#33280f; --info:#93b4ff;
}
:root[data-theme="light"]{
  --ground:#f6f6f3; --surface:#ffffff; --surface-2:#efefea; --ink:#1b1d1f; --muted:#63666b;
  --line:#e2e2dc; --accent:#0d7d74; --accent-ink:#0a5f58;
  --good:#15803d; --good-bg:#e7f4ec; --bad:#c02626; --bad-bg:#fbeaea;
  --warn:#b45309; --warn-bg:#fbf0df; --info:#1d4ed8;
}
*{box-sizing:border-box}
body{margin:0}
#app{font-family:var(--sans); color:var(--ink); background:var(--ground);
  line-height:1.5; -webkit-font-smoothing:antialiased; padding:0 0 6rem;}
.wrap{max-width:920px; margin:0 auto; padding:0 20px}
h1{font-size:1.5rem; margin:0 0 .2rem; letter-spacing:-.01em}
.sub{color:var(--muted); font-size:.9rem; margin:0}
.tnum{font-variant-numeric:tabular-nums}
.mono{font-family:var(--mono)}

/* sticky gate bar */
.gatebar{position:sticky; top:0; z-index:5; background:var(--surface);
  border-bottom:1px solid var(--line); padding:12px 0; margin-bottom:22px;
  box-shadow:0 1px 0 rgba(0,0,0,.02)}
.gaterow{display:flex; flex-wrap:wrap; gap:10px 18px; align-items:center}
.stat{display:flex; flex-direction:column; gap:1px}
.stat .k{font-size:.66rem; text-transform:uppercase; letter-spacing:.06em; color:var(--muted)}
.stat .v{font-size:1.15rem; font-weight:650; font-variant-numeric:tabular-nums}
.spacer{flex:1}
.pill{display:inline-flex; align-items:center; gap:6px; font-size:.78rem; font-weight:600;
  padding:4px 10px; border-radius:999px; border:1px solid var(--line)}
.pill .dot{width:8px; height:8px; border-radius:50%}
.pill.pass{color:var(--good); background:var(--good-bg); border-color:transparent}
.pill.pass .dot{background:var(--good)}
.pill.fail{color:var(--bad); background:var(--bad-bg); border-color:transparent}
.pill.fail .dot{background:var(--bad)}
.btn{font:inherit; font-size:.82rem; font-weight:600; cursor:pointer; color:var(--surface);
  background:var(--accent); border:0; padding:8px 14px; border-radius:8px}
.btn:hover{background:var(--accent-ink)}
.btn.ghost{background:transparent; color:var(--accent); border:1px solid var(--line)}
.btn:focus-visible{outline:2px solid var(--accent); outline-offset:2px}

h2.sec{font-size:.8rem; text-transform:uppercase; letter-spacing:.08em; color:var(--muted);
  margin:30px 0 12px; padding-bottom:8px; border-bottom:1px solid var(--line)}

.card{background:var(--surface); border:1px solid var(--line); border-radius:var(--radius);
  padding:16px 18px; margin-bottom:14px}
.card.decided-accept{border-left:4px solid var(--good)}
.card.decided-reject{border-left:4px solid var(--bad)}
.card.decided-unsure{border-left:4px solid var(--warn)}
.chead{display:flex; align-items:baseline; gap:10px; flex-wrap:wrap}
.tname{font-size:1.08rem; font-weight:650; letter-spacing:-.01em}
.badge{font-size:.68rem; font-weight:700; padding:2px 8px; border-radius:6px; letter-spacing:.03em}
.badge.A{background:var(--accent); color:var(--surface)}
.badge.B{background:transparent; color:var(--accent); border:1px solid var(--accent)}
.badge.abstain{background:var(--surface-2); color:var(--muted)}
.tag{font-size:.7rem; color:var(--muted); font-family:var(--mono)}
.claim{margin:10px 0 12px; font-size:.98rem}
.claim .qmark{color:var(--muted)}

.ev{margin:10px 0 0; border-top:1px dashed var(--line); padding-top:10px}
.ev h4{margin:0 0 7px; font-size:.7rem; text-transform:uppercase; letter-spacing:.06em; color:var(--muted)}
.ev h4 .ct{color:var(--ink); font-family:var(--mono)}
.evrow{display:flex; gap:9px; padding:6px 0; border-bottom:1px solid var(--line)}
.evrow:last-child{border-bottom:0}
.evrow .yr{font-family:var(--mono); font-size:.74rem; color:var(--muted); min-width:3.2em; padding-top:2px}
.evrow .body{flex:1; min-width:0}
.evrow a{color:var(--info); text-decoration:none; font-weight:600; font-size:.9rem}
.evrow a:hover{text-decoration:underline}
.excerpt{color:var(--muted); font-size:.85rem; margin-top:2px}
.mini{font-size:.68rem; padding:1px 6px; border-radius:5px; margin-left:6px; white-space:nowrap}
.mini.arch{background:var(--warn-bg); color:var(--warn)}
.mini.alias{background:var(--surface-2); color:var(--accent-ink)}
.mini.ticket{background:var(--good-bg); color:var(--good)}
.mini.noticket{background:var(--surface-2); color:var(--muted)}
.guard{font-size:.8rem; color:var(--warn); margin-top:8px}

.choices{display:flex; gap:8px; margin-top:14px}
.choice{flex:0 0 auto}
.choice input{position:absolute; opacity:0; width:0; height:0}
.choice label{display:inline-block; font-size:.82rem; font-weight:600; padding:7px 14px;
  border:1px solid var(--line); border-radius:8px; cursor:pointer; color:var(--muted); user-select:none}
.choice input:checked + label{color:var(--surface)}
.choice.acc input:checked + label{background:var(--good); border-color:var(--good)}
.choice.rej input:checked + label{background:var(--bad); border-color:var(--bad)}
.choice.uns input:checked + label{background:var(--warn); border-color:var(--warn)}
.choice input:focus-visible + label{outline:2px solid var(--accent); outline-offset:2px}

.abrow{display:flex; gap:12px; align-items:flex-start; background:var(--surface);
  border:1px solid var(--line); border-radius:var(--radius); padding:12px 14px; margin-bottom:9px}
.abrow .b{flex:1; min-width:0}
.abrow .rz{font-size:.7rem; font-family:var(--mono); color:var(--muted)}
.abrow .fm{display:flex; align-items:center; gap:7px; font-size:.82rem; white-space:nowrap; padding-top:2px}
.note{width:100%; margin-top:7px; font:inherit; font-size:.82rem; padding:6px 8px;
  border:1px solid var(--line); border-radius:6px; background:var(--ground); color:var(--ink)}
.hint{color:var(--muted); font-size:.85rem; margin:.4rem 0 1rem}
.hidden{display:none}
@media (max-width:560px){.abrow{flex-direction:column}}
</style>

<script>
const CARDS = __CARDS_JSON__;
const META = __META_JSON__;
const LS = "trendCorpusLabels.v1";
let store = load();

function load(){ try{ return JSON.parse(localStorage.getItem(LS)) || {claims:{},abstention:{}} }
  catch(e){ return {claims:{},abstention:{}} } }
function save(){ localStorage.setItem(LS, JSON.stringify(store)); render(); }
function esc(s){ return (s==null?"":String(s)).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }

function ytSearch(name){ return "https://www.youtube.com/@founderhq/search?query="+encodeURIComponent(name); }

function evidenceHTML(c){
  const ev = c.evidence || {}; let h = "";
  const cm = ev.channel_material || [];
  if(cm.length){
    h += '<div class="ev"><h4>Channel material &middot; transcript <span class="ct">('+cm.length+')</span></h4>';
    cm.forEach(m=>{
      h += '<div class="evrow"><div class="yr">'+esc(m.year||"?")+'</div><div class="body">'+
        '<a href="'+esc(m.watch_url)+'" target="_blank" rel="noopener">'+esc(m.title||"(untitled)")+'</a>'+
        (m.archival?'<span class="mini arch">archival</span>':'')+
        (m.alias_of?'<span class="mini alias">via "'+esc(m.alias_of)+'"</span>':'')+
        '<div class="excerpt">&ldquo;'+esc(m.excerpt||"")+'&rdquo;</div></div></div>';
    });
    h += '</div>';
  }
  const pp = ev.published_packaging || [];
  if(pp.length){
    h += '<div class="ev"><h4>Published packaging &middot; our content <span class="ct">('+pp.length+')</span></h4>';
    pp.forEach(p=>{
      const link = p.clickup_url ? '<a href="'+esc(p.clickup_url)+'" target="_blank" rel="noopener">'+esc(p.hook||"(hook)")+'</a>' : esc(p.hook||"(hook)");
      h += '<div class="evrow"><div class="yr">'+esc((p.date||"").slice(0,7)||"&mdash;")+'</div><div class="body">'+
        link + (p.platform?'<span class="mini noticket">'+esc(p.platform)+'</span>':'') +
        (p.has_ticket?'<span class="mini ticket">ticket</span>':'<span class="mini noticket">no ticket</span>')+
        '</div></div>';
    });
    h += '</div>';
  }
  if(ev.sense_guard){
    const g = ev.sense_guard;
    h += '<div class="guard">Sense guard on &ldquo;'+esc(g.anchor)+'&rdquo;: '+(g.satisfied?'satisfied':'require_any = '+esc((g.require_any||[]).join(", ")))+'</div>';
  }
  return h;
}

function claimCard(c){
  const choice = store.claims[c.id] || "";
  const dec = choice ? (" decided-"+choice) : "";
  const opt = (val,lbl,cls)=>'<span class="choice '+cls+'"><input type="radio" id="'+c.id+'-'+val+'" name="lab-'+c.id+'" '+(choice===val?'checked':'')+' onchange="setClaim(\''+c.id+'\',\''+val+'\')"><label for="'+c.id+'-'+val+'">'+lbl+'</label></span>';
  return '<div class="card'+dec+'">'+
    '<div class="chead"><span class="tname">'+esc(c.trend_name)+'</span>'+
      '<span class="badge '+c.tier+'">Tier '+c.tier+'</span>'+
      '<span class="tag">'+esc(c.source)+' &middot; '+esc(c.category)+'</span></div>'+
    '<div class="claim">'+esc(c.claim||"")+'</div>'+
    evidenceHTML(c)+
    '<div class="choices">'+opt("accept","&#10003; Trust it","acc")+opt("reject","&#10007; Reject","rej")+opt("unsure","? Unsure","uns")+'</div>'+
  '</div>';
}

function abstainRow(c){
  const st = store.abstention[c.id] || {};
  const anchors = (c.anchors||[]).map(a=>a.phrase).join(", ") || "&mdash;";
  return '<div class="abrow"><div class="b">'+
    '<span class="tname" style="font-size:.98rem">'+esc(c.trend_name)+'</span> '+
    '<span class="rz">'+esc(c.abstain_reason||"")+'</span>'+
    '<div class="rz" style="margin-top:3px">anchors: '+esc(anchors)+' &middot; '+
      '<a href="'+ytSearch(c.trend_name)+'" target="_blank" rel="noopener">hand-search Founder\'s channel &#8599;</a></div>'+
    '<input class="note" placeholder="note (optional): what did you find?" value="'+esc(st.note||"")+'" '+
      'oninput="setNote(\''+c.id+'\',this.value)"></div>'+
    '<label class="fm"><input type="checkbox" '+(st.found_material?'checked':'')+' '+
      'onchange="setFound(\''+c.id+'\',this.checked)"> found material</label></div>';
}

function setClaim(id,v){ store.claims[id]=v; save(); }
function setFound(id,v){ store.abstention[id]=Object.assign({}, store.abstention[id], {found_material:v}); save(); }
function setNote(id,v){ store.abstention[id]=Object.assign({}, store.abstention[id], {note:v}); localStorage.setItem(LS, JSON.stringify(store)); }

function gates(){
  const g={A:{a:0,r:0,u:0,n:0},B:{a:0,r:0,u:0,n:0}};
  CARDS.forEach(c=>{ if(c.tier==="A"||c.tier==="B"){ const s=g[c.tier]; s.n++;
    const l=store.claims[c.id]; if(l==="accept")s.a++; else if(l==="reject")s.r++; else if(l==="unsure")s.u++; }});
  const calc=(s,thr)=>{ const dec=s.a+s.r; const p=dec?s.a/dec:null; const unl=s.n-s.a-s.r-s.u;
    const pass = s.n===0 || (p!==null && p>=thr && s.u===0 && unl===0); return {p,pass,unl,...s}; };
  return {A:calc(g.A,META.a_threshold), B:calc(g.B,META.b_threshold)};
}

function render(){
  const claimCards = CARDS.filter(c=>c.tier==="A"||c.tier==="B");
  const abstains = CARDS.filter(c=>c.tier==="abstain");
  const g = gates();
  const pct = x => x.p===null ? "&mdash;" : (x.p*100).toFixed(0)+"%";
  const pill = (name,x,thr)=>'<span class="pill '+(x.pass?"pass":"fail")+'"><span class="dot"></span>'+
    name+' '+pct(x)+' <span style="opacity:.7">/ '+Math.round(thr*100)+'%'+(x.unl?(" &middot; "+x.unl+" left"):"")+'</span></span>';
  const labelled = CARDS.filter(c=>(c.tier==="A"||c.tier==="B")&&store.claims[c.id]).length;

  document.getElementById("app").innerHTML =
  '<div class="gatebar"><div class="wrap gaterow">'+
    '<div class="stat"><span class="k">Tier A</span><span class="v tnum">'+META.counts.A+'</span></div>'+
    '<div class="stat"><span class="k">Tier B</span><span class="v tnum">'+META.counts.B+'</span></div>'+
    '<div class="stat"><span class="k">Abstain</span><span class="v tnum">'+META.counts.abstain+'</span></div>'+
    '<div class="stat"><span class="k">Labelled</span><span class="v tnum">'+labelled+' / '+claimCards.length+'</span></div>'+
    '<div class="spacer"></div>'+ pill("A",g.A,META.a_threshold)+pill("B",g.B,META.b_threshold)+
    '<button class="btn ghost" onclick="exportLabels()">Export labels</button>'+
    '<button class="btn ghost" onclick="resetAll()">Reset</button>'+
  '</div></div>'+
  '<div class="wrap">'+
    '<h1>Trend &rarr; corpus matcher &middot; precision audit</h1>'+
    '<p class="sub">Judge each claim: <em>would a producer trust &ldquo;Founder has material on this&rdquo; from this evidence?</em> '+
      'Transcript coverage through '+esc(META.coverage_through)+'. Gates: Tier A &ge; '+Math.round(META.a_threshold*100)+'%, Tier B &ge; '+Math.round(META.b_threshold*100)+'% &mdash; and every claim decided.</p>'+
    '<h2 class="sec">Claim cards &middot; '+claimCards.length+' (Tier A / B)</h2>'+
    (claimCards.length? claimCards.map(claimCard).join("") : '<p class="hint">No Tier A/B claims in this run.</p>')+
    '<h2 class="sec">Abstention spot-check &middot; '+abstains.length+'</h2>'+
    '<p class="hint">Hand-search a sample: did the matcher miss real material? Tick &ldquo;found material&rdquo; to record a false negative.</p>'+
    abstains.map(abstainRow).join("")+
  '</div>';
}

function exportLabels(){
  const json = JSON.stringify(store,null,2);
  // 1) best-effort file download (works when NOT in the sandboxed preview iframe)
  try{
    const blob=new Blob([json],{type:"application/json"});
    const a=document.createElement("a"); a.href=URL.createObjectURL(blob);
    a.download="trend_corpus_labels.json"; document.body.appendChild(a);
    a.click(); a.remove(); URL.revokeObjectURL(a.href);
  }catch(e){}
  // 2) ALWAYS show a copy-paste box — the artifact preview blocks downloads silently,
  //    so this is the reliable path: copy the JSON and paste it back into chat.
  showExport(json);
}
function showExport(json){
  let ov=document.getElementById("exportOverlay");
  if(!ov){
    ov=document.createElement("div"); ov.id="exportOverlay";
    ov.style.cssText="position:fixed;inset:0;background:rgba(0,0,0,.62);display:flex;"+
      "align-items:center;justify-content:center;z-index:9999;padding:20px";
    ov.innerHTML=
      '<div style="background:#17171b;color:#e8e8ea;max-width:760px;width:100%;max-height:82vh;'+
      'display:flex;flex-direction:column;border-radius:12px;padding:18px;box-shadow:0 12px 48px rgba(0,0,0,.5)">'+
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:6px">'+
          '<strong>Your labels &mdash; copy this JSON, paste it back in chat</strong>'+
          '<button class="btn ghost" onclick="document.getElementById(\'exportOverlay\').style.display=\'none\'">Close</button>'+
        '</div>'+
        '<p class="hint" style="margin:.2rem 0 .6rem">The preview sandbox blocks file downloads, so no file was saved. '+
          'The text below is selected for you &mdash; press &#8984;/Ctrl&#8203;+C (or Copy), then paste it to me.</p>'+
        '<textarea id="exportText" readonly spellcheck="false" style="width:100%;flex:1;min-height:300px;'+
          'font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;line-height:1.4;color:#e8e8ea;'+
          'background:#0e0e11;border:1px solid #333;border-radius:8px;padding:10px;resize:vertical"></textarea>'+
        '<div style="display:flex;align-items:center;gap:12px;margin-top:10px">'+
          '<button class="btn" onclick="copyExport()">Copy to clipboard</button>'+
          '<span id="copyOK" style="color:#4ade80;font-size:.85rem"></span></div>'+
      '</div>';
    document.body.appendChild(ov);
  }
  ov.style.display="flex";
  const ta=document.getElementById("exportText"); ta.value=json;
  document.getElementById("copyOK").textContent="";
  setTimeout(()=>{ ta.focus(); ta.select(); },30);
}
function copyExport(){
  const ta=document.getElementById("exportText"); ta.focus(); ta.select();
  const ok=()=>{ document.getElementById("copyOK").textContent="copied ✓"; };
  const fallback=()=>{ try{ document.execCommand("copy"); ok(); }catch(e){} };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(ta.value).then(ok, fallback);
  } else { fallback(); }
}
function resetAll(){ if(confirm("Clear all labels on this device?")){ store={claims:{},abstention:{}}; save(); } }

render();
</script>
"""


if __name__ == "__main__":
    raise SystemExit(main())
