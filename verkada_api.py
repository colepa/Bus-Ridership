"""Calls to Verkada's Command API: "Refresh roster", and video clips when a
clip icon is clicked (short stream for the page, plus an "Open in Command" link).

fetch_command() returns every door (= bus), every route and every driver:
    {"buses":   {"<door_id>": "Bus 12"},
     "routes":  {"<group_id>": {"name": "Route 12", "roster": {"<user_id>": "Student Name"}}},
     "drivers": {"<user_id>": {"name": "Dana Lee", "route_id": "<group_id>" or None,
                               "pin": "1234" or None}}}   # pin = Access entry code, never printed

Set up in Command:
    - one access group per route, named "Route ..." (ROUTE_PREFIX): its students + its driver
    - one group "Bus Drivers" (DRIVERS_GROUP): every driver
    - access levels so every route group and Bus Drivers can open every bus door
Door access no longer decides the roster; the route groups do.

Needs VERKADA_API_KEY with read access to Access Control (doors, groups, users).

fetch_photos() gets the roster's profile photos, also on "Refresh roster".
"""

import os
import time
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx

BASE = f"https://{os.getenv('VERKADA_REGION', 'api')}.verkada.com"

ROUTE_PREFIX = "Route"          # access groups named "Route 12", "Route 7 AM", ... are routes
DRIVERS_GROUP = "Bus Drivers"   # the access group holding every driver


def get_token():
    """Swap the API key for a 30-minute token."""
    r = httpx.post(f"{BASE}/token", headers={"x-api-key": os.environ["VERKADA_API_KEY"]})
    r.raise_for_status()
    return r.json()["token"]


def api_get(token, path, params=None):
    r = httpx.get(f"{BASE}{path}", headers={"x-verkada-auth": token}, params=params, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"GET {path} -> HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def fetch_command():
    token = get_token()

    # Every door in the org is a bus.
    buses = {}
    for door in api_get(token, "/access/v1/doors").get("doors", []):
        # The docs don't list the id field on doors; try the likely names.
        door_id = door.get("door_id") or door.get("doorId") or door.get("id")
        if door_id:
            buses[door_id] = door.get("name") or door_id
        else:
            print(f"[roster] door with no id field, skipping: keys={sorted(door)}")

    # user_id -> name, for everyone.
    names = {}
    for member in api_get(token, "/access/v1/access_users").get("access_members", []):
        names[member["user_id"]] = member.get("full_name") or member["user_id"]

    # Every access group's name, then the members of the ones we care about.
    route_groups = {}    # group_id -> name
    drivers_group = None
    for group in api_get(token, "/access/v1/access_groups").get("access_groups", []):
        name = group.get("name") or ""
        if name == DRIVERS_GROUP:
            drivers_group = group["group_id"]
        elif name.startswith(ROUTE_PREFIX):
            route_groups[group["group_id"]] = name
    if drivers_group is None:
        print(f'[roster] no access group named "{DRIVERS_GROUP}": no drivers, so no card can start a route')

    def members(group_id):
        return api_get(token, "/access/v1/access_groups/group", {"group_id": group_id}).get("user_ids", [])

    drivers = {}
    if drivers_group:
        for user_id in members(drivers_group):
            drivers[user_id] = {"name": names.get(user_id, user_id), "route_id": None}

    # A route group = its students, plus its driver (who is also in Bus Drivers).
    routes = {}
    for group_id, route_name in route_groups.items():
        roster = {}
        for user_id in members(group_id):
            if user_id not in drivers:
                roster[user_id] = names.get(user_id, user_id)
            elif drivers[user_id]["route_id"] is None:
                drivers[user_id]["route_id"] = group_id
            else:
                print(f"[roster] {drivers[user_id]['name']} is in two route groups; "
                      f"keeping the first, ignoring {route_name}")
        routes[group_id] = {"name": route_name, "roster": roster}
        print(f"[roster] {route_name}: {len(roster)} students")

    # Each driver's Access PIN (entry code in Command) = their driver page sign-in.
    # Never print it. None = no PIN set in Command.
    for user_id, driver in drivers.items():
        user = api_get(token, "/access/v1/access_users/user", {"user_id": user_id})
        driver["pin"] = user.get("entry_code") or None

    for driver in drivers.values():
        if driver["route_id"] is None:
            print(f"[roster] driver {driver['name']} is in no Route group")
    print(f"[roster] {len(buses)} buses, {len(routes)} routes, {len(drivers)} drivers")
    return {"buses": buses, "routes": routes, "drivers": drivers}


def fetch_photos(user_ids):
    """Returns (photos, failed): photos = {user_id: image bytes} for each user who
    has a profile photo in Command (no photo = 404, left out); failed = user_ids
    whose request errored some other way. One user's error doesn't stop the rest.
    One call per user."""
    token = get_token()
    photos, failed = {}, []
    for user_id in user_ids:
        r = httpx.get(f"{BASE}/access/v1/access_users/user/profile_photo",
                      headers={"x-verkada-auth": token}, params={"user_id": user_id}, timeout=20)
        if r.status_code == 200:
            photos[user_id] = r.content
        elif r.status_code != 404:
            failed.append(user_id)
            print(f"[photos] {user_id}: HTTP {r.status_code} {r.text[:200]}")
    print(f"[photos] {len(photos)} of {len(user_ids)} users have a photo, {len(failed)} failed")
    return photos, failed


def footage_link(camera_id, timestamp):
    """Command URL that plays this camera's footage from `timestamp` (epoch seconds).
    Needs Cameras permission on the API key. The viewer must be logged in to Command."""
    token = get_token()
    return api_get(token, "/cameras/v1/footage/link",
                   {"camera_id": camera_id, "timestamp": timestamp})["url"]


def helix_event_type(name, attributes):
    """The event_type_uid of the Helix event type called `name`, creating it if
    Command doesn't have one yet. attributes = ["student", "route", "bus"], all strings.
    Needs Helix "Read/Write" permission on the API key.
    Limits (docs): names unique per org, 10 types per org, 10 attributes per type,
    20 characters per field."""
    token = get_token()
    found = api_get(token, "/cameras/v1/video_tagging/event_type")
    # The list comes wrapped in a dict; take whichever list it holds.
    types = found if isinstance(found, list) else next((v for v in found.values() if isinstance(v, list)), [])
    for t in types:
        if t.get("name") == name:
            return t["event_type_uid"]
    r = httpx.post(f"{BASE}/cameras/v1/video_tagging/event_type", headers={"x-verkada-auth": token},
                   json={"name": name, "event_schema": {a: "string" for a in attributes}}, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"create Helix type {name!r} -> HTTP {r.status_code}: {r.text[:300]}")
    print(f"[helix] created event type {name!r}")
    return r.json()["event_type_uid"]


def post_helix_event(event_type_uid, camera_id, at, attributes):
    """One Helix event on a camera's timeline at `at` (epoch seconds)."""
    token = get_token()
    r = httpx.post(f"{BASE}/cameras/v1/video_tagging/event", headers={"x-verkada-auth": token},
                   json={"event_type_uid": event_type_uid, "camera_id": camera_id,
                         "time_ms": int(at * 1000), "attributes": attributes}, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"Helix event -> HTTP {r.status_code}: {r.text[:300]}")


stream_jwt = {"jwt": None, "fetched_at": 0}   # reused across clips, see below


def get_stream_jwt():
    """Token for the streaming endpoint. Needs the "Streaming - Live/Historical"
    permission on the API key. Per the docs this call takes the API key itself.

    Tokens last 30 min, and Verkada caps how many unexpired ones exist at once
    (HTTP 429 "Number of active (unexpired) tokens exceeds the limit"). So one
    token is reused for 25 min, then replaced, with 5 min to spare before it expires.
    """
    if stream_jwt["jwt"] and time.time() - stream_jwt["fetched_at"] < 25 * 60:
        return stream_jwt["jwt"]
    r = httpx.get(f"{BASE}/cameras/v1/footage/token",
                  headers={"x-api-key": os.environ["VERKADA_API_KEY"]},
                  params={"exclude_accessible_resources": "true"}, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"GET /cameras/v1/footage/token -> HTTP {r.status_code}: {r.text[:300]}")
    stream_jwt["jwt"] = r.json()["jwt"]
    stream_jwt["fetched_at"] = time.time()
    return stream_jwt["jwt"]


def clip_stream_url(org_id, camera_id, start, end):
    """Verkada's HLS playlist URL for footage from `start` to `end` (epoch seconds).
    The JWT in the URL is what authorizes it.

    No codec param, so we get Verkada's default (hevc). Don't ask for h264:
    Verkada can only convert recent footage to it. Once the camera files
    footage to its SD card (a few minutes after the scan), every h264 chunk
    404s ("Error fetching historical video m4s"). hevc plays in Chrome and
    Safari on a Mac; Firefox and some Windows PCs can't play it."""
    params = {
        "org_id": org_id,
        "camera_id": camera_id,
        "start_time": start,
        "end_time": end,
        "resolution": "high_res",
        "type": "stream",
        "jwt": get_stream_jwt(),
    }
    return f"{BASE}/stream/cameras/v1/footage/stream/stream.m3u8?{urlencode(params)}"


def clip_playlist(org_id, camera_id, start, end):
    """Verkada's playlist for the clip, fixed up so the page can play it.

    A playlist is a text file: a few header lines, then for each 4 s chunk of
    video some "#..." info lines followed by the chunk's link. Two fixes:

    - Verkada lists one chunk too many: one that starts at or after `end`.
      Fetching it fails (408, then 404), and the player gives up on the whole
      clip. So we drop every chunk that starts at or after `end`.
      A chunk's start time is read from its #EXT-X-PROGRAM-DATE-TIME line
      (standard HLS). The link's own params differ by footage age: recent
      footage has start_ts=, footage the camera has already filed away has ts=.
      Those are only a fallback.
    - The links are relative to Verkada's URL. The page now gets the playlist
      from our server, so they're made absolute (the video itself still comes
      straight from Verkada). That includes links inside "#..." lines: the
      setup chunk (#EXT-X-MAP) and the decryption key (#EXT-X-KEY).
    """
    url = clip_stream_url(org_id, camera_id, start, end)
    r = httpx.get(url, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"GET stream.m3u8 -> HTTP {r.status_code}: {r.text[:300]}")

    out = []
    chunk_info = []      # the "#..." lines of the chunk whose link comes next
    chunk_start = None   # that chunk's start time, epoch seconds
    for line in r.text.splitlines():
        if line.startswith("#") and 'URI="' in line:
            # A link inside an info line: the setup chunk every clip needs
            # (#EXT-X-MAP:URI="init.mp4?...") or, for footage the camera has
            # filed away, the decryption key (#EXT-X-KEY:METHOD=AES-128,URI="enc....key?...").
            before, rest = line.split('URI="', 1)
            link, after = rest.split('"', 1)
            out.append(f'{before}URI="{urljoin(url, link)}"{after}')
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            # e.g. #EXT-X-PROGRAM-DATE-TIME:2026-10-14T00:20:33+00:00
            stamp = line.split(":", 1)[1].replace("Z", "+00:00")
            chunk_start = datetime.fromisoformat(stamp).timestamp()
            chunk_info.append(line)
        elif line.startswith("#EXTINF"):
            chunk_info.append(line)
        elif line and not line.startswith("#"):
            # A chunk link. Keep it only if the chunk starts inside the clip.
            if chunk_start is None:
                params = parse_qs(urlsplit(line).query)
                chunk_start = int((params.get("start_ts") or params.get("ts") or ["0"])[0])
            if chunk_start < end:
                out += chunk_info + [urljoin(url, line)]
            else:
                print(f"[clip] dropped chunk starting {int(chunk_start)} (clip ends {end})")
            chunk_info = []
            chunk_start = None
        else:
            out.append(line)   # header lines and #EXT-X-ENDLIST
    return "\n".join(out) + "\n"

