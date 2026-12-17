"""Worker time and cost estimate, lean (v2 Addendum 2, 24-11): €0, no model call, refits itself.

What a new brief will take is read off the finished workers whose briefs say the most similar things (TF-IDF over word uni- and
bigrams), weighted by that similarity, by recency (a half-life: the workers got faster; October bloat must not pull today's
numbers), and by the same kind, model family and branch. The weighted median and 80th percentile of their log worked time are
moved by offsets read off this predictor's own forward errors (each recent worker predicted from the ones before it), so "p80"
means 8 in 10 finish under it. Cost comes from the same neighbours' dollars, in € at today's meter rate (panes/realcost.py).

    estimate(brief, kind, model)  -> {p50, p80, eur50, eur80, n, basis}      what delegate.py start prints with line()
    refit()                       half-life, neighbour count and the offsets chosen on forward error; runs by itself every
                                  REFIT_EVERY finished workers, after REFIT_AGE_S, or when a model it has not seen finishes
    python workbench/panes/eta.py report [--json]    forward truth over the last workers, beside the estimates really issued

The rows are delegate_eta.history() (each worker's time WORKING, read from its transcript: waits, limits and idle taken out).
Replaces delegate_eta's ridge fit and its Haiku reader (delegate_eta_sem `llm`), which cost a model call per start.
"""
import hashlib
import json
import math
import os
import atomic
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

if __package__:
    from . import delegate_eta as DE
    from . import model_routing as MR
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from panes import delegate_eta as DE  # noqa: E402
    from panes import model_routing as MR  # noqa: E402

CACHE = DE.STATE / "eta-lean.json"
PRED_LOG = None                         # optional override for tests; defaults to <fleet_dir>/eta-predictions.jsonl
REFIT_EVERY = 25                        # finished workers since the last fit
REFIT_AGE_S = 24 * 3600                 # and nightly
TEXT_CHARS = 3000
# The addendum guessed a 14-21 d half-life; refit picks from this grid on forward error, and on 24-11 it chose 90 d (forward p50/p80
# coverage 50.5/80.2 % over the last 400 workers). The data's pick wins over the guess; the shorter ones stay in the grid.
GRID = {"half_life_d": (7, 14, 21, 45, 90), "k": (15, 40), "power": (1, 2)}
SAME = {"kind": 2.0, "model": 1.5, "branch": 1.5}     # a neighbour of the same kind counts double (searched once on 2,306 workers; see report)
TUNE_N = 300                            # forward predictions the grid and the offsets are judged on
MIN_ROWS = 30
META_ALPHAS = (20.0, 100.0)             # ridge penalties tested on forward residuals for €0 brief_features
META_MIN_GAIN = 0.002                   # minimum validation MAE_log gain required to enable brief_features adjustment
DEC_MIN_ROWS = 30                       # paired finished workers needed before switching from prior to learned Decisions blend
DEC_COLD_WEIGHT = 0.25                  # conservative cold-start blend weight for piggybacked Decisions scores
DEC_COLD_CLAMP = 1.2                    # max log-space shift from cold-start Decisions anchor
WORD = re.compile(r"[a-zčćđšžà-ÿ0-9_]{2,}")
BRANCH = re.compile(r"(?im)^\s*branch:\s*([a-z-]+)")
DAY = 86400.0
_ROOT = Path(__file__).resolve().parents[2]


def family(model):
    m = str(model or "").lower()
    for f in ("opus", "sonnet", "haiku", "fable", "gemini", "qwen", "gpt"):
        if f in m:
            return f
    return m or "?"


def branch_of(text):
    m = BRANCH.search(str(text or ""))
    return m.group(1).lower() if m else ""


def terms(text):
    w = WORD.findall(DE.PREAMBLE_RE.sub("", str(text or ""), count=1)[:TEXT_CHARS].lower())
    return w + [a + " " + b for a, b in zip(w, w[1:])]


def _esc_pattern():
    try:
        pat = (MR.load().get("escalate") or {}).get("match")
        return re.compile(pat, re.I) if pat else None
    except Exception:                                        # noqa: BLE001
        return None


def _feat_dict(text, esc_re=None, existing=None):
    if isinstance(existing, dict) and "chars" in existing:
        return existing
    clean = DE.PREAMBLE_RE.sub("", str(text or ""), count=1)
    return {
        "chars": len(clean),
        "files": len({p.lower() for p in DE.PATH_RE.findall(clean)}),
        "core": int(bool(esc_re and esc_re.search(clean))),
        "gpu": int(bool(DE.GPU_RE.search(clean))),
        "probe": int(bool(DE.PROBE_RE.search(clean))),
        "tests": int(bool(DE.TEST_RE.search(clean))),
        "steps": len(DE.STEP_RE.findall(clean)),
    }


def _feat_vec(feat):
    return [
        math.log1p(max(0, float(feat.get("chars", 0)))),
        math.log1p(max(0, float(feat.get("files", 0)))),
        math.log1p(max(0, float(feat.get("steps", 0)))),
        float(feat.get("core", 0)),
        float(feat.get("gpu", 0)),
        float(feat.get("probe", 0)),
        float(feat.get("tests", 0)),
    ]


def _solve_linear(A, b):
    """Pure-Python Gaussian elimination with partial pivoting for tiny dense systems (<= 10x10)."""
    n = len(b)
    M = [list(row) + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            return None
        M[col], M[piv] = M[piv], M[col]
        div = M[col][col]
        for j in range(col, n + 1):
            M[col][j] /= div
        for r in range(n):
            if r != col and M[r][col]:
                fac = M[r][col]
                for j in range(col, n + 1):
                    M[r][j] -= fac * M[col][j]
    return [M[i][n] for i in range(n)]


def _ridge_fit(X, y, alpha):
    """Standardized Ridge regression in pure Python. Returns {w, mu, sd} or None."""
    n = len(X)
    if n < 12 or not X:
        return None
    d = len(X[0])
    mu = [sum(row[j] for row in X) / n for j in range(d)]
    sd = []
    for j in range(d):
        var = sum((row[j] - mu[j]) ** 2 for row in X) / n
        s = math.sqrt(var)
        sd.append(s if s > 1e-8 else 1.0)
    m = d + 1
    A = [[0.0] * m for _ in range(m)]
    b = [0.0] * m
    for row, yi in zip(X, y):
        z = [1.0] + [(row[j] - mu[j]) / sd[j] for j in range(d)]
        for i in range(m):
            zi = z[i]
            b[i] += zi * yi
            Ai = A[i]
            for j in range(i, m):
                Ai[j] += zi * z[j]
    for i in range(m):
        for j in range(i):
            A[i][j] = A[j][i]
        if i > 0:
            A[i][i] += float(alpha)
    w = _solve_linear(A, b)
    if w is None:
        return None
    return {"w": [round(x, 6) for x in w], "mu": [round(x, 6) for x in mu], "sd": [round(x, 6) for x in sd]}


def _ridge_pred(model, vec):
    if not model:
        return 0.0
    w, mu, sd = model["w"], model["mu"], model["sd"]
    if len(vec) != len(mu) or len(w) != len(mu) + 1:
        return 0.0
    return w[0] + sum(w[j + 1] * ((vec[j] - mu[j]) / (sd[j] or 1.0)) for j in range(len(vec)))


def _fit_validated_ridge(X, y, alphas=META_ALPHAS, min_gain=META_MIN_GAIN):
    """Fit Ridge on residuals only when chronological holdout MAE strictly improves over 0."""
    n = len(X)
    if n < 30:
        return None
    split = int(n * 0.6)
    if split < 15 or n - split < 10:
        return None
    base_mae = sum(abs(v) for v in y[split:]) / (n - split)
    best_alpha, best_mae = None, base_mae
    for a in alphas:
        m = _ridge_fit(X[:split], y[:split], a)
        if not m:
            continue
        mae = sum(abs(yi - _ridge_pred(m, xi)) for xi, yi in zip(X[split:], y[split:])) / (n - split)
        if mae < best_mae - min_gain:
            best_mae, best_alpha = mae, a
    if best_alpha is None:
        return None
    return _ridge_fit(X, y, best_alpha)


def _decisions_by_worker():
    """Map worker key -> {duration_score, cost_score} from routing-starts.jsonl (best-effort, €0)."""
    out = {}
    try:
        for r in MR.starts():
            w = r.get("worker")
            de = r.get("decisions_eta")
            if w and isinstance(de, dict):
                out[w] = de
    except Exception:                                        # noqa: BLE001
        pass
    return out


def _cold_decisions_time(dur_score, model_family):
    if model_family in ("opus", "sonnet", "haiku", "fable"):
        return 2.963 + 1.060 * dur_score
    return 3.796 + 0.643 * dur_score


def _cold_decisions_usd(cost_score):
    return -3.201 + 1.250 * cost_score


def _apply_decisions(base_log, score, learned_model, cold_fn):
    """Blend base log estimate with piggybacked Decisions score (learned 2-feature Ridge or conservative cold-start)."""
    try:
        sc = float(score)
    except (TypeError, ValueError):
        return base_log, False
    if not (0.0 <= sc <= 6.5):
        return base_log, False
    if learned_model:
        pred = _ridge_pred(learned_model, [base_log, sc])
        return pred, True
    anchor = cold_fn(sc)
    shift = max(-DEC_COLD_CLAMP, min(DEC_COLD_CLAMP, DEC_COLD_WEIGHT * (anchor - base_log)))
    return base_log + shift, True


def _cached_decisions(brief):
    try:
        return MR.cached_decisions_eta(brief)
    except Exception:                                        # noqa: BLE001
        return None


def _log_prediction(brief, kind, model, est, tfidf_p50, tfidf_usd50, used_meta, used_dec, decisions):
    try:
        explicit = PRED_LOG is not None or bool(os.environ.get("ETA_PRED_LOG")) or bool(os.environ.get("FLEETLOG_DIR"))
        if not explicit and MR._under_test():
            return
        if PRED_LOG is not None:
            p = Path(PRED_LOG)
        elif os.environ.get("ETA_PRED_LOG"):
            p = Path(os.environ["ETA_PRED_LOG"])
        elif os.environ.get("FLEETLOG_DIR"):
            p = Path(os.environ["FLEETLOG_DIR"]) / "eta-predictions.jsonl"
        else:
            p = _ROOT / ".workbench" / "logs" / "fleet" / "eta-predictions.jsonl"
        bhash = hashlib.sha1(str(brief or "")[:TEXT_CHARS].encode("utf-8", "replace")).hexdigest()[:16]
        row = {
            "t": round(time.time(), 3),
            "brief_hash": bhash,
            "kind": kind,
            "model": family(model),
            "tfidf_p50": round(float(tfidf_p50), 1),
            "p50": round(float(est["p50"]), 1),
            "p80": round(float(est["p80"]), 1),
            "used_brief_features": bool(used_meta),
            "used_decisions": bool(used_dec),
        }
        if tfidf_usd50 is not None:
            row["tfidf_usd50"] = round(float(tfidf_usd50), 4)
        if est.get("usd50") is not None:
            row["usd50"] = round(float(est["usd50"]), 4)
            row["usd80"] = round(float(est["usd80"]), 4)
        if isinstance(decisions, dict):
            if decisions.get("duration_score") is not None:
                row["duration_score"] = round(float(decisions["duration_score"]), 4)
            if decisions.get("cost_score") is not None:
                row["cost_score"] = round(float(decisions["cost_score"]), 4)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:                                        # noqa: BLE001 - logging never blocks estimate
        pass


class Index:
    """TF-IDF vectors and postings over the rows' briefs. Terms in more than half the briefs say nothing and are dropped."""

    def __init__(self, texts):
        docs = [Counter(terms(t)) for t in texts]
        df = Counter(t for d in docs for t in d)
        n = max(1, len(docs))
        self.idf = {t: math.log(n / c) for t, c in df.items() if c <= n / 2}
        self.post = defaultdict(list)
        for i, d in enumerate(docs):
            v = self.vec(d)
            for t, w in v.items():
                self.post[t].append((i, w))

    def vec(self, counts, top=200):
        v = {t: (1 + math.log(c)) * self.idf[t] for t, c in counts.items() if t in self.idf}
        if len(v) > top:
            v = dict(sorted(v.items(), key=lambda x: -x[1])[:top])
        z = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / z for t, x in v.items()}

    def sims(self, text, upto=None):
        """{row index: cosine} for rows before `upto` (forward: only workers that had finished)."""
        out = defaultdict(float)
        for t, w in self.vec(Counter(terms(text))).items():
            for i, x in self.post.get(t, ()):
                if upto is None or i < upto:
                    out[i] += w * x
        return out


def wq(pairs, q):
    """Weighted quantile of [(value, weight)]."""
    pairs = sorted(pairs)
    tot = sum(w for _, w in pairs)
    if tot <= 0:
        return None
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= q * tot:
            return v
    return pairs[-1][0]


class Lean:
    def __init__(self, rows, index=None):
        self.rows = sorted([r for r in rows if r.get("y") is not None], key=lambda r: float(r["created"]))
        self.ix = index or Index([r.get("text") or "" for r in self.rows])
        self._esc_re = _esc_pattern()
        self.meta = [{"kind": r.get("kind"), "model": family(r.get("model")), "branch": branch_of(r.get("text")), "t": float(r["created"]),
                      "y": float(r["y"]), "usd": float(r["usd"]) if r.get("usd") else None,
                      "fvec": _feat_vec(_feat_dict(r.get("text"), self._esc_re, r.get("feat"))),
                      "dec": r.get("decisions_eta") if isinstance(r.get("decisions_eta"), dict) else None} for r in self.rows]

    def neighbours(self, sims, me, now, p):
        """[(log seconds, log usd or None, weight)] of the k heaviest finished workers for a brief described by `me`."""
        hl = p["half_life_d"] * DAY
        cand = []
        for i, s in sims.items():
            m = self.meta[i]
            w = (s ** p["power"]) * 0.5 ** (max(0.0, now - m["t"]) / hl)
            for k, b in SAME.items():
                if me.get(k) and m[k] == me[k]:
                    w *= b
            cand.append((w, i))
        if len(cand) < 5:                                    # nothing similar: the most recent workers of its kind
            same = [i for i in range(len(self.meta)) if self.meta[i]["t"] < now and self.meta[i]["kind"] == me.get("kind")][-p["k"]:]
            cand += [(1e-6 * 0.5 ** (max(0.0, now - self.meta[i]["t"]) / hl), i) for i in same]
        cand.sort(reverse=True)
        top = cand[:p["k"]]
        return [(self.meta[i]["y"], math.log(self.meta[i]["usd"]) if self.meta[i]["usd"] else None, w) for w, i in top]

    @staticmethod
    def raw(nb):
        """(log p50, log p80 before offsets, log usd p50, log usd p80) from the neighbours."""
        ys = [(y, w) for y, _, w in nb]
        cs = [(c, w) for _, c, w in nb if c is not None]
        return wq(ys, 0.5), wq(ys, 0.8), wq(cs, 0.5) if cs else None, wq(cs, 0.8) if cs else None

    def forward(self, j_from, j_to, p, cache=None):
        """[(j, raw tuple)] each row j in [j_from, j_to) predicted from the rows created before it."""
        out = []
        for j in range(j_from, j_to):
            m = self.meta[j]
            s = cache[j] if cache is not None and j in cache else self.ix.sims(self.rows[j].get("text") or "", upto=j)
            if cache is not None:
                cache[j] = s
            out.append((j, self.raw(self.neighbours(s, m, m["t"], p))))
        return out

    def offsets(self, fw, meta_time=None, meta_usd=None):
        """Offsets that make p50 and p80 honest on these forward predictions, the newer ones counting more."""
        n = len(fw)
        r50, r80, c50, c80 = [], [], [], []
        for k, (j, r) in enumerate(fw):
            m = self.meta[j]
            w = 0.5 ** ((n - 1 - k) / 100)
            at = _ridge_pred(meta_time, m["fvec"]) if meta_time else 0.0
            au = _ridge_pred(meta_usd, m["fvec"]) if meta_usd else 0.0
            if r[0] is not None:
                r50.append((m["y"] - (r[0] + at), w))
            if r[1] is not None:
                r80.append((m["y"] - (r[1] + at), w))
            if r[2] is not None and m["usd"]:
                c50.append((math.log(m["usd"]) - (r[2] + au), 1.0))
            if r[3] is not None and m["usd"]:
                c80.append((math.log(m["usd"]) - (r[3] + au), 1.0))
        return {"o50": wq(r50, 0.5) or 0.0, "o80": wq(r80, 0.8) or 0.0, "c50": wq(c50, 0.5) or 0.0, "c80": wq(c80, 0.8) or 0.0}

    def tune(self, n=TUNE_N):
        """The grid point with the least forward pinball loss on the last n workers, plus validated €0 brief_features
        residual Ridge and (once >= DEC_MIN_ROWS paired rows exist) learned Decisions score calibration."""
        j0 = max(MIN_ROWS, len(self.rows) - n)
        cache, best = {}, None
        for hl in GRID["half_life_d"]:
            for k in GRID["k"]:
                for pw in GRID["power"]:
                    p = {"half_life_d": hl, "k": k, "power": pw}
                    fw = self.forward(j0, len(self.rows), p, cache)
                    loss = sum(abs(self.meta[j]["y"] - r[0]) for j, r in fw if r[0] is not None) / max(1, len(fw))
                    if best is None or loss < best[0]:
                        best = (loss, p, fw)
        loss, p, fw = best
        # €0 brief_features residual Ridge (only kept when forward holdout MAE strictly improves)
        Xt = [self.meta[j]["fvec"] for j, r in fw if r[0] is not None]
        yt = [self.meta[j]["y"] - r[0] for j, r in fw if r[0] is not None]
        meta_time = _fit_validated_ridge(Xt, yt)
        Xu = [self.meta[j]["fvec"] for j, r in fw if r[2] is not None and self.meta[j]["usd"]]
        yu = [math.log(self.meta[j]["usd"]) - r[2] for j, r in fw if r[2] is not None and self.meta[j]["usd"]]
        meta_usd = _fit_validated_ridge(Xu, yu) if len(Xu) >= 40 else None
        raw_offs = self.offsets(fw)
        offs = self.offsets(fw, meta_time=meta_time, meta_usd=meta_usd) if (meta_time or meta_usd) else raw_offs
        # Optional learned Decisions 2-feature Ridge once >= DEC_MIN_ROWS finished workers carry piggybacked scores
        by_w = _decisions_by_worker()
        dt_X, dt_y, du_X, du_y = [], [], [], []
        for j, r in fw:
            if r[0] is None:
                continue
            dec = self.meta[j]["dec"] or by_w.get(self.rows[j].get("key"))
            if not isinstance(dec, dict):
                continue
            at = _ridge_pred(meta_time, self.meta[j]["fvec"]) if meta_time else 0.0
            base_t = r[0] + at + offs["o50"]
            if dec.get("duration_score") is not None:
                try:
                    dt_X.append([base_t, float(dec["duration_score"])])
                    dt_y.append(self.meta[j]["y"])
                except (TypeError, ValueError):
                    pass
            if r[2] is not None and self.meta[j]["usd"] and dec.get("cost_score") is not None:
                try:
                    au = _ridge_pred(meta_usd, self.meta[j]["fvec"]) if meta_usd else 0.0
                    base_u = r[2] + au + offs["c50"]
                    du_X.append([base_u, float(dec["cost_score"])])
                    du_y.append(math.log(self.meta[j]["usd"]))
                except (TypeError, ValueError):
                    pass
        dec_time = _ridge_fit(dt_X, dt_y, alpha=5.0) if len(dt_X) >= DEC_MIN_ROWS else None
        dec_usd = _ridge_fit(du_X, du_y, alpha=5.0) if len(du_X) >= DEC_MIN_ROWS else None
        out = {**p, **offs, "o50_raw": raw_offs["o50"], "c50_raw": raw_offs["c50"], "mae_log": round(loss, 4), "tuned_on": len(fw)}
        if meta_time:
            out["meta_time"] = meta_time
        if meta_usd:
            out["meta_usd"] = meta_usd
        if dec_time:
            out["dec_time"] = dec_time
        if dec_usd:
            out["dec_usd"] = dec_usd
        return out

    def predict(self, brief, kind, model, p, now=None, decisions=None):
        now = time.time() if now is None else now
        fam = family(model)
        me = {"kind": kind, "model": fam, "branch": branch_of(brief)}
        nb = self.neighbours(self.ix.sims(brief), me, now, p)
        r50, r80, c50, c80 = self.raw(nb)
        if r50 is None:
            return None
        tfidf_log50 = r50 + p.get("o50_raw", p["o50"])
        tfidf_p50 = max(DE.MIN_SECONDS, math.exp(tfidf_log50))
        spread_t = max(0.0, (r80 + p["o80"]) - (r50 + p["o50"]))
        fvec = _feat_vec(_feat_dict(brief, self._esc_re))
        meta_time = p.get("meta_time")
        adj_t = _ridge_pred(meta_time, fvec) if meta_time else 0.0
        log_p50 = r50 + adj_t + p["o50"]
        used_meta = bool(meta_time)
        used_dec = False
        if isinstance(decisions, dict) and decisions.get("duration_score") is not None:
            log_p50, used_dec = _apply_decisions(
                log_p50, decisions["duration_score"], p.get("dec_time"), lambda s: _cold_decisions_time(s, fam)
            )
        p50 = max(DE.MIN_SECONDS, math.exp(log_p50))
        p80 = max(DE.MIN_SECONDS, p50, math.exp(log_p50 + spread_t))
        basis = f"{len(nb)} similar workers, half-life {p['half_life_d']} d"
        if used_meta:
            basis += ", brief features"
        if used_dec:
            basis += ", Decisions"
        out = {"p50": p50, "p80": p80, "n": len(nb), "basis": basis}
        tfidf_usd50 = None
        if c50 is not None:
            tfidf_usd50 = math.exp(c50 + p.get("c50_raw", p["c50"]))
            spread_u = max(0.0, (c80 + p["c80"]) - (c50 + p["c50"]))
            meta_usd = p.get("meta_usd")
            adj_u = _ridge_pred(meta_usd, fvec) if meta_usd else 0.0
            log_u50 = c50 + adj_u + p["c50"]
            if isinstance(decisions, dict) and decisions.get("cost_score") is not None:
                log_u50, used_dec_u = _apply_decisions(
                    log_u50, decisions["cost_score"], p.get("dec_usd"), _cold_decisions_usd
                )
                used_dec = used_dec or used_dec_u
            u50 = math.exp(log_u50)
            out["usd50"], out["usd80"] = u50, max(u50, math.exp(log_u50 + spread_u))
        _log_prediction(brief, kind, model, out, tfidf_p50, tfidf_usd50, used_meta, used_dec, decisions)
        return out


# ── the fit on disk, refit by itself ────────────────────────────────────────

def _load():
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def stale(fit, rows, now=None):
    """Why the fit must be redone, or ''."""
    now = time.time() if now is None else now
    done = [r for r in rows if r.get("y") is not None]
    if not fit.get("params"):
        return "no fit yet"
    if len(done) - int(fit.get("n", 0)) >= REFIT_EVERY:
        return f"{len(done) - int(fit.get('n', 0))} workers finished since the fit"
    if now - float(fit.get("at", 0)) >= REFIT_AGE_S:
        return "a day old"
    new = {family(r.get("model")) for r in done} - set(fit.get("models") or ())
    if new:
        return "a new model finished: " + ", ".join(sorted(new))
    return ""


def refit(rows=None, lean=None, now=None):
    rows = DE.history() if rows is None else rows
    t = time.process_time()
    lean = lean or Lean(rows)
    if len(lean.rows) < MIN_ROWS:
        return None
    p = lean.tune()
    fit = {"at": time.time() if now is None else now, "n": len(lean.rows), "models": sorted({m["model"] for m in lean.meta}), "params": p,
           "cpu_s": round(time.process_time() - t, 2)}
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(CACHE, json.dumps(fit, indent=1))
    except OSError:
        pass
    return fit


def prepared(rows=None, now=None):
    """(Lean, params) ready to predict, refit first when stale; None with too little history. delegate.py keeps one per process."""
    rows = DE.history() if rows is None else rows
    lean = Lean(rows)
    if len(lean.rows) < MIN_ROWS:
        return None
    fit = _load()
    if stale(fit, rows, now):
        fit = refit(rows, lean, now) or fit
    return (lean, fit["params"]) if fit.get("params") else None


def estimate(brief, kind, model, rows=None, now=None, ready=None, decisions=None):
    """{p50, p80, usd50?, usd80?, n, basis} seconds and list dollars for a worker about to start; None with too little history.
    `ready`: prepared() already made. `decisions`: optional piggybacked `{duration_score, cost_score}` (auto-read from
    model_routing cache when None; zero API call). Never raises (an estimate is advice)."""
    try:
        ready = ready or prepared(rows, now)
        if not ready:
            return None
        dec = decisions if decisions is not None else _cached_decisions(brief)
        if dec:
            return ready[0].predict(brief, kind, model, ready[1], now, decisions=dec)
        return ready[0].predict(brief, kind, model, ready[1], now)
    except Exception:                                        # noqa: BLE001
        return None


def _mins(s):
    m = s / 60
    return f"{m:.0f} min" if m < 90 else f"{m / 60:.1f} h"


def cost_text(usd50, usd80):
    """"€0.85 (p80 €2.03) = 1.8% of the week": real money at the plan's rate (panes/realcost.py); dollars when that has no fit."""
    try:
        try:
            from . import realcost as R
        except ImportError:
            from panes import realcost as R
        lo, hi = R.eur_estimate(usd50), R.eur_estimate(usd80)
        return f"{R.text(lo)} (p80 {R.text(hi)}) = {100 * lo / R.week_money(time.time()):.1f}% of the week"
    except Exception:                                        # noqa: BLE001 - no meter fit: no money line (a list dollar is no price)
        return ""


def line(est):
    """'p50 18 min (p80 34 min) · €0.85 (p80 €2.03) = 1.8% of the week · 40 similar workers, half-life 14 d'"""
    if not est:
        return "too little history to estimate"
    money = cost_text(est["usd50"], est["usd80"]) if est.get("usd50") is not None else ""
    money = f" · {money}" if money else ""
    return f"p50 {_mins(est['p50'])} (p80 {_mins(est['p80'])}){money} · {est['basis']}"


# ── forward truth ───────────────────────────────────────────────────────────

def evaluate(rows=None, last=400):
    """Forward over the last `last` workers: params tuned on the TUNE_N before them, offsets rolling (each worker's from the 200
    forward predictions before it). Beside it, the estimate delegate.py really issued for the same workers, where one was stored."""
    rows = DE.history() if rows is None else rows
    lean = Lean(rows)
    n = len(lean.rows)
    j0 = max(MIN_ROWS + TUNE_N, n - last)
    sub = Lean(lean.rows[:j0], None)
    p = sub.tune()
    fw = lean.forward(max(MIN_ROWS, j0 - 200), n, p)
    by = {j: r for j, r in fw}
    meta_time = p.get("meta_time")
    res = []
    for j in range(j0, n):
        prior = [(k, by[k]) for k in range(max(MIN_ROWS, j - 200), j) if k in by]
        o = lean.offsets(prior, meta_time=meta_time)
        r = by[j]
        if r[0] is None:
            continue
        y = lean.meta[j]["y"]
        at = _ridge_pred(meta_time, lean.meta[j]["fvec"]) if meta_time else 0.0
        p50, p80 = r[0] + at + o["o50"], max(r[0] + at + o["o50"], r[1] + at + o["o80"])
        row = lean.rows[j]
        iss = float(row["issued"]) if row.get("issued") else None
        iss80 = float(row["issued_p80"]) if row.get("issued_p80") else None
        res.append({"y": y, "p50": p50, "p80": p80, "kind": row.get("kind"), "issued": math.log(iss) if iss else None,
                    "issued80": math.log(iss80) if iss80 else None, "t": lean.meta[j]["t"]})

    def score(xs, k50, k80):
        xs = [x for x in xs if x[k50] is not None]
        if not xs:
            return None
        err = sorted(abs(x["y"] - x[k50]) for x in xs)
        return {"n": len(xs), "under_p50": round(100 * sum(x["y"] <= x[k50] for x in xs) / len(xs), 1),
                "under_p80": round(100 * sum(x["y"] <= x[k80] for x in xs if x[k80] is not None) / max(1, sum(x[k80] is not None for x in xs)), 1),
                "typical_factor": round(math.exp(err[len(err) // 2]), 2)}
    both = [x for x in res if x["issued"] is not None and x["issued80"] is not None]
    return {"params": p, "lean": score(res, "p50", "p80"), "lean_same": score(both, "p50", "p80"), "issued_same": score(both, "issued", "issued80"),
            "rows": n}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["report"]:
        t = time.time()
        r = evaluate()
        r["secs"] = round(time.time() - t, 1)
        if "--json" in argv:
            print(json.dumps(r, indent=1))
        else:
            for k in ("lean", "lean_same", "issued_same"):
                print(k, r[k])
            print("params", r["params"], "rows", r["rows"], f"{r['secs']} s")
        return 0
    if argv[:1] == ["refit"]:
        print(json.dumps(refit(), indent=1))
        return 0
    if argv[:1] == ["line"] and len(argv) >= 4:
        print(line(estimate(Path(argv[1]).read_text(encoding="utf-8"), argv[2], argv[3])))
        return 0
    print("usage: eta.py report [--json] | refit | line <brief file> <kind> <model>")
    return 2


if __name__ == "__main__":
    sys.exit(main())
