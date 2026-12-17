# -*- coding: utf-8 -*-
"""agentshots — the pasted images the composer sends, on disk.

Lifted out of panes/agent.py and panes/agentstream.py on 2026-09-09, seam 3 of
the six mapped on 2026-09-05. The three functions had travelled with the stream
lift (605225c) because the composer's send path called them next to it; they
are not stream normalising, and this is where they belong.

A screenshot is the shortest way to say what is wrong with a pane, so the
composer takes one. The bytes are written HERE rather than carried in the event
ring: the ring is replayed on every cold mount and persisted to a jsonl per
session, and a few megabytes of base64 in either would be paid for on every
reload for ever. The event holds a URL; this holds the file.

It exports no PANE and no ROUTES, so the server imports it and mounts nothing
(PANE_CONTRACT.md: a module with ROUTES and no PANE is a service; one with
neither is a library). panes/agent.py imports what it needs by name, and serves
`/api/agent/shot` from the route table there — a route belongs with its pane.

STATE_DIR is spelled out here rather than imported from panes/agent.py, the way
panes/agenthost.py already spells it out: this module must not import the pane
that imports it.
"""
import base64
import binascii
import re
import secrets
import time
from pathlib import Path

STATE_DIR = Path.home() / ".claude" / "workbench-agent"
SHOT_DIR = STATE_DIR / "shots"
SHOT_TYPES = {"image/png": ".png", "image/jpeg": ".jpg",
              "image/gif": ".gif", "image/webp": ".webp"}
_SHOT_NAME = re.compile(r"\A[0-9a-f]{2,40}-[0-9a-f]{8,32}\.(png|jpg|gif|webp)\Z")

MAX_SHOTS = 6                    # per message
MAX_SHOT_BYTES = 5 << 20         # each; the API's own per-image ceiling
MAX_SHOT_TOTAL = 20 << 20        # per message
SHOT_KEEP_DAYS = 30


def _store_shots(items, sid):
    """Validate and write pasted images. Returns the list the session keeps.

    Every field is attacker-controlled — this route is reachable by anything
    that got hold of the token — so the media type comes from a fixed table
    (never from the filename), the name on disk is minted here, and the
    decoded size is checked before anything touches the filesystem.
    """
    if not items:
        return []
    if not isinstance(items, (list, tuple)):
        raise ValueError("malformed images")
    if len(items) > MAX_SHOTS:
        raise ValueError(f"at most {MAX_SHOTS} images per message")
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    out, total = [], 0
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("malformed image")
        mt = str(it.get("media_type") or "").lower().strip()
        if mt not in SHOT_TYPES:
            raise ValueError(f"unsupported image type {mt or 'unknown'} — "
                             "png, jpeg, gif and webp only")
        data = it.get("data") or ""
        if isinstance(data, str) and data.startswith("data:"):
            data = data.split(",", 1)[-1]           # a data: URL, sent whole
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise ValueError("image data was not valid base64")
        if not raw:
            raise ValueError("empty image")
        if len(raw) > MAX_SHOT_BYTES:
            raise ValueError(f"one image is {len(raw) >> 20} MB; the limit is "
                             f"{MAX_SHOT_BYTES >> 20} MB")
        total += len(raw)
        if total > MAX_SHOT_TOTAL:
            raise ValueError(f"those images total more than "
                             f"{MAX_SHOT_TOTAL >> 20} MB")
        fn = f"{sid[:8]}-{secrets.token_hex(8)}{SHOT_TYPES[mt]}"
        (SHOT_DIR / fn).write_bytes(raw)
        out.append({"file": fn, "media_type": mt, "bytes": len(raw),
                    "name": str(it.get("name") or "")[:80],
                    "w": int(it.get("w") or 0), "h": int(it.get("h") or 0),
                    "url": "/api/agent/shot?f=" + fn})
    _prune_shots()
    return out


def _prune_shots():
    """Screenshots are disposable; the conversation that used them is not.

    They are kept long enough to survive a reload and a restart of both the
    server and the machine, and no longer — an image nobody has looked at in a
    month is a megabyte of disk, not a memory.
    """
    try:
        cutoff = time.time() - SHOT_KEEP_DAYS * 86400
        for f in SHOT_DIR.iterdir():
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _shot_blocks(shots):
    """The API content blocks for stored images, read back off disk."""
    out = []
    for s in shots or []:
        fn, mt = (s.get("file"), s.get("media_type")) if isinstance(s, dict) else (None, None)
        if not isinstance(fn, str) or not _SHOT_NAME.match(fn) or not mt: continue
        try: raw = (SHOT_DIR / fn).read_bytes()
        except OSError: continue
        out.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(raw).decode()}})
    return out
