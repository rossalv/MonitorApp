# MonitorApp architecture

MonitorApp is a local desktop app: a Python backend runs the monitors and serves a
web UI on `http://127.0.0.1:8686`, shown in an app window (pywebview, or Edge/Chrome
in `--app` mode). There are no required third-party packages; `curl_cffi` is strongly
recommended (browser TLS fingerprint, far fewer 429s).

```
main.py                     entry point (py main.py / run.bat)
monitorapp/
  app.py                    starts engine + server + window, CLI flags, one copy per data folder
  engine.py                 tasks, proxy lists, settings; one thread per running task
  server.py                 stdlib HTTP server: JSON API + SSE + static UI
  storage.py                JSON files in data/ (settings, tasks, proxies, alerts, state/)
  events.py                 event bus -> SSE, in-memory log & alert history
  http.py                   HttpClient (curl_cffi or urllib), proxies, errors
  proxies.py                proxy parsing + per-task rotation with cooldowns
  discord.py                Alert -> embed, rate-limit aware webhook queue with retries
  filters.py                keyword filter (+include, -exclude, a|b, a+b)
  monitors/
    base.py                 the plugin contract (BaseMonitor, Field, Alert, ...)
    shopify.py              Shopify stores (/products.json)
    rockstar.py             store.rockstargames.com (Next.js data + sitemap)
    page.py                 any web page: text appears / disappears / changes
    _template.py            commented starting point for a new store type (not loaded)
  web/                      the UI: index.html, css/, js/ (vanilla ES modules, no build step)
data/                       created at runtime; never committed
tests/                      pytest; fake stores run on 127.0.0.1
```

## Adding a store type

Create `monitorapp/monitors/<name>.py`:

```python
from monitorapp.monitors import Alert, BaseMonitor, Field, MonitorError, register

@register
class MyStore(BaseMonitor):
    type_id = "mystore"            # stable id saved in tasks.json
    name = "My Store"              # shown on the store-type picker
    description = "Watch My Store for restocks"
    color = "#22c55e"              # badge accent
    icon = "store"                 # see web/js/icons.js (falls back to the first letter)
    default_delay_ms = 30_000
    min_delay_ms = 2_000
    fields = [
        Field("url", "Product URL", kind="url", required=True, multi=True),
        Field("keywords", "Keywords", kind="keywords"),
        Field("alert_restock", "Restocks", kind="toggle", default=True),
    ]

    @classmethod
    def target_label(cls, config): return config["url"]

    def check(self):
        r = self.http.get(self.config["url"]).raise_for_status()
        ...                                    # compare with self.state
        self.state["seen"] = ...; self.ctx.save_state()
        self.alert(Alert(kind="restock", title="...", url="...", image="...", price="$10"))
```

That's all: the module is auto-imported and the UI builds the form from `fields`.

### Contract

* `validate(config) -> config` (classmethod): normalise input, raise `ValueError("msg")`
  to reject (the message is shown in the form). Call `super().validate(config)` first.
* `setup()` once per start, `check()` once per cycle, `teardown()` once per stop. All
  run on the task's own thread. The engine sleeps `delay_ms` (+-10% jitter) between checks.
* Raise to report a failed check: `RateLimited` / `HttpError` / `NetworkError`
  (from `monitorapp.http`, e.g. via `resp.raise_for_status()`) or `MonitorError("msg")`
  for an expected, user-facing problem. The engine logs it, backs off (doubling, max
  120 s; at least 30 s after a first 429 without proxies) and, with proxies, rotates to
  the next proxy instead of waiting. Any other exception is logged as a bug with its location.
* `self.http`: per-task `HttpClient` with cookies, the task's proxy list (rotated per
  request, failing proxies benched 30-60 s) and the user's chosen backend.
  `get(url, params=, headers=, timeout=)` / `post(...)` return a `Response`
  (`status`, `headers` lower-cased, `text`, `content`, `json()`, `url`, `elapsed_ms`,
  `raise_for_status()`). In curl_cffi mode do not set `User-Agent`; Chrome's own
  headers are sent to match the TLS fingerprint.
* `self.state`: a dict persisted to `data/state/<task_id>.json`. Call
  `self.ctx.save_state()` after changing it (writes are batched, but a check that
  alerted is saved right away). It is wiped when the task's settings change or the
  user resets it, so the first check after that is a silent baseline.
  **Monitors must baseline silently**: never alert on the first check.
* `self.http.get(...).json()` replaces lone surrogates (`"\ud83d"`, half an emoji, which
  some stores send) with U+FFFD, so store text can always be logged, saved and sent on.
* `self.ctx.sleep(s)` between requests inside one check (returns early on stop),
  `self.ctx.set_status("Watching 512 products")`, `self.log(msg, level)`.
* `self.alert(Alert(...))`: shown in Activity and sent to Discord.
  `kind` is one of `new`, `new_variant`, `restock`, `low_stock`, `price`, `available`,
  `sold_out`, `removed`, `info` (colours and labels in `ALERT_KINDS`). Use `fields`
  (`add_field(name, value, inline)`), `links` (`add_link(label, url)`, rendered as a
  "Links" field), `image` (thumbnail), `price`, `store`, `description`, and `content`
  (message text such as a role ping; overrides the global ping).

## Runtime

### Tasks and their state

Each running task has a `TaskRunner` thread. A restart (new name, delay, webhook or
proxies, Stop then Start, changed proxy list or HTTP settings) starts a new runner that
first waits (up to 60 s) for the old one. The old one may still be in a request; when
it returns it still sends the alerts it found and saves the state, which the new runner
then loads, so nothing is lost or alerted twice.

Each runner belongs to a **state generation** of its task (`Engine._state_gen`).
Wiping the state (new task settings, *Reset*, delete) starts a new generation, and so
does a new runner that gives up waiting for a stuck old one. A runner of an older
generation can neither save the state nor send alerts, so a slow request that finishes
after a wipe can't bring the old store's products back. Runners are started while the
engine lock is held, so a concurrent start/stop never sees a runner that isn't alive yet.

State is saved at most every 5 s, right after a check that alerted, when the task
stops, and at quit (also for a runner still stuck in a request).

### Discord delivery

`DiscordNotifier` posts from one thread, in order, within the webhook's rate limits.
A transient failure (network, 5xx, a 429 five times in a row) parks the alert and
retries it after 2, 4, 8 ... up to 600 s, for up to an hour, while fresh alerts keep
going out. Any other 4xx (deleted webhook, rejected embed) fails at once. Every outcome
updates the alert's `discord` field (`alert_updated` event), the task's
`discord_failures` count and log, and `discord_health` (see below).

On quit, queued alerts get up to 5 s to go out; what is left is written to
`data/outbox.json` and sent on the next start if under an hour old. Alerts still
`queued`/`retrying` that can't be sent any more are marked `failed`.

### Quitting and the single instance

Quit = Settings → Quit (`POST /api/shutdown`), Ctrl+C / Ctrl+Break, SIGTERM, or (on
Windows) closing the console window, logging off or shutting down: a console handler
runs the same clean shutdown within Windows' ~5 s limit.

`app.py` holds a lock on `data/instance.lock` for the life of the process and writes
the real port to `data/instance.json`. A second launch on the same data folder can't
take the lock: it opens the running copy's window instead (whatever port it ended up
on) and exits, so two engines never run the same tasks.

### Data files

`read_json` accepts a UTF-8 BOM (Notepad, PowerShell). A file that isn't JSON is moved
to `<name>.corrupt-<date>-<time>` (never overwriting an older one) and reported in
the Logs view. A file that can't be *opened* (antivirus, OneDrive, a backup tool) is
retried for ~1.5 s, then the app refuses to start rather than start empty and overwrite
it. `write_json` writes a temp file, fsyncs it and replaces the target; lone
surrogates are written as `\u` escapes.

## HTTP API (all JSON, same origin)

Every `/api/*` request except `GET /api/ping` must send `X-MonitorApp: 1`, reads
included, or gets 403: other websites can't send it, and neither can a monitor that a
store redirects to the app (the HTTP client also refuses redirects from a site to
127.0.0.1/localhost). Mutating requests (POST/PUT/DELETE) also need
`Content-Type: application/json` and no foreign `Origin`. `GET /api/events` can't carry
headers (EventSource), so it is refused when a `Sec-Fetch-Site` header is present and
isn't `same-origin`. Responses are ASCII JSON (`\u` escapes). Errors are
`{"error": "message"}` with 4xx/5xx.

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/api/ping` | (no header needed) | `{app, version}` |
| GET | `/api/bootstrap` | | `{app, version, meta, settings, discord_health, tasks, proxy_lists, alerts (newest first, 100), logs (oldest first, 400)}` |
| GET | `/api/meta` | | `{monitor_types: [TypeMeta], http_backends: {curl_cffi: bool, urllib: true}, impersonate_choices, in_venv: bool, install_curl_cffi}` |
| GET/PUT | `/api/settings` | partial Settings | Settings |
| GET | `/api/tasks` | | `[TaskView]` |
| POST | `/api/tasks` | `{type, config, name?, delay_ms?, proxy_list_id?, webhook_url?, start?}` | `[TaskView]` (several when a `multi` field has several lines) |
| GET/PUT/DELETE | `/api/tasks/{id}` | PUT: same fields as POST except `type` | TaskView / `{ok}` |
| POST | `/api/tasks/{id}/start` `/stop` | | `{ok}` |
| POST | `/api/tasks/{id}/reset-state` | | TaskView (404 if unknown) |
| POST | `/api/tasks/{id}/duplicate` | | TaskView |
| POST | `/api/tasks/bulk` | `{action: start|stop|delete, ids?: [..]}` (no ids = all) | `{ok, count}` |
| GET | `/api/proxies` | | `[ProxyListView]` |
| POST | `/api/proxies` | `{name, proxies: "pasted text"}` | ProxyListView |
| PUT/DELETE | `/api/proxies/{id}` | PUT: `{name?, proxies?}` | ProxyListView / `{ok}` |
| POST | `/api/proxies/test` | `{list_id}` or `{proxies: "text"}`, `url?` | `{url, ok, total, results: [{proxy, ok, status, ms, error}]}` |
| GET/DELETE | `/api/alerts` | `?limit=` | `[AlertEntry]` newest first |
| GET/DELETE | `/api/logs` | `?task_id=&limit=` | `[LogEntry]` oldest first |
| POST | `/api/webhook/test` | `{url?}` (defaults to saved) | `{ok, message, warning}` |
| POST | `/api/shutdown` | | `{ok}`, then the app quits |

A task's `name` that is still its automatic name (`Shopify · kith.com`) follows a
changed store/URL on PUT, even when the client sends the old name back; a custom name is
kept. `reset-state` makes the task forget everything it has seen: it re-baselines
silently on its next check (and restarts if it is running).

`install_curl_cffi` is the command that installs curl_cffi into the Python actually
running, to run in the app folder: `.venv\Scripts\python -m pip install curl_cffi` for
run.bat (`.venv/bin/python ...` for run.sh), `py -m pip install curl_cffi` on Windows
outside a venv, `python3 -m pip install curl_cffi` elsewhere.

### Shapes

```jsonc
// TypeMeta
{"type": "shopify", "name": "Shopify", "description": "...", "color": "#95BF47", "icon": "bag",
 "order": 10, "default_delay_ms": 30000, "min_delay_ms": 1000, "supports_proxies": true,
 "fields": [{"key": "url", "label": "Store URL", "kind": "url", "required": true, "multi": true,
             "placeholder": "...", "help": "...", "default": null, "advanced": false,
             "options": [{"value": "x", "label": "X"}], "min": 1, "max": 10}]}
// Field.kind: text | url | textarea | number | toggle | select | keywords | password

// TaskView
{"id": "t_ab12cd34ef", "type": "shopify", "type_name": "Shopify", "color": "#95BF47", "icon": "bag",
 "name": "Shopify · kith.com", "target": "kith.com", "config": {...}, "delay_ms": 30000,
 "proxy_list_id": "p_..." | null, "proxy_list_name": "", "proxy_count": 0, "webhook_url": "",
 "running": true,                    // desired state (resumes on launch)
 "status": "idle|starting|running|error|stopping", "status_text": "Watching 512 products",
 "checks": 12, "alerts": 1, "errors": 0,     // errors: failed checks
 "discord_failures": 0,              // this task's alerts that finally failed to reach Discord
 "last_check": 1765350000000 | null,
 "last_error": "", "last_error_at": null, "latency_ms": 840, "started_at": 1765349000000, "created_at": ...}

// Settings
{"webhook_url": "", "webhook_username": "MonitorApp", "webhook_avatar_url": "", "webhook_content": "",
 "default_delay_ms": 5000, "http_client": "auto|curl_cffi|urllib", "impersonate": "chrome|edge|safari|firefox",
 "request_timeout_s": 20, "resume_on_launch": true, "theme": "system|dark|light", "sound": false,
 "desktop_notifications": false}

// ProxyListView
{"id": "p_...", "name": "Resi US", "proxies": ["host:port:user:pass", ...], "count": 25, "used_by": 3, "created_at": ...}

// AlertEntry
{"id": 41, "ts": 1765350000000, "task_id": "t_...", "task_name": "...", "type": "shopify", "type_name": "Shopify",
 "kind": "restock", "kind_label": "Restock", "color": 3066993, "title": "Dunk Low Panda", "url": "https://...",
 "image": "https://...", "price": "$110.00", "store": "Kith", "description": "",
 "fields": [{"name": "Stock", "value": "4/9 variants available", "inline": true}],
 "links": [{"label": "Product", "url": "..."}], "footer": "", "key": "", "content": "",
 "discord": "off|queued|retrying|sent|failed",  // off: no webhook for this alert
 "discord_error": ""}                           // short plain-English reason, e.g. "HTTP 404: Unknown Webhook"

// DiscordHealth: ok null = nothing sent to this webhook yet (reset when webhook_url
// changes), true after a delivery or a passing test of the saved webhook, false after an
// alert finally failed; ts = when it last changed (ms)
{"ok": true | false | null, "error": "", "ts": 1765350000000 | null}

// LogEntry
{"id": 120, "ts": 1765350000000, "level": "info|warning|error|alert", "msg": "...", "task_id": "t_..." | null, "task_name": ""}
```

### Live events: `GET /api/events` (Server-Sent Events)

| event | data |
|---|---|
| `hello` | `{}` on connect; re-fetch `/api/bootstrap` after a reconnect |
| `tasks` | `[TaskView]`: changed/added tasks (batched every 0.5 s) |
| `tasks_removed` | `[id]` |
| `tasks_reordered` | `[id]` full order |
| `log` | LogEntry |
| `alert` | AlertEntry |
| `alert_updated` | `{id, discord, discord_error}`: an alert's delivery status changed |
| `alerts_cleared` | `true` |
| `settings` | Settings |
| `proxies` | `[ProxyListView]` |
| `discord_health` | DiscordHealth, whenever it changes |
