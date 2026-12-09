#!/usr/bin/env -S uv run --env-file .env
"""Obtain a fresh cf_clearance + PHPSESSID session for check_slots.py.

Why this exists: citaconsular.es sits behind Cloudflare. The slots API needs no
login - just the PHPSESSID + cf_clearance cookies and the User-Agent they were
issued for - but cf_clearance expires and cannot be computed offline. This
script drives a real (stealth) browser through the Cloudflare challenge once,
then harvests the cookies so the checker can run headless and fast.

Engines (first success wins; --engine auto tries camoufox, then nodriver):
  camoufox - stealth Firefox fork, persistent profile, humanized input (primary)
  nodriver - system Chrome over CDP, no driver binary (fallback)

Challenge behaviour observed 2026-12-09: managed/Turnstile challenge that
either clears passively after ~1-3 minutes or needs a checkbox click. Strategy:
wait patiently, try one humanized click at ~45 s, and escalate to a headed
window for a human solve when running interactively (systemd runs --no-escalate).
A persistent browser profile keeps the clearance alive between runs.

Exit codes: 0 = refreshed, 2 = refreshed but a human solved the captcha,
3 = could not refresh.

Usage:
  uv run refresh_session.py                  # auto engine ladder
  uv run refresh_session.py --engine nodriver
  uv run refresh_session.py --headed         # interactive; may escalate to manual
  uv run refresh_session.py --self-check     # verify engines/binaries only
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import shutil
import sys
import time
from pathlib import Path

import citas_common as cc

HERE = Path(__file__).resolve().parent
PROFILES = HERE / ".profiles"

CLICK_AFTER_S = 45.0  # try one humanized checkbox click after this long
POLL_S = 5.0  # challenge poll interval
GOTO_TIMEOUT_MS = 60_000


def log(msg: str) -> None:
    print(f"[refresh] {msg}", file=sys.stderr, flush=True)


# ---------- engine: camoufox ----------


def _camo_challenged(page) -> bool:
    try:
        if "Just a moment" in (page.title() or ""):
            return True
        for frame in page.frames:
            if "challenges.cloudflare.com" in (frame.url or ""):
                return True
        body = page.evaluate(
            "document.body ? document.body.innerText.slice(0, 300) : ''"
        )
        return any(marker in body for marker in cc.CHALLENGE_MARKERS)
    except Exception:
        return True  # navigating / mid-evaluation: treat as still challenging


def _camo_click_turnstile(page) -> None:
    """Best-effort humanized click on the Turnstile checkbox. Never raises."""
    try:
        for frame in page.frames:
            if "challenges.cloudflare.com" not in (frame.url or ""):
                continue
            frame.locator("input[type='checkbox']").first.click(timeout=4_000)
            log("clicked Turnstile checkbox inside challenge frame")
            return
        # fallback: the checkbox sits near the left edge of the widget, vertically centred
        iframe = page.locator("iframe[src*='challenges.cloudflare.com']").first
        box = iframe.bounding_box()
        if box:
            page.mouse.click(box["x"] + 30, box["y"] + box["height"] / 2)
            log("clicked Turnstile checkbox by coordinates")
    except Exception as exc:
        log(f"turnstile click attempt failed: {exc}")


def solve_camoufox(
    env: dict,
    *,
    headed: bool,
    timeout_s: float,
    manual_timeout_s: float,
    allow_escalate: bool,
) -> dict | None:
    from camoufox.sync_api import Camoufox

    profile = str(PROFILES / "camoufox")
    Path(profile).mkdir(parents=True, exist_ok=True)
    state = {"manual": False}

    def attempt(headed_inner: bool, wait_s: float) -> dict | None:
        # persistent_context=True yields a BrowserContext; the profile keeps the
        # cf_clearance alive between runs.
        with Camoufox(
            headless=not headed_inner,
            humanize=True,
            persistent_context=True,
            user_data_dir=profile,
        ) as context:
            page = context.new_page()
            page.on("dialog", lambda dialog: dialog.accept())  # "Welcome / Bienvenido"
            page.goto(
                cc.WIDGET_URL, timeout=GOTO_TIMEOUT_MS, wait_until="domcontentloaded"
            )

            deadline = time.monotonic() + wait_s
            started = deadline - wait_s
            clicked = False
            passed = False
            while time.monotonic() < deadline:
                if not _camo_challenged(page):
                    passed = True
                    break
                if not clicked and (time.monotonic() - started) >= CLICK_AFTER_S:
                    clicked = True
                    _camo_click_turnstile(page)
                page.wait_for_timeout(int(POLL_S * 1000))

            if not passed:
                log(f"camoufox: challenge not cleared within {wait_s:.0f}s")
                return None

            cookies = {
                c["name"]: c["value"]
                for c in context.cookies()
                if "citaconsular.es" in (c.get("domain") or "")
            }
            user_agent = page.evaluate("navigator.userAgent")
            if not cookies or not user_agent:
                log("camoufox: challenge passed but no cookies harvested")
                return None
            return {
                "cookies": cookies,
                "user_agent": user_agent,
                "engine": "camoufox",
                "solved_manually": state["manual"],
            }

    result = attempt(headed, timeout_s)
    if result is None and allow_escalate and not headed:
        state["manual"] = True
        cc.notify(
            env,
            "Citas: captcha needed",
            "Automatic Cloudflare solve failed. A browser window is opening - "
            "solve the check there; cookies are harvested automatically.",
            urgent=True,
        )
        result = attempt(True, manual_timeout_s)
    return result


# ---------- engine: nodriver ----------


async def _nod_challenged(tab) -> bool:
    try:
        title = await asyncio.wait_for(tab.evaluate("document.title"), timeout=6)
    except Exception:
        return True  # a JS dialog is probably blocking evaluation
    if "Just a moment" in (title or ""):
        return True
    try:
        body = await asyncio.wait_for(
            tab.evaluate("document.body ? document.body.innerText.slice(0, 300) : ''"),
            timeout=6,
        )
    except Exception:
        body = ""
    return any(marker in body for marker in cc.CHALLENGE_MARKERS)


async def _nod_dismiss_dialog(browser) -> None:
    """Best-effort: accept the widget's 'Welcome / Bienvenido' alert.

    A pending JS dialog blocks all further CDP evaluation, so this runs every
    poll. Every call path is wrapped - if no dialog is open CDP errors out and
    we simply move on.
    """
    try:
        from nodriver.cdp import page as cdp_page

        cmd = cdp_page.handle_javascript_dialog(accept=True)
    except Exception:
        return
    for target in (browser, getattr(browser, "main_tab", None)):
        send = getattr(target, "send", None)
        if send is None:
            continue
        try:
            await send(cmd)
            return
        except Exception:
            pass
    try:
        await browser.connection.send(cmd)
    except Exception:
        pass


async def _nod_solve_async(headed: bool, timeout_s: float) -> dict | None:
    import nodriver as uc

    profile = str(PROFILES / "nodriver")
    Path(profile).mkdir(parents=True, exist_ok=True)

    browser = await uc.start(headless=not headed, user_data_dir=profile)
    try:
        tab = await browser.get(cc.WIDGET_URL)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        passed = False
        while loop.time() < deadline:
            if not await _nod_challenged(tab):
                passed = True
                break
            await _nod_dismiss_dialog(browser)
            await browser.wait(POLL_S)
        if not passed:
            log(f"nodriver: challenge not cleared within {timeout_s:.0f}s")
            return None

        jar = await browser.cookies.get_all()
        cookies = {
            c.name: c.value for c in jar if "citaconsular.es" in (c.domain or "")
        }
        try:
            user_agent = await asyncio.wait_for(
                tab.evaluate("navigator.userAgent"), timeout=6
            )
        except Exception:
            user_agent = None
        if not cookies or not user_agent:
            log("nodriver: challenge passed but no cookies harvested")
            return None
        return {
            "cookies": cookies,
            "user_agent": user_agent,
            "engine": "nodriver",
            "solved_manually": False,
        }
    finally:
        try:
            stopped = browser.stop()
            if hasattr(stopped, "__await__"):
                await stopped
        except Exception:
            pass
        await asyncio.sleep(0.5)  # let the cookie jar flush before exit


def solve_nodriver(
    env: dict,
    *,
    headed: bool,
    timeout_s: float,
    manual_timeout_s: float,
    allow_escalate: bool,
) -> dict | None:
    if not any(
        shutil.which(exe)
        for exe in ("google-chrome-stable", "chromium", "chromium-browser", "chrome")
    ):
        log("nodriver: no Chrome/Chromium binary found, skipping")
        return None
    result = asyncio.run(_nod_solve_async(headed, timeout_s))
    if result is None and allow_escalate and not headed:
        cc.notify(
            env,
            "Citas: captcha needed",
            "Automatic Cloudflare solve failed. A browser window is opening - "
            "solve the check there; cookies are harvested automatically.",
            urgent=True,
        )
        result = asyncio.run(_nod_solve_async(True, manual_timeout_s))
        if result:
            result["solved_manually"] = True
    return result


# ---------- validation ----------


def validate_session(result: dict) -> bool:
    """Prove the harvested cookies actually answer the slots API before storing them."""
    start = dt.date.today()
    nxt = (start.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
    end = nxt - dt.timedelta(days=1)
    service = os.environ.get("SERVICE_ID", cc.DEFAULT_SERVICE_ID)
    agenda = os.environ.get("AGENDA_ID", cc.DEFAULT_AGENDA_ID)
    status, body = cc.fetch(
        cc.build_url(service, agenda, start, end),
        result["cookie_header"],
        result["user_agent"],
    )
    if status != 200 or cc.is_challenge(status, body):
        log(
            f"validation failed: HTTP {status}, challenge={cc.is_challenge(status, body)}"
        )
        return False
    try:
        data = cc.unwrap_jsonp(body)
    except (ValueError, TypeError):
        log("validation failed: response is not parseable JSONP")
        return False
    return cc.looks_like_schema(data)


# ---------- self check ----------


def self_check() -> int:
    ok = True
    try:
        import camoufox  # noqa: F401

        print("camoufox package: OK")
    except Exception as exc:
        ok = False
        print(f"camoufox package: MISSING ({exc})")
    try:
        import nodriver  # noqa: F401

        print("nodriver package: OK")
    except Exception as exc:
        print(f"nodriver package: MISSING ({exc}) - fallback engine unavailable")
    chrome = next(
        (
            exe
            for exe in (
                "google-chrome-stable",
                "chromium",
                "chromium-browser",
                "chrome",
            )
            if shutil.which(exe)
        ),
        None,
    )
    print(f"chrome binary for nodriver: {chrome or 'NOT FOUND'}")
    print(f"camoufox profile dir: {PROFILES / 'camoufox'}")
    print(
        "if camoufox fails to launch: uv run --with camoufox python -m camoufox fetch"
    )
    print(f"session file target: {cc.session_path()}")
    return 0 if ok else 1


# ---------- main ----------


def main() -> int:
    env = os.environ
    parser = argparse.ArgumentParser(
        description="Refresh the Cloudflare session for check_slots.py"
    )
    parser.add_argument(
        "--engine",
        choices=("auto", "camoufox", "nodriver"),
        default=env.get("REFRESH_ENGINE", "auto"),
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="open a visible window (for manual solves)",
    )
    esc = parser.add_mutually_exclusive_group()
    esc.add_argument(
        "--escalate",
        dest="escalate",
        action="store_true",
        default=None,
        help="allow headed escalation when the automatic solve fails",
    )
    esc.add_argument(
        "--no-escalate",
        dest="escalate",
        action="store_false",
        default=None,
        help="never escalate to a headed window (what the systemd timer uses)",
    )
    parser.add_argument(
        "--self-check", action="store_true", help="verify engines/binaries and exit"
    )
    args = parser.parse_args()

    if args.self_check:
        return self_check()

    timeout_s = float(env.get("CHALLENGE_TIMEOUT", "240"))
    manual_timeout_s = float(env.get("MANUAL_TIMEOUT", "600"))
    escalate = (
        args.escalate
        if args.escalate is not None
        else (not args.headed and sys.stderr.isatty())
    )

    engines = ["camoufox", "nodriver"] if args.engine == "auto" else [args.engine]
    path = cc.session_path(env)

    for name in engines:
        log(f"engine: {name}")
        solver = solve_camoufox if name == "camoufox" else solve_nodriver
        try:
            result = solver(
                env,
                headed=args.headed,
                timeout_s=timeout_s,
                manual_timeout_s=manual_timeout_s,
                allow_escalate=escalate,
            )
        except Exception as exc:
            log(f"{name} crashed: {exc!r}")
            if name == "camoufox":
                log(
                    "hint: if the camoufox browser is missing run: "
                    "uv run --with camoufox python -m camoufox fetch"
                )
            result = None
        if not result:
            log(f"{name}: no usable session, trying next engine")
            continue

        result["cookie_header"] = cc.cookie_header(result["cookies"])
        if not validate_session(result):
            log(f"{name}: harvested session failed validation, trying next engine")
            continue

        manual = bool(result.get("solved_manually"))
        cc.save_session(
            path, result["cookies"], result["user_agent"], name, solved_manually=manual
        )
        how = "manual solve" if manual else "automatic"
        log(f"session saved to {path} ({how}, engine={name})")
        cc.notify(
            env,
            "Citas: session refreshed",
            f"Fresh cf_clearance stored ({how}, engine={name}). "
            "check_slots.py can run now.",
            urgent=False,
        )
        return cc.EXIT_REFRESH_MANUAL if manual else cc.EXIT_REFRESH_OK

    cc.notify(
        env,
        "Citas: refresh failed",
        "Could not clear the Cloudflare challenge automatically. "
        "Try interactively: uv run refresh_session.py --headed",
        urgent=True,
    )
    return cc.EXIT_REFRESH_FAILED


if __name__ == "__main__":
    sys.exit(main())
