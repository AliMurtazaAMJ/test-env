# AdsPower QA Runner

Automated QA for site landing pages using AdsPower profiles bound to US
residential proxies.

The runner validates a proxy, creates an AdsPower profile, verifies the
browser exit IP, opens the configured Google Sites hub, follows the target
link, runs the hover QA, then removes the profile and proxy before moving on.
A direct Facebook entry is still available as a fallback.
Manual QA mode instead keeps a pool of prepared profiles open for a human to
inspect; see [Manual QA mode](#manual-qa-mode).
Two target presets ship by default and are selectable in the web UI:

| Target | Hub link | Landing page | Hover | Session |
|---|---|---|---|---|
| `aboveinsider` | “aboveinsider” | `insurance.aboveinsider.com/get-free-insurance/` | all six units | 120–300 s |
| `charmblessings` | “charmblessings” | `charmblessings.com/happy-birthday-wishes/` | bottom anchor only | 180–300 s, slow scroll |

The default hub is `https://sites.google.com/view/mymonetag/home`. The UI
loads each preset's defaults and lets you edit the hub URL, Facebook URL and
target URL at any time (for example when an article link moves or the About
page is updated). Hub and Facebook entries expect the exact target link text
or path; if it is not on the page yet, the driver refreshes and retries.
Sessions use a random per-profile duration inside the configured range, with
short content-reading pauses and occasional view-only ad stares.

## Architecture

The Python code runs on the same Windows machine as AdsPower:

- AdsPower Local API: `http://127.0.0.1:50325`
- Control server and web UI: `0.0.0.0:8008`
- Playwright attaches to Chrome through the returned CDP websocket.

The web server is a thin FastAPI control plane. QA work runs in child
processes, so the server never imports the runner or mutates its state
directly.

## Layout

| Path | Purpose |
|---|---|
| `qa_runner.py` | Orchestrator: proxy checks, profile lifecycle, concurrency, cleanup. |
| `qa_hover.py` | CDP QA driver: exit-IP check, hub/Facebook entry, hover flow. |
| `qa_manual.py` | Manual-QA supervisor: opens prepared profiles and recycles closed ones. |
| `ads_api.py` | Shared AdsPower API client with throttling and retries. |
| `fingerprint.py` | Profile fingerprint presets and generation. |
| `proxy_check.py` | Proxy parsing, US residential validation, persistent state. |
| `api_throttle.py` | Cross-process AdsPower request limiter. |
| `server.py` | FastAPI server and API routes. |
| `config.py` | Server configuration models and persistence. |
| `jobs.py` | Child-process job manager. |
| `web/` | Static control UI (`index.html`, `app.js`, `style.css`). |
| `state/` | Runtime-only config, logs, reports, locks. Not committed. |
| `proxies.txt` | One `username:password@host:port` line per proxy session. |
| `docs/adspower-api.md` | AdsPower API notes and endpoint corrections. |

## Proxy format

`proxies.txt` contains one proxy per line:

```text
username:password@host:port
```

Blank lines and `#` comments are ignored. Duplicate usernames are skipped.

## Local quick start

```bash
python3 qa_runner.py --dry-run --count 12
python3 qa_runner.py --download-kernels
python3 qa_runner.py --target aboveinsider --count 1 --concurrency 1
python3 qa_runner.py --target charmblessings --count 3 --concurrency 3
python3 qa_manual.py --target aboveinsider --concurrency 2
python3 server.py --host 0.0.0.0 --port 8008
```

The Python defaults point at the local AdsPower API and an empty API key.
Set `ADSPOWER_API_BASE` / `ADSPOWER_API_KEY` or pass `--api` / `--api-key`
when AdsPower requires a key.

## Manual QA mode

`Start manual QA` in the web UI (or `qa_manual.py`) keeps N profiles open at
once for hands-on inspection. Each slot picks a fresh unused proxy, creates a
profile, and opens the selected target's Google Sites hub without clicking the
target link, so the human can browse naturally. The entry mode can be switched
back to Facebook or direct in Settings. The supervisor then polls
`/api/v1/browser/local-active` and treats a profile as closed after two
consecutive absent polls once it has been visible for `manual_min_lifetime`
seconds. Closed profiles are stopped, deleted, and replaced with a fresh proxy
and profile. A profile that is never seen active within `manual_grace_seconds`
is recycled as an open failure.

- The target selector in Settings decides which URL/hub link is used.
- `Stop` leaves every open browser running for the human; it does not delete
  profiles. Run **Cleanup leftovers** afterwards.
- Proxies are never reused within a run. When the list runs out, manual mode
  stops and leaves the remaining browsers open.
- Concurrency is clamped to the free profile slots below the account cap of 12.
- Settings expose `manual_detect_seconds`, `manual_min_lifetime`, and
  `manual_grace_seconds`; defaults are 5, 15, and 30 seconds.
- Automated runs also expose session range, reading-pause chance/duration, and
  ad-stare chance/duration in the same Settings form.

## GitHub Actions deployment

`.github/workflows/runner.yml` starts a temporary Windows runner, installs
the latest AdsPower release, Tailscale, Python, and the app dependencies,
then launches the QA server. It prints the Tailscale IPv4 address and RDP
credentials.

AdsPower itself is installed but never launched by the workflow. After RDP
login, start AdsPower by hand, log in, enable Automation -> API, and paste the
key into the web UI; the API base defaults to `http://127.0.0.1:50325`. The
workflow keeps the runner alive for six hours; stop it manually when
finished.

## Security

- `proxies.txt` contains live proxy credentials. Keep it private.
- The AdsPower API key is entered in the web UI at runtime and is not stored in
  the Python source or the workflow.
- `state/` can contain API keys, logs, and report data; do not commit it.
- Rotate the AdsPower API key if it is exposed.
