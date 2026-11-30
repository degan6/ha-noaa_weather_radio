#!/usr/bin/env python3
"""
SAME Alert Handler for NOAA Weather Radio.

Reads multimon-ng output from stdin, parses SAME/EAS messages,
resolves all codes to human-readable text, archives alerts in SQLite,
and sends them to Home Assistant and an optional webhook.

Also monitors signal quality by analyzing audio level data
written to a shared file by the signal monitor.
"""

import json
import os
import re
import sys
import time
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from alert_history import AlertHistory, deliver_webhooks, valid_webhook_url

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

HA_URL = os.environ.get("HA_URL", "http://192.168.1.100:8123")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
HA_ENTITY_ID = os.environ.get("HA_ENTITY_ID", "sensor.noaa_weather_radio")
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
STATE_DIR = os.environ.get("STATE_DIR", "/app/state")
SIGNAL_STATUS_FILE = os.environ.get("SIGNAL_STATUS_FILE", "/tmp/signal_status")
ALERT_STATE_FILE = os.path.join(STATE_DIR, "last_alert.json")
SAME_RETENTION_DAYS = os.environ.get("SAME_RETENTION_DAYS", "3653")
SAME_FEED_DIR = os.environ.get("SAME_FEED_DIR", "").strip()
SAME_WEBHOOK_URL = os.environ.get("SAME_WEBHOOK_URL", "").strip()
SAME_WEBHOOK_BEARER_TOKEN = os.environ.get("SAME_WEBHOOK_BEARER_TOKEN", "")

# Retry config for HA API calls
HA_MAX_RETRIES = 5
HA_RETRY_BACKOFF = 2  # seconds, doubles each retry

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [same_handler] %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stderr,
)
log = logging.getLogger("same_handler")

# ---------------------------------------------------------------------------
# Load lookup tables
# ---------------------------------------------------------------------------


def load_json(filename):
    path = Path(DATA_DIR) / filename
    try:
        with open(path) as f:
            return json.load(f)
    except Exception as e:
        log.error("Failed to load %s: %s", path, e)
        return {}


EVENT_CODES = load_json("event_codes.json")
ORIGINATOR_CODES = load_json("originator_codes.json")
FIPS_CODES = load_json("fips_codes.json")

log.info(
    "Loaded lookup tables: %d events, %d originators, %d FIPS codes",
    len(EVENT_CODES),
    len(ORIGINATOR_CODES),
    len(FIPS_CODES),
)

# ---------------------------------------------------------------------------
# SAME message parsing
# ---------------------------------------------------------------------------

# SAME header format: ZCZC-ORG-EVT-PSSCCC-PSSCCC+TTTT-JJJHHMM-CALLSIGN-
# Where:
#   ORG = originator code (3 chars)
#   EVT = event code (3 chars)
#   PSSCCC = location code (6 digits each, can be multiple separated by -)
#   TTTT = purge time (4 digits: hours and minutes)
#   JJJHHMM = Julian day + UTC time
#   CALLSIGN = station callsign

SAME_HEADER_RE = re.compile(
    r"ZCZC-"
    r"([A-Z]{3})-"           # originator
    r"([A-Z]{3})-"           # event
    r"([\d\-]+)"             # location codes (dash-separated 6-digit codes)
    r"\+"
    r"(\d{4})-"              # purge time HHMM
    r"(\d{7})-"              # issue time JJJHHMM
    r"([A-Za-z0-9/\- ]+)"   # callsign
    r"-?"
)

# multimon-ng outputs lines like:
# EAS: ZCZC-WXR-TOR-029095-029101+0030-1051800-KWBC/NWS-
# or sometimes with EAS: prefix
MULTIMON_EAS_RE = re.compile(r"EAS:\s*(ZCZC-.*)")
MULTIMON_EOM_RE = re.compile(r"EAS:\s*NNNN")


def parse_locations(loc_str):
    """Parse dash-separated 6-digit SAME location codes."""
    locations = []
    codes = re.findall(r"\d{6}", loc_str)
    for code in codes:
        part = code[0]  # P: part-of-county indicator
        ssccc = code[1:]  # SSCCC: state + county FIPS
        county_name = FIPS_CODES.get(ssccc, f"Unknown ({ssccc})")
        if part != "0":
            county_name = f"Part of {county_name}"
        locations.append({"fips": code, "name": county_name})
    return locations


def parse_purge_time(purge_str):
    """Parse HHMM purge time into a timedelta."""
    try:
        hours = int(purge_str[:2])
        minutes = int(purge_str[2:])
        return timedelta(hours=hours, minutes=minutes)
    except (ValueError, IndexError):
        return None


def parse_issue_time(issue_str, now=None):
    """Parse JJJHHMM issue time into a datetime (UTC)."""
    try:
        julian_day = int(issue_str[:3])
        hour = int(issue_str[3:5])
        minute = int(issue_str[5:7])
        if not 1 <= julian_day <= 366:
            return None
        now = now if now is not None else datetime.now(timezone.utc)
        candidates = []
        # SAME encodes the day of year but omits the year itself.
        for year in (now.year - 1, now.year, now.year + 1):
            candidate = datetime(year, 1, 1, hour, minute, tzinfo=timezone.utc)
            candidate += timedelta(days=julian_day - 1)
            if candidate.year == year:
                candidates.append(candidate)
        return min(candidates, key=lambda candidate: abs(candidate - now))
    except (ValueError, IndexError):
        return None


def parse_same_message(raw_msg):
    """Parse a raw SAME header string into a structured dict."""
    match = SAME_HEADER_RE.search(raw_msg)
    if not match:
        log.warning("Could not parse SAME message: %s", raw_msg)
        return None

    org_code = match.group(1)
    evt_code = match.group(2)
    loc_str = match.group(3)
    purge_str = match.group(4)
    issue_str = match.group(5)
    callsign = match.group(6).strip().rstrip("-")

    # Resolve codes
    originator = ORIGINATOR_CODES.get(org_code, f"Unknown ({org_code})")
    event = EVENT_CODES.get(evt_code, f"Unknown ({evt_code})")
    locations = parse_locations(loc_str)

    # Parse times
    issue_time = parse_issue_time(issue_str)
    purge_delta = parse_purge_time(purge_str)

    expires = None
    if issue_time and purge_delta:
        expires = issue_time + purge_delta

    location_names = [loc["name"] for loc in locations]

    return {
        "event": event,
        "event_code": evt_code,
        "originator": originator,
        "originator_code": org_code,
        "locations": location_names,
        "location_codes": [loc["fips"] for loc in locations],
        "issued": issue_time.isoformat() if issue_time else None,
        "expires": expires.isoformat() if expires else None,
        "purge_time": purge_str,
        "callsign": callsign,
        "raw_same": raw_msg,
    }


# ---------------------------------------------------------------------------
# Signal status
# ---------------------------------------------------------------------------


def read_signal_status():
    """Read signal status from the shared status file."""
    try:
        with open(SIGNAL_STATUS_FILE) as f:
            return f.read().strip()
    except FileNotFoundError:
        return "unknown"
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------------
# Home Assistant integration
# ---------------------------------------------------------------------------


def send_to_ha(state, attributes):
    """Send sensor state to Home Assistant REST API with retries."""
    if not HA_URL or not HA_TOKEN:
        log.warning("HA_URL or HA_TOKEN not configured, skipping HA update")
        return False

    url = f"{HA_URL.rstrip('/')}/api/states/{HA_ENTITY_ID}"
    payload = json.dumps(
        {
            "state": state,
            "attributes": {
                "friendly_name": "NOAA Weather Radio",
                "icon": "mdi:weather-hurricane",
                **attributes,
            },
        }
    ).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {HA_TOKEN}",
        "Content-Type": "application/json",
    }

    for attempt in range(HA_MAX_RETRIES):
        try:
            req = Request(url, data=payload, headers=headers, method="POST")
            with urlopen(req, timeout=10) as resp:
                if resp.status in (200, 201):
                    log.info("HA sensor updated: state=%s", state)
                    return True
                else:
                    log.warning("HA API returned status %d", resp.status)
        except HTTPError as e:
            log.error("HA API HTTP error: %s %s", e.code, e.reason)
        except URLError as e:
            log.error("HA API connection error: %s", e.reason)
        except Exception as e:
            log.error("HA API unexpected error: %s", e)

        if attempt < HA_MAX_RETRIES - 1:
            wait = HA_RETRY_BACKOFF * (2**attempt)
            log.info("Retrying HA API in %ds (attempt %d/%d)", wait, attempt + 2, HA_MAX_RETRIES)
            time.sleep(wait)

    log.error("Failed to update HA sensor after %d attempts", HA_MAX_RETRIES)
    return False


def send_alert(alert_data, history, webhook_enabled):
    """Archive a decoded alert before publishing it."""
    state = alert_data["event"]
    attributes = {
        **alert_data,
        "last_received": datetime.now(timezone.utc).isoformat(),
        "signal_status": read_signal_status(),
    }
    if not history.record(attributes, enqueue=webhook_enabled):
        log.info("Duplicate SAME header already archived")
        return False
    save_alert_state(state, attributes)
    return send_to_ha(state, attributes)


def send_idle_status():
    """Send idle/no-alert status to Home Assistant and clear persisted state."""
    attributes = {
        "event": "None",
        "originator": "None",
        "locations": [],
        "issued": None,
        "expires": None,
        "raw_same": None,
        "last_received": None,
        "signal_status": read_signal_status(),
    }
    clear_alert_state()
    return send_to_ha("No Active Alert", attributes)


# ---------------------------------------------------------------------------
# Alert state persistence
# ---------------------------------------------------------------------------


def save_alert_state(state, attributes):
    """Persist alert state to disk so it survives restarts."""
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        data = {"state": state, "attributes": attributes}
        tmp = ALERT_STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, ALERT_STATE_FILE)
        log.info("Alert state persisted to disk")
    except Exception as e:
        log.error("Failed to save alert state: %s", e)


def clear_alert_state():
    """Remove persisted alert state."""
    try:
        os.remove(ALERT_STATE_FILE)
    except FileNotFoundError:
        pass
    except Exception as e:
        log.error("Failed to clear alert state: %s", e)


def load_alert_state():
    """Load persisted alert state from disk. Returns (state, attributes) or None."""
    try:
        with open(ALERT_STATE_FILE) as f:
            data = json.load(f)
        return data.get("state"), data.get("attributes", {})
    except FileNotFoundError:
        return None
    except Exception as e:
        log.error("Failed to load alert state: %s", e)
        return None


def is_alert_expired(attributes):
    """Check if a persisted alert has passed its expiration time."""
    expires = attributes.get("expires")
    if not expires:
        return False
    try:
        expires_dt = datetime.fromisoformat(expires)
        return datetime.now(timezone.utc) > expires_dt
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main():
    log.info("SAME handler started, reading from stdin")
    log.info("HA target: %s -> %s", HA_URL, HA_ENTITY_ID)

    history = AlertHistory(
        Path(STATE_DIR) / "same_alerts.sqlite3", int(SAME_RETENTION_DAYS),
        Path(SAME_FEED_DIR) if SAME_FEED_DIR else None,
    )
    webhook_enabled = bool(SAME_WEBHOOK_URL and valid_webhook_url(SAME_WEBHOOK_URL))
    if webhook_enabled:
        Thread(
            target=deliver_webhooks,
            args=(history, SAME_WEBHOOK_URL, SAME_WEBHOOK_BEARER_TOKEN),
            daemon=True,
        ).start()
        log.info("SAME webhook delivery enabled")
    elif SAME_WEBHOOK_URL:
        log.error("SAME_WEBHOOK_URL must be an HTTP or HTTPS URL without embedded credentials")

    # Restore persisted alert state or send idle
    saved = load_alert_state()
    if saved:
        state, attributes = saved
        if is_alert_expired(attributes):
            log.info("Persisted alert expired (was: %s, expired: %s), clearing",
                     state, attributes.get("expires"))
            send_idle_status()
        else:
            log.info("Restoring persisted alert: %s (expires: %s)",
                     state, attributes.get("expires"))
            attributes["signal_status"] = read_signal_status()
            send_to_ha(state, attributes)
    else:
        send_idle_status()

    import select

    # Keep each unread decoder line visible to select, even when several arrive together.
    decoder = os.fdopen(sys.stdin.fileno(), "rb", buffering=0, closefd=False)
    lines_received = 0
    last_heartbeat = time.time()
    last_expiry_check = time.time()
    last_prune = time.time()

    while True:
        # Use select with timeout so we can emit heartbeats and check
        # expiration even when multimon-ng produces no output
        ready, _, _ = select.select([decoder], [], [], 60)

        now = time.time()

        if now - last_prune >= 86400:
            history.prune()
            last_prune = now
        if now - last_heartbeat >= 300:
            log.info("Heartbeat: %d lines received from multimon-ng", lines_received)
            last_heartbeat = now

        # Check if active alert has expired
        if now - last_expiry_check >= 60:
            last_expiry_check = now
            saved = load_alert_state()
            if saved:
                state, attributes = saved
                if is_alert_expired(attributes):
                    log.info("Active alert expired: %s (expired: %s)",
                             state, attributes.get("expires"))
                    send_idle_status()

        if not ready:
            continue

        line = decoder.readline()
        if not line:
            log.warning("stdin closed (multimon-ng exited?)")
            break

        line = line.decode("utf-8", errors="replace").strip()
        if not line:
            continue

        lines_received += 1
        log.info("multimon-ng output: %s", line)

        # Check for SAME header
        eas_match = MULTIMON_EAS_RE.search(line)
        if eas_match:
            raw_msg = eas_match.group(1)
            log.info("SAME header received: %s", raw_msg)

            alert = parse_same_message(raw_msg)
            if alert:
                log.info(
                    "Decoded alert: %s - %s for %s",
                    alert["event"],
                    alert["originator"],
                    ", ".join(alert["locations"][:3]),
                )
                send_alert(alert, history, webhook_enabled)
            continue

        # Check for End of Message
        if MULTIMON_EOM_RE.search(line):
            log.info("SAME End-of-Message (EOM) received")
            continue


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("SAME handler shutting down")
    except Exception as e:
        log.error("SAME handler crashed: %s", e, exc_info=True)
        sys.exit(1)
