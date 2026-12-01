"""Emails about the NVR itself, and the summary of alert emails held back (#231).

Problems the NVR finds in itself (a camera that stopped recording, a full disk, the AI worker stopping, a covered camera...) can be emailed to chosen people through the same
Microsoft 365 connection as rule alerts. They go through a small queue with retries; a limit of an hour keeps a flapping fault from sending hundreds, and the alert emails that any
limit (this one, or a rule's) held back are counted and told about in one summary email. A fault during a maintenance window is not emailed: incidents hold their notifications
until it ends (``maintenance``), before they get here.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from . import delivery_queue, ms_mail
from .store import connect, has_row
from app.clock import now as _now

INCIDENT_EMAILS_PER_HOUR = 30
SUMMARY_AFTER = timedelta(minutes=10)  # Quiet this long after the last held email, then one summary
MAX_ATTEMPTS = 8
RETRY_SECONDS = (2, 5, 15, 60, 300, 1800, 3600)
KEEP = timedelta(days=30)

TITLES = {
    "recording": "Recording problem", "recording_uncertain": "Recording may have a gap", "storage": "Storage problem", "disk_health": "Disk health warning",
    "retention_forecast": "Footage will not last as long as the policy says", "tiering": "Storage tiering problem", "backup": "Backup problem", "self_test": "Self-test problem",
    "failover": "Failover problem", "failover_sync": "Failover sync problem", "footage_chain": "Signed footage no longer matches its signature",
}


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


QUEUE = delivery_queue.Queue(table="email_outbox", stamp=_iso, retry_seconds=RETRY_SECONDS, max_attempts=MAX_ATTEMPTS, keep=KEEP)


def settings(db: sqlite3.Connection) -> dict[str, Any]:
    row = db.execute("SELECT enabled,recipients_json FROM incident_emails WHERE singleton_id=1").fetchone()
    return {"enabled": bool(row["enabled"]), "recipients": json.loads(row["recipients_json"])} if row else {"enabled": False, "recipients": []}


def save_settings(db: sqlite3.Connection, enabled: bool, recipients: list[str]) -> dict[str, Any]:
    clean = list(dict.fromkeys(ms_mail.valid_address(item).lower() for item in recipients))
    if len(clean) > ms_mail.MAX_RECIPIENTS:
        raise ValueError(f"At most {ms_mail.MAX_RECIPIENTS} addresses")
    if enabled and not clean:
        raise ValueError("Enter at least one address to email problems to")
    db.execute("INSERT INTO incident_emails(singleton_id,enabled,recipients_json,updated_at) VALUES(1,?,?,?) ON CONFLICT(singleton_id) DO UPDATE SET enabled=excluded.enabled,"
               "recipients_json=excluded.recipients_json,updated_at=excluded.updated_at", (int(enabled), json.dumps(clean), _iso(_now())))
    return settings(db)


def held(db: sqlite3.Connection) -> dict[str, Any]:
    row = db.execute("SELECT held,first_held_at,last_held_at FROM email_held WHERE singleton_id=1").fetchone()
    return {"count": row["held"], "since": row["first_held_at"]} if row and row["held"] else {"count": 0, "since": None}


def note_held(db: sqlite3.Connection) -> None:
    """One alert email was not sent because a limit was reached."""
    stamp = _iso(_now())
    db.execute("INSERT INTO email_held(singleton_id,held,first_held_at,last_held_at) VALUES(1,1,?,?) ON CONFLICT(singleton_id) DO UPDATE SET held=held+1,"
               "first_held_at=COALESCE(CASE WHEN held>0 THEN first_held_at END,excluded.first_held_at),last_held_at=excluded.last_held_at", (stamp, stamp))


def _enqueue(db: sqlite3.Connection, kind: str, subject: str, body: str, recipients: list[str]) -> None:
    stamp = _iso(_now())
    db.execute("INSERT INTO email_outbox(id,kind,subject,body,recipients_json,next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
               (str(uuid.uuid4()), kind, subject[:ms_mail.MAX_SUBJECT], body[:ms_mail.MAX_BODY], json.dumps(recipients), stamp, stamp, stamp))


def queue_incident(db: sqlite3.Connection, incident: sqlite3.Row, event_type: str, occurred_at: str, details: dict[str, Any]) -> bool:
    """Email a raised, recurred or recovered incident to the chosen people, inside the caller's transaction. False when nobody is set to be told or the hourly limit held it back."""
    chosen = settings(db)
    if not chosen["enabled"] or not chosen["recipients"] or event_type not in {"raised", "recurred", "recovered"}:
        return False
    since = _iso(_now() - timedelta(hours=1))
    if db.execute("SELECT COUNT(*) FROM email_outbox WHERE kind='incident' AND created_at>?", (since,)).fetchone()[0] >= INCIDENT_EMAILS_PER_HOUR:
        note_held(db)
        return False
    camera = db.execute("SELECT name FROM cameras WHERE id=?", (incident["camera_id"],)).fetchone() if incident["camera_id"] else None
    title = TITLES.get(str(incident["fault_type"]), "Camera tamper" if str(incident["fault_type"]).startswith("tamper_") else "AI analysis problem" if str(incident["fault_type"]).startswith("ai_")
                       else "System problem" if str(incident["fault_type"]).startswith("worker_") else "Problem")
    recovered = event_type == "recovered"
    subject = f"[NVR] {'Recovered: ' if recovered else ''}{title}: {incident['summary']}"
    public = os.environ.get("NVR_PUBLIC_URL", "").strip().rstrip("/")
    lines = [incident["summary"], f"{'Recovered' if recovered else 'Problem'}: {title}"]
    if camera is not None:
        lines.append(f"Camera: {camera['name']}")
    lines.append(f"At {occurred_at[:19].replace('T', ' ')} UTC")
    if event_type == "recurred" or int(incident["recurrence_count"] or 1) > 1:
        lines.append(f"This has happened {int(incident['recurrence_count'])} times")
    if details.get("held_during_maintenance"):
        lines.append("It started during a maintenance window and is still there now that the window has ended")
    if public:
        lines += ["", f"Open the NVR (sign in required): {public}"]
    lines += ["", "No footage or camera addresses are included in this message."]
    _enqueue(db, "incident", subject, "\n".join(lines), chosen["recipients"])
    return True


def queue_held_summary(now: datetime | None = None) -> bool:
    """When alert emails were held back by a limit and things have gone quiet, queue one summary of how many (to the people told about problems; the Email page shows the count whatever)."""
    now = now or _now()
    with connect() as db:
        if not has_row(db, "SELECT 1 FROM email_held WHERE singleton_id=1 AND held>0"):
            return False  # Read first: this runs several times a second, and an idle pass must not take the write lock (#280, #353)
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT held,first_held_at,last_held_at FROM email_held WHERE singleton_id=1").fetchone()
            chosen = settings(db)
            if row is None or not row["held"] or not chosen["recipients"] or datetime.fromisoformat(row["last_held_at"]) > now - SUMMARY_AFTER:
                db.execute("COMMIT")
                return False
            _enqueue(db, "held_summary", f"[NVR] {row['held']} alert email{'s' if row['held'] != 1 else ''} held back",
                     f"{row['held']} alert email{'s were' if row['held'] != 1 else ' was'} not sent since {row['first_held_at'][:19].replace('T', ' ')} UTC because the limit on emails an hour "
                     f"was reached. The alerts themselves are in the NVR (the alarm inbox and the incident list).\n\nNo footage or camera addresses are included in this message.", chosen["recipients"])
            db.execute("UPDATE email_held SET held=0,first_held_at=NULL,last_held_at=NULL WHERE singleton_id=1")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")
    return True


def recover_inflight() -> None:
    delivery_queue.recover(QUEUE, _now())


def deliver_one() -> bool:
    """Send the next due email. Returns False when there was none."""
    queue_held_summary()
    prune_old()
    row = delivery_queue.claim(QUEUE, _now())
    if row is None:
        return False
    now = _now()
    try:
        ms_mail.send(json.loads(row["recipients_json"]), row["subject"], row["body"])
    except ms_mail.MailError as exc:
        ms_mail.note_failure(exc)
        delivery_queue.failed(QUEUE, row["id"], int(row["attempt_count"]), f"email_{exc.code}", now, retryable=exc.retryable)
        return True
    ms_mail.note_success()
    delivery_queue.succeeded(QUEUE, row["id"], now)
    return True


PRUNE_EVERY_SECONDS = 3600.0
_pruned_at = float("-inf")


def prune_old(*, force: bool = False) -> int:
    """Remove sent and given-up emails older than ``KEEP``, at most once an hour, and only when there are any (an idle pass takes no write
    lock, #280). They used to go only after an email was sent successfully, so when email stopped working nothing was removed (#649)."""
    global _pruned_at
    if not force and time.monotonic() - _pruned_at < PRUNE_EVERY_SECONDS:
        return 0
    _pruned_at = time.monotonic()
    now = _now()
    with connect() as db:
        if not has_row(db, "SELECT 1 FROM email_outbox WHERE status IN ('sent','failed') AND updated_at<? LIMIT 1", (_iso(now - KEEP),)):
            return 0
    return delivery_queue.prune(QUEUE, now)


def recent(db: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    return [{key: row[key] for key in ("kind", "subject", "status", "attempt_count", "last_error", "created_at", "sent_at")}
            for row in db.execute("SELECT * FROM email_outbox ORDER BY created_at DESC,id LIMIT ?", (limit,))]
