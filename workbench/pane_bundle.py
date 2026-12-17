"""Assemble a pane's local JS parts for the shell's synchronous per-cell loader.

The shell evaluates the resulting source with each cell's own WB. Keeping one
response also lets old browser shells load the split pane, and lets their
existing source/ETag checks notice edits to any part without a build step.
"""
import re
from pathlib import Path

_INCLUDE = re.compile(r"^// @include ([\w./-]+\.js)$", re.MULTILINE)


def bundle(path):
    """Return source and last-modified time, with includes confined to its folder."""
    path = Path(path).resolve()
    source = path.read_text(encoding="utf-8")
    modified = path.stat().st_mtime

    def include(match):
        nonlocal modified
        part = (path.parent / match[1]).resolve()
        if not part.is_relative_to(path.parent):
            raise ValueError("pane include escapes its directory")
        modified = max(modified, part.stat().st_mtime)
        return part.read_text(encoding="utf-8")

    source = _INCLUDE.sub(include, source)
    return source, modified


def read(path):
    """The same source the browser receives, for offline contract checks."""
    return bundle(path)[0]
