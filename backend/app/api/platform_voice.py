"""Super admin console → Voice alerts: upload Piper voices, preview them, make one live for every restaurant, roll back.

Reads (list, preview) are open to every platform login; changes need ``super_admin`` and are platform-audited
(``voice.upload``, ``voice.update``, ``voice.live``, ``voice.rollback``, ``voice.delete``). See app/services/alert_voice.py.
"""
import uuid

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.security import PlatformUser, get_platform_user, require_super_admin
from app.core.tenant import get_shared_session_maker
from app.models import AlertVoice
from app.services import alert_voice, audit

router = APIRouter(prefix="/platform/voices", tags=["Platform"])


async def _overview(db) -> dict:
    state = await alert_voice.get_state(db)
    live_id = state.get("voice_id")
    voices = (await db.execute(select(AlertVoice).order_by(AlertVoice.created_at.desc()))).scalars().all()
    names = {str(v.id): v.name for v in voices}
    previous = state.get("previous_voice_id")
    return {
        "live": {
            "voice_id": live_id, "changed_at": state.get("changed_at"), "changed_by": state.get("changed_by"),
            # Roll back goes to this: a voice id, or null = each device's own voice; absent = nothing to go back to
            "can_roll_back": "previous_voice_id" in state and previous != live_id and (previous is None or previous in names),
            "previous_voice_id": previous, "previous_name": names.get(previous) if previous else None,
        },
        "voices": [alert_voice.serialize(v, live_id) for v in voices],
        "tts": await alert_voice.tts_status(),
        "limits": {"max_model_mb": alert_voice.MAX_MODEL_BYTES // (1024 * 1024), "max_voices": alert_voice.MAX_VOICES},
    }


@router.get("")
async def list_voices(user: PlatformUser = Depends(get_platform_user)):
    async with get_shared_session_maker()() as db:
        return await _overview(db)


@router.post("")
async def upload_voice(name: str = Form(..., min_length=1, max_length=80), model: UploadFile = File(...), config: UploadFile = File(...),
                       user: PlatformUser = Depends(require_super_admin)):
    async with get_shared_session_maker()() as db:
        voice = await alert_voice.add_voice(db, name=name, model=model, config=config, uploaded_by=user.email)
        audit.record_platform(db, user, "voice.upload", details={"voice_id": str(voice.id), "name": voice.name, "size_bytes": voice.size_bytes,
                                                                 "language": voice.language})
        await db.commit()
        return await _overview(db)


class VoiceUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    speed: float | None = Field(None, ge=alert_voice.SPEED_MIN, le=alert_voice.SPEED_MAX)
    speaker_id: int | None = Field(None, ge=0, le=999)
    clear_speaker: bool = False


@router.put("/{voice_id}")
async def update_voice(voice_id: uuid.UUID, data: VoiceUpdate, user: PlatformUser = Depends(require_super_admin)):
    async with get_shared_session_maker()() as db:
        voice = await alert_voice.get_voice(db, voice_id)
        alert_voice.update_voice(voice, name=data.name, speed=data.speed, speaker_id=data.speaker_id, clear_speaker=data.clear_speaker)
        audit.record_platform(db, user, "voice.update", details={"voice_id": str(voice_id), **data.model_dump(exclude_none=True)})
        await db.commit()
        return await _overview(db)


class PreviewIn(BaseModel):
    text: str | None = Field(None, max_length=alert_voice.MAX_TEXT)


@router.post("/{voice_id}/preview")
async def preview_voice(voice_id: uuid.UUID, data: PreviewIn, user: PlatformUser = Depends(get_platform_user)):
    async with get_shared_session_maker()() as db:
        voice = alert_voice.serialize(await alert_voice.get_voice(db, voice_id))
    audio = await alert_voice.call_tts(voice, (data.text or "").strip() or alert_voice.TEST_TEXT)
    return Response(content=audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})


class LiveIn(BaseModel):
    voice_id: uuid.UUID | None = None  # null = every device speaks with its own built-in voice (as before)


@router.post("/live")
async def make_live(data: LiveIn, user: PlatformUser = Depends(require_super_admin)):
    async with get_shared_session_maker()() as db:
        before = (await alert_voice.get_state(db)).get("voice_id")
        state = await alert_voice.set_live(db, data.voice_id, user.email)
        if state.get("voice_id") != before:
            audit.record_platform(db, user, "voice.live", details={"voice_id": state.get("voice_id"), "previous_voice_id": before})
        await db.commit()
        alert_voice.forget_live_cache()
        return await _overview(db)


@router.post("/rollback")
async def roll_back(user: PlatformUser = Depends(require_super_admin)):
    async with get_shared_session_maker()() as db:
        before = (await alert_voice.get_state(db)).get("voice_id")
        state = await alert_voice.rollback(db, user.email)
        audit.record_platform(db, user, "voice.rollback", details={"voice_id": state.get("voice_id"), "previous_voice_id": before})
        await db.commit()
        alert_voice.forget_live_cache()
        return await _overview(db)


@router.delete("/{voice_id}")
async def delete_voice(voice_id: uuid.UUID, user: PlatformUser = Depends(require_super_admin)):
    async with get_shared_session_maker()() as db:
        voice = await alert_voice.get_voice(db, voice_id)
        name = voice.name
        await alert_voice.delete_voice(db, voice)
        audit.record_platform(db, user, "voice.delete", details={"voice_id": str(voice_id), "name": name})
        await db.commit()
        return await _overview(db)
