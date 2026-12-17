"""Talk to another mate of your group directly (panes/peers.py). Run from inside a Workbench agent pane ($WB_AGENT_KEY)."""
import argparse, datetime as dt, os, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from panes import peers  # noqa: E402


def _client(args):
    import delegate
    return delegate._client(argparse.Namespace(server=args.server, project=args.project), _me(args) or "x")


def _me(args):
    return args.parent or os.environ.get("WB_AGENT_KEY", "")


def _clock(t):
    return dt.datetime.fromtimestamp(t).strftime("%d-%m %H:%M")


def _since(text):
    if not text:
        return time.time() - 24 * 3600
    try:
        h, m = (int(x) for x in text.split(":"))
        t = dt.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
    except ValueError:
        sys.exit(f"peer: --since wants HH:MM (got {text!r})")
    return (t - dt.timedelta(days=1) if t > dt.datetime.now() else t).timestamp()


def cmd_send(args):
    try:
        row = peers.send(_client(args), _me(args), args.to, " ".join(args.text), re_id=args.re)
    except peers.PeerError as e:
        sys.exit(f"peer: not sent: {e}")
    print(f"sent {row['id']} to {row['to']}: {row['delivery']}")


def cmd_who(args):
    group, me = peers.member(_me(args))
    if not group:
        sys.exit("peer: this pane is in no peer group")
    live = {a["key"]: a for a in _client(args).request("/api/agent/live")["agents"]}
    for r in peers.all_groups()[group]:
        a = live.get(r["key"])
        state = "gone" if not a else ("mid-turn" if a.get("running") else "idle")
        print(f"{r['name']:<10} {r['key']}  {state}" + ("  (you)" if r["key"] == me["key"] else "")
              + ("  (sends only: the owner's chat)" if not r.get("receives", True) else ""))


def cmd_join(args):
    key = args.key or _me(args)
    if not key:
        sys.exit("peer: pass --key or set $WB_AGENT_KEY")
    row = peers.join_group(args.group, args.name, key, receives=not args.send_only)
    print(f"joined {args.group}: {row['name']} ({row['key']})")


def cmd_leave(args):
    peers.leave_group(args.group, args.ref)
    print(f"removed {args.ref} from {args.group}")


def cmd_groups(_args):
    for g, rows in sorted(peers.all_groups().items()):
        print(f"{g}: " + ", ".join(f"{r['name']}({r['key']})" for r in rows))


def cmd_log(args):
    group, _ = peers.member(_me(args))
    rows = peers.read(since=_since(args.since), group=None if args.all else group, who=args.with_)
    if not rows:
        print("no peer messages")
        return
    done = peers.answered(rows)
    for r in rows:
        if r.get("refused"):
            state = f"REFUSED: {r['refused']}"
        elif r.get("error"):
            state = f"ERROR: {r['error']}"
        else:
            back = done.get(r["id"])
            state = f"{r['delivery']}; " + (f"answered {back['id']} {_clock(back['t'])}" if back else "no answer yet")
        print(f"{_clock(r['t'])}  {r['id']}  {r['from']} -> {r['to']}" + (f" (re {r['re']})" if r.get("re") else "")
              + f"  [{state}]\n    {' '.join(r['text'].split())[:300]}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="peer.py", description=__doc__)
    ap.add_argument("--parent", help="this pane's key (default $WB_AGENT_KEY)")
    ap.add_argument("--project", help=argparse.SUPPRESS)
    ap.add_argument("--server", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send"); s.add_argument("to"); s.add_argument("text", nargs="+"); s.add_argument("--re"); s.set_defaults(fn=cmd_send)
    sub.add_parser("who").set_defaults(fn=cmd_who)
    s = sub.add_parser("join"); s.add_argument("group"); s.add_argument("name"); s.add_argument("--key"); s.add_argument("--send-only", action="store_true"); s.set_defaults(fn=cmd_join)
    s = sub.add_parser("leave"); s.add_argument("group"); s.add_argument("ref"); s.set_defaults(fn=cmd_leave)
    sub.add_parser("groups").set_defaults(fn=cmd_groups)
    s = sub.add_parser("log"); s.add_argument("--since"); s.add_argument("--with", dest="with_"); s.add_argument("--all", action="store_true"); s.set_defaults(fn=cmd_log)
    args = ap.parse_args(argv)
    try:
        args.fn(args)
    except (RuntimeError, peers.PeerError) as e:
        sys.exit(f"peer: {e}")
    except OSError as e:
        sys.exit(f"peer: cannot reach the Workbench ({e})")


if __name__ == "__main__":
    main()
