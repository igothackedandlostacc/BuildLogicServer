
from flask import Flask, request, Response

app = Flask(__name__)

def invert_byte():
    value = request.form.get("value", "00000000")

    # Invert each bit
    inverted = "".join(
        "1" if bit == "0" else "0"
        for bit in value
    )

    print("Received:", value)
    print("Inverted:", inverted)

    # Leading 1 is the workaround for leading-zero responses
    return Response("1" + inverted, mimetype="text/plain")


@app.route("/", methods=["GET"])
def home():
    return "16-bit Build Logic Server is online!"


@app.route("/high", methods=["POST"])
def high():
    print("HIGH BYTE:")
    return invert_byte()


@app.route("/low", methods=["POST"])
def low():
    print("LOW BYTE:")
    return invert_byte()
