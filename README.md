# Foyer Guests

*Formerly Hearth Guests. The `hearth_guests` domain and this repository's name are unchanged, so existing installs keep working.*

A Home Assistant custom integration that gives guests temporary, scoped control of your home.
You create a **pass** (a name, an end time or none, and what the guest may use), then show its
QR code. The guest scans it with their phone camera and gets a simple control panel in the
browser (iPhone included), or opens it in the Foyer Android app's guest mode. Guests don't
need a Home Assistant login. When the time is up, access stops.

Everything runs on the Home Assistant box. There is no cloud service and nothing else to host.

The contract between the integration, the Foyer app and the web panel is in
[`API.md`](API.md).

## Security model

- **Scoped gatekeeper.** Guests never get a Home Assistant account or token. Each guest request
  is checked against the pass's scope (areas, devices, entities, capabilities) and turned into
  one whitelisted service call, with its value validated and clamped. The scope is resolved
  again on every request. Alarm panels, cameras, scripts, automations, buttons and raw sensor
  data are never reachable. Scenes and groups are followed to their last member, groups inside
  groups included, and work only when the pass covers every member. A group whose members Home
  Assistant doesn't know at the moment is left out until it does. A scene that doesn't list what it
  changes has to be picked by name. Open panels follow changes to the pass, and to the home's areas,
  devices, entities and groups, right away.
- **Honest record.** Every action that ran is recorded, even when the guest closed the page before
  the answer. An action that Home Assistant refused or failed isn't recorded, and the guest is told.
  One still running after 10 seconds counts as done.
- **Tokens.** Each pass has a random 256-bit token (`secrets.token_urlsafe(32)`). Lookups
  compare every pass with `hmac.compare_digest`, and tokens are never logged. Rotating a pass
  invalidates the old QR code at once.
- **Token in the URL fragment.** The QR link is `…/hearth-guest#t=<token>`. Browsers never send
  the fragment to the server, so the token stays out of server and proxy logs. The panel moves
  it to local storage and strips it from the address bar. API calls send it in an
  `X-Hearth-Guest` header, never in `Authorization`.
- **Rate limits.** After ten bad tokens from one IP within ten minutes, more of them from that IP
  are refused for fifteen minutes. Valid passes keep working, also from the same address. A pass
  can keep 64 live connections open (one more closes the oldest), and one whose page hasn't read for
  10 seconds is closed. After 30 quick actions a pass is limited to 3 a second, and faster ones are
  refused for a few seconds.
- **Expiry.** Every request re-checks the pass once all of it has arrived, so a request held open
  doesn't outlive a rotated, paused or deleted pass, and one that takes more than 10 seconds to
  arrive is refused. A timer also closes open live-update streams the moment a pass expires and
  fires `hearth_guests_pass_expired`. Expired passes stay listed for 30 days so you can renew them,
  then they are deleted. An end date is at most ten years away; a pass for longer has none.
- **LAN only** (default). Guest endpoints, the panel and the APK download only answer private,
  link-local and loopback addresses, and phones on your home's own public IPv6 network. That
  network is read from Home Assistant's own network adapters (their /64 prefixes) when it starts,
  so restart Home Assistant if your internet provider changes the prefix. The IPv6 rule only
  counts for direct connections, not ones that came through a proxy. Requests that arrive through
  Home Assistant Cloud (Nabu Casa remote UI) are refused even though they come from a local socket.
  The address in the link has to be your home's too: an IP address on your network, a name such as
  `homeassistant.local` or `homeassistant.fritz.box`, your internal URL, or the address you chose
  for guest links in Foyer (your own domain, say). Any other is refused, because a tunnel to Home
  Assistant looks local whoever is at the other end. The address you chose doesn't count for a
  tunnel or proxy on Home Assistant's own machine that hides who is connecting.
  You can switch LAN only off under the integration's options, but you shouldn't.
- **Away from home, per pass.** A pass marked "works away from home" (`remote`) also works
  through your external URL (Nabu Casa first), for a sitter who arrives before joining your
  Wi-Fi. Every other pass stays LAN only. While no usable remote pass exists, off-LAN requests
  are refused before any token is checked and the panel isn't served off the LAN at all.
- The panel is a single file with a strict Content-Security-Policy (`connect-src 'self'`, no
  external requests) and `Referrer-Policy: no-referrer`.
- **Foyer for the web** (`/foyer/`) is a separate, static web app for Home Assistant users, not
  guests. Its files hold no data, so they are served without login and not LAN only; the app
  signs in with Home Assistant's own OAuth (see "Foyer for the web" below).

## Install

### With HACS (recommended)

1. In HACS, open the menu (⋮) → **Custom repositories**, add
   `https://github.com/xattribution/hearth-guests` with type **Integration**.
2. Find **Foyer Guests** in HACS, download it, and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Foyer Guests**.

HACS then offers each new release as an update inside Home Assistant.

### By hand

1. Copy `custom_components/hearth_guests` into your Home Assistant config folder at
   `/config/custom_components/hearth_guests`. Use the Samba, SSH or File editor add-on, or
   `scp`:

   ```sh
   scp -r custom_components/hearth_guests root@homeassistant.local:/config/custom_components/
   ```

2. Restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Foyer Guests**.

You need Home Assistant 2025.3 or newer (tested against 2026.2).

## Using it

### From Foyer

In the Foyer app open **Settings → Home → Guests**, in Foyer for the web **Settings → Guests**. Pick a preset (*Guest essentials*,
*Door & lights*, *House sitter*, *Just the lights*), narrow it to the rooms and devices you
want, set an end time, and show the QR code. *Blinds & shades* covers blinds, shades and
awnings; garage doors and gates only come with a pass that can also use *Locks*. From the same screen you can pause, extend
or delete a pass and see what guests did; the Foyer app can also give it a new code. Only Home Assistant admins can manage passes.

### The web panel

Scanning the QR code opens `http://<ha-lan-address>:8123/hearth-guest`. It shows "Hi <name>",
the time left, and tiles grouped by room:

- lights, switches and fans toggle with a tap; lights and fans get a level slider;
- locks need a second tap to unlock;
- thermostats have −/+ and mode chips;
- blinds have open, stop and close; media players have play/pause, skip and volume;
- scenes have a Run button.

It updates live and falls back to polling if streaming isn't possible. Opening a new guest link in
the same tab switches to that pass. When the pass ends it says so: "Your access has ended — ask your
host for a new code."

The QR link uses the address chosen in Foyer under **Settings → Guests → Link address**, or else
Home Assistant's internal URL. Foyer tries an address when you save it and says so if guests can't
use it. If you chose none and the link points somewhere the guest's phone can't reach, choose one,
or set the local network URL under **Settings → System → Network** in Home Assistant.

### Sharing the Android app

Foyer can upload its own APK to the integration from its guest settings (an admin-only,
chunked upload; see `API.md`). Android guests then see **Get the Android app** and **Open in Foyer** buttons in the web panel;
**Open in Foyer** hands the pass to the Foyer app and no other. The APK is stored under `/config/.storage/hearth_guests/` and served only on the LAN.

### Foyer for the web (`/foyer/`)

The integration also serves **Foyer for the web**, an iPhone and iPad web app for you (the
owner, or anyone with a Home Assistant account), not for guests. Open
`https://<your Home Assistant>/foyer/` in Safari, tap **Share → Add to Home Screen**, then sign
in with your Home Assistant account. Use the address you use away from home (Home Assistant
Cloud or your own HTTPS URL) so the icon works everywhere; HTTPS is needed for the offline app
shell, the update prompt and talking to Ask.

- The files are a static app shell with no data, so `/foyer/` needs no login and is **not** LAN
  only, like Home Assistant's own frontend files. The app then signs in with Home Assistant's own
  OAuth and can do exactly what your Home Assistant user can: admins can manage guest passes
  there, and a guest's pass opens nothing in it.
- It is sent with a strict Content-Security-Policy (no requests to other sites; a live WebRTC camera
  uses the STUN or TURN servers set in Home Assistant),
  `Referrer-Policy: no-referrer` and `X-Content-Type-Options: nosniff`. Only the files of the
  build are served; other paths get 404.
- The app ships prebuilt in `custom_components/hearth_guests/www/foyer/`, so HACS updates bring
  it along. If that folder is missing, `/foyer/` answers 503 and everything else works as
  before.

## Automations

Bus events:

| event | data |
|---|---|
| `hearth_guests_pass_created` | `pass_id`, `name` |
| `hearth_guests_pass_expired` | `pass_id`, `name` |
| `hearth_guests_action` | `pass_id`, `name`, `entity_id`, `action`, `value` |

```yaml
automation:
  - alias: "Lock up when a guest pass expires"
    triggers:
      - trigger: event
        event_type: hearth_guests_pass_expired
    actions:
      - action: lock.lock
        target:
          entity_id: lock.front_door
      - action: notify.mobile_app_my_phone
        data:
          message: "{{ trigger.event.data.name }}'s guest pass has ended."

  - alias: "Tell me when a guest unlocks the door"
    triggers:
      - trigger: event
        event_type: hearth_guests_action
        event_data:
          action: unlock
    actions:
      - action: notify.mobile_app_my_phone
        data:
          message: "{{ trigger.event.data.name }} unlocked {{ trigger.event.data.entity_id }}"
```

### Sensor

`sensor.hearth_guests_active` is the number of active passes (not paused, not expired). Its
`guests` attribute lists `{name, expires_at}` for each one, so you can do things like
`{{ state_attr('sensor.hearth_guests_active', 'guests') | map(attribute='name') | join(', ') }}`.

### Guest names in the history

The `guests` attribute is never written to Home Assistant's database; only the count is. The bus
events above are recorded, guest names included. To keep them out too, exclude them; automations
still receive them:

```yaml
recorder:
  exclude:
    event_types:
      - hearth_guests_pass_created
      - hearth_guests_pass_expired
      - hearth_guests_action
```

## Limitations

- **LAN only by default.** Guests have to be on your home network unless you mark a pass as
  working away from home, which needs an external URL (Nabu Casa or your own) and should go
  with an end date. The APK download is always LAN only.
- The panel uses plain HTTP if your Home Assistant does. Anyone on your Wi-Fi who can sniff
  traffic could see a token, so treat your guest network the way you'd treat a spare key.
- Guests act through Home Assistant without a user, so the logbook shows their actions with no
  user. Use the activity list in Foyer or the `hearth_guests_action` event to see who did what.

## Development

```
custom_components/hearth_guests/
  passes.py, scope.py, ratelimit.py, netcheck.py, streams.py, apk.py   pure Python core, no HA imports
  hub.py        runtime: storage, expiry timer, activity
  views.py      guest HTTP API, landing page, APK sharing
  webapp.py, webapp_files.py   Foyer for the web at /foyer/ (file table is pure)
  websocket.py  owner API (admin websocket commands)
  sensor.py, config_flow.py, const.py
  www/guest.html  the web panel (one file, no dependencies)
  www/foyer/      Foyer for the web, prebuilt (built from the monorepo's foyer-web/; don't edit)
tests/          pure tests (plain pytest, Python 3.11+)
tests/ha/       tests against a real Home Assistant (pytest-homeassistant-custom-component)
```

```sh
pip install pytest && pytest                         # pure tests; tests/ha is skipped
pip install pytest-homeassistant-custom-component && pytest   # everything (Python 3.13+)
```

CI runs both, plus hassfest and HACS validation (`.github/workflows/`).

This repository is published automatically from the `hearth-guests/` folder of the private
Foyer monorepo, where the Android app is developed against the same [`API.md`](API.md).
Issues and pull requests are welcome here; changes are carried back by hand. Releases are
cut automatically when `manifest.json`'s version changes; [`CHANGELOG.md`](CHANGELOG.md) says what's new in each.
