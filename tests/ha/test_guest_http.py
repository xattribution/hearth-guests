"""Guest HTTP API: session, actions, LAN-only, bad tokens, events stream, APK sharing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
import hashlib
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from homeassistant.components.cover import CoverEntityFeature
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.util import dt as dt_util

from custom_components.hearth_guests.const import (
    ACTION_BURST,
    DOMAIN,
    EVENT_ACTION,
    MAX_ACTION_BODY,
    MAX_STREAMS_PER_PASS,
    RATE_LIMIT_FAILURES,
    VERSION,
)
from custom_components.hearth_guests.views import request_is_lan

from .conftest import WsCall, read_event

SESSION = "/api/hearth_guests/guest/session"
ACTION = "/api/hearth_guests/guest/action"
EVENTS = "/api/hearth_guests/guest/events"
VIEWS = "custom_components.hearth_guests.views"


async def _create(ws: WsCall, **kwargs: Any) -> dict[str, Any]:
    payload = {
        "type": "hearth_guests/passes/create",
        "name": "Sam",
        "scope": {"capabilities": ["lights", "climate"], "all_areas": True},
        **kwargs,
    }
    msg = await ws(payload)
    assert msg["success"], msg
    return msg["result"]["pass"]


def _minutes_ago(minutes: int) -> str:
    return (dt_util.utcnow() - timedelta(minutes=minutes)).isoformat()


def _h(token: str) -> dict[str, str]:
    return {"X-Hearth-Guest": token}


async def test_landing_page(
    hass: HomeAssistant, entry: MockConfigEntry, hass_client_no_auth: Any
) -> None:
    """GET /hearth-guest serves the panel with strict headers, LAN only."""
    client = await hass_client_no_auth()
    resp = await client.get("/hearth-guest")
    assert resp.status == 200
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert "connect-src 'self'" in resp.headers["Content-Security-Policy"]
    assert resp.content_type == "text/html"
    body = await resp.text()
    assert "hearth_guest_token" in body

    with patch(f"{VIEWS}.is_lan_address", return_value=False):
        resp = await client.get("/hearth-guest")
    assert resp.status == 403


async def test_session(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """The session lists only in-scope entities and their areas."""
    pass_ = await _create(ws, duration_minutes=60)
    client = await hass_client_no_auth()
    resp = await client.get(SESSION, headers=_h(pass_["token"]))
    assert resp.status == 200, await resp.text()
    assert resp.headers["Cache-Control"] == "no-store"
    data = await resp.json()
    assert data["api_version"] == 1
    assert data["version"] == VERSION
    assert data["home_name"] == "Test Home"
    assert data["pass"] == {
        "name": "Sam",
        "expires_at": pass_["expires_at"],
        "permanent": False,
    }
    assert {e["entity_id"] for e in data["entities"]} == {
        home["light"],
        home["office_light"],
        home["climate"],
    }
    assert data["areas"] == [
        {"area_id": home["living"], "name": "Living room"},
        {"area_id": home["office"], "name": "Office"},
    ]
    assert "server_time" in data

    listing = await ws({"type": "hearth_guests/passes/list"})
    assert listing["result"]["passes"][0]["last_seen"] is not None


async def test_actions(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
    light_calls: list[ServiceCall],
) -> None:
    """Allowed actions become service calls; everything else is refused."""
    climate_calls = async_mock_service(hass, "climate", "set_temperature")
    events = async_capture_events(hass, EVENT_ACTION)
    pass_ = await _create(ws)
    client = await hass_client_no_auth()
    headers = _h(pass_["token"])

    resp = await client.post(
        ACTION,
        json={"entity_id": home["light"], "action": "set_brightness", "value": 40},
        headers=headers,
    )
    assert resp.status == 200, await resp.text()
    assert await resp.json() == {"ok": True}
    assert light_calls[-1].data == {"entity_id": home["light"], "brightness_pct": 40}
    assert light_calls[-1].context.user_id is None

    resp = await client.post(
        ACTION,
        json={"entity_id": home["climate"], "action": "set_temperature", "value": 99},
        headers=headers,
    )
    assert resp.status == 200
    assert climate_calls[-1].data["temperature"] == 30  # clamped to max_temp

    assert [e.data for e in events] == [
        {
            "pass_id": pass_["id"],
            "name": "Sam",
            "entity_id": home["light"],
            "action": "set_brightness",
            "value": 40,
        },
        {
            "pass_id": pass_["id"],
            "name": "Sam",
            "entity_id": home["climate"],
            "action": "set_temperature",
            "value": 30.0,
        },
    ]
    activity = await ws({"type": "hearth_guests/activity", "pass_id": pass_["id"]})
    assert [a["action"] for a in activity["result"]["activity"]] == [
        "set_temperature",
        "set_brightness",
    ]
    assert activity["result"]["activity"][0]["pass_name"] == "Sam"

    async def refused(body: Any, status: int, code: str, **kwargs: Any) -> None:
        resp = await client.post(ACTION, headers=headers, **({"json": body} | kwargs))
        assert resp.status == status, (body, await resp.text())
        assert (await resp.json())["error"] == code

    # Outside the scope / not a guest capability / unknown action.
    await refused({"entity_id": home["lock"], "action": "unlock"}, 403, "not_allowed")
    await refused({"entity_id": home["alarm"], "action": "alarm_disarm"}, 403, "not_allowed")
    await refused({"entity_id": home["light"], "action": "unlock"}, 403, "not_allowed")
    await refused({"entity_id": "light.nope", "action": "turn_on"}, 403, "not_allowed")
    # Bad values.
    await refused(
        {"entity_id": home["light"], "action": "set_brightness", "value": 101},
        400,
        "bad_value",
    )
    await refused(
        {"entity_id": home["climate"], "action": "set_hvac_mode", "value": "heat"},
        400,
        "bad_value",
    )
    await refused({"entity_id": home["light"]}, 400, "bad_value")
    await refused([1, 2], 400, "bad_value")
    resp = await client.post(ACTION, data=b"{not json", headers=headers)
    assert resp.status == 400
    resp = await client.post(
        ACTION,
        data=b'{"entity_id": "' + b"x" * 5000 + b'", "action": "turn_on"}',
        headers=headers,
    )
    assert resp.status == 413

    # Scope is re-resolved at request time: excluding the light takes effect at once.
    await ws(
        {
            "type": "hearth_guests/passes/update",
            "pass_id": pass_["id"],
            "scope": {
                "capabilities": ["lights"],
                "all_areas": True,
                "exclude": [home["light"]],
            },
        }
    )
    await refused({"entity_id": home["light"], "action": "turn_on"}, 403, "not_allowed")


async def test_a_garage_door_without_a_class_stays_shut(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """A pass for blinds neither shows nor opens a garage door that only its name gives away."""
    ent_reg = er.async_get(hass)
    door = ent_reg.async_get_or_create(
        "cover", "test", "opener", suggested_object_id="opener"
    ).entity_id
    ent_reg.async_update_entity(door, area_id=home["living"])
    hass.states.async_set(door, "closed", {"friendly_name": "Garage Door"})
    calls = async_mock_service(hass, "cover", "open_cover")
    client = await hass_client_no_auth()

    async def tries(capabilities: list[str]) -> tuple[list[str], int]:
        pass_ = await _create(ws, scope={"capabilities": capabilities, "all_areas": True})
        headers = _h(pass_["token"])
        session = await (await client.get(SESSION, headers=headers)).json()
        body = {"entity_id": door, "action": "open"}
        resp = await client.post(ACTION, json=body, headers=headers)
        return [entity["entity_id"] for entity in session["entities"]], resp.status

    assert await tries(["covers"]) == ([], 403)
    assert not calls
    seen, status = await tries(["covers", "locks"])
    assert door in seen and status == 200
    assert len(calls) == 1


async def test_blinds_that_only_turn(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """Open and close turn the slats of a cover that only has those, by services it takes."""
    ent_reg = er.async_get(hass)
    blinds = ent_reg.async_get_or_create(
        "cover", "test", "slats", suggested_object_id="slats", original_device_class="blind"
    ).entity_id
    ent_reg.async_update_entity(blinds, area_id=home["living"])
    features = (
        CoverEntityFeature.OPEN_TILT
        | CoverEntityFeature.CLOSE_TILT
        | CoverEntityFeature.STOP_TILT
        | CoverEntityFeature.SET_TILT_POSITION
    )
    # Whether a blind like this is open can be something Home Assistant doesn't know.
    hass.states.async_set(
        blinds, "unknown", {"supported_features": features, "current_tilt_position": 0}
    )
    calls = {
        service: async_mock_service(hass, "cover", service)
        for service in ("open_cover", "open_cover_tilt", "close_cover_tilt", "stop_cover_tilt")
    }
    pass_ = await _create(ws, scope={"capabilities": ["covers"], "all_areas": True})
    client = await hass_client_no_auth()
    headers = _h(pass_["token"])

    session = await (await client.get(SESSION, headers=headers)).json()
    (entity,) = session["entities"]
    assert (entity["entity_id"], entity["state"]) == (blinds, "closed")
    assert entity["actions"] == ["open", "close", "stop"]

    for action in ("open", "close", "stop"):
        resp = await client.post(
            ACTION, json={"entity_id": blinds, "action": action}, headers=headers
        )
        assert resp.status == 200, await resp.text()
    assert {name: len(made) for name, made in calls.items()} == {
        "open_cover": 0,
        "open_cover_tilt": 1,
        "close_cover_tilt": 1,
        "stop_cover_tilt": 1,
    }
    assert calls["open_cover_tilt"][0].data == {"entity_id": blinds}
    resp = await client.post(
        ACTION, json={"entity_id": blinds, "action": "set_position", "value": 50}, headers=headers
    )
    assert resp.status == 403

    # A pass for something else still doesn't reach them.
    other = await _create(ws, scope={"capabilities": ["lights"], "all_areas": True})
    resp = await client.post(
        ACTION, json={"entity_id": blinds, "action": "open"}, headers=_h(other["token"])
    )
    assert resp.status == 403


async def test_names_someone_typed(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """A name typed in Home Assistant reaches guests as it is, whatever is put in front of it."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    config_entry = hass.config_entries.async_entries("test")[0]
    device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("test", "lamp")}, name="Lamp 0123456789AB"
    )
    dev_reg.async_update_device(device.id, area_id=home["living"])
    lamp = ent_reg.async_get_or_create(
        "light", "test", "lamp", suggested_object_id="lamp", device_id=device.id
    ).entity_id
    pass_ = await _create(ws)
    client = await hass_client_no_auth()

    async def name() -> str:
        session = await (await client.get(SESSION, headers=_h(pass_["token"]))).json()
        return next(e["name"] for e in session["entities"] if e["entity_id"] == lamp)

    hass.states.async_set(lamp, "on", {"friendly_name": "Lamp 0123456789AB"})
    assert await name() == "Lamp"
    dev_reg.async_update_device(device.id, name_by_user="Bora Bora")
    hass.states.async_set(lamp, "on", {"friendly_name": "Bora Bora Lamp 0123456789AB"})
    assert await name() == "Bora Bora Lamp"
    ent_reg.async_update_entity(lamp, name="No No Lamp")
    for friendly_name in ("No No Lamp", "Bora Bora No No Lamp"):  # Until 2026.10, and since.
        hass.states.async_set(lamp, "on", {"friendly_name": friendly_name})
        assert await name() == "No No Lamp"
    # Another in the room by the same name: now it takes the device's to tell them apart.
    other = ent_reg.async_get_or_create("light", "test", "other", suggested_object_id="other")
    ent_reg.async_update_entity(other.entity_id, name="No No Lamp", area_id=home["living"])
    hass.states.async_set(other.entity_id, "on", {"friendly_name": "No No Lamp"})
    assert await name() == "Bora Bora No No Lamp"


async def test_action_service_failure(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """A failing service call answers 502 failed."""

    async def fail(call: ServiceCall) -> None:
        raise HomeAssistantError("device offline")

    hass.services.async_register("light", "turn_off", fail)
    pass_ = await _create(ws)
    client = await hass_client_no_auth()
    resp = await client.post(
        ACTION,
        json={"entity_id": home["light"], "action": "turn_off"},
        headers=_h(pass_["token"]),
    )
    assert resp.status == 502
    assert await resp.json() == {"error": "failed"}


@pytest.mark.parametrize("error", [TimeoutError("no answer"), ConnectionError("no route")])
async def test_action_service_that_gives_up(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
    error: Exception,
) -> None:
    """A lock that didn't answer is a failure, and isn't in the activity list as unlocked."""

    async def fail(call: ServiceCall) -> None:
        raise error

    hass.services.async_register("lock", "unlock", fail)
    pass_ = await _create(ws, scope={"capabilities": ["locks"], "all_areas": True})
    client = await hass_client_no_auth()
    resp = await client.post(
        ACTION,
        json={"entity_id": home["lock"], "action": "unlock"},
        headers=_h(pass_["token"]),
    )
    assert (resp.status, await resp.json()) == (502, {"error": "failed"})
    assert (await ws({"type": "hearth_guests/activity"}))["result"]["activity"] == []


async def test_action_still_running_counts_as_done(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """A slow lock answers ok once the wait is over, and is recorded."""
    done = asyncio.Event()

    async def slow(call: ServiceCall) -> None:
        await done.wait()

    hass.services.async_register("lock", "unlock", slow)
    pass_ = await _create(ws, scope={"capabilities": ["locks"], "all_areas": True})
    client = await hass_client_no_auth()
    with patch("custom_components.hearth_guests.hub.SERVICE_CALL_TIMEOUT", 0.05):
        resp = await client.post(
            ACTION,
            json={"entity_id": home["lock"], "action": "unlock"},
            headers=_h(pass_["token"]),
        )
    assert resp.status == 200
    activity = (await ws({"type": "hearth_guests/activity"}))["result"]["activity"]
    assert [a["action"] for a in activity] == ["unlock"]
    done.set()


async def test_hanging_up_does_not_hide_an_action(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """A guest who closes the page before a slow lock answers is still in the activity list."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(call: ServiceCall) -> None:
        started.set()
        await release.wait()

    hass.services.async_register("lock", "unlock", slow)
    events = async_capture_events(hass, EVENT_ACTION)
    pass_ = await _create(ws, scope={"capabilities": ["locks"], "all_areas": True})
    client = await hass_client_no_auth()
    url = client.make_url(ACTION)
    body = json.dumps({"entity_id": home["lock"], "action": "unlock"}).encode()
    _, writer = await asyncio.open_connection(url.host, url.port)
    writer.write(
        f"POST {ACTION} HTTP/1.1\r\nHost: x\r\nX-Hearth-Guest: {pass_['token']}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    await started.wait()
    writer.close()
    await asyncio.sleep(0.1)  # Home Assistant notices, and cancels the request.
    release.set()
    await hass.async_block_till_done()
    activity = (await ws({"type": "hearth_guests/activity"}))["result"]["activity"]
    assert [a["action"] for a in activity] == ["unlock"]
    assert len(events) == 1


async def test_an_action_outlasts_a_reload(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
    hass_storage: dict[str, Any],
) -> None:
    """It is recorded by the hub that is loaded now; the old one never saves its passes again."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(call: ServiceCall) -> None:
        started.set()
        await release.wait()

    hass.services.async_register("lock", "unlock", slow)
    pass_ = await _create(ws, scope={"capabilities": ["locks"], "all_areas": True})
    client = await hass_client_no_auth()
    action = asyncio.create_task(
        client.post(
            ACTION,
            json={"entity_id": home["lock"], "action": "unlock"},
            headers=_h(pass_["token"]),
        )
    )
    await started.wait()
    assert await hass.config_entries.async_reload(entry.entry_id)
    rotated = await ws({"type": "hearth_guests/passes/rotate", "pass_id": pass_["id"]})
    release.set()
    assert (await action).status == 200
    activity = (await ws({"type": "hearth_guests/activity"}))["result"]["activity"]
    assert [a["action"] for a in activity] == ["unlock"]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=1))
    await hass.async_block_till_done()
    stored = hass_storage[DOMAIN]["data"]
    assert [p["token"] for p in stored["passes"]] == [rotated["result"]["pass"]["token"]]
    assert len(stored["activity"]) == 1


async def _rotate(hass: HomeAssistant, ws: WsCall, entry_id: str, pass_id: str) -> None:
    await ws({"type": "hearth_guests/passes/rotate", "pass_id": pass_id})


async def _remote_off(hass: HomeAssistant, ws: WsCall, entry_id: str, pass_id: str) -> None:
    await ws({"type": "hearth_guests/passes/update", "pass_id": pass_id, "remote": False})


async def _reload_and_delete(
    hass: HomeAssistant, ws: WsCall, entry_id: str, pass_id: str
) -> None:
    assert await hass.config_entries.async_reload(entry_id)
    assert (await ws({"type": "hearth_guests/passes/delete", "pass_id": pass_id}))["success"]


@pytest.mark.parametrize(
    ("revoke", "status"), [(_rotate, 401), (_remote_off, 403), (_reload_and_delete, 401)]
)
async def test_a_held_back_request_does_not_outlive_its_pass(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
    revoke: Callable[..., Any],
    status: int,
) -> None:
    """The pass is checked when the whole request is in, not when it started."""
    unlocks = async_mock_service(hass, "lock", "unlock")
    pass_ = await _create(
        ws, scope={"capabilities": ["locks"], "all_areas": True}, remote=True
    )
    # A second one, so that being away from home isn't refused before the token is looked at.
    await _create(ws, name="Alex", remote=True)
    client = await hass_client_no_auth()
    started, release = asyncio.Event(), asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        raw = json.dumps({"entity_id": home["lock"], "action": "unlock"}).encode()
        yield raw[:5]
        started.set()
        await release.wait()
        yield raw[5:]

    with patch(f"{VIEWS}.is_lan_address", return_value=False):
        held = asyncio.create_task(
            client.post(ACTION, data=body(), headers=_h(pass_["token"]))
        )
        await started.wait()
        await asyncio.sleep(0.1)
        await revoke(hass, ws, entry.entry_id, pass_["id"])
        release.set()
        assert (await held).status == status
    assert unlocks == []


async def test_a_request_that_never_finishes_is_dropped(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
) -> None:
    """A body that doesn't arrive gets 408 instead of a connection for as long as it likes."""
    pass_ = await _create(ws)
    client = await hass_client_no_auth()
    url = client.make_url(ACTION)
    with patch(f"{VIEWS}.ACTION_BODY_TIMEOUT", 0.05):
        reader, writer = await asyncio.open_connection(url.host, url.port)
        writer.write(
            f"POST {ACTION} HTTP/1.1\r\nHost: x\r\nX-Hearth-Guest: {pass_['token']}\r\n"
            "Content-Length: 50\r\n\r\n{".encode()
        )
        async with asyncio.timeout(5):
            assert b" 408 " in await reader.readline()
        writer.close()


async def test_odd_json_is_a_bad_value(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
    light_calls: list[ServiceCall],
) -> None:
    """Numbers too big for a float, NaN and endless nesting answer 400, never 500."""
    pass_ = await _create(ws)
    client = await hass_client_no_auth()
    for value in ("1" + "0" * 400, "NaN", "1e999", "[" * (MAX_ACTION_BODY - 100)):
        body = (
            f'{{"entity_id": "{home["light"]}", "action": "set_brightness", "value": {value}}}'
        )
        resp = await client.post(ACTION, data=body, headers=_h(pass_["token"]))
        assert (resp.status, await resp.json()) == (400, {"error": "bad_value"}), value[:9]
    assert light_calls == []


async def test_paused_expired_and_rotated(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
) -> None:
    """Paused and expired passes get 403 with the guest name; old tokens get 401."""
    pass_ = await _create(ws, duration_minutes=60)
    client = await hass_client_no_auth()
    headers = _h(pass_["token"])

    await ws({"type": "hearth_guests/passes/update", "pass_id": pass_["id"], "active": False})
    resp = await client.get(SESSION, headers=headers)
    assert resp.status == 403
    assert await resp.json() == {"error": "paused", "name": "Sam"}

    await ws(
        {
            "type": "hearth_guests/passes/update",
            "pass_id": pass_["id"],
            "active": True,
            "expires_at": _minutes_ago(1),
        }
    )
    resp = await client.get(SESSION, headers=headers)
    assert resp.status == 403
    assert await resp.json() == {"error": "expired", "name": "Sam"}

    await ws({"type": "hearth_guests/passes/extend", "pass_id": pass_["id"], "minutes": 30})
    resp = await client.get(SESSION, headers=headers)
    assert resp.status == 200

    await ws({"type": "hearth_guests/passes/rotate", "pass_id": pass_["id"]})
    resp = await client.get(SESSION, headers=headers)
    assert resp.status == 401
    assert await resp.json() == {"error": "invalid_pass"}


async def test_lan_only_and_cloud(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
) -> None:
    """Off-LAN and Nabu Casa cloud requests are refused unless lan_only is off."""
    pass_ = await _create(ws)
    client = await hass_client_no_auth()
    headers = _h(pass_["token"])

    with patch(f"{VIEWS}.is_lan_address", return_value=False):
        resp = await client.get(SESSION, headers=headers)
        assert resp.status == 403
        assert await resp.json() == {"error": "lan_only"}
    with patch(f"{VIEWS}.is_cloud_connection", return_value=True):
        resp = await client.get(SESSION, headers=headers)
        assert resp.status == 403
        assert await resp.json() == {"error": "lan_only"}
    with patch(f"{VIEWS}.is_cloud_connection", side_effect=RuntimeError):
        resp = await client.get(SESSION, headers=headers)
        assert resp.status == 403  # fails closed

    hass.config_entries.async_update_entry(entry, options={"lan_only": False})
    with patch(f"{VIEWS}.is_lan_address", return_value=False):
        resp = await client.get(SESSION, headers=headers)
        assert resp.status == 200


async def test_public_ipv6_on_the_home_network(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """A phone on the home Wi-Fi with a public IPv6 address is on the LAN; others aren't."""
    adapters = [
        {
            "name": "eth0",
            "enabled": True,
            "ipv4": [],
            "ipv6": [
                {"address": "2000:0:0:a::5", "flowinfo": 0, "scope_id": 0, "network_prefix": 64}
            ],
        }
    ]

    async def is_lan(remote: str, **headers: str) -> bool:
        request = SimpleNamespace(remote=remote, headers=headers, host="192.168.1.5:8123")
        return await request_is_lan(hass, request)

    with patch(f"{VIEWS}.network.async_get_adapters", return_value=adapters):
        assert await is_lan("2000:0:0:a::99")
        assert not await is_lan("2000:0:0:b::99")
        # What a proxy says about an address is judged as before.
        assert not await is_lan("2000:0:0:a::99", **{"X-Forwarded-For": "2000:0:0:a::99"})
        assert await is_lan("192.168.1.20", **{"X-Forwarded-For": "192.168.1.20"})
        with patch(f"{VIEWS}.is_cloud_connection", return_value=True):
            assert not await is_lan("2000:0:0:a::99")
    with patch(f"{VIEWS}.network.async_get_adapters", side_effect=RuntimeError):
        assert not await is_lan("2000:0:0:a::99")  # fails closed


async def test_a_tunnel_is_not_the_lan(
    hass: HomeAssistant, entry: MockConfigEntry, ws: WsCall, hass_client_no_auth: Any
) -> None:
    """A tunnel connects from a local address, but the link it serves isn't a local one."""
    pass_ = await _create(ws)
    client = await hass_client_no_auth()
    headers = _h(pass_["token"])

    async def status(path: str, host: str) -> int:
        return (await client.get(path, headers={**headers, "Host": host})).status

    assert await status(SESSION, "192.168.1.5:8123") == 200
    assert await status("/hearth-guest", "homeassistant.local:8123") == 200
    for path in (SESSION, "/hearth-guest", "/api/hearth_guests/app.json"):
        assert await status(path, "tunnel.example.net") == 403
        assert await status(path, "home.example.com") == 403

    # The same domain, once it is Home Assistant's own internal URL (a router that answers for it).
    hass.config.internal_url = "https://home.example.com:8123"
    assert await status(SESSION, "home.example.com") == 200
    assert await status(SESSION, "tunnel.example.net") == 403

    # A pass that works away from home is meant for other addresses.
    away = await _create(ws, name="Sitter", remote=True, duration_minutes=120)
    resp = await client.get(SESSION, headers={**_h(away["token"]), "Host": "tunnel.example.net"})
    assert resp.status == 200


async def test_links_open_by_the_address_the_owner_chose(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    hass_storage: dict[str, Any],
) -> None:
    """The home's own domain, once an admin makes a link with it, and only from the Wi-Fi."""
    pass_ = await _create(ws)

    async def is_lan(host: str, remote: str = "192.168.1.57", **headers: str) -> bool:
        return await request_is_lan(
            hass, SimpleNamespace(remote=remote, headers=headers, host=host)
        )

    # Asking by a name, with a pass that works or without, doesn't make it the home's.
    client = await hass_client_no_auth()
    for headers in ({}, _h(pass_["token"])):
        resp = await client.get(SESSION, headers={**headers, "Host": "home.example.com"})
        assert resp.status == 403
    assert not await is_lan("home.example.com")

    msg = await ws({"type": "hearth_guests/passes/list", "base_url": "https://home.example.com"})
    assert msg["result"]["passes"][0]["link"].startswith("https://home.example.com/hearth-guest#")
    await _create(ws, name="Alex", base_url="https://example.duckdns.org:8123/")
    for _ in range(2):  # Also after a restart.
        assert await is_lan("home.example.com")
        assert await is_lan("HOME.example.com:443")
        assert await is_lan("example.duckdns.org:8123")
        assert not await is_lan("tunnel.example.net")
        # A visitor from the internet, by the same address.
        assert not await is_lan("home.example.com", "203.0.113.9")
        # A tunnel under that name ends on this machine, or in one of its add-ons.
        assert not await is_lan("home.example.com", "127.0.0.1")
        assert not await is_lan("home.example.com", "172.30.33.4")
        with patch(f"{VIEWS}.is_cloud_connection", return_value=True):
            assert not await is_lan("home.example.com")
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert hass_storage["hearth_guests"]["data"]["link_hosts"] == [
        "home.example.com",
        "example.duckdns.org",
    ]

    # Local addresses need no remembering, and only the newest of the others are kept.
    for base_url in ("http://192.168.1.5:8123", "http://homeassistant.local:8123", None, "nonsense"):
        await ws({"type": "hearth_guests/passes/list", "base_url": base_url})
    assert len(entry.runtime_data.link_hosts) == 2
    for number in range(8):
        await ws({"type": "hearth_guests/passes/list", "base_url": f"https://{number}.example.com"})
    assert not await is_lan("home.example.com")
    assert await is_lan("0.example.com") and await is_lan("7.example.com")


async def test_remote_passes(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
) -> None:
    """Off the LAN only passes marked remote work; the landing page follows."""
    home = await _create(ws)
    client = await hass_client_no_auth()

    with patch(f"{VIEWS}.is_lan_address", return_value=False):
        # No remote pass yet: refused before the token is even looked at.
        resp = await client.get(SESSION, headers=_h("x" * 43))
        assert await resp.json() == {"error": "lan_only"}
        assert (await client.get("/hearth-guest")).status == 403

    away = await _create(ws, name="Sitter", remote=True, duration_minutes=120)
    assert away["remote"] is True and home["remote"] is False
    with patch(f"{VIEWS}.is_lan_address", return_value=False):
        resp = await client.get(SESSION, headers=_h(away["token"]))
        assert resp.status == 200
        resp = await client.get(SESSION, headers=_h(home["token"]))
        assert resp.status == 403
        assert await resp.json() == {"error": "lan_only"}
        assert (await client.get("/hearth-guest")).status == 200
    with patch(f"{VIEWS}.is_cloud_connection", return_value=True):
        resp = await client.get(SESSION, headers=_h(away["token"]))
        assert resp.status == 200

    msg = await ws({"type": "hearth_guests/passes/update", "pass_id": away["id"], "remote": False})
    assert msg["success"] and msg["result"]["pass"]["remote"] is False
    with patch(f"{VIEWS}.is_lan_address", return_value=False):
        resp = await client.get(SESSION, headers=_h(away["token"]))
        assert await resp.json() == {"error": "lan_only"}

    info = await ws({"type": "hearth_guests/info"})
    assert "remote_passes" in info["result"]["features"]

    # With an external URL, remote passes carry a link that works from anywhere.
    await hass.config.async_update(external_url="https://example.ui.nabu.casa")
    msg = await ws({"type": "hearth_guests/passes/update", "pass_id": away["id"], "remote": True})
    link = msg["result"]["pass"]["remote_link"]
    assert link == f"https://example.ui.nabu.casa/hearth-guest#t={away['token']}"
    info = await ws({"type": "hearth_guests/info"})
    assert info["result"]["remote_base_url"] == "https://example.ui.nabu.casa"


async def test_bad_token_rate_limit(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
) -> None:
    """Ten bad tokens block more of them from that IP; a valid pass keeps working."""
    pass_ = await _create(ws)
    client = await hass_client_no_auth()
    resp = await client.get(SESSION)
    assert resp.status == 401
    assert await resp.json() == {"error": "invalid_pass"}
    for _ in range(9):
        resp = await client.get(SESSION, headers=_h("not-a-real-token"))
        assert resp.status == 401
    resp = await client.get(SESSION, headers=_h("not-a-real-token"))
    assert resp.status == 429
    assert await resp.json() == {"error": "rate_limited"}
    assert (await client.get(SESSION, headers=_h(pass_["token"]))).status == 200


async def test_header_bytes_that_are_not_text(
    hass: HomeAssistant, entry: MockConfigEntry, hass_client_no_auth: Any
) -> None:
    """They are a bad token like any other: 401, then 429."""
    client = await hass_client_no_auth()
    url = client.make_url(SESSION)
    statuses = []
    for _ in range(RATE_LIMIT_FAILURES + 1):
        reader, writer = await asyncio.open_connection(url.host, url.port)
        writer.write(
            f"GET {SESSION} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n".encode()
            + b"X-Hearth-Guest: \xff\xfe\r\n\r\n"
        )
        statuses.append(int((await reader.read()).split(b" ")[1]))
        writer.close()
    assert statuses == [401] * RATE_LIMIT_FAILURES + [429]


async def test_not_loaded(
    hass: HomeAssistant, entry: MockConfigEntry, hass_client_no_auth: Any
) -> None:
    """After unload the views stay registered but answer 503."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    client = await hass_client_no_auth()
    resp = await client.get(SESSION, headers=_h("x"))
    assert resp.status == 503


async def test_events_stream(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """The stream sends initial states, changes, session updates and ended."""
    pass_ = await _create(
        ws, scope={"capabilities": ["lights"], "areas": [home["living"]]}
    )
    client = await hass_client_no_auth()
    resp = await client.get(EVENTS, headers=_h(pass_["token"]))
    assert resp.status == 200
    assert resp.headers["Content-Type"].startswith("text/event-stream")

    event, data = await read_event(resp)
    assert event == "state"
    assert data["entity_id"] == home["light"]
    assert data["attributes"]["brightness_pct"] == 100
    hub = hass.data[DOMAIN]
    assert hub.stream_count(pass_["id"]) == 1

    hass.states.async_set(home["light"], "on", {"brightness": 51})
    hass.states.async_set(home["office_light"], "on")  # out of scope: not sent
    event, data = await read_event(resp)
    assert (event, data["attributes"]["brightness_pct"]) == ("state", 20)

    await ws(
        {"type": "hearth_guests/passes/update", "pass_id": pass_["id"], "name": "Sammy"}
    )
    event, data = await read_event(resp)
    assert event == "session"
    assert data["pass"]["name"] == "Sammy"

    # Scope change: session, then a state for every entity of the new scope.
    await ws(
        {
            "type": "hearth_guests/passes/update",
            "pass_id": pass_["id"],
            "scope": {"capabilities": ["lights"], "areas": [home["office"]]},
        }
    )
    event, _ = await read_event(resp)
    assert event == "session"
    event, data = await read_event(resp)
    assert (event, data["entity_id"]) == ("state", home["office_light"])
    hass.states.async_set(home["light"], "off")  # no longer in scope
    hass.states.async_set(home["office_light"], "off")
    event, data = await read_event(resp)
    assert (event, data["entity_id"], data["state"]) == (
        "state",
        home["office_light"],
        "off",
    )

    await ws({"type": "hearth_guests/passes/update", "pass_id": pass_["id"], "active": False})
    event, data = await read_event(resp)
    assert (event, data) == ("ended", {"reason": "paused"})
    with pytest.raises(EOFError):
        await read_event(resp)
    for _ in range(50):
        if hub.stream_count(pass_["id"]) == 0:
            break
        await asyncio.sleep(0.01)
    assert hub.stream_count(pass_["id"]) == 0


async def _states(resp: Any, count: int) -> list[str]:
    """The entities of the next `count` state events."""
    out = []
    for _ in range(count):
        event, data = await read_event(resp)
        assert event == "state", (event, data)
        out.append(data["entity_id"])
    return out


async def test_events_follow_entities_moved_in_home_assistant(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """An open page stops hearing of a device moved out of its rooms, and hears of new ones."""
    pass_ = await _create(
        ws, scope={"capabilities": ["lights", "locks"], "areas": [home["hall"]]}
    )
    client = await hass_client_no_auth()
    resp = await client.get(EVENTS, headers=_h(pass_["token"]))
    assert await _states(resp, 1) == [home["lock"]]

    dr.async_get(hass).async_update_device(home["lock_device"], area_id=home["office"])
    hass.states.async_set(home["lock"], "unlocked")  # Before the stream could even look.
    assert (await read_event(resp))[0] == "session"
    hass.states.async_set(home["lock"], "locked")
    entities = er.async_get(hass)
    entities.async_update_entity(home["light"], area_id=home["hall"])
    assert (await read_event(resp))[0] == "session"
    assert await _states(resp, 1) == [home["light"]]

    # A room's new name is news too; a changed feature isn't.
    entities.async_update_entity(home["light"], supported_features=1)
    ar.async_get(hass).async_update(home["hall"], name="Entry")
    assert (await read_event(resp))[0] == "session"
    assert await _states(resp, 1) == [home["light"]]
    with pytest.raises(TimeoutError):
        await read_event(resp, timeout=0.2)


async def test_events_leave_out_groups_whose_members_are_unknown(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """An unavailable group lists no members: it counts once it does, and only if they fit."""
    entities = er.async_get(hass)
    inside, outside = (
        entities.async_get_or_create("light", "group", name, suggested_object_id=name).entity_id
        for name in ("inside", "outside")
    )
    for group in (inside, outside):
        entities.async_update_entity(group, area_id=home["living"])
        hass.states.async_set(group, "unavailable")
    pass_ = await _create(
        ws, scope={"capabilities": ["lights"], "areas": [home["living"]]}
    )
    client = await hass_client_no_auth()
    resp = await client.get(EVENTS, headers=_h(pass_["token"]))
    assert await _states(resp, 1) == [home["light"]]

    hass.states.async_set(outside, "on", {"entity_id": [home["office_light"]]})
    assert await _states(resp, 1) == [home["light"]]  # Looked at again: nothing new.
    hass.states.async_set(inside, "on", {"entity_id": [home["light"]]})
    assert (await read_event(resp))[0] == "session"
    assert await _states(resp, 2) == [inside, home["light"]]
    # Its members change while the page is open.
    hass.states.async_set(inside, "off", {"entity_id": [home["office_light"]]})
    assert (await read_event(resp))[0] == "session"
    assert await _states(resp, 1) == [home["light"]]
    hass.states.async_set(inside, "on", {"entity_id": [home["office_light"]]})
    with pytest.raises(TimeoutError):
        await read_event(resp, timeout=0.2)


async def test_events_streams_end_when_nobody_reads_them(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """A client that stops reading is cut off, instead of keeping a listener for good."""
    pass_ = await _create(ws)
    client = await hass_client_no_auth()
    url = client.make_url(EVENTS)
    hub = hass.data[DOMAIN]
    with patch(f"{VIEWS}.SSE_WRITE_TIMEOUT", 0.2):
        reader, writer = await asyncio.open_connection(url.host, url.port, limit=1024)
        writer.write(
            f"GET {EVENTS} HTTP/1.1\r\nHost: x\r\nX-Hearth-Guest: {pass_['token']}\r\n\r\n".encode()
        )
        await reader.readline()
        async with asyncio.timeout(20):
            brightness = 0
            while hub.stream_count(pass_["id"]):
                brightness += 1
                hass.states.async_set(
                    home["light"],
                    "on",
                    {"friendly_name": "N" * 9000, "brightness": brightness % 255 + 1},
                )
                await asyncio.sleep(0)
        writer.close()


async def test_events_streams_are_capped_and_follow_the_options(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """Past the cap the oldest stream makes room; a changed option closes them all."""
    pass_ = await _create(ws, scope={"capabilities": ["locks"], "all_areas": True})
    client = await hass_client_no_auth()
    headers = _h(pass_["token"])
    hub = hass.data[DOMAIN]
    streams = []
    for _ in range(MAX_STREAMS_PER_PASS + 1):
        resp = await client.get(EVENTS, headers=headers)
        assert (await read_event(resp))[0] == "state"
        streams.append(resp)
    assert hub.stream_count(pass_["id"]) == MAX_STREAMS_PER_PASS
    with pytest.raises(EOFError):
        await read_event(streams[0])

    hass.states.async_set(home["lock"], "unlocked")
    for resp in streams[1:]:
        assert (await read_event(resp))[1]["state"] == "unlocked"

    hass.config_entries.async_update_entry(entry, options={"lan_only": False})
    await hass.async_block_till_done()
    for resp in streams[1:]:
        with pytest.raises(EOFError):
            await read_event(resp)
    assert hub.stream_count(pass_["id"]) == 0


async def test_actions_past_the_burst_are_refused(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
    light_calls: list[ServiceCall],
) -> None:
    """A script on one pass is slowed down; another pass and the session still work."""
    pass_ = await _create(ws)
    other = await _create(ws, name="Alex")
    client = await hass_client_no_auth()
    body = {"entity_id": home["light"], "action": "turn_on"}
    with patch.object(hass.data[DOMAIN].action_limiter, "_rate", 0):
        for _ in range(ACTION_BURST):
            resp = await client.post(ACTION, json=body, headers=_h(pass_["token"]))
            assert resp.status == 200
        resp = await client.post(ACTION, json=body, headers=_h(pass_["token"]))
        assert (resp.status, await resp.json()) == (429, {"error": "too_fast"})
        assert len(light_calls) == ACTION_BURST
        assert (await client.get(SESSION, headers=_h(pass_["token"]))).status == 200
        resp = await client.post(ACTION, json=body, headers=_h(other["token"]))
        assert resp.status == 200


async def test_events_stream_ends_on_expiry_and_delete(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client_no_auth: Any,
    home: dict,
) -> None:
    """Expiry and deletion end open streams with the right reason."""
    client = await hass_client_no_auth()
    for reason in ("expired", "deleted"):
        pass_ = await _create(ws, scope={"capabilities": ["locks"], "all_areas": True})
        resp = await client.get(EVENTS, headers=_h(pass_["token"]))
        event, _ = await read_event(resp)
        assert event == "state"
        if reason == "expired":
            await ws(
                {
                    "type": "hearth_guests/passes/update",
                    "pass_id": pass_["id"],
                    "expires_at": _minutes_ago(1),
                }
            )
        else:
            await ws({"type": "hearth_guests/passes/delete", "pass_id": pass_["id"]})
        event, data = await read_event(resp)
        assert (event, data) == ("ended", {"reason": reason})


async def test_apk_upload_and_download(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    ws: WsCall,
    hass_client: Any,
    hass_client_no_auth: Any,
    hass_read_only_access_token: str,
) -> None:
    """The owner uploads an APK in chunks; guests on the LAN download it."""
    guest = await hass_client_no_auth()
    resp = await guest.get("/api/hearth_guests/app.json")
    assert resp.status == 404

    apk = b"PK\x03\x04" + bytes(range(256)) * 40
    owner = await hass_client()
    url = "/api/hearth_guests/owner/apk"
    params = {"total": len(apk), "version_code": 7, "version_name": "1.4.0"}

    read_only = await hass_client(hass_read_only_access_token)
    resp = await read_only.post(url, params={**params, "offset": 0}, data=apk[:10])
    assert resp.status == 403

    resp = await guest.post(url, params={**params, "offset": 0}, data=apk[:10])
    assert resp.status == 401

    resp = await owner.post(url, params={**params, "offset": 0}, data=apk[:4000])
    assert resp.status == 200
    assert await resp.json() == {"received": 4000}
    resp = await owner.post(url, params={**params, "offset": 5000}, data=apk[5000:])
    assert resp.status == 409
    assert await resp.json() == {"error": "bad_offset", "received": 4000}
    resp = await owner.post(url, params={**params, "offset": 4000}, data=apk[4000:])
    assert resp.status == 200
    sha = hashlib.sha256(apk).hexdigest()
    assert await resp.json() == {"received": len(apk), "done": True, "sha256": sha}

    resp = await guest.get("/api/hearth_guests/app.json")
    assert await resp.json() == {
        "version_name": "1.4.0",
        "version_code": 7,
        "size": len(apk),
        "sha256": sha,
    }
    resp = await guest.get("/api/hearth_guests/app.apk")
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "application/vnd.android.package-archive"
    assert resp.headers["Content-Disposition"] == 'attachment; filename="hearth.apk"'
    assert await resp.read() == apk

    info = await ws({"type": "hearth_guests/info"})
    assert info["result"]["apk"]["sha256"] == sha

    with patch(f"{VIEWS}.is_lan_address", return_value=False):
        resp = await guest.get("/api/hearth_guests/app.apk")
        assert resp.status == 403

    resp = await owner.post(url, params={**params, "offset": 0}, data=b"MZ" + apk[2:])
    assert resp.status == 400
    assert (await resp.json())["error"] == "not_apk"
