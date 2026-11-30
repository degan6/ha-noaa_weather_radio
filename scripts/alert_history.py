"""Persistent SAME alert history and outbound webhook delivery."""

import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import closing, suppress
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


log = logging.getLogger(__name__)


class AlertHistory:
    def __init__(self, path, retention_days, feed_dir=None):
        if retention_days < 1:
            raise ValueError("SAME_RETENTION_DAYS must be positive")
        self.path = path
        self.feed_dir = feed_dir
        self.retention_seconds = retention_days * 86400
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS same_alerts (
                    alert_id TEXT PRIMARY KEY,
                    received_at INTEGER NOT NULL,
                    event_code TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    next_attempt_at INTEGER,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    delivered_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS same_alerts_received
                    ON same_alerts (received_at);
                CREATE INDEX IF NOT EXISTS same_alerts_pending
                    ON same_alerts (next_attempt_at) WHERE next_attempt_at IS NOT NULL;
                """
            )
        self.prune()

    def record(self, alert, enqueue):
        received = datetime.fromisoformat(alert["last_received"])
        issued = alert["issued"] or str(received.year)
        header = alert["raw_same"].rstrip(" -")
        alert_id = hashlib.sha256(f"{issued}\n{header}".encode()).hexdigest()
        payload = {
            **alert,
            "alert_id": alert_id,
            "received_at": alert["last_received"],
            "source": "noaa_weather_radio",
        }
        received_at = int(received.timestamp())
        with closing(sqlite3.connect(self.path)) as db, db:
            result = db.execute(
                """
                INSERT INTO same_alerts
                    (alert_id, received_at, event_code, payload, next_attempt_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(alert_id) DO NOTHING
                """,
                (alert_id, received_at, alert["event_code"], json.dumps(payload),
                 received_at if enqueue else None),
            )
        inserted = result.rowcount == 1
        if inserted:
            self.publish_recent()
        return inserted

    def prune(self):
        cutoff = int(time.time()) - self.retention_seconds
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM same_alerts WHERE received_at < ?", (cutoff,))
        self.publish_recent()

    def publish_recent(self):
        if self.feed_dir is None:
            return

        temporary = None
        try:
            with closing(sqlite3.connect(self.path)) as db:
                rows = db.execute(
                    "SELECT payload FROM same_alerts ORDER BY received_at DESC, rowid DESC LIMIT 50"
                ).fetchall()
            fields = ("event", "locations", "received_at")
            alerts = (json.loads(payload) for (payload,) in rows)
            recent = [{field: alert[field] for field in fields} for alert in alerts]

            self.feed_dir.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.feed_dir, mode="w", encoding="utf-8",
                                    delete=False) as output:
                temporary = Path(output.name)
                json.dump(recent, output)
                os.fchmod(output.fileno(), 0o644)
            temporary.replace(self.feed_dir / "recent.json")
        except (OSError, sqlite3.Error, ValueError, KeyError) as error:
            log.warning("Could not publish the recent SAME alert list: %s", error)
        finally:
            with suppress(OSError):
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def next_delivery(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                """
                SELECT alert_id, payload, attempts FROM same_alerts
                WHERE next_attempt_at <= ?
                ORDER BY next_attempt_at, received_at
                LIMIT 1
                """,
                (int(time.time()),),
            ).fetchone()

    def finish_attempt(self, alert_id, attempts, delivered):
        now = int(time.time())
        next_attempt = None if delivered else now + min(3600, 15 * 2**min(attempts, 8))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """
                UPDATE same_alerts
                SET attempts = attempts + 1, next_attempt_at = ?, delivered_at = ?
                WHERE alert_id = ?
                """,
                (next_attempt, now if delivered else None, alert_id),
            )


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def valid_webhook_url(url):
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None
    except ValueError:
        return False


def post_alert(opener, url, token, alert_id, payload):
    headers = {"Content-Type": "application/json", "Idempotency-Key": alert_id}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        request = Request(url, payload.encode("utf-8"), headers, method="POST")
        with opener.open(request, timeout=10) as response:
            return 200 <= response.status < 300
    except HTTPError as error:
        log.warning("SAME webhook returned HTTP %s for %s", error.code, alert_id)
        error.close()
    except (OSError, ValueError) as error:
        # The destination URL may contain a secret.
        log.warning("SAME webhook delivery failed for %s (%s)", alert_id, type(error).__name__)
    return False


def deliver_webhooks(history, url, token):
    opener = build_opener(NoRedirect())
    while True:
        try:
            pending = history.next_delivery()
            if pending:
                alert_id, payload, attempts = pending
                delivered = post_alert(opener, url, token, alert_id, payload)
                history.finish_attempt(alert_id, attempts, delivered)
                if delivered:
                    log.info("SAME webhook delivered alert %s", alert_id)
                continue
        except sqlite3.Error as error:
            log.error("SAME webhook queue unavailable: %s", error)
        time.sleep(5)
