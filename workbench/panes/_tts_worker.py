"""Text-to-speech worker: a child of the workbench server, never imported by it.

Kokoro-82M (hexgrad, Apache-2.0) through kokoro-onnx on the CPU. ONNX Runtime is native code, so like the Whisper
worker it lives in its own process: panes/tts.py owns it, talks over stdin/stdout and starts a fresh one when it dies.

Protocol, one JSON object per line:
    in   {"id": 3, "text": "...", "voice": "am_michael" | "am_michael:60,am_onyx:40", "speed": 1.0 | "auto"}
    out  {"id": 3, "wav": "<base64 16-bit mono WAV>", "secs": 0.9, "audio": 2.4}   or   {"id": 3, "error": "..."}
The first line out is {"ready": true, "load": 1.2, "voices": [...]} once the model is in memory.

It exits on EOF, so a server restart or module reload never leaves it behind. Model files live in
~/.cache/kokoro (kokoro-v1.0.onnx, voices-v1.0.bin); nothing leaves this machine.
"""
import base64
import io
import json
import os
import re
import sys
import time
from pathlib import Path

MODELS = Path(os.environ.get("WB_TTS_MODELS", Path.home() / ".cache" / "kokoro"))
THREADS = int(os.environ.get("WB_TTS_THREADS", "6"))
# speed "auto" (1.4-1.5 for talk, slower "when he's telling me results or technically complex things"):
# each sentence gets its own pace from how many numbers and technical words it carries.
FAST = float(os.environ.get("WB_TTS_FAST", "1.45"))
SLOW = float(os.environ.get("WB_TTS_SLOW", "1.2"))
GAP_S = 0.12                                       # between sentences spoken at different speeds


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def style(k, spec, cache):
    """'am_michael' or a blend 'am_michael:60,am_onyx:40' (weights are normalised)."""
    spec = str(spec or "").strip()
    if spec not in cache:
        parts = [p.split(":") for p in spec.split(",") if p.strip()]
        pairs = [(p[0].strip(), float(p[1]) if len(p) > 1 else 1.0) for p in parts if p[0].strip()]
        if not pairs:
            raise ValueError("empty voice")
        total = sum(w for _, w in pairs) or 1.0
        if len(cache) >= 64:
            cache.pop(next(iter(cache)))
        cache[spec] = sum(k.get_voice_style(v) * (w / total) for v, w in pairs)
    return cache[spec]


SENTENCE = re.compile(r"(?<=[.!?;:])\s+")       # a stop then a space: "0.387" stays whole
NUMBER = re.compile(r"\d")
TECH = re.compile(r"[A-Z]{2,}|[a-z][A-Z]|[_/=%×±<>^]|\w{13,}|\w\.\w")


def pace(sentence):
    """Speed for one sentence: FAST for plain talk, SLOW once a quarter of its words are numbers or jargon."""
    words = sentence.split()
    if not words:
        return FAST
    dense = sum(1.0 if NUMBER.search(w) else 0.7 if TECH.search(w) else 0.0 for w in words) / len(words)
    x = min(1.0, max(0.0, (dense - 0.05) / 0.2))     # 5% dense or less: FAST; 25% or more: SLOW
    return round(FAST + (SLOW - FAST) * x, 2)


def main():
    t = time.time()
    os.environ.setdefault("OMP_NUM_THREADS", str(THREADS))
    import numpy as np
    import soundfile as sf
    import onnxruntime as ort
    from kokoro_onnx import Kokoro
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = THREADS          # leave the rest of the cores to everything else
    opts.inter_op_num_threads = 1                # prevents ONNX threadpool contention (2.5x faster on Ryzen 9900X)
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess = ort.InferenceSession(str(MODELS / "kokoro-v1.0.onnx"), opts, providers=["CPUExecutionProvider"])
    k = Kokoro.from_session(sess, str(MODELS / "voices-v1.0.bin"))
    voices = sorted(k.get_voices())
    cache = {}
    # Warm ONNX memory arena and espeakng phonemizer once at startup so the first real reply pays zero JIT spike.
    try:
        v0 = style(k, os.environ.get("WB_TTS_VOICE", "am_michael:60,am_onyx:40"), cache)
        k.create("ok", voice=v0, speed=FAST, lang="en-us")
    except Exception:
        pass
    out({"ready": True, "load": round(time.time() - t, 1), "voices": voices})
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if not isinstance(req, dict):
            continue
        rid = req.get("id")
        try:
            t = time.time()
            text, voice = str(req["text"])[:2000], style(k, req.get("voice") or "am_michael", cache)
            if str(req.get("speed")) == "auto":
                parts = [(m.strip(), pace(m)) for m in SENTENCE.split(text) if m.strip()] or [(text, FAST)]
                runs = []                               # neighbours at the same pace go to Kokoro together
                for sent, sp in parts:
                    if runs and runs[-1][1] == sp:
                        runs[-1][0] += " " + sent
                    else:
                        runs.append([sent, sp])
                pieces = []
                for i, (chunk, sp) in enumerate(runs):
                    a, sr = k.create(chunk, voice=voice, speed=sp, lang="en-us")
                    if i:
                        pieces.append(np.zeros(int(sr * GAP_S), a.dtype))
                    pieces.append(a)
                audio = np.concatenate(pieces)
            else:
                audio, sr = k.create(text, voice=voice, speed=float(req.get("speed") or 1.0), lang="en-us")
            buf = io.BytesIO()
            sf.write(buf, np.asarray(audio), sr, format="WAV", subtype="PCM_16")
            out({"id": rid, "wav": base64.b64encode(buf.getvalue()).decode("ascii"),
                 "secs": round(time.time() - t, 2), "synth_ms": round((time.time() - t) * 1000.0, 1),
                 "audio": round(len(audio) / sr, 2)})
        except Exception as e:                      # a bad request is an answer, not a death
            out({"id": rid, "error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    main()
