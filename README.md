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
| **Shopify** | Any Shopify store (`/products.json`): paste one store per line to add several tasks at once. Tick **New products only** to check just the newest 250 products (one request per check) for new products, or **First page only** to check the newest 250 for new products, restocks and new sizes | New products, new sizes/variants, restocks, price changes, sold out, the store opening (password page removed), with one-click add-to-cart links per size |
| **Rockstar Store** | store.rockstargames.com (collections, product pages and the sitemap) | New products, new variants, new product pages, restocks, low stock (once per dip, no repeat pings), price changes, sold out; one alert per product with every size that changed, and a store-wide sale as one message. A last unit or two that keeps leaving and coming back as shoppers' carts hold and release it comes as one "Cart hold" alert, not a restock every hour |
| **Website** | Any web page | Text appears (e.g. "Add to cart"), text disappears, or the page changes; password, queue and bot-check pages are skipped, not read as the page |

More store types can be added as a single Python file: see [Adding a store type](docs/ARCHITECTURE.md#adding-a-store-type).

**Features**

- **Tasks**: add, edit, duplicate, start/stop and bulk actions; live status, last check and alert counts; a detail drawer with each task's live log.
- **Discord**: one default webhook, optional per-task webhooks, bot name/avatar, and an optional ping such as `@everyone` or `<@&ROLE_ID>`. Alerts are queued and sent within Discord's rate limits, and retried for up to an hour while Discord is down. If Discord refuses them (for example, the webhook was deleted), the Tasks page says so and Activity marks the alerts it missed.
- **Proxies**: named proxy lists (`host:port`, `host:port:user:pass`, `http://user:pass@host:port`, `socks5://…`), rotated per request with failing proxies benched for a minute, plus a built-in proxy tester.
- **Activity**: every alert with its image, price, sizes and links, filterable, even without Discord set up.
- **Auto-buy once**: a Shopify task can send [one quick task to Valor](#auto-buy-once-valor) the first time a chosen size comes in stock, then never again until you allow it. Off until you set it up.
- **Logs**: live, filterable console for every task.
- **Phone access**: control everything from your phone's browser (tasks, alerts, logs, settings) over your home Wi-Fi, or from anywhere with Tailscale, while the monitors keep running on the PC. Off until you turn it on; only phones you pair with a one-time QR code get in.
- **Survives restarts**: tasks, settings and what each monitor has already seen are saved, so a restart never re-pings old products, and running tasks resume. Alerts still on their way to Discord when you quit are sent on the next start.
- **Fewer blocks**: uses [`curl_cffi`](https://github.com/lexiforest/curl_cffi) to look like real Chrome to the store, which avoids most of the 429s plain Python gets. Without it, the app still runs.

## Getting started (Windows)

**The easy way:** download **`MonitorApp.exe`** from the
[latest release](https://github.com/rossalv/MonitorApp/releases/latest), put it in a folder
of its own (for example `Documents\MonitorApp`) and double-click it. Nothing to install:
Python and everything else are inside it. Your settings and tasks go in a `data` folder
next to it, and **Update and restart** replaces the .exe for you. Then follow steps 4 and 5
below. The first time, Windows may say *Windows protected your PC* because the .exe isn't
signed: click **More info**, then **Run anyway**.

Already using `run.bat`? Put `MonitorApp.exe` in your MonitorApp folder (next to `data`)
and start that instead, after quitting the old one: it uses the same `data` folder.

**Or run it with Python:**

1. Install **Python 3.10+** from [python.org](https://www.python.org/downloads/) and tick
   *Add python.exe to PATH*.
2. Download the latest release from the [Releases page](https://github.com/rossalv/MonitorApp/releases/latest)
   (*Source code (zip)*) and unzip it, or `git clone` this repo.
3. Double-click **`run.bat`**. The first run sets everything up (about a minute), then
   MonitorApp opens in its own window.
4. Create a webhook in Discord (Edit Channel → Integrations → Webhooks → New Webhook →
   *Copy Webhook URL*), paste it into the **Connect Discord** card and press **Test & save**.
   MonitorApp sends a test message to the channel and saves the webhook once Discord takes it.
   You can change it later in Settings.
5. Click **New task**, choose a store, fill in the URL and press **Add task**. It starts right away.

MonitorApp runs in the background, without a console window: `run.bat` shows one only while
it sets things up or when something goes wrong, and it closes by itself. Closing the
MonitorApp window does not stop the monitors. To stop them, use **Settings → Quit MonitorApp**
(what they have seen is saved first, and alerts still waiting for Discord are sent on the
next start). One copy of MonitorApp runs per `data/` folder: running `run.bat` again while it
runs just opens its window again. You can also browse to <http://127.0.0.1:8686>.

What the console used to show is in `data\logs\console.log`, and the full log is in
`data\logs\monitorapp.log` (and on the Logs page). If MonitorApp can't start, a message box
says so. Want the console back? In a Command Prompt in this folder, run
`set MONITORAPP_CONSOLE=1` and then `run.bat`.

**macOS / Linux:** `./run.sh` does the same.
**Manual:** `py -m pip install -r requirements.txt` then `py main.py`.

Command-line options: `--port 8686`, `--data-dir PATH`, `--no-window` (server only),
`--pair` and `--install-update [VERSION]` (for the copy already running, see *Linux and servers*),
`--browser` (use a browser window even when pywebview is installed), `-v` (verbose).

## Use it from your phone

<img src="docs/screenshots/phone-tasks.png" alt="MonitorApp's Tasks page on an iPhone" width="260" align="right">

Add, edit, start, stop, duplicate and delete tasks, and see alerts, logs and settings from
your phone. The monitors keep running on the PC, so leave the PC on with MonitorApp open.

1. On the PC, open **Settings → Phone access** and turn on **Allow phones to connect**.
2. When Windows asks, allow Python on **Private networks**. Also make sure your Wi-Fi is set
   to Private: Windows Settings → Network & internet → Wi-Fi → your network → **Private network**.
   (Missed the question? Windows Security → Firewall & network protection → Allow an app
   through firewall → tick **Private** for Python.)
3. Click **Pair a phone** and scan the QR code with the phone's camera (the phone must be on
   the same Wi-Fi), then tap **Pair**. You can also open the address shown on the PC and type
   the 8-character code. A code works once, for 10 minutes.
4. Add it to your Home Screen to open it like an app: on iPhone (Safari) **Share → Add to
   Home Screen**, on Android (Chrome) **⋮ → Add to Home screen**.

**Away from home:** install [Tailscale](https://tailscale.com/download) on the PC and on the
phone and sign in to both with the same account. Then pair the phone with the **Tailscale**
address (choose it above the QR code). It works wherever the phone is, as long as Tailscale
is on.

**On a server without a screen** (for example an Ubuntu box in your tailnet): run MonitorApp
with `--no-window`, and pair from a terminal on it with `python3 main.py --pair` (in the
MonitorApp folder). It turns phone access on if needed and prints the code, its link and,
if `qrencode` is installed, a QR code. Turn on **Tailscale only** in **Settings → Phone
access** (or see the Linux section below) so only your tailnet can reach the phone port.

**Stay safe**

- Only use it on your home Wi-Fi or with Tailscale, never on public Wi-Fi (cafés, hotels,
  airports). On plain Wi-Fi the connection between the phone and the PC isn't encrypted;
  Tailscale encrypts it.
- Only paired phones can see or change anything. Remove phones you no longer use in
  **Settings → Phone access → Paired phones** (a phone can also sign itself out in its own
  Settings).
- Turning phone access on or off, pairing, changing the Valor address and quitting can only be
  done on the PC. A paired phone can choose what a task auto-buys and allow another buy, so only
  pair phones you would trust with that.
- **Tailscale only** makes MonitorApp refuse every connection that doesn't come over
  Tailscale, even from your own Wi-Fi.

## Linux and servers

MonitorApp runs on Linux (and macOS) from the Python files: install Python 3.10+ with venv
(`sudo apt install python3 python3-venv unzip` on Ubuntu), download *Source code (zip)* from the
[latest release](https://github.com/rossalv/MonitorApp/releases/latest), unzip it and run
`sh run.sh`. Use the release zip rather than `git clone` if you want **Update and restart** to
work: a git clone updates with `git pull` instead. The Windows extras (MonitorApp.exe, the
hidden console window, the title bar colour) don't apply.

**On a server with no screen:**

1. Start it once by hand to set it up: `sh run.sh --no-window`. When it says it is running,
   press Ctrl+C.
2. Run it as a service, so it starts at boot and comes back after a crash or an update.
   [`packaging/monitorapp.service`](packaging/monitorapp.service) is a ready systemd user
   service; it expects MonitorApp in `~/MonitorApp`:
   ```
   mkdir -p ~/.config/systemd/user
   cp packaging/monitorapp.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now monitorapp
   sudo loginctl enable-linger $USER   # keep it running with nobody logged in
   ```
   Live output: `journalctl --user -u monitorapp -f`. Stop: `systemctl --user stop monitorapp`.
3. If the server has a public address, turn on **Tailscale only** first. Phones can't change
   it, so do it on the server:
   ```
   curl -s -X PUT http://127.0.0.1:8686/api/settings -H 'X-MonitorApp: 1' \
     -H 'Origin: http://127.0.0.1:8686' -H 'Content-Type: application/json' \
     -d '{"remote_tailscale_only": true}'
   ```
   (Or open the full dashboard from another computer through an SSH tunnel:
   `ssh -L 8686:127.0.0.1:8686 you@server`, then http://127.0.0.1:8686 there.)
4. Pair your phone: `python3 main.py --pair`, then open the link it prints on the phone.
5. Updates: the phone shows when one is out; install it on the server with
   `python3 main.py --install-update`. MonitorApp restarts itself and the service carries on.

**Use https on an iPhone.** iPhone browsers reload a plain `http://` page whenever a link
on it is tapped, so on `http://<server>:8676` every tab shows "Starting MonitorApp…" first.
Serve it over https through Tailscale instead (once; it stays on after a reboot):

1. Allow https on your tailnet: run `sudo tailscale serve --bg http://127.0.0.1:8676`. The
   first time, it prints a link: open it, keep **HTTPS certificates** ticked, untick **Funnel**
   (that would open it to the whole internet) and confirm. Then run the command again.
2. `tailscale serve status` shows the address, like `https://server.your-tailnet.ts.net`.
   `python3 main.py --pair` now prints that link first. Pair the phone there (a phone
   paired on the old `http://` address pairs once more: it's a different site to the browser).

Phone access must stay on (port 8676): Tailscale passes the phones' requests on to it, and
**Tailscale only** still checks that they come from your tailnet.

## Auto-buy once (Valor)

A Shopify task can buy one item for you, once, if you use the checkout bot Valor. The first time
the size you chose comes in stock, MonitorApp sends Valor one quick task for it. Then the item is
locked: restocks still alert, but nothing more is bought until you allow it.

**This can spend real money.** One quick task can start several checkouts, so set Valor to
**1 profile and 1 checkout task** and use a **low-limit card**.

1. On the computer running MonitorApp, open **Settings → Auto-buy** and paste your Valor quick
   task link in **Valor address** (only `http://<computer>:<port>` is kept). Empty means off.
2. In a Shopify task, turn on **Auto-buy once** and fill in **Item to buy**: a product link with
   `?variant=` in it, a cart link ending in `:1`, or the variant id. A plain product link works if
   the product has only one size.
3. Keep Valor open, with the store in its list.

Good to know:

- It buys on the task's own New product, New size and Restock alerts, so leave **Restocks** on.
  An item that is already in stock when the task starts isn't bought: it must sell out and come
  back first.
- It tries once and never again by itself, even if Valor was closed or didn't answer. Activity
  and Discord tell you how it went. **Quick task sent to Valor** doesn't mean it's bought:
  MonitorApp can't see the checkout.
- **Settings → Auto-buy** lists the locked items. Check Valor, then press **Allow another buy**
  to allow one more, at the next restock.
- Each copy of MonitorApp keeps its own list. If you run two copies, use auto-buy in only one.
- On a server without a screen, set the address like this:
  ```
  curl -s -X PUT http://127.0.0.1:8686/api/settings -H 'X-MonitorApp: 1' \
    -H 'Origin: http://127.0.0.1:8686' -H 'Content-Type: application/json' \
    -d '{"valor_url": "http://192.168.1.50:PORT"}'
  ```

## Tips

- **Only care about new drops?** Tick **New products only (faster)** on a Shopify task. Each
  check then reads only the newest 250 products (one request) instead of every page of the
  store, so it's quicker and gets rate limited less, but it won't alert on restocks, new
  sizes, price changes or sell-outs. A product that turns up among the newest 250 for the
  first time is alerted, even an older one that moved up because a newer product was removed.
- **Drop at the top of the store?** Tick **First page only (faster)** instead. It reads the
  same newest 250 products (one request per check) but alerts on restocks and new sizes of
  those products too, not just new products (and on price changes and sell-outs if you
  switch those on). Restocks further down the store, outside the newest 250, are not seen
  in this mode. A product that slides off the first page and comes back later is compared
  with how it was when last seen: it isn't alerted as new, and only as a restock if it
  really came back in stock.
- **Check interval**: without proxies, keep Shopify tasks at 30-60 s per store; Shopify
  rate-limits by IP. With a proxy list you can go much faster, because each request uses
  the next proxy.
- **Getting 429 / 430 errors?** Make sure Settings → Monitoring shows `curl_cffi` as
  installed. If it doesn't, close MonitorApp and start `run.bat` again: it retries the install.
  If that still fails, Settings shows the command to run in this folder for the Python that
  MonitorApp uses (with `run.bat`: `.venv\Scripts\python -m pip install curl_cffi`).
- **Keywords** (Shopify, Rockstar): `+dunk, +low, -kids` means the title must contain "dunk" and "low"
  but not "kids" (`+dunk +low -kids` works too). `jordan|dunk` means either, `jordan+retro` means
  both. Wanted words also match inside longer words (`boost` finds "Ultraboost"); `-` words only
  match the start of a word. Leave it empty to watch everything.
- **First check is silent**: a new task records what's already in the store and only alerts
  on changes after that. Editing what a task watches starts it over the same way.
- **Alerts not reaching Discord?** The Tasks page shows a red banner with Discord's reason, and
  the alerts it missed are marked "Not sent to Discord" in Activity. Fix the webhook in
  Settings and press **Send test**.

## Updating

From version 1.1.0 on, MonitorApp updates itself in one click. It checks GitHub for a new
release when it starts and once a day (turn this off, or check right away, in Settings →
Updates). When one is out, **Update available** shows up next to the version: read what's
new and press **Update and restart**. Your tasks stop for a few seconds and start again on
the new version; settings, tasks, webhook and paired phones are kept. The files it
replaced are kept in `data/updates/` and, if the new version doesn't start, MonitorApp
goes back to the old one by itself.

- **Running from a git clone?** Use `git pull` instead (Settings → Updates says so too).
- **Coming from 1.0.0?** 1.0.0 has no update button, so this one move is by hand:
  download the latest release, unzip it into a new folder, copy the `data` folder from
  your old MonitorApp folder into it (that keeps your tasks, settings and webhook), and
  start it with `run.bat` (`run.sh` on macOS / Linux). Updates after that are one click.

## Your data

Everything lives in the `data/` folder next to `main.py` (or `MonitorApp.exe`): `settings.json` (includes your
webhook), `tasks.json`, `proxies.json`, `alerts.json`, `state/` (what each task has
seen), `autobuy.json` (what auto-buy already tried: deleting it unlocks every item), `devices.json` (paired phones; it never holds anything a phone could sign in with),
`logs/monitorapp.log`, `logs/console.log` (Windows: what the console would show) and `updates/` (the files the last update replaced). To make a task
forget what it has seen and record the store again from scratch (without alerts), open it
and press **Reset what this task has seen**.
The PC's own dashboard only listens on `127.0.0.1`. Other devices on your network can't reach
MonitorApp unless you turn on **Phone access**: then it also listens on your network on a
second port (8676), and only phones you paired can use it.

## Development

```
py -m pip install -r requirements-dev.txt
py -m pytest -q
```

Tests run against local fake stores and a fake Discord webhook. See
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how the pieces fit together, the
HTTP API, and how to add a store type.

**Releasing:** set the new `__version__` in `monitorapp/__init__.py`, write the notes in
`docs/releases/<version>.md` and push both to `main`. The
[Release workflow](.github/workflows/release.yml) runs the tests, checks the release zip
like the updater will and publishes `v<version>`, which every copy of MonitorApp then
offers as an update.
