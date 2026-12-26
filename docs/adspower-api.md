# AdsPower Local API Notes

## Connection

- Base URL: `http://<host>:50325`
- Auth header: `Authorization: Bearer <API_KEY>` when a key is configured.
- Local API must be enabled in AdsPower under **Automation -> API**.
- The key is account-specific. Resetting it invalidates the old key.

The Python defaults use `http://127.0.0.1:50325` and an empty key. The GitHub
Actions deployment seeds the account key into
`C:\adspower-qa\state\web_config.json`; do not commit keys to this repository.

## Endpoints used

| Method | Path | Purpose |
|---|---|---|
| GET | `/status` | Health check. |
| POST | `/api/v2/browser-profile/list` | List profiles. Body `{page, limit}`. |
| POST | `/api/v2/browser-profile/create` | Create a profile. |
| POST | `/api/v2/browser-profile/delete` | Delete profiles. Body `{profile_id: [pid]}`. |
| GET | `/api/v1/browser/start` | Start a profile; returns `data.ws.puppeteer`. |
| GET | `/api/v1/browser/stop` | Stop a profile. |
| GET | `/api/v1/browser/local-active` | List profiles active on this machine (manual-QA detection). |
| GET | `/api/v1/browser/active?user_id=<pid>` | Confirm one profile's active status (manual-QA grace check). |
| POST | `/api/v2/proxy-list/list` | List proxies. Body `{page, limit}`. |
| POST | `/api/v2/proxy-list/create` | Create proxy entries (array body). |
| POST | `/api/v2/proxy-list/delete` | Delete proxies. Body `{proxy_id: [id]}`. |
| GET | `/api/v2/browser-profile/kernels` | List kernels and `is_downloaded`. |
| POST | `/api/v2/browser-profile/download-kernel` | Download a kernel. Body `{kernel_type, kernel_version}`. |

### Important endpoint corrections

- Delete uses `POST /api/v2/browser-profile/delete` with
  `{"profile_id": ["<pid>"]}`. The old `/api/v1/user/delete` form does not work
  and was the cause of profiles accumulating to the account cap.
- Profile creation uses `proxyid` (already-added proxy), not inline proxy
  fields.

## Rate limit

AdsPower documents a low request limit (roughly **1 request/second** for many
endpoints). Exceeding it produces `AggregateError` or `Too many requests`.

Mitigation:

- `api_throttle.py` enforces at least 1.1 seconds between calls using a shared
  lock file.
- The runner and every `qa_hover` subprocess call the throttle.
- API retries back off on `AggregateError` and `Too many`.

## Kernels

List:

```bash
curl -H "Authorization: Bearer $KEY" \
  "http://<host>:50325/api/v2/browser-profile/kernels?kernel_type=Chrome"
```

Each item includes `kernel`, `kernel_type`, and `is_downloaded`.

Download:

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"kernel_type":"Chrome","kernel_version":"157"}' \
  "http://<host>:50325/api/v2/browser-profile/download-kernel"
```

The request returns immediately; poll the list until `is_downloaded` is true.

Runner preference: `157 -> 156 -> 155 -> 154`.

## CDP websocket

`browser/start` returns:

```json
{"data": {"ws": {"puppeteer": "ws://127.0.0.1:<port>/devtools/browser/<id>"}}}
```

The host is loopback on the AdsPower machine. Playwright attaches with
`chromium.connect_over_cdp(ws)`.

- **Local:** works as-is.
- **Remote:** the debug port is not exposed. Rewriting the host with
  `--ws-host` only helps if the port is reachable. Otherwise `wait_cdp` fails and
  `qa_hover` exits 5, and the runner stops immediately.

`cdp_mask` hides CDP from the page; it does not change the bind address.

## Profile creation fields

The runner sends:

```json
{
  "name": "qa-<runid>-<seq>",
  "group_id": "0",
  "proxyid": "<proxy-id>",
  "fingerprint_config": {
    "browser_kernel_config": {"type": "chrome", "version": "157"},
    "automatic_timezone": "1",
    "language_switch": "0",
    "language": ["en-US", "en"],
    "page_language_switch": "1",
    "page_language": "en-US"
  },
  "remark": "qa-runner us residential"
}
```

## Manual QA mode

`qa_manual.py` prepares profiles with `qa_hover.py --prepare-only`, which
attaches over CDP, follows the Google Sites hub (or Facebook/direct entry when
configured) until the target link is visible, then parks the mouse and returns
without clicking or closing the browser.

- Detection uses one `GET /api/v1/browser/local-active` call per cycle; a
  profile is closed after two consecutive absences once it has been seen
  active for `manual_min_lifetime` seconds.
- A profile that never appears active within `manual_grace_seconds` is
  double-checked with `GET /api/v1/browser/active?user_id=<pid>` before it is
  recycled.
- Closed profiles are stopped, deleted, and their proxy entry is deleted. The
  slot refills from the next unused proxy.
- Stopping the supervisor leaves browsers open; cleanup is a separate action.

## Error handling

- `AdsApi.retry()` retries up to 4 times on `AggregateError`/`Too many`.
- Proxy creation is idempotent: if the create call errors but a proxy with the
  same `user` exists, it is reused.
- Deletion is confirmed by re-listing; a profile that survives deletion stops
  the run.
- Profile deletion can fail while a browser is running; the runner stops the
  profile and retries.

## Account cap

The runner uses a hard cap of 12 concurrent profiles. If the account already
has 12 profiles, the run aborts with:

```text
!! account profile cap reached (12); run --cleanup and retry
```

## Docs

- AdsPower API help: <https://help.adspower.com/docs/api>
- Local API reference: <https://localapi-doc-en.adspower.com/docs/Rdw7Iu>
- GitHub: <https://github.com/AdsPower/localAPI>
