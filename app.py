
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
MAX_MEMORY_MESSAGES = 20

SYSTEM_PROMPT = """
You are a helpful AI assistant.
Answer the user's questions naturally and conversationally.

Keep responses reasonably concise because they will be displayed
in a simple text-based interface.

Avoid Markdown formatting when possible.
Prefer characters that can be displayed by the user's interface.

Your name is 'LogicGPT' and you are created by 'AkashiAkbar'
Refer to that when related questions are asked
"""


# ============================================================
# PROTOCOL COMMANDS
# ============================================================

SUBMIT = 255

CLEAR_DRAFT = 63
CANCEL_RESPONSE = 64
CLEAR_MEMORY = 127

EOT = 128

ACK = 6
NAK = 21


def send_byte(value):
    """
    The leading '1' is an empirical Build Logic workaround.
    The actual payload is the final 8 bits.
    """
    return Response(
        "1" + format(value & 255, "08b"),
        status=200,
        mimetype="text/plain"
    )


# ============================================================
# CHARACTER TABLE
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
# INPUT DECODER
# ============================================================

def decode_game_input(values):
    return "".join(
        GAME_CHARACTERS[value]
        for value in values
        if 0 <= value < 128
    )


# ============================================================
# OUTPUT ENCODER
# ============================================================

GAME_ENCODING = {}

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

# Conversation memory: alternating user and assistant messages.
conversation_history = []

# Every generation has an ID.
# Incrementing it invalidates older background requests.
generation_id = 0

state = {
    "status": "Ready",
    "generating": False,
    "current_prompt": "",
    "last_prompt": "",
    "last_reply": "",
    "error": ""
}


# ============================================================
# CANCEL GENERATION
# ============================================================

def cancel_generation(clear_memory=False):

    global generation_id

    with lock:

        # Invalidate any currently running Gemini request.
        generation_id += 1

        state["generating"] = False

        # Discard any unread response.
        output_queue.clear()

        # Discard any unfinished prompt.
        prompt_buffer.clear()

        state["current_prompt"] = ""
        state["error"] = ""

        if clear_memory:

            conversation_history.clear()

            state["status"] = "Memory cleared"

        else:

            state["status"] = "Cancelled"


# ============================================================
# GEMINI GENERATION
# ============================================================

def generate_reply(prompt, request_id):

    try:

        if not GEMINI_API_KEY:
            raise RuntimeError(
                "GEMINI_API_KEY is missing."
            )

        # Get a snapshot of conversation memory.
        with lock:

            if request_id != generation_id:
                return

            history = list(conversation_history)

        # Add the current prompt after previous conversation.
        contents = history + [
            {
                "role": "user",
                "parts": [
                    {
                        "text": prompt
                    }
                ]
            }
        ]

        payload = {

            "systemInstruction": {
                "parts": [
                    {
                        "text": SYSTEM_PROMPT
                    }
                ]
            },

            "contents": contents,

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
            raise RuntimeError("Gemini returned an empty response.")

        encoded_reply = encode_game_text("AI: " + reply)

        encoded_reply = encoded_reply[:MAX_REPLY_CHARACTERS]

        with lock:

            # A newer request or cancellation may have happened
            # while Gemini was generating.
            if request_id != generation_id:
                return

            # Save this exchange into conversation memory.
            conversation_history.extend([
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt}
                    ]
                },
                {
                    "role": "model",
                    "parts": [
                        {"text": reply}
                    ]
                }
            ])

            # Keep memory limited to the latest 20 messages.
            if len(conversation_history) > MAX_MEMORY_MESSAGES:
                del conversation_history[:-MAX_MEMORY_MESSAGES]

            state["last_reply"] = reply[:1000]
            state["error"] = ""
            state["status"] = "Response ready"

            output_queue.extend(encoded_reply)
            output_queue.append(EOT)

    except Exception as error:

        error_text = str(error)

        readable_error = "AI ERROR: " + error_text

        with lock:

            # Don't let an old cancelled request overwrite
            # the state of a newer request.
            if request_id != generation_id:
                return

            state["error"] = error_text
            state["last_reply"] = readable_error[:1000]
            state["status"] = "Error"

            output_queue.extend(
                encode_game_text(readable_error)[:MAX_REPLY_CHARACTERS]
            )

            output_queue.append(EOT)

    finally:

        with lock:

            if request_id == generation_id:
                state["generating"] = False


# ============================================================
# INPUT: BUILD LOGIC -> SERVER
# ============================================================

@app.route("/write", methods=["POST"])
def write():

    global generation_id

    raw_value = request.form.get("value")

    if (
        raw_value is None
        or len(raw_value) != 8
        or any(bit not in "01" for bit in raw_value)
    ):
        return send_byte(NAK)

    value = int(raw_value, 2)

    # --------------------------------------------------------
    # CLEAR DRAFT
    # --------------------------------------------------------

    if value == CLEAR_DRAFT:

        with lock:

            prompt_buffer.clear()

            if not state["generating"]:
                state["current_prompt"] = ""

            state["status"] = (
                "Generating"
                if state["generating"]
                else "Draft cleared"
            )

        return send_byte(ACK)

    # --------------------------------------------------------
    # CANCEL CURRENT RESPONSE
    # --------------------------------------------------------

    if value == CANCEL_RESPONSE:

        cancel_generation(clear_memory=False)

        return send_byte(ACK)

    # --------------------------------------------------------
    # CLEAR ALL MEMORY
    # --------------------------------------------------------

    if value == CLEAR_MEMORY:

        cancel_generation(clear_memory=True)

        return send_byte(ACK)

    prompt_to_generate = None
    request_id = None

    # --------------------------------------------------------
    # NORMAL INPUT / SUBMISSION
    # --------------------------------------------------------

    with lock:

        if state["generating"] or output_queue:
            return send_byte(NAK)

        # SUBMIT
        if value == SUBMIT:

            if not prompt_buffer:
                return send_byte(NAK)

            prompt_to_generate = decode_game_input(prompt_buffer)

            prompt_buffer.clear()

            generation_id += 1
            request_id = generation_id

            state["current_prompt"] = prompt_to_generate
            state["last_prompt"] = prompt_to_generate
            state["generating"] = True
            state["status"] = "Sending to Gemini"
            state["error"] = ""

        # NORMAL CHARACTER
        else:

            if value >= 128:
                return send_byte(NAK)

            if len(prompt_buffer) >= MAX_PROMPT_CHARACTERS:
                return send_byte(NAK)

            prompt_buffer.append(value)

            state["current_prompt"] = decode_game_input(
                prompt_buffer
            )

    # Start Gemini without blocking the transmitter.
    if prompt_to_generate is not None:

        Thread(
            target=generate_reply,
            args=(prompt_to_generate, request_id),
            daemon=True
        ).start()

    return send_byte(ACK)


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

            return send_byte(value)

    # No response character is available.
    # HTTP 204 means there is no content to decode.
    return Response(
        status=204
    )

# ============================================================
# TEST PROTOCOL - ECHO SERVER
# ============================================================

test_queue = deque()
test_lock = Lock()

TEST_SUBMIT = 255
TEST_CLEAR = 63
TEST_CANCEL = 64
TEST_CLEAR_MEMORY = 127
TEST_EOT = 128


@app.route("/test/write", methods=["POST"])
def test_write():

    raw_value = request.form.get("value")

    # Validate the incoming 8-bit binary value.
    if (
        raw_value is None
        or len(raw_value) != 8
        or any(bit not in "01" for bit in raw_value)
    ):
        return send_byte(NAK)

    value = int(raw_value, 2)

    with test_lock:

        # Clear or cancel the test.
        if value in (
            TEST_CLEAR,
            TEST_CANCEL,
            TEST_CLEAR_MEMORY
        ):
            test_queue.clear()
            return send_byte(ACK)

        # End of test message.
        if value == TEST_SUBMIT:
            test_queue.append(TEST_EOT)
            return send_byte(ACK)

        # Reject invalid character codes.
        if value >= 128:
            return send_byte(NAK)

        # Prevent the queue from growing indefinitely.
        if len(test_queue) >= 4096:
            return send_byte(NAK)

        # Echo the exact character code.
        test_queue.append(value)

    return send_byte(ACK)


@app.route("/test/read", methods=["POST"])
def test_read():

    with test_lock:

        if test_queue:
            value = test_queue.popleft()
            return send_byte(value)

    # No character available.
    return Response(status=204)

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

            "output_characters": len(output_queue),

            "memory_messages": len(conversation_history)

        })


# ============================================================
# DASHBOARD WEBSITE
# ============================================================

@app.route("/panel/encoding", methods=["GET"])
def panel_encoding():
    return jsonify({
        "characters": GAME_CHARACTERS,
        "commands": {
            "submit": SUBMIT,
            "clear_draft": CLEAR_DRAFT,
            "cancel": CANCEL_RESPONSE,
            "clear_memory": CLEAR_MEMORY
        },
        "ack": ACK,
        "nak": NAK
    })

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

    <div class="card">
        <div class="label">CONVERSATION MEMORY</div>
        <div class="value" id="memory">0 messages</div>
    </div>
    <div class="card">
    <h2>Control panel</h2>

    <label for="panel-message">Message to Gemini</label>

    <textarea
        id="panel-message"
        rows="4"
        placeholder="Type a message..."
    ></textarea>

    <div class="panel-buttons">
        <button id="panel-send">Send message</button>
        <button id="panel-draft">Send without submitting</button>
    </div>

    <hr>

    <label for="panel-byte">Send a raw byte</label>

    <div class="panel-buttons">
        <input
            id="panel-byte"
            type="number"
            min="0"
            max="255"
            value="0"
        >
        <button id="panel-send-byte">Send byte</button>
    </div>

    <hr>

    <div class="panel-buttons">
        <button id="panel-submit">Submit draft</button>
        <button id="panel-clear">Clear draft</button>
        <button id="panel-cancel">Cancel response</button>
        <button id="panel-memory">Clear memory</button>
    </div>

    <p id="panel-result" role="status">Ready.</p>
</div>

<style>
    #panel-message {
        display: block;
        box-sizing: border-box;
        width: 100%;
        margin: 10px 0;
        padding: 12px;
        background: #111;
        color: #eee;
        border: 1px solid #555;
        border-radius: 6px;
        font: inherit;
        resize: vertical;
    }

    .panel-buttons {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        margin: 10px 0;
    }

    .panel-buttons button,
    #panel-byte {
        padding: 10px;
        border: 1px solid #555;
        border-radius: 6px;
        background: #303030;
        color: #eee;
        font: inherit;
    }

    .panel-buttons button {
        cursor: pointer;
    }

    .panel-buttons button:hover {
        background: #404040;
    }

    .panel-buttons button:disabled {
        opacity: 0.5;
        cursor: wait;
    }

    #panel-send {
        background: #245b9b;
    }

    #panel-memory {
        color: #ffaaaa;
    }

    #panel-byte {
        width: 80px;
    }

    #panel-result {
        white-space: pre-wrap;
        overflow-wrap: anywhere;
    }

    .card hr {
        border: 0;
        border-top: 1px solid #444;
        margin: 18px 0;
    }
</style>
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

                document.getElementById("memory").textContent =
                    data.memory_messages + " messages";

            } catch (error) {

                document.getElementById("status").textContent =
                    "Connection error";

            }

        }

        update();

        setInterval(update, 1000);

        // ============================================================
// CONTROL PANEL
// ============================================================

let panelConfig = null;
let panelBusy = false;

const panelResult = document.getElementById("panel-result");

async function loadPanelConfig() {
    if (!panelConfig) {
        const response = await fetch("/panel/encoding");

        if (!response.ok) {
            throw new Error("Could not load character table.");
        }

        panelConfig = await response.json();
    }

    return panelConfig;
}


// Send one byte using the existing /write protocol.
async function sendPanelByte(value) {
    const config = await loadPanelConfig();

    if (!Number.isInteger(value) || value < 0 || value > 255) {
        throw new Error("Byte must be an integer from 0 to 255.");
    }

    const body = new URLSearchParams({
        value: value.toString(2).padStart(8, "0")
    });

    const response = await fetch("/write", {
        method: "POST",
        body: body
    });

    if (!response.ok) {
        throw new Error("HTTP error: " + response.status);
    }

    const result = (await response.text()).trim();

    // Same leading-1 workaround as send_byte() in app.py.
    if (!/^1[01]{8}$/.test(result)) {
        throw new Error("Unexpected server response: " + result);
    }

    const reply = parseInt(result.slice(1), 2);

    if (reply === config.nak) {
        throw new Error(
            "Server rejected the byte. Check the server status."
        );
    }

    if (reply !== config.ack) {
        throw new Error("Unexpected reply byte: " + reply);
    }
}


// Convert website text into the game's character codes.
function encodePanelMessage(message, config) {
    const characters = Array.from(config.characters);
    const encoding = new Map();

    // Use the first index when the table has duplicate spaces
    // or other duplicate characters.
    characters.forEach((character, index) => {
        if (!encoding.has(character)) {
            encoding.set(character, index);
        }
    });

    const bytes = [];

    for (const character of message.normalize("NFC")) {
        if (!encoding.has(character)) {
            throw new Error(
                "Unsupported character: " + character
            );
        }

        bytes.push(encoding.get(character));
    }

    return bytes;
}


// Run one panel operation at a time.
async function runPanelAction(action) {
    if (panelBusy) {
        return;
    }

    panelBusy = true;

    const buttons = document.querySelectorAll(
        ".panel-buttons button"
    );

    buttons.forEach(button => {
        button.disabled = true;
    });

    try {
        const config = await loadPanelConfig();
        await action(config);
    } catch (error) {
        panelResult.textContent = "Error: " + error.message;
    } finally {
        panelBusy = false;

        buttons.forEach(button => {
            button.disabled = false;
        });

        update();
    }
}


// Send a full message, optionally followed by SUBMIT.
async function sendPanelMessage(submit) {
    await runPanelAction(async config => {
        const message = document.getElementById(
            "panel-message"
        ).value;

        if (!message.length) {
            throw new Error("Type a message first.");
        }

        // Validate the whole message before sending any bytes.
        const bytes = encodePanelMessage(message, config);

        for (let i = 0; i < bytes.length; i++) {
            await sendPanelByte(bytes[i]);

            panelResult.textContent =
                "Sending " + (i + 1) + " / " +
                bytes.length + " characters...";
        }

        if (submit) {
            await sendPanelByte(config.commands.submit);
            panelResult.textContent =
                "Message submitted to Gemini.";
        } else {
            panelResult.textContent =
                "Draft sent. Waiting for submit.";
        }
    });
}


// Send one control command.
async function panelCommand(command) {
    await runPanelAction(async config => {
        await sendPanelByte(config.commands[command]);
        panelResult.textContent = "Command sent: " + command;
    });
}


document.getElementById("panel-send").onclick =
    () => sendPanelMessage(true);

document.getElementById("panel-draft").onclick =
    () => sendPanelMessage(false);

document.getElementById("panel-submit").onclick =
    () => panelCommand("submit");

document.getElementById("panel-clear").onclick =
    () => panelCommand("clear_draft");

document.getElementById("panel-cancel").onclick =
    () => panelCommand("cancel");

document.getElementById("panel-memory").onclick =
    () => {
        if (confirm("Clear all conversation memory?")) {
            panelCommand("clear_memory");
        }
    };

document.getElementById("panel-send-byte").onclick =
    () => runPanelAction(async () => {
        const input = document.getElementById("panel-byte");

        if (input.value === "") {
            throw new Error("Enter a byte first.");
        }

        const value = Number(input.value);
        await sendPanelByte(value);

        panelResult.textContent =
            "Byte sent: " + value +
            " (" + value.toString(2).padStart(8, "0") + ")";
    });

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
