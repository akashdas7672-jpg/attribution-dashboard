"""Tests for the Data Sync feed-receipt endpoints (web/api.py).

Proves the server-computed verdict vocabulary the Feeds & fallback screen
renders: /api/transcripts/status wraps the transcript sweep_status() with a
verdict that walks unconfigured -> stale -> refused -> fresh from the sweep's
persisted state, never from client clock math.

The /api/x-text-tweets/status half of this file went with the X scrape chain on
2026-09-26 — A.I.R. carries the text/video/image class natively, so the weekly
CSV drop that endpoint reported on no longer exists. No pytest. Run directly:
    ./.venv/bin/python tests/web/test_feed_receipts.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="feed_receipts_test_"))
os.environ["ATTRIBUTION_DB_PATH"] = str(_TMP / "t.db")
os.environ["X_TEXT_TWEETS_DIR"] = str(_TMP / "drop")
os.environ["TITLE_INDEX_DIR"] = str(_TMP / "index")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT",
            "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
            "GOOGLE_OAUTH_REFRESH_TOKEN", "XCSV_DRIVE_FOLDER_ID"):
    os.environ.pop(var, None)  # start UNCONFIGURED; tests opt in per-case

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()
Path(os.environ["TITLE_INDEX_DIR"]).mkdir(parents=True, exist_ok=True)
client = TestClient(app)


def _configure_drive(on: bool) -> None:
    triple = ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
              "GOOGLE_OAUTH_REFRESH_TOKEN")
    for v in triple:
        if on:
            os.environ[v] = "test"
        else:
            os.environ.pop(v, None)




def test_transcripts_status_wraps_sweep_status_with_a_verdict():
    r = client.get("/api/transcripts/status")
    assert r.status_code == 200, r.text
    out = r.json()
    for k in ("coverage_through", "expected_drop_date",
              "pending_git_shards", "state"):
        assert k in out, f"transcript receipt lost key {k}: {sorted(out)}"
    assert "due" not in out, "`due` (retry throttle) must not ship in the receipt"
    # Drive triple popped above -> the verdict names the unconfigured feed.
    assert out["state"] == "unconfigured", out
    _configure_drive(True)
    try:
        out = client.get("/api/transcripts/status").json()
        # Empty temp index -> coverage behind the expected Monday -> stale.
        assert out["state"] == "stale", out
    finally:
        _configure_drive(False)


def main() -> int:
    tests = [
        test_transcripts_status_wraps_sweep_status_with_a_verdict,
    ]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"\nALL PASSED ({len(tests)} tests)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
