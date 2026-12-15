"""Demo taps for the PM meeting, one short command each. No shell variables needed.

    uv run python demo.py reset       # server STOPPED: copy state.base.json over state.json
    uv run python demo.py fill        # server running: 10 days of history, buses 3-5 at
                                      #   different points (~30 s), a rejected scan on Bus 5
    uv run python demo.py driver      # Driver A's card on Bus #1: starts Route 1 (again = ends it)
    uv run python demo.py crowd       # 8 Route 1 students tap on Bus #1 (no parent texts)
    uv run python demo.py cole        # Cole Paris taps Bus #1 (1st = on, 2nd = off): texts your phone
    uv run python demo.py wrong       # Ezra Hollis (Route 2) taps Bus #1: wrong bus
    uv run python demo.py unknown     # a card linked to nobody taps Bus #1
    uv run python demo.py crowd-off   # the crowd taps off except Lila Oakley (never tapped off)

The app ignores a second tap by the same person within 3 s (drivers: 10 s).
Before the meeting, keep your real state once: cp state.json state.before-demo.json
"""

import shutil
import sys
from pathlib import Path

import httpx

import simulate
from fake_tap import send_tap

HERE = Path(__file__).resolve().parent
BUS = "3c6404be-d461-46eb-b951-18cd48a91eb7"      # School Bus #1: real AC12, real camera
ROUTE1 = "b12d460d-612d-4b04-949c-fe398cb6d3ba"   # Route 1
DRIVER = ("cec7789b-498d-4a46-ae3e-9c59267d942d", "Driver A")   # drives Route 1
COLE = ("10cccd25-5212-441f-977f-cbd3daeb53de", "Cole Paris")   # Route 1, texts your phone
EZRA = ("129a3240-cad2-4a9b-8087-b5ff81337a65", "Ezra Hollis")  # Route 2
CARL = ("ef1441c8-4185-4218-94b0-d3f2cc1ad1be", "Carl Ellery")  # Route 5
CROWD = [  # Route 1 students with no parent texts; Lila stays on at the end
    ("326525cf-66f6-4574-b876-ca6b5b86b289", "Lila Oakley"),
    ("5d0e4b88-0057-46a8-8933-19056148424b", "Abby Pell"),
    ("4c292ffb-4284-4132-9538-cea851c46a6b", "Miles Thorne"),
    ("18d86eac-9c37-4fd7-9603-5b7c9141bfa2", "Finn Marsh"),
    ("3130a266-b55c-4022-8852-e030fed1a32a", "Alma Dunmore"),
    ("b9620667-b3b6-4f69-8e4b-de283592e50c", "Silas Fairway"),
    ("d161a045-ce76-4723-9351-fe880794dc8c", "Adrian Yarrow"),
    ("63546378-4087-495c-b882-14feb7f1ef8a", "Ruby Rowan"),
]
REJECTED = "door_keycard_entered_rejected"


def tap(who, door_id=BUS, kind="door_keycard_entered_accepted"):
    user_id, name = who
    r = send_tap(user_id, name, door_id, kind)
    print(f"{name or 'unknown card'} -> {door_id}: {r.status_code} {r.text}")


def server_running():
    try:
        httpx.get(simulate.APP + "/routes", timeout=2)
        return True
    except httpx.ConnectError:
        return False


def reset():
    if server_running():
        sys.exit("Stop the server first (Ctrl+C): it would overwrite state.json.")
    shutil.copy(HERE / "state.base.json", HERE / "state.json")
    print("state.json reset. Start the server, then: uv run python demo.py fill")


def fill():
    simulate.make_history(["fake-bus-3", "fake-bus-4", "fake-bus-5", f"{BUS}={ROUTE1}"], 10)
    simulate.make_all(["fake-bus-3", "fake-bus-4", "fake-bus-5"])
    tap(CARL, "fake-bus-5", REJECTED)
    print("Ready: Bus 3 mid-route, Bus 4 ended, Bus 5 boarding, Bus #1 empty.")


def crowd():
    for student in CROWD:
        tap(student)


def crowd_off():
    for student in CROWD[1:]:   # Lila Oakley stays on
        tap(student)


COMMANDS = {
    "reset": reset,
    "fill": fill,
    "driver": lambda: tap(DRIVER),
    "crowd": crowd,
    "cole": lambda: tap(COLE),
    "wrong": lambda: tap(EZRA),
    "unknown": lambda: tap(("unknown", ""), kind=REJECTED),
    "crowd-off": crowd_off,
}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(1)
    if sys.argv[1] != "reset" and not server_running():
        sys.exit("The server isn't running on port 8000. Start it first.")
    COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    main()
