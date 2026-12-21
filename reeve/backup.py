"""Backups: one zip with a consistent DB snapshot, jobs and memory.

The SQLite file is never copied byte-by-byte while the agent may be
writing (WAL would tear the copy): `Connection.backup` serializes a
consistent snapshot into a fresh temp database, and that snapshot goes
into the archive. `reeve prune` takes an automatic backup before
deleting sessions — an undo for the destructive path. `.env` is never
included: keys do not belong in backups.
"""

from __future__ import annotations

import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path

from reeve.config import Settings


def backup_dest_dir(settings: Settings) -> Path:
    """`backups/` next to the SQLite database."""
    return settings.resolve_storage_path().parent / "backups"


def create_backup(settings: Settings, *, dest_dir: Path | None = None) -> Path:
    """Snapshot the database, jobs and memory into one zip; return its path."""
    dest = Path(dest_dir).expanduser() if dest_dir else backup_dest_dir(settings)
    dest.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = dest / f"reeve-backup-{stamp}.zip"
    db_path = settings.resolve_storage_path()

    snapshot = db_path.with_suffix(".backup.tmp")
    source = sqlite3.connect(db_path)
    try:
        target = sqlite3.connect(snapshot)
        try:
            source.backup(target)  # consistent even under concurrent writes
        finally:
            target.close()
    finally:
        source.close()

    try:
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(snapshot, arcname=db_path.name)
            jobs_path = Path(settings.config.scheduler.path).expanduser() if settings.config.scheduler.path else None
            if jobs_path is not None and jobs_path.is_file():
                zf.write(jobs_path, arcname="jobs.json")
            memory_dir = settings.resolve_memory_dir()
            if memory_dir.is_dir():
                for file in sorted(memory_dir.iterdir()):
                    if file.is_file():
                        zf.write(file, arcname=f"memory/{file.name}")
    finally:
        snapshot.unlink(missing_ok=True)
    return archive


def prune_backups(dest_dir: Path, keep: int) -> int:
    """Delete the oldest backups beyond `keep`; return how many went."""
    backups = sorted(dest_dir.glob("reeve-backup-*.zip"))
    doomed = backups[: max(len(backups) - max(keep, 0), 0)]
    for path in doomed:
        path.unlink(missing_ok=True)
    return len(doomed)
