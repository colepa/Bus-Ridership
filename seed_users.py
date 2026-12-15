"""Add fake test students (and drivers) to Command so every route has a real roster.

Each route in ROUTES is an access group in Command named "Route N". This script
creates the route's students and adds them to that group, so "Refresh roster"
picks them up. Routes 3-5 also get their driver (in the route group + "Bus
Drivers", with an Access PIN for the driver page), and their group is created
if it doesn't exist yet and given the same door access as Bus Drivers.

Each route has its own external_id prefix, which is how --rename and --delete
find its users again. No cards are assigned: students can't tap the real
reader, only fake taps (fake_tap.py / simulate.py).

Usage:
    uv run python seed_users.py --route 3            # add Route 3's students + driver
    uv run python seed_users.py --route 2 --rename   # give Route 2's users their names from FIRST
    uv run python seed_users.py --route 3 --delete   # remove Route 3's users (the group stays)

Needs VERKADA_API_KEY with read/write on Core Command and Door Access Management.
Safe to run twice: users that already exist are just re-added to the group, and a
driver who already has a PIN isn't asked again.
"""

import getpass
import random
import sys
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

from verkada_api import BASE, DRIVERS_GROUP, api_get, get_token  # after load_dotenv, for VERKADA_REGION

# Routes 1 and 2 were seeded per bus before routes existed, hence their prefixes.
# Route 1 and 2's drivers (Driver A / B) were made by hand in Command.
ROUTES = {
    "1": {"group": "Route 1", "prefix": "busdemo-", "count": 49},
    # busdemo2- was deleted 2026-12-08; Command keeps deleted users' external_ids, so re-added as busdemo2b-.
    "2": {"group": "Route 2", "prefix": "busdemo2b-", "count": 45},
    "3": {"group": "Route 3", "prefix": "busdemo3-", "count": 52, "driver": ("Stephen", "Smith")},
    "4": {"group": "Route 4", "prefix": "busdemo4-", "count": 44, "driver": ("Marcus", "Bell")},
    "5": {"group": "Route 5", "prefix": "busdemo5-", "count": 38, "driver": ("Priya", "Shah")},
}

# Every student in the org has a different first name (2026-12-02). Each route
# takes the next slice of this list, in ROUTES order (1 = FIRST[0:49], 2 =
# FIRST[49:94], ...). Not used here: Cole, Derrick, Timmy (hand-made users) and
# the drivers' first names.
FIRST = """Ava Liam Mia Noah Zoe Eli Ruby Owen Ivy Leo Nora Finn Maya Jude Lila Hazel Miles Iris Theo Clara
Jonah Elsie Felix June Arlo Wren Silas Opal Hugo Aaron Abby Adele Adrian Aiden Alana Albert Alice Alma Amir Amos
Andre Anika Annie Anya Archer Ari Asher Aubrey Audrey August Axel Beatrix Beau Bella Bennett Bianca Blake Bodhi Bruno Caleb
Calla Camila Carmen Casey Cecil Celeste Chloe Cyrus Dahlia Daisy Dante Darius Delia Dev Diego Dina Dominic Edgar Edith Eliza
Ellis Emil Emma Enzo Esme Ethan Etta Evan Ezra Faye Fiona Flora Frida Gabe Gemma George Gia Gideon Grace Greta
Gus Hana Harper Hector Heidi Henry Ian Ines Ingrid Isaac Jada Jasper Javier Jade Jesse Joel Josie Juan Julia Kai
Kara Keira Kenji Kofi Lars Laila Leah Levi Lena Lionel Lola Lorenzo Lucy Luca Mabel Malik Mara Marco Margo Mateo
Matilda Max Mina Milo Mira Nadia Nate Naomi Nico Nell Nia Nina Olive Omar Oscar Otto Paige Pablo Penny Pearl
Quinn Rafael Rahul Rania Reid Remy Rhea Rosa Rory Sadie Sam Sana Sasha Sebastian Selma Seth Simone Sofia Stella Tariq
Tess Thea Tobias Uma Valerie Vera Victor Violet Wade Will Willa Xavier Yara Yusuf Zara Zane Zelda Ada Agnes Bram
Carl Cora Dean Della Elio Elena Fern Gael Gwen Hank Hiro Ida Jake Joy Kit Lane Leon Lou Mae Neil
Nolan Oren Petra Ray Rex Rita Ross Ruth Saul Tina Tom Yuki Zack Ezekiel Imani Jonas Kira Lyra Malia Orla""".split()
LAST = ["Alder", "Birch", "Cedar", "Dunmore", "Ellery", "Fairway", "Glenn", "Hollis",
        "Ingram", "Juniper", "Kestrel", "Linden", "Marsh", "Northcott", "Oakley", "Pell",
        "Quill", "Rowan", "Sable", "Thorne", "Underhill", "Vale", "Whitlock", "Yarrow"]


def fake_names(route):
    """[(external_id, first, last)] for the route's students. Same every run, so
    re-running doesn't make new people. First names: this route's slice of FIRST.
    Last names: random, with a fixed seed per route."""
    start = 0
    for key, info in ROUTES.items():
        if key == route:
            firsts = FIRST[start:start + info["count"]]
            rng = random.Random(f"route-{route}")
            return [(f"{info['prefix']}{i:02d}", first, rng.choice(LAST))
                    for i, first in enumerate(firsts, start=1)]
        start += info["count"]


def driver_external_id(route):
    return f"{ROUTES[route]['prefix']}driver"


def call(method, token, path, params=None, body=None):
    r = httpx.request(method, f"{BASE}{path}", headers={"x-verkada-auth": token},
                      params=params, json=body, timeout=20)
    time.sleep(0.2)   # stay well under Verkada's rate limit
    return r


def find_group(token, name):
    """group_id of the access group with this name, or None."""
    for group in api_get(token, "/access/v1/access_groups").get("access_groups", []):
        if group.get("name") == name:
            return group["group_id"]
    return None


def create_group(token, name):
    r = call("POST", token, "/v2/access/access_groups", body={"name": name})
    if r.status_code not in (200, 201):
        sys.exit(f"Create group {name} failed: HTTP {r.status_code} {r.text[:300]}")
    print(f'Created access group "{name}"')
    return r.json()["group_id"]


def give_door_access(token, group_id, name, drivers_group):
    """Add the route group to every access level Bus Drivers is in, so it opens
    the same doors (= every bus). Leaves levels it's already in alone."""
    levels, cursor = [], None
    while True:
        page = api_get(token, "/v2/access/access_levels", {"cursor": cursor} if cursor else None)
        levels += page.get("items", [])
        cursor = page.get("cursor")
        if not cursor:
            break
    levels = [lv for lv in levels if drivers_group in lv.get("access_groups", [])]
    if not levels:
        print(f'  ! "{DRIVERS_GROUP}" is in no access level. Give "{name}" door access in Command by hand.')
    for level in levels:
        if group_id in level["access_groups"]:
            print(f'  "{name}" already in access level "{level["name"]}"')
            continue
        # The list is replaced wholesale, so send everything that was there plus this group.
        r = call("PATCH", token, f"/v2/access/access_levels/{level['access_level_id']}",
                 body={"access_groups": level["access_groups"] + [group_id]})
        if r.status_code != 200:
            # e.g. 500 "Door management via API is not enabled" for one of the level's doors.
            print(f'  ! Couldn\'t add "{name}" to access level "{level["name"]}" '
                  f'(HTTP {r.status_code}: {r.text[:200]})\n'
                  f'    Add it by hand in Command, or allow API door management on that door and run again.')
            continue
        print(f'  "{name}" added to access level "{level["name"]}"')


def add_user(token, external_id, first, last, group_ids):
    """Create the user (or find them, if they exist) and put them in each group."""
    r = call("POST", token, "/core/v1/user",
             body={"external_id": external_id, "first_name": first, "last_name": last})
    if r.status_code == 409:
        status = "exists"
    elif r.status_code == 200:
        status = "created"
    else:
        sys.exit(f"Create {external_id} failed: HTTP {r.status_code} {r.text[:300]}")
    for group_id in group_ids:
        # A just-created user can take a moment to show up in Access: retry a few times.
        for attempt in range(5):
            r = call("PUT", token, "/access/v1/access_groups/group/user",
                     params={"group_id": group_id}, body={"external_id": external_id})
            if r.status_code != 200:
                time.sleep(2)
                continue
            break
        if r.status_code != 200:
            sys.exit(f"Add {external_id} to group failed: HTTP {r.status_code} {r.text[:300]}\n"
                     f"(create said: {status})")
    print(f"  {external_id}  {first} {last}  ({status}, in group)")


def set_pin(token, external_id, name):
    """Ask for the driver's PIN and set it as their Access entry code, unless they
    already have one. Never printed or saved here."""
    r = call("GET", token, "/v2/core/users", params={"external_id": external_id})
    if r.status_code != 200:
        sys.exit(f"Look up {external_id} failed: HTTP {r.status_code} {r.text[:300]}")
    user_id = r.json()["user_id"]
    if api_get(token, "/access/v1/access_users/user", {"user_id": user_id}).get("entry_code"):
        print(f"  {name} already has a PIN, left as is")
        return
    pin = getpass.getpass(f"  PIN for {name} (4-16 digits, not shown): ").strip()
    r = call("PUT", token, f"/v2/access/users/{user_id}/entry_code", body={"entry_code": pin})
    if r.status_code != 200:
        sys.exit(f"Set PIN for {name} failed: HTTP {r.status_code} {r.text[:300]}\n"
                 "(409 = another user already has that PIN; run again with a different one.)")
    print(f"  {name}: PIN set")


def add_route(token, route):
    info = ROUTES[route]
    name = info["group"]
    group_id = find_group(token, name)
    if group_id is None:
        if "driver" not in info:
            sys.exit(f'No access group named "{name}" in Command.')
        group_id = create_group(token, name)
    print(f'"{name}" = group {group_id}')

    for external_id, first, last in fake_names(route):
        add_user(token, external_id, first, last, [group_id])

    if "driver" in info:
        drivers_group = find_group(token, DRIVERS_GROUP)
        if drivers_group is None:
            sys.exit(f'No access group named "{DRIVERS_GROUP}" in Command.')
        first, last = info["driver"]
        print("Driver:")
        add_user(token, driver_external_id(route), first, last, [group_id, drivers_group])
        set_pin(token, driver_external_id(route), f"{first} {last}")
        print("Door access:")
        give_door_access(token, group_id, name, drivers_group)
    print("Done. Press 'Refresh roster' on the page.")


def rename_users(token, route):
    """Give the route's existing students (and driver) their names from fake_names /
    ROUTES (same user, same user_id, so their history in the app is kept)."""
    users = fake_names(route)
    if "driver" in ROUTES[route]:
        users.append((driver_external_id(route), *ROUTES[route]["driver"]))
    for external_id, first, last in users:
        r = call("PATCH", token, "/v2/core/users", params={"external_id": external_id},
                 body={"first_name": first, "last_name": last})
        if r.status_code != 200:
            sys.exit(f"Rename {external_id} failed: HTTP {r.status_code} {r.text[:300]}")
        print(f"  {external_id}  -> {first} {last}")
    print("Done. Press 'Refresh roster' on the page.")


def delete_users(token, route):
    external_ids = [e for e, _, _ in fake_names(route)]
    if "driver" in ROUTES[route]:
        external_ids.append(driver_external_id(route))
    for external_id in external_ids:
        r = call("DELETE", token, "/core/v1/user", params={"external_id": external_id})
        print(f"  {external_id}: HTTP {r.status_code}")
    print(f'Done. The "{ROUTES[route]["group"]}" group is still in Command. Press \'Refresh roster\' on the page.')


def main():
    args = sys.argv[1:]
    if "--route" not in args:
        sys.exit(__doc__)
    route = args[args.index("--route") + 1]
    if route not in ROUTES:
        sys.exit(f"Unknown route {route}. Known: {', '.join(ROUTES)}")
    token = get_token()
    if "--delete" in args:
        delete_users(token, route)
    elif "--rename" in args:
        rename_users(token, route)
    else:
        add_route(token, route)


if __name__ == "__main__":
    main()
