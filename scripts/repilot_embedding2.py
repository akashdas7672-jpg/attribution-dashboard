"""Re-pilot: gemini-embedding-2-preview vs the recorded multimodalembedding@001 baseline.

Embeds every fixture image (47 candidates + 9 queries) via Vertex REST, caches to
/tmp/successor_emb.npz, recomputes the cosine ranking layer, and compares against
tests/fixtures/pilot/ground_truth.json + emb.npz. Also evaluates Matryoshka
truncations (1536/768) client-side from the same 3072-dim vectors. Read-only
against the repo; writes only /tmp.
"""
import base64
import json
import sys
import time
from pathlib import Path

import numpy as np
import requests
from google.oauth2 import service_account
from google.auth.transport.requests import Request

ROOT = Path("/Users/akash.das/attribution-dashboard")
FIX = ROOT / "tests" / "fixtures" / "pilot"
CACHE = Path("/tmp/successor_emb.npz")
MODEL = "gemini-embedding-2-preview"
URL = (f"https://us-central1-aiplatform.googleapis.com/v1/projects/founderhq-attribution/"
       f"locations/us-central1/publishers/google/models/{MODEL}:embedContent")

gt = json.loads((FIX / "ground_truth.json").read_text())
need = sorted(set(gt["candidate_field"]) | {q["query"] for q in gt["queries"]})

# ---------- embed (or load cache) ----------
if CACHE.exists():
    z = np.load(CACHE)
    new = {k: z[k] for k in z.files}
    print(f"loaded cache: {len(new)} vectors")
else:
    creds = service_account.Credentials.from_service_account_file(
        str(ROOT / "drive-credentials.json"),
        scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(Request())
    H = {"Authorization": f"Bearer {creds.token}", "Content-Type": "application/json"}
    new = {}
    t0 = time.time()
    for i, name in enumerate(need):
        b64 = base64.b64encode((FIX / "img" / f"{name}.jpg").read_bytes()).decode()
        body = {"content": {"parts": [{"inlineData": {"mimeType": "image/jpeg", "data": b64}}]}}
        for attempt in range(3):
            r = requests.post(URL, headers=H, json=body, timeout=90)
            if r.status_code == 200:
                break
            time.sleep(2 * (attempt + 1))
        r.raise_for_status()
        new[name] = np.array(r.json()["embedding"]["values"], dtype=np.float32)
        if (i + 1) % 10 == 0:
            print(f"  embedded {i+1}/{len(need)} ({time.time()-t0:.0f}s)")
    np.savez(CACHE, **new)
    print(f"embedded {len(new)} images in {time.time()-t0:.0f}s -> {CACHE} "
          f"({CACHE.stat().st_size/1024:.0f} KB)")

zb = np.load(FIX / "emb.npz")
old = {k: zb[k] for k in zb.files}

def cos(a, b):
    return float(a @ b) / ((np.linalg.norm(a) * np.linalg.norm(b)) + 1e-9)

def rank(vectors, qname, cands, dim=None):
    qv = vectors[qname]
    if dim:
        qv = qv[:dim]
    sims = []
    for c in cands:
        cv = vectors[c]
        if dim:
            cv = cv[:dim]
        sims.append((c, cos(qv, cv)))
    return sorted(sims, key=lambda kv: -kv[1])

cands = gt["candidate_field"]

def evaluate(vectors, label, dim=None):
    rows, correct = [], 0
    agree, agree_ok = 0, 0
    for q in gt["queries"]:
        sims = rank(vectors, q["query"], cands, dim)
        top1, top1_cos = sims[0]
        true_cos = dict(sims)[q["true"]]
        best_distr = max(s for c, s in sims if c != q["true"])
        ok = top1 == q["true"]
        correct += ok
        gpick = q["gemini_pick"]
        if gpick is not None and top1 == gpick:
            agree += 1
            agree_ok += ok
        rows.append({
            "query": q["query"], "ok": ok, "top1": top1,
            "true_cos": round(true_cos, 4), "best_distr": round(best_distr, 4),
            "margin": round(true_cos - best_distr, 4),
        })
    n = len(gt["queries"])
    agg = {
        "label": label, "top1_acc": f"{correct}/{n}",
        "agree_coverage": round(agree / n, 3),
        "agree_precision": round(agree_ok / agree, 3) if agree else None,
    }
    return rows, agg

results = {}
results["baseline@001 (1408)"] = evaluate(old, "baseline", None)
results["embedding-2 (3072)"] = evaluate(new, "successor-3072", None)
results["embedding-2 →1536"] = evaluate(new, "successor-1536", 1536)
results["embedding-2 →768"] = evaluate(new, "successor-768", 768)

print("\n===== PER-QUERY (baseline vs successor 3072) =====")
base_rows = results["baseline@001 (1408)"][0]
succ_rows = results["embedding-2 (3072)"][0]
print(f"{'query':14} {'base':4} {'b.true':7} {'b.marg':7} | {'succ':4} {'s.true':7} {'s.marg':7}  s.top1-if-wrong")
for b, s in zip(base_rows, succ_rows):
    print(f"{b['query']:14} {'OK' if b['ok'] else 'MISS':4} {b['true_cos']:7} {b['margin']:7} | "
          f"{'OK' if s['ok'] else 'MISS':4} {s['true_cos']:7} {s['margin']:7}  "
          f"{'' if s['ok'] else s['top1']}")

print("\n===== AGGREGATES =====")
for label, (rows, agg) in results.items():
    print(f"{label:22} top1={agg['top1_acc']}  agree(cov/prec vs recorded gemini)="
          f"{agg['agree_coverage']}/{agg['agree_precision']}")

print("\nnpz: baseline 1408-dim float64", f"{(FIX/'emb.npz').stat().st_size/1024:.0f}KB",
      "| successor 3072-dim float32", f"{CACHE.stat().st_size/1024:.0f}KB")
