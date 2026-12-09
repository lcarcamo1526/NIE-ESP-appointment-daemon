# NIE-ESP-appointment-daemon

Just notify whenever there is a slot available for a NIE appoint at an Spain consulate.

A low-traffic daemon that watches the Spanish Consulate General in Bogotá's
[appointment widget](https://www.citaconsular.es/es/hosteds/widgetdefault/25cecd0cad928e55e3765c1a6ac2d51e2/)
for free **NIE / NICE slots** (service group "4. Número de Identidad de Extranjeros",
`bkt1165538` / agenda `bkt119284`) and pushes an alert the moment one appears.
**You book by hand** — the daemon only detects, it never submits a booking.

## How it works

```
refresh_session.py (rare: daily timer / on demand)
  Camoufox (stealth Firefox) -> nodriver (system Chrome) fallback ladder
  drives a real browser through the Cloudflare challenge, harvests
  PHPSESSID + cf_clearance + the exact User-Agent -> session.json (0600)
        |
        v
check_slots.py (3x/day timer, stdlib only, no browser)
  GET /onlinebookings/datetime/ JSONP, one request per calendar month
  (9 months, same window the widget itself scans), ~1 s jitter between
  requests -> parses Slots / maxDays -> ntfy alert + logs/observations.jsonl
```

Verified facts about the target (2026-12-09):

- The widget is a Bookitit app; the whole flow is 5 JSONP GETs, **no login and
  no bearer token**. Auth is the `PHPSESSID` + `cf_clearance` cookie pair,
  bound to the User-Agent and IP that obtained them.
- Cloudflare fronts the site with a managed/Turnstile challenge. It either
  clears passively after ~1–3 minutes or needs a checkbox click; once a
  clearance exists in a browser profile, reloads pass instantly.
- Responses look like `{"Slots":[...], "maxDays":"YYYY-MM-DD"}`; `maxDays` is
  logged on every run as a cheap "did anything new appear?" signal.

## Setup

1. **Requirements:** [`uv`](https://docs.astral.sh/uv/), an ntfy app on your
   phone (or set `NTFY_TOPIC=` empty and rely on desktop notifications), and
   Chrome/Chromium present for the nodriver fallback (Camoufox downloads its
   own browser).
2. `cp .env.example .env` and fill in `NTFY_TOPIC` (a long random string you
   subscribe to in the ntfy app). Optionally set `HEALTHCHECKS_URL` to a
   healthchecks.io ping URL — a dead monitor then alerts you too.
3. Install dependencies into the project venv: `uv sync`
   (camoufox + nodriver + playwright; needs to download once).
4. One-time Camoufox browser download (~150 MB):
   `uv run --with camoufox python -m camoufox fetch`
   (skippable for now — the nodriver fallback uses your system Chrome.)
5. First session (interactive — solve the captcha if a window opens):
   `uv run refresh_session.py --headed`
6. Verify the checker: `uv run check_slots.py` → expect `no slots …` today.
7. Schedule it: `bash systemd/install.sh` (user-level systemd timers:
   check 3×/day at 08/12/16 Bogota time + session refresh daily at 07:30).
   If you previously installed the old `citas.timer` from the parent
   `citas/` folder, this replaces it — the old one read a manual `COOKIE`
   from `.env` and checked only 3 months; the new flow uses `session.json`
   and 9 months. You can then delete the old units and `COOKIE=` line.

## Daily life

- **Slots alert (urgent):** open the widget link and book by hand, fast.
- **"Session expired" alert:** run `uv run refresh_session.py --headed` once,
  solve the captcha if asked; the cookies are harvested automatically.
- **"Schema changed" alert:** the Bookitit response shape moved; inspect the
  saved response in `logs/` before trusting a "no slots" reading.
- **No alert at all for a day** (only if you set `HEALTHCHECKS_URL`): the
  monitor itself is dead — check `systemctl --user list-timers 'citas*'`.

## Exit codes

| `check_slots.py` | meaning            |
|------------------|--------------------|
| 0                | no slots           |
| 10               | slots found        |
| 20               | session expired / refresh failed |
| 1                | other error        |

| `refresh_session.py` | meaning                          |
|----------------------|----------------------------------|
| 0                    | session refreshed automatically  |
| 2                    | refreshed, but a human solved it |
| 3                    | could not refresh                |

## Learning the release pattern

Every run appends to `logs/observations.jsonl` (`ts`, `month`, `slots`,
`max_days`, …). After ~a week, look for when `maxDays` jumps or slots appear;
then point `systemd/citas-burst.timer` at that window (it ships disabled) so
the checker polls every ~2 minutes instead of 3×/day. That is what actually
catches slots — they get taken in minutes.

## Etiquette & scope

Personal use: a handful of requests per day plus short burst windows, jittered,
with backoff on errors — the same cadence the widget itself uses. Respect 429s,
never parallel-burst against the consulate, and keep booking manual.

## Troubleshooting

- `uv run refresh_session.py --self-check` reports engine/binary availability.
- Camoufox launch fails → the browser binary is missing:
  `uv run --with camoufox python -m camoufox fetch`.
- Both engines fail → the IP reputation likely dipped; solve manually once
  (`--headed`) or wait a day. The persistent profile (`.profiles/`) keeps the
  clearance warm between solves.
- `session.json` contains live cookies — it is gitignored; treat it like a
  password.