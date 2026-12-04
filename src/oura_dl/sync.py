"""Fetch Oura data into a local raw cache: raw/<type>/<YYYY-MM>.jsonl (+ snapshots)."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .api import HTTPStatusError, OuraClient
from .config import RAW_DIR, STATE_PATH, Config, read_json, write_atomic

log = logging.getLogger(__name__)

# Collections queried with start_date/end_date; each record carries a local "day".
DATE_TYPES = [
    "daily_activity",
    "daily_readiness",
    "daily_sleep",
    "sleep",
    "sleep_time",
    "daily_spo2",
    "daily_stress",
    "daily_resilience",
    "daily_cardiovascular_age",
    "vO2_max",
    "workout",
    "session",
    "enhanced_tag",
    "tag",
    "rest_mode_period",
]
# Time series queried with start_datetime/end_datetime (UTC timestamps).
TIMESERIES_TYPES = ["heartrate", "ring_battery_level"]
# Small collections fetched whole on each run.
SNAPSHOT_TYPES = ["personal_info", "ring_configuration"]

TS_WINDOW_DAYS = 10  # keep time-series requests small
PAD_DAYS = 3  # query padding around each month for date-based collections
EARLIEST_POSSIBLE = date(2013, 1, 1)


# --------------------------------------------------------------------------- helpers


def month_start(d: date) -> date:
    return d.replace(day=1)


def next_month(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def month_key(d: date) -> str:
    return d.strftime("%Y-%m")


def iter_months(first: date, last: date):
    m = month_start(first)
    while m <= last:
        yield m
        m = next_month(m)


def parse_ts(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def record_day(rec: dict) -> str:
    for k in ("day", "start_day"):
        if rec.get(k):
            return rec[k][:10]
    for k in ("timestamp", "start_datetime", "start_time", "bedtime_start"):
        if rec.get(k):
            return rec[k][:10]
    return ""


def ts_utc_key(rec: dict) -> str:
    return parse_ts(rec["timestamp"]).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def month_path(dtype: str, key: str) -> Path:
    return RAW_DIR / dtype / f"{key}.jsonl"


def load_month(dtype: str, key: str) -> list[dict]:
    p = month_path(dtype, key)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def save_month(dtype: str, key: str, records: list[dict]) -> None:
    p = month_path(dtype, key)
    if not records:
        if p.exists():
            p.unlink()
        return
    data = "".join(json.dumps(r, separators=(",", ":"), sort_keys=True) + "\n" for r in records)
    write_atomic(p, data.encode())


def months_on_disk(dtype: str) -> list[str]:
    d = RAW_DIR / dtype
    return sorted(p.stem for p in d.glob("*.jsonl") if not p.name.startswith(".")) if d.exists() else []


# --------------------------------------------------------------------------- syncer


class Syncer:
    def __init__(self, cfg: Config, client: OuraClient):
        self.cfg = cfg
        self.client = client
        self.state = read_json(STATE_PATH, {}) or {}
        self.state.setdefault("done", {})
        self.state.setdefault("unavailable", {})
        self.changed_months: set[str] = set()

    def save_state(self) -> None:
        write_atomic(STATE_PATH, (json.dumps(self.state, indent=1, sort_keys=True) + "\n").encode())

    # ---- discovery

    def discover_start(self) -> date:
        if self.cfg.start_date:
            return date.fromisoformat(self.cfg.start_date)
        if self.state.get("start_date"):
            return date.fromisoformat(self.state["start_date"])
        log.info("Discovering earliest available data ...")
        today = date.today()
        found: list[date] = []
        for dtype in ("daily_activity", "daily_sleep", "daily_readiness", "sleep"):
            try:
                page = self.client.get(
                    dtype,
                    {"start_date": EARLIEST_POSSIBLE.isoformat(), "end_date": (today + timedelta(days=1)).isoformat()},
                )
            except HTTPStatusError as e:
                log.warning("Discovery via %s failed: %s", dtype, e)
                continue
            days = [record_day(r) for r in page.get("data", []) if record_day(r)]
            if days:
                found.append(date.fromisoformat(min(days)))
        start = min(found) if found else today
        log.info("Earliest data: %s", start)
        self.state["start_date"] = start.isoformat()
        self.save_state()
        return start

    # ---- fetchers

    def _fetch_date_month(self, dtype: str, m: date) -> list[dict]:
        nm = next_month(m)
        # Oura filters some collections (e.g. daily_sleep, daily_readiness) on the record's
        # timestamp, which is the evening *before* its `day`. Pad the query window and
        # filter on `day` below so month boundaries never drop records.
        q_start, q_end = m - timedelta(days=PAD_DAYS), nm + timedelta(days=PAD_DAYS)
        recs = self.client.iter_documents(dtype, {"start_date": q_start.isoformat(), "end_date": q_end.isoformat()})
        lo, hi = m.isoformat(), nm.isoformat()
        uniq: dict[str, dict] = {}
        for r in recs:
            d = record_day(r)
            if lo <= d < hi:
                uniq[r.get("id") or json.dumps(r, sort_keys=True)] = r
        return sorted(uniq.values(), key=lambda r: (record_day(r), r.get("id", "")))

    def _fetch_ts_month(self, dtype: str, m: date) -> list[dict]:
        nm = next_month(m)
        start = datetime(m.year, m.month, 1, tzinfo=timezone.utc)
        stop = datetime(nm.year, nm.month, 1, tzinfo=timezone.utc)
        uniq: dict[tuple, dict] = {}
        w = start
        while w < stop:
            we = min(w + timedelta(days=TS_WINDOW_DAYS), stop)
            for r in self.client.iter_documents(
                dtype,
                {"start_datetime": w.isoformat(), "end_datetime": we.isoformat()},
            ):
                t = parse_ts(r["timestamp"])
                if start <= t < stop:
                    uniq[(ts_utc_key(r), r.get("source"), r.get("bpm"), r.get("level"))] = r
            w = we
        return sorted(uniq.values(), key=ts_utc_key)

    # ---- main

    def run(self, refresh_since: date | None = None, types: list[str] | None = None) -> set[str]:
        start = self.discover_start()
        today = date.today()
        final_before = today - timedelta(days=self.cfg.settle_days)
        all_types = [t for t in DATE_TYPES + TIMESERIES_TYPES if not types or t in types]

        for dtype in all_types:
            if dtype in self.state["unavailable"]:
                # Retry unavailable endpoints about once a week (scope may have been granted).
                if self.state["unavailable"][dtype] > (today - timedelta(days=7)).isoformat():
                    continue
            done = set(self.state["done"].get(dtype, []))
            todo = [
                m
                for m in iter_months(start, today)
                if month_key(m) not in done or (refresh_since and next_month(m) > refresh_since)
            ]
            if not todo:
                continue
            log.info("%s: fetching %d month(s) %s .. %s", dtype, len(todo), month_key(todo[0]), month_key(todo[-1]))
            for m in todo:
                key = month_key(m)
                try:
                    if dtype in TIMESERIES_TYPES:
                        recs = self._fetch_ts_month(dtype, m)
                    else:
                        recs = self._fetch_date_month(dtype, m)
                except HTTPStatusError as e:
                    if e.status in (403, 404):  # scope not granted / no subscription / not offered
                        log.warning("%s unavailable (%s); skipping for now", dtype, e)
                        self.state["unavailable"][dtype] = today.isoformat()
                        self.save_state()
                        break
                    raise
                self.state["unavailable"].pop(dtype, None)
                old = load_month(dtype, key)
                if old != recs:
                    save_month(dtype, key, recs)
                    self.changed_months.add(key)
                    log.info("  %s %s: %d records", dtype, key, len(recs))
                if next_month(m) <= final_before:
                    done.add(key)
                    self.state["done"][dtype] = sorted(done)
                    self.save_state()

        self._snapshots()
        self.state["last_sync"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.save_state()
        log.info("Sync finished: %d API requests, %d month(s) changed", self.client.requests, len(self.changed_months))
        return self.changed_months

    def _snapshots(self) -> None:
        for dtype in SNAPSHOT_TYPES:
            try:
                if dtype == "personal_info":
                    obj = self.client.get(dtype)
                else:
                    obj = list(self.client.iter_documents(dtype, {}))
            except HTTPStatusError as e:
                log.warning("%s unavailable: %s", dtype, e)
                continue
            p = RAW_DIR / f"{dtype}.json"
            data = (json.dumps(obj, indent=1, sort_keys=True) + "\n").encode()
            if not p.exists() or p.read_bytes() != data:
                write_atomic(p, data)
