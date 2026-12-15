"""Play out a route with fake taps, so the page looks like a real morning.

With the app running on port 8000:

    uv run python simulate.py board                       # every fake bus
    uv run python simulate.py board fake-bus-5 fake-bus-3 # just these
    uv run python simulate.py board <door_id>=<route_id>  # a real bus: say which route it runs
    uv run python simulate.py dropoff                     # every bus
    uv run python simulate.py board --seconds 20          # faster (default 90)
    uv run python simulate.py history                     # 10 school days of past routes
    uv run python simulate.py history --days 20
    uv run python simulate.py history --messy --days 3    # lots of issues, none resolved
    uv run python simulate.py stages                      # buses 3-5 at different points
    uv run python simulate.py all                         # every state, over ~30 s
    uv run python simulate.py walkthrough                 # driver cards + pop-ups, one Enter at a time

walkthrough: every driver-page pop-up and route scenario on fake buses 4 and 5,
         one step per Enter: no route, driver starts Route 5, right student,
         wrong-route student, unknown card, another driver, tap off,
         breakdown (Route 5 moves to Bus 4), driver ends the route.
         Open the pages it prints first.

Each bus runs a route: fake-bus-N runs the route named "Route N". For
any other bus, write <door_id>=<route_id> (route ids are on /routes). Routes
are started from here without a tap, but in the route driver's name (so the
bus page and Drivers page show them); to test a real driver card tap, use
fake_tap.py with a driver's user_id.

all:     plays out every state on buses 3-5 (or three door_ids) over ~30 s.
         Bus 3: mid-route, with a wrong-bus scan and an unknown card.
         Bus 4: route ends with one student never tapped off; its unknown
         card is resolved. Bus 5: still boarding. Doesn't touch history.

stages:  starts a route on each bus and puts it at a different point right
         away: boarding (half the roster on), halfway (most on, half of
         those dropped off), almost done (most on, 85% dropped off). Default
         buses are fake-bus-3, -4, -5; or name up to three door_ids.

board:   starts the route (the previous one goes to history), then over
         --seconds taps on ~90% of each roster in random order. The rest stay
         "Not boarded yet". Each bus also gets one rejected tap from a card
         assigned to nobody.
dropoff: taps off everyone on the bus except one student. Press "End route"
         on the page afterwards to see the "Never tapped off" warning.
history: makes up an AM and PM route per bus for each past school day, for
         student lookup and the Drivers page. Mostly normal rides, plus
         absences, wrong-bus scans, unknown cards, rejected scans, "never
         tapped off", the odd breakdown onto a spare bus (any bus not being
         simulated), and the odd substitute driver (no driver card). Most
         issues are resolved, except about half on the latest day. The rates
         are the constants just above fake_rides. Running it again replaces the made-up
         history; real routes are kept. Use --days 20 for more.
         --messy: every route gets a "never tapped off" and an unknown card,
         most get a rejected student scan, more absences, and nothing is
         resolved. For testing Resolve / Mark as dropped off.

Works on the real bus too (use its door_id from the page URL, =route_id), once
"Refresh roster" has loaded the routes. All taps are fake; nothing goes to Command.
"""

import random
import sys
import time
import uuid
from datetime import date, datetime, timedelta

import httpx

from fake_tap import send_tap

APP = "http://localhost:8000"
REJECTED = "door_keycard_entered_rejected"


def pop_flag(args, flag, default):
    if flag not in args:
        return default
    i = args.index(flag)
    value = args[i + 1]
    del args[i:i + 2]
    return value


def route_named(name):
    """The route (as /routes gives it) called e.g. "Route 3". Routes 3-5 are real
    Command groups since 2026-12-02, so their ids are Command group ids."""
    for route in httpx.get(f"{APP}/routes").json():
        if route["name"] == name:
            return route
    sys.exit(f'No route named "{name}". Press "Refresh roster" on the page first.')


def split_target(arg):
    """"fake-bus-3" -> ("fake-bus-3", <id of "Route 3">); "<door>=<route>" -> (door, route)."""
    if "=" in arg:
        door_id, route_id = arg.split("=", 1)
        return door_id, route_id
    if arg.startswith("fake-bus-"):
        return arg, route_named("Route " + arg.removeprefix("fake-bus-"))["route_id"]
    sys.exit(f"Which route does {arg} run? Write it as {arg}=<route_id> (route ids are on /routes).")


def start_route(target):
    """End whatever is running on the bus, start its route as its driver (the first
    one in the route's group, if any). Returns the door_id."""
    door_id, route_id = split_target(target)
    route = next((r for r in httpx.get(f"{APP}/routes").json() if r["route_id"] == route_id), None)
    driver_id = route["driver_ids"][0] if route and route["driver_ids"] else None
    httpx.post(f"{APP}/bus/{door_id}/route/end").raise_for_status()
    r = httpx.post(f"{APP}/bus/{door_id}/route/start",
                   json={"route_id": route_id, "driver_id": driver_id, "as_card": True})
    if r.status_code != 200:
        sys.exit(f"{door_id}: couldn't start {route_id}: {r.text}")
    return door_id


def plan_boarding(target, seconds):
    """Start the route and return [(delay, door_id, user_id, name, kind), ...]."""
    door_id = start_route(target)
    roster = httpx.get(f"{APP}/bus/{door_id}").json()["not_boarded"]
    riders = random.sample(roster, round(len(roster) * 0.9))
    plan = [(random.uniform(0, seconds), door_id, s["user_id"], s["name"], None) for s in riders]
    plan.append((random.uniform(0, seconds), door_id, "unknown", "", REJECTED))
    print(f"{door_id}: route started, {len(riders)} of {len(roster)} will board")
    return plan


def plan_dropoff(door_id, seconds):
    on_bus = httpx.get(f"{APP}/bus/{door_id}").json()["on_bus"]
    leaving = on_bus[1:]   # the first one "forgets" to tap off
    if on_bus:
        print(f"{door_id}: {len(leaving)} tap off, {on_bus[0]['name']} stays on")
    return [(random.uniform(0, seconds), door_id, s["user_id"], s["name"], None) for s in leaving]


# stage name -> (share of roster that boarded, share of those already dropped off)
STAGES = {
    "boarding":    (0.5, 0.0),
    "halfway":     (0.9, 0.5),
    "almost done": (0.9, 0.85),
}


def make_stages(targets):
    """Put each bus at a different point in its route, right now."""
    ons, offs = [], []
    for target, stage in zip(targets, STAGES):
        boarded_share, off_share = STAGES[stage]
        door_id = start_route(target)
        roster = httpx.get(f"{APP}/bus/{door_id}").json()["not_boarded"]
        riders = random.sample(roster, round(len(roster) * boarded_share))
        leaving = riders[:round(len(riders) * off_share)]
        ons += [(door_id, s) for s in riders]
        offs += [(door_id, s) for s in leaving]
        print(f"{door_id}: {stage} - {len(riders)} of {len(roster)} on, {len(leaving)} off")

    for door_id, s in ons:
        send_tap(s["user_id"], s["name"], door_id)
    if offs:
        time.sleep(4)   # past the app's 3 s debounce, so the second tap counts as "off"
        for door_id, s in offs:
            send_tap(s["user_id"], s["name"], door_id)
    print("Done.")


def make_all(targets):
    """Every state the page can show, played out over about 30 s on three buses:
      bus A: mid-route - most on, half of those off, a wrong-bus scan, an unknown card
      bus B: route ended - one student never tapped off, an unknown card (resolved)
      bus C: still boarding - half the roster on so far
    """
    if len(targets) != 3:
        sys.exit("all needs exactly three buses (default fake-bus-3 fake-bus-4 fake-bus-5)")
    door_ids = [start_route(t) for t in targets]
    mid, done, early = door_ids
    rosters = {}
    for door_id in door_ids:
        rosters[door_id] = httpx.get(f"{APP}/bus/{door_id}").json()["not_boarded"]

    def taps(door_id, students, start, end, kind=None):
        """One tap per student at a random moment between start and end seconds."""
        return [(random.uniform(start, end), door_id, s["user_id"], s["name"], kind) for s in students]

    # Taps on happen in 0-12 s, taps off in 16-28 s (past the app's 3 s debounce).
    plan = []
    stray = rosters[early].pop()   # a bus C student who scans on bus A instead

    riders = random.sample(rosters[mid], round(len(rosters[mid]) * 0.9))
    plan += taps(mid, riders, 0, 12)
    plan += taps(mid, riders[:len(riders) // 2], 16, 28)
    plan += taps(mid, [stray], 0, 12)   # accepted (every student opens every bus), flagged wrong bus
    plan.append((random.uniform(0, 12), mid, "unknown", "", REJECTED))
    print(f"{mid}: mid-route, {len(riders)} board, {len(riders) // 2} get off, "
          f"{stray['name']} scans on the wrong bus, one unknown card")

    riders = random.sample(rosters[done], round(len(rosters[done]) * 0.9))
    plan += taps(done, riders, 0, 12)
    plan += taps(done, riders[1:], 16, 28)
    plan.append((random.uniform(0, 12), done, "unknown", "", REJECTED))
    print(f"{done}: {len(riders)} board, all but {riders[0]['name']} get off, then the route ends")

    riders = random.sample(rosters[early], len(rosters[early]) // 2)
    plan += taps(early, riders, 0, 28)
    print(f"{early}: still boarding, {len(riders)} of {len(rosters[early]) + 1} on")

    play(plan)

    # End bus B's route, then resolve its unknown card so the "Resolved" group shows too.
    httpx.post(f"{APP}/bus/{done}/route/end").raise_for_status()
    for alert in httpx.get(f"{APP}/bus/{done}").json()["alerts"]:
        if alert["user_id"] is None:
            httpx.post(f"{APP}/bus/{done}/resolve", json={"key": f"alert:{alert['event_id']}"})
    print(f"{done}: route ended, unknown card resolved")


def play(plan):
    """Send every tap at its planned moment, all buses interleaved."""
    start = time.time()
    for delay, door_id, user_id, name, kind in sorted(plan):
        time.sleep(max(0, start + delay - time.time()))
        r = send_tap(user_id, name, door_id, kind or "door_keycard_entered_accepted")
        label = "REJECTED " + (name or "card") if kind == REJECTED else name
        print(f"  +{delay:5.1f}s  {door_id}  {label}  -> {r.status_code}")


def at(day, hour, minute):
    """Epoch seconds for a local time on a given day."""
    return int(datetime(day.year, day.month, day.day, hour, minute).timestamp())


def past_school_days(count):
    days, d = [], date.today()
    while len(days) < count:
        d -= timedelta(days=1)
        if d.weekday() < 5:          # Mon-Fri
            days.append(d)
    return days


# How often things go wrong in made-up history (per route).
NO_SHOW = 0.06            # each student
NEVER_OFF = 0.10          # one student never taps off
UNKNOWN_CARD = 0.15       # a card assigned to nobody
REJECTED_STUDENT = 0.08   # a rostered student's scan is rejected (then they tap again)
BREAKDOWN = 0.05          # the bus breaks down; the route moves to a spare bus
NO_DRIVER_CARD = 0.07     # a substitute not in Command drove; the route was started by hand
RESOLVED_OLD = 0.9        # share of issues someone resolved, before the most recent day...
RESOLVED_LAST_DAY = 0.5   # ...and on it
BREAKDOWN_GAP = 6 * 60    # seconds from the breakdown to the route starting on the spare bus


def fake_rides(roster, day, am, skip, wrong_bus_riders):
    """Made-up rides for one route: [(user_id, name, on, off or None)], plus
    the route's start time. AM: students board at stops 7:05-7:40 and all get
    off at school ~8:00. PM: everyone boards at school 3:00-3:08 and gets off
    at stops 3:20-4:10.
    skip: students riding a different bus this route (they don't show here).
    wrong_bus_riders: students from other routes who ride this bus instead."""
    start = at(day, 7, 0) if am else at(day, 15, 0)
    rides = []
    for user_id, name in roster.items():
        if user_id in skip or random.random() < NO_SHOW:
            continue
        if am:
            on = start + random.randint(5 * 60, 40 * 60)
            off = at(day, 7, 58) + random.randint(0, 4 * 60)
        else:
            on = start + random.randint(0, 8 * 60)
            off = start + random.randint(20 * 60, 70 * 60)
        rides.append((user_id, name, on, off))
    if rides and random.random() < NEVER_OFF:
        i = random.randrange(len(rides))
        rides[i] = rides[i][:3] + (None,)
    for user_id, name in wrong_bus_riders:   # on and off, like everyone else
        on = start + random.randint(5 * 60, 30 * 60)
        rides.append((user_id, name, on, on + random.randint(15 * 60, 40 * 60)))
    return rides, start


def fake_alerts(rides, start):
    """Rejected scans for one route: {event_id: alert}."""
    alerts = {}
    if random.random() < UNKNOWN_CARD:
        alerts[str(uuid.uuid4())] = {"user_id": None, "name": None,
                                     "card": f"102|{random.randint(10000, 99999)}",
                                     "time": start + random.randint(5 * 60, 30 * 60)}
    if rides and random.random() < REJECTED_STUDENT:
        user_id, name, on, _ = random.choice(rides)   # rejected, then got on with the next tap
        alerts[str(uuid.uuid4())] = {"user_id": user_id, "name": name, "card": None, "time": on - 20}
    return alerts


def build_route(door_id, bus_name, route_name, roster, rides, alerts, started_at, ended_at,
                transferred_to, resolve_chance):
    """One past route in the shape of state["past_routes"], with some issues resolved.
    rides here are already only this run's: (user_id, name, on, off or None)."""
    taps = {}
    for user_id, name, on, off in rides:
        taps[str(uuid.uuid4())] = {"user_id": user_id, "name": name, "time": on}
        if off is not None:
            taps[str(uuid.uuid4())] = {"user_id": user_id, "name": name, "time": off}

    # The same issues the bus page would list (see list_flags in app.py), and when
    # each one got its "Resolve" / "Mark as dropped off" press.
    issues = [(f"alert:{event_id}", a["time"]) for event_id, a in alerts.items()]
    for user_id, name, on, off in rides:
        if user_id not in roster:
            issues.append((f"wrong_bus:{user_id}", on))
        elif off is None and not transferred_to:
            issues.append((f"never_off:{user_id}", ended_at))
    resolved = {key: t + random.randint(3 * 60, 40 * 60)
                for key, t in issues if random.random() < resolve_chance}

    return {"door_id": door_id, "bus_name": bus_name, "route_name": route_name,
            "started_at": started_at, "ended_at": ended_at, "transferred_to": transferred_to,
            "roster": roster, "taps": taps, "alerts": alerts, "resolved": resolved}


def fake_route(door_id, bus_name, route_name, roster, day, am, skip, wrong_bus_riders,
               spare, resolve_chance):
    """One made-up route as a list of past routes: usually one, two after a
    breakdown (the first marked transferred_to the spare bus, like a driver
    tapping their card on another bus). spare = (door_id, name) or None."""
    rides, start = fake_rides(roster, day, am, skip, wrong_bus_riders)
    alerts = fake_alerts(rides, start)
    end = max([on for _, _, on, _ in rides] + [off or 0 for *_, off in rides] + [start]) + 5 * 60

    if not spare or random.random() >= BREAKDOWN:
        return [build_route(door_id, bus_name, route_name, roster, rides, alerts,
                            start, end, None, resolve_chance)]

    # Breakdown partway through. Before it: this bus. After: the spare bus,
    # BREAKDOWN_GAP later, where everyone still aboard taps on again.
    broke = start + int((end - start) * random.uniform(0.3, 0.6))
    restart = broke + BREAKDOWN_GAP
    shift = lambda t: t + BREAKDOWN_GAP
    first, second = [], []
    for user_id, name, on, off in rides:
        if off is not None and off < broke:            # whole ride before the breakdown
            first.append((user_id, name, on, off))
        elif on < broke:                               # aboard when it broke down
            first.append((user_id, name, on, None))
            second.append((user_id, name, restart + random.randint(30, 4 * 60),
                           shift(off) if off is not None else None))
        else:                                          # got on after, on the spare bus
            second.append((user_id, name, shift(on), shift(off) if off is not None else None))
    alerts_first = {e: a for e, a in alerts.items() if a["time"] < broke}
    alerts_second = {e: {**a, "time": shift(a["time"])} for e, a in alerts.items() if a["time"] >= broke}
    spare_door, spare_name = spare
    return [build_route(door_id, bus_name, route_name, roster, first, alerts_first,
                        start, broke, spare_name, resolve_chance),
            build_route(spare_door, spare_name, route_name, roster, second, alerts_second,
                        restart, shift(end), None, resolve_chance)]


def make_history(targets, days):
    """Each bus runs its own route in the made-up history, driven by that
    route's driver. Now and then: a breakdown onto a spare bus (any bus not
    in `targets`, e.g. a real bus with nothing on it then), or a substitute
    driver who isn't in Command (route started by hand, so no driver)."""
    routes = {r["route_id"]: r for r in httpx.get(f"{APP}/routes").json()}
    rosters, names, route_names, drivers = {}, {}, {}, {}
    for target in targets:
        door_id, route_id = split_target(target)
        if route_id not in routes:
            print(f"{door_id}: no route {route_id}, skipped")
            continue
        rosters[door_id] = routes[route_id]["roster"]
        route_names[door_id] = routes[route_id]["name"]
        drivers[door_id] = (routes[route_id]["drivers"] or [None])[0]   # the route's driver
        names[door_id] = httpx.get(f"{APP}/bus/{door_id}").json()["name"]
    spares = [(b["door_id"], b["name"]) for b in httpx.get(f"{APP}/buses").json()
              if b["door_id"] not in rosters]

    school_days = past_school_days(days)
    past = []
    for day in school_days:
        resolve_chance = RESOLVED_LAST_DAY if day == school_days[0] else RESOLVED_OLD
        for am in (True, False):
            # About half the routes, one student scans on the wrong bus.
            wrong = {}   # door_id -> [(user_id, name)]
            skip = set()
            if len(rosters) > 1 and random.random() < 0.5:
                home, other = random.sample(list(rosters), 2)
                user_id = random.choice(list(rosters[home]))
                wrong[other] = [(user_id, rosters[home][user_id])]
                skip.add(user_id)
            free_spares = list(spares)   # one breakdown per spare bus at a time
            for door_id, roster in rosters.items():
                spare = free_spares.pop(random.randrange(len(free_spares))) if free_spares else None
                runs = fake_route(door_id, names[door_id], route_names[door_id], roster, day, am,
                                  skip, wrong.get(door_id, []), spare, resolve_chance)
                if len(runs) == 1 and spare:
                    free_spares.append(spare)   # didn't break down: spare still free
                driver = None if random.random() < NO_DRIVER_CARD else drivers[door_id]
                for run in runs:
                    run["driver"] = driver   # by name, for the Drivers page
                past += runs

    r = httpx.post(f"{APP}/demo/history", json=past)
    r.raise_for_status()
    breakdowns = sum(1 for run in past if run["transferred_to"])
    print(f"Made {len(past)} past routes over {days} school days for: {', '.join(names.values())}"
          f" ({breakdowns} breakdowns)")


def walkthrough():
    """Each route scenario, one per Enter, on fake buses 5 and 4, so you can watch the pages."""
    route5, route3 = route_named("Route 5"), route_named("Route 3")
    if not route5["driver_ids"] or not route3["driver_ids"]:
        sys.exit("Route 3 or 5 has no driver. Run seed_users.py --route 3 / 5, then Refresh roster.")
    mine = list(route5["roster"].items())      # Route 5's students
    other = list(route3["roster"].items())[0]  # a Route 3 student
    driver5 = (route5["driver_ids"][0], route5["drivers"][0])
    driver3 = (route3["driver_ids"][0], route3["drivers"][0])
    last_tap = {}   # user_id -> time, to wait out the app's debounces

    def tap(who, door_id, kind="door_keycard_entered_accepted", wait=0):
        user_id, name = who
        left = wait - (time.time() - last_tap.get(user_id, 0))
        if left > 0:
            print(f"   (waiting {left:.0f} s: the app ignores a second tap that soon)")
            time.sleep(left)
        r = send_tap(user_id, name, door_id, kind)
        last_tap[user_id] = time.time()
        print(f"   {name or 'unknown card'} -> {door_id}: {r.status_code} {r.text}")

    def step(text):
        input(f"\n{text}\n   Press Enter to tap... ")

    # Start clean: nothing running on buses 4 and 5.
    for door_id in ("fake-bus-4", "fake-bus-5"):
        httpx.post(f"{APP}/bus/{door_id}/route/end").raise_for_status()
    print(f"""Open these side by side first:
   manager page:  {APP}/#bus/fake-bus-5
   driver iPad:   {APP}/driver/fake-bus-5
   (for step 8 also {APP}/driver/fake-bus-4)""")

    step(f"1. {mine[0][1]} taps Bus 5 before any route is running.\n"
         "   Driver page: yellow 'No route running' pop-up with Close / Dismiss (Dismiss asks first).")
    tap(mine[0], "fake-bus-5")

    step(f"2. Driver {driver5[1]} taps her card on Bus 5.\n"
         "   Driver page: dark 'Driver card' pop-up, 'Started Route 5' (3 s), Route 5's students listed.\n"
         "   Manager page: 'Route 5 · En route', 'Driver Priya Shah'.")
    tap(driver5, "fake-bus-5")

    step(f"3. {mine[0][1]} (on Route 5) taps on.\n"
         "   Driver page: photo + 'Boarded', 'On Route 5 ✓', gone after 3 s.")
    tap(mine[0], "fake-bus-5")
    tap(mine[1], "fake-bus-5")

    step(f"4. {other[1]} (on Route 3) taps on Bus 5.\n"
         "   Driver page: red 'Wrong bus', 'Not on Route 5 · Belongs to Route 3', Close / Dismiss.\n"
         "   Try Close: the issue stays in Issues. (Dismiss would resolve it.)")
    tap(other, "fake-bus-5")

    step("5. A card linked to nobody taps Bus 5.\n"
         "   Driver page: yellow 'Unrecognized card', Close / Dismiss.")
    tap(("unknown", ""), "fake-bus-5", "door_keycard_entered_rejected")

    step(f"6. Another driver ({driver3[1]}, Route 3) taps Bus 5.\n"
         "   Driver page: 'Driver card' pop-up, red 'Route not started: Route 5 is running on this bus'. Close only.")
    tap(driver3, "fake-bus-5")

    step(f"7. {mine[1][1]} taps off.\n"
         "   Driver page: green 'Dropped off' (3 s).")
    tap(mine[1], "fake-bus-5", wait=4)

    step(f"8. Bus 5 breaks down. {driver5[1]} taps her card on Bus 4.\n"
         "   Driver page for Bus 4: 'Driver card', 'Started Route 5', 'Moved from School Bus #5'.\n"
         f"   Bus 5 pages: 'Route 5 moved to School Bus #4', {mine[0][1]} shows 'Transferred'.")
    tap(driver5, "fake-bus-4")

    step(f"9. {mine[0][1]} taps on again on Bus 4.")
    tap(mine[0], "fake-bus-4", wait=4)

    step(f"10. {driver5[1]} taps her card on Bus 4 again: the route ends.\n"
         f"   Driver page: 'Ended Route 5' with the open issues listed, stays until Close. Manager page ({APP}/#bus/fake-bus-4):\n"
         f"   {mine[0][1]} is 'Never tapped off'.")
    tap(driver5, "fake-bus-4", wait=11)
    print("\nDone. Student history: search for "
          f"{mine[0][1]} on the manager page to see both runs (Transferred, then Bus 4).")


def main():
    args = sys.argv[1:]
    seconds = float(pop_flag(args, "--seconds", "90"))
    days = int(pop_flag(args, "--days", "10"))
    if "--messy" in args:   # history full of open issues, for testing Resolve
        args.remove("--messy")
        global NO_SHOW, NEVER_OFF, UNKNOWN_CARD, REJECTED_STUDENT, RESOLVED_OLD, RESOLVED_LAST_DAY
        NO_SHOW, NEVER_OFF, UNKNOWN_CARD, REJECTED_STUDENT = 0.15, 1.0, 1.0, 0.6
        RESOLVED_OLD = RESOLVED_LAST_DAY = 0.0
    if not args or args[0] not in ("board", "dropoff", "history", "stages", "all", "walkthrough"):
        print(__doc__)
        sys.exit(1)
    if args[0] == "walkthrough":
        walkthrough()
        return
    # targets: "fake-bus-3" or "<door_id>=<route_id>" (see split_target)
    mode, targets = args[0], args[1:]
    fake_buses = ["fake-bus-3", "fake-bus-4", "fake-bus-5"]
    if mode == "stages":
        make_stages(targets or fake_buses)
        return
    if mode == "all":
        make_all(targets or fake_buses)
        print("Done.")
        return

    if mode == "history":
        make_history(targets or fake_buses, days)
        return

    plan = []
    if mode == "board":
        for target in targets or fake_buses:
            plan += plan_boarding(target, seconds)
    else:   # dropoff: whatever route each bus is running; every bus by default
        door_ids = [t.split("=")[0] for t in targets] or [b["door_id"] for b in httpx.get(f"{APP}/buses").json()]
        for door_id in door_ids:
            plan += plan_dropoff(door_id, seconds)

    play(plan)
    print("Done.")


if __name__ == "__main__":
    main()
