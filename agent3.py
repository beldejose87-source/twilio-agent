import os
import json
import base64
import asyncio
import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse
import uvicorn
import websockets
from openai import AsyncOpenAI

# ---------------------------------------------------------------------------
# CONFIGURACIÓN Y CLAVES API
# ---------------------------------------------------------------------------
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")

deepseek_client = AsyncOpenAI(
    api_key=DEEPSEEK_API_KEY,
    base_url="https://api.deepseek.com"
)

app = FastAPI()

SYSTEM_PROMPT = """
Eres un asistente telefónico virtual amable, conciso y directo. 
Responde siempre en español y de forma breve (máximo 2 oraciones por respuesta) 
ya que estás hablando por teléfono en tiempo real.
"""

@app.get("/")
def verificar_estado():
    return {"status": "Servidor de voz activo"}

@app.post("/incoming-call")
async def handle_incoming_call(request: Request):
    host = request.headers.get("host")
    
    twiml_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say language="es-MX">Hola, te escucho. ¿En qué te puedo ayudar?</Say>
    <Connect>
        <Stream url="wss://{host}/media-stream" />
    </Connect>
</Response>"""

    return HTMLResponse(content=twiml_response, media_type="application/xml")

@app.websocket("/media-stream")
async def handle_media_stream(websocket: WebSocket):
    await websocket.accept()
    print(" Twilio conectado vía WebSocket")
    
    stream_sid = None
    current_task = None
    is_speaking = False

    # Historial de conversación en memoria por cada conexión/llamada
    conversation_history = [
        {"role": "system", "content": SYSTEM_PROMPT}
    ]

    async def stop_twilio_audio():
        nonlocal is_speaking
        if stream_sid and is_speaking:
            clear_message = {
                "event": "clear",
                "streamSid": stream_sid
            }
            await websocket.send_text(json.dumps(clear_message))
            is_speaking = False
            print(" Audio cortado por interrupción del usuario (Barge-in)")

    async def text_to_speech_deepgram(text: str) -> bytes:
        url = "https://api.deepgram.com/v1/speak?model=aura-2-luciano-es&encoding=mulaw&sample_rate=8000"
        headers = {
            "Authorization": f"Token {DEEPGRAM_API_KEY}",
            "Content-Type": "application/json"
        }
        payload = {"text": text}
        
        async with httpx.AsyncClient() as client:
            response = await client.post(url, headers=headers, json=payload, timeout=5.0)
            if response.status_code == 200:
                return response.content
            else:
                print(f"Error en Deepgram TTS: {response.status_code} - {response.text}")
                return b""

    async def process_user_text(user_text: str):
        nonlocal is_speaking, conversation_history
        print(f" Usuario dijo: {user_text}")

        # 1. Agregar el mensaje del usuario al historial acumulado
        conversation_history.append({"role": "user", "content": user_text})

        try:
            # 2. Enviar todo el historial a DeepSeek para mantener contexto
            ai_response = await deepseek_client.chat.completions.create(
                model="deepseek-chat",
                messages=conversation_history,
                max_tokens=100
            )
            raw_bot_reply = ai_response.choices[0].message.content
            
            # Limpieza si responde en formato JSON
            bot_reply = raw_bot_reply
            try:
                data_json = json.loads(raw_bot_reply)
                if isinstance(data_json, dict) and "respuesta" in data_json:
                    bot_reply = data_json["respuesta"]
            except json.JSONDecodeError:
                pass

            # 3. Guardar la respuesta de la IA en el historial
            conversation_history.append({"role": "assistant", "content": bot_reply})

            print(f" Voz a reproducir: {bot_reply}")

            # 4. Generar audio TTS y enviar a Twilio
            raw_audio = await text_to_speech_deepgram(bot_reply)
            
            if raw_audio:
                is_speaking = True
                base64_audio = base64.b64encode(raw_audio).decode('utf-8')
                media_message = {
                    "event": "media",
                    "streamSid": stream_sid,
                    "media": {"payload": base64_audio}
                }
                await websocket.send_text(json.dumps(media_message))
                print(" Audio enviado de regreso a Twilio")

        except asyncio.CancelledError:
            is_speaking = False
            print(" Tarea de respuesta cancelada por interrupción.")
        except Exception as e:
            is_speaking = False
            print(f"Error procesando respuesta: {e}")

    deepgram_url = "wss://api.deepgram.com/v1/listen?model=nova-2&language=es&encoding=mulaw&sample_rate=8000&punctuate=true&interim_results=true&endpointing=300"
    headers = {"Authorization": f"Token {DEEPGRAM_API_KEY}"}

    try:
        async with websockets.connect(deepgram_url, extra_headers=headers) as dg_socket:
            
            async def receive_transcripts():
                nonlocal current_task
                async for msg in dg_socket:
                    res = json.loads(msg)

                    if res.get("speech_started"):
                        if is_speaking:
                            if current_task and not current_task.done():
                                current_task.cancel()
                            await stop_twilio_audio()

                    if res.get("is_final"):
                        transcript = res.get("channel", {}).get("alternatives", [{}])[0].get("transcript", "")
                        if transcript.strip():
                            if current_task and not current_task.done():
                                current_task.cancel()
                            current_task = asyncio.create_task(process_user_text(transcript))

            asyncio.create_task(receive_transcripts())

            while True:
                message = await websocket.receive_text()
                data = json.loads(message)

                if data['event'] == 'start':
                    stream_sid = data['streamSid']
                    print(f" Stream iniciado. SID: {stream_sid}")
                elif data['event'] == 'media':
                    raw_audio = base64.b64decode(data['media']['payload'])
                    await dg_socket.send(raw_audio)
                elif data['event'] == 'stop':
                    print(" Llamada finalizada por el usuario")
                    break

    except Exception as e:
        print(f"Error en WebSocket: {e}")


if __name__ == "__main__":
    uvicorn.run("agent3:app", host="0.0.0.0", port=3000, reload=True)
