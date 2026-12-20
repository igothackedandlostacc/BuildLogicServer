
from flask import Flask, request, Response
from threading import Thread, Lock
from collections import deque
import os
import requests

app = Flask(__name__)

# Gemini configuration
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

# Protocol state
state_lock = Lock()
prompt_buffer = bytearray()
output_queue = deque()
generation_running = False

ETX = 3       # End of prompt
EOT = 4       # End of response
NOT_READY = 0 # No output byte available
ACK = 6       # Input byte accepted
NAK = 21      # Input rejected / server busy


def send_byte(value):
    """Return one byte using the leading-1 workaround."""
    bits = format(value & 255, "08b")
    return Response("1" + bits, mimetype="text/plain")


def generate_reply(prompt):
    global generation_running

    try:
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        url = (
            "https://generativelanguage.googleapis.com/"
            f"v1beta/models/{GEMINI_MODEL}:generateContent"
        )

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY
        }

        data = {
            "systemInstruction": {
                "parts": [{
                    "text": (
                        "You are an AI assistant communicating through "
                        "an ASCII terminal in a game. Keep responses "
                        "concise. Use plain ASCII characters only. "
                        "Avoid Markdown and unusual symbols."
                    )
                }]
            },
            "contents": [{
                "role": "user",
                "parts": [{"text": prompt}]
            }],
            "generationConfig": {
                "maxOutputTokens": 160
            }
        }

        response = requests.post(
            url,
            headers=headers,
            json=data,
            timeout=60
        )

        response.raise_for_status()
        result = response.json()

        reply = result["candidates"][0]["content"]["parts"][0]["text"]

        # The game sends and receives ASCII bytes.
        reply_bytes = reply.encode("ascii", errors="replace")

        # Keep responses reasonably short.
        reply_bytes = reply_bytes[:512]

    except Exception as error:
        print("Gemini error:", str(error))
        reply_bytes = b"Sorry, AI request failed."

    with state_lock:
        output_queue.extend(reply_bytes)
        output_queue.append(EOT)
        generation_running = False

    print("Response queued:", len(reply_bytes), "bytes")


@app.route("/", methods=["GET"])
def home():
    return "Build Logic Gemini Terminal is online!"


@app.route("/write", methods=["POST"])
def write():
    global generation_running, prompt_buffer

    value = request.form.get("value", "")

    if len(value) != 8 or any(bit not in "01" for bit in value):
        return send_byte(NAK)

    incoming = int(value, 2)

    with state_lock:
        if generation_running:
            return send_byte(NAK)

        if incoming == ETX:
            prompt = prompt_buffer.decode("ascii", errors="replace")
            prompt_buffer.clear()

            generation_running = True

            Thread(
                target=generate_reply,
                args=(prompt,),
                daemon=True
            ).start()

            print("Prompt submitted:", repr(prompt))
            return send_byte(ACK)

        # Only accept ordinary printable ASCII and newline.
        if incoming == 10 or 32 <= incoming <= 126:
            if len(prompt_buffer) < 2000:
                prompt_buffer.append(incoming)
                return send_byte(ACK)

        return send_byte(NAK)


@app.route("/read", methods=["POST"])
def read():
    with state_lock:
        if output_queue:
            value = output_queue.popleft()
        else:
            value = NOT_READY

    return send_byte(value)
