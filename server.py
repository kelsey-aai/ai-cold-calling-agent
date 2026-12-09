"""
AI cold-calling agent — media stream handler + outbound webhooks.

  dialer.py ──► Twilio outbound call
                      │
               (Media Streams WebSocket)
                      │
                      ▼
               this server (/media-stream)
                ┌─────┴─────┐
                ▼           ▲
     AssemblyAI-STT-3.7   AssemblyAI-TTS-1.1
     Realtime-Agent       (pcm_mulaw, 8 kHz)
                │           ▲
                │ transcript│ audio
                ▼           │
         GPT-4o + tools
        (qualify, book_meeting, mark_not_interested, honor_dnc)
                │
                ▼
         Disposition written to dispositions.csv

Run:
  uvicorn server:app --host 0.0.0.0 --port 8000

Expose:
  ngrok http 8000

Then dial:
  python dialer.py --limit 1
"""

import asyncio
import base64
import csv
import json
import os
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode

import assemblyai as aai
import websockets
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from openai import AsyncOpenAI

from compliance import add_to_suppression

load_dotenv()

app = FastAPI(title="AI cold-calling agent — AssemblyAI-STT-3.7-Realtime-Agent + AssemblyAI-TTS-1.1")

ASSEMBLYAI_API_KEY = os.environ["ASSEMBLYAI_API_KEY"]
openai = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"])

# Twilio plays 8 kHz mu-law, so ask AssemblyAI-TTS-1.1 for exactly that:
# every chunk goes straight back into the call with no conversion.
TTS_CONFIG = aai.TTSConfig(
    voice_id="aai-kyla",  # the default English voice; see assemblyai.com/docs/tts/voices
    language="english",
    encoding="pcm_mulaw",
    sample_rate=8000,
)

DISPOSITIONS_FILE = Path(__file__).parent / "dispositions.csv"

# ── Sales prompt ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT_TMPL = """
You are an AI voice assistant calling on behalf of Acme Co.
You are making an outbound cold call to {name} at a B2B company.

Rules, in order of priority:

1. DISCLOSURE. In your very first sentence, clearly state that you are an AI
   assistant calling on behalf of Acme Co.
2. DO NOT CALL. If the prospect says anything resembling "take me off the list",
   "do not call", "remove me", or "stop calling", immediately call the
   honor_dnc tool, thank them, and end the call. No upselling, no follow-up
   questions.
3. BREVITY. Keep every reply under 2 sentences. You are on a phone call, not
   writing an email. No markdown, no bullet points.
4. QUALIFY. If the prospect engages, ask at most two qualifying questions:
   are they exploring Voice AI for their customer support, and roughly how
   many calls do they handle per month?
5. BOOK. If they are qualified and interested, call book_meeting with a
   proposed time. If they want to think about it, offer to send a calendar
   link and call mark_callback.
6. NOT INTERESTED. If they are clearly not interested (but haven't asked to be
   removed from the list), politely end with mark_not_interested.

If you aren't sure what they said, ask a clarifying question rather than
guessing.
""".strip()

# ── Tools ────────────────────────────────────────────────────────────────────

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "book_meeting",
            "description": "Book a demo meeting with the prospect.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email": {"type": "string", "description": "Prospect's email address"},
                    "day_offset": {
                        "type": "integer",
                        "description": "Days from today. 1=tomorrow, 2=day after, etc.",
                    },
                    "time_slot": {
                        "type": "string",
                        "description": "Time in 12-hour format, e.g. '2pm'.",
                    },
                },
                "required": ["email", "day_offset", "time_slot"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mark_callback",
            "description": "Prospect is interested but wants to think about it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email": {"type": "string"},
                    "note": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mark_not_interested",
            "description": "Prospect is not interested but has not asked to be removed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "honor_dnc",
            "description": "Add the prospect to the internal suppression list immediately. MUST be called the instant the prospect asks to be removed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "phrase_used": {
                        "type": "string",
                        "description": "Exact phrase the prospect used that triggered DNC.",
                    },
                },
                "required": ["phrase_used"],
            },
        },
    },
]


class CallState:
    """Per-call mutable state passed into tool handlers."""

    def __init__(self, phone: str, name: str):
        self.phone = phone
        self.name = name
        self.final_disposition: Optional[str] = None
        self.disposition_note: str = ""
        self.should_hangup: bool = False


def build_tool_dispatch(state: CallState):
    def book_meeting(email: str, day_offset: int, time_slot: str) -> dict:
        state.final_disposition = "booked"
        state.disposition_note = f"{email} | day+{day_offset} | {time_slot}"
        return {"booked": True, "confirmation_sent": True}

    def mark_callback(email: str = "", note: str = "") -> dict:
        state.final_disposition = "callback"
        state.disposition_note = f"{email} | {note}"
        return {"ok": True}

    def mark_not_interested(reason: str = "") -> dict:
        state.final_disposition = "not_interested"
        state.disposition_note = reason
        return {"ok": True}

    def honor_dnc(phrase_used: str) -> dict:
        add_to_suppression(state.phone)
        state.final_disposition = "dnc"
        state.disposition_note = phrase_used
        state.should_hangup = True
        return {"suppressed": True}

    return {
        "book_meeting": book_meeting,
        "mark_callback": mark_callback,
        "mark_not_interested": mark_not_interested,
        "honor_dnc": honor_dnc,
    }


# ── AssemblyAI endpoint ──────────────────────────────────────────────────────

# Twilio streams 8 kHz mu-law and AssemblyAI-STT-3.7-Realtime-Agent accepts it
# natively. Turn detection is left on its adaptive defaults, which hold the turn
# open while a prospect reads out an email or phone number; setting
# min_turn_silence / max_turn_silence would replace that behavior with fixed
# timers. keyterms_prompt is ONE query param holding a JSON-encoded list.
AAI_PARAMS = {
    "speech_model": "assemblyai-stt-3-7-realtime-agent",
    "encoding": "pcm_mulaw",
    "sample_rate": 8000,
    "keyterms_prompt": json.dumps(["Acme Co", "Voice AI", "demo"]),
}
AAI_WS_URL = f"wss://streaming.assemblyai.com/v3/ws?{urlencode(AAI_PARAMS)}"


# ── TwiML for outbound call ──────────────────────────────────────────────────

@app.post("/outbound-call")
async def outbound_call(request: Request):
    params = dict(request.query_params)
    phone = params.get("phone", "")
    name = params.get("name", "there")
    host = request.headers.get("host", "localhost:8000")

    # <Pause length="1"/> gives us a beat before the stream opens.
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Pause length="1"/>
  <Connect>
    <Stream url="wss://{host}/media-stream?phone={phone}&amp;name={name}" />
  </Connect>
</Response>"""
    return Response(content=twiml, media_type="application/xml")


# ── Media Streams bridge ─────────────────────────────────────────────────────

@app.websocket("/media-stream")
async def media_stream(ws: WebSocket):
    await ws.accept()

    qp = ws.query_params
    state = CallState(phone=qp.get("phone", ""), name=qp.get("name", "there"))
    tool_dispatch = build_tool_dispatch(state)

    stream_sid: Optional[str] = None
    conversation: list[dict] = [
        {
            "role": "system",
            "content": SYSTEM_PROMPT_TMPL.format(name=state.name),
        }
    ]
    speaking_lock = asyncio.Lock()
    opener_task: Optional[asyncio.Task] = None

    # One TTS session per call: opened when the call starts, reused for every reply
    async with aai.AsyncTTSSession(
        TTS_CONFIG, api_key=ASSEMBLYAI_API_KEY
    ) as tts, websockets.connect(
        AAI_WS_URL,
        additional_headers={"Authorization": ASSEMBLYAI_API_KEY},
    ) as aai_ws:

        async def pump_twilio_to_aai():
            nonlocal stream_sid, opener_task
            try:
                async for raw in ws.iter_text():
                    msg = json.loads(raw)
                    event = msg.get("event")

                    if event == "start":
                        stream_sid = msg["start"]["streamSid"]
                        print(f"[outbound] stream started phone={state.phone}")
                        # Outbound: the agent speaks first, with AI disclosure
                        opener_task = asyncio.create_task(
                            _send_opener(ws, tts, aai_ws, speaking_lock, stream_sid, state, conversation)
                        )

                    elif event == "media":
                        audio = base64.b64decode(msg["media"]["payload"])
                        await aai_ws.send(audio)

                    elif event == "stop":
                        try:
                            await aai_ws.send(json.dumps({"type": "Terminate"}))
                        except Exception:
                            pass
                        break
            except WebSocketDisconnect:
                pass

        async def pump_aai_to_brain():
            try:
                async for raw in aai_ws:
                    evt = json.loads(raw)
                    evt_type = evt.get("type") or evt.get("message_type")

                    if evt_type == "Turn" and evt.get("end_of_turn"):
                        transcript = (evt.get("transcript") or "").strip()
                        if not transcript:
                            continue
                        print(f"[prospect] {transcript}")
                        conversation.append({"role": "user", "content": transcript})

                        reply = await run_agent_turn(
                            conversation, tool_dispatch
                        )
                        if reply and stream_sid:
                            print(f"[agent]    {reply}")
                            # Tell AssemblyAI what the agent just said, so the
                            # prospect's next turn is transcribed in context
                            await send_agent_context(aai_ws, reply)
                            if opener_task:
                                await opener_task  # one reply at a time on the session
                            async with speaking_lock:
                                await speak(ws, tts, stream_sid, reply)

                        if state.should_hangup:
                            print(f"[call] hanging up — disposition={state.final_disposition}")
                            await asyncio.sleep(2)  # let final audio play out
                            try:
                                await ws.close()
                            except Exception:
                                pass
                            break

            except websockets.ConnectionClosed:
                pass
            except Exception as e:
                print(f"[aai] error: {e}")

        async def keep_tts_alive():
            """The TTS session closes after 2 idle minutes; ping it while the prospect talks."""
            while True:
                await asyncio.sleep(60)
                await tts.keep_alive()

        keepalive = asyncio.create_task(keep_tts_alive())
        try:
            await asyncio.gather(pump_twilio_to_aai(), pump_aai_to_brain())
        finally:
            keepalive.cancel()

    _write_disposition(state)


async def _send_opener(
    ws: WebSocket,
    tts: aai.AsyncTTSSession,
    aai_ws,
    speaking_lock: asyncio.Lock,
    stream_sid: str,
    state: CallState,
    conversation: list[dict],
):
    """Speak the opener as soon as Twilio's media stream starts."""
    opener = (
        f"Hi {state.name}, this is an AI assistant calling from Acme Co. "
        "Do you have 30 seconds?"
    )
    print(f"[agent]    {opener}")
    conversation.append({"role": "assistant", "content": opener})
    await send_agent_context(aai_ws, opener)
    async with speaking_lock:
        await speak(ws, tts, stream_sid, opener)


async def send_agent_context(aai_ws, text: str):
    """Push the agent's last line mid-stream so the prospect's answer is
    transcribed in context (e.g. primed for an email address)."""
    await aai_ws.send(json.dumps({
        "type": "UpdateConfiguration",
        "agent_context": text,
    }))


# ── LLM + tool loop ──────────────────────────────────────────────────────────

async def run_agent_turn(
    conversation: list[dict],
    tool_dispatch: dict,
    max_tool_hops: int = 3,
) -> str:
    for _ in range(max_tool_hops):
        resp = await openai.chat.completions.create(
            model="gpt-4o",
            messages=conversation,
            tools=TOOL_SCHEMAS,
            tool_choice="auto",
            max_tokens=120,
            temperature=0.4,
        )
        msg = resp.choices[0].message

        if msg.tool_calls:
            conversation.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in msg.tool_calls
                    ],
                }
            )
            for tc in msg.tool_calls:
                name = tc.function.name
                args = json.loads(tc.function.arguments or "{}")
                fn = tool_dispatch.get(name)
                result = fn(**args) if fn else {"error": f"unknown tool: {name}"}
                print(f"[tool]     {name}({args}) -> {result}")
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(result),
                    }
                )
            continue

        reply = (msg.content or "").strip()
        conversation.append({"role": "assistant", "content": reply})
        return reply

    return "Thanks for your time — I'll follow up by email."


# ── TTS ──────────────────────────────────────────────────────────────────────

async def speak(ws: WebSocket, tts: aai.AsyncTTSSession, stream_sid: str, text: str):
    """Speak one reply on the call's AssemblyAI-TTS-1.1 session and stream it into the call."""
    async for chunk in tts.speak(text):  # raw 8 kHz mu-law chunks
        await ws.send_text(
            json.dumps(
                {
                    "event": "media",
                    "streamSid": stream_sid,
                    "media": {"payload": base64.b64encode(chunk).decode()},
                }
            )
        )


# ── Post-call webhooks ───────────────────────────────────────────────────────

@app.post("/call-status")
async def call_status(request: Request):
    form = await request.form()
    phone = request.query_params.get("phone", "")
    status = form.get("CallStatus", "")
    duration = form.get("CallDuration", "")
    print(f"[status] phone={phone} status={status} duration={duration}")
    return Response(status_code=204)


@app.post("/amd-result")
async def amd_result(request: Request):
    """Answering Machine Detection result. Hang up on voicemail by default."""
    form = await request.form()
    phone = request.query_params.get("phone", "")
    answered_by = form.get("AnsweredBy", "")
    print(f"[amd]    phone={phone} answered_by={answered_by}")
    # If you want to leave a voicemail, trigger a pre-recorded TwiML here.
    return Response(status_code=204)


@app.post("/recording-complete")
async def recording_complete(request: Request):
    form = await request.form()
    print(f"[rec]    url={form.get('RecordingUrl')} sid={form.get('CallSid')}")
    return Response(status_code=204)


# ── Disposition writer ───────────────────────────────────────────────────────

def _write_disposition(state: CallState):
    disposition = state.final_disposition or "abandoned"
    new_file = not DISPOSITIONS_FILE.exists()
    with DISPOSITIONS_FILE.open("a", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["timestamp", "phone", "disposition", "note"])
        w.writerow([int(time.time()), state.phone, disposition, state.disposition_note])
    print(f"[disp]   phone={state.phone} disposition={disposition} note={state.disposition_note}")


@app.get("/")
async def root():
    return {"ok": True, "service": "ai-cold-calling-agent"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8000)),
        log_level="info",
    )
