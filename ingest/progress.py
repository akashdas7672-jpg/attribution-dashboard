"""One checkpoint, banked per ITEM — so a stall costs one unit of work, not a chunk.

WHY THIS EXISTS. Three modules had grown their own near-identical checkpoint
(suggest_links, backtest, drive_link_backfill), and all three banked progress at
the END OF A CHUNK. That is only resumable if chunks finish. On 2026-10-01 the
backtest ran 18 minutes without banking a single row: each ticket calls A.I.R.,
whose client allows 120s with 3 retries, so one slow upstream can hold a 40-item
chunk for hours — and the service's "Sleep when idle" then killed the container
and took the whole unbanked chunk with it. Chunked, and still all-or-nothing.

So the unit of durability here is the ITEM. `mark()` records one finished item
and persists on a time budget; a crash, a sleep, or a dropped session loses at
most the item in flight plus whatever the flush interval allows.

CONFIG FENCING. "done" means "done under THESE parameters". A checkpoint written
under a different config is not inherited — it is reported and discarded. The
fence keys on parameters only, so it CANNOT see that the underlying data moved;
that is what `resume=False` is for, and why callers that re-measure after a
backfill must pass it.

ATOMIC WRITES. tmp + replace, so a reader (or the next run) never sees a
half-written file — the same rule air_taxonomy's cache follows.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def default_dir() -> Path:
    d = Path(os.environ.get("DATA_DIR") or "/data")
    return d if d.is_dir() else Path(".")


class Checkpoint:
    """Resumable progress for a long pass. See the module docstring."""

    def __init__(self, name: str, config: dict, resume: bool = True,
                 path: Optional[str] = None, flush_every_s: float = 5.0):
        self.path = Path(path) if path else (default_dir() / f"{name}_progress.json")
        self.config = config
        self.flush_every_s = flush_every_s
        self.done: set = set()
        self.totals: dict = {}
        self.note: Optional[str] = None
        self.write_failures = 0
        self._last_flush = 0.0
        if resume and self.path.is_file():
            try:
                raw = json.loads(self.path.read_text())
                if raw.get("config") == config:
                    self.done = set(raw.get("done") or [])
                    self.totals = raw.get("totals") or {}
                else:
                    self.note = "ignored a checkpoint from a different config; starting clean"
            except Exception:  # noqa: BLE001 — a corrupt checkpoint is not a crash
                self.note = "checkpoint unreadable; starting clean"

    def todo(self, keys) -> list:
        return [k for k in keys if k not in self.done]

    def mark(self, key: Any, force_flush: bool = False) -> None:
        """Record ONE finished item, persisting on the flush budget."""
        self.done.add(key)
        now = time.time()
        if force_flush or (now - self._last_flush) >= self.flush_every_s:
            self.save()

    def add(self, field: str, n: int = 1) -> None:
        self.totals[field] = int(self.totals.get(field) or 0) + n

    def merge(self, counters: dict, keys) -> None:
        for k in keys:
            self.totals[k] = int(self.totals.get(k) or 0) + int(counters.get(k) or 0)

    def merge_dicts(self, counters: dict, keys) -> None:
        for k in keys:
            acc = self.totals.setdefault(k, {})
            for kk, vv in (counters.get(k) or {}).items():
                acc[kk] = acc.get(kk, 0) + vv

    def save(self) -> None:
        self._last_flush = time.time()
        payload = {"config": self.config, "done": sorted(self.done), "totals": self.totals,
                   "updated_at": datetime.now(timezone.utc).isoformat()}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload))
            tmp.replace(self.path)       # atomic: never a half-written checkpoint
        except OSError:
            self.write_failures += 1     # counted, never fatal — see test


class StallWatchdog:
    """Fail a long run that stops making progress, instead of squatting forever.

    🔴 WHY. On 2026-10-04 a diagnostic backtest hung on ticket 352 and sat there.
    It held no lock and raised nothing — it simply stopped, while still holding
    its process and competing for IO on a network-attached volume. With the page
    cache cold, the review queue's own query went from 17ms to 15,655ms and the
    REVIEW QUEUE TIMED OUT FOR THE OPERATOR. A background job took down the
    foreground one.

    The per-ticket heartbeat made the stall visible (ten minutes of silence on a
    known ticket number, where without it slow and stuck look identical), but
    visible is not the same as handled: it still needed a human to notice and
    kill it.

    A long run that has stopped progressing has already failed. It should say so
    and exit, leaving its checkpoint intact for a resume, rather than hold
    resources a live user needs.
    """

    def __init__(self, stall_after_s: float = 300.0, label: str = "run"):
        self.stall_after_s = float(stall_after_s)
        self.label = label
        self._last = time.time()
        self._count = 0

    def beat(self) -> None:
        """Call once per unit of work. Raises if the PREVIOUS unit took too long."""
        now = time.time()
        waited = now - self._last
        if waited > self.stall_after_s:
            raise RuntimeError(
                f"{self.label} stalled: {waited:.0f}s with no progress after "
                f"{self._count} unit(s), limit {self.stall_after_s:.0f}s. The "
                "checkpoint is intact — resume rather than restart. Exiting so a "
                "stuck job cannot hold resources a live request needs.")
        self._last = now
        self._count += 1

    def check(self) -> None:
        """Raise if too long has passed since the last beat, without consuming one.

        Lets a caller poll between units — a stall DURING a unit is the case the
        heartbeat alone cannot catch, because beat() is never reached.
        """
        waited = time.time() - self._last
        if waited > self.stall_after_s:
            raise RuntimeError(
                f"{self.label} stalled mid-unit: {waited:.0f}s with no progress "
                f"after {self._count} unit(s), limit {self.stall_after_s:.0f}s. "
                "Checkpoint intact; resume rather than restart.")
