"""Voice alerts for the business apps: which voice speaks the Hindi kitchen / floor alerts, and the audio of a line.

The super admin sets the voice once for every restaurant (app/api/platform_voice.py). Apps read ``GET /voice`` on start and
every few minutes; while a voice is live they send each line to ``POST /voice/speak`` and play the audio, and fall back to
the device's own voice whenever that fails (offline, service down, no voice live). See app/services/alert_voice.py.
"""
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from app.core.rate_limit import rate_limit
from app.core.security import TokenData, get_current_user
from app.services import alert_voice

router = APIRouter(prefix="/voice", tags=["Voice alerts"])


@router.get("")
async def voice_config(response: Response, user: TokenData = Depends(get_current_user)):
    """``{"engine": "server" | "device", "voice": {id, name, version, language} | null}``"""
    response.headers["Cache-Control"] = "no-store"
    return await alert_voice.public_config()


class SpeakIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=alert_voice.MAX_TEXT)


@router.post("/speak")
async def speak(data: SpeakIn, request: Request, user: TokenData = Depends(get_current_user)):
    # Per signed-in person: a busy kitchen screen says a few lines a minute; the app caches repeats itself
    await rate_limit(request, requests=120, window=60, key=f"voice_speak:{user.user_id}")
    audio, version = await alert_voice.speak(data.text)
    return Response(content=audio, media_type="audio/wav", headers={"X-Voice-Version": version, "Cache-Control": "private, max-age=86400"})
