# Feature prompts (priority order)

One prompt per session. Each assumes Claude reads `CLAUDE.md` first. Every
prompt ends the same way: plan first, build the smallest version, update the
Status section of `CLAUDE.md`.

Skipped for now: public GET APIs (no auth, so all exposure and no value) and
"ride home with a friend" (the wrong-bus alert + driver Dismiss already covers
it).

---

## 1. Lock down ngrok + driver PIN

```
Read CLAUDE.md and app.py first.

Problem: ngrok forwards every path to the app, so anyone with the public URL
can open the manager page, change state, and watch footage through
/clip/stream. Fix it in two parts.

Part A: manager endpoints only from my Mac.
- Requests that came through ngrok carry an X-Forwarded-For header; requests
  from my browser at localhost:8000 don't.
- Add one check (FastAPI middleware, plain function): if the header is
  present and the path isn't on an allow-list, return 403.
- Allow-list: /webhook, /driver and everything under it, /mms/..., /photo/...
  (and anything else driver.html loads; check, don't guess).
- Everything else (manager page, /bus, /students, /clip..., /roster/refresh,
  resolve, route start/end, /demo...) is Mac-only.

Part B: driver PIN = the driver's Verkada Access PIN (entry code).
- Step 1, before building anything: confirm "Get Access User" (or the Access
  Information Object) returns `entry_code`. Write a one-off check on one real
  driver that prints only whether the field exists and its length, never the
  value. Tell me the result and stop if it isn't there.
- "Refresh roster" stores each driver's PIN in state (state.json is
  gitignored). Fake drivers in fake_buses.json get an optional "pin" field.
- PINs never appear in any page, API response, log line or print.
- /driver shows a PIN screen. Correct PIN → random session token in a cookie,
  kept server-side in a plain dict {token: {"driver_id", "expires"}}, valid
  until midnight. Every /driver/... endpoint, the events stream and /photo
  need it (when the request came through ngrok; requests from my Mac skip the
  PIN).
- No lockout, no shared fallback PIN.
- Any signed-in driver can use any bus (needed for breakdowns/transfers).
- Bonus that comes free: overrides can record which driver was signed in.
  Store it in driver_log, show "marked by <name>" in the parent text only if
  it's a one-line change; otherwise tell me and skip it.

Part C: drivers without a PIN.
- On the manager page's first load (once per browser tab) and after every
  "Refresh roster": if any driver has no PIN, show a pop-up in the same style
  as the driver page's scan pop-up: "N drivers have no PIN in Command and
  can't sign in to the driver portal: <names>. Add a PIN to each in Command,
  then Refresh roster." One Close button.

Show me the plan (which paths go on the allow-list, where the check lives)
before writing code. Test with curl: with and without an X-Forwarded-For
header, with and without the cookie.
```

## 2. Driver portal sounds

```
Read CLAUDE.md and driver.html first.

Play a short sound on the driver page for each scan pop-up:
- accepted, counted tap → short pleasant "ding"
- rejected / unknown card → a distinct lower double tone
- wrong bus (and other red/yellow issues) → a more urgent tone, clearly
  different from the other two
- driver card (route start/end) → its own neutral tone

Rules:
- Generate tones with the Web Audio API (oscillator). No audio files.
- iOS needs a tap to unlock audio after each page load: show a slim
  "Tap to enable sound" bar until it's unlocked, then hide it. No mute toggle.
- Set navigator.audioSession.type = "playback" when it exists (Safari 17+) so
  the silent switch doesn't mute it; wrap in try/catch.
- Sounds come from the existing server-sent events; no server changes.

Keep it to one small block of JS. Tell me what to test on the iPhone.
```

## 3. Drivers tab

```
Read CLAUDE.md, app.py and index.html first.

Add a "Drivers" page to the manager page (rail icon + same page header/tabs
style as Students).

List: every driver (state["drivers"], real and fake), with initials/photo,
their route, and when they last drove.

Driver page: their route runs, newest first, from past_routes plus any route
running now. Each row: date, AM/PM if that exists yet, route, bus, start and
end time, number of riders, and issue counts by type (wrong bus, rejected/
unknown card, never tapped off), with how many were resolved. A transferred run
shows "Transferred to Bus N". Clicking a row opens that bus's page if the
route is still running; otherwise the row expands to list the issues.

No new stored data unless something is missing from past_routes; if it is,
tell me what before adding it. Reuse existing components; no stats we don't
have data for.
```

## 4. AM / PM routes

```
Read CLAUDE.md and app.py first.

Tag every route run AM or PM by its start time: before 12:00 local = AM,
otherwise PM. Store it on the run when it starts ("period": "AM"/"PM") and
derive it for old runs in past_routes that don't have it. No changes in
Command.

Show it everywhere a route name appears (overview, bus page, student history,
drivers tab, driver page): a small sun or moon icon + "AM"/"PM" text next to
the route name, gray text, not a colored pill. Wording: in AM runs, "Dropped
off" means at school; keep labels the same unless one reads wrong, then ask me.

simulate.py history should produce both AM and PM runs.
```

## 5. Parent phone CSV upload

**Done 2026-12-03**, differently from the prompt below: matched on user_id
from a downloaded template, uploaded numbers are display-only until consent
is recorded on the student page. See CLAUDE.md "Parent numbers".

```
Read CLAUDE.md, app.py (send_parent_text) and parents.json's format first.
Depends on #1 (upload must be Mac-only).

Add "Upload parent numbers" on the Students page: pick a CSV → preview → Save.

CSV columns: student_name, route, phone (one row per phone; a student with two
parents has two rows). Header row required.

Matching: student_name + route against the current roster, case- and
space-insensitive. The preview shows, per row: matched student, or an error
(no such student on that route, two students match, phone not valid). Phones
are normalized to +1XXXXXXXXXX; anything else is an error.

Save replaces parents.json entirely with the matched rows (the preview says
so). parents.json changes from {user_id: "+1..."} to {user_id: ["+1...", ...]};
read the old format too, and send_parent_text texts every number.

Give me a sample CSV built from the test roster. Don't commit it (real test
numbers); add it to .gitignore.
```

## 6. Push issues to Helix

```
Read CLAUDE.md, verkada-notes.md and app.py first.

Send every issue to Verkada Helix as an event on the bus camera, so it shows
on that camera's timeline in Command:
- wrong bus
- rejected / unknown card
- never tapped off (posted when the route ends, one per student)
- driver overrides (Board, Unboard, Dismiss, Mark as dropped off)

Step 1, before building: read the Helix docs on apidocs.verkada.com (create
event type, post event) and tell me the endpoints, required fields and any
limits. Create one event type, e.g. "Bus ridership issue", with attributes
like issue, student, route, bus, driver. Store its id so it's only created
once.

Rules:
- Use the camera already stored per tap / per bus. No camera → skip quietly.
- Time = the scan time (or button-press time for overrides).
- Post in the background after the webhook replies (like the parent texts).
  A Helix failure is printed and never affects the app.
- No unknown card numbers in Helix, just "Unknown card".

Test with fake_tap.py on a real bus and tell me where to look in Command.
```

## 7. CSV export

```
Read CLAUDE.md and app.py first. Depends on #1 (export must be Mac-only).

Two downloads (Mac-only):
1. Rides: one row per student per route run. Columns: date, AM/PM, route,
   bus, driver, student, on time, off time, result (rode, no show, wrong bus,
   rejected, never tapped off, transferred), override (driver/manager/none),
   resolved time.
2. Route runs: one row per run. Columns: date, AM/PM, route, bus, driver,
   start, end, riders, transferred to, issue counts by type.

Buttons: "Export CSV" on the Students page (rides, all students) and on the
student page (rides, that student only), and on the Drivers tab (route runs).
Use Python's csv module, built from the same data the pages show. Include runs
in progress. Filename includes the date.
```

## 8. Camera thumbnails

```
Read CLAUDE.md, verkada-notes.md and app.py first.

Step 1: find Verkada's "Get Latest Thumbnail" and "Get Thumbnail Image (at
timestamp)" endpoints in the docs and tell me the params and rate limits
before building.

A. Overview page: each bus with a route running shows a live thumbnail from
   its camera. The server fetches it and caches it ~30 s per camera; the page
   keeps its 2 s polling but only the cached image is served. No route
   running or no camera → no thumbnail (no placeholder box).
B. Hovering the clip icon on a passenger / student-history row shows the
   thumbnail at that scan's time in a small pop-over. Fetch on first hover,
   save to disk (thumbs/<camera>_<time>.jpg, gitignored), serve from disk
   after that.

Both endpoints are Mac-only (#1). A thumbnail failure shows nothing, never an
error box.
```

## 9. Sort and filter students

```
Read CLAUDE.md and index.html first.

Students page only (the bus page is already grouped by status):
- Filter by route (dropdown from the roster's routes) and by today's status
  (aboard, dropped off, no show, has an issue).
- Sort by name (A–Z, Z–A) or last scan (newest first).
- Works alongside the existing search box.

All in the browser, no server changes. Style it like Command's filter
controls in mockups/manifest-mockup.html. No filters for data we don't have
(grade, stop, etc.).
```

## 10. GPS from the driver phone + drop-off address

```
Read CLAUDE.md, app.py and driver.html first. This changes MVP scope (GPS was
out because Verkada has no GPS API; this uses the driver's phone instead).
Update the "Not in the MVP" line in CLAUDE.md.

Capture:
- While a route runs on the driver page, send the phone's location
  (navigator.geolocation.watchPosition) to the server about every 10 s, plus
  speed when available. Only works with the page open and in front; show a
  small "Location on/off" status next to Live.
- Store recent fixes per bus in memory and save the fix nearest each tap on
  that tap (lat, lon, accuracy). Ignore fixes older than 60 s.

Address:
- Reverse-geocode the tap's fix with OpenStreetMap Nominatim (free, 1 req/s,
  needs a real User-Agent; follow their usage policy). Cache by rounded
  coordinates.
- PM drop-offs only: parent text becomes "<name> got off Bus 3 near 123 Main
  St at 3:42 PM." No fix or lookup fails → today's text, unchanged. Do this
  inside the existing wait-for-footage window so it doesn't delay the text.
- Show the address on the student history row (Off column tooltip is fine).

Tell me what to test on the iPhone (permissions, home-screen app, screen
lock).
```

## 11. Group buses by Command Site

```
Read CLAUDE.md and verkada_api.py first.

Group the overview page by the Command Site each bus's door belongs to.

Step 1: check whether Get Doors returns the site (id + name). Print one door's
keys during "Refresh roster" and tell me before building. If it doesn't, stop
and ask.

- Store "site" on each bus. Fake buses get an optional "site" field in
  fake_buses.json.
- Overview: one section per site (site name as section header, buses under
  it); buses with no site go in "Other". One site → no headers, looks exactly
  like today.
- Students page route filter (if #9 is built): add a site filter only if
  it's a few lines.
```

## 12. Text parents when the PM bus leaves without their kid

```
Read CLAUDE.md and app.py first. Depends on #4 (AM/PM), and uses #10 (GPS)
when available.

PM runs only. When the bus "leaves", text the parent of every student on that
route's roster who isn't aboard and hasn't ridden yet this run:
"<name> was not on Bus 3 (Route 12) when it left at 3:12 PM."

When the bus leaves:
- With GPS: first fix after route start with speed > ~3 m/s, or > 100 m
  from the start position.
- Without GPS: 10 minutes after route start (LEFT_BEHIND_MINUTES in app.py).

Rules:
- Once per student per run. A student who boards later gets the normal "got
  on" text, nothing else.
- Same Twilio path and parents.json as the other texts; no clip.
- Also add a "Not on bus at departure" row to Needs attention so the manager
  sees who got texted (resolvable like the others).
- SMS_ENABLED=false prints it as usual.

Before building, tell me how many texts a typical PM run in simulate.py would
send, so we see the false-alarm volume.
```
