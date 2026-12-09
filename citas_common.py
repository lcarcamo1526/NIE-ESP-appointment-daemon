"""Shared helpers for the NIE appointment daemon (citaconsular.es / Bookitit).

Stdlib only on purpose: check_slots.py runs from cron/systemd with zero
dependencies, and refresh_session.py reuses the same parsing, fetching and
alerting code after its browser work.

Verified against the live widget on 2026-12-09:
  - flow: main -> getwidgetconfigurations -> getservices -> getagendas -> datetime
  - service group "4." = bkt1165538 "Número de Identidad de Extranjeros (NIE)"
  - auth: PHPSESSID + cf_clearance cookies only (no bearer token), bound to
    User-Agent and IP
  - the widget scans 9 months ahead, one /onlinebookings/datetime/ JSONP call
    per calendar month, spaced ~700-900 ms apart
  - responses look like {"Slots": [...], "maxDays": "YYYY-MM-DD"}
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://www.citaconsular.es"
PUBLIC_KEY = "25cecd0cad928e55e3765c1a6ac2d51e2"
WIDGET_URL = f"{BASE}/es/hosteds/widgetdefault/{PUBLIC_KEY}/"

DEFAULT_SERVICE_ID = (
    "bkt1165538"  # group "4." - NIE (Número de Identidad de Extranjeros)
)
DEFAULT_AGENDA_ID = "bkt119284"
DEFAULT_MONTHS_AHEAD = 9  # matches what the widget itself scans

# check_slots.py exit codes
EXIT_NO_SLOTS, EXIT_SLOTS, EXIT_SESSION, EXIT_ERROR = 0, 10, 20, 1
# refresh_session.py exit codes
EXIT_REFRESH_OK, EXIT_REFRESH_MANUAL, EXIT_REFRESH_FAILED = 0, 2, 3

CHALLENGE_MARKERS = (
    "Just a moment",
    "_cf_chl_opt",
    "Performing security verification",
    "Verifying you are human",
)


# ---------- session store ----------


def session_path(env: dict | None = None) -> Path:
    env = env if env is not None else os.environ
    here = Path(__file__).resolve().parent
    configured = (env.get("SESSION_FILE") or "").strip()
    return Path(configured) if configured else here / "session.json"


def cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def load_session(path: Path) -> dict | None:
    """Return the stored session, or None if missing/incomplete/unreadable."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not data.get("cookie_header") or not data.get("user_agent"):
        return None
    return data


def save_session(
    path: Path,
    cookies: dict[str, str],
    user_agent: str,
    engine: str,
    solved_manually: bool = False,
) -> dict:
    """Atomically write the session store (tmp file + rename, mode 0600)."""
    session = {
        "cookies": cookies,
        "cookie_header": cookie_header(cookies),
        "user_agent": user_agent,
        "engine": engine,
        "solved_manually": solved_manually,
        "fetched_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(session, indent=2))
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return session


# ---------- requests ----------


def month_windows(today: dt.date, months: int) -> list[tuple[dt.date, dt.date]]:
    """[(start, end)] per calendar month, first window starting today."""
    windows = []
    start = today
    for _ in range(months):
        nxt = (start.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
        windows.append((start, nxt - dt.timedelta(days=1)))
        start = nxt
    return windows


def build_url(service: str, agenda: str, start: dt.date, end: dt.date) -> str:
    now_ms = int(time.time() * 1000)
    params = [
        ("callback", f"jQuery2110{now_ms}_{now_ms}"),
        ("type", "default"),
        ("publickey", PUBLIC_KEY),
        ("lang", "es"),
        ("services[]", service),
        ("agendas[]", agenda),
        ("version", "4"),
        ("src", WIDGET_URL),
        ("srvsrc", BASE),
        ("start", start.isoformat()),
        ("end", end.isoformat()),
        ("selectedPeople", "1"),
        ("_", str(now_ms + 13)),
    ]
    return f"{BASE}/onlinebookings/datetime/?{urllib.parse.urlencode(params)}"


def fetch(url: str, cookie_header_value: str, user_agent: str) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,  # must be the SAME UA that got cf_clearance
            "Accept": "text/javascript, application/javascript, */*; q=0.01",
            "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": WIDGET_URL,
            "Cookie": cookie_header_value,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status, raw = resp.status, resp.read()
            encoding = resp.headers.get("Content-Encoding", "")
    except urllib.error.HTTPError as e:
        status, raw, encoding = e.code, e.read(), e.headers.get("Content-Encoding", "")
    except (urllib.error.URLError, OSError) as e:
        print(f"network error: {e}", file=sys.stderr)
        return 0, ""
    if encoding == "gzip":
        raw = gzip.decompress(raw)
    return status, raw.decode("utf-8", errors="replace")


def is_challenge(status: int, body: str) -> bool:
    if status in (403, 503):
        return True
    return any(marker in body for marker in CHALLENGE_MARKERS)


# ---------- parsing ----------


def unwrap_jsonp(body: str):
    match = re.search(r"^[^(]*\((.*)\)\s*;?\s*$", body.strip(), re.DOTALL)
    return json.loads(match.group(1) if match else body)


def _free_times(times) -> list[str]:
    """Free slot times from a Bookitit `times` value (dict keyed by minute, or list)."""
    match times:
        case dict():
            return _free_times(list(times.values()))
        case list():
            return [
                t.get("time", "?") if isinstance(t, dict) else str(t)
                for t in times
                if not (
                    isinstance(t, dict)
                    and str(t.get("freeSlots", 1)) in ("0", "False", "false")
                )
            ]
        case _:
            return []


def _collect(node, date=None) -> list[str]:
    """Recursively collect 'date time' labels; `date` is inherited from the nearest parent."""
    match node:
        case list():
            return [s for item in node for s in _collect(item, date)]
        case {"date": str(new_date), **rest}:
            return _collect(rest, new_date)
        case {"times": times, **rest}:
            return [f"{date} {t}" for t in _free_times(times)] + _collect(rest, date)
        case dict():
            return [s for v in node.values() for s in _collect(v, date)]
        case _:
            return []


def find_slots(data) -> list[str]:
    """Return 'YYYY-MM-DD HH:MM' for every free slot, wherever it sits in the JSON.

    Bookitit's shape is roughly {"Slots": [{"date": ..., "times": {...}}]}; walking
    the whole tree means a small schema change does not silently read as "no slots".
    """
    return sorted(set(_collect(data)))


def find_max_days(node) -> str | None:
    """Recursively find the 'maxDays' field Bookitit returns alongside Slots."""
    match node:
        case dict():
            if isinstance(node.get("maxDays"), str):
                return node["maxDays"]
            for value in node.values():
                found = find_max_days(value)
                if found:
                    return found
        case list():
            for item in node:
                found = find_max_days(item)
                if found:
                    return found
    return None


def looks_like_schema(data) -> bool:
    """True if the payload still has the Bookitit shape we expect."""
    match data:
        case dict():
            if "Slots" in data or "maxDays" in data:
                return True
            return any(looks_like_schema(value) for value in data.values())
        case list():
            return any(looks_like_schema(item) for item in data)
        case _:
            return False


# ---------- alerts & observability ----------


def notify(env: dict, title: str, message: str, urgent: bool = False) -> None:
    print(f"[{title}] {message}")
    topic = (env.get("NTFY_TOPIC") or "").strip()
    if topic:
        server = (env.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
        req = urllib.request.Request(
            f"{server}/{topic}",
            data=message.encode(),
            headers={
                "Title": title,
                "Priority": "urgent" if urgent else "default",
                "Click": WIDGET_URL,
                "Tags": "calendar" if urgent else "warning",
            },
        )
        try:
            urllib.request.urlopen(req, timeout=15).close()
        except OSError as e:
            print(f"ntfy failed: {e}", file=sys.stderr)
    try:  # desktop popup as a fallback, if available
        subprocess.run(
            ["notify-send", "-u", "critical" if urgent else "normal", title, message],
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def heartbeat(env: dict, tag: str = "ok") -> None:
    """Optional dead-man switch: ping once per successful run (e.g. healthchecks.io)."""
    url = (env.get("HEALTHCHECKS_URL") or "").strip()
    if not url:
        return
    sep = "&" if "?" in url else "?"
    try:
        urllib.request.urlopen(
            f"{url}{sep}tag={urllib.parse.quote(tag)}", timeout=15
        ).close()
    except OSError as e:
        print(f"heartbeat failed: {e}", file=sys.stderr)


def append_observation(log_dir: Path, record: dict) -> None:
    """Append one JSONL line to logs/observations.jsonl (release-pattern analysis)."""
    log_dir.mkdir(exist_ok=True)
    with (log_dir / "observations.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def jitter_sleep(lo: float = 0.7, hi: float = 1.4) -> None:
    """Sleep like the widget does between month requests (~700-900 ms), with jitter."""
    time.sleep(random.uniform(lo, hi))
