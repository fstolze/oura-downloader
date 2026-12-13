"""Offline end-to-end test: fake API -> sync -> export. Run: uv run python tests/test_offline.py"""

import os
import random
import sys
import tempfile
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="oura-dl-test-"))
os.environ["OURA_DL_CONFIG_DIR"] = str(tmp / "cfg")
os.environ["OURA_DL_DATA_DIR"] = str(tmp / "data")

from oura_dl.config import Config  # noqa: E402
from oura_dl.export import export  # noqa: E402
from oura_dl.sync import Syncer, parse_ts  # noqa: E402

FIRST = date(2021, 11, 20)


class FakeClient:
    requests = 0

    def __init__(self):
        rnd = random.Random(1)
        self.days = [FIRST + timedelta(days=i) for i in range((date.today() - FIRST).days + 1)]
        self.db = {"daily_sleep": [], "daily_readiness": [], "daily_activity": [], "sleep": [], "workout": [], "enhanced_tag": []}
        for d in self.days:
            ds = d.isoformat()
            self.db["daily_sleep"].append({"id": f"ds{ds}", "day": ds, "score": rnd.randint(50, 95)})
            self.db["daily_readiness"].append({"id": f"dr{ds}", "day": ds, "score": rnd.randint(50, 95), "temperature_deviation": 0.1, "contributors": {"hrv_balance": 80}})
            self.db["daily_activity"].append({"id": f"da{ds}", "day": ds, "score": 70, "steps": rnd.randint(2000, 15000), "high_activity_time": 600})
            self.db["sleep"].append({"id": f"s{ds}", "day": ds, "type": "long_sleep", "total_sleep_duration": 25000, "average_hrv": 45, "bedtime_start": f"{ds}T00:10:00-05:00", "bedtime_end": f"{ds}T07:10:00-05:00"})
            if d.weekday() == 5:
                self.db["sleep"].append({"id": f"n{ds}", "day": ds, "type": "late_nap", "total_sleep_duration": 1800})
                self.db["workout"].append({"id": f"w{ds}", "day": ds, "activity": "cycling", "intensity": "moderate", "calories": 400.5, "start_datetime": f"{ds}T10:00:00-05:00", "end_datetime": f"{ds}T11:15:00-05:00"})
                self.db["enhanced_tag"].append({"id": f"t{ds}", "start_day": ds, "tag_type_code": "tag_generic_alcohol"})

    def get(self, path, params=None):
        params = params or {}
        if path == "personal_info":
            return {"id": "x", "age": 50}
        if path in ("heartrate", "ring_battery_level"):
            s, e = parse_ts(params["start_datetime"]), parse_ts(params["end_datetime"])
            out, t = [], max(s, datetime(FIRST.year, FIRST.month, FIRST.day, tzinfo=timezone.utc))
            while t <= e and t < datetime.now(timezone.utc) and path == "heartrate":
                out.append({"timestamp": t.isoformat(), "bpm": 60, "source": "awake"})
                t += timedelta(hours=1)
            return {"data": out, "next_token": None}
        if path == "ring_configuration":
            return {"data": [{"id": "r", "hardware_type": "gen3"}], "next_token": None}
        recs = [r for r in self.db.get(path, []) if params["start_date"] <= (r.get("day") or r.get("start_day")) <= params["end_date"]]
        off = int(params.get("next_token") or 0)
        page = recs[off : off + 50]
        return {"data": page, "next_token": str(off + 50) if off + 50 < len(recs) else None}

    def iter_documents(self, path, params):
        params = dict(params)
        while True:
            self.requests += 1
            page = self.get(path, params)
            yield from page["data"]
            if not page.get("next_token"):
                return
            params["next_token"] = page["next_token"]


cfg = Config(output_dir=str(tmp / "drive" / "Oura"))
client = FakeClient()
Syncer(cfg, client).run()
first_requests = client.requests
written = export(cfg)
print("written:", written)
assert "oura_daily_summary.csv" in written and "oura_2022.zip" in written

summary = (tmp / "drive/Oura/oura_daily_summary.csv").read_text().splitlines()
print(summary[0][:200])
print(summary[1][:200])
assert len(summary) - 1 == len(client.days), (len(summary), len(client.days))
with zipfile.ZipFile(tmp / "drive/Oura/oura_2022.zip") as z:
    names = z.namelist()
    print(names)
    assert "heartrate.csv" in names and "sleep.jsonl" in names
    hr = z.read("heartrate.csv").decode().splitlines()
    assert hr[1].startswith("2022-01-01T00:00:00Z"), hr[1]
    assert len(hr) - 1 == 365 * 24, len(hr)

# Second run: only recent months re-fetched, unchanged exports not rewritten.
client2 = FakeClient()
Syncer(cfg, client2).run()
print("requests first/second run:", first_requests, client2.requests)
assert client2.requests < first_requests / 5
assert export(cfg) == [], "nothing should change"

# Switching the period replaces the yearly archives; unrelated files are left alone.
out = tmp / "drive/Oura"
(out / "notes.txt").write_text("mine")
(out / "oura_backup.zip").write_bytes(b"mine")
cfg.period = "quarter"
written = export(cfg)
zips = sorted(f.name for f in out.glob("*.zip"))
assert "oura_2022-Q1.zip" in written, written
assert not any(n == "oura_2022.zip" for n in zips), zips
assert (out / "notes.txt").exists() and (out / "oura_backup.zip").exists()

# Retry-After: seconds, HTTP date, junk.
from email.utils import format_datetime  # noqa: E402

from oura_dl.api import _retry_after  # noqa: E402

assert _retry_after("30") == 30 and _retry_after(None) == 60 and _retry_after("soon") == 60
assert 100 <= _retry_after(format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)) <= 120

# config --set rejects bad values without saving them.
from oura_dl.cli import main  # noqa: E402

assert main(["config", "--set", "period=weekly"]) == 1
assert main(["config", "--set", "start_date=2022-13-01"]) == 1
assert main(["config", "--set", "settle_days=abc"]) == 1
assert main(["config", "--set", "period=month"]) == 0
assert Config.load().period == "month"
print("OK", tmp)
sys.exit(0)
