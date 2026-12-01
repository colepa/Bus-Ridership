# Bus ridership MVP

Students tap an RFID card at the bus door. Verkada Command pushes the access
event here by webhook. We show who is currently on the bus.

**Real hardware, fake people.** Real Verkada org, real AC12 and readers. The
roster is test users I made in Command — no actual student data, ever.

**Goal:** prove the pipeline works end to end and demo it. Not production.

## How to write code for me

I know Python and C++. I don't read TypeScript, Go, or Rust — if you write
them, I can't maintain this. **Everything in Python.**

I have to be able to read every line and change it myself. Plain functions and
dicts. No class hierarchies, no dependency injection, no patterns unless I ask.
Obvious beats clever. As few files as the problem allows.

## MVP scope

1. Webhook endpoint — verify signature, parse the access event
2. `user_id` → test student lookup
3. Who's on the bus: tap-on, tap-off, end-of-route "never tapped off" check
4. One page showing the live manifest

**Not in the MVP:** GPS (no API exists for it) · video clips · database or
migrations (a dict plus a JSON file is fine) · auth · parent notifications beyond the SMS demo ·
Docker or CI · exhaustive tests · abstractions for things with one
implementation.

## Stack

Python 3.12 · FastAPI · uvicorn · `uv`. State in memory, saved to a JSON file
so a restart doesn't kill the demo. Plain HTML + `fetch` — no React, no build
step.

## UI: look like Verkada Command

The page should look like a native Command page. Match Command's style:
icon-only left rail, large page title with underline tabs, gray rounded
search field, outlined pill buttons (blue fill for the main action), white
panels on a light gray background, status as colored dot + text (not
pills), gray initials avatars, tall list rows. Reuse those patterns rather
than inventing new components. Reference: `mockups/manifest-mockup.html`.
Only add controls that map to a real feature — no decorative buttons,
filters, or stats we don't have data for (stops, grades, GPS, etc.).

## How to work with me

- Ask before building anything non-trivial. A question beats the wrong 400 lines.
- Smallest working version first. Fake tap on the page, then we decide what's next.
- If I say input is coming, wait for it.
- One agent unless I say otherwise.
- Tell me when I'm asking for something overbuilt for an MVP.

## Hard rules

Never commit secrets — API key and webhook signing secret live in `.env`,
gitignored. Test users only; `tools/verkada-probe/captures/` holds real names
and card numbers from the test org and stays out of git.

## Reference — read when relevant, not every time

- `verkada-notes.md` — payload shape, signature scheme, the two gotchas.
  Read before touching the webhook.


## Status (2026-11-24)

MVP scope 1–4 built and working against the real AC12. Pushed to
github.com/colepa/Bus-Ridership.

**Files**
- `app.py` — webhook, per-bus state, manifest logic, page/API endpoints
- `verkada_api.py` — Command API calls for "Refresh roster" (doors, access
  levels, groups, users)
- `index.html` — overview of all buses; click one for its manifest. Styled
  after Command (icon rail, pill buttons, dot+text status, "Needs attention"
  event rows) from `mockups/manifest-mockup.html` (static, not served)
- `driver.html` — driver portal for the bus's iPad, at `/driver` (pick a bus) →
  `/driver/<door_id>`. Same server and state as the manager page; uses only
  `/driver/...` endpoints (+ `/photo`), so a sign-in can split roles later.
- `fake_tap.py` — signed fake taps (`--door`, `--type`, `unknown` user)
- `simulate.py` — plays out a route (`board` / `dropoff`) with fake taps
- `fake_buses.json` — `{"buses", "routes", "drivers"}`: buses 3–5 (`fake-bus-3/4/5`),
  Routes 3–5 (`fake-route-N`, the old bus rosters), drivers `fake-driver-3/4/5`.
  Made up, not in Command; loaded at startup, kept on "Refresh roster".
  Bus 5 was the old fake Bus 2 (renamed 2026-10-21).
- `seed_users.py` — adds test users to a real bus's group in Command: Bus 1 =
  49 `busdemo-`, Bus 2 = 45 `busdemo2-` (`--bus 2`; `--delete` removes them).
  Names never repeat across buses.
- `tools/verkada-probe/` — the original capture scripts (webhook + `GET /v2/events`)

**Decisions made (details in `verkada-notes.md`)**
- Each door in Command = one bus. Every door in the org is listed.
- One reader per bus, taps toggle on/off. No In/Out doors (student
  compliance risk). Taps stored by `event_id`; on/off recomputed from sorted
  taps each time; 3 s debounce for testing (30 s planned for real use).
- Only `door_keycard_entered_accepted` boards. `door_unlocked`/`door_locked`
  ignored. `door_keycard_entered_rejected` → alert (now almost always an
  unknown card, see Routes), never counted as boarding.
- Routes (2026-11-24): students belong to a route, not a bus, so a route can
  run on any bus (breakdowns, driver swaps). In Command: one access group per
  route named `Route ...` (students + its driver), one `Bus Drivers` group,
  and every route group + Bus Drivers can open **every** bus door. So Command
  accepts any student on any bus; the app decides wrong bus (student not on
  the roster of the route running on that bus). Chosen over swapping access
  levels by API, which needs signal on the bus at route start. Wrong-bus
  alerts still need signal to reach the iPad; offline = late, not lost
  (buffering not yet verified).
  "Refresh roster" → `state["routes"]` / `state["drivers"]`
  (`verkada_api.fetch_command`; group list endpoint field names not yet
  verified live). A running route's roster is copied to `bus["roster"]` at
  start (and updated on refresh). Schedules ignored.
- Driver card = route start/stop (`driver_tap` in app.py): nothing running →
  start the driver's route on this bus; their route running here → end it;
  another route running here → red "Route not started" on the iPad, nothing
  changes. 10 s debounce + event_id check per driver. Driver taps are never
  riders.
- Breakdown: driver taps a different bus while their route still runs →
  route ends on the old bus with `transferred_to`, anyone aboard shows
  "Transferred" (not "never tapped off"), route starts fresh on the new bus;
  students tap on again there. History shows two runs.
- Any non-driver scan (accepted or rejected) with no route running is
  ignored entirely (2026-11-25): no alert, nothing to resolve. Old
  `no_route` alerts in saved history still display.
- "Start route" by hand (forgotten card) = route picker on the manager page
  and driver page (`POST .../route/start {"route_id"}`), same transfer
  rules. Starting a route moves the previous one (with a roster snapshot)
  into `state["past_routes"]`, then clears it. Parent texts say
  "Route 12 (Bus 3)".
- Student lookup (proposal priority 2): search bar + Students page; student
  page shows where they are now and every past route (rode, no show, wrong
  bus, rejected, never tapped off). No stop or video column yet — no GPS,
  video is the next feature. `simulate.py history` makes 10 days of fake past
  routes (marked `"demo": true`, replaced on re-run).
- Video (proposal priority 3): camera = the one linked to the door in Command,
  from `camera_info.inside_camera_id` in the webhook; stored per tap and per
  bus. Clip icon opens a pop-up player: `/clip/stream` → `/clip/playlist.m3u8`,
  which fetches Verkada's HLS playlist and trims the extra chunk past the end
  (see verkada-notes "Gotcha"), for 5 s before → 5 s after the scan (`CLIP_BEFORE`/`CLIP_AFTER`
  in app.py; nothing stored, streamed per click), played with hls.js (CDN).
  "Open in Command" uses `/clip` (Get Link to Footage). Stream is hevc (no
  `codec=h264`: it 404s once footage is filed to the camera's SD card), so
  clips need Chrome/Safari on a Mac. One streaming token reused for 25 min
  (Verkada caps unexpired tokens). Verified 2026-10-13 on old and fresh clips. Fetched on click,
  never in the webhook. `org_id` for streaming is learned from the webhook.
  Fake buses can borrow a real camera with an optional `"camera_id"` in
  `fake_buses.json`.
- UI redesigned 2026-10-14 to mimic Command (see "UI" section above). Bus
  page priority: problems first ("Needs attention", with an all-clear state),
  then counts vs roster, then "Last scan N min ago" so stale data isn't
  mistaken for all clear, then passengers grouped Aboard / Not boarded /
  Dropped off (collapsed). One route button: Start when no route is
  running, End while en route. Labels switch to "Still on bus" / "No show"
  after the route ends. Student page uses the same header/cards/table style.
- Resolve (2026-10-19): one-click "Resolve" on each Needs attention row.
  Stored per route in `bus["resolved"]` = {key: time}, keys `alert:<event_id>`,
  `wrong_bus:<user_id>`, `never_off:<user_id>`; moved into `past_routes` with
  the route. Resolved issues drop out of counts/overview, show in a collapsed
  "Resolved" group on the bus page and as "Resolved <time>" on the student
  page. No un-resolve, no note, no "who" (no auth).
  "Never tapped off" uses the same key but the button says "Mark as dropped
  off": `compute_manifest` then counts the student as off the bus
  (`marked_off` = time), and the student page shows them as dropped off.
- Photos (2026-10-19): "Refresh roster" also downloads each roster user's
  Command profile photo (`GET /access/v1/access_users/user/profile_photo`,
  404 = none) to `photos/<user_id>.jpg` (gitignored). Page loads `/photos`
  and shows the photo, or initials if none. A photo failure doesn't undo the
  roster. Not yet verified on real hardware.
- Parent SMS (2026-11-02, step 1 of 2): each counted accepted tap texts
  "<name> got on/off <bus> at 7:42 AM." to the number in `parents.json`
  (`{user_id: "+1..."}`, gitignored; only listed students get texts). Sent
  through Twilio's REST API with httpx, after the webhook replies (FastAPI
  BackgroundTasks). Debounced and retried taps don't text. `SMS_ENABLED=false`
  in `.env` just prints the text. Twilio approved 2026-11-23.
- Parent video (2026-11-23, step 2; GIF → MP4 2026-11-30): text + clip go
  out together as one MMS (`send_parent_text` in app.py). Sent as soon as
  the footage exists (2026-11-30): `wait_for_footage` tries 8 s after the
  clip ends, retries every 3 s until Verkada's playlist covers the clip end
  (`playlist_end`), gives up at 60 s and uses what's there. ~11 s after the
  tap in a simulated test; not yet timed on the real camera. Clip: 3 s before → 3 s after a real tap;
  5 s before → 1 s after a driver Board/Unboard. Driver overrides text too,
  with "(marked by the driver)". "Mark as dropped off" doesn't text.
  Was a GIF (worked, 263–509 KB) but on iPhone + Verizon it arrived as a
  tap-to-open "image_1.gif" file, so now an MP4: ffmpeg reads the same
  trimmed playlist as the player → H.264, 480 px, 15 fps, no sound, capped
  600 kbps (~100–450 KB) in `mms_clips/<random>.mp4` (gitignored), served at
  `/mms/<name>.mp4` for Twilio to fetch via `PUBLIC_URL` (.env, the ngrok
  URL), deleted 10 min after sending. Any failure (no camera, ffmpeg,
  Verkada) → text goes alone. Needs ffmpeg on the Mac. GIF verified on real
  footage + Twilio + phone 2026-11-30; MP4 tested on a fake clip only.
- Driver portal (2026-11-05): one server, separate page (a second server
  would need a second ngrok tunnel and proxy everything; role separation is an
  auth job, later). Live updates by server-sent events (`/driver/<bus>/events`,
  `notify()` in app.py), not polling: instant, ~1 ngrok request per page load;
  30 s backup reload. Layout (simplified 2026-11-05): one page, no rail/tabs —
  bus name + Live + headcount + route button, search box (same look as the
  manager's, 2026-11-24; searches this bus's students only, picking one
  scrolls to their row and outlines it for 3 s — no student page here),
  Issues, then every student A–Z with a Board/Unboard button. Phone layout (≤700 px): two-line rows. Unknown
  cards show as "Unknown card" everywhere; on the manager page, hovering
  the row shows the number (cut to 16 chars), clicking the number opens a pop-up
  with the full number + Copy. The driver page never shows the number. Each counted scan shows a big photo + name for 3 s
  with "On Route 12 ✓" ("Boarded" / "Dropped off"); wrong bus ("Not on
  Route 5 · Belongs to Route 3"), rejected and no-route scans stay up, in the
  same color as their Issues row (wrong bus red, card/no-route yellow), with
  Close (hide; issue stays in the list) and Dismiss (resolve it, behind the
  same confirm as the list). Driver card taps get a dark "Driver card" band
  and a smaller photo (Started Route N, or why not). Driver tap-off = "Ended
  Route N" plus every open issue listed in the pop-up, which stays until
  Close; all clear = gone after 3 s. Driver can Board / Unboard (en route
  only) and Dismiss / Mark as dropped off, each behind a confirm. Board/Unboard
  = an extra tap `driver-<n>` with `"override": True` (skips debounce, so the
  toggle logic does the rest); Dismiss = same `resolved` key as Resolve. Every
  driver action goes in `bus["driver_log"]` with the bus camera and time; clip =
  the moment the button was pressed. Manager page: no separate panel (too
  alert-like); a tiny outlined tag after the status,
  "Driver override" or "Manager override" (= someone pressed "Mark as dropped
  off" on the manager page), on passenger, student-history and Resolved rows.
  A marked-off ride's Off column shows the time it was marked. `driver_log` still holds every action. Board/Unboard texts parents (see Parent video). Driver can Start/End route.
  Not yet tested on the iPad over ngrok (check the ngrok warning page doesn't
  block the events stream).
  Scan sounds (2026-12-01): each scan pop-up plays a Web Audio tone
  (`SOUNDS` in driver.html, no files): ding = counted tap (incl. Board/Unboard),
  low double = rejected/unknown card, high-low alarm ×3 = wrong bus / no
  route, soft rise = any driver card tap. Silent until the page is touched
  once (Safari rule). Not yet heard on the iPad.
- Access over ngrok (2026-12-01): `mac_only` middleware in app.py. A request
  with `X-Forwarded-For` (ngrok adds it; localhost doesn't) may only reach
  `/webhook`, `/mms/...`, `/driver/login`, the driver page HTML (`/driver`,
  `/driver/<door_id>`); `/driver/...` data, events, `/photo/...`, `/bus.png`
  need a signed-in driver (401 otherwise); everything else 403. Keep uvicorn
  on 127.0.0.1. Driver PIN = their Verkada Access PIN (`entry_code` from Get
  Access User, verified 2026-12-01), stored as `state["drivers"][id]["pin"]`
  on Refresh roster (fake drivers: `"pin"` in fake_buses.json, 3333/4444/5555).
  Never in a response, log or print. Right PIN → random token cookie, kept
  in `state["sessions"]` (survives restarts) until midnight or "Sign out"
  (`/driver/logout`; button on the driver bus list only, and only when signed
  in over ngrok); any driver, any
  bus; 1 s pause on a wrong PIN, no lockout. Overrides/dismisses log
  `by`/`by_name`; parent text says "(marked by <name>)". Manager page pops up
  drivers with no PIN (first load per tab + after Refresh roster). Tests:
  `bash tools/test_access.sh` with the server running.
- Drivers page (2026-12-01): manager page `#drivers` / `#driver/<id>`
  (rail wheel icon + tab), from `GET /drivers` and `/drivers/<id>` (not under
  `/driver/`, so ngrok gets 403; no PIN in responses). A run belongs to a
  driver only if their card started it (`driver_id`, stored on past_routes
  from now on; older ones match by driver name); hand-started runs show on no
  one's page. Issues per run = `run_issues` (list_flags with nothing
  resolved, then marked resolved). AM/PM = start before/after noon. Running
  row → bus page; others expand to their issues. `simulate.py history` now
  sets each made-up route's driver (by name).
- Backfill dropped from scope — testing is stationary with good connectivity.

**How to run**
1. `uv run uvicorn app:app --port 8000 --reload --timeout-graceful-shutdown 2`
   (`--reload` picks up `app.py` edits; `index.html` is re-read on every page
   load anyway; the timeout stops a reload hanging on an open driver page)
2. `ngrok http 8000 --url https://hatchery-tactical-moneyless.ngrok-free.dev`
   (permanent free domain; webhook in Command points at `<that>/webhook`)
3. Open the dashboard at `http://localhost:8000`, **not** the ngrok URL —
   the 2 s polling would burn ngrok's 20k requests/month free cap.
4. Driver iPad: `<ngrok URL>/driver`, pick the bus, Share → Add to Home Screen.

**Not yet verified on real hardware**
- "Refresh roster" against the live API. The docs don't name the door-id
  field in Get Doors; if the terminal prints `door with no id field`, fix the
  key lookup in `verkada_api.fetch_buses`.

**Open ideas, not started**
- Rejected-but-boarded students make the headcount one short (shown as alert).
- Sync-from-Verkada button using `GET /v2/events` if backfill comes back.
