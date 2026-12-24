# Foyer Guests — API contract

The contract between the `hearth_guests` Home Assistant integration, the Foyer Android app
(owner screens and guest mode) and the built-in web guest panel. All three are built against
this file. If the contract changes, change this file first, then bump `API_VERSION` in the
integration's `const.py` and in the app's `data/guests/GuestModels.kt`.

`API_VERSION = 1`

## Concepts

- **Pass**: one guest. It has a name, an optional expiry (`null` means permanent), an owner
  on/off switch (`active`) and a **scope**. A pass carries a random **token**
  (`secrets.token_urlsafe(32)`). Anyone holding the token can use exactly what the scope
  allows, nothing else.
- **No HA account for guests.** The integration is a scoped gatekeeper. Guests never get a
  Home Assistant token. Every guest request is checked against the pass's scope and turned
  into a whitelisted service call by the integration.
- **Expiry**: when `expires_at` passes, the pass stops working immediately. Every request
  re-checks it, and a timer also closes open event streams and fires the
  `hearth_guests_pass_expired` bus event. Expired passes stay listed so the owner can renew
  them. They are purged 30 days after expiry.
- **LAN only** (default, option `lan_only`): guest endpoints, the landing page and the APK
  download refuse requests that do not come from a private, link-local or loopback address, or
  that were not made to an address of the home's (the `Host` header; see "Guest API"). They also
  refuse requests that come through Nabu Casa cloud. Owner endpoints are normal
  authenticated HA endpoints and work wherever HA works.
- **Away from home** (per pass, `remote: true`, feature `remote_passes`): that pass also works
  off the LAN, typically through Nabu Casa or another external URL. While no usable remote pass
  exists, off-LAN requests are refused before any token is checked, and the landing page is
  only served off the LAN while one does. The APK download stays LAN only.

## Scope

```json
{
  "capabilities": ["lights", "climate", "locks"],
  "all_areas": false,
  "areas": ["living_room", "guest_room"],
  "devices": ["<device_id>"],
  "entities": ["light.porch"],
  "exclude": ["light.office_lamp"]
}
```

Resolution:

1. The candidate set is:
   - every entity in `entities`;
   - every entity of each device in `devices`;
   - every entity whose area is in `areas`, or every area when `all_areas` is true. An entity's
     area is its own area, or its device's area if it has none.
2. Area and device expansion skips disabled entities, hidden entities, entities with an
   `entity_category` (config or diagnostic) and entities in unsupported domains.
3. Every entity, including ones listed explicitly, must be in a domain enabled by a capability.
4. Remove `exclude`.
5. Covers that let someone in (device class `garage`, `gate` or `door`) need the `locks`
   capability as well as `covers`. Without `locks` they are left out, including when listed in
   `entities` or reached through a device. The device class is the entity registry's (the
   user's override, else the integration's), else the state's `device_class` attribute. A cover
   without one counts when its name says garage or gate and nothing about windows, shades, blinds,
   curtains, awnings, shutters or screens (since 0.6.0; many garage openers don't set a class).
   Feature `access_covers_need_locks`.
6. Scenes and groups act on their members (the state's `entity_id` attribute), and Home
   Assistant forwards a call through groups inside groups. So every entity reached that way, at
   any depth, must pass the same checks as the pass itself: it exists, it is not in `exclude`,
   its domain is enabled by a capability (so a scene that unlocks a door needs `locks`, and one
   that touches an alarm panel never resolves), and a garage door, gate or door cover needs
   `locks` (rule 5). A scene or group reached by area or device expansion also needs each of
   them inside the granted areas or devices (hidden members count; `all_areas` reaches any).
   One listed in `entities` may reach members anywhere. A scene that doesn't list its members
   (many vendor scenes) can't be checked, so expansion, `all_areas` included, leaves it out;
   list it in `entities` to grant it. A group made in Home Assistant that is unavailable lists no
   members either, so it is left out until it is back. Checked at resolve time and again for each
   action.
   Features `scope_member_check` and `scope_nested_members`.

| capability | domains | actions |
|---|---|---|
| `lights` | `light` | `turn_on`, `turn_off`, `toggle`, `set_brightness` (value 0–100 %) |
| `switches` | `switch`, `input_boolean` | `turn_on`, `turn_off`, `toggle` |
| `fans` | `fan` | `turn_on`, `turn_off`, `toggle`, `set_percentage` (0–100) |
| `climate` | `climate` | `set_temperature` (number, clamped to the entity's min_temp…max_temp), `set_hvac_mode` (must be one of the entity's `hvac_modes`), `turn_on`, `turn_off` |
| `locks` | `lock` | `lock`, `unlock` |
| `covers` | `cover` | `open`, `close`, `stop`, `set_position` (0–100). Blinds, shades, awnings, windows and the like; garage doors, gates and doors also need `locks` (rule 5) |
| `media` | `media_player` | `turn_on`, `turn_off`, `play_pause`, `next`, `previous`, `set_volume` (0–100), `mute` (bool) |
| `scenes` | `scene` | `activate` |

Home Assistant refuses a move a cover doesn't declare, so `open`, `close` and `stop` go to one it
does: a cover that only turns its slats (tilt features, and none for opening, closing or a position)
turns them with the tilt services, and one that only takes a position or an angle is sent to its end.
A cover that both travels and tilts travels; guests can't turn its slats.

There is never any capability for alarm panels, cameras, scripts, automations, buttons,
sensors' raw data, or anything else.

### Presets (served by the integration so the app and web panel agree)

| id | name | capabilities | all_areas |
|---|---|---|---|
| `essentials` | Guest essentials | lights, climate, fans, media, covers, scenes | true |
| `door_and_lights` | Door & lights | lights, locks | true |
| `house_sitter` | House sitter | lights, switches, fans, climate, locks, covers, media, scenes | true |
| `lights_only` | Just the lights | lights | true |

A preset is a starting point. The app copies its capabilities into the scope, and the owner
then narrows the areas and devices. `essentials` grants `covers` without `locks`, so it reaches
blinds and shades but never garage doors or gates (rule 5).

## Pass object (owner view)

```json
{
  "id": "a1b2c3d4",
  "name": "Sam",
  "created_at": "2026-10-04T20:00:00+00:00",
  "expires_at": "2026-10-06T18:00:00+00:00",
  "active": true,
  "status": "active",
  "last_seen": "2026-10-04T21:13:00+00:00",
  "scope": { },
  "entity_count": 12,
  "token": "<secret>",
  "link": "http://homeassistant.local:8123/hearth-guest#t=<secret>",
  "remote": false,
  "remote_link": null
}
```

- `remote_link` is set only for remote passes when HA has an external URL (Nabu Casa first):
  `https://<external>/hearth-guest#t=<secret>`. It works at home too, so clients show it
  instead of `link` for remote passes.

- `expires_at` is `null` when the pass is permanent.
- `status` is `"active"`, `"paused"` (`active` is false) or `"expired"`.
- `last_seen` is `null` until the guest first uses the pass.

The token is stored server-side, the way HA stores its own refresh tokens, so the owner can
show the QR again. `link` uses the base URL passed to the command, else HA's internal URL.

## Owner API: Home Assistant WebSocket (admin only)

All commands need an admin user (`websocket_api.require_admin`).

| type | payload | result |
|---|---|---|
| `hearth_guests/info` | none | `{api_version, version, lan_only, guest_base_url, remote_base_url, features: ["remote_passes", "access_covers_need_locks", "scope_member_check", "scope_nested_members", "web_app"], apk: {version_name, version_code, size, sha256, uploaded_at} \| null, presets: [{id, name, description, capabilities, all_areas}], active_count}` |
| `hearth_guests/passes/list` | `{base_url?}` | `{passes: [Pass]}`, newest first |
| `hearth_guests/passes/create` | `{name, scope, expires_at? (ISO or null), duration_minutes?, remote? (default false), base_url?}` | `{pass}` |
| `hearth_guests/passes/update` | `{pass_id, name?, scope?, expires_at? (ISO or null = permanent), active?, remote?, base_url?}` | `{pass}`. Turning `remote` off closes the pass's open streams; they reconnect and the LAN check applies. |
| `hearth_guests/passes/extend` | `{pass_id, minutes (may be negative), base_url?}` | `{pass}` |
| `hearth_guests/passes/rotate` | `{pass_id, base_url?}` | `{pass}` with a new token; the old QR stops working |
| `hearth_guests/passes/delete` | `{pass_id}` | `{}` |
| `hearth_guests/preview` | `{scope}` | `{entities: [GuestEntity]}`, showing what a guest with this scope would see |
| `hearth_guests/activity` | `{pass_id?, limit?}` | `{activity: [{at, pass_id, pass_name, entity_id, action, value}]}`, newest first, max 200 kept |

Notes on these commands:

- **`create`**: give at most one of `expires_at` or `duration_minutes`. If neither is given,
  the pass is permanent. `expires_at` must be in the future and at most ten years away (so must
  the end that `duration_minutes`, `update` or `extend` gives); a time without an offset is UTC.
  Names are 1–64 characters. Invalid input fails with error code `invalid_format`; an unknown
  `pass_id` with `not_found`.
- **`base_url`**: the address to make links with, `http(s)://host[:port]`. Send one only when it
  is the owner's own choice or the home's address on its Wi-Fi: the integration remembers its host
  as an address of the home that guests may open (the newest eight that aren't local anyway; see
  "Guest API"). To check an address, send it with `passes/list` and then open
  `<base_url>/api/hearth_guests/app.json` from a phone on the Wi-Fi: anything but 403 `lan_only`
  from the integration means that guests get in.
- **`extend`**: adds the minutes to `max(now, expires_at)`. If the result is in the past, the
  pass expires now. A permanent pass stays permanent.

## Guest API: HTTP on Home Assistant's own port

Send the guest token in an `X-Hearth-Guest: <token>` header. Do not use `Authorization`, so
HA's own auth never sees it. Without a valid token, the endpoint returns 401
`{"error": "invalid_pass"}`. For an expired or paused pass, it returns 403
`{"error": "expired" | "paused", "name": "…"}`. A request from off the LAN gets 403
`{"error": "lan_only"}`. After ten bad tokens from one IP in ten minutes, more bad tokens from that
IP get 429 `{"error": "rate_limited"}` for fifteen minutes; a valid token from the same IP keeps
working, because many guests can share one address. If the integration is not loaded, guest
endpoints return 503 `{"error": "not_loaded"}`.

"On the LAN" means a private (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`), link-local
(`169.254/16`, `fe80::/10`) or loopback (`127/8`, `::1`) address, or a public IPv6 address inside a
/64 (or longer) prefix of one of Home Assistant's own enabled network adapters. The IPv6 rule
applies to direct connections only: a request with a forwarding header (`Forwarded`,
`X-Forwarded-For`, `X-Real-IP`, `Via`) is judged by the first rule alone. Requests that arrive
through Home Assistant Cloud are never on the LAN.

The address the request was made to must be the home's too, because a tunnel (`ssh -R`, frp, a
container's port proxy) connects from a local address whoever is at the other end. The `Host`
header has to name one of these:

- an address from the "On the LAN" paragraph;
- a name without dots, or one under `.local`, `.lan`, `.home`, `.home.arpa`, `.internal`,
  `.localdomain`, `.intranet`, `.private`, `.corp`, `.fritz.box`, `.attlocal.net` or `.speedport.ip`;
- the host of Home Assistant's internal URL;
- the host of a `base_url` an admin sent (see "Owner API"), such as the home's own domain. A tunnel
  can have that name too, so this one doesn't count for a connection from Home Assistant's own
  machine or its add-ons.

A `Host` header can be forged, so this stops a link that got out from being opened through a
tunnel, not someone who has the link and knows the setup.

| method & path | auth | description |
|---|---|---|
| `GET /hearth-guest` | none | The web guest panel (HTML). It reads the token from the URL fragment `#t=…` (never sent to the server), stores it in localStorage, and strips the fragment from the address bar. |
| `GET /api/hearth_guests/guest/session` | token | `{api_version, version, pass: {name, expires_at, permanent}, server_time, home_name, areas: [{area_id, name}], entities: [GuestEntity]}`. `version` is the integration's (absent before 0.6.0): the names of a home that sends it are shown as they come. |
| `GET /api/hearth_guests/guest/events` | token | Server-sent events (`text/event-stream`), described below |
| `POST /api/hearth_guests/guest/action` | token | Body `{entity_id, action, value?}`. Returns `{ok: true}`. Returns 403 `{error: "not_allowed"}` when the action is outside the scope, and 400 `{error: "bad_value"}` for an invalid value or a malformed body (413 when the body is over 4 KiB, 408 when it hasn't arrived within 10 s). The pass is checked once the whole body is in. Returns 502 `{error: "failed"}` when Home Assistant rejects or fails the service call; a call still running after 10 s counts as done. Every action that ran is recorded and fires `hearth_guests_action`, also when the guest disconnected before the answer. Returns 429 `{error: "too_fast"}`, without running the action, past 30 actions at once or 3 a second for one pass; it clears within seconds, unlike `rate_limited`. |
| `GET /api/hearth_guests/app.json` | none (LAN) | `{version_name, version_code, size, sha256}`, or 404 when no APK has been shared |
| `GET /api/hearth_guests/app.apk` | none (LAN) | The Foyer APK the owner shared (`application/vnd.android.package-archive`, `Content-Disposition: attachment; filename="hearth.apk"`) |
| `POST /api/hearth_guests/owner/apk` | HA bearer, admin | Chunked upload. Query `offset`, `total`, `version_code`, `version_name`; the body is raw bytes, at most 4 MiB per chunk. Returns `{received}`, and on the final chunk `{received, done: true, sha256}`. The final file must start with `PK` and be at most 200 MiB. Errors: 409 `{error: "bad_offset", received}` (resume from `received`), 400 `{error: "not_apk" \| "too_large" \| "bad_request"}`, 413 `{error: "chunk_too_large"}`, 403 `{error: "admin_required"}`. `offset=0` starts over. |

### Events stream

The stream sends these events:

- `event: state`, `data: GuestEntity` for every in-scope entity right after connecting (so
  nothing is missed between `/session` and the stream), then whenever one changes.
- `event: session`, `data: {pass: {name, expires_at, permanent}}` when the owner renames or
  extends the pass, and when the pass's entities or rooms changed: the owner edited its scope, a
  device moved to another area, was added, removed or hidden, an area was renamed, or a group got
  other members. The client should simply re-fetch `/session`. A `state` for every entity follows
  each time the scope is resolved again.
- `event: ended`, `data: {reason: "expired" | "paused" | "deleted"}`, after which the stream
  closes.
- `: ping` comment lines every 25 s. A client that has received nothing for about 60 s should
  treat the stream as dead, re-fetch `/session` and reconnect.

Rotating the token closes the stream without an `ended` event; reconnecting with the old token
gets 401. The stream also closes without `ended` when the owner changes the integration's
options (reconnect: the current rules decide), when the client hasn't read anything for 10 s while
there is something to send, and when the pass has more than 64 streams open (its oldest one closes).

### GuestEntity

```json
{
  "entity_id": "climate.living_room",
  "name": "Living room AC",
  "domain": "climate",
  "area_id": "living_room",
  "state": "cool",
  "attributes": { "current_temperature": 77, "temperature": 74, "min_temp": 60, "max_temp": 86,
                  "target_temp_step": 1, "hvac_modes": ["off", "cool", "fan_only"],
                  "temperature_unit": "°F" },
  "actions": ["set_temperature", "set_hvac_mode", "turn_on", "turn_off"]
}
```

`name` is what the owner's app calls the entity, ready to show. A name someone typed for it is sent
just as they typed it, without the device's name that Home Assistant puts in front since 2026.11
("Bedside Lamp", not "Hue White 1234 Bedside Lamp"). The device's name comes with it only when it
takes both to say which one it is:

- a typed name that is only a number or a letter ("2"), a place on the device ("Left"), a kind of thing
  ("Lock") or the rest of a phrase ("(Den)"): "Front Door Lock". A kind of thing stays alone when its
  device goes by what was bought ("Lamp" on "Hue White 1234"), or is a plug or a switch that the thing
  hangs on ("Fan" on "Power Strip");
- a name typed for two things in the same room of the pass, where that tells them apart: "Left
  Nightstand Lamp".

A name nobody typed is Home Assistant's, without the serial numbers and MAC addresses that
integrations put in names, and without words that repeat. A name typed for its device stays as typed
in it. When a rename changes what something is called, its `state` event carries the new `name`.

`state` is Home Assistant's. A cover that only turns its slats and whose state is `unknown` is `open`
or `closed` by how they lie, when it says. Any other cover that is `unknown` can still be moved: only
`unavailable` means it is offline.

Attributes are whitelisted:

- `brightness` (converted to 0–100 % as `brightness_pct`);
- climate: `current_temperature`, `temperature`, `target_temp_low`, `target_temp_high`,
  `min_temp`, `max_temp`, `target_temp_step`, `hvac_modes`, `hvac_action`;
- `temperature_unit` (from HA's unit system);
- `percentage`;
- `current_position`;
- media: `media_title`, `media_artist`, `volume_level` (0–100), `is_volume_muted`;
- `icon`.

`actions` lists only what the entity supports (for example no `set_brightness` for an on/off
light, no `set_position` for a cover without positioning or one that only turns its slats), based on
its supported features;
an action that is not listed is refused with `not_allowed`.

Nothing else is passed through. In particular there are no entity pictures, no tokens and
no user data.

## Foyer for the web: static files

The integration serves Foyer for the web, a prebuilt web app for Home Assistant users (not
guests). These routes need no auth and are not LAN only: the files hold no data, and the app
signs in with Home Assistant's own OAuth and uses the normal websocket API with that user's
rights. Only files listed from `www/foyer` at startup are served; anything else is 404. Each
route answers `GET` and `HEAD`.

| method & path | auth | description |
|---|---|---|
| `GET /foyer` | none | 302 to `/foyer/`, keeping the query string |
| `GET /foyer/`, `GET /foyer/index.html` | none | The app (`text/html`, `Cache-Control: no-cache`) with `Content-Security-Policy` (`FOYER_CSP` in `const.py`), `Permissions-Policy`, `Cross-Origin-Opener-Policy: same-origin`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff` |
| `GET /foyer/sw.js`, `/foyer/boot.js`, `/foyer/manifest.webmanifest`, `/foyer/licenses.txt` | none | `Cache-Control: no-cache` (`sw.js` also carries the CSP) |
| `GET /foyer/assets/<name>-<hash>.<ext>` | none | `Cache-Control: public, max-age=31536000, immutable` |
| `GET /foyer/icons/<file>` | none | `Cache-Control: public, max-age=86400` |

Precompressed `.br` and `.gz` siblings are sent when `Accept-Encoding` allows (never under their
own names). Without a build, every `/foyer/` path answers 503.

## Deep link and QR

- The QR encodes the landing URL: `http://<lan-host>:8123/hearth-guest#t=<token>`. Scanned
  with a phone camera, it opens the web panel, which works on any phone (iPhone included).
  The panel also offers "Get the Android app" (when an APK is shared) and "Open in Foyer".
- "Open in Foyer" is an Android intent link that names the app, because any app can claim the
  `hearth` scheme and would receive the token:
  `intent://guest?b=<urlencoded base url>&t=<token>#Intent;scheme=hearth;package=com.xattribution.hearth;S.browser_fallback_url=<urlencoded base url + /api/hearth_guests/app.apk>;end`.
  The app receives it as `hearth://guest?b=<urlencoded base url>&t=<token>`. Without the app, the
  browser downloads it instead; that address carries no token.
- The Foyer app's guest scanner accepts either form. From the landing URL, the base URL is
  scheme + host + port.

## Features

`hearth_guests/info` lists additive features so newer clients can tell what an older
integration supports without bumping `API_VERSION`:

| feature | meaning |
|---|---|
| `remote_passes` | passes accept `remote`; `remote_link` and `remote_base_url` are reported |
| `access_covers_need_locks` | scope rule 5: garage door, gate and door covers resolve only with `locks`. Older integrations without it let `covers` reach them |
| `scope_member_check` | scope rule 6: scenes and groups resolve only when every member is within the pass. Older integrations without it let a scene or group act on anything |
| `scope_nested_members` | scope rule 6 follows groups inside groups, refuses unknown members, and leaves scenes that don't list their members out of area, device and `all_areas` expansion. Older integrations without it check one level only |
| `web_app` | the integration serves Foyer for the web at `/foyer/` (see "Foyer for the web: static files") |

## Bus events (for automations)

| event | data |
|---|---|
| `hearth_guests_pass_created` | `{pass_id, name}` |
| `hearth_guests_pass_expired` | `{pass_id, name}` |
| `hearth_guests_action` | `{pass_id, name, entity_id, action, value}` |

Home Assistant's recorder stores bus events, `name` included, for as long as it keeps history.
To keep guest names out of the database, list the three events under `recorder:` →
`exclude:` → `event_types:`; automations still receive them.

The integration also creates the entity `sensor.hearth_guests_active`. Its state is the number
of active passes, and its `guests` attribute lists their names and expiry times. The attribute
is live only: the recorder never stores it.
