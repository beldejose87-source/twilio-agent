import os
import json
import base64
import asyncio
import inspect
import logging

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import Response
from openai import AsyncOpenAI

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("agente-voz")

# ---------------------------------------------------------------------------
# CONFIGURACIÓN Y CLAVES API
# ---------------------------------------------------------------------------
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")

if not DEEPSEEK_API_KEY:
    log.error("FALTA la variable de entorno DEEPSEEK_API_KEY")
if not DEEPGRAM_API_KEY:
    log.error("FALTA la variable de entorno DEEPGRAM_API_KEY")

deepseek_client = AsyncOpenAI(
    api_key=DEEPSEEK_API_KEY,
    base_url="https://api.deepseek.com",
    timeout=10.0,
)

app = FastAPI()

SYSTEM_PROMPT = """
Eres un asistente telefónico virtual amable, conciso y directo.
Responde siempre en español y de forma breve (máximo 2 oraciones por respuesta)
ya que estás hablando por teléfono en tiempo real.
No uses emojis, listas ni formato markdown: tu texto se convierte en voz.
"""

# μ-law 8 kHz = 8000 bytes/segundo => 160 bytes = 20 ms de audio
CHUNK_BYTES = 160
CHUNK_SECONDS = 0.02


@app.get("/")
def verificar_estado():
    """Endpoint de salud. Úsalo también para el ping anti-suspensión de Render."""
    return {
        "status": "Servidor de voz activo",
        "deepseek_key": bool(DEEPSEEK_API_KEY),
        "deepgram_key": bool(DEEPGRAM_API_KEY),
    }


@app.api_route("/incoming-call", methods=["GET", "POST"])
async def handle_incoming_call(request: Request):
    # En Render (y cualquier proxy) conviene respetar x-forwarded-host si existe
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    log.info("Llamada entrante. Host resuelto: %s", host)

    twiml_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say language="es-MX">Hola, te escucho. ¿En qué te puedo ayudar?</Say>
    <Connect>
        <Stream url="wss://{host}/media-stream" />
    </Connect>
</Response>"""

    return Response(content=twiml_response, media_type="application/xml")


async def connect_deepgram(url: str, headers: dict):
    """
    websockets >= 14 eliminó `extra_headers` y lo renombró a `additional_headers`.
    Esta función detecta cuál soporta la versión instalada.
    """
    params = inspect.signature(websockets.connect).parameters
    if "additional_headers" in params:
        return await websockets.connect(url, additional_headers=headers)
    return await websockets.connect(url, extra_headers=headers)


@app.websocket("/media-stream")
async def handle_media_stream(websocket: WebSocket):
    await websocket.accept()
    log.info("Twilio conectado vía WebSocket")

    state = {"stream_sid": None, "is_speaking": False, "task": None}

    conversation_history = [{"role": "system", "content": SYSTEM_PROMPT}]

    async def stop_twilio_audio():
        if state["stream_sid"] and state["is_speaking"]:
            await websocket.send_text(json.dumps({
                "event": "clear",
                "streamSid": state["stream_sid"],
            }))
            state["is_speaking"] = False
            log.info("Audio cortado por interrupción del usuario (barge-in)")

    async def text_to_speech_deepgram(text: str) -> bytes:
        url = (
            "https://api.deepgram.com/v1/speak"
            "?model=aura-2-luciano-es&encoding=mulaw&sample_rate=8000"
        )
        headers = {
            "Authorization": f"Token {DEEPGRAM_API_KEY}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient() as client:
            r = await client.post(url, headers=headers, json={"text": text}, timeout=10.0)
            if r.status_code == 200:
                return r.content
            log.error("Error en Deepgram TTS: %s - %s", r.status_code, r.text)
            return b""

    async def send_audio_chunked(raw_audio: bytes):
        """
        Envía el audio en frames de 20 ms con pacing.
        Esto permite que asyncio cancele el envío a mitad de camino
        cuando el usuario interrumpe (barge-in real).
        """
        state["is_speaking"] = True
        for i in range(0, len(raw_audio), CHUNK_BYTES):
            chunk = raw_audio[i:i + CHUNK_BYTES]
            await websocket.send_text(json.dumps({
                "event": "media",
                "streamSid": state["stream_sid"],
                "media": {"payload": base64.b64encode(chunk).decode("utf-8")},
            }))
            await asyncio.sleep(CHUNK_SECONDS * 0.9)
        state["is_speaking"] = False

    async def process_user_text(user_text: str):
        log.info("Usuario dijo: %s", user_text)
        conversation_history.append({"role": "user", "content": user_text})

        try:
            ai_response = await deepseek_client.chat.completions.create(
                model="deepseek-chat",
                messages=conversation_history,
                max_tokens=100,
            )
            raw_bot_reply = ai_response.choices[0].message.content

            bot_reply = raw_bot_reply
            try:
                data_json = json.loads(raw_bot_reply)
                if isinstance(data_json, dict) and "respuesta" in data_json:
                    bot_reply = data_json["respuesta"]
            except (json.JSONDecodeError, TypeError):
                pass

            conversation_history.append({"role": "assistant", "content": bot_reply})
            log.info("Voz a reproducir: %s", bot_reply)

            raw_audio = await text_to_speech_deepgram(bot_reply)
            if raw_audio:
                await send_audio_chunked(raw_audio)
                log.info("Audio enviado a Twilio (%d bytes)", len(raw_audio))

        except asyncio.CancelledError:
            state["is_speaking"] = False
            log.info("Tarea de respuesta cancelada por interrupción")
            raise
        except Exception as e:
            state["is_speaking"] = False
            log.exception("Error procesando respuesta: %s", e)

    # vad_events=true es OBLIGATORIO para recibir el evento SpeechStarted
    deepgram_url = (
        "wss://api.deepgram.com/v1/listen"
        "?model=nova-2&language=es&encoding=mulaw&sample_rate=8000"
        "&punctuate=true&interim_results=true&endpointing=300&vad_events=true"
    )
    headers = {"Authorization": f"Token {DEEPGRAM_API_KEY}"}

    dg_socket = None
    transcript_task = None

    try:
        dg_socket = await connect_deepgram(deepgram_url, headers)
        log.info("Conectado a Deepgram STT")

        async def receive_transcripts():
            try:
                async for msg in dg_socket:
                    res = json.loads(msg)
                    msg_type = res.get("type")

                    # Barge-in: el usuario empezó a hablar mientras el bot hablaba
                    if msg_type == "SpeechStarted":
                        if state["is_speaking"]:
                            if state["task"] and not state["task"].done():
                                state["task"].cancel()
                            await stop_twilio_audio()
                        continue

                    if res.get("is_final"):
                        alt = res.get("channel", {}).get("alternatives", [{}])[0]
                        transcript = alt.get("transcript", "")
                        if transcript.strip():
                            if state["task"] and not state["task"].done():
                                state["task"].cancel()
                            state["task"] = asyncio.create_task(
                                process_user_text(transcript)
                            )
            except Exception as e:
                # Sin este try/except la task moría en silencio y la llamada
                # se quedaba muda sin ninguna pista en los logs.
                log.exception("receive_transcripts murió: %s", e)

        transcript_task = asyncio.create_task(receive_transcripts())

        while True:
            message = await websocket.receive_text()
            data = json.loads(message)
            event = data.get("event")

            if event == "start":
                state["stream_sid"] = data["streamSid"]
                log.info("Stream iniciado. SID: %s", state["stream_sid"])
            elif event == "media":
                await dg_socket.send(base64.b64decode(data["media"]["payload"]))
            elif event == "stop":
                log.info("Llamada finalizada por el usuario")
                break

    except Exception as e:
        log.exception("Error en WebSocket: %s", e)
    finally:
        for t in (transcript_task, state["task"]):
            if t and not t.done():
                t.cancel()
        if dg_socket:
            await dg_socket.close()
        log.info("Recursos liberados")


if __name__ == "__main__":
    # Solo para desarrollo local. En Render el Start Command es:
    #   uvicorn agent3:app --host 0.0.0.0 --port $PORT
    port = int(os.getenv("PORT", "3000"))
    uvicorn.run("agent3:app", host="0.0.0.0", port=port)
