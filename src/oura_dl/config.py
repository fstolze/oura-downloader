"""Paths, config file and small file helpers."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("OURA_DL_CONFIG_DIR", "~/.config/oura-downloader")).expanduser()
DATA_DIR = Path(os.environ.get("OURA_DL_DATA_DIR", "~/.local/share/oura-downloader")).expanduser()
CONFIG_PATH = CONFIG_DIR / "config.json"
TOKENS_PATH = CONFIG_DIR / "tokens.json"
RAW_DIR = DATA_DIR / "raw"
STATE_PATH = DATA_DIR / "state.json"
LOG_DIR = DATA_DIR / "logs"
LOCK_PATH = DATA_DIR / "sync.lock"

DEFAULT_REDIRECT_URI = "http://localhost:8765/callback"
# Empty = request every scope the app is registered for (Oura's default when `scope` is omitted).
DEFAULT_SCOPES = ""


def default_output_dir() -> str:
    """The 'Oura' folder inside the locally synced Google Drive (Drive for desktop)."""
    cloud = Path("~/Library/CloudStorage").expanduser()
    drives = sorted(cloud.glob("GoogleDrive-*/My Drive")) if cloud.exists() else []
    if drives:
        return str(drives[0] / "Oura")
    # No local Drive sync (e.g. Linux server): export locally, upload with rclone.
    return str(DATA_DIR / "export")


@dataclass
class Config:
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = DEFAULT_REDIRECT_URI
    scopes: str = DEFAULT_SCOPES
    output_dir: str = field(default_factory=default_output_dir)
    # "year" | "quarter" | "month": how archive files in output_dir are split.
    period: str = "year"
    # Optional "YYYY-MM-DD"; if empty the earliest data is discovered automatically.
    start_date: str = ""
    # Months that end more than this many days ago are considered final and are
    # not fetched again. Newer months are re-fetched on every sync, so late-syncing
    # data and Oura's score revisions are picked up.
    settle_days: int = 14
    # Optional rclone destination, e.g. "gdrive:Oura". After each export, output_dir is
    # copied there (only changed files are transferred; nothing is deleted remotely).
    rclone_remote: str = ""
    # Optional ntfy.sh topic for failure alerts (push to phone). Falls back to a macOS
    # notification on a Mac, or to logging only.
    ntfy_topic: str = ""
    ntfy_server: str = "https://ntfy.sh"

    @classmethod
    def load(cls) -> "Config":
        if not CONFIG_PATH.exists():
            return cls()
        data = json.loads(CONFIG_PATH.read_text())
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self) -> None:
        write_private_json(CONFIG_PATH, asdict(self))


def write_atomic(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def write_private_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_atomic(path, (json.dumps(obj, indent=2) + "\n").encode(), mode=0o600)


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text())
