"""Stale-while-revalidate for slow read-only routes (Usage page, "super laggy").

A route that rebuilds from ledgers or transcripts (0.3-1 s) must never do it on the request path
once it has answered before: the poll that finds the entry old gets the old answer at once and the
rebuild runs in a daemon thread. The first ever call (nothing cached) builds inline.

    data, stale = serve(_SWR, "key", fresh_s, build)

`_SWR` is a plain dict kept across reloads (`keep(globals(), "_SWR", dict)`). `stale` is True when
the answer is older than `fresh_s`, so a client can ask again a few seconds later.
"""
import threading
import time

_LOCK = threading.Lock()


def serve(store, key, fresh_s, build, now=None):
    now = time.time() if now is None else now
    with _LOCK:
        ent = store.get(key)
        if ent is None:
            ent = store[key] = {"at": 0.0, "data": None, "busy": False, "err": None}
        inline = ent["data"] is None and not ent["busy"]
        old = ent["data"] is not None and now - ent["at"] > fresh_s
        spawn = old and not ent["busy"]
        if inline or spawn:
            ent["busy"] = True
    if inline:
        return _run(ent, build), False
    if spawn:
        _spawn(ent, key, build)
    if ent["data"] is None:                       # another thread is building the first answer: wait for it
        for _ in range(300):
            time.sleep(0.05)
            with _LOCK:
                if ent["data"] is not None or not ent["busy"]: break
    with _LOCK: return ent["data"], old


def _spawn(ent, key, build):
    try: threading.Thread(target=_run, args=(ent, build), daemon=True, name="swr-" + str(key)).start()
    except BaseException:
        with _LOCK: ent["busy"] = False
        raise


def _run(ent, build):
    try:
        data = build()
        with _LOCK: ent.update(data=data, at=time.time(), err=None)
        return data
    except Exception as exc:                      # noqa: BLE001 - keep serving the last good answer
        with _LOCK: ent["err"], had = "%s: %s" % (type(exc).__name__, exc), ent["data"]
        if had is None: raise
        return had
    finally:
        with _LOCK: ent["busy"] = False


def warm(store, key, build):
    """Build in the background now (a page that is about to ask)."""
    with _LOCK:
        ent = store.setdefault(key, {"at": 0.0, "data": None, "busy": False, "err": None})
        if ent["busy"]:
            return
        ent["busy"] = True
    _spawn(ent, key, build)
