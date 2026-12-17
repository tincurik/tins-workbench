"""Is the owner live in a Discord stream now? (yes to "Mute Workbench reply chimes while you are live on Discord?")

His Go Live sends the server's sound with the picture, and every new audio stream on his PipeWire (a chime opening one in his Chrome)
resets the stream's bandwidth estimate to 600 kb/s (tools/streamguard.py, 24-11: 6 of 60 resets came from his Chrome). The pane's
poll carries `on_air` and static/panes/agent/status.js rings no reply chime while it is true.

The answer comes from the governor's state file (tools/lagctl.py writes `live` from streamguard every tick); a file older than
STALE_S means no governor, so no stream is known and chimes ring as before. The file is read again only when its mtime changes.
"""
import json
import time
from pathlib import Path

STATE = Path(__file__).resolve().parents[3] / ".workbench" / "lagctl.json"
STALE_S = 30
_CACHE = {}


def streaming(path=None, now=None):
    path = Path(path or STATE)
    now = time.time() if now is None else now
    try:
        mt = path.stat().st_mtime
    except OSError:
        return False
    if _CACHE.get("key") != (str(path), mt):
        try:
            st = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        _CACHE.update(key=(str(path), mt), saved=st.get("saved", 0), app=(st.get("live") or {}).get("app"))
    return now - (_CACHE.get("saved") or 0) <= STALE_S and _CACHE.get("app") == "discord-stream"
