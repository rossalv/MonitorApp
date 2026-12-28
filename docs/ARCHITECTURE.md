# MonitorApp architecture

MonitorApp is a local desktop app: a Python backend runs the monitors and serves a
web UI on `http://127.0.0.1:8686`, shown in an app window (pywebview, or Edge/Chrome
in `--app` mode). There are no required third-party packages; `curl_cffi` is strongly
recommended (browser TLS fingerprint, far fewer 429s). With *Phone access* on, a paired
phone can use the same UI over the home network or Tailscale (see below).

```
main.py                     entry point (py main.py / run.bat); puts the old version back if an update fails to start
monitorapp/
  app.py                    starts engine + server + window, CLI flags, one copy per data folder
  control.py                --pair / --install-update: jobs for the running copy, through its local API
  engine.py                 tasks, proxy lists, settings; one thread per running task
  server.py                 stdlib HTTP server: JSON API + SSE + static UI (local and phone listeners)
  remote.py                 phone access: pairing codes, paired devices, the phone listener's life
  phone_guard.py            refuses a phone's URLs and proxies that point at this computer
  updater.py                in-app updates: GitHub release check, download, checks, install, restart
  storage.py                JSON files in data/ (settings, tasks, proxies, alerts, state/)
  autobuy.py                auto-buy once: the lock per item (data/autobuy.json) and the one request to Valor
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
* `prepare(config, http) -> config` (classmethod, optional): runs before `validate` when a
  task is saved, for a lookup at the store that saving needs. Never called under the engine lock.
* `setup()` once per start, `check()` once per cycle, `teardown()` once per stop. All
  run on the task's own thread. The engine sleeps `delay_ms` (+-10% jitter) between checks.
* Raise to report a failed check: `RateLimited` / `HttpError` / `NetworkError`
  (from `monitorapp.http`, e.g. via `resp.raise_for_status()`) or `MonitorError("msg")`
  for an expected, user-facing problem. The engine logs it, backs off (doubling, max
  120 s; without proxies, 429s since the last good check wait at least 30, 60, then
  120 s, or the store's Retry-After if longer) and, with proxies, rotates to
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
  `kind` is one of `new`, `new_variant`, `restock`, `cart_hold`, `low_stock`, `price`,
  `available`, `sold_out`, `removed`, `info` (colours and labels in `ALERT_KINDS`; the engine
  itself adds `auto_buy`). Use `fields`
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
does a new runner that gives up waiting for a stuck old one. Restarts can overlap (an
edit while the new runner is still waiting): each runner waits for the one before it,
and when that one had given up on a stuck runner, the next carries on in its
generation, so the newest runner always owns the state. A runner of an older
generation can neither save the state nor send alerts, so a slow request that finishes
after a wipe can't bring the old store's products back. Runners are started while the
engine lock is held, so a concurrent start/stop never sees a runner that isn't alive yet.
If a wiped state file can't be deleted (antivirus holding it), the restart, reset or
delete still goes ahead and a warning is logged: the file is never loaded again, and
deleting it is retried when the task's next runner starts and at quit (unless the new
generation's first save overwrites it).

State is saved at most every 5 s, right after a check that alerted, when the task
stops, and at quit (also for a runner still stuck in a request, even one a restart is
still waiting for; its state is copied first, since its thread may still be changing it).

### Auto-buy once

`autobuy.py` sends Valor (a checkout bot) one quick task when a task's chosen item comes in
stock. It can place a real order, so every doubt ends in *not* sending.

* **The request**: `GET <valor_url>/quickTask?url=https://<shop host>/cart/<variant id>:1`. The
  inner URL is deliberately not percent-encoded, so `quick_task_path` lets through only a
  host name and ASCII digits. `http.client` directly: no proxies (a task's or the
  environment's), no redirects, no retries (`auto_open = 0`), 5 s to connect and 10 s in all
  for the answer (a timer hangs up, since a socket timeout starts over with every byte).
* **The trigger** (`shopify.py`): `_diff` notes when the chosen variant itself is available in a
  `new`, `new_variant` or `restock` change that the task alerts on (its switches and keywords
  apply; *Max alerts per check* doesn't), and `_send` hands a `BuyItem` to `ctx.auto_buy` after
  the alerts. The first check only records, so it never triggers; it logs what auto-buy is
  waiting for. When a store with + keywords opens, its products are alerted as new, and that
  counts; the "store is open" alert itself doesn't.
* **The lock**: `data/autobuy.json`, `{"version": 1, "locks": {"<host without www.>/<variant id>": {...}}}`,
  for all tasks together and apart from their state, which edits, resets and deletes wipe.
  It is written with outcome `sending` (temp file, fsync, replace, fsync of the folder)
  **before** Valor is asked, under one lock, so racing tasks send one request. If it can't be
  saved, nothing is sent and an alert says so. A file that can't be read or isn't exactly
  what the app writes also stops every purchase; unlike other data files it is never moved
  aside, since without it every item would be free to buy again. While it can't be read, every
  attempt tries again, so restoring it needs no restart.
* **Outcomes**: `accepted` (2xx), `refused` (any other status), `unreachable` (never connected),
  `unknown` (connected, but no clear answer). All keep the lock, and nothing is ever sent
  again by itself. An entry still `sending` when the file is loaded (a crash) becomes
  `unknown` and is announced once.
* **Threads**: each purchase runs on its own thread, after the stock alert is queued. Quitting
  waits for one in flight for what is left of the tasks' 5 s (at least 0.5 s); an answer
  after that is dropped, so the next start reports `unknown`.
* **Stale detections** (`Engine._may_buy`, asked before locking and again right before
  sending): the task must exist and be on, the runner must own the state, and the app must not
  be quitting. A lock taken but not used because of this is released.
* **Reset** (`POST /api/auto-buy/reset`) needs the lock's `ts` too, so an old page can't lift a
  newer lock, and is refused while a request is in flight. It only removes the lock: the next
  purchase needs a new detection.
* Only the PC may change `valor_url`: a phone could otherwise make the app call any address.
  A phone may do the rest (choose items, see and reset locks).

Known limits: the same item through two different domains of one shop (its own and
`*.myshopify.com`) has two locks, and so do two copies of MonitorApp. Valor has no public
documentation for this request; the start of its answer is kept in the lock (`reply`).

In tests, `tests/conftest.py` refuses to open a connection to any Valor that isn't on 127.0.0.1.

### Discord delivery

`DiscordNotifier` posts from one thread, in order, within the webhook's rate limits.
A transient failure (network, 5xx, a 429 five times in a row) parks the alert and
retries it after 2, 4, 8 ... up to 600 s, for up to an hour, while fresh alerts keep
going out. Any other 4xx (deleted webhook, rejected embed) fails at once. Every outcome
updates the alert's `discord` field (`alert_updated` event), the task's
`discord_failures` count and log, and `discord_health` (see below).

On quit, queued alerts get up to 5 s to go out; what is left is written to
`data/outbox.json` and sent on the next start if under an hour old. Posts made while
quitting time out within the time left, and a post still in flight at the deadline
gets up to 1 s more to finish, so an alert that goes out is not saved as well. One
that still hasn't finished is saved anyway (at least once: a rare duplicate rather
than a lost alert). Alerts still
`queued`/`retrying` that can't be sent any more are marked `failed`.

### Quitting and the single instance

Quit = Settings → Quit (`POST /api/shutdown`), Ctrl+C / Ctrl+Break, SIGTERM, or (on
Windows, with a console) closing the console window, logging off or shutting down: a
console handler runs the same clean shutdown within Windows' ~5 s limit.

### No console window (Windows)

run.bat does the setup in its console, then starts `pythonw.exe main.py` with `start`
and ends, so the console closes and MonitorApp has none. Under pythonw.exe `sys.stdout`
and `sys.stderr` are None: main.py points both at `data/logs/console.log` (appended to,
started over above 1 MB) and shows a message box when the app ends with an error, since
nobody would see the traceback. Without a console Windows doesn't call the console
handler, so logging off or shutting down ends the app like a crash: monitor state is as
of its last save (at most `STATE_SAVE_EVERY_S` old, and always saved after an alert).
`MONITORAPP_CONSOLE=1`, or a venv without pythonw.exe, makes run.bat keep its console
and run `python.exe` as before.

Quitting also stops phone access first (see below), so a phone can't change anything
while the app saves and exits.

`app.py` holds a lock on `data/instance.lock` for the life of the process and writes
the real port to `data/instance.json`. A second launch on the same data folder can't
take the lock: it opens the running copy's window instead (whatever port it ended up
on) and exits, so two engines never run the same tasks.

### Phone access

There are two listeners, both served by `server.Handler`; a `remote` flag on the bound
handler class tells them apart. **Trust is decided by which listener accepted the
connection**, never by the peer address or the Host header: a request to the phone port
from 127.0.0.1 is remote too.

* **Local** (`127.0.0.1:8686`, next free port up to +19): the PC's own dashboard, trusted.
  Host allowlist, `X-MonitorApp`, Origin and `Sec-Fetch-Site` checks as described under
  *HTTP API*.
* **Phone** (`0.0.0.0:<remote_port>`, default 8676): bound **only while
  `settings.remote_access` is on** (on Windows, binding to the network makes the firewall
  ask to allow Python, so it never happens unasked). `remote.RemoteAccess.apply()` starts,
  stops or rebinds it live when `remote_access`/`remote_port` change (and once at start-up);
  one switch at a time under a lock. A port that can't be bound (in use, reserved by
  Windows, the dashboard's own port) is reported in the phone status `error` and the log;
  the local listener is never affected. Stopping it ends every phone connection: open
  event streams are woken and closed, kept-alive connections are shut down, and their
  threads get up to 2 s to finish. Turning phone access off keeps the paired devices.

On the phone listener the UI files (index.html, js, css, icons, manifest, and `/pair`,
which is the app shell) are served to anyone, so an unpaired phone can show the pairing
screen. On both listeners a UI file is looked up by its URL in a list of the files in
`web/` (`server.WebFiles`), never built from the request: a URL with a backslash, colon,
`..` or hidden segment is a 404 before anything touches the disk (on Windows,
`web / "\\\\host\\share"` would be a network share). Every `/api/*` request except
`GET /api/ping` and `POST /api/pair` needs a paired device's cookie, or gets
**401 `{"error": "not_paired"}`**; `X-MonitorApp` is required as
on the PC, and writes need `Origin` to be exactly `http://<Host>`. The Host is not
checked there: the cookie (`HttpOnly; SameSite=Strict`) is what stops DNS rebinding and
CSRF. Responses carry the same `Cache-Control: no-store` and the CSP (with
`frame-ancestors 'none'`) on index.html. Phone handlers time out after 120 s of silence,
so a phone that left the network doesn't hold a thread. An unexpected error (500) gives a
phone only `{"error": "Something went wrong. Details are in the log on the computer."}`;
the PC gets `Internal error: <type>: <message>`, and both are logged with the traceback.

**Pairing.** On the PC, `POST /api/remote/pairing` makes an 8-character Crockford base32
code (from `secrets`), valid 10 minutes, single use, replacing any earlier one; the
response has one `http://<address>:<port>/pair?code=...` URL per address (LAN first, then
Tailscale) for the QR code. The code is never in `GET /api/remote`, the bootstrap, a log
line or an event. The phone sends `POST /api/pair {code, name?}`: case, spaces and dashes
don't matter, O/I/L read as 0/1, and the comparison is constant-time. Wrong codes are
counted **per address**: after five from one address, that address can't use this code any
more (not even the right one), but other phones still can, so a device on the network that
sends wrong codes on purpose can't keep the owner from pairing. After 100 wrong codes in all
(from at least 20 addresses) the code is cancelled; even then a guess has about a 1 in 10^10
chance. A new code starts the counts again. Success creates a device and sets
`monitorapp_device=<token>; HttpOnly; SameSite=Strict; Path=/; Max-Age=34560000` (no
`Secure` over plain http on a private network, where Tailscale encrypts its own traffic;
`; Secure` when the phone came in over https through `tailscale serve`).
Pairing, wrong codes, cancellations and expiry are logged.

**Devices** live in `data/devices.json`: `[{id, name, token_hash, created_at, last_seen,
last_ip}]`, where `token_hash` is the SHA-256 hex of the 32-byte url-safe token; the token
itself is never stored or returned. `last_seen`/`last_ip` are saved at most once a minute
per device. Removing a device (any device from the PC; a phone only itself, which also
clears its cookie) rejects its next request and closes its open event streams.

**PC only** (a phone gets 403 `{"error": "That can only be done on the computer running
MonitorApp"}`): changing `remote_access`, `remote_port`, `remote_tailscale_only` or `valor_url` (sending their current values back is fine), creating or
cancelling a pairing code, removing another device, and `POST /api/shutdown`. Everything
else works from a phone, and its changes are logged with the device's name, e.g.
`Phone 'Pixel 7': stopped Shopify · kith.com`.

**Not this computer from a phone** (`phone_guard.py`, called from `App._from_phone` and
`App.update_settings`; the engine knows nothing about it): a phone gets 400 `{"error": "A
phone can't point MonitorApp at this computer's own addresses. Do this on the computer."}`
for any URL or proxy host in its request that is, or resolves to (`getaddrinfo`, every
result), a loopback, unspecified or link-local address, `localhost`/`*.localhost`, or one of
this computer's own addresses (`remote._candidate_ips`). That covers `POST/PUT /api/tasks`
(every config field of kind `url`, each line, as typed and as the store type cleans it up,
plus `webhook_url`), `PUT /api/settings` (`webhook_url`, `webhook_avatar_url`), `POST
/api/webhook/test` (`url`), `POST /api/proxies/test` (`url`, `proxies`) and `POST/PUT
/api/proxies` (proxy hosts). Otherwise a phone could make the app read or poke other
services on this machine (a page task's text comes back in alerts). Only values the request
sets or changes are checked, so a phone can still rename, stop or re-save a task, proxy list
or settings the PC pointed at this computer. A name that can't be looked up is not refused.
The PC is trusted: it can watch `http://localhost/...` pages.

**Addresses** (`remote.local_addresses`): the PC's IPv4 addresses that are private
(RFC 1918) or Tailscale (100.64.0.0/10), from `getaddrinfo(gethostname())` plus the
UDP-connect trick toward 8.8.8.8 and 100.100.100.100 (which only looks up a route: nothing
is sent). Loopback, link-local and public addresses are left out. Re-read on every request
for the status.

**Tailscale only** (`settings.remote_tailscale_only`, for a server with a public address):
the phone listener's `Server.verify_request` asks `RemoteAccess.peer_allowed(ip)` and closes
any connection whose peer isn't in 100.64.0.0/10 before reading a byte, so the rest of the
internet doesn't even get the pairing page. Pairing and the device cookie still apply on
top. Turning it on restarts a running listener (`apply(reconnect=True)`), which drops open
connections from other addresses; the status `addresses` and the pairing URLs then list
Tailscale addresses only. This is a filter on top of the trust model above, not a source
of trust: a Tailscale peer is still a phone.

**https through `tailscale serve`** (iPhone browsers reload a plain-http page on every tap,
even for a `#` link): `tailscale serve --bg http://127.0.0.1:<remote_port>` terminates TLS
for `https://<machine>.<tailnet>.ts.net` and passes requests on to the phone listener from
127.0.0.1, keeping `Host` and adding `X-Forwarded-For` (the phone's tailnet address, IPv4
or fd7a:115c:a1e0::/48) and `X-Forwarded-Proto: https`. Those two headers are believed
only on the phone listener and only from a loopback peer (`Handler._peer`); then they give
the client's IP (pairing counts, `last_ip`), the expected `Origin` (`https://<Host>`) and
the cookie's `Secure` flag. So `peer_allowed` lets loopback connect, and every request is
then checked with `RemoteAccess.request_allowed(ip, funnel)` on the forwarded address (403
`Phone access is Tailscale only` if "Tailscale only" refuses it, e.g. Tailscale Funnel
passing on the internet, or a plain local connection). `tailscale serve` also marks what
Funnel passes on with `Tailscale-Funnel-Request: ?1`; with "Tailscale only" on, a request
carrying that header is refused whatever its forwarded address. Like the forwarded
headers, it is only believed on the phone listener from a loopback peer
(`Handler._via_funnel`). The status `addresses` start with `{"kind": "tailscale_https", ...}`
for each `tailscale serve status --json` web handler whose `/` proxies to
`http://127.0.0.1:<remote_port>` (cached 30 s), so the QR code and `--pair` use it first.

**From a terminal** (`control.py`, for a server without a screen): `main.py --pair` and
`main.py --install-update [VERSION]` find the running copy through the port in
`data/instance.json` and use its local API like the PC's own page would (`X-MonitorApp`,
`Origin: http://127.0.0.1:<port>`, no proxies). `--pair` turns phone access on if needed,
makes a code and prints it with its URLs, and a QR code when the `qrencode` program is
installed. `--install-update` checks GitHub, installs the newest release (or VERSION) and
follows it until the copy started after the update answers, then reports that version or
the update's `last_result` message. Neither starts the app or creates a data folder.

### Updates

`updater.py` installs the newest GitHub release of `rossalv/MonitorApp`. The repository
and hosts are constants (`REPO`, `API_BASE`, `ALLOWED_HOSTS`, `SCHEME = "https"`): no
setting, environment variable or request can change them. Requests use urllib directly
(a system proxy is fine, a task's proxy list never is), TLS verified (system certificates
plus certifi's), `User-Agent: MonitorApp/<version>`.

* **Check**: `GET /repos/rossalv/MonitorApp/releases/latest` (GitHub leaves out drafts and
  prereleases) with the cached ETag; tags `v1.2.0` / `1.2.0` only (ASCII digits). The
  result is cached in `data/update.json` (`last_checked`, `etag`, `latest`, `skipped`,
  `last_result`). The app checks 20 s after it starts and then every 24 h (an hour after
  a failed check) while `settings.update_check` is on and no install is busy (a failed
  install doesn't stop them); a manual check runs at most once a
  minute. A check gives up after 60 s in all. Offline, rate limits (60 an hour without a
  token) and junk answers become plain messages in `check_error`.
* **Download** (`POST /api/update/install`, PC only): the release zipball, every redirect
  hop https and on `ALLOWED_HOSTS` (checked before it is followed), at most 40 MB and 10
  minutes (a connection that trickles can't hold it forever), streamed to
  `data/updates/<tag>.zip.part`, then renamed. GitHub's zipball often has no size, so
  `install.progress` is then `null` (the UI shows a moving bar).
* **Checks before anything changes**: one top folder (stripped); no absolute paths, `..`,
  drive letters, backslashes, `:`, control characters, Windows device names (`CON`,
  `NUL`, `COM1`..., also `nul.txt` and `nul .txt`), 8.3 short names (`VENV~1`), trailing
  dots/spaces, links, encrypted entries or names that differ only by case; at most 5000
  files and 100 MB unpacked; every CRC; `main.py`, `run.bat`, `run.sh`,
  `requirements.txt`, `monitorapp/__init__.py` and `monitorapp/app.py` present; exactly
  one `__version__ = "x.y.z"` in its `monitorapp/__init__.py` (read with `ast`, never
  run) equal to the tag; every `.py` outside `tests/` compiles on this Python
  (`compile()` only: a `main.py` with a syntax error would take the crash guard down with
  it). Entries under `data/`, `.venv/`, `venv/` and `.git/` are ignored.
* **Install**: refused in a git clone ("Run git pull"), and while `pending.json` is still
  `installing` or `restoring` (the old files aren't all back yet; the backup it points to
  is their only good copy, so `make_backup` never rebuilds that folder either); the .exe updates differently (below). App folder =
  the parent of the `monitorapp` package; the data folder, `.venv`, `venv` and `.git` are
  never touched. Identical files are skipped (run.bat may be running). A file renamed
  only in case gets the release's name. Every file that will be overwritten or deleted
  is copied to `data/updates/backup-<old>/files/` with a `backup.json` list (replaced,
  deleted, added, new folders) first, all of it fsynced (the folders too, except on
  Windows) so that a power cut can't leave empty backup files. Then the monitors stop as on Quit (state saved,
  queued Discord alerts sent), `data/updates/pending.json` (`{from, to, backup, state:
  "installing"}`) is written, files are written via a temp file + `os.replace` in the
  same folder (`monitorapp/__init__.py`, the version, last), and old files the release
  doesn't have are deleted, only under `monitorapp/`, `tests/` and `docs/`, never through
  a link, junction or mount point or outside the app folder (`__pycache__` is left
  alone). Any error puts the backup back (in reverse order) and removes added files and
  folders ("Update failed: <reason>. Nothing was changed."); the app then restarts on the
  old version. Quitting during the download cancels the update.
* **Restart**: `pending.json` becomes `installed` and the app exits with code 75
  (`RESTART_EXIT_CODE`; not 3, which is what `abort()` returns on Windows). run.sh, and
  run.bat when it keeps its console, set `MONITORAPP_LAUNCHER=1` and start it again on 75
  (after installing a changed requirements.txt). Without a console run.bat has ended, so
  the app runs `cmd /c run.bat <same args> --after-update` itself, in a minimised
  window that closes unless run.bat has a problem to show. The run.bat of 1.2.0 and
  older, still running during the update that brings this one, comes in through the
  `start` label with the variable set, which is why the new one clears it before
  pythonw.exe. Both launchers can be replaced while they run, so: run.bat keeps everything
  after Python on one line and leaves it with `goto start` (cmd.exe reads a .bat by byte
  offset but looks labels up again); run.sh is all functions, called on its last line
  with `exit`. Started any other way, the app starts `python main.py <same args>
  --after-update` itself, detached, with the data folder made absolute (a relative
  `--data-dir` or `MONITORAPP_DATA` would otherwise point elsewhere from the app folder).
  `--after-update` waits up to 20 s for the data folder's lock instead of handing over to
  the running copy. `data/updates/restart.json` (`{window, port}`, valid 10 minutes)
  lets the next copy take the same port and leave a browser app window that is still
  open alone (it reconnects); after pywebview, or with no window, a new one opens.
* **After the restart**, once the server is up, `Updater.after_start()` marks
  `pending.json` `done`, sets `last_result` (`{ok, from, to, message}`, shown once by the UI
  and cleared with `POST /api/update/dismiss-result`) and deletes older backups (the
  newest is kept) and leftover downloads. The page notices the new `version` in the
  bootstrap and reloads, so the new JS and CSS load.
* **Crash guard** (`main.py`, standard library only, never imports `monitorapp` to decide):
  if the new version raises (or exits with an error) before its server is up while
  `pending.json` says `installed` and the version on disk (parsed with `ast`) is that
  version, `pending.json` becomes `restoring`, the backup is put back (the version file
  last), then `rolled_back` with "Version X didn't start, so MonitorApp went back to Y."
  and the old version starts again (exit code 75, or a detached start). An error that
  `app.main` marks `monitorapp_not_a_start` (an attribute on the exception) is not a failed
  start and rolls nothing back: anything from `--pair` / `--install-update`, which can run
  while `pending.json` is still `installed` (the app was quit before the new version
  started). An argparse usage error (exit code 2) still rolls back, since a new version
  may reject the options the old one was started with (`exe_check.py` relies on this). It never loops:
  `rolled_back` is never rolled back again. It fsyncs each `pending.json` it writes (and
  its folder, except on Windows). A `pending.json` still `installing` or
  `restoring` at start (power cut mid-install, or a file held open by antivirus during
  the restore) is undone before anything is imported, at every start until it is
  complete; `after_start()` never marks it `done`.

### MonitorApp.exe

`packaging/build_exe.py` builds a one-file, windowed `MonitorApp.exe` with PyInstaller
(pinned in `packaging/requirements.txt`): Python, every `monitorapp` module (the store
plugins are found with `pkgutil`, so `--collect-submodules`), `monitorapp/web/` and
curl_cffi with its libcurl. No UPX, and a version resource, both because antivirus
flags packed or anonymous executables more often. At start the bootloader unpacks it to
a temporary `_MEI…` folder, so `__file__` paths point there; the app's own folder is
the one with the .exe (`sys.frozen`): `data/` is next to it (`main.APP_DIR`,
`app.default_data_dir`) and a restart runs `sys.executable` itself. There is no console:
`sys.stdout` is None, which `main.py` already handles for pythonw.exe (console.log and a
message box).

`.github/workflows/exe.yml` builds it on a Windows runner on every push that could
change it, scans it with Defender, runs `.github/scripts/exe_check.py` (no console, data
folder, every store type, curl_cffi, the UI, `--version-check`, the update swap while it
runs, going back, quit) and keeps it as a run artifact for 7 days. The release workflow
does the same before it publishes, and attaches it to the release as `MonitorApp.exe`
(`gh release create` uploads to a draft, then publishes, so no release is ever seen
without it).

**Updates of the .exe** (`Updater.exe()` is set): the check also keeps the release's
`MonitorApp.exe` asset (`{id, size, sha256}` from GitHub's `digest`). Install
downloads `GET /repos/…/releases/assets/<id>` with `Accept: application/octet-stream`
(a redirect to `release-assets.githubusercontent.com`, also on `ALLOWED_HOSTS`), at most
200 MB, to `data/updates/MonitorApp-<version>.exe`; it must be exactly the listed size
and SHA-256 and start with `MZ`. Then it is run with `--version-check FILE` (main.py:
import the whole app, write `__version__`, quit; 120 s), which must give the release's
version; if antivirus blocks it, this is where the update stops, before anything
changed. It is copied next to the running .exe (`.MonitorApp.exe.new`, same drive), the
monitors stop, `pending.json` becomes `{kind: "exe", from, to, exe, old, state:
"installing"}`, the running .exe is renamed `MonitorApp.old.exe` (Windows allows
renaming a running program, not overwriting it), the new one is renamed into its place,
`pending.json` becomes `installed`, and the app restarts into the new file. If the
second rename fails the first is undone. `after_start()` of the new version marks it
`done` and deletes `MonitorApp.old.exe` (retrying for 30 s while the old process exits).
If the new .exe fails before its server is up, `main._undo_failed_exe_update` renames it
`MonitorApp.failed.exe`, renames `MonitorApp.old.exe` back, marks `rolled_back` and
starts it; that version's `after_start()` deletes the failed one. `installing` found at
start by the new .exe itself (cut off between the rename and the note) counts as
installed.

### Data files

`read_json` accepts a UTF-8 BOM (Notepad, PowerShell). A file that isn't JSON is moved
to `<name>.corrupt-<date>-<time>` (never overwriting an older one) and reported in
the Logs view. A file that can't be *opened* (antivirus, OneDrive, a backup tool) is
retried for ~1.5 s, then the app refuses to start rather than start empty and overwrite
it. `write_json` writes a temp file, fsyncs it and replaces the target; lone
surrogates are written as `\u` escapes. `autobuy.json` has stricter rules (see *Auto-buy once*).

## HTTP API (all JSON, same origin)

This section describes the local listener; the phone listener adds a device cookie
and a stricter Origin rule (see *Phone access*).

Every `/api/*` request except `GET /api/ping` must send `X-MonitorApp: 1`, reads
included, or gets 403: other websites can't send it, and neither can a monitor that a
store redirects to the app (the HTTP client also refuses redirects from a site to
127.0.0.1/localhost). Mutating requests (POST/PUT/DELETE) also need
`Content-Type: application/json` and no foreign `Origin`. `GET /api/events` can't carry
headers (EventSource), so it is refused when a `Sec-Fetch-Site` header is present and
isn't `same-origin`; `HEAD /api/events` gets 405 (the stream never ends, so it would
hold a thread). Responses are ASCII JSON (`\u` escapes). Errors are
`{"error": "message"}` with 4xx/5xx.

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/api/ping` | (no header needed) | `{app, version}` |
| GET | `/api/bootstrap` | | `{app, version, meta, settings, discord_health, tasks, proxy_lists, alerts (newest first, 100), logs (oldest first, 400), auto_buy: AutoBuyStatus, remote: RemoteStatus, update: UpdateStatus, client: {remote: bool, device: {id, name} \| null}}` |
| GET | `/api/meta` | | `{monitor_types: [TypeMeta], http_backends: {curl_cffi: bool, urllib: true}, impersonate_choices, in_venv: bool, install_curl_cffi}` |
| GET/PUT | `/api/settings` | partial Settings; on/off settings take only `true`/`false` (or `1`/`0`), anything else is a 400 naming the setting | Settings |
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
| GET | `/api/auto-buy` | | AutoBuyStatus |
| POST | `/api/auto-buy/reset` | `{key, ts}` of the lock to lift | AutoBuyStatus; 409 if that lock is gone, newer or still being sent |
| POST | `/api/shutdown` | | `{ok}`, then the app quits (PC only) |
| GET | `/api/remote` | | RemoteStatus (`current` marks the asking phone) |
| POST/DELETE | `/api/remote/pairing` | | POST: `{code, expires_at, urls: ["http://<addr>:<port>/pair?code=..."]}` / DELETE: `{ok}` (PC only) |
| DELETE | `/api/remote/devices/{id}` | | `{ok}`; a phone may only remove itself (and its cookie is cleared) |
| POST | `/api/pair` | `{code, name?}` (phone listener only; no cookie needed) | `{ok, device: {id, name}}` + `Set-Cookie`, or 403 `{"error": "Wrong or expired code"}` |
| GET | `/api/update` | | UpdateStatus |
| POST | `/api/update/check` | | UpdateStatus after asking GitHub (at most once a minute) |
| POST | `/api/update/install` | `{version}`: must be the available latest | 202 UpdateStatus; the install runs in the background (PC only) |
| POST/DELETE | `/api/update/skip` | POST: `{version}` | UpdateStatus |
| POST | `/api/update/dismiss-result` | | UpdateStatus without `last_result` |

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
             "options": [{"value": "x", "label": "X"}], "min": 1, "max": 10,
             "disabled_by": "new_only"}]}
// Field.kind: text | url | textarea | number | toggle | select | keywords | password
// Field.disabled_by (optional): key of a toggle that greys this field out while it is on,
//   or a list of toggle keys (greyed while any of them is on), e.g. ["new_only", "first_page_only"]
// Field.shown_by (optional): key of a toggle; the field is only in the form while it is on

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
 "desktop_notifications": false,
 "remote_access": false,             // phone access on/off (PC only)
 "remote_port": 8676,                // 1024-65535, not the dashboard's port (PC only)
 "remote_tailscale_only": false,     // phone listener refuses non-Tailscale peers (PC only)
 "update_check": true,               // check GitHub for a new release at start and once a day
 "valor_url": ""}                    // http://host:port of Valor; empty = auto-buy is off (PC only)

// AutoBuyStatus: items auto-buy already tried, newest first; error: why the lock file can't be read
{"locks": [{"key": "kith.com/4001", "host": "kith.com", "variant_id": "4001", "title": "Dunk Low Panda", "size": "9",
            "url": "https://...", "image": "https://...", "price": "$110.00", "ts": 1765350000000,
            "outcome": "sending|accepted|refused|unreachable|unknown", "detail": "HTTP 200", "reply": ""}],
 "error": ""}

// RemoteStatus (phone access)
{"enabled": true, "listening": true, "port": 8676,
 "error": "",                        // why it isn't listening although enabled (port in use, ...)
 "tailscale_only": false,            // settings.remote_tailscale_only; addresses then lists Tailscale ones only
 "addresses": [{"kind": "tailscale_https|lan|tailscale", "address": "192.168.1.20", "url": "http://192.168.1.20:8676/"}],
 "devices": [{"id": "d_...", "name": "Pixel 7", "created_at": ..., "last_seen": ..., "last_ip": "192.168.1.30",
              "current": false}],    // true for the phone that is asking
 "pairing": {"active": false, "expires_at": 1765350600000 | null}}

// UpdateStatus (a phone always gets can_install false, "Install updates on the PC.")
{"current": "1.1.0", "auto_check": true, "checking": false,
 "last_checked": "2026-12-11T10:00:00Z" | null, "check_error": "plain message" | null,
 "latest": {"version": "1.2.0", "name": "MonitorApp 1.2.0", "notes": "markdown (untrusted)",
            "url": "https://github.com/rossalv/MonitorApp/releases/tag/v1.2.0", "published_at": "..." | null} | null,
 "available": true,                  // latest > current
 "skipped": "1.2.0" | null,
 "install": {"state": "idle|downloading|verifying|installing|restarting|failed",
             "progress": 0.42 | null,      // download fraction; null when GitHub sends no size
             "error": "Update failed: ... Nothing was changed." | null},
 "can_install": true, "cannot_install_reason": null | "You're running from a git clone. Run git pull to update.",
 "last_result": {"ok": true, "from": "1.1.0", "to": "1.2.0", "message": "Updated to 1.2.0"} | null}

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
| `auto_buy` | AutoBuyStatus, whenever a lock is taken, gets its outcome or is reset |
| `remote` | RemoteStatus, when phone access is turned on/off or fails, a device is paired or removed, or pairing starts/ends (each phone's stream marks its own device `current`) |
| `update` | UpdateStatus, whenever it changes (a check starts or ends, download progress, install state, skip, result) |
