# What BrightBlind does with a wearer's data

This note is for wearers, the people around them, and whoever runs a BrightBlind server. It describes the
coordinator in `backend/`. The separate Recall service in `recall/` keeps its own SQLite database at `RECALL_DB`.

## What leaves the server

| Data | Sent to | Why |
| :--- | :--- | :--- |
| Band audio, as it streams | Deepgram (Flux speech recognition) | Turn speech into text. Requests set Deepgram's `mip_opt_out`, which opts out of its Model Improvement Program. |
| Spoken answers, as text | Deepgram Aura, or ElevenLabs when `VOICE_TTS_PROVIDER=elevenlabs` | Turn the answer into speech for the glasses. |
| A selected camera frame, the request and relevant memories | Google Gemini API | Read labels, find an item or the exit, compare an item with what was asked for. |
| Heard lines, in batches | Google Gemini API | Distill them into short memories. |
| Start and destination addresses | Google Maps Routes API | Find the bus line, stop and departure estimate. |

Each provider's own terms decide how long it keeps what it receives. Review them before serving real wearers.

## What stays on the server

All of it lives under `BACKEND_DATA_DIR` (the `/data` volume in Docker).

| Data | Kept for | Control |
| :--- | :--- | :--- |
| Heard lines and distilled memories (`backend.sqlite`) | Until erased | `/api/memory/reset`, or `/api/data/erase` |
| Dashboard events (`backend.sqlite`) | The most recent 300-350 | `/api/data/erase` |
| Session logs with full transcripts (`sessions/*.jsonl`) | Forever by default | `SESSION_LOG_DAYS`, `/api/data/erase` |
| Spoken answers as MP3 (`audio/`) | The newest 500 by default | `AUDIO_CLIPS_KEEP` (`0` keeps none), `/api/data/erase` |

Raw band audio is never stored. The most recent selected camera frame is held in memory only, and is gone after a
restart or an erase.

Everything the band hears is remembered, including speech without the wake word. That is how BrightBlind can
answer "what did they ask me to bring?". It also means the band records people near the wearer. Tell them, and
follow the recording-consent law where you use it.

## Erasing everything

The dashboard's **Erase all stored data** button calls:

```bash
curl -X POST "$BACKEND_URL/api/data/erase" -H "Authorization: Bearer $DASHBOARD_TOKEN" \
  -H 'Content-Type: application/json' -d '{"confirm":"erase"}'
```

It stops camera work and speech. Then it deletes heard lines, memories, dashboard events, every session log, every
saved answer, the last frame and the saved route, and returns how many of each it deleted. A new session log
records only that an erase happened. It does not reach data already sent to the providers above, or Recall's
own database.

## Recommended settings for a server with real wearers

```bash
SESSION_LOG_DAYS=30
AUDIO_CLIPS_KEEP=0
LOG_FORMAT=json
```

The process log (`LOG_LEVEL`, `LOG_FORMAT`) receives provider failures and settings. It never receives transcripts
or what the camera saw.
