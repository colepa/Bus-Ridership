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

**Not in the MVP:** GPS tracking or maps (no Verkada API; only the driver iPad's
location stamped on each scan, see Status) · video clips · database or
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
pills), gray initials avatars, tall list rows. Status colors, same on every
page and both portals: blue = aboard, green = dropped off, red = only
left on bus (never tapped off / still on bus), amber = wrong bus, card
problems (rejected, unknown, no route) and absent, gray = not boarded / transferred. Reuse those patterns rather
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
- `index.html` — overview of all buses; click one for its manifest. Reports
  tab (second rail icon) with filters and CSV export. Styled
  after Command (icon rail, pill buttons, dot+text status, "Needs attention"
  event rows) from `mockups/manifest-mockup.html` (static, not served)
- `driver.html` — driver portal for the bus's iPad, at `/driver` (pick a bus) →
  `/driver/<door_id>`. Same server and state as the manager page; uses only
  `/driver/...` endpoints (+ `/photo`), so a sign-in can split roles later.
- `fake_tap.py` — signed fake taps (`--door`, `--type`, `unknown` user)
- `simulate.py` — plays out a route (`board` / `dropoff`) with fake taps
- `demo.py` (2026-12-07) — PM-meeting shortcuts, ids hard-coded: `reset`
  (server stopped: `state.base.json` → `state.json`), `fill` (history + `all`
  + a rejected scan on Bus 5), then `driver` / `crowd` / `cole` / `wrong` /
  `unknown` / `crowd-off` on School Bus #1. `state.base.json` (gitignored
  via `state.*.json`) = state with no routes and no history.
- `fake_buses.json` — `{"buses", "routes", "drivers"}`: buses 3–5 (`fake-bus-3/4/5`)
  only. Made up, not in Command; loaded at startup, kept on "Refresh roster".
  Bus 5 was the old fake Bus 2 (renamed 2026-10-21). Routes 3–5 and drivers
  Stephen Smith (was Dana Ortiz) / Marcus Bell / Priya Shah moved to Command 2026-12-02 (routes
  and drivers are now empty here). Fake bus N runs "Route N" in simulate.py.
  `"hidden_doors"`: real Command doors to leave out (School Bus #2
  2026-12-07 → 12-08, now empty again); see Decisions.
- `seed_users.py` — test users in Command, one entry per route in `ROUTES`
  (`--route N`; `--rename`, `--delete`): Route 1 = 49 `busdemo-`, Route 2 =
  45 `busdemo2-`, Routes 3–5 = 52/44/38 `busdemo3/4/5-` + driver
  `busdemoN-driver`. For Routes 3–5 it also creates the "Route N" group, puts
  the driver in it + Bus Drivers, asks for their PIN (getpass, never stored),
  and adds the group to every access level Bus Drivers is in. Every student
  has a different first name (2026-12-02, `FIRST` sliced per route).
- `tools/verkada-probe/` — the original capture scripts (webhook + `GET /v2/events`)

**Decisions made (details in `verkada-notes.md`)**
- Each door in Command = one bus. Every door in the org is listed, except
  `hidden_doors` in fake_buses.json (2026-12-07, `hidden_doors()` in app.py):
  dropped from state at startup, skipped by Refresh roster, webhook taps
  ignored. Their past runs stay in history. With Bus #2 hidden there's no
  spare bus, so `simulate.py history` makes no breakdowns (no "Transferred").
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
- "Start route" by hand (forgotten card, 2026-12-03): the driver radios
  dispatch; the manager page's bus page has **Start route** (pop-up: each
  route with its driver → confirm, `POST /bus/<id>/route/start
  {"route_id"}`), same transfer rules. Drivers can't start routes on the
  iPad (a PIN works from anywhere; the card proves they're at the bus). The
  run gets the route's driver and `"started_by": "manager"` (vs `"card"`;
  missing on older runs = card): small "Manager start" tag on the bus page,
  and only then an End route button on the driver's iPad
  (`/driver/<id>/route/end` refuses card-started routes: end with the card).
  simulate.py sends `"as_card": true` so its runs look card-started. Starting a route moves the previous one (with a roster snapshot)
  into `state["past_routes"]`, then clears it. Parent texts say
  "Route 12 (Bus 3)".
- Student lookup (proposal priority 2): search bar + Students page; student
  page shows where they are now and every past route (rode, absent, wrong
  bus, rejected, never tapped off). A running route gets its own "Current
  route" panel (Live) above "History", which lists finished routes only
  (2026-12-03). A student on any bus (even the wrong one) doesn't also
  get a "Not boarded" row for their own route's bus. Header (2026-12-03):
  name, then "3 contacts ›" (blue link; "No contacts" in gray if none) in
  place of the old status line (status is in the Current route panel).
  The link opens a pop-up "<name>'s contacts": one row per parent number
  (initials, guardian name, phone; small outlined "Texts" tag on numbers
  that get texts). `contactsLink` / `openContacts` in index.html. Assigned route shows
  on the right of the header (bus badge + "Assigned to"). Current route
  rows are tall and tinted with a light status color. Unresolved "Never
  tapped off" rides (any date) get the same treatment in their own panel
  at the very top, with "Mark as dropped off" (`/run/.../resolve`, works
  for a bus's current route too); once marked they drop back into History.
  A "never tapped off" stops being an issue everywhere (bus page, past
  run, overview counts, Drivers page, driver iPad, student page top panel)
  once the student taps on any bus after that route ended (`rode_later`
  in app.py). It stays in the records as a plain "Never tapped off" / "Still on
  bus" row (student History, bus page passenger list), with no extra note. No stop column (GPS is coordinates
  only, see GPS per scan). `simulate.py history` makes 10 days of fake past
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
  running, End while en route. Labels switch to "Still on bus" / "Absent"
  after the route ends. Student page uses the same header/cards/table style.
- Resolve (2026-10-19): one-click "Resolve" on each Needs attention row.
  Stored per route in `bus["resolved"]` = {key: time}, keys `alert:<event_id>`,
  `wrong_bus:<user_id>`, `never_off:<user_id>`; moved into `past_routes` with
  the route. Resolved issues drop out of counts/overview, show in a collapsed
  "Resolved" group on the bus page and as "Resolved <time>" on the student
  page. No un-resolve, no note, no "who" (no auth). Every Resolve / Mark
  as dropped off on the manager page (bus, past run, student page) asks
  first in a confirm sheet like the driver page's (`ask()`, 2026-12-03).
  "Never tapped off" uses the same key but the button says "Mark as dropped
  off": `compute_manifest` then counts the student as off the bus
  (`marked_off` = time), and the student page shows them as dropped off.
- Wrong bus outcome (2026-12-07): resolving a wrong bus (driver Dismiss, scan
  pop-up Dismiss, manager Resolve, past run) asks "Got off" / "Stayed on"
  (both blue, Cancel gray, no explanation text; the server 400s without one). Saved per route in
  `bus["wrong_bus_outcome"]` = {user_id: "stayed" | "got_off"}, archived with
  the route. Got off while en route and still aboard = an off tap
  (`resolve_wrong_bus`: `override` to skip debounce, `got_off: true`, no
  parent text, no override tag); after the route ended it's just recorded.
  Auto-clear: a wrong-bus rider's accepted tap on a *different bus* (by name)
  after their last tap here clears the alert (`moved_to`, computed like
  `rode_later`, nothing stored). If they were still aboard here and it was
  before this route ended, they count as off. A wrong-bus rider who got off
  (answered "Got off", or scanned elsewhere) is left out of every passenger
  group on the manager bus page and off the iPad's student list; only the
  issue row stays (Resolved group). The webhook pokes the other
  bus's iPad so it redraws at once. Shown as "Stayed on / Got off / Scanned
  on Bus 4 <time>" in the Resolved group and student History, and in the
  Trips notes. Wrong-bus riders are listed first in the manager bus page's
  Aboard / Still on bus group (driver iPad stays A–Z). Bus page and overview
  (`wrong_on` from `/buses`) progress bars
  have an amber "Not on roster" part (after aboard) for wrong-bus riders who
  stayed on or aren't answered yet; got off / scanned elsewhere drop out of it
  and the legend count. "X of Y boarded" stays roster-only. Needs attention
  text: "tried to board this bus" once they got off, else "boarded".
  Not yet tried on real hardware.
- Photos (2026-10-19): "Refresh roster" also downloads each roster user's
  Command profile photo (`GET /access/v1/access_users/user/profile_photo`,
  404 = none) to `photos/<user_id>.jpg` (gitignored). Page loads `/photos`
  and shows the photo, or initials if none. A photo failure doesn't undo the
  roster. Not yet verified on real hardware.
- Parent SMS (2026-11-02, step 1 of 2): each counted accepted tap texts
  lines with a blank line between each (2026-12-04): "<name> got picked up /
  dropped off at 7:42 AM", "Route 12 (Bus 3)", "Near <address>" (only if
  there's an address), "(marked by <driver>)" (Board/Unboard only) to the numbers in `parents.json`
  with texts on (see Parent numbers; gitignored). Sent
  through Twilio's REST API with httpx, after the webhook replies (FastAPI
  BackgroundTasks). Debounced and retried taps don't text. `SMS_ENABLED=false`
  in `.env` just prints the text. Twilio approved 2026-11-23.
- Parent numbers (2026-12-03): `parents.json` = `{user_id: [{"phone",
  "guardian", "consent": "YYYY-MM-DD" | "earlier" | null}]}` (old
  `{user_id: "+1..."}` still loads, as consent "earlier"). Only numbers with a
  consent get texts (`parent_phones`); each tap texts every one of them, one
  video. CSV upload is the only way in (2026-12-03: the student page's
  Parents panel with Add number / consent sheet was removed), and uploaded
  numbers are display only: texts on = consent set by hand in parents.json.
  Shown on the student page via the "N contacts ›" pop-up (see Student
  lookup). Students page: **Upload parent
  numbers** opens a modal copied from Command's Guest "Replace with CSV"
  (2026-12-03): dashed drag-and-drop zone + "select from computer.",
  footer **Download template** link | Cancel / Save (gray until a good file).
  Template = `/parents/template.csv`: every roster student, `user_id,
  student_name, route, guardian_name, phone`, one row per number on file or
  one blank row; phones as "(808) 555-0123" so Excel keeps them text.
  Dropping a file → `/parents/preview` (every row checked: unknown user_id,
  not a US number, same number twice); the drop zone shrinks to the file
  name and the preview table shows under it (only the table scrolls; its
  column names stick to the top), problems first. Result column: "Valid",
  "Already on file", or a short red label ("Invalid number", "Duplicate",
  "Not on roster", "Missing ID"). Hovering a problem opens a white card
  like the overview's "Needs attention" hover, to the left of the label:
  red warning icon, label, reason ("Duplicate" names the earlier line and
  number), "Line N won't be saved." Test files (gitignored):
  `parent-numbers-all-cases.csv` (every result type + a blank-phone row) and
  `parent-numbers-bad-header.csv` (whole file rejected). One
  line "26 numbers for 21 students. 2 rows have problems and won't be
  saved. Replaces the N numbers from your last upload." → Save
  (`/parents/import`) → modal closes, small white card at the bottom
  center for 4 s: green ✓ "Added 295 parent numbers for 229 students" (red
  ⚠ "Upload failed: …" on error; `showToast` in index.html). Matched on `user_id` only. Uploaded numbers come
  in "On file", never texted; Save replaces all earlier uploaded numbers but
  never touches ones with texts on (`merge_parents`). Backup for districts
  without an SIS sync. `parents-sample.csv` (gitignored) = 25 fictional
  (808) 555-01xx numbers from the test roster + 2 bad rows to show the preview.
- Parent video (2026-11-23, step 2; GIF → MP4 2026-11-30): text + clip go
  out together as one MMS (`send_parent_text` in app.py). Sent as soon as
  the footage exists (2026-11-30): `get_footage` tries 8 s after the
  clip ends, retries every 3 s until Verkada's playlist covers the clip end
  (`playlist_end`) AND every chunk downloads (`download_footage`, 2026-12-04:
  we fetch the chunks ourselves into `mms_clips/<name>-parts/`; ffmpeg used to
  fetch them and quietly skipped the not-yet-ready newest chunk → smeared or
  0.1 s videos). At 60 s one last try with what's listed. A video shorter than
  80% of the clip (`MMS_MIN_SHARE`, by ffprobe) isn't sent. ~11 s after the
  tap in a simulated test; not yet timed on the real camera. Clip: 3 s before → 3 s after a real tap;
  5 s before → 1 s after a driver Board/Unboard. Driver overrides text too,
  with "(marked by the driver)". "Mark as dropped off" doesn't text.
  Location (2026-12-04): if the scan has an address by send time (see GPS
  per scan), the text's last line is "Near 1234 Kapiolani Blvd, Honolulu". Address
  only: no coordinates or map link, and nothing if the lookup failed.
  Read when sending, not when the tap arrives; a text with no video waits up to
  `SMS_WAIT_FOR_ADDRESS` (8 s) after the tap for it. Not yet tried live.
  Was a GIF (worked, 263–509 KB) but on iPhone + Verizon it arrived as a
  tap-to-open "image_1.gif" file, so now an MP4: ffmpeg reads the downloaded
  chunks → H.264 baseline 3.1, 640 px, 15 fps, crf 23, no sound, capped
  800 kbps (≤ ~600 KB) in `mms_clips/<random>.mp4` (gitignored), served at
  `/mms/<name>.mp4` for Twilio to fetch via `PUBLIC_URL` (.env, the ngrok
  URL). 10 min after sending it moves to `mms_clips/kept/` (not served); the
  last 5 stay there to compare with what the phone got (`MMS_KEEP_LAST`, 0 =
  delete). File name the phone shows: "Ava-pickup.mp4" / "Ava-dropoff.mp4"
  (`video_file_name`, sent as Content-Disposition on `/mms/...`, 2026-12-04;
  Twilio: ≤ 20 chars, letters/numbers/hyphens; accents dropped, "José" →
  "Jose", "Søren" → "Soren"; not yet tried live).
  MP4 also arrives as a tap-to-open "video_1.mp4" (2026-12-04), same
  as the GIF did, so probably the phone/carrier, not the file: next test =
  save the Twilio number as a contact. Any failure (no camera, ffmpeg,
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
  A marked-off ride's Off column shows the time it was marked. `driver_log` still holds every action. Board/Unboard texts parents (see Parent video). Driver can End route only on a manager-started route (see Start route by hand).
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
  on Refresh roster (all drivers are in Command since 2026-12-02; PINs set by
  seed_users.py). `"pin"` in a fake_buses.json driver still works.
  Never in a response, log or print. Right PIN → random token cookie, kept
  in `state["sessions"]` (survives restarts) until midnight or "Sign out"
  (`/driver/logout`; button on the bus list, waiting screen and bus page
  header, only when signed in over ngrok; goes back to `/driver`); any driver, any
  bus; 1 s pause on a wrong PIN, no lockout. After the PIN (2026-12-03),
  `/driver` opens the bus their route is running on (`/driver/mine`,
  `drivers_bus`: card-started by them or their route started by hand); none
  yet → "Tap your driver card on the bus" screen, which waits on
  `/driver/mine/events` and jumps to the bus when their card starts the route
  (`notify("driver:<id>")` in `driver_tap` and manager Start route); it says
  "Forgot your card? Radio dispatch to start your route." A driver sees only
  their own bus (`driver_can_use`: the bus's route, running or just ended, is
  theirs by `driver_id` or `route_id`); any other `/driver/<id>/...` and
  `/driver/buses` → 403 "Not your bus", and the page goes back to `/driver`.
  The bus page has no back arrow; its header is bus name with the route
  under it (22 px, gray "· ended" / "No route running"), then Live ·
  headcount, End route (manager-started only), Sign out. Since 2026-12-08 the
  Mac's `/driver` asks for a PIN too (`/driver/...` data needs a signed-in
  driver from anywhere; `/photo`, `/bus.png` stay open on the Mac for the
  manager page), so the old bus picker is never shown. Overrides/dismisses log
  `by`/`by_name`; parent text says "(marked by <name>)". Manager page pops up
  drivers with no PIN (first load per tab + after Refresh roster). Tests:
  `bash tools/test_access.sh` with the server running (asks for a driver's PIN).
- Drivers page (2026-12-01): manager page `#drivers` / `#driver/<id>`
  (rail wheel icon + tab), from `GET /drivers` and `/drivers/<id>` (not under
  `/driver/`, so ngrok gets 403; no PIN in responses). A run belongs to a
  driver only if their card started it (`driver_id`, stored on past_routes
  from now on; older ones match by driver name); hand-started runs show on no
  one's page (manager starts since 2026-12-03 carry the route's driver, so they do). Issues per run = `run_issues` (list_flags with nothing
  resolved, then marked resolved). In run lists (driver page, bus History,
  Reports → Routes) the Issues cell is one line, "N issues to review" /
  "All resolved" / "None"; the per-type counts show on hover
  (`issueCounts`, 2026-12-04). AM/PM = start before/after noon.
  List = a grid of cards (2026-12-01; was a table like Students): big photo,
  name, Driving now / Last drove, Route, Today (one line, always "AM ● PM ●":
  pulsing green dot = driving, green ✓ = drove, gray dot = none; times on hover;
  "Last drove today, 7:48 AM" when it ended today; this
  Mac's date), Issues today (unresolved issues on today's runs only: "● N open"
  / "✓ None" / "No runs"; older ones stay on the driver's page — was "Open
  issues" across all runs, dropped because month-old undismissed issues looked
  current). Cards stay the same height. Always 3 cards per row (2026-12-03):
  cards stretch with the window; ≤1000 px they get smaller photo/padding,
  ≤700 px each row stacks label over value.
  Order (set in `/drivers`): driving now, then most recently driven, then never driven A–Z.
  `/drivers` returns `today` + `issues_today` for this. Driver page rows open
  the run (see Bus history). `simulate.py history` now
  sets each made-up route's driver (by name).
- Bus history (2026-12-01): every finished run was already saved whole in
  `past_routes`; now it has pages. Bus page header: **History** button
  (`#bus/<id>/history`, `GET /bus/<id>/runs`: every run on that bus, newest
  first, same columns as a driver's page + Driver). A run =
  `#run/<door_id>/<started_at>` (`GET /run/...`): the bus page drawn from the
  saved run (`run_as_bus` → same `manifest()` as the live page), titled
  "Past route" with its date/time, no route buttons, Resolve / Mark as
  dropped off still work (`POST /run/.../resolve`, saved into that run).
  Student history rows, driver page rows and bus history rows all open the
  run; a run still in progress opens the live bus page instead (`runHash`).
  Bus page header (live and past, 2026-12-02): the route's driver as a big
  photo + name on the right, clicking opens their driver page; nothing for a
  hand-started route. `manifest()` returns `driver_id` (matched by name for
  older runs that only saved the name). `simulate.py` (board / stages / all)
  starts routes with the route's driver (`"driver_id"` in the
  `/bus/<id>/route/start` body; ignored when it comes via `/driver/...`), so
  live simulated buses show a driver too.
  The manager page's Start route came back 2026-12-03 for forgotten cards
  (see Start route by hand); End route stays.
- Back arrow (2026-12-03): the round arrow in page headers acts like the
  browser's Back once you've moved between pages in the tab (`cameFromApp`
  in index.html); on a pasted link / reload it goes to the fixed parent page.
  Tooltip is just "Back". "Not found" / "still running" redirects use
  `location.replace` so Back doesn't bounce off them.
- Reports (2026-12-03): the rail now has two icons: **Student Ridership** (bus
  icon; the Buses / Students / Drivers tabs, everything built before) and
  **Reports** (`#reports`). Reports swaps the header: title "Reports", tabs
  **Trips** (`#reports`, one row per student per route run, built from
  `student_rows`, so it matches the student page) and **Routes**
  (`#reports/routes`, one row per run: `run_summary` + roster size, absent,
  started by); search box and Refresh roster hidden. Filter pills like
  Command's (gray once set); click opens a menu copied from Command's (white
  card, picked choice light blue + check; `toggleMenu`, closes on outside
  click / Escape). Time Range = Command's exact choices (2026-12-04): Past
  hour / 24 hours / 7 days / 30 days (default) / Past Year, rolling back from
  now, or Custom... with two date boxes (whole days, any distance back). A
  run counts if anything happened on it in the range (start, a scan, or its
  end); a route left running for days with nothing new drops out
  (2026-12-04 fix: it used to count as "running until now"). Bus, Route, Driver, plus on Trips
  Result ("Open issues" or one status) and a student name search; Clear All;
  **Export** = `/reports/<kind>.csv` with the same filters, so the CSV is
  what's on screen. Screen shows the first 1,000 rows. Not redrawn every 2 s
  (it would close an open menu); reloads on each filter change. Endpoints
  `/reports/options`, `/reports/trips[.csv]`, `/reports/routes[.csv]`
  (filters in the query string, see the comment in app.py); Mac only by
  `mac_only`. Results use the pages' words (`TRIP_RESULTS` = `STATUS` in
  index.html, + "Unknown card" rows on bus/driver trips, no card number).
  Times on a later day than the run carry the date. Bus History, student
  History and driver "Routes driven" panels have a small **Export CSV**
  (`exportLink`: every trip, all time, for that bus / student / driver).
  Not built: saved reports, multi-select, column picker, paging.
  Tables (2026-12-04): fixed column widths (`table.report` + `<colgroup>`);
  long route/bus, driver, student names and notes cut off with "…" like
  Command (full text on hover), so the table no longer scrolls sideways
  (still does under ~900 px). ⋯ at the right end of the header row opens a
  "Columns" menu like Command's Users list (`REPORT_COLS` in index.html;
  choice kept in this browser's localStorage). Always shown, not in the menu:
  Trips = Date, Route · bus, Student, Result; Routes = Date, Route · bus,
  Riders, Issues. Trips also has "Boarding location" / "Drop-off location" (address,
  or coordinates if the lookup failed), off by default, and Driver is off
  by default on Trips. Column widths are shares (`w`) of whatever is shown,
  so turning everything on squeezes evenly; headers stay one line ("…"). Export always has
  every column regardless.
- GPS per scan (2026-12-04): no Verkada GPS API, so the driver iPad's
  location stands in. driver.html keeps the latest fix (`watchPosition`, no
  requests); each on/off/rejected scan on the events stream (now carries
  `event_id`) POSTs it once to `/driver/<bus>/location` → `tap["loc"]` /
  `alert["loc"]` = `{lat, lng, acc}`. Board/Unboard sends it in the override
  body. Not sent if the fix is >30 s old; ignored by the server if it arrives
  >30 s after the tap (iPad was offline) or the scan already has one (first
  wins). Driver cards: none. Only while the portal is open on screen, only
  on an iPad with GPS (cellular). Address, not coordinates (2026-12-04): after
  saving, a background task asks OpenStreetMap's free Nominatim reverse geocoder
  (no key; 1 request/s, `geocode_lock`; cached per ~10 m spot in memory, so a
  stop full of kids = one lookup) and stores `loc["address"]` = "1234
  Kapiolani Blvd, Honolulu" (house number + road, city). Shown as a link to
  Google Maps (still by lat/lng): a pin icon right of the camera icon on bus
  page passenger rows (boarding spot for aboard, drop-off spot for dropped
  off) and in student History On/Off cells (`place()`); hover = white card
  like "Needs attention": address ("No address" until it arrives or if the
  lookup failed), 400 px wide; passenger group boxes have no overflow: hidden
  so it isn't cut off. No location = crossed-out pin, like no camera.
  Sub line reads "Picked up at 7:42 AM · dropped off at 3:16 PM".
  "Boarding location" / "Drop-off location" in the Trips CSV (coordinates only if no
  address). Address lookup not yet tried live. No map, no trail, no rolling updates. On this Mac the driver page
  uses the Mac's location, handy for testing with fake_tap.py. Not yet tried
  on the iPad.
- Helix (2026-12-14): two Helix event types, "Wrong bus" and "Left on bus"
  (`HELIX_TYPES` / `send_helix` in app.py, `helix_event_type` /
  `post_helix_event` in verkada_api.py), posted on the bus camera in the
  background so admins get Command alerts (Alerts → Helix alert, "All
  events" on the type → users/group; set up in Command, not code). Wrong bus
  = a wrong-bus student's first boarding per route, at the scan time
  (student, route, bus, assigned_route). Left on bus = at route end (card,
  manager End route, iPad End route), one per "Never tapped off" student, at
  the end time (student, route, bus). Not on transfers. Types are made on first
  use (or found by name), ids saved in `state["helix_types"]`. No camera →
  skipped; failures only printed. API key needs Helix Read/Write. Not yet
  tried live; Helix's "20 characters per field" limit may cut long names.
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
