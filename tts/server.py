"""Tallyko voice service: turns the Hindi alert lines into speech with Piper (free, open source, runs on CPU).

Internal only (no published port): the API calls it, the apps never do. Voices are Piper ONNX models that the super admin
uploads in the console (Voice alerts); the API saves them to the shared `alert_voices` volume as `<uuid>.onnx` +
`<uuid>.onnx.json`, mounted here read-only at VOICE_DIR.

    GET  /health                       -> {"ok": true}
    POST /synthesize  {"voice": "<uuid>", "text": "…", "length_scale": 1.0, "speaker_id": null}
                                       -> audio/wav (16-bit mono)

Python standard library HTTP server + piper-tts; no web framework needed for two routes.
"""
import io
import json
import logging
import os
import re
import threading
import wave
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from piper import PiperVoice

try:  # piper-tts >= 1.3
    from piper import SynthesisConfig
except ImportError:  # pragma: no cover - older piper-tts
    SynthesisConfig = None

VOICE_DIR = Path(os.environ.get("VOICE_DIR", "/voices"))
MAX_LOADED = int(os.environ.get("TTS_MAX_LOADED_VOICES", "2"))
MAX_TEXT = 600
MAX_BODY = 8 * 1024
VOICE_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [Voice] %(message)s")
logger = logging.getLogger("tallyko.tts")

_voices: "OrderedDict[str, tuple[PiperVoice, threading.Lock]]" = OrderedDict()
_voices_lock = threading.Lock()


class BadRequest(Exception):
    pass


def _load(voice_id: str) -> tuple[PiperVoice, threading.Lock]:
    """A loaded voice (kept for the next line: loading takes a second or two), least recently used ones dropped."""
    if not VOICE_ID.match(voice_id):
        raise BadRequest("unknown voice")
    model = VOICE_DIR / f"{voice_id}.onnx"
    config = VOICE_DIR / f"{voice_id}.onnx.json"
    with _voices_lock:
        if voice_id in _voices:
            _voices.move_to_end(voice_id)
            return _voices[voice_id]
    if not model.is_file() or not config.is_file():
        raise FileNotFoundError(voice_id)
    voice = PiperVoice.load(str(model), config_path=str(config))
    entry = (voice, threading.Lock())
    with _voices_lock:
        _voices[voice_id] = entry
        while len(_voices) > MAX_LOADED:
            _voices.popitem(last=False)
    logger.info("loaded voice %s", voice_id)
    return entry


def synthesize(voice_id: str, text: str, length_scale: float | None, speaker_id: int | None) -> bytes:
    voice, lock = _load(voice_id)
    buf = io.BytesIO()
    with lock, wave.open(buf, "wb") as wav:  # one line at a time per voice (onnxruntime session)
        if SynthesisConfig is not None:
            voice.synthesize_wav(text, wav, syn_config=SynthesisConfig(length_scale=length_scale, speaker_id=speaker_id))
        else:  # pragma: no cover
            voice.synthesize(text, wav, length_scale=length_scale, speaker_id=speaker_id)
    return buf.getvalue()


def forget(voice_id: str) -> None:
    with _voices_lock:
        _voices.pop(voice_id, None)


class Handler(BaseHTTPRequestHandler):
    server_version = "tallyko-tts"

    def log_message(self, fmt, *args):  # quiet: one line per request is noise at kitchen volumes
        pass

    def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        self._send(status, json.dumps(data).encode())

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"ok": True, "loaded": len(_voices)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path not in ("/synthesize", "/forget"):
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                raise BadRequest("bad body")
            data = json.loads(self.rfile.read(length))
            voice_id = str(data.get("voice") or "")
            if self.path == "/forget":
                forget(voice_id)
                return self._json(200, {"ok": True})
            text = str(data.get("text") or "").strip()
            if not text or len(text) > MAX_TEXT:
                raise BadRequest("text must be 1-600 characters")
            length_scale = data.get("length_scale")
            length_scale = float(length_scale) if length_scale is not None else None
            if length_scale is not None and not 0.4 <= length_scale <= 2.5:
                raise BadRequest("length_scale out of range")
            speaker_id = data.get("speaker_id")
            speaker_id = int(speaker_id) if speaker_id is not None else None
            audio = synthesize(voice_id, text, length_scale, speaker_id)
            return self._send(200, audio, "audio/wav")
        except BadRequest as e:
            return self._json(400, {"error": str(e)})
        except (ValueError, TypeError) as e:
            return self._json(400, {"error": f"bad request: {e}"})
        except FileNotFoundError:
            return self._json(404, {"error": "voice not found"})
        except Exception as e:  # a broken model must not take the service down
            logger.exception("synthesis failed")
            return self._json(500, {"error": f"synthesis failed: {type(e).__name__}"})


def main() -> None:
    port = int(os.environ.get("PORT", "5000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    logger.info("listening on :%s, voices in %s", port, VOICE_DIR)
    server.serve_forever()


if __name__ == "__main__":
    main()
