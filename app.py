
import os
import requests

from flask import Flask, request, Response, jsonify
from collections import deque
from threading import Thread, Lock


app = Flask(__name__)


# ============================================================
# CONFIGURATION
# ============================================================

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get(
    "GEMINI_MODEL",
    "gemini-3.5-flash-lite"
)

GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    + GEMINI_MODEL
    + ":generateContent"
)

MAX_PROMPT_CHARACTERS = 2000
MAX_REPLY_CHARACTERS = 512

SYSTEM_PROMPT = """
You are a helpful AI assistant.
Answer the user's questions naturally and conversationally.

Keep responses reasonably concise because they will be displayed
in a simple text-based interface.

Avoid Markdown formatting when possible.
Prefer ordinary characters that can be displayed by the interface.
"""


# ============================================================
# GAME PROTOCOL
# ============================================================

ETX = 63
EOT = 64
NOT_READY = 103

RESERVED_CODES = {63, 64, 103, 127}

# Neutral response for /write.
ACK_RESPONSE = 0


def send_byte(value):
    """
    The leading '1' is the empirical Build Logic
    HTTP response parsing workaround.
    """
    return Response(
        "1" + format(value & 255, "08b"),
        status=200,
        mimetype="text/plain"
    )


# ============================================================
# CUSTOM CHARACTER TABLE
# ============================================================

GAME_CHARACTERS = (
    " abcdefghijklmnopqrstuvwxyz"
    "1234567890-=.,;/"
    "àâçèéêîïû|[]\""
    "🟥🟨🟩🟦🟪⬜▶"
    "  "
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "!@#$%?&*()_+.':~"
    "ÀÂÇÈÉÊÌÏÛ¦{}^><█➡⬅⬆⬇ "
)

assert len(GAME_CHARACTERS) == 128


# ============================================================
# INPUT DECODER: GAME CODES -> UNICODE
# ============================================================

def decode_game_input(values):
    return "".join(
        GAME_CHARACTERS[value]
        for value in values
    )


# ============================================================
# OUTPUT ENCODER: UNICODE -> GAME CODES
# ============================================================

GAME_ENCODING = {}

# setdefault ensures duplicate characters use their first index.
for index, character in enumerate(GAME_CHARACTERS):
    GAME_ENCODING.setdefault(character, index)


def encode_game_text(text):
    result = []

    for character in text:

        if character in "\r\n\t":
            character = " "

        code = GAME_ENCODING.get(
            character,
            GAME_ENCODING["?"]
        )

        result.append(code)

    return result


# ============================================================
# SHARED STATE
# ============================================================

lock = Lock()

prompt_buffer = []
output_queue = deque()

state = {
    "status": "Ready",
    "generating": False,
    "current_prompt": "",
    "last_prompt": "",
    "last_reply": "",
    "error": ""
}


# ============================================================
# AUTOMATED GAME MESSAGES
# ============================================================

def queue_message(message):
    """
    Sends a readable message to the game using normal
    character codes, followed by EOT.
    """

    encoded = encode_game_text(message)
    encoded = encoded[:MAX_REPLY_CHARACTERS]

    with lock:
        output_queue.extend(encoded)
        output_queue.append(EOT)


def report_input_error(message):
    with lock:
        prompt_buffer.clear()

        state["error"] = message
        state["status"] = "Input error"

    queue_message(message)


# ============================================================
# GEMINI GENERATION
# ============================================================

def generate_reply(prompt):

    try:

        if not GEMINI_API_KEY:
            raise RuntimeError("Missing GEMINI_API_KEY")

        payload = {
            "systemInstruction": {
                "parts": [
                    {
                        "text": SYSTEM_PROMPT
                    }
                ]
            },

            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": prompt
                        }
                    ]
                }
            ],

            "generationConfig": {
                "maxOutputTokens": 160
            }
        }

        response = requests.post(
            GEMINI_URL,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": GEMINI_API_KEY
            },
            json=payload,
            timeout=60
        )

        response.raise_for_status()

        result = response.json()

        candidates = result.get("candidates", [])

        if not candidates:
            raise RuntimeError(
                "Gemini returned no candidates: "
                + str(result.get("promptFeedback", result))
            )

        parts = candidates[0].get(
            "content", {}
        ).get("parts", [])

        reply = "".join(
            part.get("text", "")
            for part in parts
        )

        if not reply:
            raise RuntimeError("Gemini returned an empty response")

        encoded_reply = encode_game_text(reply)
        encoded_reply = encoded_reply[:MAX_REPLY_CHARACTERS]

        with lock:

            state["last_reply"] = reply[:1000]
            state["error"] = ""
            state["status"] = "Response ready"

            output_queue.extend(encoded_reply)
            output_queue.append(EOT)

    except Exception as error:

        error_text = str(error)

        game_error = "AI ERROR: " + error_text

        with lock:

            state["error"] = error_text
            state["last_reply"] = game_error[:1000]
            state["status"] = "Error"

            output_queue.extend(
                encode_game_text(game_error)[:MAX_REPLY_CHARACTERS]
            )

            output_queue.append(EOT)

    finally:

        with lock:
            state["generating"] = False


# ============================================================
# INPUT: BUILD LOGIC -> SERVER -> GEMINI
# ============================================================

@app.route("/write", methods=["POST"])
def write():

    raw_value = request.form.get("value")

    if (
        raw_value is None
        or len(raw_value) != 8
        or any(bit not in "01" for bit in raw_value)
    ):
        report_input_error("INPUT ERROR: Invalid data")
        return send_byte(ACK_RESPONSE)

    value = int(raw_value, 2)

    prompt_to_generate = None

    with lock:

        if state["generating"] or output_queue:
            return send_byte(ACK_RESPONSE)

        # Submit prompt.
        if value == ETX:

            if not prompt_buffer:
                report_message = "INPUT ERROR: Empty prompt"
            else:
                report_message = None
                prompt_to_generate = decode_game_input(prompt_buffer)

                prompt_buffer.clear()

                state["current_prompt"] = prompt_to_generate
                state["last_prompt"] = prompt_to_generate
                state["generating"] = True
                state["status"] = "Sending to Gemini"
                state["error"] = ""

        elif value in RESERVED_CODES:
            report_message = "INPUT ERROR: Reserved code"

        elif value >= 128:
            report_message = "INPUT ERROR: Invalid character code"

        elif len(prompt_buffer) >= MAX_PROMPT_CHARACTERS:
            report_message = "INPUT ERROR: Prompt too long"

        else:
            report_message = None

            prompt_buffer.append(value)

            state["current_prompt"] = decode_game_input(
                prompt_buffer
            )

    if report_message is not None:
        queue_message(report_message)

    if prompt_to_generate is not None:

        Thread(
            target=generate_reply,
            args=(prompt_to_generate,),
            daemon=True
        ).start()

    return send_byte(ACK_RESPONSE)


# ============================================================
# OUTPUT: SERVER -> BUILD LOGIC
# ============================================================

@app.route("/read", methods=["POST"])
def read():

    with lock:

        if output_queue:

            value = output_queue.popleft()

            if value == EOT:
                state["status"] = "Ready"
                state["current_prompt"] = ""

        else:

            value = NOT_READY

    return send_byte(value)


# ============================================================
# DASHBOARD API
# ============================================================

@app.route("/status")
def status():

    with lock:

        return jsonify({
            "status": state["status"],
            "model": GEMINI_MODEL,
            "generating": state["generating"],
            "current_prompt": state["current_prompt"],
            "last_prompt": state["last_prompt"],
            "last_reply": state["last_reply"],
            "error": state["error"],
            "input_characters": len(prompt_buffer),
            "output_characters": len(output_queue)
        })


# ============================================================
# DASHBOARD WEBSITE
# ============================================================

@app.route("/")
def dashboard():

    return """
<!DOCTYPE html>
<html>
<head>
    <title>Build Logic AI Server</title>

    <meta name="viewport" content="width=device-width, initial-scale=1">

    <style>
        body {
            background: #111;
            color: #eee;
            font-family: Arial, sans-serif;
            padding: 25px;
            max-width: 850px;
            margin: auto;
        }

        h1 {
            color: #65aaff;
        }

        .card {
            background: #202020;
            border-radius: 10px;
            padding: 18px;
            margin-top: 15px;
        }

        .label {
            color: #999;
            font-size: 13px;
            margin-bottom: 8px;
        }

        .value {
            white-space: pre-wrap;
            overflow-wrap: anywhere;
            font-size: 16px;
        }

        #status {
            color: #65e69a;
            font-weight: bold;
        }

        #error {
            color: #ff7777;
        }
    </style>
</head>

<body>

    <h1>Build Logic AI Server</h1>

    <div class="card">
        <div class="label">SERVER STATUS</div>
        <div class="value" id="status">Connecting...</div>
    </div>

    <div class="card">
        <div class="label">MODEL</div>
        <div class="value" id="model">-</div>
    </div>

    <div class="card">
        <div class="label">CURRENT PROMPT</div>
        <div class="value" id="current">-</div>
    </div>

    <div class="card">
        <div class="label">LAST PROMPT</div>
        <div class="value" id="prompt">-</div>
    </div>

    <div class="card">
        <div class="label">LAST GEMINI RESPONSE</div>
        <div class="value" id="reply">-</div>
    </div>

    <div class="card">
        <div class="label">ERROR</div>
        <div class="value" id="error">None</div>
    </div>

    <div class="card">
        <div class="label">QUEUED CHARACTERS</div>
        <div class="value" id="queue">-</div>
    </div>

    <script>
        async function update() {
            try {
                const response = await fetch("/status");
                const data = await response.json();

                document.getElementById("status").textContent =
                    data.status;

                document.getElementById("model").textContent =
                    data.model;

                document.getElementById("current").textContent =
                    data.current_prompt || "-";

                document.getElementById("prompt").textContent =
                    data.last_prompt || "-";

                document.getElementById("reply").textContent =
                    data.last_reply || "-";

                document.getElementById("error").textContent =
                    data.error || "None";

                document.getElementById("queue").textContent =
                    "Input: " + data.input_characters +
                    " | Output: " + data.output_characters;

            } catch (error) {

                document.getElementById("status").textContent =
                    "Connection error";
            }
        }

        update();
        setInterval(update, 1000);
    </script>

</body>
</html>
"""


# ============================================================
# LOCAL DEVELOPMENT
# ============================================================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000))
    )
