"""Build LLM-friendly exports from the raw cache into the output (Google Drive) folder.

Output layout:
  <output_dir>/README.md                 data dictionary (uncompressed)
  <output_dir>/oura_daily_summary.csv    one row per day, all years (uncompressed)
  <output_dir>/oura_profile.json         personal info + ring configuration
  <output_dir>/oura_<period>.zip         full detail per period (year / quarter / month)
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
import zipfile
from collections import defaultdict
from pathlib import Path

from .config import RAW_DIR, STATE_PATH, Config, read_json, write_atomic
from .sync import DATE_TYPES, TIMESERIES_TYPES, load_month, months_on_disk, parse_ts, record_day, ts_utc_key

log = logging.getLogger(__name__)

ZIP_DATE = (2000, 1, 1, 0, 0, 0)  # fixed timestamp -> deterministic archives
# Archive names this tool writes: oura_2024.zip, oura_2024-Q1.zip, oura_2024-01.zip.
ARCHIVE_RE = re.compile(r"oura_\d{4}(-Q[1-4]|-\d{2})?\.zip")


def period_of(month: str, period: str) -> str:
    y, m = month.split("-")
    if period == "year":
        return y
    if period == "quarter":
        return f"{y}-Q{(int(m) - 1) // 3 + 1}"
    if period == "month":
        return month
    raise ValueError(f"Unknown period {period!r} (use year, quarter or month)")


# --------------------------------------------------------------------------- daily summary


def _mins(sec):
    return None if sec is None else round(sec / 60, 1)


def _g(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


SUMMARY_COLUMNS = [
    "day",
    "sleep_score", "readiness_score", "activity_score",
    "bedtime_start", "bedtime_end",
    "total_sleep_min", "time_in_bed_min", "deep_sleep_min", "rem_sleep_min", "light_sleep_min", "awake_min",
    "sleep_efficiency_pct", "sleep_latency_min", "restless_periods",
    "avg_sleep_hr_bpm", "lowest_sleep_hr_bpm", "avg_hrv_ms", "avg_breath_rate",
    "naps_count", "total_sleep_all_periods_min",
    "temperature_deviation_c", "temperature_trend_deviation_c",
    "readiness_hrv_balance", "readiness_resting_hr", "readiness_recovery_index",
    "steps", "active_calories", "total_calories", "walking_equivalent_m",
    "high_activity_min", "medium_activity_min", "low_activity_min", "sedentary_min", "resting_min", "non_wear_min",
    "spo2_avg_pct", "breathing_disturbance_index",
    "stress_high_min", "recovery_high_min", "stress_day_summary",
    "resilience_level",
    "vascular_age", "pulse_wave_velocity",
    "vo2_max",
    "workout_count", "workout_calories", "workouts",
    "sessions",
    "tags",
    "rest_mode",
]


def build_daily_summary(by_type: dict[str, dict[str, list[dict]]]) -> list[dict]:
    days = sorted({d for t in by_type.values() for d in t if d})
    rows = []
    for day in days:
        def first(dtype):
            # Oura occasionally returns two documents for one day (seen for daily_activity,
            # same steps but different scores). Pick deterministically: highest score, then id.
            recs = by_type.get(dtype, {}).get(day) or []
            return max(recs, key=lambda r: (r.get("score") or 0, r.get("id", "")), default={})

        ds, dr, da = first("daily_sleep"), first("daily_readiness"), first("daily_activity")
        sleeps = by_type.get("sleep", {}).get(day, [])
        main_pool = [s for s in sleeps if s.get("type") == "long_sleep"] or sleeps
        main = max(main_pool, key=lambda s: s.get("total_sleep_duration") or 0, default={})
        spo2, stress, res = first("daily_spo2"), first("daily_stress"), first("daily_resilience")
        cv, vo2 = first("daily_cardiovascular_age"), first("vO2_max")
        workouts = by_type.get("workout", {}).get(day, [])
        sessions = by_type.get("session", {}).get(day, [])
        etags = by_type.get("enhanced_tag", {}).get(day, [])
        tags = by_type.get("tag", {}).get(day, [])
        rest = by_type.get("rest_mode_period", {}).get(day, [])

        def wdesc(w):
            mins = ""
            try:
                mins = f", {round((parse_ts(w['end_datetime']) - parse_ts(w['start_datetime'])).total_seconds() / 60)}min"
            except Exception:
                pass
            return f"{w.get('activity')}({w.get('intensity')}{mins})"

        tag_names = [t.get("custom_name") or t.get("tag_type_code") or "" for t in etags]
        tag_names += [x for t in tags for x in (t.get("tags") or [])] + [t.get("text") for t in tags if t.get("text")]

        row = {
            "day": day,
            "sleep_score": ds.get("score"),
            "readiness_score": dr.get("score"),
            "activity_score": da.get("score"),
            "bedtime_start": main.get("bedtime_start"),
            "bedtime_end": main.get("bedtime_end"),
            "total_sleep_min": _mins(main.get("total_sleep_duration")),
            "time_in_bed_min": _mins(main.get("time_in_bed")),
            "deep_sleep_min": _mins(main.get("deep_sleep_duration")),
            "rem_sleep_min": _mins(main.get("rem_sleep_duration")),
            "light_sleep_min": _mins(main.get("light_sleep_duration")),
            "awake_min": _mins(main.get("awake_time")),
            "sleep_efficiency_pct": main.get("efficiency"),
            "sleep_latency_min": _mins(main.get("latency")),
            "restless_periods": main.get("restless_periods"),
            "avg_sleep_hr_bpm": main.get("average_heart_rate"),
            "lowest_sleep_hr_bpm": main.get("lowest_heart_rate"),
            "avg_hrv_ms": main.get("average_hrv"),
            "avg_breath_rate": main.get("average_breath"),
            "naps_count": sum(1 for s in sleeps if s is not main and s.get("type") in ("late_nap", "sleep", "rest")) or None,
            "total_sleep_all_periods_min": _mins(sum(s.get("total_sleep_duration") or 0 for s in sleeps)) if sleeps else None,
            "temperature_deviation_c": dr.get("temperature_deviation"),
            "temperature_trend_deviation_c": dr.get("temperature_trend_deviation"),
            "readiness_hrv_balance": _g(dr, "contributors", "hrv_balance"),
            "readiness_resting_hr": _g(dr, "contributors", "resting_heart_rate"),
            "readiness_recovery_index": _g(dr, "contributors", "recovery_index"),
            "steps": da.get("steps"),
            "active_calories": da.get("active_calories"),
            "total_calories": da.get("total_calories"),
            "walking_equivalent_m": da.get("equivalent_walking_distance"),
            "high_activity_min": _mins(da.get("high_activity_time")),
            "medium_activity_min": _mins(da.get("medium_activity_time")),
            "low_activity_min": _mins(da.get("low_activity_time")),
            "sedentary_min": _mins(da.get("sedentary_time")),
            "resting_min": _mins(da.get("resting_time")),
            "non_wear_min": _mins(da.get("non_wear_time")),
            "spo2_avg_pct": _g(spo2, "spo2_percentage", "average"),
            "breathing_disturbance_index": spo2.get("breathing_disturbance_index"),
            "stress_high_min": _mins(stress.get("stress_high")),
            "recovery_high_min": _mins(stress.get("recovery_high")),
            "stress_day_summary": stress.get("day_summary"),
            "resilience_level": res.get("level"),
            "vascular_age": cv.get("vascular_age"),
            "pulse_wave_velocity": cv.get("pulse_wave_velocity"),
            "vo2_max": vo2.get("vo2_max"),
            "workout_count": len(workouts) or None,
            "workout_calories": round(sum(w.get("calories") or 0 for w in workouts)) if workouts else None,
            "workouts": "; ".join(wdesc(w) for w in workouts) or None,
            "sessions": "; ".join(str(s.get("type")) for s in sessions) or None,
            "tags": "; ".join(t for t in tag_names if t) or None,
            "rest_mode": "yes" if rest else None,
        }
        rows.append(row)
    return rows


def _csv_bytes(columns: list[str], rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if v is None else v) for k, v in r.items()})
    return buf.getvalue().encode()


# --------------------------------------------------------------------------- README


README = """# Oura ring data export

Generated by oura-downloader from the Oura API v2. Kept current by a scheduled sync;
recent weeks are re-fetched on every run because Oura revises scores after the fact.

## Files

- `oura_daily_summary.csv` — **start here.** One row per calendar day, all years. Key metrics
  from sleep, readiness, activity, SpO2, stress, resilience, cardio age, VO2 max, workouts and tags.
- `oura_<period>.zip` — complete detail for one period (named by year, `YYYY-Qn` or `YYYY-MM`). Contains:
  - `daily_summary.csv` — the summary rows for that period only
  - `<type>.jsonl` — one raw API document per line (full fidelity, incl. nested contributors and 5-min series)
  - `heartrate.csv` — `timestamp_utc,bpm,source` (source: awake, rest, sleep, session, live, workout)
  - `ring_battery_level.csv` — `timestamp_utc,level,charging,in_charger`
- `oura_profile.json` — personal info (age, height, weight, sex) and ring configuration history.

## Conventions

- `day` is the user's local calendar date. A night's sleep is attributed to the day it **ends** (wake-up day).
- Scores are 0–100. Columns ending in `_min` are minutes (the raw API uses seconds).
- Temperature deviations are °C relative to the personal baseline.
- Main sleep columns describe the longest `long_sleep` period of that day; naps are counted separately.
- `heartrate.csv` timestamps are UTC; all other timestamps carry their local UTC offset.
- Oura sometimes returns two `daily_activity` documents for one day (same steps, different
  score). Both are kept in the JSONL; the summary uses the one with the higher score.
- Empty cell = no data (ring not worn, feature not available on that ring generation, or not yet synced).

## JSONL types

daily_activity, daily_readiness, daily_sleep, sleep (detailed sleep periods incl. hypnogram
`sleep_phase_5_min`: 1=deep 2=light 3=REM 4=awake, and 5-min `heart_rate`/`hrv` samples),
sleep_time (bedtime recommendations), daily_spo2, daily_stress, daily_resilience,
daily_cardiovascular_age, vO2_max, workout, session, enhanced_tag, tag (legacy), rest_mode_period.
API reference: https://cloud.ouraring.com/v2/docs
"""


# --------------------------------------------------------------------------- export


def _jsonl(records: list[dict]) -> bytes:
    return "".join(json.dumps(r, separators=(",", ":"), sort_keys=True) + "\n" for r in records).encode()


def _ts_csv(dtype: str, records: list[dict]) -> bytes:
    if dtype == "heartrate":
        cols = ["timestamp_utc", "bpm", "source"]
        rows = [{"timestamp_utc": ts_utc_key(r), "bpm": r.get("bpm"), "source": r.get("source")} for r in records]
    else:
        cols = ["timestamp_utc", "level", "charging", "in_charger"]
        rows = [
            {"timestamp_utc": ts_utc_key(r), "level": r.get("level"), "charging": r.get("charging"), "in_charger": r.get("in_charger")}
            for r in records
        ]
    return _csv_bytes(cols, rows)


def _write_if_changed(path: Path, data: bytes, manifest: dict, key: str) -> bool:
    digest = hashlib.sha256(data).hexdigest()
    if manifest.get(key) == digest and path.exists():
        return False
    write_atomic(path, data)
    manifest[key] = digest
    return True


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, files[name])
    return buf.getvalue()


def export(cfg: Config) -> list[str]:
    out = Path(cfg.output_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    state = read_json(STATE_PATH, {}) or {}
    manifest = state.setdefault("export_manifest", {})
    written: list[str] = []

    # Index the date-based collections by day.
    by_type: dict[str, dict[str, list[dict]]] = {}
    for dtype in DATE_TYPES:
        idx: dict[str, list[dict]] = defaultdict(list)
        for m in months_on_disk(dtype):
            for r in load_month(dtype, m):
                idx[record_day(r)].append(r)
        by_type[dtype] = idx
    summary = build_daily_summary(by_type)

    # Group months by period.
    periods: dict[str, list[str]] = defaultdict(list)
    for dtype in DATE_TYPES + TIMESERIES_TYPES:
        for m in months_on_disk(dtype):
            p = period_of(m, cfg.period)
            if m not in periods[p]:
                periods[p].append(m)

    for p in sorted(periods):
        months = sorted(periods[p])
        files: dict[str, bytes] = {}
        for dtype in DATE_TYPES + TIMESERIES_TYPES:
            recs = [r for m in months for r in load_month(dtype, m)]
            if not recs:
                continue
            if dtype in TIMESERIES_TYPES:
                files[f"{dtype}.csv"] = _ts_csv(dtype, recs)
            else:
                files[f"{dtype}.jsonl"] = _jsonl(recs)
        rows = [r for r in summary if period_of(r["day"][:7], cfg.period) == p]
        files["daily_summary.csv"] = _csv_bytes(SUMMARY_COLUMNS, rows)
        files["README.md"] = README.encode()

        content_hash = hashlib.sha256(b"".join(n.encode() + b"\0" + hashlib.sha256(b).digest() for n, b in sorted(files.items()))).hexdigest()
        name = f"oura_{p}.zip"
        target = out / name
        if manifest.get(name) == content_hash and target.exists():
            continue
        write_atomic(target, _zip_bytes(files))
        manifest[name] = content_hash
        written.append(name)

    # Drop archives left from another period setting (e.g. oura_2024.zip after switching
    # to quarters), so no day appears in two archives. Only our own file names are touched.
    current = {f"oura_{p}.zip" for p in periods}
    for f in sorted(out.glob("oura_*.zip")):
        if ARCHIVE_RE.fullmatch(f.name) and f.name not in current:
            f.unlink()
            manifest.pop(f.name, None)
            log.info("Removed stale archive %s", f.name)

    if _write_if_changed(out / "oura_daily_summary.csv", _csv_bytes(SUMMARY_COLUMNS, summary), manifest, "oura_daily_summary.csv"):
        written.append("oura_daily_summary.csv")
    if _write_if_changed(out / "README.md", README.encode(), manifest, "README.md"):
        written.append("README.md")
    profile = {
        "personal_info": read_json(RAW_DIR / "personal_info.json"),
        "ring_configuration": read_json(RAW_DIR / "ring_configuration.json"),
    }
    if _write_if_changed(out / "oura_profile.json", (json.dumps(profile, indent=1, sort_keys=True) + "\n").encode(), manifest, "oura_profile.json"):
        written.append("oura_profile.json")

    # Re-read state (sync may have written it) and store the manifest.
    fresh = read_json(STATE_PATH, {}) or {}
    fresh["export_manifest"] = manifest
    write_atomic(STATE_PATH, (json.dumps(fresh, indent=1, sort_keys=True) + "\n").encode())
    log.info("Export to %s: %s", out, ", ".join(written) if written else "nothing changed")
    return written
