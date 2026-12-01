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
import hashlib
import hmac
import json
import os
import secrets
import time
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
# parents.json = {"<user_id>": "+15551234567"} — only these students get texts (gitignored).
SMS_ENABLED = os.environ.get("SMS_ENABLED", "").lower() == "true"
PARENTS_FILE = HERE / "parents.json"

# The video sent with the parent text (one MMS, text + MP4 together).
# MP4, not GIF: on iPhone + Verizon a GIF arrived as a file you had to tap open;
# a video shows in the chat with a play button.
MMS_TAP = (3, 3)          # seconds (before, after) a real card tap
MMS_OVERRIDE = (5, 1)     # ...a driver Board/Unboard: the student walked past just before the press
# When to fetch the clip, in seconds after the clip ends. Verkada uploads in 4 s
# chunks, so the end usually exists ~5 s later. Try then, retry until it does.
MMS_FIRST_TRY = 8
MMS_RETRY_EVERY = 3
MMS_GIVE_UP = 60          # still not all there: send what there is (or the text alone)
MMS_WIDTH = 480           # px
MMS_FPS = 15
MMS_MAX_KBPS = 600        # caps the file at ~450 KB for 6 s, well under carrier limits
MMS_KEEP = 10 * 60        # delete the video this long after sending (Twilio fetches it while sending)
MMS_DIR = HERE / "mms_clips"   # videos waiting for Twilio to fetch them (gitignored)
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
#             # Everything the driver did on the driver page, this route, oldest first.
#             # Board/unboard also adds a tap to "taps" (key "driver-<n>", "override": True),
#             # so the on/off toggle works as usual. Dismiss also sets "resolved".
#             # camera_id + time = the clip of the moment the driver pressed the button.
#             "driver_log": [
#                 {"action": "board" | "unboard" | "dismiss", "time": 1791847950,
#                  "user_id": "..." or None, "name": "...", "camera_id": "..." or None,
#                  "by": "<driver user_id>" or None, "by_name": "Dana Lee" or None,  # signed in; None = this Mac
#                  "key": "alert:<event_id>", "title": "Card rejected",    # dismiss only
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
    {"buses": {door_id: {"name", "camera_id"?}}, "routes": {...}, "drivers": {...}}
    (routes and drivers in the same shape as state["routes"] / state["drivers"])."""
    path = HERE / "fake_buses.json"
    if not path.exists():
        return {"buses": {}, "routes": {}, "drivers": {}}
    return json.loads(path.read_text())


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
    save_state()


def new_bus(name):
    return {"name": name, "route": None, "taps": {}, "alerts": {}, "roster": {}, "resolved": {},
            "driver_log": [], "camera_id": None}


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
        "started_at": bus["route"]["started_at"],
        "ended_at": bus["route"]["ended_at"] or int(time.time()),
        "roster": dict(bus["roster"]), "taps": bus["taps"], "alerts": bus["alerts"],
        "resolved": bus["resolved"], "driver_log": bus["driver_log"],
    })


def begin_route(door_id, route_id, driver_id=None, event_id=None):
    """Start route `route_id` on this bus, with a fresh copy of its roster.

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
                    "transferred_to": None, "start_event": event_id, "end_event": None}
    bus["roster"] = dict(route["roster"])
    bus["taps"] = {}
    bus["alerts"] = {}
    bus["resolved"] = {}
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


def compute_manifest(bus):
    """Return (on_bus, off_bus, not_boarded) lists of students for one bus.

    Odd number of counted taps = on the bus, even = off.
    not_boarded = on the roster, no accepted tap this route.
    wrong_bus = tapped on but not on the roster of the route running on this bus.
    transferred_at = still aboard when the route moved to another bus: counts as off.
    """
    taps_by_student = counted_taps(bus["taps"])
    moved = bus["route"] and bus["route"].get("transferred_to")
    moved_at = bus["route"]["ended_at"] if moved else None

    on_bus, off_bus = [], []
    for user_id, counted in taps_by_student.items():
        aboard = len(counted) % 2 == 1
        student = {
            "user_id": user_id,
            "name": bus["roster"].get(user_id) or counted[-1]["name"],
            "taps": len(counted),
            "on_at": counted[0]["time"],
            "last_tap": counted[-1]["time"],
            "on_camera": clip_camera(counted[0], bus),
            "last_camera": clip_camera(counted[-1], bus),
            # True if that tap was the driver pressing Board/Unboard, not a card.
            "on_override": bool(counted[0].get("override")),
            "last_override": bool(counted[-1].get("override")),
            "wrong_bus": bool(bus["roster"]) and user_id not in bus["roster"],
            # Still on the bus at the end, then someone pressed "Mark as dropped off":
            # the time they pressed it. Counts as off the bus.
            "marked_off": None if route_active(bus) else bus["resolved"].get(f"never_off:{user_id}"),
            "transferred_at": moved_at if aboard else None,
        }
        if aboard and not student["marked_off"] and not student["transferred_at"]:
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
        if s["wrong_bus"]:
            flags.append({"key": f"wrong_bus:{s['user_id']}", "title": "Wrong bus",
                          "who": s["name"], "time": s["on_at"]})
    if bus["route"] is not None and not route_active(bus):
        for s in on_bus:
            if not s["wrong_bus"]:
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
            "started_at": bus["route"]["started_at"], "ended_at": bus["route"]["ended_at"],
            "roster": bus["roster"], "taps": bus["taps"], "alerts": bus["alerts"],
            "resolved": bus["resolved"], "driver_log": bus["driver_log"],
        })
    return routes


def student_rows(route, user_id):
    """What happened to one student on one route, as rows for the history table.

    Usually one row. A student who rode twice on one route gets two; a student
    with nothing to do with this route gets none.
    """
    base = {"door_id": route["door_id"], "bus_name": route["bus_name"],
            "route_name": route.get("route_name"), "route_started": route["started_at"],
            "on": None, "off": None, "on_camera": None, "off_camera": None}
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
                   "off_override": bool(off and taps[i + 1].get("override"))}
        resolved_at = None
        # Who changed this ride by hand: "driver", "manager", or None (cards only).
        override = "driver" if cameras["on_override"] or cameras["off_override"] else None
        if route["roster"] and not assigned:
            status = "wrong_bus"
            resolved_at = resolved.get(f"wrong_bus:{user_id}")
        elif off is not None:
            status = "dropped_off"
        elif route["ended_at"] is None:
            status = "aboard"
        elif route.get("transferred_to"):
            status = "transferred"       # the route moved to another bus with them aboard
        else:
            status = "left_on_bus"
            resolved_at = resolved.get(f"never_off:{user_id}")
            if resolved_at:
                status = "dropped_off"   # marked as dropped off by hand; no off tap
                off = resolved_at        # ...so the Off column shows when
                override = "driver" if f"never_off:{user_id}" in by_driver else "manager"
                resolved_at = None       # shown as the Off time + tag, not "Resolved ..."
        rows.append({**base, **cameras, "on": on, "off": off, "status": status,
                     "resolved_at": resolved_at, "override": override})

    for event_id, alert in route["alerts"].items():
        if alert["user_id"] == user_id:
            rows.append({**base, "on": alert["time"], "on_camera": clip_camera(alert, bus),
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
    as_bus = {"taps": route["taps"], "alerts": route["alerts"], "roster": route["roster"],
              "resolved": {}, "camera_id": None,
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


def driver_runs(driver_id):
    """Every route this driver drove, newest first, for the Drivers page."""
    runs = []
    for route in state["past_routes"] + current_routes():
        if not drove(route, driver_id):
            continue
        riders = counted_taps(route["taps"])   # everyone who tapped on, wrong bus included
        runs.append({"door_id": route["door_id"], "bus_name": route["bus_name"],
                     "route_name": route.get("route_name"), "started_at": route["started_at"],
                     "ended_at": route["ended_at"], "transferred_to": route.get("transferred_to"),
                     "riders": len(riders), "issues": run_issues(route)})
    runs.sort(key=lambda r: r["started_at"], reverse=True)
    return runs


# ---------------------------------------------------------- parent SMS ----

def parent_phone(user_id):
    """The phone number to text for this student, or None. Re-read every time,
    so edits to parents.json apply without a restart."""
    if not PARENTS_FILE.exists():
        return None
    return json.loads(PARENTS_FILE.read_text()).get(user_id)


def tap_direction(bus, event_id, user_id):
    """"on" or "off" for this tap, or None if it doesn't count (a debounced double tap)."""
    counted = counted_taps(bus["taps"]).get(user_id, [])
    position = next((i for i, t in enumerate(counted, 1) if t is bus["taps"][event_id]), None)
    if position is None:
        return None
    return "on" if position % 2 == 1 else "off"


def tap_text(bus, event_id, user_id):
    """The parent text for this tap, e.g. "Ava Smith got on Route 12 (Bus 1) at 7:42 AM.",
    or None if the tap doesn't count (a debounced double tap).
    A driver Board/Unboard adds "(marked by Dana Lee)", or "(marked by the driver)"
    if it was pressed on this Mac (no one signed in)."""
    on_or_off = tap_direction(bus, event_id, user_id)
    if on_or_off is None:
        return None
    tap = bus["taps"][event_id]
    name = bus["roster"].get(user_id) or tap["name"]
    at = time.strftime("%-I:%M %p", time.localtime(tap["time"]))
    by_driver = " (marked by the driver)" if tap.get("override") else ""
    if tap.get("by_name"): by_driver = f" (marked by {tap['by_name']})"   # the signed-in driver
    return f"{name} got {on_or_off} {route_label(bus)} at {at}{by_driver}."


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


async def wait_for_footage(camera_id, start, end):
    """Verkada's playlist for start..end, as soon as the footage reaches `end`.
    First try MMS_FIRST_TRY s after `end`, then every MMS_RETRY_EVERY s.
    MMS_GIVE_UP s after `end`, return whatever there is (None if nothing)."""
    await asyncio.sleep(max(0, end + MMS_FIRST_TRY - time.time()))
    playlist = None
    while True:
        try:
            playlist = await asyncio.to_thread(verkada_api.clip_playlist, state.get("org_id"),
                                               camera_id, start, end)
        except Exception as e:
            print(f"[mms] footage not ready yet: {e}")
        if playlist and playlist_end(playlist) >= end:
            print(f"[mms] footage ready {int(time.time() - end)} s after the clip ended")
            return playlist
        if time.time() >= end + MMS_GIVE_UP:
            print("[mms] footage still not complete, using what there is")
            return playlist
        await asyncio.sleep(MMS_RETRY_EVERY)


async def make_video(playlist, start, length):
    """Make a small MP4 of `length` s of footage from `start`, out of a playlist
    from wait_for_footage. Returns its path. Raises if ffmpeg fails.

    ffmpeg reads the same trimmed playlist the page's player uses, so it
    fetches (and if needed decrypts) Verkada's chunks itself."""
    # The playlist starts at a 4 s chunk boundary, up to 4 s before `start`. Skip that bit.
    first = next((line for line in playlist.splitlines()
                  if line.startswith("#EXT-X-PROGRAM-DATE-TIME:")), None)
    skip = max(0, start - stamp_time(first)) if first else 0

    MMS_DIR.mkdir(exist_ok=True)
    name = secrets.token_urlsafe(16)   # random, so nobody can guess the video's URL
    m3u8, video = MMS_DIR / f"{name}.m3u8", MMS_DIR / f"{name}.mp4"
    m3u8.write_text(playlist)
    # H.264 (plays on every phone; Verkada's HEVC doesn't), no sound,
    # faststart = the phone can start playing before the whole file arrives.
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-loglevel", "error",
        "-protocol_whitelist", "file,http,https,tcp,tls,crypto", "-allowed_extensions", "ALL",
        "-i", str(m3u8),
        "-ss", f"{skip:.2f}", "-t", str(length),
        "-vf", f"fps={MMS_FPS},scale={MMS_WIDTH}:-2", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main", "-pix_fmt", "yuv420p",
        "-crf", "28", "-maxrate", f"{MMS_MAX_KBPS}k", "-bufsize", f"{MMS_MAX_KBPS * 2}k",
        "-movflags", "+faststart", str(video),
        stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    m3u8.unlink(missing_ok=True)
    if proc.returncode != 0 or not video.exists() or video.stat().st_size < 2000:
        video.unlink(missing_ok=True)   # tiny/empty = the footage didn't cover the clip
        raise RuntimeError(f"ffmpeg made no video: {err.decode()[-300:]}")
    print(f"[mms] made {video.name}: {video.stat().st_size // 1024} KB")
    return video


async def send_parent_text(to, text, camera_id, at, override):
    """Wait for the footage, make the video, send text + video as one MMS.
    Runs after the webhook / driver button has replied, so it never slows a tap.
    If the video can't be made, the text goes out alone: the parent still hears."""
    video = None
    if camera_id and state.get("org_id") and PUBLIC_URL:
        before, after = MMS_OVERRIDE if override else MMS_TAP
        playlist = await wait_for_footage(camera_id, at - before, at + after)
        try:
            if not playlist:
                raise RuntimeError("Verkada never returned the footage")
            video = await make_video(playlist, at - before, before + after)
        except Exception as e:
            print(f"[mms] no video, sending text only: {e}")
    else:
        print("[mms] no video (no camera, org_id or PUBLIC_URL), sending text only")

    await send_sms(to, text, f"{PUBLIC_URL}/mms/{video.name}" if video else None)
    if video:
        await asyncio.sleep(MMS_KEEP)
        video.unlink(missing_ok=True)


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
#   - from this Mac: everything, no PIN.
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
    needed (it shows the PIN screen). /driver/buses and /driver/routes are data."""
    parts = path.strip("/").split("/")
    return parts[0] == "driver" and len(parts) <= 2 and parts[-1] not in ("buses", "routes")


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
    if not through_ngrok(request):
        return await call_next(request)
    # Their own protection: the webhook signature, the PIN, the video's random name.
    if path in ("/webhook", "/driver/login") or path.startswith("/mms/") or is_driver_page(path):
        return await call_next(request)
    # The driver page's data, live updates, photos and its bus picture: signed-in drivers only.
    if path.startswith("/driver/") or path.startswith("/photo/") or path == "/bus.png":
        request.state.driver_id = signed_in_driver(request)
        if request.state.driver_id is None:
            return JSONResponse({"error": "Sign in with your PIN"}, status_code=401)
        return await call_next(request)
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
        return driver_tap(door_id, bus, user["user_id"], event_id, tap_time, camera_id)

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
    bus["taps"][data["event_id"]] = {
        "user_id": user["user_id"],
        "name": user.get("name") or "(no name)",
        "time": tap_time,
        "camera_id": camera_id,
    }
    save_state()
    print(f"[tap] {bus['name']}: user_id={user['user_id']} time={tap_time}")

    # Tell the driver page. A retry or a debounced double tap only refreshes
    # the list; a counted tap also shows the big name + photo.
    direction = tap_direction(bus, data["event_id"], user["user_id"])
    if direction and not already_seen:
        notify(door_id, {"kind": direction, "user_id": user["user_id"],
                         "name": bus["roster"].get(user["user_id"]) or user.get("name") or "(no name)",
                         "time": tap_time, "route": bus["route"].get("name"),
                         "wrong_bus": bool(bus["roster"]) and user["user_id"] not in bus["roster"],
                         "assigned": assigned_routes(user["user_id"])})
    else:
        notify(door_id, {"kind": "changed"})

    phone = parent_phone(user["user_id"])
    text = tap_text(bus, data["event_id"], user["user_id"])
    if phone and text and not already_seen:
        background.add_task(send_parent_text, phone, text,
                            clip_camera(bus["taps"][data["event_id"]], bus), tap_time, False)
    return {"ok": True}


def driver_tap(door_id, bus, driver_id, event_id, tap_time, camera_id):
    """A driver tapped their card on this bus. Returns the webhook reply.

    - Their route is running on this bus: end it.
    - Nothing running here: start their route here (moving it off another bus
      if it's still running there, see begin_route).
    - Someone else's route is running here: change nothing, tell the iPad.
    """
    driver = state["drivers"][driver_id]
    route = bus["route"] or {}
    pop_up = {"user_id": driver_id, "name": driver["name"], "time": tap_time}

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
    return {"ok": True}


# ---------------------------------------------------------- page + api ----

@app.get("/mms/{name}")
async def mms_video(name: str):
    """A parent-text video, for Twilio to fetch. Only reachable by its random name,
    and deleted MMS_KEEP after sending."""
    path = MMS_DIR / name
    if not name.endswith(".mp4") or path.parent != MMS_DIR or not path.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="video/mp4")


# Videos left over from a restart mid-send are never needed again.
for leftover in MMS_DIR.glob("*") if MMS_DIR.exists() else []:
    leftover.unlink()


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
    on_bus, off_bus, not_boarded = compute_manifest(bus)
    # Copies with "assigned" added, so the page can say "assigned to Bus 3",
    # and the event_id, which the page needs for the alert's resolve key.
    alerts = [
        {**a, "event_id": event_id,
         "assigned": assigned_routes(a["user_id"]) if a["user_id"] else [],
         "camera_id": clip_camera(a, bus)}
        for event_id, a in sorted(bus["alerts"].items(), key=lambda item: item[1]["time"], reverse=True)
    ]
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
        "driver_log": bus["driver_log"],
        "flags": count_flags(bus, on_bus, off_bus),
    }


@app.post("/bus/{door_id}/resolve")
async def resolve(door_id: str, request: Request):
    """Mark one "Needs attention" issue as dealt with. Body: {"key": "..."}
    (see the "resolved" comment at the top). Kept with the route for the record."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    key = (await request.json()).get("key")
    if not key:
        return JSONResponse({"error": "missing key"}, status_code=400)
    bus["resolved"].setdefault(key, int(time.time()))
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
    }


# The manager page's Drivers tab. Not under /driver/: that's the driver portal,
# which signed-in drivers can reach over ngrok. Never send the PIN.

@app.get("/drivers")
async def drivers():
    """Every driver, real and fake: [{user_id, name, route_name, last_run}].
    last_run = their newest run ({started_at, ended_at, bus_name, door_id}) or None."""
    out = []
    for driver_id, info in state["drivers"].items():
        runs = driver_runs(driver_id)
        route = state["routes"].get(info.get("route_id")) or {}
        last = runs[0] if runs else None
        out.append({"user_id": driver_id, "name": info["name"], "route_name": route.get("name"),
                    "last_run": last and {k: last[k] for k in ("started_at", "ended_at", "bus_name", "door_id")}})
    return sorted(out, key=lambda d: d["name"])


@app.get("/drivers/{driver_id}")
async def driver_history(driver_id: str):
    """One driver: name, assigned route, and every run they drove, newest first."""
    info = state["drivers"].get(driver_id)
    if info is None:
        return JSONResponse({"error": "no such driver"}, status_code=404)
    route = state["routes"].get(info.get("route_id")) or {}
    return {"user_id": driver_id, "name": info["name"], "route_name": route.get("name"),
            "runs": driver_runs(driver_id)}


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
    """Every route, for the "Start route" pickers and simulate.py:
    [{route_id, name, roster: {user_id: name}, drivers: [names], running_on: bus name or None}]."""
    out = []
    for route_id, route in state["routes"].items():
        running_on = next((b["name"] for b in state["buses"].values()
                           if route_active(b) and b["route"].get("route_id") == route_id), None)
        drivers = [d["name"] for d in state["drivers"].values() if d["route_id"] == route_id]
        out.append({"route_id": route_id, "name": route["name"], "roster": route["roster"],
                    "drivers": drivers, "running_on": running_on})
    return sorted(out, key=lambda r: r["name"])


@app.post("/bus/{door_id}/route/start")
async def start_route(door_id: str, request: Request):
    """Start a route by hand (driver forgot their card). Body: {"route_id": "..."}."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    try:
        route_id = (await request.json()).get("route_id")
    except json.JSONDecodeError:
        route_id = None
    if route_id not in state["routes"]:
        return JSONResponse({"error": "Pick a route first."}, status_code=400)
    if route_active(bus):
        return JSONResponse({"error": f"{bus['route'].get('name') or 'A route'} is still running "
                                      "on this bus. End it first."}, status_code=409)
    begin_route(door_id, route_id)
    notify(door_id, {"kind": "changed"})
    return {"ok": True}


@app.post("/bus/{door_id}/route/end")
async def end_route(door_id: str):
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    if route_active(bus):
        bus["route"]["ended_at"] = int(time.time())
        save_state()
        notify(door_id, {"kind": "changed"})
    return {"ok": True}


@app.post("/roster/refresh")
async def refresh_roster():
    # The API calls take a few seconds. Run them on a worker thread so webhooks
    # keep being answered meanwhile; fetch_command only returns data and never
    # touches `state`, so there's nothing to lock.
    try:
        fetched = await asyncio.to_thread(verkada_api.fetch_command)
    except Exception as e:
        print(f"[roster] refresh failed: {e}")
        return JSONResponse({"error": str(e)}, status_code=502)

    # Back on the main thread: merge. Taps, alerts and routes are kept.
    for door_id, name in fetched["buses"].items():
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
    user_ids = {u for route in fetched["routes"].values() for u in route["roster"]}
    user_ids |= set(fetched["drivers"])
    user_ids |= {u for u, s in all_students().items() if not s["routes"]}
    try:
        photos = await asyncio.to_thread(verkada_api.fetch_photos, sorted(user_ids))
    except Exception as e:
        print(f"[photos] refresh failed: {e}")
        return {"ok": True, **counts, "photo_error": str(e)}
    PHOTOS.mkdir(exist_ok=True)
    for user_id in user_ids:
        path = PHOTOS / f"{user_id}.jpg"
        if user_id in photos:
            path.write_bytes(photos[user_id])
        else:
            path.unlink(missing_ok=True)     # photo removed in Command
    return {"ok": True, **counts, "photos": len(photos)}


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
    """For the bus picker: {"buses": [{door_id, name}], "signed_in_as": name or None}.
    signed_in_as = who's signed in (for the Sign out button); None on this Mac."""
    buses = sorted(({"door_id": d, "name": b["name"]} for d, b in state["buses"].items()),
                   key=lambda b: b["name"])
    return {"buses": buses, "signed_in_as": signed_in(request)[1]}


@app.get("/driver/routes")
async def driver_routes():
    """The routes, for the driver page's "Start route" picker (a forgotten card). Same as /routes.
    Declared before /driver/{door_id}, so "routes" isn't taken for a door_id."""
    return await routes()


@app.get("/driver/{door_id}")
async def driver_page(door_id: str):
    return FileResponse(HERE / "driver.html")


@app.get("/driver/{door_id}/state")
async def driver_state(door_id: str):
    """Everything the driver page draws: every student with their status, and the open issues."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    on_bus, off_bus, not_boarded = compute_manifest(bus)

    students = []
    for s in on_bus:
        students.append({"user_id": s["user_id"], "name": s["name"], "status": "aboard",
                         "since": s["last_tap"], "override": s["last_override"], "wrong_bus": s["wrong_bus"]})
    for s in off_bus:
        students.append({"user_id": s["user_id"], "name": s["name"],
                         "status": "transferred" if s["transferred_at"] else "dropped_off",
                         "since": s["transferred_at"] or s["marked_off"] or s["last_tap"],
                         "override": s["last_override"], "wrong_bus": s["wrong_bus"]})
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
        # Everyone's photo versions (same as /photos), so a wrong-bus rider has a face
        # too, and the page needs one request per update instead of two.
        "photos": await photo_list(),
    }


@app.get("/driver/{door_id}/events")
async def driver_events(door_id: str):
    """Server-sent events: one line per event, "data: {...json...}", for as long
    as the page stays open. A comment line every 15 s keeps the connection
    from being closed as idle (ngrok, iPad). The browser reconnects by itself."""
    queue = asyncio.Queue()
    listeners.setdefault(door_id, []).append(queue)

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
            listeners[door_id].remove(queue)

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
    bus["driver_log"].append({"action": action, "time": now, "user_id": user_id,
                              "name": everyone[user_id], "camera_id": bus.get("camera_id"),
                              "by": by, "by_name": by_name})
    save_state()
    print(f"[driver] {bus['name']}: {action} {everyone[user_id]}")
    notify(door_id, {"kind": "changed"})

    phone = parent_phone(user_id)
    text = tap_text(bus, tap_key, user_id)
    if phone and text:
        background.add_task(send_parent_text, phone, text, bus.get("camera_id"), now, True)
    return {"ok": True}


@app.post("/driver/{door_id}/dismiss")
async def driver_dismiss(door_id: str, request: Request):
    """The driver dismisses one open issue. Body: {"key": "..."}, same keys as
    /bus/<door_id>/resolve. Same effect, plus a driver_log entry with the clip."""
    bus = state["buses"].get(door_id)
    if bus is None:
        return JSONResponse({"error": "no such bus"}, status_code=404)
    key = (await request.json()).get("key")
    on_bus, off_bus, _ = compute_manifest(bus)
    issue = next((f for f in list_flags(bus, on_bus, off_bus) if f["key"] == key), None)
    if issue is None:
        return JSONResponse({"error": "That issue is already resolved."}, status_code=409)

    now = int(time.time())
    bus["resolved"][key] = now
    if key.startswith("alert:"):    # None for a card linked to nobody
        user_id = bus["alerts"][key.removeprefix("alert:")]["user_id"]
    else:                           # "wrong_bus:<user_id>" / "never_off:<user_id>"
        user_id = key.split(":", 1)[1]
    by, by_name = signed_in(request)
    bus["driver_log"].append({"action": "dismiss", "time": now, "user_id": user_id,
                              "name": issue["who"], "camera_id": bus.get("camera_id"),
                              "key": key, "title": issue["title"], "card": issue.get("card"),
                              "by": by, "by_name": by_name})
    save_state()
    print(f"[driver] {bus['name']}: dismissed {issue['title']} ({issue['who']})")
    notify(door_id, {"kind": "changed"})
    return {"ok": True}


@app.post("/driver/{door_id}/route/{action}")
async def driver_route(door_id: str, action: str, request: Request):
    """Start / End route from the driver page. Same as the manager page's buttons.
    Normally the driver taps their card instead; this is for a forgotten card."""
    if action == "start":
        return await start_route(door_id, request)
    if action == "end":
        return await end_route(door_id)
    return JSONResponse({"error": "action must be start or end"}, status_code=400)
