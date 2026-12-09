#!/usr/bin/env -S uv run --env-file .env
"""Check free NIE slots at the Spanish consulate in Bogota (citaconsular.es / Bookitit).

Personal use only: one request per calendar month per run, a few runs a day.
It reuses the session written by refresh_session.py (session.json: the
PHPSESSID + cf_clearance cookies and the User-Agent they were issued for).
It does not solve or bypass Cloudflare itself: when the session expires it
triggers refresh_session.py once, and alerts you if that fails.

Runs inside the project venv (uv sync); this script itself needs stdlib only.
Exit codes: 0 = no slots, 10 = slots found, 20 = session expired / refresh
failed, 1 = other error.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from os import _Environ
from pathlib import Path

import citas_common as cc

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs"


def refresh_session(env: dict) -> int:
    """Run refresh_session.py as a subprocess; returns its exit code."""
    uv = shutil.which("uv")
    script = str(HERE / "refresh_session.py")
    cmd = [uv, "run", script] if uv else [sys.executable, script]
    try:
        done = subprocess.run(
            cmd, cwd=str(HERE), timeout=int(env.get("REFRESH_TIMEOUT", "900"))
        )
        return done.returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"refresher could not run: {e}", file=sys.stderr)
        return cc.EXIT_REFRESH_FAILED


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check NIE slot availability at the Bogota consulate"
    )
    parser.add_argument(
        "--months",
        type=int,
        default=None,
        help="override MONTHS_AHEAD (burst mode: e.g. --months 2)",
    )
    args = parser.parse_args()

    env: _Environ[str] = os.environ
    path: Path = cc.session_path(env)
    session = cc.load_session(path)
    if session:
        cookie, user_agent = session["cookie_header"], session["user_agent"]
        source = f"session.json ({session.get('engine')}, fetched {session.get('fetched_at')})"
    else:
        cookie, user_agent = env.get("COOKIE", ""), env.get("USER_AGENT", "")
        source = ".env (manual)"
        if not cookie or not user_agent:
            print(
                "No session: run refresh_session.py first (or set COOKIE/USER_AGENT in .env).",
                file=sys.stderr,
            )
            cc.notify(
                env,
                "Citas: no session",
                "session.json is missing and no manual COOKIE in .env. "
                "Run: uv run refresh_session.py --headed",
                urgent=False,
            )
            return cc.EXIT_ERROR

    service = env.get("SERVICE_ID", cc.DEFAULT_SERVICE_ID)
    agenda = env.get("AGENDA_ID", cc.DEFAULT_AGENDA_ID)
    months = args.months or int(env.get("MONTHS_AHEAD", str(cc.DEFAULT_MONTHS_AHEAD)))
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    all_slots: list[str] = []
    max_days: str | None = None
    refreshed = False

    for i, (start, end) in enumerate(cc.month_windows(dt.date.today(), months)):
        if i:
            cc.jitter_sleep()  # be gentle: same cadence the widget itself uses
        status, body = cc.fetch(
            cc.build_url(service, agenda, start, end), cookie, user_agent
        )

        if cc.is_challenge(status, body):
            if not refreshed:
                print("Challenge hit - running refresh_session.py ...", file=sys.stderr)
                rc = refresh_session(env)
                refreshed = True
                new = cc.load_session(path)
                if rc in (cc.EXIT_REFRESH_OK, cc.EXIT_REFRESH_MANUAL) and new:
                    cookie, user_agent = new["cookie_header"], new["user_agent"]
                    status, body = cc.fetch(
                        cc.build_url(service, agenda, start, end), cookie, user_agent
                    )
            if cc.is_challenge(status, body):
                cc.notify(
                    env,
                    "Citas: session expired",
                    "Cloudflare challenge could not be cleared. Solve it once by hand: "
                    "cd " + str(HERE) + " && uv run refresh_session.py --headed",
                    urgent=False,
                )
                return cc.EXIT_SESSION

        if status != 200:
            cc.notify(
                env,
                "Citas: error",
                f"HTTP {status} for {start:%Y-%m}. See logs/.",
                urgent=False,
            )
            return cc.EXIT_ERROR

        (LOG_DIR).mkdir(exist_ok=True)
        try:
            data = cc.unwrap_jsonp(body)
        except (ValueError, json.JSONDecodeError, TypeError):
            (LOG_DIR / f"{stamp}_{start:%Y-%m}.txt").write_text(
                f"HTTP {status}\n{body}"
            )
            cc.notify(
                env,
                "Citas: unexpected response",
                f"Could not parse {start:%Y-%m}. See logs/{stamp}_{start:%Y-%m}.txt",
                urgent=False,
            )
            return cc.EXIT_ERROR

        if not cc.looks_like_schema(data):
            cc.notify(
                env,
                "Citas: schema changed",
                f"The {start:%Y-%m} response no longer looks like Bookitit output. "
                "Inspect the saved response in logs/ before trusting 'no slots'.",
                urgent=False,
            )
            return cc.EXIT_ERROR

        slots = cc.find_slots(data)
        max_days = cc.find_max_days(data) or max_days
        all_slots += slots
        cc.append_observation(
            LOG_DIR,
            {
                "ts": stamp,
                "month": start.strftime("%Y-%m"),
                "http": status,
                "slots": slots,
                "max_days": max_days,
                "session_source": source,
            },
        )

    if all_slots:
        preview = ", ".join(sorted(set(all_slots))[:5]) + (
            " ..." if len(all_slots) > 5 else ""
        )
        cc.notify(
            env,
            "NIE slots available!",
            f"{len(all_slots)} free: {preview}. Book now: {cc.WIDGET_URL}",
            urgent=True,
        )
        cc.heartbeat(env, "slots")
        return cc.EXIT_SLOTS

    print(f"{stamp}: no slots in the next {months} months (maxDays={max_days}).")
    cc.heartbeat(env, "ok")
    return cc.EXIT_NO_SLOTS


if __name__ == "__main__":
    sys.exit(main())
