"""The voice of the spoken kitchen / floor alerts, set once by the super admin for every restaurant.

What the alerts say and when they fire stays in the app (frontend lib/voiceLines.ts, lib/voice.ts). This module only decides
*which voice* says them:

- The super admin uploads Piper voices (free, open-source TTS; ONNX model + its .onnx.json config) in the console. They are
  saved on the `alert_voices` volume as `<id>.onnx` / `<id>.onnx.json` and tried once on the voice service before they are kept.
- One voice is *live* (platform setting ``alert_voice``: ``{voice_id, previous_voice_id, changed_at, changed_by}``), or none:
  then every device speaks with its own built-in voice, as before. Going live remembers the previous choice for Roll back.
- Apps read ``GET /voice`` (on start and every few minutes) and send each line to ``POST /voice/speak``; the API asks the tts
  container (Piper) for the audio and keeps it in a disk cache per voice version, so a busy kitchen's repeated lines cost
  nothing. Any failure makes the device fall back to its own voice.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import shutil
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.tenant import get_shared_session_maker
from app.models import AlertVoice, PlatformSetting

logger = logging.getLogger("tallyko")

SETTING_KEY = "alert_voice"
MAX_MODEL_BYTES = 150 * 1024 * 1024  # Piper "high" models are ~110 MB, "medium" ~60 MB
MIN_MODEL_BYTES = 100 * 1024
MAX_CONFIG_BYTES = 2 * 1024 * 1024
MAX_VOICES = 20
MAX_TEXT = 300
SPEED_MIN, SPEED_MAX = 0.5, 2.0
CACHE_FILES_PER_VERSION = 1500
TEST_TEXT = "नमस्ते। टेबल 5 का ऑर्डर तैयार है।"
LIVE_CACHE_SECONDS = 20  # other API workers see a change within this long; apps poll every few minutes anyway
READ_CHUNK = 1024 * 1024

_live_cache: tuple[float, dict | None] | None = None


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def voice_dir() -> Path:
    return Path(settings.VOICE_DIR)


def tts_configured() -> bool:
    return bool(settings.TTS_URL.strip())


def _files(voice_id) -> tuple[Path, Path]:
    base = voice_dir() / str(voice_id)
    return base.with_suffix(".onnx"), Path(f"{base}.onnx.json")


def version_of(voice: AlertVoice) -> str:
    """Same voice file + speed + speaker = same audio, so this is what apps and the audio cache key on. It changes when
    the speed or speaker is edited (apps drop audio of the old one) and never when the voice just goes live again."""
    speed = int(round((voice.speed or 1.0) * 100))
    speaker = "" if voice.speaker_id is None else f"-s{voice.speaker_id}"
    return f"{voice.id.hex[:12]}-{speed}{speaker}"


def serialize(voice: AlertVoice, live_id: str | None = None) -> dict:
    return {
        "id": str(voice.id), "name": voice.name, "language": voice.language, "sample_rate": voice.sample_rate,
        "num_speakers": voice.num_speakers, "speaker_id": voice.speaker_id, "speed": voice.speed, "size_bytes": voice.size_bytes,
        "uploaded_by": voice.uploaded_by, "created_at": _iso(voice.created_at), "last_live_at": _iso(voice.last_live_at),
        "version": version_of(voice), "live": live_id == str(voice.id),
    }


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


# --- state ----------------------------------------------------------------------------------------------------------

async def get_state(db: AsyncSession) -> dict:
    row = await db.get(PlatformSetting, SETTING_KEY)
    return dict(row.value) if row and isinstance(row.value, dict) else {}


async def _save_state(db: AsyncSession, state: dict) -> None:
    row = await db.get(PlatformSetting, SETTING_KEY)
    if row is None:
        db.add(PlatformSetting(key=SETTING_KEY, value=state))
    else:
        row.value = state
    forget_live_cache()


def forget_live_cache() -> None:
    global _live_cache
    _live_cache = None


async def live_voice(fresh: bool = False) -> dict | None:
    """The live voice (serialized) or None when devices use their own voice. Cached briefly: every app line asks."""
    global _live_cache
    if not fresh and _live_cache and time.monotonic() - _live_cache[0] < LIVE_CACHE_SECONDS:
        return _live_cache[1]
    async with get_shared_session_maker()() as db:
        state = await get_state(db)
        voice = None
        if state.get("voice_id"):
            voice = await db.get(AlertVoice, uuid.UUID(state["voice_id"]))
        data = serialize(voice, str(voice.id)) if voice else None
    _live_cache = (time.monotonic(), data)
    return data


async def public_config() -> dict:
    """What every business app reads (``GET /voice``)."""
    live = await live_voice()
    if not live or not tts_configured():
        return {"engine": "device", "voice": None}
    return {"engine": "server", "voice": {"id": live["id"], "name": live["name"], "version": live["version"], "language": live["language"]}}


# --- the voice service (tts container) -----------------------------------------------------------------------------

def _post_tts(path: str, payload: dict, timeout: float) -> bytes:
    url = settings.TTS_URL.rstrip("/") + path
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - internal service URL from settings
        return resp.read()


async def call_tts(voice: dict, text: str, timeout: float = 20) -> bytes:
    """Audio (WAV) for one line. Raises 503 VOICE_SERVICE_DOWN / 502 VOICE_BROKEN."""
    if not tts_configured():
        raise _error(503, "VOICE_SERVICE_DOWN", "The voice service is not set up on this server (TTS_URL).")
    payload = {"voice": voice["id"], "text": text, "length_scale": round(1 / max(SPEED_MIN, min(SPEED_MAX, voice.get("speed") or 1.0)), 3),
               "speaker_id": voice.get("speaker_id")}
    try:
        audio = await asyncio.to_thread(_post_tts, "/synthesize", payload, timeout)
    except urllib.error.HTTPError as e:
        logger.warning(f"[Voice] tts answered {e.code} for voice {voice['id']}")
        raise _error(502, "VOICE_BROKEN", "This voice could not speak the line. Try another voice file.")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        logger.warning(f"[Voice] tts unreachable: {e}")
        raise _error(503, "VOICE_SERVICE_DOWN", "The voice service is not running. Start the tts container and try again.")
    if not audio.startswith(b"RIFF"):
        raise _error(502, "VOICE_BROKEN", "This voice could not speak the line. Try another voice file.")
    return audio


async def tts_status() -> dict:
    if not tts_configured():
        return {"configured": False, "reachable": False}

    def ping() -> bool:
        with urllib.request.urlopen(settings.TTS_URL.rstrip("/") + "/health", timeout=2) as resp:  # noqa: S310
            return resp.status == 200

    try:
        return {"configured": True, "reachable": await asyncio.to_thread(ping)}
    except Exception:
        return {"configured": True, "reachable": False}


def _cache_path(version: str, text: str) -> Path:
    return voice_dir() / "cache" / version / f"{hashlib.sha256(text.encode()).hexdigest()}.wav"


def _cache_read(version: str, text: str) -> bytes | None:
    try:
        return _cache_path(version, text).read_bytes()
    except OSError:
        return None


def _cache_write(version: str, text: str, audio: bytes) -> None:
    path = _cache_path(version, text)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(audio)
        os.replace(tmp, path)
        if random.random() < 0.02:  # now and then keep the folder small: drop the oldest lines
            files = sorted(path.parent.glob("*.wav"), key=lambda p: p.stat().st_mtime)
            for old in files[: max(0, len(files) - CACHE_FILES_PER_VERSION)]:
                old.unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"[Voice] audio cache not written: {e}")


def _drop_caches(keep: str | None = None) -> None:
    root = voice_dir() / "cache"
    try:
        for folder in root.iterdir():
            if folder.is_dir() and folder.name != keep:
                shutil.rmtree(folder, ignore_errors=True)
    except OSError:
        pass


async def speak(text: str) -> tuple[bytes, str]:
    """Audio of a line in the live voice, and that voice's version. 409 VOICE_DEVICE when no voice is live."""
    live = await live_voice()
    if not live or not tts_configured():
        raise _error(409, "VOICE_DEVICE", "No voice is set live; this device speaks with its own voice.")
    line = " ".join(text.split())[:MAX_TEXT]
    cached = await asyncio.to_thread(_cache_read, live["version"], line)
    if cached:
        return cached, live["version"]
    audio = await call_tts(live, line)
    await asyncio.to_thread(_cache_write, live["version"], line, audio)
    return audio, live["version"]


# --- super admin: upload, edit, go live, roll back, delete -----------------------------------------------------------

def _read_config(raw: bytes) -> dict:
    try:
        config = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        config = None
    audio = config.get("audio") if isinstance(config, dict) else None
    if not isinstance(audio, dict) or not isinstance(audio.get("sample_rate"), int) or not isinstance(config.get("phoneme_id_map"), dict):
        raise _error(422, "VOICE_NOT_PIPER", "The config file is not a Piper voice config (.onnx.json).")
    language = config.get("language") if isinstance(config.get("language"), dict) else {}
    num_speakers = config.get("num_speakers") if isinstance(config.get("num_speakers"), int) else 1
    return {
        "language": str(language.get("code") or (config.get("espeak") or {}).get("voice") or "")[:20] or None,
        "sample_rate": audio["sample_rate"],
        "num_speakers": max(1, num_speakers),
    }


async def _save_model(upload: UploadFile, target: Path) -> int:
    """Stream the model to disk without holding 100 MB in memory; refuse anything too big or not ONNX."""
    part = target.with_name(target.name + ".part")
    size = 0
    first = b""
    try:
        with part.open("wb") as out:
            while chunk := await upload.read(READ_CHUNK):
                if not first:
                    first = chunk[:1]
                size += len(chunk)
                if size > MAX_MODEL_BYTES:
                    raise _error(413, "VOICE_TOO_BIG", f"The voice model is over {MAX_MODEL_BYTES // (1024 * 1024)} MB.")
                out.write(chunk)
        # An ONNX file is a protobuf ModelProto: it starts with field 1 (ir_version), byte 0x08
        if size < MIN_MODEL_BYTES or first != b"\x08":
            raise _error(422, "VOICE_NOT_PIPER", "The model file is not a Piper voice model (.onnx).")
        os.replace(part, target)
        return size
    finally:
        part.unlink(missing_ok=True)


def _remove_files(voice_id) -> None:
    for path in _files(voice_id):
        path.unlink(missing_ok=True)


async def add_voice(db: AsyncSession, *, name: str, model: UploadFile, config: UploadFile, uploaded_by: str | None) -> AlertVoice:
    if not (model.filename or "").lower().endswith(".onnx"):
        raise _error(422, "VOICE_NOT_PIPER", "Pick the voice model file ending in .onnx.")
    if not (config.filename or "").lower().endswith(".json"):
        raise _error(422, "VOICE_NOT_PIPER", "Pick the voice config file ending in .onnx.json.")
    count = len((await db.execute(select(AlertVoice.id))).all())
    if count >= MAX_VOICES:
        raise _error(409, "VOICE_LIMIT", f"Up to {MAX_VOICES} voices can be kept. Delete one you no longer use first.")
    raw = await config.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise _error(422, "VOICE_NOT_PIPER", "The config file is not a Piper voice config (.onnx.json).")
    meta = _read_config(raw)

    voice = AlertVoice(id=uuid.uuid4(), name=name.strip()[:80], uploaded_by=uploaded_by, speed=1.0, **meta)
    model_path, config_path = _files(voice.id)
    model_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        voice.size_bytes = await _save_model(model, model_path)
        config_path.write_bytes(raw)
        # Try it once before keeping it: a voice that can't speak must never go live
        await call_tts({"id": str(voice.id), "speed": 1.0, "speaker_id": None}, TEST_TEXT, timeout=60)
    except BaseException:
        _remove_files(voice.id)
        raise
    db.add(voice)
    logger.info(f"[Voice] uploaded {voice.name} ({voice.id}, {voice.size_bytes} bytes) by {uploaded_by}")
    return voice


async def get_voice(db: AsyncSession, voice_id: uuid.UUID) -> AlertVoice:
    voice = await db.get(AlertVoice, voice_id)
    if voice is None:
        raise HTTPException(status_code=404, detail="Voice not found")
    return voice


def update_voice(voice: AlertVoice, *, name: str | None, speed: float | None, speaker_id: int | None, clear_speaker: bool) -> None:
    if name is not None and name.strip():
        voice.name = name.strip()[:80]
    if speed is not None:
        voice.speed = round(speed, 2)
    if clear_speaker:
        voice.speaker_id = None
    elif speaker_id is not None:
        if speaker_id >= (voice.num_speakers or 1):
            raise HTTPException(status_code=422, detail=f"This voice has {voice.num_speakers} speaker(s): use 0–{voice.num_speakers - 1}.")
        voice.speaker_id = speaker_id
    forget_live_cache()


async def set_live(db: AsyncSession, voice_id: uuid.UUID | None, changed_by: str | None) -> dict:
    """Make a voice live for every restaurant (None = devices use their own voice). Remembers the previous one."""
    state = await get_state(db)
    current = state.get("voice_id")
    target = str(voice_id) if voice_id else None
    if target:
        voice = await get_voice(db, voice_id)
        voice.last_live_at = datetime.utcnow()
    if target == current and "changed_at" in state:
        return state
    new_state = {"voice_id": target, "previous_voice_id": current, "changed_at": datetime.utcnow().isoformat() + "Z", "changed_by": changed_by}
    await _save_state(db, new_state)
    await asyncio.to_thread(_drop_caches, None)  # old voice's audio is never used again
    logger.info(f"[Voice] live voice {current} -> {target} by {changed_by}")
    return new_state


async def rollback(db: AsyncSession, changed_by: str | None) -> dict:
    state = await get_state(db)
    if "previous_voice_id" not in state or state.get("previous_voice_id") == state.get("voice_id"):
        raise _error(409, "VOICE_NO_ROLLBACK", "There is no earlier voice to go back to.")
    previous = state.get("previous_voice_id")
    if previous and await db.get(AlertVoice, uuid.UUID(previous)) is None:
        raise _error(409, "VOICE_NO_ROLLBACK", "The earlier voice was deleted; pick another voice instead.")
    return await set_live(db, uuid.UUID(previous) if previous else None, changed_by)


async def delete_voice(db: AsyncSession, voice: AlertVoice) -> None:
    state = await get_state(db)
    if state.get("voice_id") == str(voice.id):
        raise _error(409, "VOICE_LIVE_DELETE", "This voice is live. Make another voice live (or the device voice) first.")
    await db.delete(voice)
    _remove_files(voice.id)
    if tts_configured():
        try:
            await asyncio.to_thread(_post_tts, "/forget", {"voice": str(voice.id)}, 3)
        except Exception:
            pass  # the service drops unused voices by itself
    logger.info(f"[Voice] deleted {voice.name} ({voice.id})")
