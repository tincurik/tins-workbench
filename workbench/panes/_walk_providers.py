"""Speech-to-speech providers for Walk Mode (panes/walk.py): one interface, so Gemini Live, OpenAI Realtime or a later
one plug in without touching the phone page or the Workbench tools. What a session spends (audio minutes in and out, the EUR
cost) is counted from the "usage" events and logged by walk.py to fleetlog (service "walk").

    p = PROVIDERS["gemini"](emit)          emit(kind, **kw) is called from the provider's own thread
    p.connect(instructions, tools)         returns at once; "state" events say connecting / live / reconnecting / closed
    p.send_audio(pcm16k)                   the owner's mic: 16 kHz mono s16le, any chunk size
    p.send_text(text)                      a typed line, as if he had said it
    p.send_tool_result(call_id, name, result, scheduling)   scheduling: None (answer now) | "SILENT" | "WHEN_IDLE" | "INTERRUPT"
    p.inject_proactive_update(text)        a Workbench event the model should tell him about (the caller sends it when idle)
    p.close()

Events: audio {pcm: 24 kHz mono s16le bytes} · heard {text, final} · said {text, final} · interrupted · turn_end ·
tool_call {id, name, args} · tool_cancel {ids} · state {state, model} · error {error, fatal} · usage {...}.

Tools come in one neutral shape, {name, description, parameters (JSON schema), blocking}; each adapter converts them.
The key never leaves this machine: the phone talks to the server, the server talks to the provider (keys: key_for()).

Gemini Live (verified 24-11 against ListModels and ai.google.dev/gemini-api/docs/live-api): gemini-3.8-live, 16 kHz PCM in,
24 kHz out, NON_BLOCKING function calls with SILENT / WHEN_IDLE / INTERRUPT scheduling, server VAD with barge-in (the
`interrupted` flag), a connection lives about 10 minutes and the session continues on a new one with the resumption
handle (valid 2 h), so a 30-minute walk is three or four connections under one conversation.
"""
import array
import asyncio
import base64
import contextlib
import json
import os
import pwd
import re
import threading
import time
from pathlib import Path

_INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]+")


def _clean_transcript(text):
    """Strip zero-width / BOM chars Gemini Live sometimes emits on ambient noise (e.g. '\\u200b' on 02-12 20:34)."""
    return _INVISIBLE_RE.sub("", str(text or "")).strip()

REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)      # not Path.home(): a scratch server runs with a fake HOME
KEY_FILES = {"gemini": REAL_HOME / "fun" / ".workbench" / "gemini.key",       # free AI Studio key, <agent-email> (13-11)
             "openai": REAL_HOME / "fun" / ".workbench" / "openai.key"}
# The env names tried in order, each in the process environment and then in .workbench/service.env (the server's
# EnvironmentFile, read here too so a key added there works on the next walk without a restart). "Use a
# dedicated GEMINI_LIVE_API_KEY ... falling back to GEMINI_API_KEY only if unset", so his paid credit key for Gemini voice
# stays apart from any free-tier key on the machine. The key file is the last resort.
KEY_ENV = {"gemini": ("GEMINI_LIVE_API_KEY", "GEMINI_API_KEY"), "openai": ("OPENAI_API_KEY",)}
PAID_ENV = {"GEMINI_LIVE_API_KEY"}        # a key that bills (his AI Pro/Ultra credit); the rest are free tier
SERVICE_ENV = REAL_HOME / "fun" / ".workbench" / "service.env"


def _service_env():
    out = {}
    try:
        for line in Path(os.environ.get("WB_WALK_SERVICE_ENV") or SERVICE_ENV).read_text(encoding="utf-8").splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and not k.startswith("#"):
                out[k.removeprefix("export ").strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return out

GEMINI_URL = ("wss://generativelanguage.googleapis.com/ws/"
              "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
OPENAI_URL = "wss://api.openai.com/v1/realtime"
AUDIO_STALE_S = 3.0        # mic audio queued while a connection is re-made is dropped once older than this
CONNECT_TRIES = 4          # failures in a row without ever going live, then the walk says why and stops


def key_source(name):
    """(key, where it came from: an env name or "file"), never logged; ("", "") when there is none."""
    senv = None
    for env in KEY_ENV.get(name, ()):
        k = os.environ.get(env, "").strip()
        if not k:
            senv = _service_env() if senv is None else senv
            k = senv.get(env, "").strip()
        if k:
            return k, env
    path = Path(os.environ.get("WB_WALK_%s_KEY_FILE" % name.upper()) or KEY_FILES.get(name, "/nonexistent"))
    try:
        k = path.read_text(encoding="utf-8").strip()
    except OSError:
        k = ""
    return (k, "file") if k else ("", "")


def key_for(name):
    return key_source(name)[0]


def is_free(name):
    """Whether the key a walk would use now is a free-tier one (the walk then costs €0; the paid rate is shown beside it)."""
    k, src = key_source(name)
    return name == "gemini" and bool(k) and src not in PAID_ENV


def upsample_16_to_24(pcm):
    """16 kHz s16le -> 24 kHz by linear interpolation (2 in, 3 out); OpenAI Realtime takes 24 kHz only."""
    a = array.array("h")
    a.frombytes(pcm[:len(pcm) // 2 * 2])
    out = array.array("h")
    n = len(a)
    for i in range(0, n - 1, 2):
        x0, x1 = a[i], a[i + 1]
        x2 = a[i + 2] if i + 2 < n else x1
        out.append(x0)
        out.append((2 * x1 + x0) // 3)
        out.append((x1 + 2 * x2) // 3)
    if n % 2:
        out.append(a[-1])
    return out.tobytes()


class Provider:
    """The interface. A subclass fills _url, _headers, _hello, _on_message and the send_* methods."""
    name = "base"
    label = "Provider"
    default_model = ""

    def __init__(self, emit, model=None, voice=None, url=None):
        self.emit = emit
        self.model = model or os.environ.get("WB_WALK_%s_MODEL" % self.name.upper()) or self.default_model
        self.voice = voice
        self.url = url or os.environ.get("WB_WALK_%s_URL" % self.name.upper()) or ""
        self.loop = self.q = self.thread = self.ws = self._stop = None
        self.closed = False
        self.live = threading.Event()
        self.instructions, self.tools = "", []
        self.reconnects = 0

    @classmethod
    def available(cls):
        """(ok, why): ok when a key is configured (or a test URL points at a mock)."""
        if os.environ.get("WB_WALK_%s_URL" % cls.name.upper()):
            return True, "test server"
        return (True, "") if key_for(cls.name) else (False, "no %s key on the server" % cls.label)

    # ── the interface ──
    def connect(self, instructions, tools):
        self.instructions, self.tools = instructions, list(tools)
        self.thread = threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True, name="walk-" + self.name)
        self.thread.start()

    def send_audio(self, pcm16k):
        raise NotImplementedError

    def send_text(self, text):
        raise NotImplementedError

    def send_tool_result(self, call_id, name, result, scheduling=None):
        raise NotImplementedError

    def inject_proactive_update(self, text):
        raise NotImplementedError

    def close(self):
        self.closed = True
        if self.loop:
            def shut():
                if self._stop is not None:
                    self._stop.set()
                if self.ws is not None:
                    asyncio.ensure_future(self.ws.close()).add_done_callback(lambda f: not f.cancelled() and f.exception())
                if self.q is not None:
                    self.q.put_nowait(None)
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(shut)

    # ── the loop ──
    def _put(self, msg, audio=False):
        if self.loop is None or self.q is None or self.closed:
            return
        def enqueue():
            while self.q.qsize() >= 200:
                with contextlib.suppress(asyncio.QueueEmpty):
                    self.q.get_nowait()
            self.q.put_nowait((time.monotonic(), audio, msg))
        with contextlib.suppress(RuntimeError):
            self.loop.call_soon_threadsafe(enqueue)

    async def _main(self):
        from websockets.asyncio.client import connect
        self.loop, self.q, self._stop = asyncio.get_running_loop(), asyncio.Queue(), asyncio.Event()
        fails, delay = 0, 0.5
        while not self.closed:
            went_live = False
            try:
                self.emit("state", state="connecting" if not self.reconnects else "reconnecting", model=self.model)
                async with connect(self._url(), additional_headers=self._headers(), max_size=None,
                                   ping_interval=20, ping_timeout=20, open_timeout=10) as ws:
                    self.ws = ws
                    if self.closed:             # close() ran while this connection was being made: it had no socket to close
                        break
                    await self._hello(ws)
                    went_live, fails, delay = True, 0, 0.5
                    self.live.set()
                    self.emit("state", state="live", model=self.model)
                    sender = asyncio.create_task(self._sender(ws))
                    try:
                        async for raw in ws:
                            try:
                                msg = json.loads(raw)
                            except (ValueError, TypeError):
                                continue
                            if isinstance(msg, dict) and self._on_message(msg) == "reconnect":
                                break
                    finally:
                        sender.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await sender
            except Exception as e:          # noqa: BLE001 - a drop, a refusal, a timeout: all end in a reconnect or a stop
                if self.closed:
                    break
                fails += 0 if went_live else 1
                fatal = fails >= CONNECT_TRIES
                self.emit("error", error="%s: %s" % (type(e).__name__, str(e)[:240]), fatal=fatal)
                if fatal:
                    break
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), delay)
                delay = min(delay * 2, 8.0)
            finally:
                self.ws = None
                self.live.clear()
            if not self.closed:
                self.reconnects += 1
        self.emit("state", state="closed", model=self.model)

    async def _sender(self, ws):
        while True:
            item = await self.q.get()
            if item is None:
                return
            t, audio, msg = item
            if audio and time.monotonic() - t > AUDIO_STALE_S:
                continue
            await ws.send(json.dumps(msg))

    def _url(self):
        raise NotImplementedError

    def _headers(self):
        return {}

    async def _hello(self, ws):
        raise NotImplementedError

    def _on_message(self, m):
        raise NotImplementedError


# ── Gemini Live ─────────────────────────────────────────────────────────────

def gemini_schema(s):
    """A JSON schema in the Live API's dialect: upper-case types, no empty or free-form objects."""
    if not isinstance(s, dict):
        return s
    t = str(s.get("type") or "string").upper()
    o = {"type": t}
    for k in ("description", "enum"):
        if s.get(k):
            o[k] = s[k]
    if t == "ARRAY":
        o["items"] = gemini_schema(s.get("items") or {"type": "string"})
    if t == "OBJECT":
        props = {k: gemini_schema(v) for k, v in (s.get("properties") or {}).items()}
        if props:
            o["properties"] = props
            req = [r for r in (s.get("required") or []) if r in props]
            if req:
                o["required"] = req
    return o


class GeminiLive(Provider):
    name, label, default_model = "gemini", "Gemini Live", "gemini-3.8-live"
    SILENCE_MS = int(os.environ.get("WB_WALK_GEMINI_SILENCE_MS", "600"))   # end of the owner's turn (docs range 500-800 ms; was 650)
    PREFIX_PADDING_MS = 160    # speech duration before start-of-speech / barge-in commits (cuts noise false interrupts)
    END_SENSITIVITY = "END_SENSITIVITY_HIGH"   # commit end-of-speech promptly once SILENCE_MS elapses (saves ~150-250 ms vs LOW)

    def __init__(self, emit, model=None, voice=None, url=None):
        super().__init__(emit, model, voice or os.environ.get("WB_WALK_GEMINI_VOICE", "Charon"), url)
        self.handle = None
        self.heard, self.said = "", ""

    def _url(self):
        return self.url or GEMINI_URL

    def _headers(self):
        k = key_for("gemini")
        return {"x-goog-api-key": k} if k else {}

    def declarations(self):
        out = []
        for t in self.tools:
            d = {"name": t["name"], "description": t["description"],
                 "behavior": "BLOCKING" if t.get("blocking") else "NON_BLOCKING"}
            g = gemini_schema(t.get("parameters") or {})
            if g.get("properties"):
                d["parameters"] = g
            out.append(d)
        return out

    def setup(self):
        s = {"model": "models/" + self.model,
             "generationConfig": {"responseModalities": ["AUDIO"],
                                  "speechConfig": {"languageCode": "en-US", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice}}}},
             "systemInstruction": {"parts": [{"text": self.instructions}]},
             "tools": [{"functionDeclarations": self.declarations()}],
             "realtimeInputConfig": {"automaticActivityDetection": {
                 "startOfSpeechSensitivity": "START_SENSITIVITY_LOW", "endOfSpeechSensitivity": self.END_SENSITIVITY,
                 "prefixPaddingMs": self.PREFIX_PADDING_MS, "silenceDurationMs": self.SILENCE_MS}},
             "inputAudioTranscription": {"languageCodes": ["en-US"]},
             "outputAudioTranscription": {"languageCodes": ["en-US"]},
             "contextWindowCompression": {"slidingWindow": {}},          # past the 15-minute audio session limit
             "sessionResumption": {"handle": self.handle} if self.handle else {}}
        return {"setup": s}

    async def _hello(self, ws):
        await ws.send(json.dumps(self.setup()))
        first = json.loads(await asyncio.wait_for(ws.recv(), 15))
        if not isinstance(first, dict) or "setupComplete" not in first:
            raise RuntimeError("setup refused: %s" % str(first)[:300])

    def send_audio(self, pcm16k):
        self._put({"realtimeInput": {"audio": {"data": base64.b64encode(pcm16k).decode(),
                                               "mimeType": "audio/pcm;rate=16000"}}}, audio=True)

    def send_text(self, text):
        self._put({"realtimeInput": {"text": str(text)}})

    def send_tool_result(self, call_id, name, result, scheduling=None):
        raw = json.dumps(result if isinstance(result, dict) else {"result": result}, default=str)
        resp = json.loads(raw) if len(raw) <= 8000 else {"result": raw[:7900]}
        if scheduling:
            resp["scheduling"] = scheduling
        self._put({"toolResponse": {"functionResponses": [{"id": call_id, "name": name, "response": resp}]}})

    def inject_proactive_update(self, text):
        self._put({"clientContent": {"turns": [{"role": "user", "parts": [{"text": str(text)}]}], "turnComplete": True}})

    def _flush(self, cut=False):
        h = _clean_transcript(self.heard)
        s = _clean_transcript(self.said)
        if h:
            self.emit("heard", text=h, final=True)
        if s:
            self.emit("said", text=s, final=True, cut=cut)
        self.heard, self.said = "", ""

    def _on_message(self, m):
        up = m.get("sessionResumptionUpdate") or {}
        if up.get("newHandle") and up.get("resumable", True):
            self.handle = up["newHandle"]
        if "goAway" in m:                       # the connection ends soon: move to a new one now, the handle keeps the talk
            return "reconnect"
        sc = m.get("serverContent") if isinstance(m.get("serverContent"), dict) else {}
        if isinstance(in_t := sc.get("inputTranscription"), dict) and in_t.get("text"):
            if _clean_transcript(self.said):    # he speaks after the model: the model's words so far are one line
                self.emit("said", text=_clean_transcript(self.said), final=True)
                self.said = ""
            self.heard += str(in_t["text"])
            if (hc := _clean_transcript(self.heard)):
                self.emit("heard", text=hc, final=False)
        for p in (sc.get("modelTurn") or {}).get("parts") or []:
            d = p.get("inlineData") if isinstance(p, dict) else None
            if isinstance(d, dict) and str(d.get("mimeType", "")).startswith("audio") and isinstance(d.get("data"), str):
                if _clean_transcript(self.heard):
                    self.emit("heard", text=_clean_transcript(self.heard), final=True)
                    self.heard = ""
                with contextlib.suppress(ValueError):
                    self.emit("audio", pcm=base64.b64decode(d["data"]))
        if isinstance(out_t := sc.get("outputTranscription"), dict) and out_t.get("text"):
            self.said += str(out_t["text"])
            if (sc_txt := _clean_transcript(self.said)):
                self.emit("said", text=sc_txt, final=False)
        if sc.get("interrupted"):
            self.emit("interrupted")
            self._flush(cut=True)
        if sc.get("turnComplete"):
            self._flush()
            self.emit("turn_end")
        if isinstance(m.get("toolCall"), dict):
            for fc in m["toolCall"].get("functionCalls") or []:
                if isinstance(fc, dict):
                    self.emit("tool_call", id=fc.get("id"), name=fc.get("name"), args=fc.get("args") or {})
        if isinstance(m.get("toolCallCancellation"), dict):
            self.emit("tool_cancel", ids=m["toolCallCancellation"].get("ids") or [])
        if isinstance(m.get("usageMetadata"), dict):
            self.emit("usage", **{k: v for k, v in m["usageMetadata"].items() if isinstance(v, (int, float))})
        return None


# ── OpenAI Realtime ─────────────────────────────────────────────────────────

class OpenAIRealtime(Provider):
    """The GA Realtime API over a server-side WebSocket (the key stays on the server, so no browser WebRTC token is needed).
    Untested against the live service: no OPENAI_API_KEY on the server (24-11); the mock test drives its event mapping."""
    name, label, default_model = "openai", "OpenAI Realtime", "gpt-realtime"

    def __init__(self, emit, model=None, voice=None, url=None):
        super().__init__(emit, model, voice or os.environ.get("WB_WALK_OPENAI_VOICE", "marin"), url)
        self.said = ""

    def _url(self):
        return (self.url or OPENAI_URL) + "?model=" + self.model

    def _headers(self):
        k = key_for("openai")
        return {"Authorization": "Bearer " + k} if k else {}

    def session(self):
        return {"type": "session.update", "session": {
            "type": "realtime", "instructions": self.instructions, "output_modalities": ["audio"],
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": 24000},
                                "transcription": {"model": "gpt-4o-mini-transcribe", "language": "en"},
                                "turn_detection": {"type": "semantic_vad", "interrupt_response": True}},
                      "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": self.voice}},
            "tools": [{"type": "function", "name": t["name"], "description": t["description"],
                       "parameters": t.get("parameters") or {"type": "object", "properties": {}}} for t in self.tools]}}

    async def _hello(self, ws):
        await ws.send(json.dumps(self.session()))

    def send_audio(self, pcm16k):
        self._put({"type": "input_audio_buffer.append", "audio": base64.b64encode(upsample_16_to_24(pcm16k)).decode()}, audio=True)

    def send_text(self, text):
        self._put({"type": "conversation.item.create", "item": {"type": "message", "role": "user",
                                                               "content": [{"type": "input_text", "text": str(text)}]}})
        self._put({"type": "response.create"})

    def send_tool_result(self, call_id, name, result, scheduling=None):
        self._put({"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": call_id, "output": json.dumps(result, default=str)[:8000]}})
        if scheduling != "SILENT":               # OpenAI has no scheduling: a result is spoken unless asked to stay quiet
            self._put({"type": "response.create"})

    def inject_proactive_update(self, text):
        self.send_text(text)

    def _on_message(self, m):
        t = m.get("type", "")
        if t in ("response.output_audio.delta", "response.audio.delta"):
            with contextlib.suppress(ValueError, TypeError):
                self.emit("audio", pcm=base64.b64decode(m.get("delta") or ""))
        elif t == "input_audio_buffer.speech_started":
            self.emit("interrupted")
            if self.said.strip():
                self.emit("said", text=self.said.strip(), final=True, cut=True)
            self.said = ""
        elif t == "conversation.item.input_audio_transcription.delta":
            self.emit("heard", text=str(m.get("delta") or ""), final=False)
        elif t == "conversation.item.input_audio_transcription.completed":
            self.emit("heard", text=str(m.get("transcript") or "").strip(), final=True)
        elif t in ("response.output_audio_transcript.delta", "response.audio_transcript.delta"):
            self.said += str(m.get("delta") or "")
            self.emit("said", text=self.said.strip(), final=False)
        elif t == "response.function_call_arguments.done":
            try:
                args = json.loads(m.get("arguments") or "{}")
            except (ValueError, TypeError):
                args = {}
            self.emit("tool_call", id=m.get("call_id"), name=m.get("name"), args=args if isinstance(args, dict) else {})
        elif t == "response.done":
            if self.said.strip():
                self.emit("said", text=self.said.strip(), final=True)
            self.said = ""
            u = (m.get("response") or {}).get("usage") if isinstance(m.get("response"), dict) else {}
            if isinstance(u, dict) and u:
                self.emit("usage", **{k: v for k, v in u.items() if isinstance(v, (int, float))})
            self.emit("turn_end")
        elif t == "error":
            err = m.get("error")
            self.emit("error", error=str((err.get("message") if isinstance(err, dict) else err) or m)[:240], fatal=False)
        return None


PROVIDERS = {"gemini": GeminiLive, "openai": OpenAIRealtime}
