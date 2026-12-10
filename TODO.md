# MonitorApp: future features

Things to add later, not right now. Add new ideas to the list as they come up.

## Planned

### [ ] Remote control from my phone

Open MonitorApp on my phone to **add, delete, start and stop tasks** (and check
status and recent alerts) while the monitors keep running on my PC.

Notes for when we build it:

- Today the dashboard only listens on `127.0.0.1` and refuses other devices on
  purpose, because anyone who can reach it can change tasks and the webhook. Remote
  access therefore needs a login first.
- Proposed shape:
  - A Settings switch, "Allow access from my phone", that makes the app listen on the
    network and requires a password or a one-time pairing code (shown as a QR code on
    the PC, scanned with the phone).
  - A login session (cookie) on top of the existing request checks.
  - A phone-sized layout: today's UI is built for screens 1024px and wider.
- Away from home: use [Tailscale](https://tailscale.com) (a free private network
  between the PC and phone, no router setup) rather than opening a port on the router.
- Alternative or extra: control it from Discord with bot commands (`/tasks`,
  `/start`, `/stop`). This works anywhere with no network setup, since alerts already
  go to Discord, but it needs a Discord bot token.

## Ideas to consider

Suggestions that came up while building the app; delete any you don't want.

- [ ] One-click Windows `.exe` build, so no Python install is needed.
- [ ] Export / import tasks and proxy lists (back up or move to another PC).
- [ ] "Send test alert" per task, to preview exactly what its Discord message looks like.
