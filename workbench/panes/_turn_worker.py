"""Turn-taking worker: decides when the owner has finished talking. A child of the workbench server, never imported by it.

Two small ONNX models on the CPU, in their own process for the same reason as Whisper and Kokoro (native code):
  Silero VAD v6 (MIT, shipped inside faster-whisper) says, every 32 ms, whether there is speech.
  Smart Turn v3.2 (pipecat-ai, BSD-2) listens to the last 8 s when a pause starts and says whether the turn is over,
  from intonation and pace rather than words: a trailing "and um..." is a pause, not an ending.
The rule is Pipecat's: a 200 ms pause asks Smart Turn once; "done" ends the turn, "not done" waits for more speech,
and FALLBACK_MS of silence ends it anyway so a wrong "not done" never leaves the mic open forever.

Protocol, one JSON object per line:
    in   {"id": 3, "sid": "abc", "pcm": "<base64 16-bit mono 16 kHz>", "reset": true}
    out  {"id": 3, "heard": true, "silence": 420, "prob": 0.93, "done": true, "why": "turn"}   or   {"id": 3, "error": "..."}
"reset" starts a new utterance for that sid. The first line out is {"ready": true, "load": 0.4}.

It exits on EOF. Model files: ~/.cache/smart-turn/smart-turn-v3.2-cpu.onnx and faster_whisper/assets/silero_vad_v6.onnx.
"""
import base64
import json
import os
import sys
import time
from pathlib import Path

MODELS = Path(os.environ.get("WB_TURN_MODELS", Path.home() / ".cache" / "smart-turn"))
SR = 16000
FRAME = 512                    # Silero's frame at 16 kHz: 32 ms
CONTEXT = 64
WINDOW = 8 * SR                # Smart Turn hears the last 8 s
SPEECH_P = 0.5
STOP_MS = int(os.environ.get("WB_TURN_STOP_MS", 200))
FALLBACK_MS = int(os.environ.get("WB_TURN_FALLBACK_MS", 3000))
DONE_P = float(os.environ.get("WB_TURN_DONE_P", 0.5))
FORGET_S = 600


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def features(audio, np, mel):
    """Whisper log-mel of the last 8 s, as Smart Turn's inference.py builds it with transformers'
    WhisperFeatureExtractor(chunk_length=8, do_normalize=True): zeros padded at the front, 80 x 800."""
    audio = audio[-WINDOW:]
    if len(audio) < WINDOW:
        audio = np.pad(audio, (WINDOW - len(audio), 0))
    audio = (audio - audio.mean()) / np.sqrt(audio.var() + 1e-7)
    return mel(audio.astype(np.float32), padding=0)[None].astype(np.float32)


class Utterance:
    def __init__(self, np):
        self.np = np
        self.audio = np.zeros(0, np.float32)     # at most WINDOW + one frame
        self.rem = np.zeros(0, np.float32)       # samples not yet a whole frame
        self.h = np.zeros((1, 1, 128), np.float32)
        self.c = np.zeros((1, 1, 128), np.float32)
        self.ctx = np.zeros((1, CONTEXT), np.float32)
        self.heard = False
        self.run = 0                             # consecutive speech frames
        self.silent = 0                          # samples of silence since the last speech
        self.asked = False                       # Smart Turn already asked during this pause
        self.prob = None
        self.used = time.time()


def main():
    t = time.time()
    import numpy as np
    import onnxruntime as ort
    import faster_whisper
    from faster_whisper.feature_extractor import FeatureExtractor

    def session(path):
        o = ort.SessionOptions()
        o.inter_op_num_threads = 1
        o.intra_op_num_threads = 2
        o.log_severity_level = 4
        return ort.InferenceSession(str(path), o, providers=["CPUExecutionProvider"])

    vad = session(Path(faster_whisper.__file__).parent / "assets" / "silero_vad_v6.onnx")
    turn = session(MODELS / "smart-turn-v3.2-cpu.onnx")
    mel = FeatureExtractor(feature_size=80, chunk_length=8)
    out({"ready": True, "load": round(time.time() - t, 1)})

    def turn_prob(u):
        return float(turn.run(None, {"input_features": features(u.audio, np, mel)})[0].reshape(-1)[0])

    live = {}
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        rid = req.get("id")
        try:
            now = time.time()
            for k in [k for k, u in live.items() if now - u.used > FORGET_S]:
                del live[k]
            sid = str(req.get("sid") or "")
            if req.get("reset") or sid not in live:
                live[sid] = Utterance(np)
            u = live[sid]
            u.used = now
            pcm = np.frombuffer(base64.b64decode(req.get("pcm") or ""), dtype="<i2").astype(np.float32) / 32768.0
            u.audio = np.concatenate([u.audio, pcm])[-WINDOW:]
            buf = np.concatenate([u.rem, pcm])
            n = len(buf) // FRAME * FRAME
            u.rem = buf[n:]
            done, why = False, None
            for i in range(0, n, FRAME):
                frame = buf[i:i + FRAME][None]
                p, u.h, u.c = vad.run(None, {"input": np.concatenate([u.ctx, frame], 1), "h": u.h, "c": u.c})
                u.ctx = frame[:, -CONTEXT:]
                if float(np.asarray(p).reshape(-1)[0]) > SPEECH_P:
                    u.run += 1
                    if u.run >= 2:                   # 64 ms: a click or a tap on the desk is not speech
                        u.heard, u.silent, u.asked = True, 0, False
                else:
                    u.run = 0
                    u.silent += FRAME
            ms = u.silent * 1000 // SR
            if u.heard and not done:
                if ms >= STOP_MS and not u.asked:
                    u.asked = True
                    u.prob = turn_prob(u)
                    if u.prob > DONE_P:
                        done, why = True, "turn"
                if not done and ms >= FALLBACK_MS:
                    done, why = True, "fallback"
            if done:
                live.pop(sid, None)
            out({"id": rid, "heard": u.heard, "silence": int(ms),
                 "prob": None if u.prob is None else round(u.prob, 3), "done": done, "why": why})
        except Exception as e:                      # a bad request is an answer, not a death
            out({"id": rid, "error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    main()
