"""Safe SQLite backups while the engine keeps writing.

Uses SQLite's online backup API (the same as `sqlite3 db ".backup file"`), never a file copy: a plain copy of a
WAL database taken mid-write can be corrupt. Each copy is checked with PRAGMA integrity_check before it is kept.
"""
from __future__ import annotations

import gzip
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path


class BackupError(RuntimeError):
    pass


def sqlite_path(database_url: str) -> Path:
    if not database_url.startswith("sqlite:///"):
        raise BackupError("backups here are for SQLite; for Postgres use pg_dump or the provider's backups")
    return Path(database_url[len("sqlite:///"):])


def backup_sqlite(db: Path, dest_dir: Path, keep_days: int = 14, now: float | None = None) -> Path:
    """db -> dest_dir/outbound-YYYY-MM-DD-HHMM.db.gz (integrity-checked). Deletes .db.gz older than keep_days."""
    if not db.exists():
        raise BackupError(f"database not found: {db}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d-%H%M")
    raw = dest_dir / f"{db.stem}-{stamp}.db"
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(raw)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    chk = sqlite3.connect(raw)
    try:
        result = chk.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        chk.close()
    if result != "ok":
        raw.unlink(missing_ok=True)
        raise BackupError(f"integrity_check failed on the copy: {result}")
    gz = raw.with_suffix(".db.gz")
    with open(raw, "rb") as fi, gzip.open(gz, "wb") as fo:
        shutil.copyfileobj(fi, fo)
    raw.unlink()
    cutoff = (now or time.time()) - keep_days * 86400
    for old in dest_dir.glob("*.db.gz"):
        if old != gz and old.stat().st_mtime < cutoff:
            old.unlink()
    return gz
