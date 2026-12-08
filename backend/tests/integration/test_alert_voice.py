"""Voice alerts: the super admin sets one Piper voice live for every restaurant; apps read it and get each line's audio.

The Piper service (tts container) is replaced by a fake that returns a small WAV-looking body, so these tests check the
platform flow (upload checks, go live, roll back, device voice, delete, audit, permissions) and what the apps see.
"""
import json
import urllib.error
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from tests.conftest import create_staff, random_client_ip
from app.core.config import settings
from app.core.security import get_password_hash
from app.core.tenant import get_shared_session_maker
from app.models import AlertVoice, GlobalUser, PlatformAuditLog, PlatformSetting
from app.services import alert_voice

CONFIG = {"audio": {"sample_rate": 22050}, "phoneme_id_map": {"a": [1]}, "language": {"code": "hi_IN"}, "num_speakers": 1}
MODEL = b"\x08" + b"\x00" * (200 * 1024)


class FakeTTS:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.down = False
        self.broken = False

    def __call__(self, path, payload, timeout):
        if self.down:
            raise urllib.error.URLError("connection refused")
        self.calls.append((path, payload))
        if path == "/forget":
            return b"{}"
        if self.broken:
            raise urllib.error.HTTPError("http://tts/synthesize", 500, "synthesis failed", None, None)
        return b"RIFF" + json.dumps(payload, ensure_ascii=False).encode()

    def spoken(self, text):
        return [p for path, p in self.calls if path == "/synthesize" and p["text"] == text]


@pytest_asyncio.fixture
async def tts(monkeypatch, tmp_path):
    fake = FakeTTS()
    monkeypatch.setattr(settings, "TTS_URL", "http://tts-test:5000")
    monkeypatch.setattr(settings, "VOICE_DIR", str(tmp_path))
    monkeypatch.setattr(alert_voice, "_post_tts", fake)
    await _reset()
    yield fake
    await _reset()


async def _reset():
    async with get_shared_session_maker()() as db:
        await db.execute(delete(PlatformSetting).where(PlatformSetting.key == alert_voice.SETTING_KEY))
        await db.execute(delete(AlertVoice))
        await db.commit()
    alert_voice.forget_live_cache()


async def _platform_login(client, role="super_admin"):
    email = f"voice_{role}_{uuid.uuid4().hex[:8]}@example.com"
    async with get_shared_session_maker()() as db:
        db.add(GlobalUser(email=email, full_name="Voice admin", password_hash=get_password_hash("platformpass"), platform_role=role))
        await db.commit()
    resp = await client.post("/api/v1/auth/login", headers=random_client_ip(), json={"email": email, "password": "platformpass"})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture
async def admin(client):
    return await _platform_login(client)


async def _upload(client, admin, name="Priya", model=MODEL, config=None):
    return await client.post("/api/v1/platform/voices", headers=admin, data={"name": name}, files={
        "model": ("hi_IN-voice.onnx", model, "application/octet-stream"),
        "config": ("hi_IN-voice.onnx.json", json.dumps(config or CONFIG).encode(), "application/json"),
    })


def _voice(body, name):
    return next(v for v in body["voices"] if v["name"] == name)


@pytest.mark.asyncio
async def test_voice_set_live_once_reaches_every_restaurant(client, admin, tts, tenant_a, tenant_b):
    # Before anything is set, every app keeps speaking with the device's own voice
    for tenant in (tenant_a, tenant_b):
        resp = await client.get("/api/v1/voice", headers=tenant["headers"])
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"engine": "device", "voice": None}

    resp = await _upload(client, admin, "Priya")
    assert resp.status_code == 200, resp.text
    priya = _voice(resp.json(), "Priya")
    assert priya["language"] == "hi_IN" and priya["live"] is False and priya["size_bytes"] == len(MODEL)
    assert tts.spoken(alert_voice.TEST_TEXT), "an uploaded voice is tried once before it is kept"
    assert (await client.get("/api/v1/voice", headers=tenant_a["headers"])).json()["engine"] == "device"  # uploaded ≠ live

    resp = await client.post("/api/v1/platform/voices/live", headers=admin, json={"voice_id": priya["id"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["live"]["voice_id"] == priya["id"]

    # Both restaurants (and the kitchen staff of one) now get the same voice, with no per-business step
    kitchen = await create_staff(client, tenant_a["headers"], "kitchen")
    for headers in (tenant_a["headers"], tenant_b["headers"], kitchen["headers"]):
        config = (await client.get("/api/v1/voice", headers=headers)).json()
        assert config["engine"] == "server"
        assert config["voice"]["id"] == priya["id"] and config["voice"]["version"] == priya["version"]

    line = "टेबल 5 का ऑर्डर तैयार है।"
    resp = await client.post("/api/v1/voice/speak", headers=kitchen["headers"], json={"text": line})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "audio/wav"
    assert resp.headers["x-voice-version"] == priya["version"]
    assert resp.content.startswith(b"RIFF")
    assert json.loads(resp.content[4:])["voice"] == priya["id"]
    # The same line again (another device, another restaurant) comes from the cache, not Piper
    resp = await client.post("/api/v1/voice/speak", headers=tenant_b["headers"], json={"text": line})
    assert resp.status_code == 200
    assert len(tts.spoken(line)) == 1


@pytest.mark.asyncio
async def test_change_again_and_roll_back(client, admin, tts, tenant_a):
    priya = _voice((await _upload(client, admin, "Priya")).json(), "Priya")
    rohan = _voice((await _upload(client, admin, "Rohan")).json(), "Rohan")
    await client.post("/api/v1/platform/voices/live", headers=admin, json={"voice_id": priya["id"]})
    body = (await client.post("/api/v1/platform/voices/live", headers=admin, json={"voice_id": rohan["id"]})).json()
    assert body["live"]["voice_id"] == rohan["id"]
    assert body["live"]["can_roll_back"] is True and body["live"]["previous_name"] == "Priya"
    assert (await client.get("/api/v1/voice", headers=tenant_a["headers"])).json()["voice"]["id"] == rohan["id"]

    resp = await client.post("/api/v1/platform/voices/rollback", headers=admin)
    assert resp.status_code == 200, resp.text
    assert resp.json()["live"]["voice_id"] == priya["id"]
    assert (await client.get("/api/v1/voice", headers=tenant_a["headers"])).json()["voice"]["id"] == priya["id"]
    # Rolling back again returns to the voice just left
    assert (await client.post("/api/v1/platform/voices/rollback", headers=admin)).json()["live"]["voice_id"] == rohan["id"]

    # Slower speed: a new version, so apps drop audio cached at the old speed
    resp = await client.put(f"/api/v1/platform/voices/{rohan['id']}", headers=admin, json={"speed": 0.85})
    assert resp.status_code == 200, resp.text
    updated = _voice(resp.json(), "Rohan")
    assert updated["speed"] == 0.85
    assert updated["version"] != rohan["version"]
    line = "नया ऑर्डर आया है। टेबल 2।"
    resp = await client.post("/api/v1/voice/speak", headers=tenant_a["headers"], json={"text": line})
    assert tts.spoken(line)[-1]["length_scale"] == round(1 / 0.85, 3)

    async with get_shared_session_maker()() as db:
        actions = (await db.execute(select(PlatformAuditLog.action).where(PlatformAuditLog.action.like("voice.%")))).scalars().all()
    assert {"voice.upload", "voice.live", "voice.rollback", "voice.update"} <= set(actions)


@pytest.mark.asyncio
async def test_device_voice_again_and_delete(client, admin, tts, tenant_a):
    priya = _voice((await _upload(client, admin, "Priya")).json(), "Priya")
    await client.post("/api/v1/platform/voices/live", headers=admin, json={"voice_id": priya["id"]})

    resp = await client.delete(f"/api/v1/platform/voices/{priya['id']}", headers=admin)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "VOICE_LIVE_DELETE"

    body = (await client.post("/api/v1/platform/voices/live", headers=admin, json={"voice_id": None})).json()
    assert body["live"]["voice_id"] is None
    assert (await client.get("/api/v1/voice", headers=tenant_a["headers"])).json() == {"engine": "device", "voice": None}
    resp = await client.post("/api/v1/voice/speak", headers=tenant_a["headers"], json={"text": "नया ऑर्डर आया है।"})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "VOICE_DEVICE"

    resp = await client.delete(f"/api/v1/platform/voices/{priya['id']}", headers=admin)
    assert resp.status_code == 200, resp.text
    assert resp.json()["voices"] == []
    assert not list(alert_voice.voice_dir().glob(f"{priya['id']}*"))
    # The voice rolled back to is gone: nothing to go back to
    assert resp.json()["live"]["can_roll_back"] is False
    resp = await client.post("/api/v1/platform/voices/rollback", headers=admin)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "VOICE_NO_ROLLBACK"


@pytest.mark.asyncio
async def test_bad_files_and_service_down_are_refused(client, admin, tts, tenant_a):
    resp = await _upload(client, admin, config={"hello": "world"})
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "VOICE_NOT_PIPER"
    resp = await _upload(client, admin, model=b"PK" + b"\x00" * (200 * 1024))
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "VOICE_NOT_PIPER"

    tts.broken = True
    resp = await _upload(client, admin)
    assert resp.status_code == 502 and resp.json()["error"]["code"] == "VOICE_BROKEN"
    tts.broken, tts.down = False, True
    resp = await _upload(client, admin)
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "VOICE_SERVICE_DOWN"
    assert not list(alert_voice.voice_dir().glob("*.onnx*")), "a voice that failed its test leaves no files"
    assert (await client.get("/api/v1/platform/voices", headers=admin)).json()["voices"] == []

    # Live voice but the service is down: the app gets 503 and speaks with the device voice instead
    tts.down = False
    priya = _voice((await _upload(client, admin)).json(), "Priya")
    await client.post("/api/v1/platform/voices/live", headers=admin, json={"voice_id": priya["id"]})
    tts.down = True
    resp = await client.post("/api/v1/voice/speak", headers=tenant_a["headers"], json={"text": "टेबल 9 का ऑर्डर तैयार है।"})
    assert resp.status_code == 503

    # No voice service on this server at all: apps are told to use the device voice
    tts.down = False
    settings.TTS_URL = ""
    assert (await client.get("/api/v1/voice", headers=tenant_a["headers"])).json()["engine"] == "device"


@pytest.mark.asyncio
async def test_only_super_admin_changes_the_voice(client, admin, tts, tenant_a):
    priya = _voice((await _upload(client, admin)).json(), "Priya")
    support = await _platform_login(client, "support")
    assert (await client.get("/api/v1/platform/voices", headers=support)).status_code == 200
    resp = await client.post(f"/api/v1/platform/voices/{priya['id']}/preview", headers=support, json={"text": "नमस्ते"})
    assert resp.status_code == 200 and resp.headers["content-type"] == "audio/wav"
    assert (await client.post("/api/v1/platform/voices/live", headers=support, json={"voice_id": priya["id"]})).status_code == 403
    assert (await client.delete(f"/api/v1/platform/voices/{priya['id']}", headers=support)).status_code == 403
    assert (await _upload(client, support)).status_code == 403

    # A business (even its owner) can't reach the console; a platform login isn't a business app
    assert (await client.get("/api/v1/platform/voices", headers=tenant_a["headers"])).status_code == 403
    assert (await client.post("/api/v1/platform/voices/live", headers=tenant_a["headers"], json={"voice_id": None})).status_code == 403
    assert (await client.get("/api/v1/voice", headers=admin)).status_code in (401, 403)
    assert (await client.get("/api/v1/voice")).status_code == 401
