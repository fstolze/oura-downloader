# oura-downloader

Downloads all of your historical and current Oura ring data (API v2) and keeps
LLM-friendly archives of it current in a Google Drive folder. Runs on macOS and Linux.

## What ends up in Google Drive (`My Drive/Oura/`)

| File | Contents |
|---|---|
| `oura_daily_summary.csv` | One row per day, all years: sleep/readiness/activity scores, sleep stages, HRV, resting HR, temperature, SpO2, stress, workouts, tags… **Start here for LLM analysis.** |
| `oura_2024.zip`, `oura_2025.zip`, … | Full detail per period: raw JSONL per data type, heart rate and battery as CSV, that period's daily summary, README |
| `oura_profile.json` | Age/height/weight and ring configuration history |
| `README.md` | Data dictionary for whoever (or whatever LLM) reads the files |

Files are only rewritten when their content changes, so normally just the current year's zip
and the summary CSV are updated. How they reach Drive depends on the platform:

| | macOS | Linux |
|---|---|---|
| Export folder | `My Drive/Oura` inside Google Drive for desktop (auto-detected) | `~/.local/share/oura-downloader/export` |
| Upload to Drive | Drive for desktop syncs it; no Google API setup | `rclone copy` to `rclone_remote` after each export |
| Schedule | launchd agent | systemd user timer |
| Failure alerts | macOS notification, or ntfy if `ntfy_topic` is set | ntfy if `ntfy_topic` is set, otherwise log only |

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Python 3.11+.

1. **Install**:

   ```bash
   git clone https://github.com/fstolze/oura-downloader && cd oura-downloader && uv sync
   ```
2. **Register an Oura API application** (personal access tokens were retired in Dec 2025):
   at <https://developer.ouraring.com> (My Applications → create). Use
   - Redirect URI: `http://localhost:8765/callback`
   - any name/description/website, e.g. "Personal downloader".

   Apps are limited to 10 users without Oura approval, which is fine for personal use.
3. **Authorize** (prompts for client ID and secret, then opens the browser):

   ```bash
   uv run oura-dl auth
   ```

   On a headless Linux server, forward the callback port from your own machine and open the
   printed URL in your local browser:

   ```bash
   ssh -L 8765:localhost:8765 <server>     # then, on the server:
   uv run oura-dl auth --no-browser
   ```
4. **Linux only: set up the upload and alerts.**

   ```bash
   rclone config                           # create a Google Drive remote, e.g. "gdrive"
   uv run oura-dl config --set rclone_remote=gdrive:Oura ntfy_topic=<random-topic>
   uv run oura-dl test-notify              # subscribe to the topic in the ntfy app first
   ```

   Anyone who knows an ntfy.sh topic name can read its messages, so pick a random one.
   ntfy is optional on macOS too; without it you get a local notification.
5. **Backfill everything** (resumable; re-run if interrupted):

   ```bash
   uv run oura-dl sync
   ```
6. **Schedule** daily syncs at 09:30 and 21:30 (change with `--times HH:MM,HH:MM`).
   Runs missed while the machine was asleep or off happen afterwards.

   ```bash
   uv run oura-dl schedule install
   ```

   This installs a launchd agent on macOS and a systemd user timer on Linux. On Linux, also
   let the timer run without an open login session:

   ```bash
   sudo loginctl enable-linger $USER
   ```

## Moving to another machine

Copy `~/.config/oura-downloader/` (credentials + tokens) and `~/.local/share/oura-downloader/`
(cache) to the new machine, then **uninstall the schedule on the old one**
(`uv run oura-dl schedule uninstall`): Oura refresh tokens are single-use, so only one machine
may sync with them.

## Everyday commands

```bash
uv run oura-dl status                         # what has been downloaded
uv run oura-dl sync                           # fetch new data + export
uv run oura-dl sync --refresh-since 2024-01-01   # re-download a range (e.g. after Oura reprocessing)
uv run oura-dl config --set period=quarter    # year | quarter | month archives
uv run oura-dl config --set output_dir="/path/to/folder"
uv run oura-dl schedule status|run|uninstall
uv run python tests/test_offline.py           # offline end-to-end test (fake API, no account needed)
```

Changing `period` replaces the old archives: the export removes `oura_*.zip` files from the
previous setting, and with `rclone_remote` set they are also removed from Drive (into its trash).

## How it works

- Raw data is cached locally in `~/.local/share/oura-downloader/raw/<type>/<YYYY-MM>.jsonl`.
- Months that ended more than `settle_days` (14) ago are fetched once; newer months are
  re-fetched on every sync to pick up late-syncing data and score revisions.
- Earliest data is discovered automatically (or set `start_date`).
- Credentials/tokens live in `~/.config/oura-downloader/` (mode 600). Oura refresh tokens are
  single-use; the new one is saved immediately after each refresh. If authorization is ever
  lost, the scheduled job sends an alert (ntfy push if `ntfy_topic` is set, otherwise a macOS
  notification) — run `oura-dl auth` again.
- Logs: `~/.local/share/oura-downloader/logs/oura-dl.log` (on Linux also
  `journalctl --user -u oura-downloader`).
