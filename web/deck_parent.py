"""Shared creation parent for every GENERATED deck — all platforms, one behaviour.

Generated decks used to be created in the OAuth identity's My Drive root, where only
that identity could open them. Every generated deck is now created INSIDE the shared
team folder (`DECK_PARENT_FOLDER_ID` — the owner's "Pulse Generated Decks" folder
under GV2 SQUAD), so the team inherits access from the folder instead of needing a
per-file share. Scope is the three per-deck copy sites only (generate_deck,
generate_full_deck, run_fb_render); the one-time template/tokenize copies are
deliberately untouched (docs/deck-folder-parent-2026-08-03/).

FAILURE IS LOUD BY DESIGN. An unset id, a malformed id, or a folder that is missing,
trashed, not a folder, or not writable REFUSES generation (DeckParentError). There is
NO fallback to My Drive root: a silent fallback would recreate the exact
nobody-else-can-open-the-deck bug this module exists to fix, and hide it. (A folder
RENAME is harmless — the setting is id-keyed, not name-keyed.)
"""
from __future__ import annotations

import os
import re
from typing import Any, Optional

DRIVE_FILE_META = "https://www.googleapis.com/drive/v3/files/{fid}"

# Same shape rule as the FB module's write guard: a bare Drive id, nothing else —
# no URLs, path fragments or percent-escapes can ever reach the wire as a parent.
_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class DeckParentError(RuntimeError):
    """The shared deck folder is unset or unusable — generation must refuse, never
    fall back to My Drive root."""


def configured_deck_parent_id() -> Optional[str]:
    """The shared folder's Drive id (DECK_PARENT_FOLDER_ID). None until configured."""
    return (os.environ.get("DECK_PARENT_FOLDER_ID") or "").strip() or None


def require_deck_parent(session: Any) -> str:
    """Resolve and VERIFY the shared creation parent, or raise DeckParentError.

    Called on the build path immediately before the deck copy is created, so a folder
    that disappears (trashed, unshared, deleted) after deploy still refuses at generate
    time with the reason named — the deck job fails loudly instead of quietly parenting
    the file somewhere the team cannot see."""
    fid = configured_deck_parent_id()
    if not fid:
        raise DeckParentError(
            "DECK_PARENT_FOLDER_ID is unset — generated decks must be created in the "
            "shared team folder, never the OAuth identity's My Drive root (see "
            "docs/deck-folder-parent-2026-08-03/).")
    if not _DRIVE_ID_RE.match(fid):
        raise DeckParentError(
            f"DECK_PARENT_FOLDER_ID {fid!r} is not a bare Drive folder id — refusing "
            f"(URLs, escapes and path fragments are never legitimate here).")
    resp = session.get(
        DRIVE_FILE_META.format(fid=fid),
        params={"fields": "id,name,mimeType,trashed,capabilities(canAddChildren)",
                "supportsAllDrives": "true"})
    if resp.status_code != 200:
        raise DeckParentError(
            f"shared deck folder {fid} is unreachable (HTTP {resp.status_code}): "
            f"{(resp.text or '')[:200]} — refusing to generate rather than fall back "
            f"to My Drive root.")
    meta = resp.json()
    if meta.get("mimeType") != "application/vnd.google-apps.folder":
        raise DeckParentError(
            f"DECK_PARENT_FOLDER_ID {fid} is not a folder (mimeType "
            f"{meta.get('mimeType')!r}) — refusing.")
    if meta.get("trashed"):
        raise DeckParentError(
            f"shared deck folder {fid} ({meta.get('name')!r}) is in the trash — "
            f"refusing to generate rather than fall back to My Drive root.")
    if not (meta.get("capabilities") or {}).get("canAddChildren"):
        raise DeckParentError(
            f"this identity cannot create files inside the shared deck folder {fid} "
            f"({meta.get('name')!r}) — refusing.")
    return fid
