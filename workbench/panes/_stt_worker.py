"""Speech-to-text worker: a child of the workbench server, never imported by it.

Whisper runs native code (CTranslate2). A crash there is a dead process, not an
exception, so it must not happen inside the server — panes/stt.py owns this
process, talks to it over stdin/stdout, and starts a fresh one when it dies.

Protocol, one JSON object per line:
    in   {"id": 3, "path": "C:/.../clip.webm", "prompt": "LOBO, TabPFN, ..."}
         "corpus": false: the clip is not copied to CORPUS (open mic, panes/openmic.py: other people's voices)
    out  {"id": 3, "text": "...", "secs": 1.4, "audio": 4.2, "words": 3.9, "voice": 4.0}   or   {"id": 3, "error": "..."}
         words: where the last kept word ends, voice: where the voice detector last heard speech (seconds);
         "tail": true when speech Whisper skipped was read again (dropped_tail below).
The first line out is {"ready": true, "load": 3.1} once the model is in memory.

It exits on EOF: when the server drops the pipe — a module reload, a server
restart, a crash — the worker goes with it instead of lingering as an orphan.
Everything stays on this machine; the model loads from the local HF cache.
"""
import json
import re
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    from panes._procs import owned_descendants
except ImportError:                     # run as a script from workbench/panes
    from _procs import owned_descendants

os.environ.setdefault("HF_HUB_OFFLINE", "1")      # cached model only: no network at runtime

# English dictation: large-v3-turbo with int8 weights since 17-11 ("why is my transcription all of a sudden trash ...
# We can use a bigger model maybe if it doesn't take much resources"). On 206 of his own clips (analysis/whisper-voice-2026-11) a blind
# Opus judge took its reading over small.en's in 44 clips and small.en's in 28 (101 clips read differently); words missing against
# the judged best reading, the 72 clips of 17-11: 1.4% against 5.1%. It holds 1.29 GB on the card (small.en 0.81 GB) and read a clip
# in 0.19 s on average, a 30 s clip in at most 0.47 s (RTX 5070 Ti). WB_STT_MODEL=small.en brings the old model back.
MODEL = os.environ.get("WB_STT_MODEL", "large-v3-turbo")
# Weights per model on the GPU, float16 for any other: int8_float16 halves turbo (2.3 -> 1.29 GB) and read the 206 clips the same
# (99% word overlap with float16). The multilingual model is the same name, so Auto and English share one copy.
GPU_COMPUTE = {"large-v3-turbo": "int8_float16"}
# Any other language needs a multilingual model: small.en cannot write Second-language whatever `language` says. Loaded the
# first time a clip asks for one and kept beside the English one (open mic in another language).
MODEL_MULTI = os.environ.get("WB_STT_MODEL_MULTI", "large-v3-turbo")
LANGS = {"en": "en", "hr": "hr", "auto": None}      # the choices the page offers; Auto becomes en or hr before a clip is read
# Second-language is read by a Second-language fine-tune of large-v3-turbo (GoranS/whisper-large-v3-turbo-hr-parla, Apache-2.0, converted to CTranslate2;
# provenance in the folder's README), when its folder is there: MODEL_MULTI is then only Auto's language detector. 12-11, on live open
# mic chunks: "the transcription model for creation is trash". 128 chunks of real spontaneous Second-language (ParlaSpeech-HR) made to sound like
# a room mic and cut by open mic's own Segmenter, GPU: word error 38.2% turbo, 21.0% this model (17.7% without its trailing "Hvala.");
# FLEURS in the same degrade, speech it did not train on: 23.4% against 19.2%.
HR_DIR = Path(os.environ.get("WB_STT_MODEL_HR") or Path(__import__("pwd").getpwuid(os.getuid()).pw_dir) / ".cache" / "workbench" / "whisper-hr-ct2")


def hr_model():
    """The Second-language model: the fine-tune's folder, else the multilingual one."""
    return str(HR_DIR) if (HR_DIR / "model.bin").is_file() else MODEL_MULTI


# Auto's Second-language reader: Whisper large-v3-turbo's Second-language fine-tune trained on further on mixed Second-language/English talk (synthetic splices,
# FLEURS, public podcasts labelled by Haiku, and the 17-11 call's training part; /var/tmp/csft round 1 run A, 18-11). In Auto, against
# today's Second-language reader (gpuq 11776): call hold-out the owner 22.4% -> 21.2%, the guest 23.1% -> 21.2% word error; 117 mixed call-degraded clips
# 23.7% -> 20.7%; the owner's English dictation 4.0% both. Only Auto uses it; the Second-language setting keeps HR_DIR. Missing folder: hr_model().
HRMIX_DIR = Path(os.environ.get("WB_STT_MODEL_HRMIX") or Path(__import__("pwd").getpwuid(os.getuid()).pw_dir) / ".cache" / "workbench" / "whisper-hrmix-ct2")


def hr_auto_model():
    return str(HRMIX_DIR) if (HRMIX_DIR / "model.bin").is_file() else hr_model()
THREADS = int(os.environ.get("WB_STT_THREADS", "8"))
# GPU first: measured 2026-10-01 on the 1650 Ti, small.en float16 runs about 2x
# faster than int8 on the CPU (5 s clip 1.9 s vs 3.9 s, 40 s clip 5.8 vs 12.6),
# same text, and does not slow down when another job has the CPU pinned.
# "cpu" forces the old path; the GPU path falls back to it on any failure.
DEVICE = os.environ.get("WB_STT_DEVICE", "cuda")
# Room the GPU path needs: large-v3-turbo int8_float16 held 1.29 GB at its peak on the server (17-11; small.en float16 812 MiB) plus
# about 300 MiB a clip works in.
NEED_MB = 1600
# A worker that started (or fell back) on the CPU because both cards were full looks for room again this often, in a background thread (never on a clip's way). 17-11 23:32: the local
# model held both cards while the worker started, it stayed on the CPU for the rest of its life (8 threads, ~600% of the machine, nice -5, 10 s of speech
# in 11 s) though a card had 2.5 GB free by 23:40.
GPU_RETRY_S = float(os.environ.get("WB_STT_GPU_RETRY_S", "60"))

# Whisper was trained on subtitles, so on silence or a cough it emits the
# credits it saw most often. None of these is ever a real dictated prompt.
PHANTOMS = {"", ".", "you", "thank you", "thank you.", "thanks for watching",
            "thanks for watching!", "thank you for watching", "thank you for watching.",
            "thanks for listening", "thanks for listening.", "thank you for listening",
            "thank you for listening.", "please subscribe", "please subscribe.",
            "like and subscribe", "like and subscribe.", "subscribe", "subscribe.",
            "bye", "bye.", "okay.", "so", "uh", "um"}
# Pure non-speech subtitle tags Whisper emits on wind, clicks or static (never real dictated words).
NONSPEECH_RE = re.compile(r"^(?:\s*(?:\[[^\]]{1,40}\]|\([^)]{1,40}\)|♪+|[.…\-–—]+)\s*)+$")
SUBTITLE_CREDIT_RE = re.compile(r"^(?:subtitles?\s+by|captions?\s+by|transcribed\s+by|translated\s+by|amara\.org)\b", re.I)
# The same on silence in other languages: the subtitle credits Whisper saw most (Second-language subtitles end with the site's name).
PHANTOMS_OTHER = {"", ".", "titlovi.com", "titlovi.com.", "hvala što ste gledali", "hvala što ste gledali.", "hvala vam što ste gledali",
                  "prijevod i obrada: titlovi.com", "amara.org", "sub by amara.org"}
# German hallucinations Whisper large-v3-turbo emits on short (<2.5 s) English clips or room noise.
GERMAN_PHANTOMS = {
    "das stimmt", "vielen dank", "danke schön", "dankeschön", "bitte schön", "bitteschön",
    "danke fürs zuschauen", "vielen dank fürs zuschauen", "vielen dank für ihre aufmerksamkeit",
    "bis zum nächsten mal", "tschüss", "auf wiedersehen", "guten tag", "ja, genau",
    "untertitel", "untertitel der amara.org-community", "untertitel von stephanie geiger",
}
_GERMAN_WORDS = frozenset({
    "das", "stimmt", "vielen", "dank", "untertitel", "danke", "bitte", "nicht", "und", "ich",
    "ist", "wir", "sie", "ein", "eine", "einen", "einer", "für", "fürs", "zuschauen", "tschüss",
    "schön", "genau", "auch", "noch", "schon", "sehr", "gut", "guten", "wiedersehen", "nächsten",
})
_GERMAN_CHARS_RE = re.compile(r"[äöüßÄÖÜ]")


def looks_german(text, secs=0.0):
    """True when an English clip decoded as a known German Whisper hallucination."""
    t = str(text or "").strip()
    if not t:
        return False
    low = t.lower().strip(" .,!?;:\"'")
    if low in GERMAN_PHANTOMS or low.startswith("untertitel"):
        return True
    words = re.findall(r"[a-zäöüß]+", low)
    if not words:
        return False
    hits = sum(1 for w in words if w in _GERMAN_WORDS)
    if _GERMAN_CHARS_RE.search(t) and hits >= 1:
        return True
    if (secs and secs < 2.5 and len(words) <= 6 and hits >= max(1, (len(words) + 1) // 2)) or (len(words) >= 2 and hits / len(words) >= 0.6):
        return True
    return False


def en_fallback_model():
    """Return a locally cached English-only fallback model without touching the network, or None."""
    hub = Path(os.environ.get("HF_HUB_CACHE") or (Path.home() / ".cache" / "huggingface" / "hub"))
    for repo, name in (("models--Systran--faster-whisper-small.en", "small.en"),
                       ("models--Systran--faster-whisper-medium.en", "medium.en"),
                       ("models--distil-whisper--distil-large-v3.5-ct2", "distil-whisper/distil-large-v3.5-ct2")):
        if name != MODEL and (hub / repo / "snapshots").is_dir():
            return name
    return None


FIXES = Path(__file__).resolve().parent.parent / "stt_fixes.txt"

# Background GPU runs (my-project's CV runner) register here. Measured 2026-10-02: a GPU at full load made a 24 s
# clip take 10.5 s instead of 3.2, so the worker pauses every registered process tree for the seconds it transcribes
# and resumes it after. It also writes its own GPU memory footprint, which the runs' memory cap leaves free.
YIELD = Path(__file__).resolve().parents[2] / "registry" / "gpu_yield"
# a test that runs the real worker points this elsewhere (WB_STT_VRAM_FILE): the checkout's registry is never a test's to write
# (19-11: test_stt_model wrote registry/stt_vram.json mid-suite and the scratch harness's registry sentinel failed test_autoreload)
VRAM_FILE = Path(os.environ.get("WB_STT_VRAM_FILE") or Path(__file__).resolve().parents[2] / "registry" / "stt_vram.json")


def device_file(pid=None):
    """Where a worker says which device it is on (stt.py status reads it): the GPU move happens in the background, between clips, so no reply carries it."""
    return Path(tempfile.gettempdir()) / f"wb_stt_device_{pid or os.getpid()}.json"


def say_device(device, index):
    try:
        device_file().write_text(json.dumps({"device": device, "gpu": index if device == "cuda" else None}), encoding="utf-8")
    except OSError:
        pass
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Every dictated clip and its text, kept to train a voice that sounds like the owner later (The owner, 2026-10-04). Outside the
# repo on purpose: personal audio, never committed or pushed; live Workbench and the twin both write here. Opus webm
# runs about 3 KB per second of speech, so even an hour a day of dictation is roughly 4 GB a year.
CORPUS = Path(os.environ.get("WB_VOICE_CORPUS", Path.home() / "voice-corpus"))


def keep(path, text, secs):
    """Copy the clip into CORPUS and add a line to clips.jsonl. Never raises: transcription matters more."""
    try:
        import shutil
        now = time.localtime()
        day = CORPUS / time.strftime("%Y-%m-%d", now)
        day.mkdir(parents=True, exist_ok=True)
        dest = day / (time.strftime("%H%M%S", now) + f"-{os.getpid() % 1000:03d}{Path(path).suffix}")
        shutil.copyfile(path, dest)
        with open(CORPUS / "clips.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"file": dest.relative_to(CORPUS).as_posix(), "text": text, "secs": secs,
                                "at": time.strftime("%Y-%m-%dT%H:%M:%S", now), "model": MODEL}) + "\n")
    except Exception:
        pass


UNHEARD_MAX = 30


def keep_unheard(path):
    """A clip that came back with no words goes to CORPUS/unheard (the last UNHEARD_MAX), so the next "it heard
    nothing" can be played and measured: on 11-10 15:16 two clips came back voice 0 and nothing was left to tell a
    silent or garbled mic from a decoder fault. Never raises."""
    try:
        import shutil
        d = CORPUS / "unheard"
        d.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, d / (time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid() % 1000:03d}{Path(path).suffix}"))
        for old in sorted(d.iterdir())[:-UNHEARD_MAX]:
            old.unlink(missing_ok=True)
    except Exception:
        pass


def gpu_used_mb(index=0):
    try:
        r = subprocess.run(["nvidia-smi", "-i", str(index), "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
        return float(r.stdout.split()[0])
    except Exception:                               # no nvidia-smi: nothing to measure
        return None


def gpu_rows():
    """[(index, display_active, free MiB)] per GPU from nvidia-smi; None when it does not answer."""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=index,display_active,memory.free", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
        rows = []
        for line in r.stdout.strip().splitlines():
            i, disp, free = (x.strip() for x in line.split(","))
            rows.append((int(i), disp, float(free)))
        return rows or None
    except Exception:
        return None


def pick_gpu(rows=None):
    """CUDA index for Whisper, or None for the CPU. One GPU (the laptop): it, as before. Several (the server): the card where
    Whisper costs the local model nothing, else the card with most room, else the CPU ("put the voice
    transcription on GPU definitely"; replaces the CPU-always rule of 10-10).
    The local model's KV pool is sized at its start by the tighter card (fit_serve.py: min free over the cards), and a
    resident Whisper takes ~800 MiB of it (95k tokens at 9 KiB a token). On the server GPU 0 also carries the desktop
    (gnome-shell, Chrome: ~1.5 GB) and GPU 1 is empty, so Whisper on GPU 1 leaves it as free as GPU 0 or freer and the pool
    does not shrink. So: among the cards with NEED_MB free, the one that stays at least as free as the tightest card
    after Whisper (most free first); none of those: the card with most free (the pool pays, the transcription is 3x
    faster and the CPU and RAM are freed); no card with NEED_MB: the CPU. With the model loaded both cards sit near
    the model's headroom, so Whisper starts on the CPU then. Measured: small.en int8 on the CPU, 8 threads, 0.9-1.9 s a
    clip (30-10) against ~0.3-0.5 s on the GPU.
    rows: (index, display_active, free MiB) per GPU, read from nvidia-smi when not given."""
    if rows is None:
        rows = gpu_rows()
        if rows is None:                            # no nvidia-smi: let CTranslate2 try device 0, the CPU if it fails
            return 0
    if len(rows) <= 1:
        return 0
    roomy = [r for r in rows if r[2] >= NEED_MB]
    if not roomy:
        return None
    tightest = min(r[2] for r in rows)
    free_pool = [r for r in roomy if r[2] - NEED_MB >= tightest]
    # the card that is itself the tightest costs the pool: only after the cards that do not
    best = max(free_pool or roomy, key=lambda r: r[2])
    return best[0]


def hold_gpu():
    """Suspend the registered background runs; returns them for release(). Never raises."""
    held = []
    try:
        import psutil
        pids = [int(f.stem) for f in YIELD.glob("*.json") if f.stem.isdigit()] if YIELD.exists() else []
        if not pids:
            return held
        (YIELD / "_yielding").write_text(str(time.time()), encoding="utf-8")
        for pid in pids:
            try:
                p = psutil.Process(pid)
                for q in [p] + owned_descendants(p):
                    q.suspend()
                    held.append(q)
            except psutil.Error:
                (YIELD / f"{pid}.json").unlink(missing_ok=True)      # gone: forget it
    except Exception:
        pass
    return held


def release(held):
    for q in held:
        try:
            q.resume()
        except Exception:
            pass
    try:
        (YIELD / "_yielding").unlink(missing_ok=True)
    except OSError:
        pass


def fix(text):
    """Apply stt_fixes.txt ("wrong -> right" per line): words Whisper keeps
    hearing as a more common one ("pain" for "pane"). Re-read on every clip,
    so a new line works on the next dictation, no restart. Whole words only,
    any case; a capitalised hit keeps its capital."""
    try:
        lines = FIXES.read_text(encoding="utf-8").splitlines()
    except OSError:
        return text
    for line in lines:
        if line.lstrip().startswith("#") or "->" not in line:
            continue
        wrong, right = (x.strip() for x in line.split("->", 1))
        if not wrong:
            continue
        def sub(m, right=right):
            return right[:1].upper() + right[1:] if m.group(0)[:1].isupper() else right
        text = re.sub(r"(?<![\w'])" + re.escape(wrong) + r"(?![\w'])", sub, text, flags=re.I)
    return text


def hvala(text):
    """The Second-language fine-tune closes about a quarter of short chunks with "Hvala." (thanks, the end of a parliament speech) that nobody said:
    31 of 128 chunks, against 6 for the model it came from. Dropped when it ends a sentence after other words; a clip that is only
    "Hvala." stays, a person says that."""
    return re.sub(r"(?<=\w)[.!?]?\s+Hvala[.!]?\s*$", ".", text) if re.search(r"\w[.!?]?\s+Hvala[.!]?\s*$", text) else text


def unloop(text, most=4, times=3):
    """Collapse a phrase of up to `most` words said `times`+ times in a row to
    one. At temperature 0 Whisper can fall into a loop on trailing silence and
    repeat a hint word ("MSC, MSC, MSC, ...") — the fallback that used to catch
    it cost 3x the time on long clips. Nobody dictates the same phrase thrice."""
    w = text.split()
    norm = [x.strip(",.;:!?").lower() for x in w]
    for n in range(1, most + 1):
        i, keep_w, keep_n = 0, [], []
        while i < len(w):
            j = i + n
            while j + n <= len(w) and norm[j:j + n] == norm[i:i + n]:
                j += n
            if (j - i) // n >= times:
                keep_w += w[j - n:j]; keep_n += norm[j - n:j]   # keep the last copy
                i = j
            else:
                keep_w.append(w[i]); keep_n.append(norm[i]); i += 1
        w, norm = keep_w, keep_n
    return " ".join(w)


# A dropped tail (2026-10-07 10:48, "...compact before their cash goes" from 11.8 s of speech that went on "cold.
# Isn't that like a genius feature for token saving?"). Whisper sometimes ends a 30 s window early: it emits
# end-of-text with no timestamp, and faster-whisper 1.2.1 (transcribe.py, the no-timestamp branch) then counts the
# whole window as read and skips the rest. Seen with the vocabulary given as both initial_prompt and hotwords; either
# alone read the clip whole, but hotwords alone lost "workbench" ("Has the fork been completed?"), so both stay.
# word_timestamps=True makes faster-whisper go back to the last word's end and read on, which recovered it; for a
# window that ends on a single timestamp it does not, so the voice detector checks too: speech more than TAIL_S past
# the last word is read once more on its own.
TAIL_S = 1.0


def voice_end(audio):
    """Seconds where the voice detector (Silero, faster-whisper's own) last heard speech; None if it cannot tell."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        spans = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=500, speech_pad_ms=100))
        return spans[-1]["end"] / 16000 if spans else 0.0
    except Exception:
        return None


def last_word(segs):
    ends = [s.words[-1].end if s.words else s.end for s in segs]
    return max(ends) if ends else 0.0


# Silence is a window Whisper both calls likely silent AND reads with low confidence: Whisper's own rule, which faster-whisper
# applies itself before a segment is returned. The worker used to drop every segment with no_speech_prob >= 0.6 whatever
# its confidence, and both numbers belong to the whole 30 s window: the owner's 60 s clip of 17-11 14:34 lost its second window
# (20.7-50.4 s, ~90 words, no_speech 0.75 at avg_logprob -0.15: read clearly), and the tail re-read got back only a scrap.
# A 92 s Kokoro monologue loses 20.6-71.1 s the same way (test_stt_long.py).
NO_SPEECH = 0.6
LOGPROB_MIN = -1.0
# At temperature=0.0 faster-whisper does not retry or drop high-compression decode loops on wind/static.
# Normal speech sits at compression_ratio ~1.2-2.0 and avg_logprob > -0.5; a looping hallucination on
# noise spikes both compression_ratio and negative logprob simultaneously.
COMPRESSION_MAX = 2.8
COMPRESSION_LOGPROB = -0.8


def silent(seg):
    """True for a segment Whisper's rule calls silence or a low-confidence repetition loop on noise."""
    if seg.no_speech_prob > NO_SPEECH and seg.avg_logprob < LOGPROB_MIN:
        return True
    cr = getattr(seg, "compression_ratio", None)
    if cr is not None and cr > COMPRESSION_MAX and seg.avg_logprob < COMPRESSION_LOGPROB:
        return True
    return False


# The vocabulary as initial_prompt too, besides hotwords: small.en needs both (above), but the large decoders given both recite it
# ("Zindi, CLAUDE.md, repo, Zindi, ...") or come back empty: large-v3-turbo did on 18 of the owner's 206 clips and garbled more; given
# hotwords alone it read all 206 and the blind judge took that reading over the initial_prompt-only one 7 to 1 (17-11).
def prompt_too(model):
    return str(getattr(model, "wb_name", MODEL)).endswith(".en")


def run(model, audio, prompt, offset=0.0, language="en"):
    """One Whisper pass -> (texts kept, where the last kept word ends + offset, info). language None: Whisper detects it."""
    segs, info = model.transcribe(
        audio, language=language, beam_size=5, vad_filter=True,
        condition_on_previous_text=False, temperature=0.0,
        initial_prompt=prompt if prompt_too(model) else None, hotwords=prompt, word_timestamps=True,
        no_speech_threshold=NO_SPEECH, log_prob_threshold=LOGPROB_MIN)
    kept = [s for s in segs if not silent(s)]               # decodes here
    return [s.text for s in kept], (last_word(kept) + offset if kept else offset), info


def read(model, audio, prompt, language="en"):
    """The clip's words -> (texts, words, voice, tail, info): words and voice in seconds (voice None if the
    detector failed); tail when speech past the last word was read again and gave more words."""
    phantoms = PHANTOMS if language == "en" else PHANTOMS | PHANTOMS_OTHER
    kept, words, info = run(model, audio, prompt, 0.0, language)
    voice, tail = voice_end(audio), False
    if voice is not None and voice - words > TAIL_S:          # speech after the last word: read it
        start = max(0.0, words - 0.2)
        more, end, _ = run(model, audio[int(start * 16000):], prompt, start, language)
        more = [x for x in more if x.strip().lower().strip(" .!") not in phantoms]
        if more:
            kept, words, tail = kept + more, max(words, end), True
    return kept, words, voice, tail, info


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def decode(path):
    """Clip -> mono float32 at 16 kHz. faster-whisper 1.2.1's own decoder calls
    av.open(metadata_errors=...), which PyAV 15+ removed, so decode here and
    hand the model samples instead of a path."""
    import av
    import numpy as np
    chunks = []
    with av.open(path) as c:
        rs = av.AudioResampler(format="s16", layout="mono", rate=16000)
        for frame in c.decode(audio=0):
            for f in rs.resample(frame):
                chunks.append(f.to_ndarray().reshape(-1))
        for f in rs.resample(None):
            chunks.append(f.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def cuda_dlls():
    """CTranslate2 needs cuDNN 9 and cuBLAS 12; torch ships both in torch/lib.
    Point the loader there without importing torch. PATH, not just
    add_dll_directory: cuBLAS is loaded lazily on the first encode, by a plain
    LoadLibrary that ignores the added directories (without this the first
    clip failed and the GPU path silently became the CPU one)."""
    import importlib.util
    if os.name != "nt":
        return _cuda_libs_linux()
    spec = importlib.util.find_spec("torch")
    for root in (spec.submodule_search_locations or []) if spec else []:
        lib = os.path.join(root, "lib")
        if os.path.isdir(lib):
            os.add_dll_directory(lib)
            os.environ["PATH"] = lib + os.pathsep + os.environ.get("PATH", "")


def _cuda_libs_linux():
    """CTranslate2 wants cuDNN 9 and cuBLAS 12. The pip packages nvidia-cudnn-cu12 / nvidia-cublas-cu12 put them in
    site-packages/nvidia/*/lib, which the loader does not search and LD_LIBRARY_PATH cannot change after start:
    load them by absolute path, global, so CTranslate2's own dlopen finds them already resident."""
    import ctypes
    import glob
    import importlib.util
    spec = importlib.util.find_spec("nvidia")
    for root in (list(spec.submodule_search_locations) if spec else []):
        for pat in ("cublas/lib/libcublasLt.so*", "cublas/lib/libcublas.so*", "cudnn/lib/libcudnn.so*"):
            for so in sorted(glob.glob(os.path.join(root, pat)))[:1]:
                try:
                    ctypes.CDLL(so, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def load(device, index=0, name=None):
    from faster_whisper import WhisperModel
    name = name or MODEL
    if device == "cuda":
        cuda_dlls()
        m = WhisperModel(name, device="cuda", device_index=index, compute_type=GPU_COMPUTE.get(name, "float16"))
    else:
        m = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=THREADS)
    m.wb_name = name
    return m


# Auto-detect ("autodetect doesnt work i tested and bullshit"). Whisper's own detection chooses among ~99 languages, and on
# Second-language speech it said Slovenian (0.94-0.97) for 3 of 16 clips of 3-6 s and a random language (Dutch, Portuguese, Russian...) at 0.3-0.7
# for 13 of 16 clips of 1.5 s (GPU, large-v3-turbo, FLEURS Second-language, 12-11); English was always right. This talk is English or Second-language, so
# Auto reads the model's probabilities as: English, or Second-language and its close neighbours (Slovenian, Serbian, Bosnian: what the model calls
# Second-language it half hears), whichever is likelier. A clip whose probability sits elsewhere is too short to tell: it keeps the language of
# the last clear one in the same talk (`ctx`), English to start with.
AUTO_HR = ("hr", "sl", "sr", "bs")
AUTO_SURE = 0.5                                     # English + Second-language-like share of the probability under which a clip is "too short to tell"
_LAST = {}                                          # ctx -> the language of its last clear clip


def lang_probs(model, audio, detect=None):
    """-> {"en": p, "hr": p} (hr: Second-language and its neighbours, AUTO_HR), or None when detection fails."""
    try:
        _, _, probs = (detect or model.detect_language)(audio)
    except Exception:
        return None
    p = dict(probs)
    return {"en": float(p.get("en", 0.0)), "hr": sum(float(p.get(k, 0.0)) for k in AUTO_HR)}


def auto_language(model, audio, ctx="", detect=None):
    """-> 'en' or 'hr' for Auto, see above."""
    key = str(ctx or "")[:60]
    got = lang_probs(model, audio, detect)
    if got and sum(got.values()) >= AUTO_SURE:
        _LAST[key] = max(got, key=got.get)
        if len(_LAST) > 200:
            _LAST.pop(next(iter(_LAST)))
        return _LAST[key]
    return _LAST.get(key, "en")


# Auto reads mixed Second-language/English talk stretch by stretch ("way better transcription of second-language/english mix that me and
# the guest talk"; "currently what we had wasn't really working"). One language per clip lost the other language's words: the Second-language
# fine-tune drops English outright (92% of English words missing in mixed clips). The clip is cut where the voice detector hears a pause of
# PIECE_GAP_MS and each piece gets its own language (auto_language); a piece under PIECE_SURE_S takes its neighbour's (too short to hear
# reliably), and neighbouring pieces of one language join into a stretch that its model reads whole, cut at the middle of the pause
# between stretches. A one-language clip is therefore one read of the whole clip, as before; only a real switch cuts it.
# Measured on 117 FLEURS hr/en clips spliced mid-sentence through an Opus 24 kbit/s call degrade (gpuq 10515, 17-11), piece by piece,
# word error: mixed 31.8% -> 26.0%, one sentence in each language 48.8% -> 6.8%. Reading every 200 ms piece on its own split words
# ("Tendulkar" -> "endulkar") and cost one-sentence clips 8.0% -> 12.0% (en), 9.3% -> 11.9% (hr) (blind review, 18-11); joining fixes it.
PIECE_GAP_MS = 200
PIECE_MIN_S = 0.3
PIECE_SURE_S = 1.0
SWITCH_P = 0.9               # a piece of SWITCH_MIN_S or more leaves the clip's language only at this share of en+hr. GPU 11789, 18-11:
SWITCH_MIN_S = 1.5          # 300 one-sentence FLEURS clips switched 2 -> 0 (all false); the 117 mixed clips kept 17 of 19 switch pieces
                            # and all 17 clips that had one
STRETCH_MAX_S = 25.0          # one read of 30 s of one language dropped its first sentence (FLEURS 3-sentence clips); a 20 s cap split
                              # single sentences of 21-29 s mid-phrase. GPU 11852: one-sentence clips over 20 s en 8.3% -> 5.7%, hr 8.8% -> 8.2%;
                              # three-sentence clips en 22.4% -> 23.6%, hr 29.6% -> 29.8% (29.5 s: hr three-sentence 32.2%)


def piece_language(model, piece, home, detect=None):
    """A piece leaves the clip's own language only when the other one is unmistakable: SWITCH_P of the English + Second-language probability.
    A Second-language sentence with one piece heard as English went to the English model, which translated it ("one of the main attractions
    of the South Africa"; word error 20% -> 67%, blind review 18-11)."""
    p = lang_probs(model, piece, detect)
    other = "hr" if home == "en" else "en"
    if p and sum(p.values()) >= AUTO_SURE and p[other] >= SWITCH_P * (p["en"] + p["hr"]):
        return other
    return home


def pieces(audio):
    """(start, end) samples of the clip's speech, cut at pauses of PIECE_GAP_MS; the whole clip when the detector hears nothing."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        sp = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=PIECE_GAP_MS, speech_pad_ms=60))
        out = [(s["start"], s["end"]) for s in sp if s["end"] - s["start"] >= PIECE_MIN_S * 16000]
    except Exception:
        out = []
    return out or [(0, len(audio))]


def stretches(ps, langs, n):
    """Pieces [(start, end)] with their languages (None for one not heard) -> [(start, end, lang)]: pieces under PIECE_SURE_S take the
    language of the nearest piece long enough to trust (the earlier one on a tie), neighbours of one language join, a stretch longer than
    STRETCH_MAX_S is cut at its pause nearest the middle, and the stretches tile the clip [0, n), cut at the middle of the pause between
    them, so no word at a piece's edge is clipped."""
    if not ps:
        return [(0, n, "en")]
    sure = [i for i, (s, e) in enumerate(ps) if e - s >= PIECE_SURE_S * 16000]
    if sure:
        langs = [langs[i] if i in sure else langs[min(sure, key=lambda j: (abs(j - i), j))] for i in range(len(ps))]
    groups = []
    for p, lng in zip(ps, langs):
        if groups and groups[-1][1] == lng:
            groups[-1][0].append(p)
        else:
            groups.append([[p], lng])

    def split(g):
        if g[-1][1] - g[0][0] <= STRETCH_MAX_S * 16000 or len(g) < 2:
            return [g]
        mid = (g[0][0] + g[-1][1]) / 2
        k = min(range(1, len(g)), key=lambda i: abs((g[i - 1][1] + g[i][0]) / 2 - mid))
        return split(g[:k]) + split(g[k:])
    out = [[g[0][0], g[-1][1], lng] for members, lng in groups for g in split(members)]
    for k in range(len(out) - 1):
        mid = (out[k][1] + out[k + 1][0]) // 2
        out[k][1], out[k + 1][0] = mid, mid
    out[0][0], out[-1][1] = 0, n
    return [tuple(x) for x in out]


def tidy(parts, prompt):
    """Whisper's text per stretch [(text, lang)] -> the clip's text: English fixes on English stretches, then on the joined text loops
    collapsed, phantoms, non-speech subtitle tags and recited hint words dropped, and the Second-language model's closing Hvala when a Second-language stretch ends the clip."""
    langs = {lng for _, lng in parts}
    text = unloop(" ".join((fix(t) if lng == "en" else t).strip() for t, lng in parts if t.strip()).strip())
    if not text or NONSPEECH_RE.match(text) or SUBTITLE_CREDIT_RE.match(text):
        return ""
    if text.lower().strip(" .!") in {p.strip(" .!") for p in (PHANTOMS if langs == {"en"} else PHANTOMS | PHANTOMS_OTHER)}:
        return ""
    # given near-silence Whisper recites the prompt ("Workbench, PLS,
    # MSC," — the user's first real clip). Nobody dictates only hint words.
    hint = {w.strip(" .,;:").lower() for w in (prompt or "").split(",")}
    said = [w.strip(" .,;:!?").lower() for w in text.split()]
    if said and all(w in hint for w in said):
        return ""
    return text if parts[-1][1] == "en" else hvala(text)


def read_as(get, audio, lang, req):
    """-> (text, lang, words, voice, tail, info). en / hr: the whole clip in that language. auto: stretch by stretch (above); lang is then
    'en', 'hr' or 'mixed'. The vocabulary hint and stt_fixes.txt are English (The owner's words, English mishearings): never for Second-language."""
    prompt = req.get("prompt") or None

    def one(piece, lng):
        hr = hr_auto_model() if lang == "auto" else hr_model()
        kept, words, voice, tail, info = read(get(MODEL if lng == "en" else hr), piece, prompt if lng == "en" else None, lng)
        text = " ".join(x.strip() for x in kept).strip()
        secs = len(piece) / 16000.0
        if lng == "en" and looks_german(text, secs):
            cands = [(fb, prompt)] if (fb := en_fallback_model()) else []
            cands.append((MODEL, ("English speech only. " + (prompt or "")).strip()))
            for mdl, prm in cands:
                try:
                    k2, w2, v2, t2, i2 = read(get(mdl), piece, prm, "en")
                    txt2 = " ".join(x.strip() for x in k2).strip()
                    if not looks_german(txt2, secs):
                        return txt2, w2, v2, t2, i2
                except Exception:
                    pass
            return "", 0.0, voice, False, info
        return text, words, voice, tail, info

    if lang != "auto":
        text, words, voice, tail, info = one(audio, lang)
        return tidy([(text, lang)], prompt if lang == "en" else None), lang, words, voice, tail, info
    ps = pieces(audio)
    multi = get(MODEL_MULTI)
    home = auto_language(multi, audio, req.get("ctx"))           # the clip's own language, as one language per clip heard it
    langs = [(piece_language(multi, audio[s:e], home) if e - s >= SWITCH_MIN_S * 16000 else home) if e - s >= PIECE_SURE_S * 16000 else None
             for s, e in ps]
    parts = stretches(ps, langs if any(langs) else [home] * len(ps), len(audio))
    out, words, tail = [], 0.0, False
    for s, e, lng in parts:
        text, w, _, t, _ = one(audio[s:e], lng)
        out.append((text, lng))
        if text:
            words = max(words, s / 16000 + w)
        tail = tail or t
    from types import SimpleNamespace
    langs = [lng for t, lng in out if t]
    kind = langs[0] if len(set(langs)) == 1 else ("mixed" if langs else "en")
    used = any(lng == "en" for _, lng in out)
    return tidy(out, prompt if used else None), kind, words, voice_end(audio), tail, SimpleNamespace(duration=len(audio) / 16000)


def lang_of(req):
    """The request's language choice: 'en' (the default, and for anything unknown), 'hr' or 'auto'."""
    v = str(req.get("lang") or "en").lower()
    return v if v in LANGS else "en"


def main():
    t = time.time()
    device = DEVICE
    index = pick_gpu() if device == "cuda" else 0
    if index is None:                               # no GPU with room that is not the display's
        device, index = "cpu", 0
    before = gpu_used_mb(index) if device == "cuda" else None
    models = {}                                     # model name -> loaded model; the English one now, others on first use

    where = {}                                      # model name -> "cuda" / "cpu": where each one lives

    def get(name):
        """The loaded model. On the GPU, a model with no room beside the main one reads on the CPU, alone; only the main model failing moves the worker
        to the CPU. 17-11 23:46: the Second-language model (1.6 GB) did not fit beside turbo (1.3 GB) in the 2.5 GB left on a card, the whole worker went to
        the CPU, reloaded everything there, and kept 2.7 GB of the card for nothing (status "cpu", 237% CPU)."""
        nonlocal device
        if name not in models:
            if device == "cuda":
                try:
                    models[name], where[name] = load("cuda", index, name), "cuda"
                    return models[name]
                except Exception:                   # no GPU, no DLLs, no VRAM
                    if name == MODEL or not models:
                        device = "cpu"
                        models.clear()
                        where.clear()
            models[name], where[name] = load("cpu", 0, name), "cpu"
        return models[name]

    gpu_wanted = DEVICE == "cuda"
    busy = threading.Lock()                         # held while a request is served

    def try_gpu():
        """On the CPU only because the GPU had no room: when a card has it, load the main model there (a clip arriving meanwhile is read on the CPU,
        it never waits for this) and swap once no clip is in flight."""
        nonlocal device, index
        if device == "cuda" or not gpu_wanted:
            return
        idx = pick_gpu()
        if idx is None:
            return
        try:
            m = load("cuda", idx, MODEL)
        except Exception:                           # still no room (the card filled between the look and the load): stay, ask again later
            return
        with busy:
            models.clear()
            where.clear()
            models[MODEL] = m
            where[MODEL] = "cuda"
            device, index = "cuda", idx
        say_device(device, index)

    done = threading.Event()                        # set when stdin ends (and by a test that runs main() in-process)

    def gpu_watch():
        while not done.wait(GPU_RETRY_S):
            try:
                try_gpu()
            except Exception:
                pass

    get(MODEL)
    if gpu_wanted and GPU_RETRY_S > 0:              # the card may be full now (or fill later): an idle worker looks in the background
        threading.Thread(target=gpu_watch, daemon=True, name="stt-gpu-watch").start()
    if device == "cuda" and before is not None:
        try:      # the loaded model, plus 300 MB for the working memory a clip takes on top
            VRAM_FILE.write_text(json.dumps({"mb": max(0.0, (gpu_used_mb(index) or before) - before) + 300,
                                             "model": MODEL, "at": time.time()}), encoding="utf-8")
        except OSError:
            pass
    say_device(device, index)
    out({"ready": True, "load": round(time.time() - t, 1), "model": MODEL, "device": device,
         "gpu": index if device == "cuda" else None})
    def need(lng):
        return {"en": [MODEL], "hr": [hr_model()], "auto": [MODEL_MULTI, hr_auto_model(), MODEL]}[lng]

    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if not isinstance(req, dict):
            continue
        rid = req.get("id")
        with busy:                                  # the GPU move waits for a clip in flight and never starts in the middle of one
            try:
                t = time.time()
                lang = lang_of(req)
                if req.get("preload"):                  # load the models this language needs now, so the first clip does not wait
                    names = need(lang)
                    for n_ in names:
                        get(n_)
                    out({"id": rid, "preloaded": names, "secs": round(time.time() - t, 2), "device": device})
                    continue
                t_dec = time.perf_counter()
                audio = decode(req["path"])
                decode_ms = round((time.perf_counter() - t_dec) * 1000.0, 1)
                if audio.size < 16000 * 0.3:            # under 0.3 s: nothing said
                    out({"id": rid, "text": "", "secs": 0.0, "audio": round(audio.size / 16000, 2),
                         "decode_ms": decode_ms, "transcribe_ms": 0.0})
                    continue
                # temperature 0 only: hotwords reach every 30 s window; initial_prompt only the first.
                # Auto reads piece by piece (read_as); text comes back tidied (loops, phantoms, recited hints, fixes, Hvala).
                asked, used = lang, need(lang)
                held = hold_gpu() if device == "cuda" else []
                t_tr = time.perf_counter()
                try:
                    text, lang, words, voice, tail, info = read_as(get, audio, lang, req)
                except Exception:
                    if device != "cuda" or all(where.get(n) == "cpu" for n in used):
                        raise
                    # the GPU went away mid-session (out of VRAM next to a training
                    # run, a driver reset): finish on the CPU and stay there
                    models.clear()
                    where.clear()
                    device = "cpu"
                    say_device(device, 0)
                    text, lang, words, voice, tail, info = read_as(get, audio, lang, req)
                finally:
                    release(held)
                transcribe_ms = round((time.perf_counter() - t_tr) * 1000.0, 1)
                if req.get("corpus", True):
                    if text:
                        keep(req["path"], text, round(info.duration, 2))
                    else:
                        keep_unheard(req["path"])
                res = {"id": rid, "text": text, "secs": round(time.time() - t, 2), "audio": round(info.duration, 2),
                       "words": round(words, 2), "device": device, "decode_ms": decode_ms, "transcribe_ms": transcribe_ms}
                if asked != "en":
                    res["lang"] = lang
                if voice is not None:
                    res["voice"] = round(voice, 2)
                if tail:
                    res["tail"] = True
                out(res)
            except Exception as e:                      # a bad clip is an answer, not a death
                out({"id": rid, "error": f"{type(e).__name__}: {e}"})
    done.set()
    try:
        device_file().unlink()
    except OSError:
        pass


if __name__ == "__main__":
    main()
