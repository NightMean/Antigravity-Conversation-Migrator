"""
Safe File Operations
====================
Copies files, folders, and SQLite databases so that an interrupted run never leaves
a partial file under its final name.
"""

import os
import shutil
import sqlite3
import urllib.parse
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
PARTIAL_SUFFIX = ".migrating"

def sqlite_readonly_uri(path: Path) -> str:
    """Builds a read-only SQLite URI. Unescaped '#', '?' or '%' in a path would select another file."""
    return f"file:{urllib.parse.quote(str(path))}?mode=ro"

def sidecar(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)

def is_sqlite(path: Path) -> bool:
    with open(path, "rb") as f:
        return f.read(16) == b"SQLite format 3\x00"

def open_snapshot(path: Path) -> sqlite3.Connection:
    """Opens a database read-only, including changes that are still in its -wal file."""
    uri = sqlite_readonly_uri(path)
    pending = (sidecar(path, suffix) for suffix in ("-wal", "-journal"))
    if not any(p.exists() and p.stat().st_size for p in pending):
        # Without this, SQLite creates empty -wal and -shm files beside the source.
        uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True)

def copy_file(src: Path, dst: Path) -> None:
    """
    Copies one file. A SQLite database is copied through the backup API, because a plain copy
    misses the changes in its -wal file.
    """
    partial = sidecar(dst, PARTIAL_SUFFIX)
    partial.unlink(missing_ok=True)
    try:
        if is_sqlite(src):
            with closing(open_snapshot(src)) as source, closing(sqlite3.connect(partial)) as target:
                source.backup(target)
            shutil.copystat(src, partial)
        else:
            shutil.copy2(src, partial)
        for suffix in SQLITE_SIDECARS:
            # SQLite would apply a leftover -wal file of another database to the new one.
            orphan = sidecar(dst, suffix)
            if orphan.exists():
                os.replace(orphan, sidecar(orphan, ".orphaned"))
        os.replace(partial, dst)
    finally:
        for leftover in (partial, *(sidecar(partial, s) for s in SQLITE_SIDECARS)):
            leftover.unlink(missing_ok=True)

def copy_folder(src: Path, dst: Path) -> None:
    partial = sidecar(dst, PARTIAL_SUFFIX)
    if partial.exists():
        shutil.rmtree(partial)
    try:
        shutil.copytree(src, partial)
        os.replace(partial, dst)
    finally:
        shutil.rmtree(partial, ignore_errors=True)

def write_atomic(path: Path, data: bytes) -> None:
    """Replaces a file in one step, so that a crash or a full disk cannot leave it truncated."""
    partial = sidecar(path, PARTIAL_SUFFIX)
    try:
        with open(partial, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copymode(path, partial)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)

def content_signature(path: Path) -> Optional[Any]:
    """Returns a cheap value that changes when a chat grows, or None when the file is not readable."""
    try:
        if not is_sqlite(path):
            return path.stat().st_size
        with closing(open_snapshot(path)) as conn:
            tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE 'CREATE VIRTUAL%' "
                "AND sql NOT LIKE '%WITHOUT ROWID%' ORDER BY name"
            ).fetchall()
            quoted = ['"' + name.replace('"', '""') + '"' for (name,) in tables]
            return [(name, conn.execute(f"SELECT max(rowid) FROM {name}").fetchone()[0]) for name in quoted]
    except (OSError, sqlite3.Error):
        return None
