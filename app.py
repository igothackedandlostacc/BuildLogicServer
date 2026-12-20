
from flask import Flask, request, Response, jsonify
from threading import Thread, Lock
from collections import deque
import os
import requests

app = Flask(__name__)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL")

lock = Lock()
prompt_buffer = bytearray()
output_queue = deque()

state = {
    "generating": False,
    "status": "Waiting for input",
    "last_prompt": "",
    "last_reply": "",
    "error": ""
}

ETX = 3
EOT = 4
NOT_READY = 0
ACK = 6
NAK = 21


def send_byte(value):
    return Response(
        "1" + format(value & 255, "08b"),
        mimetype="text/plain"
    )


def generate_reply(prompt):
    global output_queue

    try:
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is missing in Render.")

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

        print("Sending prompt to Gemini:", repr(prompt))

        response = requests.post(
            url,
            headers=headers,
            json=data,
            timeout=60
        )

        if not response.ok:
            raise RuntimeError(
                f"Gemini HTTP {response.status_code}: "
                f"{response.text[:1000]}"
            )

        result = response.json()
        print("HTTP STATUS:", response.status_code)
        print("RAW GEMINI RESPONSE:", response.text)

        if "candidates" not in result or not result["candidates"]:
            raise RuntimeError(
                "Gemini returned no candidates: " + str(result)[:1000]
            )

        reply = result["candidates"][0]["content"]["parts"][0]["text"]
        reply_bytes = reply.encode("ascii", errors="replace")[:512]

        with lock:
            state["last_reply"] = reply[:512]
            state["error"] = ""
            state["status"] = "Response ready"

            output_queue.extend(reply_bytes)
            output_queue.append(EOT)

        print("Gemini replied:", repr(reply))

    except Exception as error:
        error_text = str(error)
        print("GEMINI ERROR:", error_text)

        readable_error = "AI ERROR: " + error_text

        with lock:
            state["error"] = error_text
            state["last_reply"] = readable_error[:1000]
            state["status"] = "Error"

            output_queue.extend(
                readable_error.encode("ascii", errors="replace")[:512]
            )
            output_queue.append(EOT)

    finally:
        with lock:
            state["generating"] = False


@app.route("/", methods=["GET"])
def home():
    return """
<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Build Logic AI Terminal</title>
<style>
body {
    background: #111827;
    color: #e5e7eb;
    font-family: Arial, sans-serif;
    max-width: 850px;
    margin: 35px auto;
    padding: 0 18px;
}
h1 { color: #60a5fa; }
.card {
    background: #1f2937;
    border-radius: 12px;
    padding: 18px;
    margin: 16px 0;
}
.status { color: #34d399; font-weight: bold; }
.error { color: #f87171; white-space: pre-wrap; }
pre {
    background: #111827;
    padding: 14px;
    border-radius: 8px;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    min-height: 30px;
}
.small { color: #9ca3af; font-size: 13px; }
</style>
</head>
<body>

<h1>Build Logic AI Terminal</h1>
<p class="small">Live server dashboard</p>

<div class="card">
    <h2>Server status</h2>
    <p class="status" id="status">Loading...</p>
    <p class="small">Model: <span id="model"></span></p>
</div>

<div class="card">
    <h2>Message received from Build Logic</h2>
    <pre id="prompt">Waiting for input...</pre>
</div>

<div class="card">
    <h2>Gemini response</h2>
    <pre id="reply">No response yet.</pre>
</div>

<div class="card">
    <h2>Error details</h2>
    <pre id="error">No errors.</pre>
</div>

<p class="small">Automatically updates every second.</p>

<script>
async function update() {
    try {
        const response = await fetch("/status");
        const data = await response.json();

        document.getElementById("status").textContent = data.status;
        document.getElementById("model").textContent = data.model;
        document.getElementById("prompt").textContent =
            data.current_prompt || "(No current message)";
        document.getElementById("reply").textContent =
            data.last_reply || "(No response yet)";
        document.getElementById("error").textContent =
            data.error || "No errors.";
    } catch (e) {
        document.getElementById("status").textContent =
            "Cannot contact server";
    }
}

update();
setInterval(update, 1000);
</script>

</body>
</html>
"""


@app.route("/status", methods=["GET"])
def status():
    with lock:
        return jsonify({
            "status": state["status"],
            "model": GEMINI_MODEL,
            "current_prompt": (
                prompt_buffer.decode("ascii", errors="replace")
            ),
            "last_prompt": state["last_prompt"],
            "last_reply": state["last_reply"],
            "error": state["error"]
        })


@app.route("/write", methods=["POST"])
def write():
    global prompt_buffer

    value = request.form.get("value", "")

    if len(value) != 8 or any(bit not in "01" for bit in value):
        return send_byte(NAK)

    incoming = int(value, 2)

    with lock:
        # Don't start another message while the previous
        # response is generating or waiting to be read.
        if state["generating"] or output_queue:
            return send_byte(NAK)

        if incoming == ETX:
            prompt = prompt_buffer.decode("ascii", errors="replace")
            prompt_buffer.clear()

            state["last_prompt"] = prompt
            state["last_reply"] = ""
            state["error"] = ""
            state["status"] = "Sending to Gemini..."
            state["generating"] = True

            Thread(
                target=generate_reply,
                args=(prompt,),
                daemon=True
            ).start()

            return send_byte(ACK)

        if incoming == 10 or 32 <= incoming <= 126:
            if len(prompt_buffer) < 2000:
                prompt_buffer.append(incoming)
                state["status"] = "Receiving message"
                return send_byte(ACK)

        return send_byte(NAK)


@app.route("/read", methods=["POST"])
def read():
    with lock:
        if output_queue:
            value = output_queue.popleft()

            if value == EOT:
                state["status"] = "Response fully read"

        else:
            value = NOT_READY

    return send_byte(value)


if __name__ == "__main__":
    app.run()
