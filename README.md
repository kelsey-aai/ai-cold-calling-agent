# How to create an AI cold-calling agent

A runnable outbound AI cold-calling agent. Pulls leads from a CSV, scrubs them through a compliance gate, places Twilio calls, runs each conversation through AssemblyAI Universal-3 Pro Streaming + GPT-4o + ElevenLabs, books meetings via function calls, and honors do-not-call requests immediately.

**Stack**

- **Telephony (outbound):** Twilio Voice + Media Streams
- **Streaming speech-to-text:** AssemblyAI Universal-3 Pro Streaming (`speech_model=u3-rt-pro`, `encoding=pcm_mulaw`, `sample_rate=8000`)
- **LLM + function calling:** OpenAI GPT-4o
- **Text-to-speech:** ElevenLabs (`ulaw_8000` — no resampling)
- **Compliance:** local suppression list, DNC stubs, TCPA calling-window enforcement
- **Server:** FastAPI + WebSockets

> **Important:** This is a starter. Before you dial real numbers, integrate a real DNC registry provider, consult legal counsel on TCPA / state consent / GDPR, and update `compliance.py`.

---

## Architecture

```
  leads.csv
     │
     ▼
  dialer.py
     │  compliance_gate()
     ▼
  Twilio outbound dial
     │  TwiML → open Media Stream
     ▼
  server.py  /media-stream
   ┌────┴────┐
   ▼         ▲
 Universal-3   ElevenLabs TTS
 Pro Streaming (ulaw_8000)
   │             ▲
   │ transcript  │ audio
   ▼             │
   GPT-4o + tools
   (book_meeting, mark_callback, mark_not_interested, honor_dnc)
     │
     ▼
  dispositions.csv + suppression.txt
```

---

## Prerequisites

- Python 3.11+
- [AssemblyAI API key](https://www.assemblyai.com/dashboard/signup)
- [OpenAI API key](https://platform.openai.com/api-keys)
- [ElevenLabs API key](https://elevenlabs.io/app/settings/api-keys)
- Twilio account + voice-capable phone number
- [ngrok](https://ngrok.com/download)

---

## Quick start

```bash
git clone https://github.com/kelsey-aai/ai-cold-calling-agent
cd ai-cold-calling-agent

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Fill in every key, plus TWILIO_FROM_NUMBER and PUBLIC_BASE_URL

# Terminal 1 — start the server
uvicorn server:app --host 0.0.0.0 --port 8000

# Terminal 2 — expose it
ngrok http 8000
# Copy the HTTPS URL into .env as PUBLIC_BASE_URL

# Terminal 3 — dry run (compliance gate only, no calls placed)
python dialer.py --dry-run

# When ready — dial the first lead only
python dialer.py --limit 1
```

Dispositions land in `dispositions.csv`. DNC requests land in `suppression.txt` and are honored on every subsequent run.

---

## File map

```
.
├── README.md              — this file
├── requirements.txt
├── .env.example           — copy to .env and fill in
├── .gitignore
├── server.py              — FastAPI + media stream bridge + LLM + disposition
├── dialer.py              — reads leads.csv, gates each, places Twilio calls
├── compliance.py          — DNC stubs, suppression list, TCPA calling window
├── leads.csv              — sample lead list (replace with yours)
├── suppression.txt        — auto-appended when honor_dnc fires
└── dispositions.csv       — auto-created; one row per call outcome
```

---

## How it works

### 1. Dialer runs the compliance gate

`dialer.py` reads `leads.csv`, and for each row calls `compliance_gate(phone)` from `compliance.py`. The gate checks:

1. E.164 format
2. Local suppression list (`suppression.txt`)
3. Federal DNC registry (stubbed — wire a real provider)
4. State DNC registries (stubbed)
5. TCPA calling window — 8am–9pm in the recipient's local time, inferred from area code

Every skip is written to `dispositions.csv` with the reason. Nothing dials if any check fails.

### 2. Twilio places the call

`twilio.calls.create()` dials the prospect, points TwiML at `/outbound-call`, enables recording, and turns on `machine_detection="Enable"` so voicemail can be detected and handled separately. The call has a hard `time_limit` (default 600s) to prevent runaway LLM loops.

### 3. Media stream bridges Twilio ↔ AssemblyAI

When the prospect answers, Twilio opens a Media Streams WebSocket to `/media-stream`. The server opens a second WebSocket to AssemblyAI Universal-3 Pro Streaming and runs two coroutines: one relays mulaw frames to AssemblyAI, the other consumes `Turn` events and drives the LLM.

Because outbound calls need the agent to speak first, the server fires an opener the moment the Twilio `start` event arrives — with explicit AI disclosure in the first sentence.

### 4. LLM handles the conversation with four tools

- `book_meeting(email, day_offset, time_slot)` — books and marks disposition `booked`
- `mark_callback(email, note)` — interested but deferred
- `mark_not_interested(reason)` — clean no
- `honor_dnc(phrase_used)` — appends phone to `suppression.txt`, sets `should_hangup=True`, marks disposition `dnc`

The `honor_dnc` tool is the critical one. The system prompt instructs the model that any "take me off the list" / "do not call" / "remove me" phrasing must trigger this tool immediately — no upselling, no follow-up.

### 5. Disposition + recording saved

When the call ends (hangup, DNC, or time limit), `server.py` appends a row to `dispositions.csv`:

```csv
timestamp,phone,disposition,note
1713638400,+15551234567,booked,sam@acme.example | day+2 | 2pm
1713638401,+15557654321,dnc,take me off your list please
1713638402,+15559876543,not_interested,using a different vendor
```

Twilio's recording URL is posted to `/recording-complete` — store it alongside the disposition for QA.

---

## Compliance notes (read before dialing)

The `compliance.py` included here is a starter, not a shippable solution. Before placing real calls:

- **DNC registry access** — integrate a provider (Contact Center Compliance, Gryphon, PossibleNOW, etc.). Federal registry alone isn't enough; several states maintain their own.
- **AI disclosure** — several US states (California, Florida, Texas among others) require AI disclosure in the opener. The default system prompt in this tutorial does this. Don't remove it.
- **Two-party consent states** — if you're recording and calling into CA, FL, PA, or other two-party consent states, the agent must get consent on the call. Add this to the opener.
- **B2B vs B2C** — TCPA restrictions are stricter for calls to mobiles and B2C. Confirm your legitimate business interest and document it.
- **GDPR** — calls into EU numbers require a lawful basis. This starter is US-focused.
- **Rate limiting and carrier flags** — a 1-second pace between calls is for demos. Production dialers rotate outbound numbers, use local-presence strategy, and respect carrier throttles to avoid being flagged as spam.

---

## Latency budget

Same as any phone-based voice agent — target ~800ms end-to-end per turn. The critical one for cold calling is **alphanumeric accuracy** on emails and confirmation codes. Universal-3 Pro Streaming delivers 21% fewer alphanumeric errors than the previous streaming generation, which matters when `book_meeting` needs a clean email address the first time.

You can push accuracy further mid-call with keyterms prompting. When the agent enters the "get the email" stage, send:

```python
await aai_ws.send(json.dumps({
    "type": "UpdateConfiguration",
    "keyterms_prompt": ["email", "at", "dot com", "dot io"],
}))
```

---

## Testing without dialing real prospects

Change `leads.csv` to list your own phone number. Run `python dialer.py --limit 1`. Your phone rings — you are the prospect. Try:

1. **Normal flow** — engage, give a fake email, book a meeting
2. **DNC flow** — say "take me off your list" and confirm the call ends immediately
3. **Callback flow** — "send me some info and I'll think about it"
4. **Voicemail flow** — let it ring through to voicemail and watch `/amd-result` fire

Read the transcripts in the server logs. Any LLM failure you'd never catch in a demo shows up here.

---

## Related

- Companion blog: [How to create an AI cold-calling agent](https://www.assemblyai.com/blog/how-to-create-an-ai-cold-calling-agent)
- Inbound tutorial: [How to create a phone-based voice agent](../12-phone-voice-agent-assemblyai/)
- [Universal-3 Pro Streaming docs](https://www.assemblyai.com/docs/streaming-stt/universal-3-pro/overview)
- [Voice agents solutions](https://www.assemblyai.com/solutions/voice-agents)
- [Streaming Speech-to-Text product](https://www.assemblyai.com/products/streaming-speech-to-text)
