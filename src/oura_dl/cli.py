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
import shutil
import subprocess
import sys
import urllib.request
from datetime import date
from pathlib import Path

from .api import AuthError, OuraClient, login
from .config import CONFIG_PATH, DATA_DIR, LOCK_PATH, LOG_DIR, RAW_DIR, STATE_PATH, TOKENS_PATH, Config, read_json
from .export import ARCHIVE_RE, export, period_of
from .sync import DATE_TYPES, TIMESERIES_TYPES, Syncer, months_on_disk

log = logging.getLogger("oura_dl")

LAUNCHD_LABEL = "local.oura-downloader.sync"
PLIST_PATH = Path(f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist").expanduser()
SYSTEMD_UNIT = "oura-downloader"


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


def notify(cfg: Config, title: str, message: str) -> None:
    """Failure alert: ntfy push if configured, else a macOS notification, else log only."""
    if cfg.ntfy_topic:
        req = urllib.request.Request(
            f"{cfg.ntfy_server.rstrip('/')}/{cfg.ntfy_topic}",
            data=message.encode(),
            headers={"Title": title, "Priority": "high", "Tags": "warning", "User-Agent": "oura-downloader"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=20).read()
        except Exception as e:  # never let alerting mask the real error
            log.warning("ntfy notification failed: %s", e)
    elif sys.platform == "darwin":
        script = f"display notification {json.dumps(message)} with title {json.dumps(title)}"
        subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


def upload(cfg: Config) -> None:
    """Copy the export folder to the rclone remote (e.g. Google Drive)."""
    if not cfg.rclone_remote:
        return
    rclone = shutil.which("rclone") or str(Path("~/.local/bin/rclone").expanduser())
    cmd = [rclone, "copy", str(Path(cfg.output_dir).expanduser()), cfg.rclone_remote, "--checksum", "--stats-one-line", "-v"]
    log.info("Uploading to %s", cfg.rclone_remote)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    for line in (r.stderr or "").splitlines():
        if "Copied" in line or "ERROR" in line:
            log.info("rclone: %s", line.strip())
    if r.returncode != 0:
        raise RuntimeError(f"rclone upload failed (exit {r.returncode}): {r.stderr.strip()[-300:]}")

    # `rclone copy` never deletes: remove remote archives the export dropped (period change).
    # Only our own archive names are touched; Google Drive moves them to its trash.
    local = {f.name for f in Path(cfg.output_dir).expanduser().glob("oura_*.zip")}
    ls = subprocess.run([rclone, "lsf", cfg.rclone_remote, "--files-only", "--include", "oura_*.zip"], capture_output=True, text=True, timeout=300)
    if ls.returncode != 0:
        log.warning("rclone lsf failed, stale archives not cleaned up: %s", ls.stderr.strip()[-300:])
        return
    sep = "" if cfg.rclone_remote.endswith((":", "/")) else "/"
    for name in ls.stdout.split():
        if ARCHIVE_RE.fullmatch(name) and name not in local:
            d = subprocess.run([rclone, "deletefile", f"{cfg.rclone_remote}{sep}{name}"], capture_output=True, text=True, timeout=300)
            if d.returncode == 0:
                log.info("rclone: removed stale %s", name)
            else:
                log.warning("rclone: could not remove %s: %s", name, d.stderr.strip()[-300:])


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
                upload(cfg)
        except AuthError as e:
            log.error("%s", e)
            if args.notify:
                notify(cfg, "Oura downloader", "Authorization expired - run: oura-dl auth")
            return 2
        except Exception as e:
            log.exception("Sync failed")
            if args.notify:
                notify(cfg, "Oura downloader", f"Sync failed: {e}"[:300])
            return 1
        return 0

    return _with_lock(run)


def cmd_export(args) -> int:
    cfg = Config.load()
    if args.output_dir:
        cfg.output_dir = args.output_dir
    return _with_lock(lambda: (export(cfg), upload(cfg), 0)[2])


def cmd_test_notify(args) -> int:
    cfg = Config.load()
    notify(cfg, "Oura downloader", "Test alert: failure notifications are working.")
    print(f"Sent via {'ntfy topic ' + cfg.ntfy_topic if cfg.ntfy_topic else 'macOS notification' if sys.platform == 'darwin' else 'nothing (no ntfy_topic set)'}")
    return 0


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
    print(f"Schedule:     {'installed' if PLIST_PATH.exists() or Path(f'~/.config/systemd/user/{SYSTEMD_UNIT}.timer').expanduser().exists() else 'not installed'}")
    print(f"Upload:       {cfg.rclone_remote or '-'}")
    print(f"Alerts:       {('ntfy ' + cfg.ntfy_topic) if cfg.ntfy_topic else ('macOS notification' if sys.platform == 'darwin' else 'none')}")
    if state.get("unavailable"):
        print(f"Unavailable:  {', '.join(sorted(state['unavailable']))}")
    print()
    for dtype in DATE_TYPES + TIMESERIES_TYPES:
        months = months_on_disk(dtype)
        if months:
            n = sum(1 for m in months for _ in (RAW_DIR / dtype / f"{m}.jsonl").open())
            print(f"  {dtype:26s} {n:>9,d} records  {months[0]} .. {months[-1]}")
    return 0


def _parse_times(spec: str) -> list[tuple[int, int]]:
    out = []
    for t in spec.split(","):
        h, m = t.strip().split(":")
        out.append((int(h), int(m)))
    return out


def _project_dir() -> Path:
    return Path(__file__).resolve().parents[2]


def cmd_schedule(args) -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        return _schedule_launchd(args)
    if shutil.which("systemctl"):
        return _schedule_systemd(args)
    print("Unsupported platform: use cron to run `python -m oura_dl sync --notify`.")
    return 1


def _schedule_launchd(args) -> int:
    uid = os.getuid()
    target = f"gui/{uid}/{LAUNCHD_LABEL}"
    if args.action == "uninstall":
        subprocess.run(["launchctl", "bootout", target], check=False, capture_output=True)
        PLIST_PATH.unlink(missing_ok=True)
        print("Schedule removed.")
        return 0
    if args.action == "status":
        r = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
        print(r.stdout or r.stderr)
        return r.returncode
    if args.action == "run":
        r = subprocess.run(["launchctl", "kickstart", target], capture_output=True, text=True)
        print(r.stdout or r.stderr or f"Started; see {LOG_DIR / 'oura-dl.log'}")
        return r.returncode

    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [sys.executable, "-m", "oura_dl", "sync", "--notify"],
        "WorkingDirectory": str(_project_dir()),
        "StartCalendarInterval": [{"Hour": h, "Minute": m} for h, m in _parse_times(args.times)],
        "StandardOutPath": str(LOG_DIR / "launchd.out.log"),
        "StandardErrorPath": str(LOG_DIR / "launchd.err.log"),
        "ProcessType": "Background",
        "LowPriorityIO": True,
    }
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["launchctl", "bootout", target], check=False, capture_output=True)
    PLIST_PATH.write_bytes(plistlib.dumps(plist))
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(PLIST_PATH)], capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr)
        return r.returncode
    print(f"Installed {PLIST_PATH}: daily sync at {args.times} (missed runs happen at next wake).")
    return 0


def _schedule_systemd(args) -> int:
    unit_dir = Path("~/.config/systemd/user").expanduser()
    service, timer = unit_dir / f"{SYSTEMD_UNIT}.service", unit_dir / f"{SYSTEMD_UNIT}.timer"

    def sc(*a):
        return subprocess.run(["systemctl", "--user", *a], capture_output=True, text=True)

    if args.action == "uninstall":
        sc("disable", "--now", f"{SYSTEMD_UNIT}.timer")
        service.unlink(missing_ok=True)
        timer.unlink(missing_ok=True)
        sc("daemon-reload")
        print("Schedule removed.")
        return 0
    if args.action == "status":
        r = sc("list-timers", f"{SYSTEMD_UNIT}.timer", "--all")
        print(r.stdout or r.stderr)
        r2 = sc("status", f"{SYSTEMD_UNIT}.service", "--no-pager", "-n", "5")
        print(r2.stdout or r2.stderr)
        return 0
    if args.action == "run":
        r = sc("start", "--no-block", f"{SYSTEMD_UNIT}.service")
        print(r.stderr or f"Started; follow with: journalctl --user -u {SYSTEMD_UNIT} -f")
        return r.returncode

    path = ":".join([str(Path("~/.local/bin").expanduser()), "/usr/local/bin", "/usr/bin", "/bin", "/snap/bin"])
    unit_dir.mkdir(parents=True, exist_ok=True)
    service.write_text(
        "[Unit]\n"
        "Description=Oura ring data sync\n"
        "Wants=network-online.target\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={_project_dir()}\n"
        f"Environment=PATH={path}\n"
        f"ExecStart={sys.executable} -m oura_dl sync --notify\n"
        "Nice=10\n"
        "IOSchedulingClass=idle\n"
        "TimeoutStartSec=3h\n"
    )
    calendars = "".join(f"OnCalendar=*-*-* {h:02d}:{m:02d}:00\n" for h, m in _parse_times(args.times))
    timer.write_text(
        "[Unit]\n"
        "Description=Run Oura ring data sync on a schedule\n\n"
        "[Timer]\n"
        f"{calendars}"
        "Persistent=true\n"
        "RandomizedDelaySec=120\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    sc("daemon-reload")
    r = sc("enable", "--now", f"{SYSTEMD_UNIT}.timer")
    if r.returncode != 0:
        print(r.stderr)
        return r.returncode
    print(f"Installed {timer.name}: daily sync at {args.times} (missed runs catch up after downtime).")
    linger = subprocess.run(["loginctl", "show-user", getpass.getuser(), "-p", "Linger", "--value"], capture_output=True, text=True)
    if linger.stdout.strip() != "yes":
        print(f"NOTE: user lingering is off, so the timer only runs while you are logged in. Enable with:\n  sudo loginctl enable-linger {getpass.getuser()}")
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
            try:
                setattr(cfg, k, int(v) if isinstance(cur, int) else v)
                period_of("2000-01", cfg.period)
                if cfg.start_date:
                    date.fromisoformat(cfg.start_date)
            except ValueError as e:
                print(f"Invalid value for {k}: {e}")
                return 1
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
    s.add_argument("--notify", action="store_true", help="send a failure alert (ntfy if ntfy_topic is set, else a macOS notification)")
    s.set_defaults(fn=cmd_sync)

    e = sub.add_parser("export", help="rebuild output files from the local cache")
    e.add_argument("--output-dir")
    e.set_defaults(fn=cmd_export)

    sub.add_parser("status", help="show what has been downloaded").set_defaults(fn=cmd_status)

    sub.add_parser("test-notify", help="send a test failure alert").set_defaults(fn=cmd_test_notify)

    sc = sub.add_parser("schedule", help="manage the schedule (launchd on macOS, systemd timer on Linux)")
    sc.add_argument("action", choices=["install", "uninstall", "status", "run"])
    sc.add_argument("--times", default="09:30,21:30", help="comma-separated HH:MM (default 09:30,21:30)")
    sc.set_defaults(fn=cmd_schedule)

    c = sub.add_parser("config", help="show or change settings (output_dir, period, start_date, settle_days, rclone_remote, ntfy_topic)")
    c.add_argument("--set", nargs="+", metavar="KEY=VALUE")
    c.set_defaults(fn=cmd_config)

    args = p.parse_args(argv)
    if args.cmd in ("sync", "export"):
        setup_logging(args.verbose)
    return args.fn(args)
