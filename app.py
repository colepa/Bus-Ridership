"""Bus ridership MVP: Verkada webhook in, live manifest per bus out.

Each door in Command is a bus (one AC12 + reader per bus). One reader per bus;
every accepted tap toggles a student on/off. We store the taps themselves and
work out who's on the bus from them each time (see verkada-notes.md, "Direction").

Students belong to a route, not a bus. A route is an access group in Command
named "Route ..."; its driver is in that group and in "Bus Drivers". The driver
taps their card on any bus to start their route there, and again to end it.
Every student can open every bus, so Command never rejects a wrong-bus
student: this app checks the student against the route running on that bus.

Run:
    uv run uvicorn app:app --port 8000
"""

import asyncio
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import shutil
import time
import unicodedata
import urllib.parse
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

import verkada_api  # after load_dotenv, so it sees VERKADA_REGION

SECRET = os.environ["VERKADA_WEBHOOK_SECRET"]
STATE_FILE = HERE / "state.json"
PHOTOS = HERE / "photos"   # <user_id>.jpg profile photos from Command, filled by "Refresh roster"

DEBOUNCE_SECONDS = 3       # a second tap by the same student within this is ignored
DRIVER_DEBOUNCE = 10       # a driver tap this soon after their route started/ended is ignored
MAX_SIGNATURE_AGE = 60      # seconds; matches Verkada's own sample
BOARDING_EVENTS = {"door_keycard_entered_accepted"}
REJECTED_EVENTS = {"door_keycard_entered_rejected"}

# Parent texts. Off unless SMS_ENABLED=true in .env; when off, the text is printed instead.
# parents.json = parent numbers per student (gitignored); format under "parent numbers" below.
SMS_ENABLED = os.environ.get("SMS_ENABLED", "").lower() == "true"
PARENTS_FILE = HERE / "parents.json"

# The video sent with the parent text (one MMS, text + MP4 together).
# MP4, not GIF: on iPhone + Verizon a GIF arrived as a file you had to tap open;
# a video shows in the chat with a play button.
MMS_TAP = (3, 3)          # seconds (before, after) a real card tap
MMS_OVERRIDE = (5, 1)     # ...a driver Board/Unboard: the student walked past just before the press
# When to fetch the clip, in seconds after the clip ends. Verkada uploads in 4 s
# chunks, so the end usually exists ~5 s later. Try then, retry until the
# playlist reaches the end AND every chunk downloads.
MMS_FIRST_TRY = 8
MMS_RETRY_EVERY = 3
MMS_GIVE_UP = 60          # still not all there: use whatever downloads (or the text alone)
MMS_MIN_SHARE = 0.8       # a video shorter than 80% of the clip isn't sent (text goes alone)
MMS_WIDTH = 640           # px
MMS_FPS = 15
MMS_MAX_KBPS = 800        # caps the file at ~600 KB for 6 s, under carrier limits
MMS_KEEP = 10 * 60        # this long after sending (Twilio fetches it while sending), stop serving the video
MMS_DIR = HERE / "mms_clips"   # videos waiting for Twilio to fetch them (gitignored)
# After MMS_KEEP, the video moves here (not served) and the last few are kept,
# to compare what we made with what arrived on the phone. 0 = delete instead.
MMS_KEPT_DIR = MMS_DIR / "kept"
MMS_KEEP_LAST = 5
# The file name the parent's phone shows for each video ("Ava-pickup.mp4"),
# by the video's random name. Sent to Twilio in Content-Disposition (/mms/...).
mms_file_names = {}
# The iPad's location + address lookup land a second or two after the tap. A text
# with a video goes out ~11 s later anyway; one without waits up to this long for
# the address (and goes without it if the driver page isn't open: no location comes).
SMS_WAIT_FOR_ADDRESS = 8
# Twilio fetches the video from here, so it must be the public ngrok URL, e.g.
# https://hatchery-tactical-moneyless.ngrok-free.dev. Not set = text only, no video.
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")


# ---------------------------------------------------------------- state ----
#
# state = {
#     "buses": {
#         "<door_id>": {
#             "name": "Bus 12",
#             # The route running on this bus (or the last one), or None.
#             # driver_id/driver = whose card started it (None if started from a page).
#             # transferred_to = the bus the route moved to (a breakdown), else None.
#             # start_event/end_event = the driver taps' event_ids, so a retried webhook is ignored.
#             "route": {"started_at": 1791847000, "ended_at": None,
#                       "route_id": "<group_id>", "name": "Route 12",
#                       "driver_id": "..." or None, "driver": "Dana Lee" or None,
#                       "transferred_to": None, "start_event": "...", "end_event": None},
#             "taps": {
#                 "<event_id>": {"user_id": "...", "name": "...", "time": 1791847605},
#             },
#             # Any tap or alert can also have "loc": where the bus was, from the
#             # driver iPad's GPS (see /driver/<bus>/location). Missing = no fix.
#             #   "loc": {"lat": 21.30694, "lng": -157.85833, "acc": 12,   # acc in meters
#             #           "address": "1234 Kapiolani Blvd, Honolulu"}      # added a second later; missing if the lookup failed
#             # Rejected taps (unknown cards) while en route. Shown as alerts, never
#             # counted toward on/off. ("no_route": True only on old saved alerts;
#             # scans with no route running are now ignored.)
#             "alerts": {
#                 "<event_id>": {"user_id": "..." or None, "name": "..." or None,
#                                "card": "102|53031", "time": 1791847605},
#             },
#             # The running route's students, copied from state["routes"] when it started.
#             "roster": {"<user_id>": "Student Name"},
#             # Issues someone pressed "Resolve" on, this route: {issue key: time}.
#             # Keys: "alert:<event_id>", "wrong_bus:<user_id>", "never_off:<user_id>".
#             # Resolved issues leave "Needs attention" but are kept for the record.
#             "resolved": {"wrong_bus:<user_id>": 1791847900},
#             # What happened to a wrong-bus rider, picked when their alert was resolved:
#             # "stayed" (allowed to ride, e.g. going home with a friend) or "got_off"
#             # (walked off to find their own bus; adds an off tap, see resolve_wrong_bus).
#             # A wrong-bus rider who scans on another bus later needs no answer (moved_to).
#             "wrong_bus_outcome": {"<user_id>": "stayed"},
#             # Everything the driver did on the driver page, this route, oldest first.
#             # Board/unboard also adds a tap to "taps" (key "driver-<n>", "override": True),
#             # so the on/off toggle works as usual. Dismiss also sets "resolved".
#             # camera_id + time = the clip of the moment the driver pressed the button.
#             "driver_log": [
#                 {"action": "board" | "unboard" | "dismiss", "time": 1791847950,
#                  "user_id": "..." or None, "name": "...", "camera_id": "..." or None,
#                  "by": "<driver user_id>" or None, "by_name": "Dana Lee" or None,  # signed in; None = this Mac
#                  "key": "alert:<event_id>", "title": "Card rejected",    # dismiss only
#                  "outcome": "stayed" | "got_off" or None,               # dismiss of a wrong bus only
#                  "card": "102|53031" or None},                          # unknown cards only
#             ],
#         },
#     },
#     # Finished routes, oldest first. "Start route" moves the bus's previous
#     # route here (with a copy of the roster at the time) before clearing it.
#     # This is what student lookup and the Drivers page read. "demo": True marks
#     # made-up history from `simulate.py history`. route_id/driver_id: only on
#     # routes saved since 2026-12-01 (older ones have just the names).
#     "past_routes": [
#         {"door_id": "...", "bus_name": "Bus 12", "route_name": "Route 12", "driver": "...",
#          "route_id": "<group_id>", "driver_id": "<user_id>" or None,
#          "transferred_to": None, "started_at": ..., "ended_at": ...,
#          "roster": {...}, "taps": {...}, "alerts": {...}, "resolved": {...}, "driver_log": [...]},
#     ],
#     # Routes and drivers, from Command groups on "Refresh roster" (plus fake_buses.json).
#     "routes": {"<group_id>": {"name": "Route 12", "roster": {"<user_id>": "Student Name"}}},
#     # pin = the driver's Access PIN (entry code) in Command, their driver page
#     # sign-in. None = no PIN in Command. Never put it in a response, a log line or a print.
#     "drivers": {"<user_id>": {"name": "Dana Lee", "route_id": "<group_id>" or None, "pin": "1234" or None}},
#     # Signed-in driver pages (iPads over ngrok), by the random token in their cookie.
#     # Saved here so a server restart doesn't sign the iPads out. Valid until midnight.
#     "sessions": {"<token>": {"driver_id": "<user_id>", "expires": 1791878400}},
# }
#
# All endpoints below are `async def`, so FastAPI runs them one at a time on a
# single thread — no locking needed around this dict.

def load_state():
    if STATE_FILE.exists():
        loaded = json.loads(STATE_FILE.read_text())
        if "buses" in loaded:
            loaded.setdefault("past_routes", [])
            loaded.setdefault("routes", {})    # state.json from before routes
            loaded.setdefault("drivers", {})
            loaded.setdefault("sessions", {})   # ...and before driver sign-in
            for bus in loaded["buses"].values():
                bus.setdefault("resolved", {})   # state.json from before "Resolve" existed
                bus.setdefault("driver_log", [])  # ...and before the driver page
                bus.setdefault("wrong_bus_outcome", {})   # ...and before Stayed on / Got off
            return loaded
        # state.json from the single-bus version: start fresh (it's a demo).
    return {"buses": {}, "past_routes": [], "routes": {}, "drivers": {}, "sessions": {}}


def save_state():
    # Write to a temp file then rename, so a crash mid-write can't leave half a file.
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


state = load_state()


def load_fake():
    """fake_buses.json: made-up buses, routes and drivers, not in Command.
    {"buses": {door_id: {"name", "camera_id"?}}, "routes": {...}, "drivers": {...},
     "hidden_doors": [door_id, ...]?}
    (routes and drivers in the same shape as state["routes"] / state["drivers"]).
    hidden_doors: real Command doors that aren't buses (e.g. School Bus #2):
    never shown, skipped by Refresh roster and the webhook."""
    path = HERE / "fake_buses.json"
    if not path.exists():
        return {"buses": {}, "routes": {}, "drivers": {}}
    return json.loads(path.read_text())


def hidden_doors():
    return set(load_fake().get("hidden_doors", []))


def add_fake_buses():
    """Make sure the made-up buses, routes and drivers in fake_buses.json exist.

    "Refresh roster" keeps them. Taps come from fake_tap.py / simulate.py.
    Delete the file to drop them (and remove their entries from state.json).
    """
    fake = load_fake()
    for door_id, info in fake["buses"].items():
        bus = state["buses"].setdefault(door_id, new_bus(info["name"]))
        bus["name"] = info["name"]
        bus["camera_id"] = info.get("camera_id")   # optional: borrow a real camera for demo clips
    state["routes"].update(fake["routes"])
    state["drivers"].update(fake["drivers"])
    for door_id in hidden_doors():
        state["buses"].pop(door_id, None)   # its past routes stay in history
    save_state()


def demo_shift():
    """Seconds to shift the time the driver page shows for a new tap, from
    demo_shift.txt (minutes, e.g. -420 = 7 hours earlier). For recording demo
    video only. No file = 0. Read on every tap, so it can change between scans.
    Only the shown time ("shown_time" on the tap) moves; the real time still
    drives on/off, debounce, video clips and parent texts."""
    path = HERE / "demo_shift.txt"
    if not path.exists():
        return 0
    try:
        return int(path.read_text().strip() or 0) * 60
    except ValueError:
        print("[demo] demo_shift.txt isn't a whole number of minutes; ignored")
        return 0


def shown_time(tap):
    return tap.get("shown_time", tap["time"])


def new_bus(name):
    return {"name": name, "route": None, "taps": {}, "alerts": {}, "roster": {}, "resolved": {},
            "wrong_bus_outcome": {}, "driver_log": [], "camera_id": None}


def clip_camera(tap, bus):
    """Camera for a tap's clip: the one the webhook named, else the bus's camera.
    The fallback is what gives fake buses and made-up history clips."""
    return tap.get("camera_id") or bus.get("camera_id")


add_fake_buses()


def route_active(bus):
    return bus["route"] is not None and bus["route"]["ended_at"] is None


def route_label(bus):
    """"Route 12 (Bus 3)" for parent texts; just the bus name for old routes with no name."""
    name = bus["route"].get("name") if bus["route"] else None
    return f"{name} ({bus['name']})" if name else bus["name"]


def archive_route(door_id, bus):
    """Move the bus's previous route into state["past_routes"], if anything happened on it."""
    if bus["route"] is None or not (bus["taps"] or bus["alerts"]):
        return
    state["past_routes"].append({
        "door_id": door_id, "bus_name": bus["name"],
        "route_name": bus["route"].get("name"), "driver": bus["route"].get("driver"),
        "route_id": bus["route"].get("route_id"), "driver_id": bus["route"].get("driver_id"),
        "transferred_to": bus["route"].get("transferred_to"),
        "started_by": bus["route"].get("started_by"),
        "started_at": bus["route"]["started_at"],
        "ended_at": bus["route"]["ended_at"] or int(time.time()),
        "roster": dict(bus["roster"]), "taps": bus["taps"], "alerts": bus["alerts"],
        "resolved": bus["resolved"], "wrong_bus_outcome": bus["wrong_bus_outcome"],
        "driver_log": bus["driver_log"],
    })


def begin_route(door_id, route_id, driver_id=None, event_id=None, started_by="card"):
    """Start route `route_id` on this bus, with a fresh copy of its roster.
    started_by: "card" (the driver's card, or simulate.py pretending to be one) or
    "manager" (Start route on the manager page; the driver radioed in without a card).
    A manager-started route can be ended from the driver's iPad; a card-started one can't.
    Routes saved before 2026-12-03 have no started_by: treat as "card".

    If the route is still running on another bus (it broke down), it's ended
    there first, marked "transferred_to" this bus: anyone still aboard shows as
    "Transferred" and taps again on this bus. Returns that other bus's name, or None.
    """
    now = int(time.time())
    bus = state["buses"][door_id]
    moved_from = None
    for other_id, other in state["buses"].items():
        if other_id != door_id and route_active(other) and other["route"].get("route_id") == route_id:
            other["route"]["ended_at"] = now
            other["route"]["transferred_to"] = bus["name"]
            moved_from = other["name"]
            notify(other_id, {"kind": "changed"})

    archive_route(door_id, bus)
    route = state["routes"][route_id]
    driver = state["drivers"].get(driver_id) or {}
    bus["route"] = {"started_at": now, "ended_at": None,
                    "route_id": route_id, "name": route["name"],
                    "driver_id": driver_id, "driver": driver.get("name"),
                    "transferred_to": None, "start_event": event_id, "end_event": None,
                    "started_by": started_by}
    bus["roster"] = dict(route["roster"])
    bus["taps"] = {}
    bus["alerts"] = {}
    bus["resolved"] = {}
    bus["wrong_bus_outcome"] = {}
    bus["driver_log"] = []
    save_state()
    print(f"[route] {route['name']} started on {bus['name']}"
          + (f" by {driver['name']}" if driver else "") + (f", moved from {moved_from}" if moved_from else ""))
    return moved_from


def assigned_routes(user_id):
    """Names of the routes whose roster has this student."""
    return [r["name"] for r in state["routes"].values() if user_id in r["roster"]]


# ------------------------------------------------------------ manifest ----

def counted_taps(taps):
    """Group taps by student: {user_id: [tap, ...]}, oldest first.

    A tap within DEBOUNCE_SECONDS of that student's previous counted tap is
    dropped (an accidental double tap). Taps 1, 3, 5... are "on", 2, 4... "off".
    Driver overrides always count: the driver pressed a button on purpose.
    """
    by_student = {}
    for tap in sorted(taps.values(), key=lambda t: t["time"]):
        mine = by_student.setdefault(tap["user_id"], [])
        if mine and not tap.get("override") and tap["time"] - mine[-1]["time"] < DEBOUNCE_SECONDS:
            continue
        mine.append(tap)
    return by_student


def rode_later(user_id, ended_at):
    """True if the student tapped on any bus after this route ended. Then a
    "never tapped off" here isn't an issue any more (we know they're fine):
    it stays in the history, but isn't flagged. No route can take taps after
    it ended, so any later tap is on another run."""
    if ended_at is None:
        return False
    return any(t["user_id"] == user_id and t["time"] > ended_at
               for route in state["past_routes"] + current_routes()
               for t in route["taps"].values())


def moved_to(user_id, bus, since):
    """The student's first accepted tap on a different bus after `since`, as
    {"bus_name", "time"}, or None. Used for wrong-bus riders: a scan on another
    bus means they left this one, so the wrong-bus alert here clears by itself.
    "Different bus" is by name (a bus dict doesn't carry its door_id)."""
    first = None
    for route in state["past_routes"] + current_routes():
        if route["bus_name"] == bus["name"]:
            continue
        for t in route["taps"].values():
            if t["user_id"] == user_id and t["time"] > since and (first is None or t["time"] < first["time"]):
                first = {"bus_name": route["bus_name"], "time": t["time"]}
    return first


def compute_manifest(bus):
    """Return (on_bus, off_bus, not_boarded) lists of students for one bus.

    Odd number of counted taps = on the bus, even = off.
    not_boarded = on the roster, no accepted tap this route.
    wrong_bus = tapped on but not on the roster of the route running on this bus.
    transferred_at = still aboard when the route moved to another bus: counts as off.
    moved_to = a wrong-bus rider who scanned on another bus after their last tap
    here: no longer an issue. moved_off = they were still aboard here when they
    did, and it was before this route ended: counts as off ("Moved to Bus 4").
    """
    taps_by_student = counted_taps(bus["taps"])
    moved = bus["route"] and bus["route"].get("transferred_to")
    moved_at = bus["route"]["ended_at"] if moved else None
    ended_at = bus["route"]["ended_at"] if bus["route"] else None

    on_bus, off_bus = [], []
    for user_id, counted in taps_by_student.items():
        aboard = len(counted) % 2 == 1
        wrong_bus = bool(bus["roster"]) and user_id not in bus["roster"]
        elsewhere = moved_to(user_id, bus, counted[-1]["time"]) if wrong_bus else None
        # The "Got off" button's off tap: not a drop-off, and not tagged as an override.
        got_off = bool(counted[-1].get("got_off")) and not aboard
        student = {
            "user_id": user_id,
            "name": bus["roster"].get(user_id) or counted[-1]["name"],
            "taps": len(counted),
            "on_at": counted[0]["time"],
            "last_tap": counted[-1]["time"],
            "last_tap_shown": shown_time(counted[-1]),   # demo_shift.txt; driver page only
            "on_camera": clip_camera(counted[0], bus),
            "last_camera": clip_camera(counted[-1], bus),
            # True if that tap was the driver pressing Board/Unboard, not a card.
            "on_override": bool(counted[0].get("override")),
            "last_override": bool(counted[-1].get("override")) and not got_off,
            # Where the bus was at that tap (driver iPad GPS), or None.
            "on_loc": counted[0].get("loc"),
            "last_loc": counted[-1].get("loc"),
            "wrong_bus": wrong_bus,
            # Wrong-bus rider: "stayed" / "got_off" once someone answered, else None.
            "outcome": bus.get("wrong_bus_outcome", {}).get(user_id) if wrong_bus else None,
            "got_off": got_off,
            "moved_to": elsewhere["bus_name"] if elsewhere else None,
            "moved_at": elsewhere["time"] if elsewhere else None,
            "moved_off": bool(aboard and elsewhere and (ended_at is None or elsewhere["time"] <= ended_at)),
            # Still on the bus at the end, then someone pressed "Mark as dropped off":
            # the time they pressed it. Counts as off the bus.
            "marked_off": None if route_active(bus) else bus["resolved"].get(f"never_off:{user_id}"),
            "transferred_at": moved_at if aboard else None,
            # Still aboard when the route ended, but tapped on another bus since
            # (see rode_later): shown, not flagged.
            "rode_later": bool(aboard and bus["route"] and not moved
                               and rode_later(user_id, bus["route"]["ended_at"])),
        }
        if aboard and not student["marked_off"] and not student["transferred_at"] and not student["moved_off"]:
            on_bus.append(student)
        else:
            off_bus.append(student)

    not_boarded = [
        {"user_id": user_id, "name": name}
        for user_id, name in sorted(bus["roster"].items(), key=lambda item: item[1])
        if user_id not in taps_by_student
    ]
    return on_bus, off_bus, not_boarded


def list_flags(bus, on_bus, off_bus):
    """Unresolved things a dispatcher should look at: rejected scans, wrong-bus
    riders, and (once the route has ended) anyone who never tapped off.
    Returns [{"key", "title", "who", "time"}, ...], newest first.
    The keys match the ones the bus page sends to /resolve."""
    flags = []
    for event_id, a in bus["alerts"].items():
        if a.get("no_route"):
            flags.append({"key": f"alert:{event_id}", "title": "No route running",
                          "who": a["name"], "time": a["time"]})
        elif a["user_id"]:
            flags.append({"key": f"alert:{event_id}", "title": "Card rejected",
                          "who": a["name"], "time": a["time"]})
        else:
            # The card number is long and means nothing at a glance; the manager
            # page shows it behind a "See card number" button.
            flags.append({"key": f"alert:{event_id}", "title": "Unrecognized card",
                          "who": "Unknown card", "card": a["card"], "time": a["time"]})
    for s in on_bus + off_bus:
        if s["wrong_bus"] and not s["moved_to"]:   # scanned on another bus since: not an issue
            flags.append({"key": f"wrong_bus:{s['user_id']}", "title": "Wrong bus",
                          "who": s["name"], "time": s["on_at"]})
    if bus["route"] is not None and not route_active(bus):
        for s in on_bus:
            if not s["wrong_bus"] and not s["rode_later"]:
                flags.append({"key": f"never_off:{s['user_id']}", "title": "Never tapped off",
                              "who": s["name"], "time": s["on_at"]})
    flags = [f for f in flags if f["key"] not in bus["resolved"]]
    flags.sort(key=lambda f: f["time"], reverse=True)
    return flags


def count_flags(bus, on_bus, off_bus):
    return len(list_flags(bus, on_bus, off_bus))


# ------------------------------------------------------- student lookup ----

def current_routes():
    """Each bus's current route (running or ended, not yet replaced), in the
    same shape as an entry of state["past_routes"]."""
    routes = []
    for door_id, bus in state["buses"].items():
        if bus["route"] is None:
            continue
        routes.append({
            "door_id": door_id, "bus_name": bus["name"],
            "route_name": bus["route"].get("name"), "driver": bus["route"].get("driver"),
            "route_id": bus["route"].get("route_id"), "driver_id": bus["route"].get("driver_id"),
            "transferred_to": bus["route"].get("transferred_to"),
            "started_by": bus["route"].get("started_by"),
            "started_at": bus["route"]["started_at"], "ended_at": bus["route"]["ended_at"],
            "roster": bus["roster"], "taps": bus["taps"], "alerts": bus["alerts"],
            "resolved": bus["resolved"], "wrong_bus_outcome": bus["wrong_bus_outcome"],
            "driver_log": bus["driver_log"],
        })
    return routes


def student_rows(route, user_id):
    """What happened to one student on one route, as rows for the history table.

    Usually one row. A student who rode twice on one route gets two; a student
    with nothing to do with this route gets none.
    """
    base = {"door_id": route["door_id"], "bus_name": route["bus_name"],
            "route_name": route.get("route_name"), "route_started": route["started_at"],
            "route_ended": route["ended_at"],   # None = still running (row links to the live bus)
            "on": None, "off": None, "on_camera": None, "off_camera": None,
            "on_loc": None, "off_loc": None}
    bus = state["buses"].get(route["door_id"]) or {}
    assigned = user_id in route["roster"]
    resolved = route.get("resolved", {})   # routes saved before "Resolve" existed have none
    # Issues the driver dismissed on the driver page; the rest were the manager page.
    by_driver = {d["key"] for d in route.get("driver_log", []) if d["action"] == "dismiss"}
    rows = []

    taps = counted_taps(route["taps"]).get(user_id, [])
    for i in range(0, len(taps), 2):        # pairs: (on, off)
        on = taps[i]["time"]
        off = taps[i + 1]["time"] if i + 1 < len(taps) else None
        cameras = {"on_camera": clip_camera(taps[i], bus),
                   "off_camera": clip_camera(taps[i + 1], bus) if off else None,
                   # set by the driver page (Board / Unboard), not a card scan
                   "on_override": bool(taps[i].get("override")),
                   # the "Got off" button's tap isn't tagged (the outcome says it)
                   "off_override": bool(off and taps[i + 1].get("override") and not taps[i + 1].get("got_off")),
                   "on_loc": taps[i].get("loc"),
                   "off_loc": taps[i + 1].get("loc") if off else None}
        resolved_at = None
        later = False   # never tapped off here, but tapped on a bus after (see rode_later)
        # Who changed this ride by hand: "driver", "manager", or None (cards only).
        override = "driver" if cameras["on_override"] or cameras["off_override"] else None
        outcome = moved = None
        if route["roster"] and not assigned:
            status = "wrong_bus"
            resolved_at = resolved.get(f"wrong_bus:{user_id}")
            outcome = route.get("wrong_bus_outcome", {}).get(user_id)   # "stayed" / "got_off"
            # Scanned on another bus after this: no longer an issue (see moved_to).
            moved = moved_to(user_id, {"name": route["bus_name"]}, taps[-1]["time"])
            if moved:
                moved = moved["bus_name"]
        elif off is not None:
            status = "dropped_off"
        elif route["ended_at"] is None:
            status = "aboard"
        elif route.get("transferred_to"):
            status = "transferred"       # the route moved to another bus with them aboard
        else:
            status = "left_on_bus"
            later = rode_later(user_id, route["ended_at"])   # then not an issue any more
            resolved_at = resolved.get(f"never_off:{user_id}")
            if resolved_at:
                status = "dropped_off"   # marked as dropped off by hand; no off tap
                off = resolved_at        # ...so the Off column shows when
                override = "driver" if f"never_off:{user_id}" in by_driver else "manager"
                resolved_at = None       # shown as the Off time + tag, not "Resolved ..."
        rows.append({**base, **cameras, "on": on, "off": off, "status": status,
                     "resolved_at": resolved_at, "override": override, "rode_later": later,
                     "outcome": outcome, "moved_to": moved})

    for event_id, alert in route["alerts"].items():
        if alert["user_id"] == user_id:
            rows.append({**base, "on": alert["time"], "on_camera": clip_camera(alert, bus),
                         "on_loc": alert.get("loc"),
                         "status": "no_route" if alert.get("no_route") else "rejected",
                         "resolved_at": resolved.get(f"alert:{event_id}")})

    if not rows and assigned:
        rows.append({**base, "status": "not_boarded" if route["ended_at"] is None else "no_show"})
    return rows


def all_students():
    """Everyone we know about: every route's roster, plus anyone who has ever
    tapped. {user_id: {user_id, name, routes: [route names]}}. Drivers aren't students."""
    students = {}
    for route in state["routes"].values():
        for user_id, name in route["roster"].items():
            students.setdefault(user_id, {"user_id": user_id, "name": name, "routes": []})
            students[user_id]["routes"].append(route["name"])
    for route in state["past_routes"] + current_routes():
        for tap in list(route["taps"].values()) + list(route["alerts"].values()):
            user_id = tap.get("user_id")
            if user_id and user_id not in students and user_id not in state["drivers"]:
                students[user_id] = {"user_id": user_id, "name": tap.get("name") or user_id,
                                     "routes": []}
    return students


# ------------------------------------------------------ driver history ----

def drove(route, driver_id):
    """Did this driver drive this route (their card started it)? Routes saved
    before driver_id was stored only have the driver's name, so match on that.
    Routes started from a page have no driver and belong to nobody."""
    if "driver_id" in route:
        return route["driver_id"] == driver_id
    return route.get("driver") is not None and route["driver"] == state["drivers"][driver_id]["name"]


def run_issues(route):
    """Every issue on one route, resolved or not, newest first:
    [{key, kind, title, who, user_id, time, resolved_at}].
    kind: "wrong_bus", "card" (rejected / unknown card), or "never_off".
    Same issues as the bus page's Needs attention (list_flags), worked out as
    if nothing were resolved, then marked with when each one was."""
    as_bus = {"name": route["bus_name"], "taps": route["taps"], "alerts": route["alerts"],
              "roster": route["roster"], "resolved": {}, "camera_id": None,
              "route": {"ended_at": route["ended_at"], "transferred_to": route.get("transferred_to")}}
    on_bus, off_bus, _ = compute_manifest(as_bus)
    resolved = route.get("resolved", {})
    issues = []
    for flag in list_flags(as_bus, on_bus, off_bus):
        kind, ref = flag["key"].split(":", 1)
        if kind == "alert":
            kind, user_id = "card", route["alerts"][ref]["user_id"]
        else:
            user_id = ref
        issues.append({**flag, "kind": kind, "user_id": user_id,
                       "resolved_at": resolved.get(flag["key"])})
    return issues


def run_summary(route):
    """One row for a list of runs (a driver's page, a bus's history)."""
    riders = counted_taps(route["taps"])   # everyone who tapped on, wrong bus included
    return {"door_id": route["door_id"], "bus_name": route["bus_name"],
            "route_name": route.get("route_name"), "driver": route.get("driver"),
            "started_at": route["started_at"], "ended_at": route["ended_at"],
            "transferred_to": route.get("transferred_to"),
            "riders": len(riders), "issues": run_issues(route)}


def driver_runs(driver_id):
    """Every route this driver drove, newest first, for the Drivers page."""
    runs = [run_summary(route) for route in state["past_routes"] + current_routes()
            if drove(route, driver_id)]
    runs.sort(key=lambda r: r["started_at"], reverse=True)
    return runs


def find_run(door_id, started_at):
    """One run (a past route, or the bus's current one) by bus and start time, or None.
    A current route's taps/resolved are the bus's own dicts, so changing them changes the bus."""
    for route in state["past_routes"] + current_routes():
        if route["door_id"] == door_id and route["started_at"] == started_at:
            return route
    return None


def run_as_bus(route):
    """A saved run in the shape of state["buses"][...], so the bus page code can draw it."""
    bus = state["buses"].get(route["door_id"]) or {}
    return {"name": route["bus_name"],
            "route": {"name": route.get("route_name"), "driver": route.get("driver"),
                      "route_id": route.get("route_id"), "driver_id": route.get("driver_id"),
                      "started_at": route["started_at"], "ended_at": route["ended_at"],
                      "transferred_to": route.get("transferred_to"),
                      "started_by": route.get("started_by")},
            "roster": route["roster"], "taps": route["taps"], "alerts": route["alerts"],
            # Runs saved before Resolve / the driver page have neither. setdefault so a
            # Resolve on this page lands in the saved run.
            "resolved": route.setdefault("resolved", {}), "driver_log": route.get("driver_log", []),
            "wrong_bus_outcome": route.setdefault("wrong_bus_outcome", {}),
            "camera_id": bus.get("camera_id")}   # same clip fallback as the live page


# ---------------------------------------------------------- parent SMS ----

# ------------------------------------------------------ parent numbers ----
#
# parents.json = {"<user_id>": [{"phone": "+15551234567", "guardian": "Maria Reyes",
#                                "consent": "2026-12-03" or "earlier" or None}]}
# consent = the day someone read the consent script (SMS-POLICY.md) and the
# parent said yes. Only numbers with a consent get texts.
# - The CSV upload (Students page): consent None. Shown in the student page
#   header, never texted. The app has no way to turn texts on.
# - Texts on = consent set by hand in this file, after the verbal script. The old
#   format {"<user_id>": "+1..."} = numbers added that way before this existed,
#   so they keep getting texts (consent "earlier").
# Re-read every time, so edits to the file apply without a restart.

CSV_COLUMNS = ["user_id", "student_name", "route", "guardian_name", "phone"]


def load_parents():
    if not PARENTS_FILE.exists():
        return {}
    parents = json.loads(PARENTS_FILE.read_text())
    for user_id, numbers in parents.items():
        if isinstance(numbers, str):   # old format
            parents[user_id] = [{"phone": numbers, "guardian": "", "consent": "earlier"}]
    return parents


def save_parents(parents):
    tmp = PARENTS_FILE.with_suffix(".tmp")   # write then rename, so a crash can't leave half a file
    tmp.write_text(json.dumps(parents, indent=2))
    tmp.replace(PARENTS_FILE)


def parent_phones(user_id):
    """The numbers to text for this student: only those with a consent."""
    return [p["phone"] for p in load_parents().get(user_id, []) if p["consent"]]


def normalize_phone(text):
    """"(808) 555-0123", "808.555.0123", "1 808 555 0123" -> "+18085550123". Not a US number -> None."""
    digits = "".join(c for c in text if c.isdigit())
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    return "+1" + digits if len(digits) == 10 else None


def pretty_phone(phone):
    """"+18085550123" -> "(808) 555-0123". Used in the CSV, so Excel keeps it as text."""
    d = phone[2:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}"


def roster_students():
    """Every student on a route's roster: {user_id: {"name", "routes": [route names]}}."""
    students = {}
    for route in state["routes"].values():
        for user_id, name in route["roster"].items():
            students.setdefault(user_id, {"name": name, "routes": []})["routes"].append(route["name"])
    return students


def check_parent_csv(text):
    """Read an uploaded CSV and check every row against the roster.
    Returns (rows, error). error = the whole file is unusable (rows is then []).
    rows: [{"line", "user_id", "name", "guardian", "phone", "problem": None or why it's skipped}].
    Rows with no phone are left out: the template has one for every student."""
    try:
        reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))   # Excel puts a BOM at the start
        reader.fieldnames = [h.strip().lower() for h in reader.fieldnames or []]
        if "user_id" not in reader.fieldnames or "phone" not in reader.fieldnames:
            return [], "Invalid format. Use the template (Download template below)."   # no user_id/phone columns
        roster = roster_students()
        rows, seen = [], {}   # seen: (user_id, phone) -> the line it first appeared on
        for line, row in enumerate(reader, 2):   # line 1 = the column names
            get = lambda column: (row.get(column) or "").strip()
            user_id, raw_phone = get("user_id"), get("phone")
            if not raw_phone:
                continue
            phone = normalize_phone(raw_phone)
            # problem = short label for the Result column; detail = the full reason, on hover
            problem = detail = None
            if not user_id:
                problem, detail = "Missing ID", "The user_id column is empty."
            elif user_id not in roster:
                problem, detail = "Not on roster", "No student on any route's roster has this user_id."
            elif phone is None:
                problem, detail = "Invalid number", "Not a 10-digit US phone number, e.g. (123)456-7890."
            elif (user_id, phone) in seen:
                problem = "Duplicate"
                detail = f"Same number as line {seen[(user_id, phone)]} for this student: {pretty_phone(phone)}."
            seen.setdefault((user_id, phone), line)
            rows.append({"line": line, "user_id": user_id,
                         "name": roster[user_id]["name"] if user_id in roster else get("student_name"),
                         "guardian": get("guardian_name"), "phone": phone or raw_phone,
                         "problem": problem, "detail": detail})
        return rows, None
    except csv.Error as e:
        print(f"[parents] couldn't read the CSV: {e}")
        return [], "Invalid format. Use the template (Download template below)."


def merge_parents(rows):
    """parents.json after importing these rows, and a summary for the preview.
    Every number from an earlier upload (no consent) is replaced by the file's.
    Numbers with texts on are never touched: a new file can't silently remove
    someone who said yes. Marks each row "texts_on" if its number already has texts on."""
    old = load_parents()
    new = {user_id: [p for p in numbers if p["consent"]] for user_id, numbers in old.items()}
    texts_on = sum(len(numbers) for numbers in new.values())
    added = 0
    for r in rows:
        r["texts_on"] = False
        if r["problem"]:
            continue
        numbers = new.setdefault(r["user_id"], [])
        same = next((p for p in numbers if p["phone"] == r["phone"]), None)
        if same:   # already has texts on: keep it, maybe fill in the name
            r["texts_on"] = True
            same["guardian"] = r["guardian"] or same["guardian"]
        else:
            numbers.append({"phone": r["phone"], "guardian": r["guardian"], "consent": None})
            added += 1
    new = {user_id: numbers for user_id, numbers in new.items() if numbers}
    return new, {
        "added": added,
        "students": len({r["user_id"] for r in rows if not r["problem"]}),
        "problems": sum(1 for r in rows if r["problem"]),
        "replaced": sum(1 for numbers in old.values() for p in numbers if not p["consent"]),
        "kept_rows": sum(1 for r in rows if r["texts_on"]),   # in the file and already has texts on
        "texts_on_kept": texts_on,
    }



def tap_direction(bus, event_id, user_id):
    """"on" or "off" for this tap, or None if it doesn't count (a debounced double tap)."""
    counted = counted_taps(bus["taps"]).get(user_id, [])
    position = next((i for i, t in enumerate(counted, 1) if t is bus["taps"][event_id]), None)
    if position is None:
        return None
    return "on" if position % 2 == 1 else "off"


def tap_text(bus, event_id, user_id):
    """The first two lines of the parent text for this tap (blank line between),
    or None if the tap doesn't count (a debounced double tap):
        Ava Smith got picked up at 7:42 AM      (or "got dropped off at")

        Route 12 (Bus 1)
    send_parent_text adds "Near <address>" and "(marked by ...)", each after a blank line."""
    on_or_off = tap_direction(bus, event_id, user_id)
    if on_or_off is None:
        return None
    tap = bus["taps"][event_id]
    name = bus["roster"].get(user_id) or tap["name"]
    at = time.strftime("%-I:%M %p", time.localtime(tap["time"]))
    what = "picked up" if on_or_off == "on" else "dropped off"
    return f"{name} got {what} at {at}\n\n{route_label(bus)}"


def stamp_time(line):
    """Epoch seconds from a playlist line like #EXT-X-PROGRAM-DATE-TIME:2026-10-14T00:20:33+00:00"""
    return datetime.fromisoformat(line.split(":", 1)[1].replace("Z", "+00:00")).timestamp()


def playlist_end(playlist):
    """Epoch time the footage in a playlist runs until: the latest chunk's start
    + length. 0 if the playlist doesn't say (no chunks, or no start times)."""
    end = 0
    chunk_start = chunk_length = None
    for line in playlist.splitlines():
        if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            chunk_start = stamp_time(line)
        elif line.startswith("#EXTINF:"):          # e.g. #EXTINF:4.000,
            chunk_length = float(line[len("#EXTINF:"):].split(",")[0])
        elif line and not line.startswith("#"):    # the chunk's link: chunk done
            if chunk_start is not None and chunk_length is not None:
                end = max(end, chunk_start + chunk_length)
            chunk_start = chunk_length = None
    return end


async def download_footage(playlist, folder):
    """Download every piece a playlist links to (setup chunk, decryption key, video
    chunks) into `folder`, and write a copy of the playlist that points at those
    local files. Returns that copy's path. Raises if any piece fails.

    Why not let ffmpeg fetch them itself: Verkada lists the newest chunk a few
    seconds before it can be downloaded. ffmpeg quietly skips a chunk it can't get
    and still finishes, so we sent smeared or 0.1 s videos. Here a failed chunk
    means "not ready yet" and get_footage tries again."""
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    count = 0
    async with httpx.AsyncClient(timeout=20) as client:
        async def fetch(url, file_name):
            r = await client.get(url)
            if r.status_code != 200 or not r.content:
                raise RuntimeError(f"{file_name}: HTTP {r.status_code}")
            (folder / file_name).write_bytes(r.content)
            return file_name   # the playlist copy links to it by name, next to it

        for line in playlist.splitlines():
            if line.startswith("#") and 'URI="' in line:
                # The setup chunk (#EXT-X-MAP) or, for footage the camera has filed
                # away, the decryption key (#EXT-X-KEY). ffmpeg decrypts with the local copy.
                before, rest = line.split('URI="', 1)
                link, after = rest.split('"', 1)
                count += 1
                kind = "key" if line.startswith("#EXT-X-KEY") else "init.mp4"
                out.append(f'{before}URI="{await fetch(link, f"{count}-{kind}")}"{after}')
            elif line and not line.startswith("#"):   # a video chunk's link
                count += 1
                out.append(await fetch(line, f"{count}-chunk.m4s"))
            else:
                out.append(line)
    local = folder / "clip.m3u8"
    local.write_text("\n".join(out) + "\n")
    return local


async def get_footage(camera_id, start, end, folder):
    """Download Verkada's footage for start..end into `folder` as soon as all of it
    exists. Returns the local playlist's path, or None if there's no footage.
    First try MMS_FIRST_TRY s after `end`, then every MMS_RETRY_EVERY s, until the
    playlist reaches `end` and every chunk downloads. MMS_GIVE_UP s after `end`, one
    last try with whatever the playlist has (make_video then checks it's long enough)."""
    await asyncio.sleep(max(0, end + MMS_FIRST_TRY - time.time()))
    while True:
        giving_up = time.time() >= end + MMS_GIVE_UP
        try:
            playlist = await asyncio.to_thread(verkada_api.clip_playlist, state.get("org_id"),
                                               camera_id, start, end)
            if playlist_end(playlist) >= end or giving_up:
                local = await download_footage(playlist, folder)
                print(f"[mms] footage downloaded {int(time.time() - end)} s after the clip ended")
                return local
            print("[mms] footage doesn't reach the clip end yet")
        except Exception as e:
            print(f"[mms] footage not ready yet: {e}")
        if giving_up:
            return None
        await asyncio.sleep(MMS_RETRY_EVERY)


async def video_length(path):
    """Seconds of video in a file, by ffprobe. 0 if it can't tell."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, _ = await proc.communicate()
    try:
        return float(out.decode().strip())
    except ValueError:
        return 0


async def make_video(m3u8, start, length, video):
    """Make the small MP4 `video`: `length` s of footage from `start`, out of the
    local playlist from get_footage. Raises if ffmpeg fails or the result is
    shorter than MMS_MIN_SHARE of `length` (then the text goes alone)."""
    # The playlist starts at a 4 s chunk boundary, up to 4 s before `start`. Skip that bit.
    first = next((line for line in m3u8.read_text().splitlines()
                  if line.startswith("#EXT-X-PROGRAM-DATE-TIME:")), None)
    skip = max(0, start - stamp_time(first)) if first else 0

    # H.264 baseline (plays on every phone and the MMS gateways; Verkada's HEVC
    # doesn't), no sound. crf 23 = good quality; maxrate caps the size when the
    # picture is busy. faststart = the phone can start playing before it's all there.
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-loglevel", "error",
        "-protocol_whitelist", "file,crypto", "-allowed_extensions", "ALL",
        "-i", str(m3u8),
        "-ss", f"{skip:.2f}", "-t", str(length),
        "-vf", f"fps={MMS_FPS},scale={MMS_WIDTH}:-2:flags=lanczos", "-an",
        "-c:v", "libx264", "-preset", "slow", "-profile:v", "baseline", "-level", "3.1",
        "-pix_fmt", "yuv420p",
        "-crf", "23", "-maxrate", f"{MMS_MAX_KBPS}k", "-bufsize", f"{MMS_MAX_KBPS * 2}k",
        "-movflags", "+faststart", str(video),
        stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0 or not video.exists():
        video.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg made no video: {err.decode()[-300:]}")
    seconds = await video_length(video)
    if seconds < length * MMS_MIN_SHARE:
        video.unlink(missing_ok=True)
        raise RuntimeError(f"video is only {seconds:.1f} s of {length} s")
    print(f"[mms] made {video.name}: {seconds:.1f} s, {video.stat().st_size // 1024} KB")


def video_file_name(text):
    """The name the parent sees for the video, from the text's first line:
    "Ava Smith got picked up at 7:42 AM" -> "Ava-pickup.mp4" ("-dropoff" for off).
    Twilio's rules: 20 characters or fewer, only letters, numbers and hyphens."""
    first_line = text.split("\n")[0]
    what = "pickup" if " got picked up " in first_line else "dropoff"
    # "José" -> "Jose": NFKD splits "é" into "e" + an accent mark, then the
    # non-ASCII marks (and anything else not a plain letter/number) are dropped.
    # Letters that aren't a letter + accent ("ø", "ß", ...) get spelled out first.
    first_name = first_line.split(" ")[0]
    for letter, plain in {"ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE",
                          "ß": "ss", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D"}.items():
        first_name = first_name.replace(letter, plain)
    first_name = unicodedata.normalize("NFKD", first_name)
    first_name = "".join(c for c in first_name if c.isascii() and c.isalnum())
    first_name = first_name[:20 - len(f"-{what}.mp4")]   # cut a long name to fit
    return f"{first_name}-{what}.mp4" if first_name else f"Bus-{what}.mp4"


def keep_video(video):
    """Stop serving a sent video: move it to MMS_KEPT_DIR and keep only the last
    MMS_KEEP_LAST there (or delete it if MMS_KEEP_LAST is 0)."""
    if MMS_KEEP_LAST <= 0:
        video.unlink(missing_ok=True)
        return
    MMS_KEPT_DIR.mkdir(parents=True, exist_ok=True)
    video.replace(MMS_KEPT_DIR / video.name)
    kept = sorted(MMS_KEPT_DIR.glob("*.mp4"), key=lambda f: f.stat().st_mtime)
    for old in kept[:-MMS_KEEP_LAST]:
        old.unlink()


async def send_parent_text(phones, text, tap, camera_id, at, override):
    """Wait for the footage, make the video, send text + video as one MMS to each number.
    Runs after the webhook / driver button has replied, so it never slows a tap.
    If the video can't be made, the text goes out alone: the parent still hears.
    `text` is from tap_text. Adds a "Near <address>" line if the tap's address has
    arrived by then, and for a driver Board/Unboard a last "(marked by Dana Lee)"
    line, or "(marked by the driver)" if pressed on this Mac (no one signed in).
    Blank line between every line."""
    video = None
    if camera_id and state.get("org_id") and PUBLIC_URL:
        before, after = MMS_OVERRIDE if override else MMS_TAP
        name = secrets.token_urlsafe(16)   # random, so nobody can guess the video's URL
        parts = MMS_DIR / f"{name}-parts"  # the downloaded chunks, deleted once the video is made
        try:
            m3u8 = await get_footage(camera_id, at - before, at + after, parts)
            if not m3u8:
                raise RuntimeError("Verkada never returned the footage")
            video = MMS_DIR / f"{name}.mp4"
            mms_file_names[video.name] = video_file_name(text)
            await make_video(m3u8, at - before, before + after, video)
        except Exception as e:
            print(f"[mms] no video, sending text only: {e}")
            video = None
        finally:
            shutil.rmtree(parts, ignore_errors=True)
    else:
        print("[mms] no video (no camera, org_id or PUBLIC_URL), sending text only")

    # Address only, no coordinates or map link: that's what a parent can read.
    while not (tap.get("loc") or {}).get("address") and time.time() < at + SMS_WAIT_FOR_ADDRESS:
        await asyncio.sleep(1)
    address = (tap.get("loc") or {}).get("address")
    if address:
        text = f"{text}\n\nNear {address}"
    if tap.get("by_name"):
        text = f"{text}\n\n(marked by {tap['by_name']})"   # the signed-in driver
    elif tap.get("override"):
        text = f"{text}\n\n(marked by the driver)"

    for to in phones:
        await send_sms(to, text, f"{PUBLIC_URL}/mms/{video.name}" if video else None)
    if video:
        await asyncio.sleep(MMS_KEEP)
        keep_video(video)
        mms_file_names.pop(video.name, None)


async def send_sms(to, body, media_url=None):
    """Send one text through Twilio, with a video if media_url is given
    (Twilio downloads it from that URL while sending)."""
    if not SMS_ENABLED:
        print(f"[sms off] to {to}: {body}" + (f"  video: {media_url}" if media_url else ""))
        return
    sid = os.environ["TWILIO_ACCOUNT_SID"]
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    data = {"To": to, "From": os.environ["TWILIO_FROM"], "Body": body}
    if media_url:
        data["MediaUrl"] = media_url
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(url, auth=(sid, os.environ["TWILIO_AUTH_TOKEN"]), data=data)
        if r.status_code >= 300:
            print(f"[sms] Twilio said {r.status_code}: {r.text}")
        else:
            print(f"[sms] sent to {to}: {body}")
    except Exception as e:
        print(f"[sms] failed: {e}")


# --------------------------------------------------------------- helix ----
# Issues posted to Verkada Helix as events on the bus camera, so admins can get
# Command alerts on them (Alerts -> Helix alert on the event type -> users/group).
# One event type per issue, so each alert is just "All events" on that type.
# The types are made on first use and their ids kept in state["helix_types"]
# (delete that key if a type is deleted in Command). No camera = skipped.
# A Helix failure is printed and never affects the app.

HELIX_TYPES = {"wrong_bus": "Wrong bus", "left_on_bus": "Left on bus"}


async def send_helix(kind, camera_id, at, attributes):
    """Post one Helix event. kind = a key of HELIX_TYPES; attributes = always the
    same keys for a kind (they become the event type's schema the first time)."""
    if not camera_id:
        print(f"[helix] {kind} for {attributes.get('student')}: no camera, skipped")
        return
    try:
        uid = state.setdefault("helix_types", {}).get(kind)
        if not uid:
            uid = await asyncio.to_thread(verkada_api.helix_event_type, HELIX_TYPES[kind], list(attributes))
            state["helix_types"][kind] = uid
            save_state()
        await asyncio.to_thread(verkada_api.post_helix_event, uid, camera_id, at, attributes)
        print(f"[helix] {HELIX_TYPES[kind]}: {attributes}")
    except Exception as e:
        print(f"[helix] {kind} failed: {e}")


def helix_left_on_bus(bus, background):
    """Right after a route ends: one "Left on bus" event per student still aboard
    (the same students the bus page flags "Never tapped off"), at the end time."""
    on_bus, off_bus, _ = compute_manifest(bus)
    for flag in list_flags(bus, on_bus, off_bus):
        if flag["key"].startswith("never_off:"):
            background.add_task(send_helix, "left_on_bus", bus.get("camera_id"), bus["route"]["ended_at"],
                                {"student": flag["who"], "route": bus["route"].get("name") or "",
                                 "bus": bus["name"]})


# ------------------------------------------------------------- webhook ----

def signature_ok(raw_body, header):
    """Verkada-Signature is "<timestamp>|<hex hmac>". Signed bytes are body|timestamp."""
    if not header or "|" not in header:
        return False
    ts, sig = header.split("|", 1)
    if not ts.isdigit() or abs(time.time() - int(ts)) > MAX_SIGNATURE_AGE:
        return False
    expected = hmac.new(SECRET.encode(), raw_body + b"|" + ts.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


app = FastAPI()


# -------------------------------------------------------- who's asking ----
#
# ngrok forwards every path to this app, so anyone with the public URL could
# reach it. ngrok adds an X-Forwarded-For header to everything it forwards;
# the browser on this Mac (localhost:8000) doesn't send one. So:
#   - from this Mac: everything, no PIN, except the driver page, which asks
#     for a PIN here too (2026-12-08).
#   - through ngrok: the webhook, parent-text videos, and the driver page
#     (which needs a driver signed in with their PIN). Everything else: 403.
# Only safe while uvicorn listens on 127.0.0.1 (the default). Never run it
# with --host 0.0.0.0, or anyone on the Wi-Fi gets in without the header.

SESSION_COOKIE = "driver_session"
WRONG_PIN_DELAY = 1      # seconds; slows down guessing PINs, without locking anyone out


def through_ngrok(request):
    return "x-forwarded-for" in request.headers


def is_driver_page(path):
    """/driver or /driver/<door_id>: just driver.html, no data in it, so no sign-in
    needed (it shows the PIN screen). /driver/buses and /driver/mine are data."""
    parts = path.strip("/").split("/")
    return parts[0] == "driver" and len(parts) <= 2 and parts[-1] not in ("buses", "mine")


def driver_can_use(driver_id, door_id):
    """May this signed-in driver see / act on this bus? Only if the bus's route (running,
    or the one that just ended there, so they can still see its issues) is theirs:
    started with their card, or their route started by the manager."""
    route = (state["buses"].get(door_id) or {}).get("route")
    if not route:
        return False
    my_route = (state["drivers"].get(driver_id) or {}).get("route_id")
    return route.get("driver_id") == driver_id or (my_route and route.get("route_id") == my_route)


def signed_in_driver(request):
    """The driver_id behind this request's session cookie, or None (no cookie, unknown, expired)."""
    session = state["sessions"].get(request.cookies.get(SESSION_COOKIE, ""))
    if session and session["expires"] > time.time():
        return session["driver_id"]
    return None


@app.middleware("http")
async def mac_only(request: Request, call_next):
    """Runs before every endpoint. Sets request.state.driver_id = the signed-in
    driver (None from this Mac), for driver_log."""
    request.state.driver_id = None
    path = request.url.path
    local = not through_ngrok(request)
    # Their own protection: the webhook signature, the PIN, the video's random name.
    if path in ("/webhook", "/driver/login") or path.startswith("/mms/") or is_driver_page(path):
        return await call_next(request)
    # The driver page's data and live updates: signed-in drivers only, on this Mac too
    # (2026-12-08), so the Mac's driver page works like the iPad's. Photos and the bus
    # picture stay open on this Mac, since the manager page uses them.
    if path.startswith("/driver/") or (not local and (path.startswith("/photo/") or path == "/bus.png")):
        request.state.driver_id = signed_in_driver(request)
        if request.state.driver_id is None:
            return JSONResponse({"error": "Sign in with your PIN"}, status_code=401)
        # A driver sees only their own bus: no bus list, no other bus's data or buttons.
        part = urllib.parse.unquote(path.split("/")[2]) if path.startswith("/driver/") else None
        if part == "buses" or (part not in (None, "mine", "logout")
                               and not driver_can_use(request.state.driver_id, part)):
            return JSONResponse({"error": "Not your bus"}, status_code=403)
        return await call_next(request)
    if local:
        return await call_next(request)   # the manager page and its data: this Mac only
    return JSONResponse({"error": "Only from the Mac running the app"}, status_code=403)


@app.post("/driver/login")
async def driver_login(request: Request):
    """The driver page's PIN screen. Body: {"pin": "1234"} (their Verkada Access PIN).
    Right PIN: a random token in a cookie, valid until midnight. Any driver can then
    use any bus (a breakdown means driving another one)."""
    try:
        pin = str((await request.json()).get("pin") or "")
    except (json.JSONDecodeError, AttributeError):
        pin = ""
    driver_id = next((d for d, info in state["drivers"].items()
                      if pin and info.get("pin") and hmac.compare_digest(info["pin"], pin)), None)
    if driver_id is None:
        await asyncio.sleep(WRONG_PIN_DELAY)
        return JSONResponse({"error": "Wrong PIN"}, status_code=401)

    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    expires = int(midnight.timestamp())
    token = secrets.token_urlsafe(32)
    # Forget yesterday's sessions while we're here.
    state["sessions"] = {t: s for t, s in state["sessions"].items() if s["expires"] > time.time()}
    state["sessions"][token] = {"driver_id": driver_id, "expires": expires}
    save_state()
    name = state["drivers"][driver_id]["name"]
    print(f"[driver] {name} signed in")
    response = JSONResponse({"ok": True, "name": name})
    # httponly: page scripts can't read it. secure: only sent over https (ngrok is).
    response.set_cookie(SESSION_COOKIE, token, max_age=expires - int(time.time()), path="/",
                        httponly=True, secure=through_ngrok(request), samesite="strict")
    return response


@app.post("/driver/logout")
async def driver_logout(request: Request):
    """The driver page's Sign out button: forget this session and its cookie."""
    if state["sessions"].pop(request.cookies.get(SESSION_COOKIE, ""), None):
        save_state()
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@app.post("/webhook")
async def webhook(request: Request, background: BackgroundTasks):
    raw = await request.body()
    if not signature_ok(raw, request.headers.get("verkada-signature")):
        return JSONResponse({"error": "bad signature"}, status_code=403)

    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError:
        return JSONResponse({"error": "not json"}, status_code=400)
    data = envelope.get("data") or {}

    # The streaming API needs our org_id; the webhook is the easiest place to learn it.
    # (fake_tap.py sends org_id None, so fake taps never overwrite it.)
    if envelope.get("org_id") and state.get("org_id") != envelope["org_id"]:
        state["org_id"] = envelope["org_id"]
        save_state()

    # Everything we don't use gets a 200 so Verkada doesn't retry it.
    kind = data.get("notification_type")
    if kind not in BOARDING_EVENTS and kind not in REJECTED_EVENTS:
        return {"ok": True, "ignored": kind}

    door_id = data.get("door_id")
    if not door_id:
        return {"ok": True, "ignored": "no door_id"}
    if door_id in hidden_doors():
        return {"ok": True, "ignored": "hidden door"}

    # A door we haven't seen yet becomes a bus, named from the webhook.
    if door_id not in state["buses"]:
        door_name = (data.get("door_info") or {}).get("name") or door_id
        state["buses"][door_id] = new_bus(door_name)
        save_state()
    bus = state["buses"][door_id]

    # The camera linked to this door in Command (door settings -> cameras).
    # null until one is linked. Kept on the bus too, as the fallback for clips.
    camera_info = (data.get("door_info") or {}).get("camera_info") or {}
    camera_id = camera_info.get("inside_camera_id")
    if camera_id and bus.get("camera_id") != camera_id:
        bus["camera_id"] = camera_id
        save_state()

    user = data.get("user_info") or {}
    tap_time = data.get("created")
    event_id = data.get("event_id")
    if not event_id or tap_time is None:
        return {"ok": True, "ignored": "missing event_id or created"}

    # A driver's card starts or ends their route. Never counted as a rider.
    if kind in BOARDING_EVENTS and user.get("user_id") in state["drivers"]:
        return driver_tap(door_id, bus, user["user_id"], event_id, tap_time, camera_id, background)

    # Not en route: ignore every non-driver scan (accepted or rejected). No alert,
    # nothing to resolve, nothing shown.
    if not route_active(bus):
        return {"ok": True, "ignored": "no route running"}
    if tap_time < bus["route"]["started_at"]:
        return {"ok": True, "ignored": "tap before route started"}

    # Rejected tap: record an alert. user_id is None for a card assigned to nobody.
    # Every student can open every bus, so this is almost always an unknown card.
    if kind in REJECTED_EVENTS:
        if event_id in bus["alerts"]:          # Verkada retried
            return {"ok": True}
        bus["alerts"][event_id] = {
            "user_id": user.get("user_id"),
            "name": user.get("name"),
            "card": data.get("input_value"),
            "time": tap_time,
            "camera_id": camera_id,
        }
        save_state()
        print(f"[alert] {bus['name']}: rejected tap user_id={user.get('user_id')} time={tap_time}")
        notify(door_id, {"kind": "rejected", "event_id": event_id,
                         "user_id": user.get("user_id"), "name": user.get("name"), "time": tap_time,
                         "assigned": assigned_routes(user["user_id"]) if user.get("user_id") else []})
        return {"ok": True}

    # Accepted tap. Keyed by event_id, so the same tap delivered twice only counts once.
    if not user.get("user_id"):
        return {"ok": True, "ignored": "accepted tap with no user_id"}
    already_seen = event_id in bus["taps"]   # Verkada retried; don't text twice
    previous = bus["taps"].get(event_id) or {}
    bus["taps"][data["event_id"]] = {
        "user_id": user["user_id"],
        "name": user.get("name") or "(no name)",
        "time": tap_time,
        "camera_id": camera_id,
    }
    # Demo video only (demo_shift.txt). A retry keeps the shown time the first delivery got.
    shown = previous.get("shown_time") if already_seen else (tap_time + demo_shift() if demo_shift() else None)
    if shown is not None:
        bus["taps"][event_id]["shown_time"] = shown
    save_state()
    print(f"[tap] {bus['name']}: user_id={user['user_id']} time={tap_time}")

    # Tell the driver page. A retry or a debounced double tap only refreshes
    # the list; a counted tap also shows the big name + photo.
    direction = tap_direction(bus, data["event_id"], user["user_id"])
    if direction and not already_seen:
        notify(door_id, {"kind": direction, "event_id": event_id, "user_id": user["user_id"],
                         "name": bus["roster"].get(user["user_id"]) or user.get("name") or "(no name)",
                         "time": shown_time(bus["taps"][event_id]), "route": bus["route"].get("name"),
                         "wrong_bus": bool(bus["roster"]) and user["user_id"] not in bus["roster"],
                         "assigned": assigned_routes(user["user_id"])})
    else:
        notify(door_id, {"kind": "changed"})

    # Wrong bus: one Helix event, on the student's first boarding of this route only.
    wrong_bus = bool(bus["roster"]) and user["user_id"] not in bus["roster"]
    if (wrong_bus and direction == "on" and not already_seen
            and len(counted_taps(bus["taps"])[user["user_id"]]) == 1):
        background.add_task(send_helix, "wrong_bus", clip_camera(bus["taps"][event_id], bus), tap_time,
                            {"student": user.get("name") or "(no name)",
                             "route": bus["route"].get("name") or "", "bus": bus["name"],
                             "assigned_route": ", ".join(assigned_routes(user["user_id"])) or "None"})

    # A wrong-bus rider on another bus's current route: that alert just cleared
    # itself (see moved_to), so its driver page redraws now, not in 30 s.
    for other_id, other in state["buses"].items():
        if (other_id != door_id and other["roster"] and user["user_id"] not in other["roster"]
                and user["user_id"] in {t["user_id"] for t in other["taps"].values()}):
            notify(other_id, {"kind": "changed"})

    phones = parent_phones(user["user_id"])
    text = tap_text(bus, data["event_id"], user["user_id"])
    if phones and text and not already_seen:
        tap = bus["taps"][data["event_id"]]
        background.add_task(send_parent_text, phones, text, tap, clip_camera(tap, bus), tap_time, False)
    return {"ok": True}


def driver_tap(door_id, bus, driver_id, event_id, tap_time, camera_id, background):
    """A driver tapped their card on this bus. Returns the webhook reply.

    - Their route is running on this bus: end it.
    - Nothing running here: start their route here (moving it off another bus
      if it's still running there, see begin_route).
    - Someone else's route is running here: change nothing, tell the iPad.
    """
    driver = state["drivers"][driver_id]
    route = bus["route"] or {}
    pop_up = {"user_id": driver_id, "name": driver["name"], "time": tap_time + demo_shift()}

    # Verkada retried a tap we already acted on, or the driver tapped twice.
    if event_id in (route.get("start_event"), route.get("end_event")):
        return {"ok": True, "ignored": "driver tap already handled"}
    # Only a change this driver's card made counts; a route ended from a page doesn't.
    if route_active(bus):
        last_change, by_card = route.get("started_at"), route.get("start_event")
    else:
        last_change, by_card = route.get("ended_at"), route.get("end_event")
    if (by_card and route.get("driver_id") == driver_id
            and abs(tap_time - last_change) < DRIVER_DEBOUNCE):
        return {"ok": True, "ignored": "driver double tap"}

    log = {"time": int(time.time()), "user_id": driver_id, "name": driver["name"], "camera_id": camera_id}

    if route_active(bus):
        if route.get("route_id") != driver["route_id"]:
            print(f"[driver] {driver['name']} tapped {bus['name']}, but {route.get('name')} is running there")
            notify(door_id, {**pop_up, "kind": "driver_blocked",
                             "reason": f"{route.get('name') or 'Another route'} is running on this bus. End it first."})
            return {"ok": True, "ignored": "another route is running"}
        route["ended_at"] = log["time"]
        route["end_event"] = event_id
        bus["driver_log"].append({**log, "action": "end_route"})
        save_state()
        print(f"[route] {route.get('name')} ended on {bus['name']} by {driver['name']}")
        # The open issues go with it, so the iPad can show them before the driver walks away.
        on_bus, off_bus, _ = compute_manifest(bus)
        notify(door_id, {**pop_up, "kind": "route_ended", "route": route.get("name"),
                         "issues": list_flags(bus, on_bus, off_bus)})
        helix_left_on_bus(bus, background)
        return {"ok": True}

    if driver["route_id"] not in state["routes"]:
        print(f"[driver] {driver['name']} has no route")
        notify(door_id, {**pop_up, "kind": "driver_blocked",
                         "reason": "No route assigned. Add this driver to a Route group in Command."})
        return {"ok": True, "ignored": "driver has no route"}

    moved_from = begin_route(door_id, driver["route_id"], driver_id, event_id)
    bus["driver_log"].append({**log, "action": "start_route"})
    save_state()
    notify(door_id, {**pop_up, "kind": "route_started", "route": bus["route"]["name"],
                     "moved_from": moved_from})
    # The driver's iPad may be waiting on "Tap your card" (see /driver/mine): open this bus.
    notify(f"driver:{driver_id}", {"kind": "route_started", "door_id": door_id})
    return {"ok": True}


# ---------------------------------------------------------- page + api ----

@app.get("/mms/{name}")
async def mms_video(name: str):
    """A parent-text video, for Twilio to fetch. Only reachable by its random name,
    and deleted MMS_KEEP after sending."""
    path = MMS_DIR / name
    if not name.endswith(".mp4") or path.parent != MMS_DIR or not path.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    # Content-Disposition = the file name the parent's phone shows (Twilio's
    # docs; without it the phone says "video_1.mp4").
    file_name = mms_file_names.get(name, "Bus-video.mp4")
    return FileResponse(path, media_type="video/mp4",
                        headers={"Content-Disposition": f'inline; filename="{file_name}"'})


# Videos left over from a restart mid-send are never needed again.
# (kept/ stays: those are the last few sent, for comparing.)
for leftover in MMS_DIR.glob("*") if MMS_DIR.exists() else []:
    if leftover.is_file():
        leftover.unlink()
    elif leftover != MMS_KEPT_DIR:
        shutil.rmtree(leftover, ignore_errors=True)   # chunks from a half-made video


@app.get("/")
async def page():
    return FileResponse(HERE / "index.html")


@app.get("/bus.png")
async def bus_picture():
    return FileResponse(HERE / "bus.png")


@app.get("/buses")
async def buses():
    """One summary line per bus, for the overview."""
    summary = []
    for door_id, bus in state["buses"].items():
        on_bus, off_bus, not_boarded = compute_manifest(bus)
        summary.append({
            "door_id": door_id,
            "name": bus["name"],
            "route": bus["route"],
            "roster": len(bus["roster"]),
            "on_bus": len(on_bus),
            "off_bus": len(off_bus),
            "not_boarded": len(not_boarded),
            # roster students only (no wrong-bus riders), for the progress bar
            "roster_on": sum(1 for s in on_bus if not s["wrong_bus"]),
            "roster_off": sum(1 for s in off_bus if not s["wrong_bus"]),
            # Wrong-bus riders who stayed on (or aren't answered yet); ones who got off
            # or scanned on another bus don't count. Amber part of the bar.
            "wrong_on": sum(1 for s in on_bus + off_bus
                            if s["wrong_bus"] and not (s["got_off"] or s["outcome"] == "got_off" or s["moved_to"])),
            "flags": count_flags(bus, on_bus, off_bus),
            "issues": list_flags(bus, on_bus, off_bus),   # for the hover preview
        })
    summary.sort(key=lambda b: b["name"])
    return summary


@app.get("/bus/{door_id}")
async def bus_manifest(door_id: str):
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    return manifest(door_id, bus)


@app.get("/bus/{door_id}/runs")
async def bus_runs(door_id: str):
    """A bus's history page: its name and every run on it, newest first."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    runs = [run_summary(r) for r in state["past_routes"] + current_routes() if r["door_id"] == door_id]
    runs.sort(key=lambda r: r["started_at"], reverse=True)
    return {"door_id": door_id, "name": bus["name"], "runs": runs}


@app.get("/run/{door_id}/{started_at}")
async def run_manifest(door_id: str, started_at: int):
    """One past run, in the same shape as /bus/<door_id>, so the bus page can draw it."""
    route = find_run(door_id, started_at)
    if route is None:
        return JSONResponse({"error": "no such run"}, status_code=404)
    return manifest(door_id, run_as_bus(route))


@app.post("/run/{door_id}/{started_at}/resolve")
async def resolve_run(door_id: str, started_at: int, request: Request):
    """Resolve on a past run's page. Same body as /bus/<door_id>/resolve, saved into that run."""
    route = find_run(door_id, started_at)
    if route is None:
        return JSONResponse({"error": "no such run"}, status_code=404)
    body = await request.json()
    key = body.get("key")
    if not key:
        return JSONResponse({"error": "missing key"}, status_code=400)
    bus = run_as_bus(route)   # shares the run's resolved / wrong_bus_outcome dicts
    if key in bus["resolved"]:
        return {"ok": True}
    error = resolve_wrong_bus(bus, key, body.get("outcome"), f"manager-{len(bus['taps'])}")
    if error:
        return JSONResponse({"error": error}, status_code=400)
    bus["resolved"][key] = int(time.time())
    save_state()
    notify(door_id, {"kind": "changed"})   # in case it's the bus's current route
    return {"ok": True}


def manifest(door_id, bus):
    """Everything the bus page draws, for a live bus or a saved run (run_as_bus)."""
    on_bus, off_bus, not_boarded = compute_manifest(bus)
    # Copies with "assigned" added, so the page can say "assigned to Bus 3",
    # and the event_id, which the page needs for the alert's resolve key.
    alerts = [
        {**a, "event_id": event_id,
         "assigned": assigned_routes(a["user_id"]) if a["user_id"] else [],
         "camera_id": clip_camera(a, bus)}
        for event_id, a in sorted(bus["alerts"].items(), key=lambda item: item[1]["time"], reverse=True)
    ]
    # Whose photo goes in the header. Older runs only saved the driver's name, so match on that.
    route = bus["route"] or {}
    driver_id = route.get("driver_id")
    if driver_id is None and route.get("driver"):
        driver_id = next((d for d, info in state["drivers"].items() if info["name"] == route["driver"]), None)
    return {
        "door_id": door_id,
        "name": bus["name"],
        "route": bus["route"],
        "roster": [{"user_id": u, "name": n} for u, n in bus["roster"].items()],
        "on_bus": on_bus,
        "off_bus": off_bus,
        "not_boarded": not_boarded,
        "alerts": alerts,
        "resolved": bus["resolved"],
        "wrong_bus_outcome": bus["wrong_bus_outcome"],
        "driver_log": bus["driver_log"],
        "flags": count_flags(bus, on_bus, off_bus),
        "driver_id": driver_id,
    }


def resolve_wrong_bus(bus, key, outcome, tap_key, by_name=None):
    """Resolving a "wrong_bus:<user_id>" key needs an answer: "stayed" (they're
    allowed to ride) or "got_off" (they walked off to find their own bus).
    Saves it in bus["wrong_bus_outcome"]. Got off while the route is running and
    they still count aboard = an off tap here, so the headcount drops. It's
    marked override (skips the debounce) and got_off, and sends no parent text:
    it isn't a drop-off. Other keys: nothing to do.
    Returns an error message (nothing saved), or None."""
    if not key.startswith("wrong_bus:"):
        return None
    if outcome not in ("stayed", "got_off"):
        return "Pick Stayed on or Got off."
    user_id = key.split(":", 1)[1]
    bus["wrong_bus_outcome"][user_id] = outcome
    if outcome == "got_off" and route_active(bus):
        on_bus, _, _ = compute_manifest(bus)
        s = next((s for s in on_bus if s["user_id"] == user_id), None)
        if s:
            bus["taps"][tap_key] = {"user_id": user_id, "name": s["name"], "time": int(time.time()),
                                    "camera_id": bus.get("camera_id"), "override": True,
                                    "got_off": True, "by_name": by_name}
    return None


@app.post("/bus/{door_id}/resolve")
async def resolve(door_id: str, request: Request):
    """Mark one "Needs attention" issue as dealt with. Body: {"key": "..."}
    (see the "resolved" comment at the top), plus "outcome" for a wrong-bus key
    (see resolve_wrong_bus). Kept with the route for the record."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    body = await request.json()
    key = body.get("key")
    if not key:
        return JSONResponse({"error": "missing key"}, status_code=400)
    if key in bus["resolved"]:
        return {"ok": True}   # already done (double click, or another page got there first)
    error = resolve_wrong_bus(bus, key, body.get("outcome"), f"manager-{len(bus['taps'])}")
    if error:
        return JSONResponse({"error": error}, status_code=400)
    bus["resolved"][key] = int(time.time())
    save_state()
    notify(door_id, {"kind": "changed"})
    return {"ok": True}


@app.get("/students")
async def students():
    """Everyone, for the search box: [{user_id, name, routes: [route names]}]."""
    return sorted(all_students().values(), key=lambda s: s["name"])


@app.get("/student/{user_id}")
async def student(user_id: str):
    """One student's assigned routes, where they are now, and every past ride."""
    info = all_students().get(user_id)
    if info is None:
        return JSONResponse({"error": "no such student"}, status_code=404)

    now_rows = []
    for route in current_routes():
        if route["ended_at"] is None:
            now_rows += student_rows(route, user_id)
    # On some bus (even the wrong one)? Then that's where they are; drop the
    # "not boarded" row for their own route's bus.
    if any(r["status"] != "not_boarded" for r in now_rows):
        now_rows = [r for r in now_rows if r["status"] != "not_boarded"]

    history = []
    for route in state["past_routes"] + current_routes():
        history += student_rows(route, user_id)
    history.sort(key=lambda r: (r["route_started"], r["on"] or 0), reverse=True)

    return {
        "user_id": user_id,
        "name": info["name"],
        "routes": info["routes"],
        # Most important first: a student aboard somewhere beats "not boarded" elsewhere.
        "now": sorted(now_rows, key=lambda r: r["status"] != "aboard"),
        "history": history,
        "parents": load_parents().get(user_id, []),
    }


# Parent numbers. Mac only (the mac_only middleware 403s all of these over ngrok).

@app.get("/parents/template.csv")
async def parents_template():
    """Every roster student, for filling in parent numbers: one row per number
    on file, or one blank row. Upload it back with /parents/import."""
    parents = load_parents()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for user_id, s in sorted(roster_students().items(), key=lambda item: item[1]["name"]):
        for p in parents.get(user_id) or [{"phone": None, "guardian": ""}]:
            writer.writerow([user_id, s["name"], "; ".join(s["routes"]), p["guardian"],
                             pretty_phone(p["phone"]) if p["phone"] else ""])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="parent-numbers.csv"'})


@app.post("/parents/preview")
async def parents_preview(request: Request):
    """Body: the CSV file's text. What saving it would do; changes nothing."""
    rows, error = check_parent_csv((await request.body()).decode("utf-8", errors="replace"))
    if error:
        return JSONResponse({"error": error}, status_code=400)
    _, summary = merge_parents(rows)
    return {"rows": rows, **summary}


@app.post("/parents/import")
async def parents_import(request: Request):
    """Body: the same CSV text the preview had. Saves it (see merge_parents)."""
    rows, error = check_parent_csv((await request.body()).decode("utf-8", errors="replace"))
    if error:
        return JSONResponse({"error": error}, status_code=400)
    parents, summary = merge_parents(rows)
    save_parents(parents)
    print(f"[parents] imported {summary['added']} numbers for {summary['students']} students")
    return summary


# The manager page's Drivers tab. Not under /driver/: that's the driver portal,
# which signed-in drivers can reach over ngrok. Never send the PIN.

@app.get("/drivers")
async def drivers():
    """Every driver, real and fake, for the driver cards:
    [{user_id, name, route_name, last_run, today, issues_today}].
    last_run = their newest run or None; today = runs started today (this Mac's
    date), oldest first; issues_today = unresolved issues on today's runs only.
    Runs are {started_at, ended_at, bus_name, door_id, route_name}."""
    keys = ("started_at", "ended_at", "bus_name", "door_id", "route_name")
    today = datetime.now().date()
    out = []
    for driver_id, info in state["drivers"].items():
        runs = driver_runs(driver_id)
        route = state["routes"].get(info.get("route_id")) or {}
        last = runs[0] if runs else None
        todays_runs = [r for r in reversed(runs)
                       if datetime.fromtimestamp(r["started_at"]).date() == today]
        issues_today = sum(1 for r in todays_runs for i in r["issues"] if not i["resolved_at"])
        out.append({"user_id": driver_id, "name": info["name"], "route_name": route.get("name"),
                    "last_run": last and {k: last[k] for k in keys},
                    "today": [{k: r[k] for k in keys} for r in todays_runs],
                    "issues_today": issues_today})
    # Driving now first, then most recently driven, then never driven (A–Z).
    def order(d):
        last = d["last_run"]
        driving = last is not None and last["ended_at"] is None
        return (not driving, -(last["started_at"] if last else 0), d["name"])
    return sorted(out, key=order)


@app.get("/drivers/{driver_id}")
async def driver_history(driver_id: str):
    """One driver: name, assigned route, and every run they drove, newest first."""
    info = state["drivers"].get(driver_id)
    if info is None:
        return JSONResponse({"error": "no such driver"}, status_code=404)
    route = state["routes"].get(info.get("route_id")) or {}
    return {"user_id": driver_id, "name": info["name"], "route_name": route.get("name"),
            "runs": driver_runs(driver_id)}


# ------------------------------------------------------------- reports ----
#
# The Reports tab (#reports). Two lists, each filtered the same way:
#   Trips  = one row per student per route run (rode, absent, wrong bus, ...)
#   Routes = one row per route run
# /reports/<kind> sends the rows for the table, /reports/<kind>.csv the same
# rows as a download, so the CSV is exactly what's on screen.
# Mac only: mac_only 403s these over ngrok.
#
# Filters (query string, all optional):
#   range  = "1h", "24h", "7d", "30d", "1y" (REPORT_RANGES), "custom" with
#            start / end = "YYYY-MM-DD", or "all" (default; the per-page Export buttons)
#   bus = door_id · route = route_id · driver = driver_id
#   result = a status below, or "open" (unresolved issues) · q = part of a student's name
#   student = user_id (the student page's Export)

# status (from student_rows) -> words. Same as STATUS in index.html.
TRIP_RESULTS = {
    "dropped_off": "Dropped off", "aboard": "Aboard", "not_boarded": "Not boarded yet",
    "no_show": "Absent", "left_on_bus": "Never tapped off", "transferred": "Transferred",
    "wrong_bus": "Wrong bus", "rejected": "Rejected scan", "no_route": "Scan, no route running",
    "unknown_card": "Unknown card",
}
ISSUE_STATUSES = ("left_on_bus", "wrong_bus", "rejected", "no_route", "unknown_card")
SCAN_ONLY = ("rejected", "no_route", "unknown_card")   # a scan, not a ride: no Boarded time


def report_filters(request):
    f = {k: request.query_params.get(k, "").strip()
         for k in ("range", "start", "end", "bus", "route", "driver", "result", "q", "student")}
    f["range"] = f["range"] or "all"
    return f


# Time range choices, same as Command's: a rolling window back from now, in seconds.
REPORT_RANGES = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "1y": 365 * 86400}


def report_window(f):
    """The Time range filter as (from, to) timestamps; None = no limit.
    Custom = whole days on this Mac's calendar, any distance back."""
    if f["range"] in REPORT_RANGES:
        return time.time() - REPORT_RANGES[f["range"]], None
    if f["range"] == "custom":
        def day(text, extra):
            try:
                return (datetime.strptime(text, "%Y-%m-%d") + timedelta(days=extra)).timestamp()
            except ValueError:
                return None     # blank or half-typed: no limit on that side
        return day(f["start"], 0), day(f["end"], 1)
    return None, None


def report_runs(f):
    """Runs (finished and in progress) that pass the time / bus / route / driver filters, newest first.
    A run is in the time range if anything happened on it in the range: its start,
    a scan, or its end. So "Past hour" includes a route that started 2 hours ago with
    a tap 10 minutes ago, but not one left running for days with nothing new on it."""
    start, end = report_window(f)
    route_name = (state["routes"].get(f["route"]) or {}).get("name")
    runs = []
    for run in state["past_routes"] + current_routes():
        last = max([run["started_at"], run["ended_at"] or 0]
                   + [t["time"] for t in list(run["taps"].values()) + list(run["alerts"].values())])
        if (start and last < start) or (end and run["started_at"] >= end):
            continue
        if f["bus"] and run["door_id"] != f["bus"]:
            continue
        # Some saved runs only have the route's name, not its id.
        if f["route"] and run.get("route_id") != f["route"] and not (route_name and run.get("route_name") == route_name):
            continue
        if f["driver"] and (f["driver"] not in state["drivers"] or not drove(run, f["driver"])):
            continue
        runs.append((last, run))
    runs.sort(key=lambda lr: lr[0], reverse=True)   # most recent activity first
    return [run for last, run in runs]


def trip_rows(run):
    """Every trip on one run, A–Z: one row per student (riders, wrong-bus riders,
    absent students, rejected scans; see student_rows, the same rows as the student
    page's History), plus one per unknown card."""
    names = {a["user_id"]: a["name"] for a in run["alerts"].values() if a["user_id"]}
    names.update({t["user_id"]: t["name"] for t in run["taps"].values()})
    names.update(run["roster"])
    rows = []
    for user_id in set(names) - set(state["drivers"]):
        for r in student_rows(run, user_id):
            rows.append(trip(run, r, user_id, names[user_id] or user_id))
    for event_id, alert in run["alerts"].items():
        if not alert["user_id"]:
            rows.append(trip(run, {"status": "unknown_card", "on": alert["time"],
                                   "resolved_at": run.get("resolved", {}).get(f"alert:{event_id}")},
                             None, "Unknown card"))
    rows.sort(key=lambda t: t["student"])
    return rows


def trip(run, r, user_id, name):
    """One row of the Trips report."""
    status = r["status"]
    notes = []
    if status in SCAN_ONLY:
        notes.append(f"Scanned at {time.strftime('%-I:%M %p', time.localtime(r['on']))}")
    if status == "transferred":
        notes.append(f"Moved to {run.get('transferred_to')}")
    if r.get("rode_later"):
        notes.append("Tapped on another bus later")
    if r.get("outcome"):
        notes.append({"stayed": "Stayed on", "got_off": "Got off"}[r["outcome"]])
    if r.get("moved_to"):
        notes.append(f"Then scanned on {r['moved_to']}")
    return {"door_id": run["door_id"], "run_started": run["started_at"], "run_ended": run["ended_at"],
            "route_name": run.get("route_name"), "bus_name": run["bus_name"], "driver": run.get("driver"),
            "user_id": user_id, "student": name, "status": status,
            "on": None if status in SCAN_ONLY else r.get("on"), "off": r.get("off"),
            "on_loc": r.get("on_loc"), "off_loc": r.get("off_loc"),
            "override": r.get("override"), "resolved_at": r.get("resolved_at"),
            "open_issue": (status in ISSUE_STATUSES and not r.get("resolved_at")
                           and not r.get("rode_later") and not r.get("moved_to")),
            "notes": "; ".join(notes),
            # For sorting: the trip's latest scan; absent students (no scans) use the run's end/start.
            "last": max(r.get("off") or 0, r.get("on") or 0) or run["ended_at"] or run["started_at"]}


def report_trips(f):
    rows = [t for run in report_runs(f) for t in trip_rows(run)]
    if f["student"]:
        rows = [t for t in rows if t["user_id"] == f["student"]]
    if f["q"]:
        rows = [t for t in rows if f["q"].lower() in t["student"].lower()]
    if f["result"] == "open":
        rows = [t for t in rows if t["open_issue"]]
    elif f["result"] == "rejected":   # old "no route running" scans are rejected scans too
        rows = [t for t in rows if t["status"] in ("rejected", "no_route")]
    elif f["result"]:
        rows = [t for t in rows if t["status"] == f["result"]]
    rows.sort(key=lambda t: t["last"], reverse=True)   # most recent scan first (ties stay A–Z)
    return rows


def report_routes(f):
    """One row per run: run_summary (riders, issues) plus roster size, absent count, who started it."""
    rows = []
    for run in report_runs(f):
        riders = counted_taps(run["taps"])
        scanned = {a["user_id"] for a in run["alerts"].values()}
        rows.append({**run_summary(run), "started_by": run.get("started_by") or "card",
                     "on_roster": len(run["roster"]),
                     # Only once the route is over; until then they're "not boarded yet".
                     "absent": None if run["ended_at"] is None else
                               sum(1 for u in run["roster"] if u not in riders and u not in scanned)})
    return rows


def report_time(t, run_started):
    """"3:41 PM", with the date if it's not the run's day (marked off the next morning)."""
    if not t:
        return ""
    when = datetime.fromtimestamp(t)
    text = when.strftime("%-I:%M %p")
    if when.date() != datetime.fromtimestamp(run_started).date():
        text = when.strftime("%b %-d, ") + text
    return text


def loc_text(loc):
    """The address for a CSV cell; the coordinates if the lookup failed; "" if no location."""
    if not loc:
        return ""
    return loc.get("address") or f"{loc['lat']:.5f}, {loc['lng']:.5f}"


def report_csv(kind, f, rows):
    """The rows as a CSV download, named after the filter that narrows it most."""
    out = io.StringIO()
    writer = csv.writer(out)
    if kind == "trips":
        writer.writerow(["Date", "AM/PM", "Route", "Bus", "Driver", "Student", "User ID", "Board time",
                         "Drop-off time", "Boarding location", "Drop-off location", "Result", "Changed by",
                         "Resolved", "Notes"])
        for t in rows:
            start = t["run_started"]
            writer.writerow([time.strftime("%Y-%m-%d", time.localtime(start)),
                             "AM" if time.localtime(start).tm_hour < 12 else "PM",
                             t["route_name"] or "", t["bus_name"], t["driver"] or "", t["student"],
                             t["user_id"] or "", report_time(t["on"], start), report_time(t["off"], start),
                             loc_text(t["on_loc"]), loc_text(t["off_loc"]),
                             TRIP_RESULTS[t["status"]], (t["override"] or "").capitalize(),
                             report_time(t["resolved_at"], start), t["notes"]])
    else:
        writer.writerow(["Date", "AM/PM", "Route", "Bus", "Driver", "Started", "Ended", "Started by",
                         "Riders", "On roster", "Absent", "Wrong bus", "Card problems",
                         "Never tapped off", "Open issues", "Transferred to"])
        for r in rows:
            start = r["started_at"]
            kinds = [i["kind"] for i in r["issues"]]
            writer.writerow([time.strftime("%Y-%m-%d", time.localtime(start)),
                             "AM" if time.localtime(start).tm_hour < 12 else "PM",
                             r["route_name"] or "", r["bus_name"], r["driver"] or "",
                             report_time(start, start), report_time(r["ended_at"], start) or "Running",
                             "Manager" if r["started_by"] == "manager" else "Driver card",
                             r["riders"], r["on_roster"], "" if r["absent"] is None else r["absent"],
                             kinds.count("wrong_bus"), kinds.count("card"), kinds.count("never_off"),
                             sum(1 for i in r["issues"] if not i["resolved_at"]), r["transferred_to"] or ""])

    label = ((all_students().get(f["student"]) or {}).get("name")
             or (state["drivers"].get(f["driver"]) or {}).get("name")
             or (state["buses"].get(f["bus"]) or {}).get("name")
             or (state["routes"].get(f["route"]) or {}).get("name") or "all")
    slug = "-".join("".join(c if c.isalnum() else " " for c in label.lower()).split())
    name = f"{kind}-{slug}-{datetime.now().strftime('%Y%m%d-%H%M')}.csv"
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/reports/options")
async def report_options():
    """What the filter menus list: [{id, name}] for buses, routes and drivers, A–Z."""
    def pick(items):
        return sorted(({"id": k, "name": v["name"]} for k, v in items), key=lambda o: o["name"])
    return {"buses": pick(state["buses"].items()), "routes": pick(state["routes"].items()),
            "drivers": pick(state["drivers"].items())}


@app.get("/reports/trips")
async def report_trips_json(request: Request):
    return report_trips(report_filters(request))


@app.get("/reports/trips.csv")
async def report_trips_csv(request: Request):
    f = report_filters(request)
    return report_csv("trips", f, report_trips(f))


@app.get("/reports/routes")
async def report_routes_json(request: Request):
    return report_routes(report_filters(request))


@app.get("/reports/routes.csv")
async def report_routes_csv(request: Request):
    f = report_filters(request)
    return report_csv("routes", f, report_routes(f))


# Clip length. Nothing is stored (footage is streamed from Verkada on each
# click), so a longer clip only means a slightly longer wait right after a scan.
# Verkada's stream comes in 4 s chunks, so playback can run up to ~3 s longer.
CLIP_BEFORE = 5   # seconds of footage before the scan
CLIP_AFTER = 5    # ...and after it. 10 s total.


@app.get("/clip/stream")
async def clip_stream(camera_id: str, at: int):
    """What the player needs for the clip around a scan: the playlist to load
    (served by /clip/playlist.m3u8 below), and `ready_in`, the seconds until the
    end of the clip has actually happened, so a click right after a scan waits.
    """
    if not state.get("org_id"):
        return JSONResponse({"error": "Don't know the org_id yet. Tap a real card once "
                                      "so the webhook tells us."}, status_code=409)
    end = at + CLIP_AFTER
    # +2 s of slack for the camera to finish writing the last bit.
    return {"url": f"/clip/playlist.m3u8?camera_id={camera_id}&at={at}",
            "ready_in": max(0, end + 2 - int(time.time()))}


@app.get("/clip/playlist.m3u8")
async def clip_playlist(camera_id: str, at: int):
    """Verkada's playlist for the clip, trimmed (see verkada_api.clip_playlist).
    The video chunks it lists are still fetched by the browser straight from Verkada."""
    try:
        text = await asyncio.to_thread(verkada_api.clip_playlist, state.get("org_id"),
                                       camera_id, at - CLIP_BEFORE, at + CLIP_AFTER)
    except Exception as e:
        print(f"[clip] playlist failed: {e}")
        return JSONResponse({"error": str(e)}, status_code=502)
    return Response(text, media_type="application/vnd.apple.mpegurl")


@app.get("/clip")
async def clip(camera_id: str, at: int):
    """"Open in Command": send the browser to Command's video player at the scan.
    Asked for only when someone clicks, so webhooks stay fast."""
    try:
        url = await asyncio.to_thread(verkada_api.footage_link, camera_id, at - CLIP_BEFORE)
    except Exception as e:
        print(f"[clip] failed: {e}")
        return JSONResponse({"error": str(e)}, status_code=502)
    return RedirectResponse(url)


@app.post("/demo/history")
async def demo_history(request: Request):
    """`simulate.py history` posts made-up past routes here.
    Replaces any made-up history from an earlier run; real routes are kept."""
    routes = await request.json()
    for route in routes:
        route["demo"] = True
    real = [r for r in state["past_routes"] if not r.get("demo")]
    state["past_routes"] = sorted(real + routes, key=lambda r: r["started_at"])
    save_state()
    return {"ok": True, "routes": len(routes)}


@app.get("/routes")
async def routes():
    """Every route, for simulate.py and the manager page's Start route picker:
    [{route_id, name, roster: {user_id: name}, drivers: [names], driver_ids: [user_ids],
      running_on: bus name or None}]."""
    out = []
    for route_id, route in state["routes"].items():
        running_on = next((b["name"] for b in state["buses"].values()
                           if route_active(b) and b["route"].get("route_id") == route_id), None)
        driver_ids = [u for u, d in state["drivers"].items() if d["route_id"] == route_id]
        out.append({"route_id": route_id, "name": route["name"], "roster": route["roster"],
                    "drivers": [state["drivers"][u]["name"] for u in driver_ids],
                    "driver_ids": driver_ids, "running_on": running_on})
    return sorted(out, key=lambda r: r["name"])


@app.post("/bus/{door_id}/route/start")
async def start_route(door_id: str, request: Request):
    """Start a route without a driver card: the manager page's Start route (the driver
    forgot their card and radioed in), and simulate.py. Mac only (mac_only blocks ngrok);
    drivers can't start routes from the iPad. Body: {"route_id": "...", "driver_id": "...",
    "as_card": true}. driver_id is optional: missing = the route's driver (first one in
    its group). as_card: simulate.py, so its runs look card-started."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    route_id = body.get("route_id")
    if route_id not in state["routes"]:
        return JSONResponse({"error": "Pick a route first."}, status_code=400)
    if route_active(bus):
        return JSONResponse({"error": f"{bus['route'].get('name') or 'A route'} is still running "
                                      "on this bus. End it first."}, status_code=409)
    route_drivers = [d for d, info in state["drivers"].items() if info.get("route_id") == route_id]
    driver_id = body.get("driver_id")
    if driver_id not in state["drivers"]:
        driver_id = route_drivers[0] if route_drivers else None
    begin_route(door_id, route_id, driver_id,
                started_by="card" if body.get("as_card") else "manager")
    notify(door_id, {"kind": "changed"})
    # The route's drivers may be on "Tap your card" (see /driver/mine): open this bus.
    for d in set(route_drivers + ([driver_id] if driver_id else [])):
        notify(f"driver:{d}", {"kind": "route_started", "door_id": door_id})
    return {"ok": True}


@app.post("/bus/{door_id}/route/end")
async def end_route(door_id: str, background: BackgroundTasks):
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    if route_active(bus):
        bus["route"]["ended_at"] = int(time.time())
        save_state()
        notify(door_id, {"kind": "changed"})
        helix_left_on_bus(bus, background)
    return {"ok": True}


def is_uuid(text):
    try:
        uuid.UUID(text)
        return True
    except ValueError:
        return False


@app.post("/roster/refresh")
async def refresh_roster(photos_for: str = "everyone"):
    # photos_for=drivers (curl -X POST "http://localhost:8000/roster/refresh?photos_for=drivers")
    # loads the whole roster but only downloads the drivers' photos: seconds
    # instead of minutes. Everyone else's saved photo is left as is.
    # The API calls take a few seconds. Run them on a worker thread so webhooks
    # keep being answered meanwhile; fetch_command only returns data and never
    # touches `state`, so there's nothing to lock.
    try:
        fetched = await asyncio.to_thread(verkada_api.fetch_command)
    except Exception as e:
        print(f"[roster] refresh failed: {e}")
        return JSONResponse({"error": str(e)}, status_code=502)

    # Back on the main thread: merge. Taps, alerts and routes are kept.
    hidden = hidden_doors()
    for door_id, name in fetched["buses"].items():
        if door_id in hidden:
            continue
        bus = state["buses"].setdefault(door_id, new_bus(name))
        if name != door_id:                  # keep a webhook name if the API gave none
            bus["name"] = name
    fake = load_fake()                       # made-up routes stay
    state["routes"] = {**fetched["routes"], **fake["routes"]}
    state["drivers"] = {**fetched["drivers"], **fake["drivers"]}
    # A running route gets its new roster now (a student added in Command mid-route).
    for bus in state["buses"].values():
        if route_active(bus) and bus["route"].get("route_id") in state["routes"]:
            bus["roster"] = dict(state["routes"][bus["route"]["route_id"]]["roster"])
    save_state()
    for door_id in state["buses"]:
        notify(door_id, {"kind": "changed"})
    counts = {"buses": len(fetched["buses"]), "routes": len(fetched["routes"]),
              "drivers": len(fetched["drivers"]), "no_pin": drivers_without_pin()}

    # Profile photos, saved as photos/<user_id>.jpg. A failure here (e.g. the
    # API key can't read photos) doesn't undo the roster; the page says so.
    # Who: every route's students and every driver from Command, plus anyone
    # on no route who has tapped (wrong bus, rejected), so they have a face too.
    # Not every user in the org: a district has thousands of staff cards.
    user_ids = set(fetched["drivers"])
    if photos_for != "drivers":
        user_ids |= {u for route in fetched["routes"].values() for u in route["roster"]}
        user_ids |= {u for u, s in all_students().items() if not s["routes"]}
    # Only real Command ids (UUIDs). Old fake runs used ids like "fake-student-001",
    # which Verkada rejects with a 400.
    user_ids = {u for u in user_ids if is_uuid(u)}
    try:
        photos, failed = await asyncio.to_thread(verkada_api.fetch_photos, sorted(user_ids))
    except Exception as e:
        print(f"[photos] refresh failed: {e}")
        return {"ok": True, **counts, "photo_error": str(e)}
    PHOTOS.mkdir(exist_ok=True)
    for user_id in user_ids:
        path = PHOTOS / f"{user_id}.jpg"
        if user_id in photos:
            path.write_bytes(photos[user_id])
        elif user_id not in failed:
            path.unlink(missing_ok=True)     # photo removed in Command (a failed one keeps its old file)
    result = {"ok": True, **counts, "photos": len(photos)}
    if failed:
        result["photo_error"] = f"{len(failed)} couldn't be downloaded (see the terminal)"
    return result


def drivers_without_pin():
    """Names of drivers with no Access PIN in Command: they can't sign in to the driver page."""
    return sorted(d["name"] for d in state["drivers"].values() if not d.get("pin"))


@app.get("/roster/no-pin")
async def no_pin():
    """For the manager page's "drivers have no PIN" pop-up. Names only, never PINs."""
    return {"names": drivers_without_pin()}


@app.get("/photos")
async def photo_list():
    """{user_id: version} for everyone with a saved photo. The version (file
    time) goes in the image URL, so a new photo isn't hidden by the browser cache."""
    if not PHOTOS.exists():
        return {}
    return {p.stem: int(p.stat().st_mtime) for p in PHOTOS.glob("*.jpg")}


@app.get("/photo/{user_id}")
async def photo(user_id: str):
    path = PHOTOS / f"{user_id}.jpg"
    if not path.is_file():
        return JSONResponse({"error": "no photo"}, status_code=404)
    # Cached for a day: the page polls every 2 s and would re-fetch otherwise.
    return FileResponse(path, headers={"Cache-Control": "max-age=86400"})


# --------------------------------------------------------- driver page ----
#
# driver.html, on the bus's iPad. Only ever uses endpoints under /driver/
# (plus /photo and /bus.png). Over ngrok, those need a driver signed in with
# their PIN (see mac_only above); everything else is refused.
#
# Live updates are pushed, not polled: the page keeps one /driver/<bus>/events
# connection open (server-sent events) and the server writes a line to it
# whenever something happens on that bus. Over ngrok that's one request per
# page load instead of one every 2 s, and the scan shows up instantly.

listeners = {}   # {door_id: [asyncio.Queue, ...]}, one queue per open driver page


def signed_in(request):
    """(driver_id, name) of the driver signed in on this page, set by mac_only.
    (None, None) when the button was pressed on this Mac."""
    driver_id = request.state.driver_id
    return driver_id, (state["drivers"].get(driver_id) or {}).get("name")


def notify(door_id, event):
    """Push an event to every driver page open on this bus.
    door_id = "driver:<user_id>" instead: that driver's page waiting for their card tap.
    A scan, shown big on screen:
      {"kind": "on" | "off" | "rejected" | "no_route", ...}             a student / card
      {"kind": "route_started" | "route_ended" | "driver_blocked", ...}  a driver's card
    {"kind": "changed"} = something else changed, just reload the list."""
    for queue in listeners.get(door_id, []):
        queue.put_nowait(event)


@app.get("/driver")
async def driver_page_pick():
    return FileResponse(HERE / "driver.html")


@app.get("/driver/buses")
async def driver_buses(request: Request):
    """For the bus picker, this Mac only (mac_only refuses drivers: they see only their
    own bus): {"buses": [{door_id, name}]}."""
    buses = sorted(({"door_id": d, "name": b["name"]} for d, b in state["buses"].items()),
                   key=lambda b: b["name"])
    return {"buses": buses}


def drivers_bus(driver_id):
    """door_id of the bus this driver's route is running on right now, or None.
    Their card started it, or someone started their route by hand."""
    route_id = (state["drivers"].get(driver_id) or {}).get("route_id")
    for door_id, bus in state["buses"].items():
        if route_active(bus) and (bus["route"].get("driver_id") == driver_id
                                  or (route_id and bus["route"].get("route_id") == route_id)):
            return door_id
    return None


@app.get("/driver/mine")
async def driver_mine(request: Request):
    """After the PIN: which bus to open. {"door_id": ... or None, "name": driver's name}.
    On this Mac nobody is signed in, so name is None and the page shows the bus picker.
    Declared before /driver/{door_id}, so "mine" isn't taken for a door_id."""
    driver_id, name = signed_in(request)
    return {"door_id": drivers_bus(driver_id) if driver_id else None, "name": name}


@app.get("/driver/mine/events")
async def driver_mine_events(request: Request):
    """The "Tap your card" screen waits here: one event when the driver's card starts their route."""
    driver_id = signed_in(request)[0]
    if driver_id is None:
        return JSONResponse({"error": "Sign in with your PIN"}, status_code=401)
    return event_stream(f"driver:{driver_id}")


@app.get("/driver/{door_id}")
async def driver_page(door_id: str):
    return FileResponse(HERE / "driver.html")


@app.get("/driver/{door_id}/state")
async def driver_state(door_id: str, request: Request):
    """Everything the driver page draws: every student with their status, and the open issues."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    on_bus, off_bus, not_boarded = compute_manifest(bus)

    # A wrong-bus rider who got off (answered "Got off", or scanned on another bus)
    # never really rode: left off the list entirely. Same rule as the manager page.
    def got_off(s):
        return s["wrong_bus"] and (s["got_off"] or s["outcome"] == "got_off" or s["moved_to"])

    students = []
    # outcome: wrong-bus rider's "stayed" (None if not answered or not wrong bus).
    for s in on_bus:
        if got_off(s):
            continue
        students.append({"user_id": s["user_id"], "name": s["name"], "status": "aboard",
                         "since": s["last_tap_shown"], "override": s["last_override"], "wrong_bus": s["wrong_bus"],
                         "outcome": s["outcome"]})
    for s in off_bus:
        if got_off(s):
            continue
        students.append({"user_id": s["user_id"], "name": s["name"],
                         "status": "transferred" if s["transferred_at"] else "dropped_off",
                         "since": s["transferred_at"] or s["marked_off"] or s["last_tap_shown"],
                         "override": s["last_override"], "wrong_bus": s["wrong_bus"],
                         "outcome": s["outcome"]})
    for s in not_boarded:
        students.append({"user_id": s["user_id"], "name": s["name"], "status": "not_boarded",
                         "since": None, "override": False, "wrong_bus": False})
    students.sort(key=lambda s: s["name"])

    times = [t["time"] for t in bus["taps"].values() if not t.get("override")]
    times += [a["time"] for a in bus["alerts"].values()]
    return {
        "door_id": door_id,
        "name": bus["name"],
        "route": bus["route"],
        "students": students,
        "issues": list_flags(bus, on_bus, off_bus),
        "last_scan": max(times) if times else None,
        "signed_in_as": signed_in(request)[1],   # for the Sign out button; None on this Mac
        # Everyone's photo versions (same as /photos), so a wrong-bus rider has a face
        # too, and the page needs one request per update instead of two.
        "photos": await photo_list(),
    }


@app.get("/driver/{door_id}/events")
async def driver_events(door_id: str):
    """Server-sent events: one line per event, "data: {...json...}", for as long
    as the page stays open. A comment line every 15 s keeps the connection
    from being closed as idle (ngrok, iPad). The browser reconnects by itself."""
    return event_stream(door_id)


def event_stream(key):
    """The open connection behind /driver/<bus>/events and /driver/mine/events.
    key = a door_id, or "driver:<user_id>"; notify(key, ...) writes to it."""
    queue = asyncio.Queue()
    listeners.setdefault(key, []).append(queue)

    async def stream():
        try:
            yield ": connected\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": still here\n\n"
        finally:   # page closed: stop sending to it
            listeners[key].remove(queue)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@app.post("/driver/{door_id}/override")
async def driver_override(door_id: str, request: Request, background: BackgroundTasks):
    """The driver boards or unboards a student by hand. Body: {"user_id", "action": "board" | "unboard"}.

    Saved as an extra tap marked "override", so the usual on/off toggle does
    the rest, and logged in driver_log with the door camera, for the clip.
    """
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    if not route_active(bus):
        return JSONResponse({"error": "No route running. Start the route first."}, status_code=409)
    body = await request.json()
    user_id, action = body.get("user_id"), body.get("action")
    if action not in ("board", "unboard"):
        return JSONResponse({"error": "action must be board or unboard"}, status_code=400)

    on_bus, off_bus, not_boarded = compute_manifest(bus)
    everyone = {s["user_id"]: s["name"] for s in on_bus + off_bus + not_boarded}
    if user_id not in everyone:
        return JSONResponse({"error": "not on this bus"}, status_code=404)
    aboard = any(s["user_id"] == user_id for s in on_bus)
    # Checked here, not just on the page: two quick presses (or a page that's
    # a moment out of date) mustn't toggle the student twice.
    if action == "board" and aboard:
        return JSONResponse({"error": f"{everyone[user_id]} is already aboard"}, status_code=409)
    if action == "unboard" and not aboard:
        return JSONResponse({"error": f"{everyone[user_id]} isn't aboard"}, status_code=409)

    now = int(time.time())
    by, by_name = signed_in(request)
    tap_key = f"driver-{len(bus['driver_log'])}"
    bus["taps"][tap_key] = {
        "user_id": user_id, "name": everyone[user_id], "time": now,
        "camera_id": bus.get("camera_id"), "override": True, "by_name": by_name,
    }
    if demo_shift():
        bus["taps"][tap_key]["shown_time"] = now + demo_shift()
    loc = clean_loc(body.get("loc"))   # the page sends its GPS fix with the button press
    if loc:
        bus["taps"][tap_key]["loc"] = loc
        background.add_task(add_address, bus["taps"][tap_key])
    bus["driver_log"].append({"action": action, "time": now, "user_id": user_id,
                              "name": everyone[user_id], "camera_id": bus.get("camera_id"),
                              "by": by, "by_name": by_name})
    save_state()
    print(f"[driver] {bus['name']}: {action} {everyone[user_id]}")
    notify(door_id, {"kind": "changed"})

    phones = parent_phones(user_id)
    text = tap_text(bus, tap_key, user_id)
    if phones and text:
        background.add_task(send_parent_text, phones, text, bus["taps"][tap_key],
                            bus.get("camera_id"), now, True)
    return {"ok": True}


# ------------------------------------------------------------ location ----
# The bus has no GPS we can read, so the driver iPad's location stands in.
# The page keeps its latest GPS fix in memory (watchPosition, no network).
# When a scan arrives on the events stream, it POSTs that fix here with the
# scan's event_id, and we save it on the tap. One request per scan.

LOC_MAX_DELAY = 30   # seconds after the tap; later than that, the bus may have moved


def clean_loc(loc):
    """{"lat", "lng", "acc"} from what a page sent, or None if it doesn't look like a location."""
    try:
        lat, lng = float(loc["lat"]), float(loc["lng"])
        acc = round(float(loc.get("acc") or 0))
    except (TypeError, KeyError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return {"lat": round(lat, 6), "lng": round(lng, 6), "acc": acc}


# Address for a location: OpenStreetMap's free reverse geocoder (Nominatim).
# No key. Their rules: at most 1 request a second, and a User-Agent naming the app.
# Kids at one stop share an address, so lookups are cached by spot (~10 m).
GEOCODE_URL = "https://nominatim.openstreetmap.org/reverse"
GEOCODE_HEADERS = {"User-Agent": "Bus-Ridership MVP (github.com/colepa/Bus-Ridership)"}
addresses = {}                # {(lat, lng) rounded to 4 places: "1234 Kapiolani Blvd, Honolulu"}
geocode_lock = asyncio.Lock()   # one lookup at a time...
last_geocode = 0.0              # ...at least 1 s apart


async def address_for(lat, lng):
    """"1234 Kapiolani Blvd, Honolulu" for a spot, or None if the lookup fails."""
    global last_geocode
    spot = (round(lat, 4), round(lng, 4))
    async with geocode_lock:
        if spot in addresses:
            return addresses[spot]
        await asyncio.sleep(max(0, last_geocode + 1 - time.time()))
        last_geocode = time.time()
        try:
            async with httpx.AsyncClient(timeout=10, headers=GEOCODE_HEADERS) as client:
                r = await client.get(GEOCODE_URL, params={"lat": lat, "lon": lng, "format": "jsonv2",
                                                          "zoom": 18, "addressdetails": 1})
            r.raise_for_status()
            parts = r.json().get("address") or {}
        except (httpx.HTTPError, ValueError) as e:
            print(f"[gps] address lookup failed: {e}")
            return None
        street = " ".join(p for p in (parts.get("house_number"), parts.get("road")) if p)
        town = (parts.get("city") or parts.get("town") or parts.get("village")
                or parts.get("suburb") or parts.get("county"))
        address = ", ".join(p for p in (street, town) if p) or None
        addresses[spot] = address
        return address


async def add_address(record):
    """Background task: look up the address for a tap's location and save it on the tap."""
    loc = record["loc"]
    address = await address_for(loc["lat"], loc["lng"])
    if address:
        loc["address"] = address
        save_state()
        print(f"[gps] {record.get('name') or 'unknown card'}: {address}")


@app.post("/driver/{door_id}/location")
async def driver_location(door_id: str, request: Request, background: BackgroundTasks):
    """Where the bus was for one scan. Body: {"event_id", "lat", "lng", "acc"}.
    First one wins (two pages open on one bus send twice). Too late = ignored:
    the iPad was offline and only just heard about the scan."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    body = await request.json()
    event_id = body.get("event_id")
    record = bus["taps"].get(event_id) or bus["alerts"].get(event_id)
    loc = clean_loc(body)
    if record is None or loc is None:
        return {"ok": True, "ignored": "unknown scan or bad location"}
    if "loc" in record:
        return {"ok": True, "ignored": "already has a location"}
    if time.time() - record["time"] > LOC_MAX_DELAY:
        return {"ok": True, "ignored": "too late"}
    record["loc"] = loc
    save_state()
    background.add_task(add_address, record)   # after the reply; the page shows it on its next refresh
    return {"ok": True}


@app.post("/driver/{door_id}/dismiss")
async def driver_dismiss(door_id: str, request: Request):
    """The driver dismisses one open issue. Body: {"key": "..."}, plus "outcome"
    for a wrong-bus key, same as /bus/<door_id>/resolve. Same effect, plus a
    driver_log entry with the clip."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    body = await request.json()
    key, outcome = body.get("key"), body.get("outcome")
    on_bus, off_bus, _ = compute_manifest(bus)
    issue = next((f for f in list_flags(bus, on_bus, off_bus) if f["key"] == key), None)
    if issue is None:
        return JSONResponse({"error": "That issue is already resolved."}, status_code=409)

    by, by_name = signed_in(request)
    error = resolve_wrong_bus(bus, key, outcome, f"driver-{len(bus['driver_log'])}", by_name)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    now = int(time.time())
    bus["resolved"][key] = now
    if key.startswith("alert:"):    # None for a card linked to nobody
        user_id = bus["alerts"][key.removeprefix("alert:")]["user_id"]
    else:                           # "wrong_bus:<user_id>" / "never_off:<user_id>"
        user_id = key.split(":", 1)[1]
    bus["driver_log"].append({"action": "dismiss", "time": now, "user_id": user_id,
                              "name": issue["who"], "camera_id": bus.get("camera_id"),
                              "key": key, "title": issue["title"], "card": issue.get("card"),
                              "outcome": outcome if key.startswith("wrong_bus:") else None,
                              "by": by, "by_name": by_name})
    save_state()
    print(f"[driver] {bus['name']}: dismissed {issue['title']} ({issue['who']})")
    notify(door_id, {"kind": "changed"})
    return {"ok": True}


@app.post("/driver/{door_id}/route/end")
async def driver_route_end(door_id: str, background: BackgroundTasks):
    """End route from the driver page. Only for a route the manager started (the driver
    forgot their card, so they can't tap off either). A card-started route ends with
    the card. Drivers can't start routes here: they radio the manager."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    if route_active(bus) and bus["route"].get("started_by") != "manager":
        return JSONResponse({"error": "Tap your driver card to end this route."}, status_code=403)
    return await end_route(door_id, background)
