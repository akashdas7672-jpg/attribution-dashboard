"""READ-ONLY summary of attribution.db — Sprout-post analytics overview.

Opens the database in read-only mode (sqlite URI mode=ro) so it can never write.
Current metrics come from the v_post_metrics_latest view (most-recent snapshot
per post); we filter to source_system='sprout' so a post carrying snapshots from
multiple sources doesn't double-count.

Usage:
  python scripts/report.py
  ATTRIBUTION_DB_PATH=/path/to.db python scripts/report.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "attribution.db"


def db_path() -> Path:
    override = os.environ.get("ATTRIBUTION_DB_PATH")
    return Path(override).expanduser() if override else DEFAULT_DB_PATH


def connect_ro(path: Path) -> sqlite3.Connection:
    """Read-only connection — writes are impossible on this handle."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _fmt(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        value = int(value) if value.is_integer() else round(value, 4)
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def print_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    cells = [[_fmt(c) for c in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in cells:
        for i, c in enumerate(row):
            widths[i] = max(widths[i], len(c))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print("  " + line)
    print("  " + "  ".join("-" * widths[i] for i in range(len(headers))))
    if not cells:
        print("  (no rows)")
        return
    for row in cells:
        # right-align numeric-looking columns, left-align text
        out = [c.rjust(widths[i]) if _is_num(c) else c.ljust(widths[i])
               for i, c in enumerate(row)]
        print("  " + "  ".join(out))


def _is_num(s: str) -> bool:
    return bool(s) and s not in ("-",) and s.replace(",", "").replace(".", "").isdigit()


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def scalar(conn: sqlite3.Connection, query: str, params: tuple = ()) -> Any:
    return conn.execute(query, params).fetchone()[0]


def main() -> int:
    path = db_path()
    if not path.exists():
        print(f"[report] database not found: {path}", file=sys.stderr)
        return 2

    conn = connect_ro(path)
    try:
        # 1. Sprout posts total + how many have metrics.
        section("1. SPROUT POSTS — totals")
        total = scalar(conn, "SELECT COUNT(*) FROM posts WHERE source = 'sprout'")
        with_metrics = scalar(
            conn,
            """
            SELECT COUNT(DISTINCT p.post_id)
            FROM posts p
            JOIN v_post_metrics_latest m
              ON m.post_id = p.post_id AND m.source_system = 'sprout'
            WHERE p.source = 'sprout'
            """,
        )
        print(f"  sprout posts total       : {_fmt(total)}")
        print(f"  with a metrics snapshot  : {_fmt(with_metrics)}")
        print(f"  without metrics          : {_fmt(total - with_metrics)}")

        # 2. Count by platform (source='sprout').
        section("2. SPROUT POSTS — count by platform")
        rows = conn.execute(
            """
            SELECT platform, COUNT(*) AS n
            FROM posts WHERE source = 'sprout'
            GROUP BY platform ORDER BY n DESC, platform
            """
        ).fetchall()
        print_table(["platform", "posts"], [(r["platform"] or "(none)", r["n"]) for r in rows])

        # 3. Top 15 by views (video-leaning).
        section("3. TOP 15 POSTS BY VIEWS (views not null)")
        rows = conn.execute(
            """
            SELECT p.platform, p.handle, p.post_format, m.views, m.impressions, m.reach
            FROM posts p
            JOIN v_post_metrics_latest m
              ON m.post_id = p.post_id AND m.source_system = 'sprout'
            WHERE p.source = 'sprout' AND m.views IS NOT NULL
            ORDER BY m.views DESC
            LIMIT 15
            """
        ).fetchall()
        print_table(
            ["platform", "handle", "post_format", "views", "impressions", "reach"],
            [(r["platform"], (r["handle"] or "-")[:28], r["post_format"] or "-",
              r["views"], r["impressions"], r["reach"]) for r in rows],
        )

        # 4. Top 15 by impressions (catches non-video formats).
        section("4. TOP 15 POSTS BY IMPRESSIONS (catches carousels/text/statics)")
        rows = conn.execute(
            """
            SELECT p.platform, p.handle, p.post_format, m.impressions, m.views, m.reach
            FROM posts p
            JOIN v_post_metrics_latest m
              ON m.post_id = p.post_id AND m.source_system = 'sprout'
            WHERE p.source = 'sprout' AND m.impressions IS NOT NULL
            ORDER BY m.impressions DESC
            LIMIT 15
            """
        ).fetchall()
        print_table(
            ["platform", "handle", "post_format", "impressions", "views", "reach"],
            [(r["platform"], (r["handle"] or "-")[:28], r["post_format"] or "-",
              r["impressions"], r["views"], r["reach"]) for r in rows],
        )

        # 5. Count of posts by post_format (the format mix).
        section("5. SPROUT POSTS — count by post_format (format mix)")
        rows = conn.execute(
            """
            SELECT COALESCE(post_format, '(none)') AS fmt, COUNT(*) AS n
            FROM posts WHERE source = 'sprout'
            GROUP BY post_format ORDER BY n DESC, fmt
            """
        ).fetchall()
        print_table(["post_format", "posts"], [(r["fmt"], r["n"]) for r in rows])

        # 6. Distinct handles + top 10 handles by total views.
        section("6. HANDLES — distinct count + top 10 by total views")
        distinct_handles = scalar(
            conn, "SELECT COUNT(DISTINCT handle) FROM posts WHERE source = 'sprout'"
        )
        print(f"  distinct handles (source='sprout'): {_fmt(distinct_handles)}\n")
        rows = conn.execute(
            """
            SELECT p.handle,
                   COUNT(DISTINCT p.post_id) AS posts,
                   SUM(COALESCE(m.views, 0))  AS total_views
            FROM posts p
            JOIN v_post_metrics_latest m
              ON m.post_id = p.post_id AND m.source_system = 'sprout'
            WHERE p.source = 'sprout'
            GROUP BY p.handle
            ORDER BY total_views DESC, posts DESC
            LIMIT 10
            """
        ).fetchall()
        print_table(
            ["handle", "posts", "total_views"],
            [((r["handle"] or "-")[:40], r["posts"], r["total_views"]) for r in rows],
        )

        print("\nDone. Read-only report; nothing written.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
