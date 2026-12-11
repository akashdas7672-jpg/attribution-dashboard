"""Tests for /api/post/{id} attribution resolution (web/api.py post_detail).

The regression that prompted this file: a Sprout post whose ClickUp ticket is
credited via the asset-drop FALLBACK rendered "Unattributed" in the detail
panel, while the editor's profile (which matches over the post_key bridge)
counted it. post_detail must resolve credits across the SAME bridge — a post
reachable from a profile can never be Unattributed.

Run: ./.venv/bin/python tests/web/test_post_detail.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ATTRIBUTION_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="pd_test_")) / "t.db")
for var in ("SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI", "RAILWAY_ENVIRONMENT"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from db import db  # noqa: E402
from web.api import app  # noqa: E402

db.init_db()
client = TestClient(app)

PERMALINK = "https://www.instagram.com/reel/BFakeFak046/"


def _seed():
    conn = db.get_connection()
    # The Sprout side: post + caption-stub content (NO credits on it).
    conn.execute("INSERT INTO content (content_id, title) VALUES ('sprout:igmed:9', 'caption stub')")
    conn.execute(
        "INSERT INTO posts (post_id, content_id, platform, handle, post_format, permalink, "
        "source, published_at) VALUES ('instagram:igmed:9', 'sprout:igmed:9', 'instagram', "
        "'Founder Pr-I-Me', 'INSTAGRAM_REEL', ?, 'sprout', '2026-05-01T10:00:00Z')",
        (PERMALINK,))
    # The ClickUp side: same permalink (query-string variant), credited content
    # via the asset-drop fallback, with ticket id + Drive url.
    conn.execute(
        "INSERT INTO content (content_id, title, clickup_task_id, source_drive_url) "
        "VALUES ('clickup:t1', '[IG REEL] bridge case', '87pjced5', "
        "'https://drive.google.com/drive/folders/1AbC')")
    conn.execute(
        "INSERT INTO posts (post_id, content_id, platform, permalink, source) "
        "VALUES ('instagram:hash1', 'clickup:t1', 'instagram', ?, 'clickup')",
        (PERMALINK + "?igsh=xyz",))
    conn.execute("INSERT INTO people (person_id, display_name, drive_email) "
                 "VALUES ('p1', 'Bram Ford', 'bram@example.com')")
    conn.execute("INSERT INTO credits (content_id, person_id, role, attribution_method) "
                 "VALUES ('clickup:t1', 'p1', 'editor', 'asset_provider_fallback')")
    # A bridgeless post for the honest-empty case.
    conn.execute(
        "INSERT INTO posts (post_id, platform, permalink, source, published_at) "
        "VALUES ('instagram:igmed:10', 'instagram', "
        "'https://www.instagram.com/reel/NOBRIDGExx/', 'sprout', '2026-05-02T10:00:00Z')")
    conn.commit()
    conn.close()


_seed()


def test_sprout_post_resolves_credit_over_the_bridge():
    r = client.get("/api/post/instagram:igmed:9").json()
    eds = r["editors"]
    assert len(eds) == 1 and eds[0]["display_name"] == "Bram Ford", eds
    assert eds[0]["attribution_method"] == "asset_provider_fallback"
    ct = r["content"]
    assert ct["content_id"] == "clickup:t1", "the ticket side must win as the content"
    assert ct["clickup_task_url"] == "https://app.clickup.com/t/87pjced5"
    assert ct["drive_link"] == "https://drive.google.com/drive/folders/1AbC"
    print("  ok: sprout post -> bridged ClickUp credit (asset-drop fallback) + ticket/drive links")


def test_direct_clickup_post_unchanged():
    r = client.get("/api/post/instagram:hash1").json()
    assert r["editors"] and r["editors"][0]["display_name"] == "Bram Ford"
    assert r["content"]["clickup_task_url"].endswith("/87pjced5")
    print("  ok: directly-linked clickup post resolves the same credit (no dupes)")


def test_bridgeless_post_stays_honestly_unattributed():
    r = client.get("/api/post/instagram:igmed:10").json()
    assert r["editors"] == [] and r["content"] is None
    print("  ok: no bridge, no content -> editors empty (honest), content null")


def main() -> int:
    tests = [test_sprout_post_resolves_credit_over_the_bridge,
             test_direct_clickup_post_unchanged,
             test_bridgeless_post_stays_honestly_unattributed]
    failed = 0
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL: {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  ERROR: {fn.__name__}: {type(exc).__name__}: {exc}")
    print("\n" + "=" * 52)
    print("ALL PASSED" if not failed else f"{failed} TEST(S) FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
