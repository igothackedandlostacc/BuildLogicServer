
from flask import Flask, request, Response
from threading import Condition
import time

app = Flask(__name__)

condition = Condition()

def new_round():
    return {
        "a": None,
        "b": None,
        "sum": None,
        "carry": None,
        "readers": 0,
        "failed": False
    }

current_round = new_round()


def handle_input(role):
    global current_round

    value = request.form.get("value", "")

    # Validate the incoming byte
    if len(value) != 8 or any(bit not in "01" for bit in value):
        return Response("100000000", status=400,
                        mimetype="text/plain")

    with condition:
        round_data = current_round

        # Store this transmitter's input
        round_data[role] = value
        print(role.upper(), "received:", value)

        # If both inputs have arrived, calculate!
        if round_data["a"] is not None and round_data["b"] is not None:
            a = int(round_data["a"], 2)
            b = int(round_data["b"], 2)

            result = a + b

            round_data["sum"] = format(result & 255, "08b")
            round_data["carry"] = format((result >> 8) & 1, "08b")

            print("SUM:", round_data["sum"])
            print("CARRY:", round_data["carry"])

            condition.notify_all()

        else:
            # Wait for the other transmitter
            completed = condition.wait_for(
                lambda: round_data["sum"] is not None
                        or round_data["failed"],
                timeout=20
            )

            if not completed:
                round_data["failed"] = True

                if current_round is round_data:
                    current_round = new_round()

                condition.notify_all()

                return Response("100000000",
                                mimetype="text/plain")

        if round_data["failed"]:
            return Response("100000000",
                            mimetype="text/plain")

        # A outputs carry, B outputs sum
        if role == "a":
            output = round_data["carry"]
        else:
            output = round_data["sum"]

        # Both transmitters have received their responses:
        # prepare for the next calculation.
        round_data["readers"] += 1

        if round_data["readers"] == 2:
            if current_round is round_data:
                current_round = new_round()

            condition.notify_all()

        # Leading 1 preserves the 8-bit output
        return Response("1" + output, mimetype="text/plain")


@app.route("/", methods=["GET"])
def home():
    return "Build Logic 8-bit Adder is online!"


@app.route("/a", methods=["POST"])
def input_a():
    return handle_input("a")


@app.route("/b", methods=["POST"])
def input_b():
    return handle_input("b")
