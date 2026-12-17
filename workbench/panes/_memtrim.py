"""Give the server's freed heap back to the machine (17-11-2026).

ThreadingHTTPServer starts a thread per request, and glibc gives threads their own malloc arenas, up to 8 per
core (192 on the server). Python objects over 512 bytes (request bodies, JSON, transcripts) are malloc'd in the
arena of the thread that made them; when they are freed, glibc keeps the pages unless they sit at the arena's
top. On 17-11, after 17.7 h, 198 such arenas held 6.9 of the server's 8.4 GB (4.3 GB RSS + 3.9 GB swap, its
cgroup at its 4 GB swap cap), and the machine was paging.

malloc_trim(0) walks every arena and madvises the whole free pages away (swap slots included). The keeper
thread below runs it every TRIM_EVERY_S when glibc reports more than TRIM_MIN_FREE free, and keeps the last
result for /api/ops/mem. MALLOC_ARENA_MAX=4 in the unit (workbench/bootstrap.py) caps the arenas from the next
start; this module is what works on the running server. Linux glibc only; elsewhere every call is a no-op.
"""
import ctypes
import sys
import threading
import time

from panes._live import keep, once

TRIM_EVERY_S = 600
TRIM_MIN_FREE = 128 << 20

_STATE = keep(globals(), "_STATE", dict)        # {"last": {...}, "runs": n}; survives a reload


class _Mallinfo2(ctypes.Structure):
    _fields_ = [(n, ctypes.c_size_t) for n in
                ("arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost")]


def _libc():
    if not sys.platform.startswith("linux"):
        return None
    try:
        try:                                    # by soname: ctypes.util.find_library runs /sbin/ldconfig on every call
            libc = ctypes.CDLL("libc.so.6")
        except OSError:
            libc = ctypes.CDLL(None)            # the process's own symbols, libc's among them
        libc.malloc_trim.argtypes, libc.malloc_trim.restype = [ctypes.c_size_t], ctypes.c_int
        libc.mallinfo2.restype = _Mallinfo2
        return libc
    except (OSError, AttributeError):           # musl, or a glibc older than 2.33 (no mallinfo2)
        return None


def heap():
    """glibc's own count: bytes held from the system in arenas, in use, free, and in big mmapped blocks."""
    libc = _libc()
    if libc is None:
        return {}
    m = libc.mallinfo2()
    return {"held": m.arena, "used": m.uordblks, "free": m.fordblks, "mmapped": m.hblkhd}


def arenas():
    """malloc_info(3) summed: how many heaps, and how glibc's free bytes split into bins (fast + rest, which
    malloc_trim can hand back page by page) and arena tops (which it cannot outside the main arena)."""
    libc = _libc()
    if libc is None:
        return {}
    import xml.etree.ElementTree as ET
    buf, size = ctypes.c_char_p(), ctypes.c_size_t()
    libc.open_memstream.restype = ctypes.c_void_p
    libc.open_memstream.argtypes = [ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_size_t)]
    libc.malloc_info.argtypes, libc.fclose.argtypes = [ctypes.c_int, ctypes.c_void_p], [ctypes.c_void_p]
    libc.free.argtypes = [ctypes.c_void_p]
    fp = libc.open_memstream(ctypes.byref(buf), ctypes.byref(size))
    if not fp:
        return {}
    libc.malloc_info(0, fp)
    libc.fclose(fp)
    try:
        root = ET.fromstring(ctypes.string_at(buf, size.value))
    finally:
        libc.free(ctypes.cast(buf, ctypes.c_void_p))
    heaps = root.findall("heap")
    tot = {t.get("type"): int(t.get("size")) for t in root.findall("total")}     # "rest" includes every arena's top chunk
    binned = tot.get("fast", 0) + tot.get("rest", 0)
    by = {"<4K": 0, "4K-64K": 0, ">=64K": 0}
    for h in heaps:
        for z in h.iter("size"):
            hi, n = int(z.get("to") or z.get("from")), int(z.get("total") or 0)
            by["<4K" if hi < 4096 else ("4K-64K" if hi < 65536 else ">=64K")] += n
        for z in h.iter("unsorted"):
            by["unsorted"] = by.get("unsorted", 0) + int(z.get("total") or 0)
    in_bins = sum(by.values()) + tot.get("fast", 0)
    return {"heaps": len(heaps), "free": binned, "free_by_chunk": by, "top_free": max(0, binned - in_bins),
            "current": next((int(s.get("size")) for s in root.findall("system") if s.get("type") == "current"), 0)}


def footprint():
    """This process's resident and swapped bytes (/proc/self/status)."""
    out = {}
    try:
        with open("/proc/self/status") as f:
            for line in f:
                k, _, v = line.partition(":")
                if k in ("VmRSS", "VmSwap"):
                    out[k[2:].lower()] = int(v.split()[0]) * 1024
    except OSError:
        pass
    return out


def trim():
    """malloc_trim(0) now. -> {"t", "seconds", "before", "after", "heap_before", "heap_after"} or {} off glibc."""
    libc = _libc()
    if libc is None:
        return {}
    before, hb, t0 = footprint(), heap(), time.time()
    libc.malloc_trim(0)
    res = {"t": t0, "seconds": round(time.time() - t0, 3), "before": before, "after": footprint(),
           "heap_before": hb, "heap_after": heap()}
    _STATE["last"] = res
    _STATE["runs"] = _STATE.get("runs", 0) + 1
    return res


def tick():
    """One keeper pass: trim when glibc holds more than TRIM_MIN_FREE free."""
    if heap().get("free", 0) >= TRIM_MIN_FREE:
        r = trim()
        if r:
            freed = sum(r["before"].values()) - sum(r["after"].values())
            print(f"[memtrim] malloc_trim freed {freed / 2**20:.0f} MB (rss+swap) in {r['seconds']} s")


def _loop():
    time.sleep(60)
    while True:
        try:
            sys.modules[__name__].tick()            # the reloaded tick, not the one this frame started with
        except Exception as e:                      # noqa: BLE001 - the keeper must outlive one bad pass
            print(f"[memtrim] {type(e).__name__}: {e}")
        time.sleep(TRIM_EVERY_S)


M_TRIM_THRESHOLD, M_MMAP_THRESHOLD = -1, -3
TRIM_THRESHOLD, MMAP_THRESHOLD = 1 << 20, 256 << 10


def tune():
    """Fixed thresholds instead of glibc's dynamic ones. Each freed mmapped block raises the mmap threshold to
    its size and the trim threshold to twice that (up to 32 / 64 MB), and an arena returns its top only above
    the trim threshold: on 17-11 the 192 arena tops held 5.8 GB that malloc_trim cannot reach. With these, the
    next free that reaches a top over 1 MB shrinks it, and blocks over 256 KB go back to the system on free."""
    libc = _libc()
    if libc is None:
        return False
    libc.mallopt.argtypes, libc.mallopt.restype = [ctypes.c_int, ctypes.c_int], ctypes.c_int
    return bool(libc.mallopt(M_MMAP_THRESHOLD, MMAP_THRESHOLD)) and bool(libc.mallopt(M_TRIM_THRESHOLD, TRIM_THRESHOLD))


def start():
    once(globals(), "_STARTED", lambda: threading.Thread(target=_loop, daemon=True, name="memtrim").start())


def report():
    """What /api/ops/mem answers: the footprint and glibc's count now, the last trim."""
    return {"now": time.time(), "footprint": footprint(), "heap": heap(), "arenas": arenas(),
            "last_trim": _STATE.get("last"), "trims": _STATE.get("runs", 0), "every_s": TRIM_EVERY_S,
            "tuned": _STATE.get("tuned")}


_STATE["tuned"] = tune()          # on every (re)load, so a changed threshold applies with the save
