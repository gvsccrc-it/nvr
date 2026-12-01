"""Which of the recorder's housekeeping steps failed on their last pass (#651).

Retention, pruning, the disk watch and the rest run in the recorder process; the status page is answered by the web process. A step that
fails writes a row here and removes it when it next succeeds, so the page can name it. Nothing is written while every step is working.
``kind`` is the name of the error's type, never its text: a message may quote a path or an address.
"""
from __future__ import annotations

import sqlite3

NAME = "housekeeping"


def upgrade(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS housekeeping_failures ("
        "name TEXT PRIMARY KEY, failing_since TEXT NOT NULL, last_failed_at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')")


def verify(db: sqlite3.Connection) -> None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='housekeeping_failures'").fetchone():
        raise RuntimeError("The housekeeping table was not created")
