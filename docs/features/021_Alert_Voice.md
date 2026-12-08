# 021 · Alert voice for every restaurant (super admin)

The spoken Hindi alerts ("नया ऑर्डर आया है। टेबल 5।", "टेबल 5 का ऑर्डर तैयार है।" and the reminders until served, see
[005](./005_Kitchen_Display_System.md) and [017](./017_Running_Bills_And_Floor.md)) can be spoken in **one voice chosen by Tallyko
for every restaurant**. The super admin uploads a voice once and makes it live; every business picks it up by itself.
What the alerts say and when they fire does not change: only *which voice* says them.

## For the Business Owner

**What.** Super admin console → **Voice alerts**:

- **Add a voice:** upload a free [Piper](https://github.com/OHF-Voice/piper1-gpl) voice: the model file (`.onnx`) and its config
  (`.onnx.json`). Hindi voices (`hi_IN`, e.g. from `huggingface.co/rhasspy/piper-voices`, folder `hi/hi_IN`) sound best; check
  each voice's licence (its MODEL_CARD) first. The server tries the voice once on a test line before keeping it.
- **Listen:** type any line (Devanagari Hindi, like the real alerts) and hear it in that voice.
- **Speed:** 0.8× – 1.2× per voice (1× = the voice's own pace).
- **Make live:** every restaurant's kitchen and floor alerts use this voice. Apps pick it up when they open and within 10 minutes
  while open; nothing to do per business.
- **Change it again** any day: upload another, make it live.
- **Roll back:** returns to the previous choice (a voice, or the device voice). Rolling back twice returns to where you were.
- **Use device voice:** every device speaks with its own built-in voice again (how it worked before this feature).
- **Delete** a voice that is not live (its files leave the server).
- Support logins can see and listen, not change. Every change is in the platform **Audit** log.

**In the restaurant.** Nothing to set. Settings → Account → Voice alerts says which voice Tallyko set; the device voice picked
there is used only when the Tallyko voice can't be reached. "Test voice" plays the live voice.

**Edge cases.**

- Offline / server or voice service down / audio blocked: that line is said in the **device voice** instead (same words). After a
  failure the device skips the Tallyko voice for 1 minute, so lines never wait on a dead service. Lines heard recently are kept on
  the device and still play offline.
- Native Android / iOS apps: no audio playback yet, so they stay as before (no voice; CLAUDE.md known gap 12).
- A voice that can't speak (wrong or broken files) is refused at upload; the live voice can't be deleted.
- No voice service on the server (`TTS_URL` empty): the console says so and every device uses its own voice.

## For the Developer

**Pieces.**

| Piece | Where |
|---|---|
| Voice service (Piper TTS, CPU, internal only, no port) | `tts/` (`server.py`, `Dockerfile`), service `tts` in both compose files |
| Voice files | named volume `alert_voices`: backend `/data/voices` (read-write), tts `/voices` (read-only); `<id>.onnx` + `<id>.onnx.json`; audio cache `cache/<version>/<sha256>.wav` |
| Table | `alert_voices` (migration 0069, platform table, no RLS): name, language, sample_rate, num_speakers, speaker_id, speed, size_bytes, uploaded_by, last_live_at |
| Live choice | platform setting `alert_voice`: `{voice_id, previous_voice_id, changed_at, changed_by}` (`voice_id` null = device voice) |
| Service | `backend/app/services/alert_voice.py` |
| Business API | `backend/app/api/voice.py` |
| Console API | `backend/app/api/platform_voice.py` |
| App | `api/voice.ts`, `store/alertVoice.ts` (persisted, refreshed in `(app)/_layout.tsx`), `lib/voice.ts` (`createServerVoice`, `createWebPlayer`, `createSpeaker(..., server)`) |
| Console screen | `features/admin/AlertVoiceScreen.tsx` (+ `voiceFiles.ts`), route `/admin/voice` |

**Endpoints.**

- `GET /voice` (any signed-in business user) → `{"engine": "server" | "device", "voice": {id, name, version, language} | null}`.
  `server` only when a voice is live **and** `TTS_URL` is set.
- `POST /voice/speak {text ≤ 300}` → `audio/wav`, header `X-Voice-Version`. 409 `VOICE_DEVICE` (none live), 503
  `VOICE_SERVICE_DOWN`, 502 `VOICE_BROKEN`. Rate limit 120/min per login. Audio is cached on disk per voice version.
- `GET /platform/voices` → `{live: {voice_id, changed_at, changed_by, can_roll_back, previous_voice_id, previous_name}, voices: [...], tts: {configured, reachable}, limits}`.
- `POST /platform/voices` (multipart `name`, `model`, `config`; `super_admin`): checks the config is Piper's (`audio.sample_rate`,
  `phoneme_id_map`), the model looks like ONNX (first byte `0x08`) and ≤ 150 MB, saves, then speaks a test line on the tts
  service; any failure removes the files (`VOICE_NOT_PIPER` 422, `VOICE_TOO_BIG` 413, `VOICE_BROKEN` 502,
  `VOICE_SERVICE_DOWN` 503, `VOICE_LIMIT` 409 over 20 voices).
- `PUT /platform/voices/{id}` `{name?, speed 0.5–2?, speaker_id?, clear_speaker?}`.
- `POST /platform/voices/{id}/preview {text?}` → `audio/wav` (support may listen).
- `POST /platform/voices/live {voice_id | null}`, `POST /platform/voices/rollback` (409 `VOICE_NO_ROLLBACK`).
- `DELETE /platform/voices/{id}` (409 `VOICE_LIVE_DELETE` for the live voice).
- Audit actions: `voice.upload`, `voice.update`, `voice.live`, `voice.rollback`, `voice.delete`.

**Version.** `<id[:12]>-<speed×100>[-s<speaker>]`: the same file, speed and speaker give the same audio, so apps and the disk cache
key on it; editing speed or speaker makes a new version and apps stop using audio of the old one.

**Speed.** Piper `length_scale = 1 / speed`.

**Caching.** API workers cache the live voice for 20 s. The disk cache keeps up to 1,500 lines per version and is cleared
when the live voice changes. Apps keep the last 60 lines in memory per version.

**Upload size.** Caddy allows 160 MB only on `POST /api/v1/platform/voices` (60 MB elsewhere).

**Multi-tenant.** Platform-level: no tenant data, no RLS. Business tokens get 403 on `/platform/voices`; platform tokens can't
use `/voice` (business route).

**Logs.** `[Voice]` lines: uploads, live changes, deletes, tts unreachable / errors.

**Licences.** Piper (`piper-tts` 1.3, GPL-3.0) runs in its own container and is called over HTTP. Voice models carry their own
licences; the super admin picks ones that allow this use.

```mermaid
sequenceDiagram
    participant SA as Super admin console
    participant API as backend
    participant TTS as tts (Piper)
    participant App as Kitchen / floor app
    SA->>API: POST /platform/voices (model + config)
    API->>TTS: POST /synthesize (test line)
    TTS-->>API: WAV
    SA->>API: POST /platform/voices/live {voice_id}
    App->>API: GET /voice (start, every 10 min)
    API-->>App: engine=server, voice.version
    App->>API: POST /voice/speak {"टेबल 5 का ऑर्डर तैयार है।"}
    API->>TTS: POST /synthesize (if not cached)
    API-->>App: WAV
    App->>App: play; on any failure say it with the device voice
```
