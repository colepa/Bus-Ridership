"""One-off: does Get Access User return entry_code? Prints presence + length only, never the value.
Run from the project folder: uv run python tools/check_entry_code.py"""
import json, os, sys
from pathlib import Path
import httpx
from dotenv import load_dotenv

project = Path(__file__).resolve().parent.parent
load_dotenv(project / ".env")
base = f"https://{os.getenv('VERKADA_REGION', 'api')}.verkada.com"

state = json.loads((project / "state.json").read_text())
fake = json.loads((project / "fake_buses.json").read_text())["drivers"]
token = httpx.post(f"{base}/token", headers={"x-api-key": os.environ["VERKADA_API_KEY"]}).json()["token"]
for driver_id, driver in state["drivers"].items():
    if driver_id in fake:
        continue
    r = httpx.get(f"{base}/access/v1/access_users/user", headers={"x-verkada-auth": token},
                  params={"user_id": driver_id}, timeout=20)
    if r.status_code != 200:
        print(f"{driver['name']}: HTTP {r.status_code}")
        continue
    code = r.json().get("entry_code")
    print(f"{driver['name']}: entry_code length {len(code) if code else 0}")
