"""Model routing: which model and effort a delegated task runs on (The owner, 2026-10-07).

The rules and their evidence are in `workbench/routing.json` (read at every call, so an edit applies at
once); `workbench/ROUTING.md` is the same table rendered for reading. `delegate.py start` calls `pick()`;
`tools/token_audit.py` scores finished workers against `rule(kind)`; the daily audit edits the JSON.

    python workbench/panes/model_routing.py classify "<brief text>"
    python workbench/panes/model_routing.py render [--write]      # ROUTING.md from routing.json
"""
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

FILE = Path(__file__).resolve().parents[1] / "routing.json"
DOC = FILE.with_name("ROUTING.md")
_DEFAULT_AUTHORIZED_GEMINI_MODELS = frozenset({"gemini-4-neon"})
AUTHORIZED_GEMINI_MODELS = _DEFAULT_AUTHORIZED_GEMINI_MODELS
_EFFORT_SUFFIX = re.compile(r"-(?:low|medium|high|xhigh|max)$", re.I)
# a brief matching several kinds goes to the first of these it matches most
ORDER = ("debug", "review", "design", "research", "lookup", "build-small", "build")
# kinds that carry a standing rule of the owner's or a project's: a match in the brief's heading (`heading` patterns) wins
# outright, in this order, before any counting (the 12-19 Oct overrides with --why were nearly all these shapes)
HEADING_ORDER = ("juror", "writeup", "synthesis")
# one line per `delegate.py start`: what the rule said, what ran, why it differed. The audit counts hits from it.
STARTS = Path(os.environ.get("WB_ROUTING_STARTS") or Path.home() / ".claude" / "workbench-agent" / "routing-starts.jsonl")
HEAD = 1500          # characters of the brief the classifier reads: the owner's words and the goal come first
TITLE_MAX = 120      # a first line longer than this with no '#' is a paragraph (The owner's quote), not a heading
COMBO = "build-combo"
THOUGHT_KINDS = ("debug", "review", "research", "design", "writeup", "synthesis")   # Opus by the owner's rule (24-10)
PY_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.py)\b")
TEST_PY = re.compile(r"(^|/)test_[^/]*\.py$")
# the combo's own refusal list, same as tools/local_qwen/handheld.py CORE plus turns.py; basenames count too
FILES_LINE = re.compile(r"^[ \t>*-]*\**(?:code )?files?\**[ \t]*:\**[ \t]*(.+)$", re.I | re.M)       # "Files: tools/x/a.py, tools/x/b.py"
TESTS_LINE = re.compile(r"^[ \t>*-]*\**tests?\**[ \t]*:\**[ \t]*(.+)$", re.I | re.M)              # "Tests: tools/x/test_a.py"
COMBO_HINTED = ("no Python code file named", "nothing says a test can define done")
COMBO_CORE = re.compile(r"(^|/)(server|core|autoreload|turns|delegation|session|child_agents)\.py$|(^|/)(handover|keeper)[^/]*\.py$"
                        r"|(^|/)workbench/panes/_agent/")


_LOAD_CACHE = {"sig": None, "data": None}
_DEFAULT_CFG = {"kinds": {}, "default_kind": "build", "models": {}}


def load():
    try:
        st = FILE.stat()
        sig = (str(FILE), st.st_mtime_ns, st.st_size)
    except OSError:
        return dict(_DEFAULT_CFG)
    if _LOAD_CACHE["sig"] == sig and isinstance(_LOAD_CACHE["data"], dict):
        return _LOAD_CACHE["data"]
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            return dict(_DEFAULT_CFG)
    except (OSError, ValueError):
        return dict(_DEFAULT_CFG)
    _LOAD_CACHE.update(sig=sig, data=d)
    return d


def _read_jsonl(path, *, limit=None, tail_bytes=None):
    """Read dict rows from a JSONL file, skipping blank/corrupt/non-dict lines."""
    try:
        if tail_bytes is not None:
            with open(path, "rb") as f:
                f.seek(0, 2)
                start = max(0, f.tell() - tail_bytes)
                f.seek(start)
                lines = f.read().decode("utf-8", "replace").splitlines()[1 if start else 0:]
        else:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if limit is not None:
        lines = lines[-limit:]
    out = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        try:
            r = json.loads(s)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def _append_jsonl(path, row):
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def family_of(model):
    m = str(model or "").lower()
    for k in ("haiku", "sonnet", "opus", "fable", "mythos"):
        if k in m:
            return "fable" if k == "mythos" else k
    return m


def _gemini_base(model):
    """Normalized Gemini base slug (e.g. 'gemini-4-neon') when `model` is a Gemini model, else ''."""
    slug = str(model or "").strip().removeprefix("google:").lower()
    base = _EFFORT_SUFFIX.sub("", slug)
    return base if base.startswith("gemini-") else ""


def rule_followed(model, rule_model, gemini_model=None):
    """Whether `model` matches the routing rule for its provider: Gemini models compare against the kind's
    Gemini rule (`gemini_model`), while Claude/other models compare by Claude family."""
    gm = _gemini_base(model)
    if gm:
        target = _gemini_base(gemini_model) or _gemini_base(gemini_rule(None).get("model"))
        return gm == target
    return family_of(model) == family_of(rule_model)


def rule(kind):
    """{model, effort, ...} of a kind; the default kind's when unknown."""
    d = load()
    kinds = d.get("kinds") or {}
    return kinds.get(kind) or kinds.get(d.get("default_kind")) or {"model": "sonnet", "effort": "high"}


def combo_fit(brief, kind):
    """(fits, why, files, tests): does a brief of this classified `kind` suit the optional hybrid local-model combo?
    The rule is `kinds.build-combo.fit` in routing.json (off unless explicitly enabled): 1-`max_files` Python files,
    non-core, testable by unittest, non-exploratory. Static: queue readiness is checked by combo_ready()."""
    d = load()
    k = (d.get("kinds") or {}).get(COMBO) or {}
    f = k.get("fit") or {}
    if not k.get("auto") or not f:
        return False, "auto routing to the combo is off", [], []
    if kind not in (f.get("kinds") or []):
        return False, f"kind {kind} is not a build", [], []
    head = str(brief or "")[:HEAD]
    seen, files, tests = set(), [], []
    marked = FILES_LINE.findall(head)             # a "Files:" line is the orchestrator's own list: only it counts
    named = TESTS_LINE.findall(head)              # and a "Tests:" line says what defines done
    for m in PY_PATH.findall("\n".join(marked) + "\n" + "\n".join(named) if marked else head):
        base = m.rsplit("/", 1)[-1]
        if base in seen:
            continue
        seen.add(base)
        (tests if TEST_PY.search(m) else files).append(m)
    if not files:
        return False, "no Python code file named", files, tests
    if len(files) > int(f.get("max_files", 3)):
        return False, f"{len(files)} code files named (max {f.get('max_files', 3)})", files, tests
    core = [x for x in files if COMBO_CORE.search(x)]
    if core:
        return False, f"core file {core[0]}", files, tests
    if f.get("veto") and (v := re.search(f["veto"], head, re.I)):
        return False, f"not a testable Python change ({v.group(0).lower()})", files, tests
    if f.get("other_code") and (v := re.search(f["other_code"], head, re.I)):
        return False, f"names non-Python source ({v.group(0).lower()})", files, tests
    if not (tests or named or re.search(f.get("test_words") or r"$^", head, re.I)):
        return False, "nothing says a test can define done", files, tests
    return True, "", files, tests


def title_of(head):
    """The brief's heading: its first line when that is a markdown heading or short. A brief that opens with the owner's quote
    has no heading, and the quote paragraph must not count three times (burn 24-10 thought-work-sonnet: "why are burn units
    opus?" made a Sonnet build a debug job; "should we set up my main x account" made one a design)."""
    first = str(head or "").strip().split("\n", 1)[0]
    if first.lstrip().startswith("#"):
        return first
    return first if len(first) <= TITLE_MAX and not re.search(r"[\"'\u201c\u2018]", first) else ""


def declared(brief):
    """The kind a brief says it is in its opening ("This is a review.", "This is research, not a build", "this is not a
    coding job"), or None. The orchestrator's own words beat any word count (burn 24-10: the verify sweep opened "This is a
    review." and ran as a Sonnet build-small because "fix" appeared three times). routing.json `declare`."""
    dec = load().get("declare") or {}
    head = str(brief or "")[:int(dec.get("within", 600))]
    for kind, pat in (dec.get("kinds") or {}).items():
        for m in re.finditer(pat, head, re.I):
            if head[max(0, m.start() - 1):m.start()] not in ('"', "'", "\u201c", "\u2018"):   # a quoted one is another brief's
                return kind
    return None


def rule_kind(brief):
    """(kind, how) decided by a standing rule before any classifier: the escalate list ("escalated"), a rule kind's
    heading ("heading"), the brief's own declaration ("declared"); (None, None) when no rule applies."""
    d = load()
    head = str(brief or "")[:HEAD]
    esc = d.get("escalate") or {}
    if esc.get("match") and re.search(esc["match"], head, re.I):
        return "debug", "escalated"
    first = head.strip().split("\n", 1)[0]          # rule headings match the raw first line ("You are a reviewer for ...")
    kinds = d.get("kinds") or {}
    for k in HEADING_ORDER:
        if any(re.search(p, first, re.I) for p in (kinds.get(k) or {}).get("heading") or []):
            return k, "heading"
    k = declared(head)
    return (k, "declared") if k else (None, None)


def classify(brief, combo=True):
    """(kind) the word rules give a brief: a standing rule first (rule_kind: escalate list, rule heading, declared kind),
    then the kind with the most pattern matches, the heading counting three times; a build that suits the combo
    (combo_fit) is `build-combo` unless `combo=False`. No model call: `pick()` asks the model classifier (classify_model)
    first and falls back to this."""
    d = load()
    head = str(brief or "")[:HEAD]
    title = title_of(head)
    k, _ = rule_kind(head)
    if k:
        return k
    kinds = d.get("kinds") or {}
    best, score = d.get("default_kind") or "build", 0
    for k in ORDER:
        pats = (kinds.get(k) or {}).get("match") or []
        n = sum(len(re.findall(p, head, re.I)) + 2 * len(re.findall(p, title, re.I)) for p in pats)
        if n > score:
            best, score = k, n
    if combo and combo_fit(head, best)[0]:
        return COMBO
    return best


MODEL_KINDS = ("review", "debug", "research", "design", "writeup", "build", "lookup")
MODEL_SCHEMA = {"type": "object", "properties": {"kind": {"type": "string", "enum": list(MODEL_KINDS)},
                                                 "why": {"type": "string"}}, "required": ["kind", "why"]}
CACHE = Path(os.environ.get("WB_ROUTING_MODEL_CACHE") or Path.home() / ".claude" / "workbench-agent" / "routing-model.jsonl")
DECISIONS_TIER_CONF = 0.80
DECISIONS_LOCAL_THRESHOLD = 0.50
DECISIONS_CEILING_THRESHOLD = 0.40
DECISIONS_THOUGHT = ("review", "debug", "research", "design", "writeup")
_AUTO_NOT_YOURS = re.compile(r"\n+##\s+Not yours to decide \(stop and report instead; filled in by delegate\.py\).*\Z", re.S | re.I)
DECISIONS_QUESTIONS = {
    "kind": {
        "type": "choice",
        "instructions": (
            "You route a delegated task brief to a model. Judge by the DELIVERABLE and MAIN VERB "
            "of the goal, not by words in quotes or background context. A brief that builds a tool "
            "which measures something is 'build'; a brief whose deliverable is the measurement and "
            "verdict is 'research'."
        ),
        "criteria": {
            "review": "Check work that exists (a diff, fixes, claims, code, report) and say whether it holds: review, verify, audit, replay.",
            "debug": "Something fails and the root cause is not known yet: find why, diagnose a bug/regression, 'still broken'.",
            "research": "Find out, compare, evaluate, measure, sweep sources, benchmark and recommend, price/parts research, deliver a verdict.",
            "design": "Produce a plan, architecture, strategy, or design decision with trade-offs; a revamp of how something works.",
            "writeup": "Prose humans read as the deliverable (write-up, guide, explainer, paper draft).",
            "build": "Implement a feature, tool, page, button, script, or fix whose behavior is already specified.",
            "lookup": "Fetch, read, and collect facts or files with no judgment; run a fixed procedure and report its output.",
        },
    },
    "is_thought_work": {
        "type": "noul",
        "instructions": "Is the primary deliverable a judgment/analysis/plan/diagnosis (thought work -> Opus tier) rather than implementing a specified code change or collecting raw facts (code/collect -> Sonnet tier)?",
    },
    "duration_bucket": {
        "type": "score",
        "instructions": "Estimate how long an autonomous AI coding/research worker will spend actively working on this brief (excluding wait/rate-limit pauses).",
        "criteria": [
            "Trivial lookup, tiny 1-file edit, or quick read/answer (< 2 min)",
            "Small targeted edit, narrow check, or short single-file fix (2 to 5 min)",
            "Focused implementation, moderate review, or single-module probe (5 to 10 min)",
            "Multi-file feature, non-trivial debugging, or medium research/eval (10 to 20 min)",
            "Substantial multi-module build, complex refactor, or multi-step benchmark (20 to 40 min)",
            "Heavy investigation, large experiment suite, or multi-stage pipeline (40 to 90 min)",
            "Massive campaign, multi-hour training/crawl, or deep architecture overhaul (> 90 min)",
        ],
    },
    "token_cost_bucket": {
        "type": "score",
        "instructions": "Estimate the total LLM token/compute cost this delegated worker will consume from start to finish.",
        "criteria": [
            "Minimal compute: very few tool turns and small context (<15k output tokens / <$0.40)",
            "Low compute: short focused loop (15k-30k output tokens / $0.40-$1.00)",
            "Moderate compute: standard single-task worker (30k-60k output tokens / $1.00-$2.50)",
            "Above-average compute: reading many files or iterative debugging (60k-120k output / $2.50-$6)",
            "High compute: heavy multi-file coding, repeated test/probe loops (120k-250k output / $6-$15)",
            "Very high compute: exhaustive exploration, big sweeps, or long reviews (250k-500k output / $15-$35)",
            "Extreme compute: huge overnight or multi-wave campaign (>500k output / >$35)",
        ],
    },
    "needs_local": {
        "type": "noul",
        "instructions": (
            "Does executing this brief ACTUALLY require this specific local Linux workstation (the server) — "
            "i.e. running on local GPUs/RTX cards/Slurm/gpuq, querying the running local Workbench server/ports, "
            "reading local-only files outside git (.workbench/, ~/.claude/, local SQLite/logs, local model weights, the owner's vault/credentials), "
            "driving a local browser/Playwright/hidden desktop, running delegate.py/systemd/SSH? "
            "Answer NO if the brief is pure repo work (code edits, unit tests, static code/security reviews, docs) "
            "that merely MENTIONS those terms in code being edited, background prose, constraints forbidding them, or boilerplate."
        ),
    },
    "primary_local_need": {
        "type": "choice",
        "instructions": "Identify the primary local-machine dependency actually required to execute this brief, or repo_only if a clean cloud git clone can run it.",
        "criteria": {
            "repo_only": "Can run in a clean git clone (editing/reviewing repo files, running pytest/CPU scripts, docs); local terms are only mentioned, negated, or mocked.",
            "gpu_or_local_model": "Requires executing on local GPU/CUDA/RTX/Slurm/gpuq or loading local model weights/Whisper/Qwen.",
            "live_server_or_state": "Requires querying the live Workbench server/ports, systemd timers/logs, delegate.py CLI, or local non-git state (.workbench/, ~/.claude/, local DB/logs).",
            "browser_or_secrets": "Requires launching a real browser/Playwright/hidden desktop, SSH to another host, or accessing the owner's vault/credentials/live API keys.",
        },
    },
    "turns_target_into_ceiling": {
        "type": "noul",
        "instructions": (
            "Compare the owner's verbatim quoted words against the rest of the brief. "
            "Does the brief improperly turn a number or budget that the owner gave as an approximate TARGET (without bounding it as a max/cap/limit/under/at most) "
            "into a hard MAXIMUM or strict ceiling (e.g. 'within budget', 'must not exceed', 'under €8,000', '<=', 'cannot go over', 'hard cap')? "
            "Answer NO if: (a) the owner himself bounded that specific number ('max', 'at most', 'under', 'cap', 'tops', 'dont go over', 'limit'), "
            "(b) the brief faithfully treats the owner's number as an approximate target/around/stretch-allowed, or "
            "(c) a ceiling in the brief applies to a DIFFERENT quantity than the number the owner gave (e.g. The owner said 'test 10 models', brief says 'keep summary under 10 lines')."
        ),
    },
}
_DECISIONS_ETA = {}
_DECISIONS_ETA_MAX = 512
_DECISIONS_CACHE = {}
_DECISIONS_CACHE_MAX = 512
_DECISIONS_FAIL_TTL_S = 30.0


def _tool(name):
    """A module of tools/ (llm_chain, untrusted, fleetlog), imported on first use: routing works without them."""
    import importlib
    tools = str(Path(__file__).resolve().parents[2] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    return importlib.import_module(name)


def _model_prompt(head):
    c = load().get("classifier") or {}
    untrusted = _tool("untrusted")                            # the brief quotes web text and the owner; frame it as data
    return (str(c.get("prompt") or "") + "\n\n" + untrusted.wrap(head, source="delegation brief", rule=False)
            + "\nAnswer with the kind.")


def authorized_gemini_models(d=None):
    """Authorized base Gemini model slugs from workbench/routing.json, falling back to AUTHORIZED_GEMINI_MODELS."""
    if AUTHORIZED_GEMINI_MODELS != _DEFAULT_AUTHORIZED_GEMINI_MODELS:
        return frozenset(str(m).strip().removeprefix("google:").lower() for m in AUTHORIZED_GEMINI_MODELS if str(m).strip())
    raw = (d if isinstance(d, dict) else load()).get("authorized_gemini_models")
    if isinstance(raw, list) and raw:
        return frozenset(str(m).strip().removeprefix("google:").lower() for m in raw if str(m).strip())
    return AUTHORIZED_GEMINI_MODELS


def check_gemini_model(model, d=None):
    """Refuse any unapproved Gemini (`gemini-*` / `google:gemini-*`) model with ValueError (06-12)."""
    slug = str(model or "").strip().removeprefix("google:").lower()
    base = _EFFORT_SUFFIX.sub("", slug)
    if not base.startswith("gemini-"):
        return model
    allow = authorized_gemini_models(d)
    if base not in allow:
        raise ValueError(
            f"unapproved Gemini model {model!r} (base {base!r}); authorized Gemini models: {', '.join(sorted(allow))}"
        )
    return model


def default_provider():
    """Workspace default delegation provider ('google' by default; Claude/OpenAI work when explicitly selected)."""
    return str(load().get("provider_default") or "google").strip().lower()


def gemini_rule(kind):
    """{model, effort} for Gemini (`google:`) workers of this kind."""
    d = load()
    gm = d.get("gemini_models") or {}
    out = dict(gm[kind]) if kind in gm else {"model": "google:gemini-4-neon", "effort": "high"}
    check_gemini_model(out.get("model"), d)
    return out


def calm_gemini(gr):
    """A rule-picked Gemini worker (no --model/--effort): Neon, never Carbon, never xhigh/max ("Neon is high
    ONLY, never xhigh; never spawn carbon unless explicitly asked"). routing.json can drift; the spawn edge cannot."""
    gr = dict(gr or {})
    base = _gemini_base(gr.get("model"))
    if base.endswith("-carbon"):
        gr["model"] = "google:gemini-4-neon"
    if str(gr.get("effort") or "").lower() in ("", "xhigh", "max"):
        gr["effort"] = "high"
    return gr


def _chain_steps(c):
    """Normalize routing.json `classifier.chain` entries to [(provider, model), ...]."""
    raw = c.get("chain") or [["agy", "gemini-4-neon-low"]]
    out = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            out.append((str(item[0]), str(item[1])))
        elif isinstance(item, str) and item.strip():
            s = item.strip()
            out.append(("agy", s.removeprefix("google:")) if s.startswith(("google:", "gemini-")) else ("claude", s))
    steps = out or [("agy", "gemini-4-neon-low")]
    for provider, mdl in steps:
        if provider == "agy" or str(mdl or "").strip().removeprefix("google:").lower().startswith("gemini-"):
            check_gemini_model(mdl)
    return steps


def _ask_model(head, c):
    """(kind, why, model): one structured call through tools/llm_chain.py (Gemini-primary by default;
    Claude still supported if configured in routing.json `classifier.chain`). The test seam."""
    llm_chain = _tool("llm_chain")
    chain = _chain_steps(c)
    out, use = llm_chain.structured(_model_prompt(head), MODEL_SCHEMA, chain=chain, timeout_s=int(c.get("timeout_s", 60)),
                                    effort="low", service="model-routing")
    return out.get("kind"), str(out.get("why") or "")[:300], use.get("model")


def _under_test():
    try:
        return _tool("fleetlog")._under_test()
    except Exception:                                        # noqa: BLE001
        return False


def _strip_not_yours(brief):
    """Strip the delegate.py auto-appended `## Not yours to decide` tail so raw and wrapped briefs share one key."""
    s = str(brief or "")
    m = _AUTO_NOT_YOURS.search(s)
    return s[:m.start()].rstrip() if m else s


def _brief_key(brief, c=None):
    cfg = c if isinstance(c, dict) else (load().get("classifier") or {})
    head = _strip_not_yours(brief)[:int(cfg.get("chars", 3000))]
    return hashlib.sha1(head.rstrip().encode("utf-8", "replace")).hexdigest()[:16], head


def _extract_eta_scores(answers):
    if not isinstance(answers, dict):
        return None
    out = {}
    db = answers.get("duration_bucket")
    if isinstance(db, dict) and db.get("score") is not None:
        try:
            out["duration_score"] = round(float(db["score"]), 4)
        except (TypeError, ValueError):
            pass
    cb = answers.get("token_cost_bucket")
    if isinstance(cb, dict) and cb.get("score") is not None:
        try:
            out["cost_score"] = round(float(cb["score"]), 4)
        except (TypeError, ValueError):
            pass
    return out or None


def _extract_gates(answers, c=None):
    if not isinstance(answers, dict):
        return None
    cfg = c if isinstance(c, dict) else {}
    local_th = float(cfg.get("decisions_local_threshold", DECISIONS_LOCAL_THRESHOLD))
    ceil_th = float(cfg.get("decisions_ceiling_threshold", DECISIONS_CEILING_THRESHOLD))
    out = {}
    nl = answers.get("needs_local")
    if isinstance(nl, dict) and nl.get("noul") is not None:
        try:
            p = float(nl["noul"])
            out["needs_local_p"] = round(p, 4)
            out["needs_local"] = p >= local_th
        except (TypeError, ValueError):
            pass
    pln = answers.get("primary_local_need")
    if isinstance(pln, dict) and pln.get("choice"):
        out["primary_local_need"] = str(pln["choice"])
    tc = answers.get("turns_target_into_ceiling")
    if isinstance(tc, dict) and tc.get("noul") is not None:
        try:
            p = float(tc["noul"])
            out["ceiling_p"] = round(p, 4)
            out["turns_target_into_ceiling"] = p >= ceil_th
        except (TypeError, ValueError):
            pass
    return out or None


def _put_bounded(cache, cap, key, val):
    if len(cache) >= cap and key not in cache:
        cache.pop(next(iter(cache)))
    cache[key] = val


def _store_decisions_eta(key, eta_scores):
    if eta_scores and key:
        _put_bounded(_DECISIONS_ETA, _DECISIONS_ETA_MAX, key, dict(eta_scores))


def _store_decisions(key, dec):
    if not key:
        return
    if dec is None:
        _put_bounded(_DECISIONS_CACHE, _DECISIONS_CACHE_MAX, key, {"_failed_at": time.monotonic()})
        return
    _put_bounded(_DECISIONS_CACHE, _DECISIONS_CACHE_MAX, key, dict(dec))
    if dec.get("eta"):
        _store_decisions_eta(key, dec["eta"])


def alias_decisions(src_brief, dst_brief):
    """Share an already-cached Decisions verdict when a brief is amended (e.g. add_verdicts) before routing."""
    try:
        src_key, _ = _brief_key(src_brief)
        dst_key, _ = _brief_key(dst_brief)
        if src_key != dst_key:
            if src_key in _DECISIONS_CACHE:
                _put_bounded(_DECISIONS_CACHE, _DECISIONS_CACHE_MAX, dst_key, dict(_DECISIONS_CACHE[src_key]))
            if src_key in _DECISIONS_ETA:
                _store_decisions_eta(dst_key, _DECISIONS_ETA[src_key])
    except Exception:                                        # noqa: BLE001 - cache alias is advisory
        pass


def _find_cached(key, pred, *, limit=200):
    for r in reversed(_read_jsonl(CACHE, limit=limit, tail_bytes=512_000)):
        if r.get("key") == key and pred(r):
            return r
    return None


def cached_decisions_eta(brief):
    """Return piggybacked `{duration_score, cost_score}` cached from a recent Decisions routing call, or None.
    Pure lookup: never makes a network or model call and never raises."""
    try:
        key, _ = _brief_key(brief)
        if key in _DECISIONS_ETA:
            return dict(_DECISIONS_ETA[key])
        r = _find_cached(key, lambda row: isinstance(row.get("decisions_eta"), dict), limit=200)
        if r:
            _store_decisions_eta(key, r["decisions_eta"])
            return dict(r["decisions_eta"])
    except Exception:                                        # noqa: BLE001 - cache lookup is advisory
        pass
    return None


def decisions_brief(brief, *, fetch=True):
    """Return the piggybacked Decisions verdict bundle for `brief` (routing + ETA + cloudroute + ceilings), or None.
    Makes at most one `gemini-decision-1` call per brief key (cached in RAM + disk); `fetch=False` is lookup-only."""
    try:
        c = load().get("classifier") or {}
        key, head = _brief_key(brief, c)
        cached = _DECISIONS_CACHE.get(key)
        if cached is not None:
            if "_failed_at" in cached:
                if time.monotonic() - cached["_failed_at"] < _DECISIONS_FAIL_TTL_S:
                    return None
                _DECISIONS_CACHE.pop(key, None)
            else:
                return dict(cached)
        r = _find_cached(key, lambda row: isinstance(row.get("decisions_gates"), dict), limit=200)
        if r:
            entry = {
                "kind": r.get("kind"),
                "tier_conf": float(r.get("tier_conf") or 0.0),
                "latency_ms": float(r.get("latency_ms") or 0.0),
                "eta": r.get("decisions_eta"),
                "gates": dict(r["decisions_gates"]),
            }
            _store_decisions(key, entry)
            return dict(entry)
        if not fetch or not _decisions_enabled(c):
            return None
        dec = _ask_decisions(head, c)
        _store_decisions(key, dec)
        return dict(dec) if dec is not None else None
    except Exception:                                        # noqa: BLE001 - strict fail-safe
        return None


def cached_decisions_gates(brief):
    """Pure lookup of piggybacked `{needs_local, primary_local_need, turns_target_into_ceiling, ...}` or None."""
    dec = decisions_brief(brief, fetch=False)
    return dict(dec["gates"]) if isinstance(dec, dict) and isinstance(dec.get("gates"), dict) else None


def _decisions_enabled(c):
    env = os.environ.get("WB_ROUTING_DECISIONS")
    if env == "off" or c.get("decisions") is False:
        return False
    if env != "on" and _under_test():
        return False
    return True


def _ask_decisions(head, c):
    """Tier-1 fast classifier via Gemini Decisions (`gemini-decision-1`) with piggybacked ETA/cost + start gates.
    Returns `{kind, tier_conf, p_thought, latency_ms, in_tokens, eta, gates}` or None on failure/missing key."""
    try:
        gd = _tool("gemini_decisions")
    except Exception:                                        # noqa: BLE001
        return None
    th = float(c.get("decisions_tier_conf", DECISIONS_TIER_CONF))

    def _meta(ans):
        k = (ans.get("kind") or {}).get("choice")
        probs = (ans.get("kind") or {}).get("probabilities") or {}
        pt = sum(float(probs.get(x, 0.0)) for x in DECISIONS_THOUGHT)
        tc = max(pt, 1.0 - pt)
        eta_s = _extract_eta_scores(ans) or {}
        gates = _extract_gates(ans, c) or {}
        return {
            "kind": k,
            "tier_conf": round(tc, 4),
            "fast_path": bool(k in MODEL_KINDS and tc >= th),
            **eta_s,
            **gates,
        }

    res = gd.decide(
        head,
        DECISIONS_QUESTIONS,
        service="model-routing",
        timeout_s=float(c.get("decisions_timeout_s", 5.0)),
        meta_fn=_meta,
    )
    if not res:
        return None
    ans = res.get("answers") or {}
    kind_ans = ans.get("kind") or {}
    kind = kind_ans.get("choice")
    probs = kind_ans.get("probabilities") or {}
    try:
        p_thought = sum(float(probs.get(k, 0.0)) for k in DECISIONS_THOUGHT)
        tier_conf = max(p_thought, 1.0 - p_thought)
    except (TypeError, ValueError):
        return None
    return {
        "kind": kind,
        "tier_conf": round(tier_conf, 4),
        "p_thought": round(p_thought, 4),
        "latency_ms": float(res.get("latency_ms") or 0.0),
        "in_tokens": int(res.get("in_tokens") or 0),
        "eta": _extract_eta_scores(ans),
        "gates": _extract_gates(ans, c),
    }


def _log(outcome, t0, detail, model=None, **extra):
    """One fleetlog row per model call (core rule: every service that spends an LLM logs it). Never raises."""
    try:
        _tool("fleetlog").log("model-routing", "classify", res="llm", target=model or "gemini-4-neon-low",
                              outcome="ok" if outcome == "ok" else "fail", seconds=round(time.time() - t0, 3),
                              detail=str(detail)[:200], **extra)
    except Exception:                                        # noqa: BLE001 - logging never blocks a start
        pass


def classify_model(brief):
    """(kind, why, how): what the model classifier (routing.json `classifier`) calls a brief, cached by the hash of the head
    the rules read; how = "decisions-fast", "model" or "cache". (None, reason, "off"/"failed") when it is switched off or no
    model answered: the caller falls back to the word rules. Never raises."""
    c = load().get("classifier") or {}
    env = os.environ.get("WB_ROUTING_MODEL")
    if not c.get("on") or env == "off":
        return None, "model classifier off", "off"
    if env != "on" and _under_test():                # a test run never calls a model unless it asks to (WB_ROUTING_MODEL=on);
        return None, "a test runner is a parent process", "test"   # a real start seen as one is an outage the watcher counts
    key, head = _brief_key(brief, c)
    hit = _find_cached(key, lambda row: row.get("kind") in MODEL_KINDS, limit=2000)
    if hit:
        if isinstance(hit.get("decisions_eta"), dict):
            _store_decisions_eta(key, hit["decisions_eta"])
        if isinstance(hit.get("decisions_gates"), dict):
            _store_decisions(key, {"kind": hit["kind"], "tier_conf": float(hit.get("tier_conf") or 0.0),
                                   "latency_ms": float(hit.get("latency_ms") or 0.0),
                                   "eta": hit.get("decisions_eta"), "gates": hit["decisions_gates"]})
        return hit["kind"], hit.get("why", ""), "cache"

    dec_tried = _decisions_enabled(c)
    dec = dec_eta = dec_gates = dec_fallback_reason = None
    if dec_tried:
        t_dec = time.time()
        try:
            dec = decisions_brief(brief, fetch=True)
        except Exception as e:                               # noqa: BLE001 - strict fail-safe to fallback chain
            dec = None
            dec_fallback_reason = f"error:{type(e).__name__}"
        if dec is not None:
            dec_eta, dec_gates = dec.get("eta"), dec.get("gates")
            if dec_eta:
                _store_decisions_eta(key, dec_eta)
            th = float(c.get("decisions_tier_conf", DECISIONS_TIER_CONF))
            if dec.get("kind") in MODEL_KINDS and float(dec.get("tier_conf") or 0.0) >= th:
                kind = dec["kind"]
                why = f"decisions-fast (tier_conf={dec['tier_conf']:.2f})"
                extra = {**({"decisions_eta": dec_eta} if dec_eta else {}), **({"decisions_gates": dec_gates} if dec_gates else {})}
                _log("ok", t_dec, f"{kind}: {why}", "gemini-decision-1", routing_source="decisions-fast",
                     latency_ms=dec["latency_ms"], tier_conf=dec["tier_conf"], **extra)
                _append_jsonl(CACHE, {"t": time.time(), "key": key, "kind": kind, "why": why, "model": "gemini-decision-1",
                                      "source": "decisions-fast", "tier_conf": dec["tier_conf"], "latency_ms": dec["latency_ms"], **extra})
                return kind, why, "decisions-fast"
            dec_fallback_reason = f"low_conf({float(dec.get('tier_conf') or 0.0):.2f}<{th:.2f})"
        elif not dec_fallback_reason:
            dec_fallback_reason = "unavailable"

    t0 = time.time()
    try:
        kind, why, model = _ask_model(head, c)
    except Exception as e:                                   # noqa: BLE001 - routing falls back to the word rules
        _log("failed", t0, f"{type(e).__name__}: {e}",
             routing_source="fallback" if dec_tried else "model",
             **({"decisions_fallback_reason": dec_fallback_reason} if dec_fallback_reason else {}))
        return None, f"{type(e).__name__}: {e}"[:200], "failed"
    if kind not in MODEL_KINDS:
        _log("failed", t0, f"answered {kind!r}", routing_source="fallback" if dec_tried else "model")
        return None, f"model answered {kind!r}", "failed"
    lat_ms = round((time.time() - t0) * 1000.0, 1)
    src = "fallback" if dec_tried else "model"
    extra = {**({"tier_conf": dec["tier_conf"]} if dec is not None else {}),
             **({"decisions_eta": dec_eta} if dec_eta else {}),
             **({"decisions_gates": dec_gates} if dec_gates else {})}
    _log("ok", t0, f"{kind}: {why}", model, routing_source=src, latency_ms=lat_ms,
         **({"decisions_fallback_reason": dec_fallback_reason} if dec_fallback_reason else {}), **extra)
    _append_jsonl(CACHE, {"t": time.time(), "key": key, "kind": kind, "why": why, "model": model,
                          "source": src, "latency_ms": lat_ms, **extra})
    return kind, why, "model"


def route_kind(brief):
    """(kind, how, why) for a brief with no --kind: a standing rule (rule_kind), else the model classifier, else the word
    rules ("rules"). The model's `build` becomes the word rules' build kind (build-small, build-combo) when those say a
    build, else `build`; its `writeup` is the writeup kind."""
    k, how = rule_kind(brief)
    if k:
        return k, how, ""
    mk, why, how = classify_model(brief)
    if mk is None:                 # "rules": no model answered; "rules-test": looked like a test run (both counted by the
        return classify(brief), {"failed": "rules", "test": "rules-test"}.get(how, "rules-off"), why   # watcher); "rules-off": off
    if mk == "build":
        rk = classify(brief)
        return (rk if rk in ("build", "build-small", COMBO) else "build"), how, why
    return mk, how, why


def thought_signal(brief):
    """The phrase that marks a brief as thought work by the word rules alone (a declared kind, or a thought verb in its
    heading), or None: the watcher's second opinion on a Sonnet worker that the model classifier does not replace
    (routing.json `thought_heading`)."""
    k = declared(brief)
    if k and family_of(rule(k).get("model")) != "sonnet":
        return f"declares itself {k}"
    pat = load().get("thought_heading")
    t = title_of(str(brief or "")[:HEAD])
    m = re.search(pat, t, re.I) if pat and t else None
    return f"heading says '{m.group(0).lower()}'" if m else None


def combo_ready():
    """(ok, why): may a combo task start now? The gpuq queue is not paused (quiet hours), a local_model licence is free or
    the expected wait is within the router's cap, and Slurm answers (tools/local_qwen/handheld.py ready()). Any failure
    is "not ready": the worker is then a plain build, never a stuck one. Local Qwen is retired (24-11), so in practice
    only a forced --kind build-combo reaches it."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "handheld", Path(__file__).resolve().parents[2] / "tools" / "local_qwen" / "handheld.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.ready()
    except Exception as e:                                   # noqa: BLE001 - advice only
        return False, f"combo router unavailable: {type(e).__name__}: {e}"[:200]


def starts():
    """The recorded `delegate.py start` lines, oldest first."""
    return _read_jsonl(STARTS)


def enforcing():
    """The enforcement window (routing.json `enforce`): {from, workers, seen, left} while an override of the rule
    needs a reason, else None. The owner, 2026-10-07 (audit letter lmuxkfed1k6w, 'ok them all'): Sonnet where the rule
    says Sonnet for the next 10-15 workers. `workers` null = no end."""
    e = load().get("enforce") or {}
    if not e or not e.get("workers"):
        return {**e, "seen": 0, "left": None} if e else None
    seen = sum(1 for r in starts() if str(r.get("day", "")) >= str(e.get("from", "")))
    return {**e, "seen": seen, "left": max(0, int(e["workers"]) - seen)} if seen < int(e["workers"]) else None


def pick(brief, kind=None, model=None, effort=None, why=None):
    """What `delegate.py start` runs a worker on. `kind` is explicit (--kind) or classified from the brief;
    `model`/`effort` are the caller's own choice (--model/--effort) and win, with a warning when they
    differ from the rule. While `enforcing()`, a model that differs from the rule needs `why` (--why): without it
    this raises ValueError. A brief that hits the escalate list is already routed to Opus, so it needs no reason.
    Returns {kind, source, model, effort, rule_model, rule_effort, followed, tag, why, warning, override_why,
    autocompact}; `autocompact` is the kind's own threshold (routing.json `autocompact_why`), None = the pane default."""
    d = load()
    if model:
        check_gemini_model(model, d)
    source = "kind" if kind else "classified"
    if kind and kind not in (d.get("kinds") or {}):
        raise ValueError(f"unknown kind {kind!r}: one of {', '.join(d.get('kinds') or {})}")
    how, model_why = ("kind", "") if kind else (None, "")
    if kind:
        k = kind
    else:
        k, how, model_why = route_kind(brief)
    combo_fit_brief, fallback = k == COMBO, None
    if k == COMBO and not kind:                  # classified, not forced: the queue decides, and a refusal is recorded
        ok, cwhy = combo_ready()
        if not ok:
            k, fallback = classify(brief, combo=False), cwhy
    r = rule(k)
    gr = gemini_rule(k)
    esc = d.get("escalate") or {}
    if not kind and esc.get("match") and re.search(esc["match"], str(brief or "")[:HEAD], re.I):
        r = {**r, **esc["to"], "tag": esc.get("tag", r.get("tag")), "evidence": esc.get("why")}
        if isinstance(esc.get("to_gemini"), dict):
            gr = {**gr, **esc["to_gemini"]}
        else:
            gr = {"model": "google:gemini-4-neon", "effort": "high"}
        check_gemini_model(gr.get("model"), d)
        source = "escalated"
    gr = calm_gemini(gr)
    if _gemini_base(model):                      # an explicit Gemini --model is the caller's; its effort is too, else high
        gr = {"model": model, "effort": effort or gr["effort"]}
    elif effort:
        gr["effort"] = effort
    out = {"kind": k, "source": source, "rule_model": r["model"], "rule_effort": r.get("effort"),
           "model": model or r["model"], "effort": effort or (gr["effort"] if _gemini_base(model) else r.get("effort")),
           "gemini_model": gr["model"], "gemini_effort": gr["effort"],
           "tag": r.get("tag"),
           "why": r.get("evidence"), "warning": None, "override_why": None,
           "combo_fit": combo_fit_brief, "combo_fallback": fallback,
           "autocompact": r.get("autocompact")}         # the kind's threshold for its worker, None = the pane default
    out["combo_hint"] = None
    if not kind and k in ("build", "build-small"):          # a small build one line short of the combo: tell the orchestrator which
        ok, hwhy, _, _ = combo_fit(brief, k)      # not `why`: that is the caller's override reason, checked below
        if not ok and hwhy in COMBO_HINTED:
            out["combo_hint"] = ("combo: add `Files: a.py, b.py` (1-3 Python files) and `Tests: test_a.py` to route "
                                 f"through {COMBO} when enabled, or pass --kind {COMBO} ({hwhy})")
    out["classifier"], out["classifier_why"] = how, model_why
    out["routing_source"] = "decisions-fast" if how == "decisions-fast" else ("fallback" if how == "model" else how)
    eta_s = cached_decisions_eta(brief)
    if eta_s:
        out["decisions_eta"] = eta_s
    # thought work on Sonnet ("this is not a coding job and we are passing it to a dumb sonnet"): a --kind or
    # --model that lands on Sonnet gets a second opinion; a thought kind there is a warning here and a watcher page later
    out["classified_kind"], out["thought_warning"] = (k if not kind else None), None
    if family_of(out["model"]) == "sonnet" and (kind or model):
        ck, chow, cwhy2 = (k, how, model_why) if not kind else route_kind(brief)
        out["classified_kind"] = ck
        if ck in THOUGHT_KINDS:
            out["thought_warning"] = (f"routing: this brief reads as {ck} ({chow}{': ' + cwhy2 if cwhy2 else ''}), thought work "
                                      f"that runs {rule(ck)['model']} (24-10); it is starting on {out['model']}. Drop "
                                      f"--kind/--model, or pass --why with the reason it is not thought work.")
    out["followed"] = rule_followed(out["model"], r["model"], gr["model"])
    if not out["followed"]:
        lock = enforcing()
        if lock and not str(why or "").strip():
            raise ValueError(
                f"routing: {k} -> {r['model']} {r.get('effort')} ({r.get('tag')}), you asked for {out['model']}. "
                f"Overrides are enforced for the next {lock['left']} workers (The owner, 2026-10-07): pass --why \"<reason>\" "
                f"with --model, or drop --model. Why the rule says so: {r.get('evidence')}")
        out["override_why"] = str(why or "").strip() or None
        out["warning"] = (f"routing: {k} -> {r['model']} {r.get('effort')} ({r.get('tag')}); you chose "
                          f"{out['model']}"
                          + (f" because: {out['override_why']}" if out["override_why"] else "")
                          + f". Why the rule says so: {r.get('evidence')}")
    return out


def with_note(brief, kind):
    """The brief a worker gets: its kind's `worker_note` (how a kind is worked) appended."""
    note = str(((load().get("kinds") or {}).get(kind) or {}).get("worker_note") or "").strip()
    return f"{brief}\n\n[{kind}] {note}" if note else brief


def record_start(worker, name, routed, model, effort):
    """Append one line to STARTS for a worker `delegate.py start` has registered. Never raises."""
    gm = routed.get("gemini_model") or gemini_rule(routed.get("kind")).get("model")
    row = {"t": time.time(), "day": time.strftime("%Y-%m-%d"), "worker": worker, "name": name,
           "kind": routed["kind"], "source": routed["source"], "rule_model": routed["rule_model"],
           "gemini_rule_model": gm,
           "model": model, "followed": rule_followed(model, routed["rule_model"], gm),
           "override_why": routed.get("override_why"), "effort": effort,
           "classifier": routed.get("classifier"), "routing_source": routed.get("routing_source"),
           "classified_kind": routed.get("classified_kind")}
    if isinstance(routed.get("decisions_eta"), dict):
        row["decisions_eta"] = routed["decisions_eta"]
    if str(routed.get("classifier") or "").startswith("rules") and routed.get("classifier_why"):
        row["classifier_why"] = str(routed["classifier_why"])[:200]     # why the model classifier did not answer
    if routed.get("thought_warning"):            # a thought brief started on Sonnet: the watcher's thought-on-sonnet pages it
        row["thought_warning"] = True
    if routed.get("combo_fit"):                  # the brief suited the combo: where it went, and why not the combo
        row["combo_fit"], row["combo_fallback"] = True, routed.get("combo_fallback")
    elif routed.get("combo_hint"):               # a build one line short of fitting (no Files:/Tests: line): counted by the watcher
        row["combo_hint"] = True
    _append_jsonl(STARTS, row)


AGENT_DIR = STARTS.parent
WATCH_HOURS = 48
DOWN_AFTER = 3          # model-classifier failures in WATCH_HOURS before the watcher pages


def brief_of(worker):
    """The brief a worker was started with: the first user message of its pane log, without delegate.py's opening line and
    the kind's worker note; '' when the log is gone."""
    try:
        with open(AGENT_DIR / f"{worker}.jsonl", encoding="utf-8") as f:
            for n, ln in enumerate(f):
                if n > 200:
                    break
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(e, dict):
                    continue
                t = str(e.get("text") or "")
                if e.get("kind") == "user" and t.startswith("Task delegated to you"):
                    return re.sub(r"\n\n\[[\w-]+\] .*\Z", "", t.split("\n\n", 1)[-1], flags=re.S)
    except OSError:
        pass
    return ""


def thought_on_sonnet(now=None, hours=WATCH_HOURS, rows=None, brief=brief_of):
    """[(key, text)] for the watcher's `thought-on-sonnet` invariant (burn 24-10; "this is not a coding job and
    we are passing it to a dumb sonnet"): (1) a worker started on Sonnet in the last `hours` whose brief reads as thought
    work, by the start's own second opinion (thought_warning / classified_kind) or by the word rules alone (thought_signal:
    a declared kind, a review/audit/verify/research verb in the heading), with no --why; juror seats are Sonnet by rule.
    (2) the model classifier failing: DOWN_AFTER or more starts routed by the word-rules fallback because no model answered."""
    now = time.time() if now is None else now
    cut = now - hours * 3600
    src_rows = starts() if rows is None else rows
    rows = []
    for r in src_rows:
        if not isinstance(r, dict):
            continue
        try:
            rt = float(r.get("t") or 0)
        except (TypeError, ValueError):
            continue
        if rt >= cut:
            rows.append(r)
    out = []
    for r in rows:
        if family_of(r.get("model")) != "sonnet" or r.get("kind") == "juror" or r.get("override_why"):
            continue
        ck = r.get("classified_kind")
        why = (f"reads as {ck}" if r.get("thought_warning") or ck in THOUGHT_KINDS else None) \
            or thought_signal(brief(r.get("worker") or ""))
        if why:
            out.append((f"w-{r.get('worker')}", f"worker \"{r.get('name')}\" ({r.get('worker')}) runs Sonnet as {r.get('kind')} "
                        f"but its brief {why}: thought work runs Opus (routing.json, 24-10)"))
    down = [r for r in rows if r.get("classifier") in ("rules", "rules-test")]
    if len(down) >= DOWN_AFTER:
        out.append(("classifier-down", f"{len(down)} of {len(rows)} starts in {hours} h were routed by the word rules because the "
                    f"model classifier gave no answer or took the start for a test run (last: {down[-1].get('classifier_why')}); the "
                    "word rules send about half "
                    "of thought briefs to Sonnet"))
    return out


def render():
    d = load()
    L = ["# Model routing for delegated work",
         "",
         "Generated from `workbench/routing.json` (`python workbench/panes/model_routing.py render --write`); edit the JSON, "
         "not this file. The daily token audit revisits every line; a `provisional` line has thin evidence.",
         "",
         "\"if a lower model can be delegated for some task that we use the cheaper model, and we have like "
         "good docs/rules on when that's acceptable\".",
         "",
         "`python workbench/delegate.py start` picks from these rules: it classifies the brief, or take `--kind <kind>`; "
         "`--model`/`--effort` override and print the rule's reason; `--model` needs `--why \"<reason>\"` while the enforcement "
         "window below is open. The pane the owner talks to keeps the model he picked.",
         "",
         "## Models", "", "| Model | Price per MTok (in / cache read / out) | Speed | Use for |", "|---|---|---|---|"]
    for k, m in d.get("models", {}).items():
        L.append(f"| {k} (`{m['id']}`) | {m['price']} | {m['speed']} | {m['use']} |")
    cl, dec = d.get("classifier") or {}, d.get("declare") or {}
    if cl or dec:
        L += ["", "## How a brief gets its kind", "",
              "With no `--kind`, the first of these that applies: (1) the escalate list below (Opus); (2) a rule kind's heading "
              "(juror, writeup, synthesis); (3) the brief's own declaration in its first "
              f"{dec.get('within', 600)} characters (\"This is a review.\", \"this is not a coding job\"): {dec.get('why', '')}; "
              f"(4) the model classifier ({', '.join((f'{x[0]}:{x[1]}' if isinstance(x, list) else str(x)) for x in (cl.get('chain') or []))}, {'on' if cl.get('on') else 'off'}): {cl.get('why', '')}; "
              "(5) the word rules (`match` patterns, the heading counting three times) when no model answers. A `--kind` or "
              "`--model` that lands on Sonnet still gets steps 1-4 as a second opinion: a thought kind there prints a warning "
              "and the watcher check `thought-on-sonnet` pages the worker."]
    L += ["", "Fast mode: " + d.get("fast_mode", ""), "", "## Task kinds", "",
          "| Kind | Model, effort | Use when | Not when | Evidence | Tag |", "|---|---|---|---|---|---|"]
    for k, r in d.get("kinds", {}).items():
        ac = f", autocompact {r['autocompact'] // 1000}k" if r.get("autocompact") else ""
        L.append(f"| **{k}** | {r['model']}, {r['effort']}{ac} | {r['use_when']} | {r['not_when']} | {r['evidence']} | {r['tag']} |")
    if d.get("autocompact_why"):
        L += ["", "Autocompact: " + d["autocompact_why"]]
    e = d.get("escalate") or {}
    if e:
        L += ["", "## Escalate to Opus", "", f"A brief naming the server's core files or a bug of unknown cause goes to "
              f"{e['to']['model']} {e['to']['effort']} whatever its kind (`{e['match']}`). {e['why']} ({e['tag']})"]
    en = d.get("enforce") or {}
    if en:
        L += ["", "## Enforced routing", "", en.get("text", "") + f" (from {en.get('from')}, {en.get('workers')} workers; "
              "every start is recorded in `~/.claude/workbench-agent/routing-starts.jsonl`)"]
    bt = d.get("burn_trial") or {}
    if bt:
        L += ["", "## Burn trial", "", bt.get("text", "") + f" (from {bt.get('from')}, {bt.get('tag')}; log `{bt.get('log')}`)"]
    L += ["", "## Local model", "", "Local Qwen 27B is RETIRED (it does not pay off and stresses the server's GPUs): "
          "no worker, digest or classifier runs on it. Small frontier models (Haiku, Gemini 4 Neon) take that work; the GPUs "
          "stay for ML and training."]
    for sec_key, heading in (("estimates", "Time estimates"), ("cloud", "Cloud first"),
                             ("combo", "Hybrid local-model combo (retired, history only)")):
        sec = d.get(sec_key) or {}
        if sec:
            L += ["", f"## {heading}", "", sec.get("text", "") + f" (from {sec.get('from')}, {sec.get('tag')})"]
    L += ["", "## Not decided here", "",
          "- the owner's own panes (the surface): his choice. The audit proposes changes by letter.",
          "- Burn units: `tools/burn/` and the burn skill (Opus 5.5 high and Gemini 4 Neon high builds; Sonnet is retired for "
          "code, 08-12); the burn trial above is history."]
    return "\n".join(L) + "\n"


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    a = list(argv if argv is not None else sys.argv[1:])
    if a[:1] == ["classify"]:
        print(json.dumps(pick(" ".join(a[1:])), indent=1))
    elif a[:1] == ["render"]:
        text = render()
        if "--write" in a:
            DOC.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {DOC}")
        else:
            print(text)
    else:
        print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
