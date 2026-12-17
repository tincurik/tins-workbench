"""Push a message to the owner's phone (Web Push; the owner, 2026-10-09). The code is panes/push.py.

    python workbench/notify.py send --title "<who/what>" --body "<one line>" [--url "/?pane=machines"] \
        [--priority normal|urgent] [--source agent|permission|letter|gpu|other] [--key <dedup key>] [--force]
    python workbench/notify.py status      subscriptions, settings, last decisions
    python workbench/notify.py test        the test message to every subscribed phone

Normal pushes respect the owner's quiet hours (held, one digest at the end), the caps and "the phone is looking at the
Workbench". `--priority urgent` skips quiet hours and caps (still deduped): only for "go home" things (GPU heat, a
dead machine). It works with the Workbench server stopped: the key and the subscriptions are files.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from panes import push  # noqa: E402

if __name__ == "__main__":
    sys.exit(push.main())
