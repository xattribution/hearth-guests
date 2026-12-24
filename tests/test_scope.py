"""Tests for scope resolution, GuestEntity building and action translation."""

from __future__ import annotations

import math

import pytest

from hearth_guests.const import CAPABILITY_DOMAINS, DOMAIN_ACTIONS, PRESETS
from hearth_guests.scope import (
    ActionError,
    DeviceLabel,
    EntityLabel,
    RegistrySnapshot,
    Scope,
    ScopeError,
    clean_name,
    entity_actions,
    guest_attributes,
    guest_entity,
    guest_name,
    guest_state,
    resolve_scope,
    translate_action,
)

ALL_CAPS = list(CAPABILITY_DOMAINS)


@pytest.fixture
def snapshot() -> RegistrySnapshot:
    """A small home."""
    return RegistrySnapshot.build(
        entities=[
            {"entity_id": "light.living", "area_id": "living_room"},
            {"entity_id": "light.lamp", "device_id": "dev_lamp"},  # area via device
            {"entity_id": "light.office", "area_id": "office"},
            {"entity_id": "light.porch"},  # no area
            {"entity_id": "light.disabled", "area_id": "living_room", "disabled": True},
            {"entity_id": "light.hidden", "area_id": "living_room", "hidden": True},
            {
                "entity_id": "switch.config",
                "area_id": "living_room",
                "entity_category": "config",
            },
            {"entity_id": "lock.front", "device_id": "dev_lock"},
            {"entity_id": "climate.ac", "area_id": "living_room"},
            {"entity_id": "sensor.temp", "area_id": "living_room"},
            {"entity_id": "alarm_control_panel.home", "area_id": "living_room"},
            {"entity_id": "script.party", "area_id": "living_room"},
            {"entity_id": "media_player.tv", "device_id": "dev_tv", "area_id": "office"},
        ],
        devices=[
            {"id": "dev_lamp", "area_id": "guest_room"},
            {"id": "dev_lock", "area_id": "hall"},
            {"id": "dev_tv", "area_id": "living_room"},
        ],
        areas={"living_room": "Living room", "guest_room": "Guest room", "hall": "Hall"},
    )


def test_scope_from_dict_roundtrip() -> None:
    """A valid scope survives to_dict/from_dict; duplicates collapse; unknown keys drop."""
    scope = Scope.from_dict(
        {
            "capabilities": ["lights", "lights", "climate"],
            "all_areas": False,
            "areas": ["living_room"],
            "devices": ["d1"],
            "entities": ["light.porch"],
            "exclude": ["light.office"],
            "future_key": 1,
        }
    )
    assert scope.capabilities == ("lights", "climate")
    assert Scope.from_dict(scope.to_dict()) == scope
    assert scope.domains == {"light", "climate"}


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"capabilities": ["alarm"]},
        {"capabilities": "lights"},
        {"all_areas": "yes"},
        {"areas": [1]},
        {"entities": ["not_an_entity"]},
        {"exclude": [""]},
        {"devices": ["x" * 300]},
    ],
)
def test_scope_from_dict_rejects(data: object) -> None:
    """Malformed scopes are rejected."""
    with pytest.raises(ScopeError):
        Scope.from_dict(data)


def test_resolve_areas_and_device_area(snapshot: RegistrySnapshot) -> None:
    """Entities match by own area or, failing that, their device's area."""
    scope = Scope(capabilities=("lights",), areas=("living_room", "guest_room"))
    assert resolve_scope(scope, snapshot) == {
        "light.lamp": "guest_room",
        "light.living": "living_room",
    }


def test_resolve_entity_area_beats_device_area(snapshot: RegistrySnapshot) -> None:
    """media_player.tv has its own area (office) although its device is in living room."""
    scope = Scope(capabilities=("media",), areas=("living_room",))
    assert resolve_scope(scope, snapshot) == {}
    scope = Scope(capabilities=("media",), areas=("office",))
    assert resolve_scope(scope, snapshot) == {"media_player.tv": "office"}


def test_resolve_all_areas_skips_unassigned_and_filtered(
    snapshot: RegistrySnapshot,
) -> None:
    """all_areas covers every area; skips no-area, disabled, hidden, config entities."""
    scope = Scope(capabilities=tuple(ALL_CAPS), all_areas=True)
    assert set(resolve_scope(scope, snapshot)) == {
        "light.living",
        "light.lamp",
        "light.office",
        "lock.front",
        "climate.ac",
        "media_player.tv",
    }


def test_resolve_devices(snapshot: RegistrySnapshot) -> None:
    """A listed device brings in its entities."""
    scope = Scope(capabilities=("locks",), devices=("dev_lock",))
    assert resolve_scope(scope, snapshot) == {"lock.front": "hall"}


def test_resolve_explicit_entities(snapshot: RegistrySnapshot) -> None:
    """Explicit entities skip the expansion filters but not the capability filter."""
    scope = Scope(
        capabilities=("lights", "switches"),
        entities=(
            "light.porch",
            "light.disabled",
            "switch.config",
            "climate.ac",  # no climate capability
            "alarm_control_panel.home",  # never allowed
            "script.party",  # never allowed
            "light.does_not_exist",
        ),
    )
    assert resolve_scope(scope, snapshot) == {
        "light.disabled": "living_room",
        "light.porch": None,
        "switch.config": "living_room",
    }


def test_resolve_exclude_wins(snapshot: RegistrySnapshot) -> None:
    """Exclude removes entities however they were matched."""
    scope = Scope(
        capabilities=("lights",),
        all_areas=True,
        entities=("light.porch",),
        exclude=("light.porch", "light.office"),
    )
    assert set(resolve_scope(scope, snapshot)) == {"light.living", "light.lamp"}


def test_resolve_no_capabilities_is_empty(snapshot: RegistrySnapshot) -> None:
    """Without capabilities nothing is visible."""
    assert resolve_scope(Scope(all_areas=True, entities=("light.porch",)), snapshot) == {}


def test_presets_use_known_capabilities() -> None:
    """Presets match API.md and only reference real capabilities."""
    assert [p["id"] for p in PRESETS] == [
        "essentials",
        "door_and_lights",
        "house_sitter",
        "lights_only",
    ]
    for preset in PRESETS:
        Scope.from_dict({"capabilities": preset["capabilities"]})
        assert preset["all_areas"] is True
    essentials = next(p for p in PRESETS if p["id"] == "essentials")
    assert "locks" not in essentials["capabilities"]


# --- actions offered ---------------------------------------------------------------------


def test_entity_actions_default_to_table() -> None:
    """Without feature info every action in the table is offered."""
    for domain, actions in DOMAIN_ACTIONS.items():
        assert entity_actions(domain, {}) == list(actions)
    assert entity_actions("sensor", {}) == []


def test_entity_actions_feature_filtering() -> None:
    """Supported features hide actions the entity cannot do."""
    assert "set_brightness" not in entity_actions(
        "light", {"supported_color_modes": ["onoff"]}
    )
    assert "set_brightness" in entity_actions(
        "light", {"supported_color_modes": ["onoff", "brightness"]}
    )
    assert entity_actions("cover", {"supported_features": 1 | 2}) == ["open", "close"]
    assert "set_percentage" not in entity_actions("fan", {"supported_features": 0})
    media = entity_actions("media_player", {"supported_features": 4 | 16384})
    assert media == ["play_pause", "set_volume"]
    assert entity_actions("climate", {"supported_features": 1}) == [
        "set_temperature",
        "set_hvac_mode",
    ]
    assert entity_actions("lock", {"supported_features": 0}) == ["lock", "unlock"]


# Home Assistant's CoverEntityFeature.
OPEN, CLOSE, SET_POSITION, STOP = 1, 2, 4, 8
OPEN_TILT, CLOSE_TILT, STOP_TILT, SET_TILT = 16, 32, 64, 128
TILT_MOTOR = OPEN_TILT | CLOSE_TILT | STOP_TILT | SET_TILT


@pytest.mark.parametrize(
    ("features", "actions"),
    [
        # A cover that only turns its slats opens, closes and stops them. Never a position.
        (TILT_MOTOR, ["open", "close", "stop"]),
        (OPEN_TILT | CLOSE_TILT, ["open", "close"]),
        (SET_TILT, ["open", "close"]),
        (OPEN_TILT, ["open"]),
        # One that also travels keeps to what it has for that: its slats aren't offered.
        (OPEN | CLOSE | STOP | TILT_MOTOR, ["open", "close", "stop"]),
        (OPEN | CLOSE | TILT_MOTOR, ["open", "close"]),
        (CLOSE | TILT_MOTOR, ["close"]),
        # One that only takes a position can be sent to its ends.
        (SET_POSITION, ["open", "close", "set_position"]),
        (SET_POSITION | STOP | TILT_MOTOR, ["open", "close", "stop", "set_position"]),
        # Nothing to do with a cover that does nothing, or only stops.
        (0, []),
        (STOP_TILT, []),
        (STOP, ["stop"]),
    ],
)
def test_cover_actions(features: int, actions: list[str]) -> None:
    """What a guest can do with a cover follows from what it can do itself."""
    attributes = {"supported_features": features}
    assert entity_actions("cover", attributes) == actions
    for action in ("open", "close", "stop", "set_position"):
        if action in actions:
            translate_action("cover.a", attributes, action, 50)
        else:
            with pytest.raises(ActionError) as err:
                translate_action("cover.a", attributes, action, 50)
            assert err.value.code == "not_allowed"


@pytest.mark.parametrize(
    ("state", "attributes", "seen"),
    [
        # What Home Assistant says stands, whatever the slats do.
        ("open", {"current_tilt_position": 0}, "open"),
        ("closed", {"current_tilt_position": 100}, "closed"),
        ("unavailable", {"current_tilt_position": 100}, "unavailable"),
        # When it doesn't know, how the slats lie does.
        ("unknown", {"current_tilt_position": 0}, "closed"),
        ("unknown", {"current_tilt_position": 40}, "open"),
        ("unknown", {"current_tilt_position": 100}, "open"),
        # Slats that turn past flat are closed at both ends.
        ("unknown", {"current_tilt_position": 100, "closed_tilt_positions": [0, 100]}, "closed"),
        ("unknown", {"current_tilt_position": 50, "closed_tilt_positions": [0, 100]}, "open"),
        ("unknown", {}, "unknown"),
        ("unknown", {"current_tilt_position": "half"}, "unknown"),
    ],
)
def test_state_of_a_cover_that_only_turns(
    state: str, attributes: dict[str, object], seen: str
) -> None:
    """Slats that say how they lie are open or closed for guests."""
    turns = {"supported_features": TILT_MOTOR, **attributes}
    assert guest_state("cover", state, turns) == seen
    entity = guest_entity("cover.a", name="A", state=state, attributes=turns, area_id=None)
    assert entity["state"] == seen
    assert entity["attributes"] == {}  # the slats' angle isn't passed on
    # A cover that travels, or anything else, is only ever what Home Assistant says.
    travels = {**turns, "supported_features": OPEN | CLOSE | TILT_MOTOR}
    assert guest_state("cover", state, travels) == state
    assert guest_state("light", state, turns) == state


# --- GuestEntity -------------------------------------------------------------------------


def test_guest_attributes_whitelist() -> None:
    """Only whitelisted attributes pass, with conversions."""
    attrs = guest_attributes(
        "light",
        {
            "brightness": 128,
            "entity_picture": "/api/camera_proxy/x?token=secret",
            "access_token": "secret",
            "friendly_name": "Lamp",
            "icon": "mdi:lamp",
            "supported_color_modes": ["brightness"],
            "user_id": "abc",
        },
        "°C",
    )
    assert attrs == {"brightness_pct": 50, "icon": "mdi:lamp"}


def test_guest_attributes_climate_and_media() -> None:
    """Climate gets the unit; media volume becomes 0-100."""
    climate = guest_attributes(
        "climate",
        {
            "current_temperature": 77,
            "temperature": 74,
            "min_temp": 60,
            "max_temp": 86,
            "target_temp_step": 1,
            "hvac_modes": ["off", "cool"],
            "hvac_action": "cooling",
            "fan_modes": ["auto"],
        },
        "°F",
    )
    assert climate == {
        "current_temperature": 77,
        "temperature": 74,
        "min_temp": 60,
        "max_temp": 86,
        "target_temp_step": 1,
        "hvac_modes": ["off", "cool"],
        "hvac_action": "cooling",
        "temperature_unit": "°F",
    }
    media = guest_attributes(
        "media_player",
        {
            "volume_level": 0.333,
            "is_volume_muted": False,
            "media_title": "Song",
            "media_artist": "Band",
            "entity_picture": "/x",
            "source_list": ["a"],
        },
        "°C",
    )
    assert media == {
        "volume_level": 33,
        "is_volume_muted": False,
        "media_title": "Song",
        "media_artist": "Band",
    }


def test_guest_attributes_drop_bad_numbers() -> None:
    """NaN, booleans and strings are not passed as numbers."""
    attrs = guest_attributes(
        "climate",
        {"temperature": math.nan, "min_temp": True, "max_temp": "86"},
        None,
    )
    assert attrs == {}


def test_guest_entity_shape() -> None:
    """GuestEntity has the fields from API.md."""
    entity = guest_entity(
        "climate.ac",
        name="Living room AC",
        state="cool",
        attributes={"temperature": 74, "hvac_modes": ["off", "cool"]},
        area_id="living_room",
        temperature_unit="°F",
    )
    assert entity == {
        "entity_id": "climate.ac",
        "name": "Living room AC",
        "domain": "climate",
        "area_id": "living_room",
        "state": "cool",
        "attributes": {
            "temperature": 74,
            "hvac_modes": ["off", "cool"],
            "temperature_unit": "°F",
        },
        "actions": ["set_temperature", "set_hvac_mode", "turn_on", "turn_off"],
    }


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("H2C_0123456789ABCDE Chamber light", "H2C Chamber light"),
        ("H2C_0123456789ABCDE_AMS_1", "H2C AMS 1"),
        ("GE Air Conditioner A1B2C3D4E5F6 A1B2C3D4E5F6 Climate", "GE Air Conditioner Climate"),
        ("Front Door Front Door Lock", "Front Door Lock"),
        ("Back Door Back door Back Door Lock", "Back Door Lock"),
        ("Kitchen Door Bedroom Door", "Kitchen Door Bedroom Door"),
        # A word is not a serial number, nor is a short code or a name of one word.
        ("DEADBEEF lamp", "DEADBEEF lamp"),
        ("MASTERBEDROOM lamp 2", "MASTERBEDROOM lamp 2"),
        ("Zone 2024 WX500", "Zone 2024 WX500"),
        ("Satellite1", "Satellite1"),
        ("0123456789ABCDE", "0123456789ABCDE"),
        # Never nothing at all.
        ("0123456789AB 0123456789AB", "0123456789AB 0123456789AB"),
        ("", ""),
    ],
)
def test_guests_read_names_without_serial_numbers(raw: str, clean: str) -> None:
    """The same rule as the app's own names (HomeBuilder.prettify)."""
    assert clean_name(raw) == clean
    assert guest_name(EntityLabel(raw)) == clean


HUE = DeviceLabel("Hue White 1234", manufacturer="Signify Netherlands B.V.", model="LCA001")


@pytest.mark.parametrize(
    ("name", "typed", "device", "shown"),
    [
        # Until 2026.10 Home Assistant's name is what someone typed, and nothing more.
        ("Bora Bora Lamp", "Bora Bora Lamp", None, "Bora Bora Lamp"),
        ("ROOM_A Lamp 20260101AB", "ROOM_A Lamp 20260101AB", None, "ROOM_A Lamp 20260101AB"),
        # Since then the device's name comes first. Guests read what was typed.
        ("Hue White 1234 Bedside Lamp", "Bedside Lamp", HUE, "Bedside Lamp"),
        (
            "Bora Bora No No Fan",
            "No No Fan",
            DeviceLabel("Fan 0123456789AB", name_by_user="Bora Bora"),
            "No No Fan",
        ),
        # What says only a kind of thing goes with its device's name, if it has one.
        ("Front Door Lock", "Lock", DeviceLabel("Front Door"), "Front Door Lock"),
        ("Island 0123456789AB Left", "Left", DeviceLabel("Island 0123456789AB"), "Island Left"),
        ("Desk 2 Light 1", "Light 1", DeviceLabel("Plug", name_by_user="Desk 2"), "Desk 2 Light 1"),
        ("Hue White 1234 Light", "Light", HUE, "Light"),
        # A name that's stale, or put together some other way, doesn't come back.
        ("Lamp 0123456789AB", "Reading Light", DeviceLabel(name_by_user="Desk"), "Reading Light"),
        # Typed for the device, whose main entity goes by it, and what's its own is tidied.
        ("No No Fan", None, DeviceLabel(name_by_user="No No Fan"), "No No Fan"),
        (
            "Bora Bora 0123456789AB Power",
            None,
            DeviceLabel(name_by_user="Bora Bora"),
            "Bora Bora Power",
        ),
        ("Front Door Front Door Lock", None, DeviceLabel(name_by_user="Front Door"), "Front Door Lock"),
        (
            "Office Ceiling Fan Ceiling Fan Light",
            None,
            DeviceLabel(name_by_user="Office Ceiling Fan"),
            "Office Ceiling Fan Light",
        ),
        ("front door Front Door Lock", None, DeviceLabel(name_by_user="front door"), "front door Lock"),
        # A word has to match whole, and a name that isn't there changes nothing.
        ("Hallway Lamp 0123456789AB", None, DeviceLabel(name_by_user="Hall"), "Hallway Lamp"),
        ("Lamp 0123456789AB", "", DeviceLabel(name_by_user=""), "Lamp"),
        ("Lamp 0123456789AB", " ", DeviceLabel(name_by_user=" "), "Lamp"),
        ("", None, None, ""),
    ],
)
def test_names_someone_typed_stay(
    name: str, typed: str | None, device: DeviceLabel | None, shown: str
) -> None:
    """Only what an integration put in a name is tidied, as in the apps."""
    assert guest_name(EntityLabel(name, typed, device)) == shown


def test_two_in_a_room_say_whose_they_are() -> None:
    """The same name typed twice: each gets its device's, where Home Assistant puts it."""
    left = EntityLabel("Nightstand 0123456789AB Lamp A", "Lamp A", DeviceLabel("Nightstand 0123456789AB"))
    reading = EntityLabel("Hue White 1234 Reading Light", "Reading Light", HUE)
    chair = EntityLabel("Armchair Reading light", "Reading light", DeviceLabel("Armchair"))
    plain = EntityLabel("Reading Light", "Reading Light", DeviceLabel("Desk"))
    made_up = EntityLabel("Reading Light 0123456789AB")
    assert guest_name(reading, [chair, left]) == "Hue White 1234 Reading Light"
    assert guest_name(chair, [left, reading]) == "Armchair Reading light"
    # Home Assistant shows this one's name by itself, so there's nothing to put in front.
    assert guest_name(plain, [reading]) == "Reading Light"
    # Not for one alone, nor for one whose integration happens to call it that.
    assert guest_name(reading, [left, made_up]) == "Reading Light"
    assert guest_name(reading) == "Reading Light"


# --- action translation ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entity_id", "action", "value", "service", "extra", "stored"),
    [
        ("light.a", "turn_on", None, ("light", "turn_on"), {}, None),
        ("light.a", "toggle", None, ("light", "toggle"), {}, None),
        ("light.a", "set_brightness", 40, ("light", "turn_on"), {"brightness_pct": 40}, 40),
        ("light.a", "set_brightness", 0, ("light", "turn_on"), {"brightness_pct": 0}, 0),
        ("switch.a", "turn_off", None, ("switch", "turn_off"), {}, None),
        ("input_boolean.a", "toggle", None, ("input_boolean", "toggle"), {}, None),
        ("fan.a", "set_percentage", 33.4, ("fan", "set_percentage"), {"percentage": 33}, 33),
        ("lock.a", "unlock", None, ("lock", "unlock"), {}, None),
        ("cover.a", "open", None, ("cover", "open_cover"), {}, None),
        ("cover.a", "stop", None, ("cover", "stop_cover"), {}, None),
        ("cover.a", "set_position", 100, ("cover", "set_cover_position"), {"position": 100}, 100),
        ("media_player.a", "play_pause", None, ("media_player", "media_play_pause"), {}, None),
        ("media_player.a", "next", None, ("media_player", "media_next_track"), {}, None),
        ("media_player.a", "previous", None, ("media_player", "media_previous_track"), {}, None),
        ("media_player.a", "set_volume", 25, ("media_player", "volume_set"), {"volume_level": 0.25}, 25),
        ("media_player.a", "mute", True, ("media_player", "volume_mute"), {"is_volume_muted": True}, True),
        ("scene.a", "activate", None, ("scene", "turn_on"), {}, None),
        ("climate.a", "turn_off", None, ("climate", "turn_off"), {}, None),
    ],
)
def test_translate_action(
    entity_id: str,
    action: str,
    value: object,
    service: tuple[str, str],
    extra: dict[str, object],
    stored: object,
) -> None:
    """Every guest action maps onto exactly one whitelisted service call."""
    call = translate_action(entity_id, {}, action, value)
    assert (call.domain, call.service) == service
    assert call.data == {"entity_id": entity_id, **extra}
    assert call.value == stored


@pytest.mark.parametrize(
    ("attributes", "action", "service", "extra"),
    [
        ({"supported_features": TILT_MOTOR}, "open", "open_cover_tilt", {}),
        ({"supported_features": TILT_MOTOR}, "close", "close_cover_tilt", {}),
        ({"supported_features": TILT_MOTOR}, "stop", "stop_cover_tilt", {}),
        # Slats that only take an angle are sent to where they are open or closed.
        ({"supported_features": SET_TILT}, "open", "set_cover_tilt_position", {"tilt_position": 100}),
        ({"supported_features": SET_TILT}, "close", "set_cover_tilt_position", {"tilt_position": 0}),
        (
            {"supported_features": SET_TILT, "open_tilt_position": 50, "closed_tilt_positions": [100, 0]},
            "open",
            "set_cover_tilt_position",
            {"tilt_position": 50},
        ),
        (
            {"supported_features": SET_TILT, "open_tilt_position": 50, "closed_tilt_positions": [100, 0]},
            "close",
            "set_cover_tilt_position",
            {"tilt_position": 100},
        ),
        (
            {"supported_features": SET_TILT, "open_tilt_position": 900, "closed_tilt_positions": ["x", None]},
            "open",
            "set_cover_tilt_position",
            {"tilt_position": 100},
        ),
        (
            {"supported_features": SET_TILT, "open_tilt_position": 900, "closed_tilt_positions": ["x", None]},
            "close",
            "set_cover_tilt_position",
            {"tilt_position": 0},
        ),
        # One that travels is opened and closed as before, whatever its slats can do.
        ({"supported_features": OPEN | CLOSE | STOP | TILT_MOTOR}, "open", "open_cover", {}),
        ({"supported_features": OPEN | CLOSE | STOP | TILT_MOTOR}, "stop", "stop_cover", {}),
        # One that only takes a position is sent to its end.
        ({"supported_features": SET_POSITION}, "open", "set_cover_position", {"position": 100}),
        ({"supported_features": SET_POSITION}, "close", "set_cover_position", {"position": 0}),
        ({"supported_features": OPEN | SET_POSITION}, "open", "open_cover", {}),
    ],
)
def test_translate_cover_moves(
    attributes: dict[str, object], action: str, service: str, extra: dict[str, object]
) -> None:
    """Home Assistant refuses a move a cover doesn't declare, so it gets one it does."""
    call = translate_action("cover.a", attributes, action, "ignored")
    assert (call.domain, call.service) == ("cover", service)
    assert call.data == {"entity_id": "cover.a", **extra}
    assert call.value is None


CLIMATE = {"min_temp": 60, "max_temp": 86, "hvac_modes": ["off", "cool", "fan_only"]}


def test_translate_climate_clamps_temperature() -> None:
    """Temperatures are clamped to min_temp..max_temp."""
    assert translate_action("climate.a", CLIMATE, "set_temperature", 100).data[
        "temperature"
    ] == 86
    assert translate_action("climate.a", CLIMATE, "set_temperature", 10).data[
        "temperature"
    ] == 60
    assert translate_action("climate.a", CLIMATE, "set_temperature", 72.5).data[
        "temperature"
    ] == 72.5


def test_translate_hvac_mode_membership() -> None:
    """Only the entity's own hvac modes are accepted."""
    call = translate_action("climate.a", CLIMATE, "set_hvac_mode", "cool")
    assert call.data == {"entity_id": "climate.a", "hvac_mode": "cool"}
    for bad in ("heat", "", None, 1, ["cool"]):
        with pytest.raises(ActionError) as err:
            translate_action("climate.a", CLIMATE, "set_hvac_mode", bad)
        assert err.value.code == "bad_value"


@pytest.mark.parametrize(
    ("entity_id", "action", "value"),
    [
        ("light.a", "set_brightness", None),
        ("light.a", "set_brightness", 101),
        ("light.a", "set_brightness", -1),
        ("light.a", "set_brightness", "50"),
        ("light.a", "set_brightness", True),
        ("light.a", "set_brightness", math.nan),
        ("light.a", "set_brightness", math.inf),
        ("fan.a", "set_percentage", [50]),
        ("cover.a", "set_position", {"v": 1}),
        ("media_player.a", "set_volume", 150),
        ("media_player.a", "mute", "true"),
        ("media_player.a", "mute", 1),
        ("climate.a", "set_temperature", "72"),
        ("climate.a", "set_temperature", None),
    ],
)
def test_translate_bad_values(entity_id: str, action: str, value: object) -> None:
    """Invalid values are refused with bad_value."""
    with pytest.raises(ActionError) as err:
        translate_action(entity_id, CLIMATE, action, value)
    assert err.value.code == "bad_value"


@pytest.mark.parametrize(
    ("entity_id", "action", "attributes"),
    [
        ("light.a", "unlock", {}),
        ("light.a", "set_brightness", {"supported_color_modes": ["onoff"]}),
        ("lock.a", "open", {}),
        ("lock.a", "toggle", {}),
        ("scene.a", "turn_off", {}),
        ("cover.a", "set_position", {"supported_features": 3}),
        ("alarm_control_panel.a", "alarm_disarm", {}),
        ("script.a", "turn_on", {}),
        ("light.a", None, {}),
        ("light.a", ["turn_on"], {}),
    ],
)
def test_translate_not_allowed(
    entity_id: str, action: object, attributes: dict[str, object]
) -> None:
    """Actions outside the table (or the entity's features) are not allowed."""
    with pytest.raises(ActionError) as err:
        translate_action(entity_id, attributes, action, None)
    assert err.value.code == "not_allowed"


def _covers_home() -> RegistrySnapshot:
    return RegistrySnapshot.build(
        entities=[
            {"entity_id": "cover.blinds", "area_id": "living", "device_class": "shade"},
            {"entity_id": "cover.awning", "area_id": "living"},
            {"entity_id": "cover.garage", "area_id": "garage", "device_class": "garage"},
            {"entity_id": "cover.gate", "device_id": "dev_gate", "device_class": "gate"},
            {"entity_id": "cover.patio", "area_id": "living", "device_class": "door"},
        ],
        devices=[{"id": "dev_gate", "area_id": "drive"}],
        areas={"living": "Living room", "garage": "Garage", "drive": "Drive"},
    )


def test_covers_alone_never_reach_garage_doors_or_gates() -> None:
    """Rule 5: "Blinds & shades" can't open the garage, a gate or a door cover."""
    scope = Scope(
        capabilities=("covers",),
        all_areas=True,
        devices=("dev_gate",),
        entities=("cover.garage", "cover.gate"),  # even listed explicitly
    )
    assert list(resolve_scope(scope, _covers_home())) == ["cover.awning", "cover.blinds"]


@pytest.mark.parametrize(
    ("name", "lets_in"),
    [
        ("Garage Door", True),
        ("Double garage", True),
        ("Driveway Gate", True),
        ("Garage Doors", True),
        ("Garage Window Blinds", False),
        ("Garage Curtain", False),
        ("Investigate", False),
        ("Patio Door", False),  # as likely what hangs in front of it
        ("Living Room", False),
    ],
)
def test_a_cover_without_a_class_goes_by_its_name(name: str, lets_in: bool) -> None:
    """Rule 5: many garage openers don't set a device class. The apps show them as garages too."""
    snapshot = RegistrySnapshot.build(
        entities=[
            {"entity_id": "cover.it", "area_id": "drive", "name": name},
            {"entity_id": "cover.all", "area_id": "drive", "members": ("cover.it",)},
        ],
        areas={"drive": "Drive"},
    )
    covers = Scope(capabilities=("covers",), all_areas=True, entities=("cover.it",))
    assert list(resolve_scope(covers, snapshot)) == ([] if lets_in else ["cover.all", "cover.it"])
    both = Scope(capabilities=("covers", "locks"), all_areas=True)
    assert list(resolve_scope(both, snapshot)) == ["cover.all", "cover.it"]


def test_a_device_class_says_more_than_a_name() -> None:
    """The owner can say what a cover is, whatever it's called."""
    snapshot = RegistrySnapshot.build(
        entities=[
            {"entity_id": "cover.a", "area_id": "x", "name": "Garage", "device_class": "shade"},
        ],
    )
    assert list(resolve_scope(Scope(capabilities=("covers",), all_areas=True), snapshot)) == ["cover.a"]


def test_locks_grant_access_covers() -> None:
    """With locks too, garage doors, gates and door covers resolve."""
    scope = Scope(capabilities=("covers", "locks"), all_areas=True)
    assert list(resolve_scope(scope, _covers_home())) == [
        "cover.awning",
        "cover.blinds",
        "cover.garage",
        "cover.gate",
        "cover.patio",
    ]


def test_essentials_preset_has_no_way_in() -> None:
    """The "Guest essentials" preset reaches blinds but no garage door, gate or door."""
    essentials = next(p for p in PRESETS if p["id"] == "essentials")
    scope = Scope.from_dict(
        {
            "capabilities": essentials["capabilities"],
            "all_areas": essentials["all_areas"],
        }
    )
    resolved = resolve_scope(scope, _covers_home())
    assert "cover.garage" not in resolved
    assert "cover.gate" not in resolved
    assert "cover.patio" not in resolved
    assert "cover.blinds" in resolved
    assert "garage doors or gates" in str(essentials["description"])


def _scenes_home() -> RegistrySnapshot:
    return RegistrySnapshot.build(
        entities=[
            {"entity_id": "light.living", "area_id": "living"},
            {"entity_id": "light.office", "area_id": "office"},
            {"entity_id": "light.hidden_member", "area_id": "living", "hidden": True},
            {"entity_id": "lock.front", "area_id": "hall"},
            {"entity_id": "cover.garage", "area_id": "garage", "device_class": "garage"},
            {"entity_id": "cover.blinds", "area_id": "living", "device_class": "shade"},
            {"entity_id": "alarm_control_panel.home", "area_id": "hall"},
            {
                "entity_id": "scene.movie",
                "area_id": "living",
                "members": ("light.living", "cover.blinds"),
            },
            {
                "entity_id": "scene.arrive",
                "area_id": "living",
                "members": ("light.living", "lock.front"),
            },
            {
                "entity_id": "scene.away",
                "area_id": "living",
                "members": ("light.living", "alarm_control_panel.home"),
            },
            {
                "entity_id": "scene.garage",
                "area_id": "living",
                "members": ("light.living", "cover.garage"),
            },
            {
                "entity_id": "light.everywhere",
                "area_id": "living",
                "members": ("light.living", "light.office"),
            },
            {
                "entity_id": "light.living_group",
                "area_id": "living",
                "members": ("light.living", "light.hidden_member"),
            },
        ],
        areas={"living": "Living", "office": "Office", "hall": "Hall", "garage": "Garage"},
    )


def test_scenes_never_reach_past_the_pass() -> None:
    """Rule 6: a scene that unlocks, disarms or opens the garage needs those rights itself."""
    scope = Scope(capabilities=("lights", "covers", "scenes"), areas=("living",))
    resolved = resolve_scope(scope, _scenes_home())
    assert "scene.movie" in resolved
    assert "scene.arrive" not in resolved  # a lock, without "locks"
    assert "scene.away" not in resolved  # alarm panels are never in scope
    assert "scene.garage" not in resolved  # an access cover, without "locks"


def test_groups_stay_inside_the_granted_areas() -> None:
    """Rule 6: a light group in a granted room can't switch lights in other rooms."""
    scope = Scope(capabilities=("lights",), areas=("living",))
    resolved = resolve_scope(scope, _scenes_home())
    assert "light.everywhere" not in resolved
    # Hidden members (grouped lights are often hidden) still count as in the room.
    assert "light.living_group" in resolved
    assert "light.everywhere" in resolve_scope(
        Scope(capabilities=("lights",), all_areas=True), _scenes_home()
    )


def test_explicit_groups_keep_their_members_rooms_but_not_their_rights() -> None:
    """Listed explicitly, a group may reach other rooms; members still need the capability."""
    snapshot = _scenes_home()
    listed = Scope(capabilities=("lights",), entities=("light.everywhere",))
    assert "light.everywhere" in resolve_scope(listed, snapshot)
    excluded = Scope(
        capabilities=("lights",),
        entities=("light.everywhere",),
        exclude=("light.office",),
    )
    assert "light.everywhere" not in resolve_scope(excluded, snapshot)
    scene = Scope(capabilities=("lights", "scenes"), entities=("scene.arrive",))
    assert resolve_scope(scene, snapshot) == {}


def _nested_home() -> RegistrySnapshot:
    """Groups inside groups, a scene naming a group, a cycle and a vendor scene."""
    return RegistrySnapshot.build(
        entities=[
            {"entity_id": "light.living", "area_id": "living"},
            {"entity_id": "light.office", "area_id": "office"},
            {"entity_id": "cover.blinds", "area_id": "living", "device_class": "shade"},
            {"entity_id": "cover.garage", "area_id": "garage", "device_class": "garage"},
            # A cover group has no device class of its own.
            {
                "entity_id": "cover.garage_doors",
                "area_id": "living",
                "members": ("cover.garage",),
            },
            {
                "entity_id": "cover.all_covers",
                "area_id": "living",
                "members": ("cover.blinds", "cover.garage_doors"),
            },
            {
                "entity_id": "light.upstairs",
                "area_id": "living",
                "members": ("light.living", "light.office"),
            },
            {
                "entity_id": "light.house",
                "area_id": "living",
                "members": ("light.upstairs",),
            },
            {
                "entity_id": "light.loop_a",
                "area_id": "living",
                "members": ("light.loop_b", "light.living"),
            },
            {"entity_id": "light.loop_b", "area_id": "living", "members": ("light.loop_a",)},
            {
                "entity_id": "scene.evening",
                "area_id": "living",
                "members": ("light.living", "cover.all_covers"),
            },
            {
                "entity_id": "scene.stale",
                "area_id": "living",
                "members": ("light.living", "light.removed"),
            },
            {"entity_id": "scene.vendor", "area_id": "living"},
        ],
        areas={"living": "Living", "office": "Office", "garage": "Garage"},
    )


@pytest.mark.parametrize("entity_id", ["cover.garage_doors", "cover.all_covers", "scene.evening"])
def test_a_garage_door_stays_shut_however_deep_the_group(entity_id: str) -> None:
    """Rules 5 and 6: the group, the group of groups and the scene all reach the garage."""
    caps = ("lights", "covers", "scenes")
    snapshot = _nested_home()
    everywhere = resolve_scope(Scope(capabilities=caps, all_areas=True), snapshot)
    assert entity_id not in everywhere
    assert "cover.blinds" in everywhere
    assert resolve_scope(Scope(capabilities=caps, entities=(entity_id,)), snapshot) == {}
    with_locks = Scope(capabilities=(*caps, "locks"), all_areas=True)
    assert entity_id in resolve_scope(with_locks, snapshot)


def test_nested_light_groups_stay_inside_the_granted_areas() -> None:
    """Rule 6: a group of groups in a granted room can't reach another room's lights."""
    snapshot = _nested_home()
    living = resolve_scope(Scope(capabilities=("lights",), areas=("living",)), snapshot)
    assert "light.house" not in living
    listed = Scope(capabilities=("lights",), entities=("light.house",))
    assert "light.house" in resolve_scope(listed, snapshot)
    without_office = Scope(
        capabilities=("lights",), entities=("light.house",), exclude=("light.office",)
    )
    assert resolve_scope(without_office, snapshot) == {}


def test_groups_that_contain_each_other_resolve() -> None:
    """A cycle ends, and doesn't hide the members around it."""
    living = resolve_scope(Scope(capabilities=("lights",), areas=("living",)), _nested_home())
    assert {"light.loop_a", "light.loop_b"} <= living.keys()


def test_unknown_members_are_refused() -> None:
    """A member Home Assistant knows nothing about could be anything."""
    snapshot = _nested_home()
    caps = ("lights", "scenes")
    assert "scene.stale" not in resolve_scope(Scope(capabilities=caps, all_areas=True), snapshot)
    assert resolve_scope(Scope(capabilities=caps, entities=("scene.stale",)), snapshot) == {}


def test_scenes_that_hide_what_they_change_need_to_be_picked() -> None:
    """A vendor scene without a member list never comes along with a room or the whole home."""
    snapshot = _nested_home()
    for scope in (
        Scope(capabilities=("scenes",), areas=("living",)),
        Scope(capabilities=("scenes",), all_areas=True),
    ):
        assert "scene.vendor" not in resolve_scope(scope, snapshot)
    picked = Scope(capabilities=("scenes",), entities=("scene.vendor",))
    assert resolve_scope(picked, snapshot) == {"scene.vendor": "living"}


def test_a_group_that_lists_no_members_is_left_out() -> None:
    """An unavailable group could hold anything, picked or not, and inside others too."""
    snapshot = RegistrySnapshot.build(
        entities=[
            {"entity_id": "light.group", "area_id": "living", "is_group": True},
            {"entity_id": "light.outer", "area_id": "living", "members": ("light.group",)},
            {"entity_id": "light.lamp", "area_id": "living"},
        ],
        areas={"living": "Living"},
    )
    for scope in (
        Scope(capabilities=("lights",), areas=("living",)),
        Scope(capabilities=("lights",), entities=("light.group", "light.outer", "light.lamp")),
    ):
        assert resolve_scope(scope, snapshot) == {"light.lamp": "living"}
