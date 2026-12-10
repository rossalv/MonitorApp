# MonitorApp

One clean dashboard for all your store monitors. Plug in a Discord webhook, pick a
store type, paste a URL, and the monitor starts running: like a sneaker bot's task
list, but for monitors. Dark and light mode included.

![MonitorApp tasks, dark mode](docs/screenshots/tasks-dark.png)

| Adding tasks | Activity feed | Light mode |
|---|---|---|
| ![New Shopify task form](docs/screenshots/new-task.png) | ![Activity feed of alerts](docs/screenshots/activity-dark.png) | ![Tasks in light mode](docs/screenshots/tasks-light.png) |

**Store types**

| Store | What it watches | Alerts |
|---|---|---|
| **Shopify** | Any Shopify store (`/products.json`): paste one store per line to add several tasks at once | New products, new sizes/variants, restocks, price changes, sold out, with one-click add-to-cart links per size |
| **Rockstar Store** | store.rockstargames.com (collections, product pages and the sitemap) | New products, new variants, new product pages, restocks, low stock (once per dip, no repeat pings), price changes, sold out |
| **Website** | Any web page | Text appears (e.g. "Add to cart"), text disappears, or the page changes |

More store types can be added as a single Python file: see [Adding a store type](docs/ARCHITECTURE.md#adding-a-store-type).

**Features**

- **Tasks**: add, edit, duplicate, start/stop and bulk actions; live status, last check and alert counts; a detail drawer with each task's live log.
- **Discord**: one default webhook, optional per-task webhooks, bot name/avatar, and an optional ping such as `@everyone` or `<@&ROLE_ID>`. Alerts are queued and sent within Discord's rate limits.
- **Proxies**: named proxy lists (`host:port`, `host:port:user:pass`, `http://user:pass@host:port`, `socks5://…`), rotated per request with failing proxies benched for a minute, plus a built-in proxy tester.
- **Activity**: every alert with its image, price, sizes and links, filterable, even without Discord set up.
- **Logs**: live, filterable console for every task.
- **Survives restarts**: tasks, settings and what each monitor has already seen are saved, so a restart never re-pings old products, and running tasks resume.
- **Fewer blocks**: uses [`curl_cffi`](https://github.com/lexiforest/curl_cffi) to look like real Chrome to the store, which avoids most of the 429s plain Python gets. Without it, the app still runs.

## Getting started (Windows)

1. Install **Python 3.10+** from [python.org](https://www.python.org/downloads/) and tick
   *Add python.exe to PATH*.
2. Download this folder (Code → Download ZIP, then unzip), or `git clone` it.
3. Double-click **`run.bat`**. The first run sets everything up (about a minute), then
   MonitorApp opens in its own window.
4. Paste your **Discord webhook** (Discord → channel settings → Integrations → Webhooks →
   *Copy Webhook URL*) and press **Test**.
5. Click **New task**, choose a store, fill in the URL and press **Add task**. It starts right away.

Keep the black console window open while monitoring: closing it stops the monitors.
To open the dashboard again, run `run.bat` again or browse to <http://127.0.0.1:8686>.

**macOS / Linux:** `./run.sh` does the same.
**Manual:** `py -m pip install -r requirements.txt` then `py main.py`.

Command-line options: `--port 8686`, `--data-dir PATH`, `--no-window` (server only),
`--browser` (use a browser window even when pywebview is installed), `-v` (verbose).

## Tips

- **Check interval**: without proxies, keep Shopify tasks at 30-60 s per store; Shopify
  rate-limits by IP. With a proxy list you can go much faster, because each request uses
  the next proxy.
- **Getting 429 / 430 errors?** Make sure Settings → Monitoring shows `curl_cffi` as
  installed. If it doesn't, run `.venv\Scripts\python -m pip install curl_cffi` in this
  folder (or `py -m pip install curl_cffi` if you run `py main.py` yourself).
- **Keywords** (Shopify, Rockstar): `+dunk, +low, -kids` means the title must contain "dunk" and "low"
  but not "kids". `jordan|dunk` means either. Leave it empty to watch everything.
- **First check is silent**: a new task records what's already in the store and only alerts
  on changes after that.

## Your data

Everything lives in the `data/` folder next to `main.py`: `settings.json` (includes your
webhook), `tasks.json`, `proxies.json`, `alerts.json`, `state/` (what each task has
seen) and `logs/monitorapp.log`. Delete a file in `state/` to make that task re-baseline.
The dashboard only listens on `127.0.0.1`, so other devices on your network can't reach it.

## Development

```
py -m pip install -r requirements-dev.txt
py -m pytest -q
```

Tests run against local fake stores and a fake Discord webhook. See
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how the pieces fit together, the
HTTP API, and how to add a store type.
