"""oura-dl command line."""

from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import logging
import logging.handlers
import os
import plistlib
import subprocess
import sys
from datetime import date
from pathlib import Path

from .api import AuthError, OuraClient, login
from .config import CONFIG_PATH, DATA_DIR, LOCK_PATH, LOG_DIR, RAW_DIR, STATE_PATH, TOKENS_PATH, Config, read_json
from .export import export
from .sync import DATE_TYPES, TIMESERIES_TYPES, Syncer, months_on_disk

log = logging.getLogger("oura_dl")

LAUNCHD_LABEL = "local.oura-downloader.sync"
PLIST_PATH = Path(f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist").expanduser()


def setup_logging(verbose: bool) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    fh = logging.handlers.RotatingFileHandler(LOG_DIR / "oura-dl.log", maxBytes=2_000_000, backupCount=3)
    fh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(fh)


def notify(title: str, message: str) -> None:
    script = f"display notification {json.dumps(message)} with title {json.dumps(title)}"
    subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


# --------------------------------------------------------------------------- commands


def cmd_auth(args) -> int:
    cfg = Config.load()
    if args.client_id:
        cfg.client_id = args.client_id
    if not cfg.client_id:
        cfg.client_id = input("Oura client ID: ").strip()
    if args.reset_secret or not cfg.client_secret:
        cfg.client_secret = getpass.getpass("Oura client secret (input hidden): ").strip()
    if args.redirect_uri:
        cfg.redirect_uri = args.redirect_uri
    cfg.save()
    print(f"Saved credentials to {CONFIG_PATH} (mode 600). Redirect URI: {cfg.redirect_uri}")
    tok = login(cfg, open_browser=not args.no_browser)
    print(f"Authorized. Tokens saved to {TOKENS_PATH}. Scopes: {tok.get('scope', '(not reported)')}")
    return 0


def _with_lock(fn):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("Another sync is running; exiting.")
            return 0
        return fn()


def cmd_sync(args) -> int:
    cfg = Config.load()
    if args.output_dir:
        cfg.output_dir = args.output_dir

    def run():
        try:
            client = OuraClient(cfg)
            refresh = date.fromisoformat(args.refresh_since) if args.refresh_since else None
            Syncer(cfg, client).run(refresh_since=refresh, types=args.types)
            if not args.no_export:
                export(cfg)
        except AuthError as e:
            log.error("%s", e)
            if args.notify:
                notify("Oura downloader", "Authorization expired - run: oura-dl auth")
            return 2
        except Exception as e:
            log.exception("Sync failed")
            if args.notify:
                notify("Oura downloader", f"Sync failed: {e}"[:200])
            return 1
        return 0

    return _with_lock(run)


def cmd_export(args) -> int:
    cfg = Config.load()
    if args.output_dir:
        cfg.output_dir = args.output_dir
    return _with_lock(lambda: (export(cfg), 0)[1])


def cmd_status(args) -> int:
    cfg = Config.load()
    state = read_json(STATE_PATH, {}) or {}
    tok = read_json(TOKENS_PATH) or {}
    print(f"Config:       {CONFIG_PATH} ({'client set' if cfg.client_id else 'no client'})")
    print(f"Authorized:   {'yes' if tok.get('refresh_token') else 'no'}")
    print(f"Raw cache:    {RAW_DIR}")
    print(f"Output dir:   {cfg.output_dir}  (period: {cfg.period})")
    print(f"Earliest day: {state.get('start_date', '-')}")
    print(f"Last sync:    {state.get('last_sync', '-')}")
    print(f"Schedule:     {'installed' if PLIST_PATH.exists() else 'not installed'}")
    if state.get("unavailable"):
        print(f"Unavailable:  {', '.join(sorted(state['unavailable']))}")
    print()
    for dtype in DATE_TYPES + TIMESERIES_TYPES:
        months = months_on_disk(dtype)
        if months:
            n = sum(1 for m in months for _ in (RAW_DIR / dtype / f"{m}.jsonl").open())
            print(f"  {dtype:26s} {n:>9,d} records  {months[0]} .. {months[-1]}")
    return 0


def cmd_schedule(args) -> int:
    uid = os.getuid()
    if args.action == "uninstall":
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"], check=False, capture_output=True)
        PLIST_PATH.unlink(missing_ok=True)
        print("Schedule removed.")
        return 0
    if args.action == "status":
        r = subprocess.run(["launchctl", "print", f"gui/{uid}/{LAUNCHD_LABEL}"], capture_output=True, text=True)
        print(r.stdout or r.stderr)
        return r.returncode
    if args.action == "run":
        r = subprocess.run(["launchctl", "kickstart", f"gui/{uid}/{LAUNCHD_LABEL}"], capture_output=True, text=True)
        print(r.stdout or r.stderr or f"Started; see {LOG_DIR / 'oura-dl.log'}")
        return r.returncode

    times = []
    for t in args.times.split(","):
        h, m = t.strip().split(":")
        times.append({"Hour": int(h), "Minute": int(m)})
    project_dir = Path(__file__).resolve().parents[2]
    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [sys.executable, "-m", "oura_dl", "sync", "--notify"],
        "WorkingDirectory": str(project_dir),
        "StartCalendarInterval": times,
        "StandardOutPath": str(LOG_DIR / "launchd.out.log"),
        "StandardErrorPath": str(LOG_DIR / "launchd.err.log"),
        "ProcessType": "Background",
        "LowPriorityIO": True,
    }
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"], check=False, capture_output=True)
    PLIST_PATH.write_bytes(plistlib.dumps(plist))
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(PLIST_PATH)], capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr)
        return r.returncode
    print(f"Installed {PLIST_PATH}: daily sync at {args.times} (missed runs happen at next wake).")
    return 0


def cmd_config(args) -> int:
    cfg = Config.load()
    if args.set:
        for kv in args.set:
            k, _, v = kv.partition("=")
            if k not in Config.__dataclass_fields__ or k == "client_secret":
                print(f"Unknown or protected key: {k}")
                return 1
            cur = getattr(cfg, k)
            setattr(cfg, k, int(v) if isinstance(cur, int) else v)
        cfg.save()
    shown = {k: ("***" if k == "client_secret" and v else v) for k, v in cfg.__dict__.items()}
    print(json.dumps(shown, indent=2))
    return 0


# --------------------------------------------------------------------------- main


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="oura-dl", description="Download Oura ring data into period archives.")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("auth", help="store app credentials and authorize via browser")
    a.add_argument("--client-id")
    a.add_argument("--redirect-uri")
    a.add_argument("--reset-secret", action="store_true", help="prompt for the client secret again")
    a.add_argument("--no-browser", action="store_true")
    a.set_defaults(fn=cmd_auth)

    s = sub.add_parser("sync", help="fetch new/missing data, then export")
    s.add_argument("--refresh-since", metavar="YYYY-MM-DD", help="re-fetch all months from this date on")
    s.add_argument("--types", nargs="+", choices=DATE_TYPES + TIMESERIES_TYPES, help="limit to these data types")
    s.add_argument("--no-export", action="store_true")
    s.add_argument("--output-dir")
    s.add_argument("--notify", action="store_true", help="macOS notification on failure")
    s.set_defaults(fn=cmd_sync)

    e = sub.add_parser("export", help="rebuild output files from the local cache")
    e.add_argument("--output-dir")
    e.set_defaults(fn=cmd_export)

    sub.add_parser("status", help="show what has been downloaded").set_defaults(fn=cmd_status)

    sc = sub.add_parser("schedule", help="manage the launchd schedule")
    sc.add_argument("action", choices=["install", "uninstall", "status", "run"])
    sc.add_argument("--times", default="09:30,21:30", help="comma-separated HH:MM (default 09:30,21:30)")
    sc.set_defaults(fn=cmd_schedule)

    c = sub.add_parser("config", help="show or change settings (output_dir, period, start_date, settle_days)")
    c.add_argument("--set", nargs="+", metavar="KEY=VALUE")
    c.set_defaults(fn=cmd_config)

    args = p.parse_args(argv)
    if args.cmd in ("sync", "export"):
        setup_logging(args.verbose)
    return args.fn(args)
