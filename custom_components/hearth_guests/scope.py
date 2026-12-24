"""Scope model, scope resolution and guest action translation.

Pure Python, no Home Assistant imports: everything here works on plain snapshots of the
entity / device / area registries and on plain state attribute mappings, so it can be unit
tested anywhere. See API.md, "Scope" and "GuestEntity".
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import math
import re
import string
from typing import Any

from .const import (
    ACCESS_COVER_CLASSES,
    CAPABILITIES,
    CAPABILITY_DOMAINS,
    DOMAIN_ACTIONS,
    SUPPORTED_DOMAINS,
)

MAX_SCOPE_ITEMS = 2000
MAX_ID_LENGTH = 255

# Feature bits used to hide actions an entity cannot perform (mirrors HA's IntFlags).
_LIGHT_NON_DIMMABLE_MODES = frozenset({"onoff", "unknown"})
_FAN_SET_SPEED = 1
_CLIMATE_TARGET_TEMPERATURE = 1
_CLIMATE_TURN_OFF = 128
_CLIMATE_TURN_ON = 256
_COVER_OPEN = 1
_COVER_CLOSE = 2
_COVER_SET_POSITION = 4
_COVER_STOP = 8
_COVER_OPEN_TILT = 16
_COVER_CLOSE_TILT = 32
_COVER_STOP_TILT = 64
_COVER_SET_TILT_POSITION = 128
_MEDIA_PAUSE = 1
_MEDIA_VOLUME_SET = 4
_MEDIA_VOLUME_MUTE = 8
_MEDIA_PREVIOUS = 16
_MEDIA_NEXT = 32
_MEDIA_TURN_ON = 128
_MEDIA_TURN_OFF = 256
_MEDIA_PLAY = 16384

# action -> required feature bits (any of), per domain. Actions not listed are always offered.
_ACTION_FEATURES: dict[str, dict[str, int]] = {
    "fan": {"set_percentage": _FAN_SET_SPEED},
    "climate": {
        "set_temperature": _CLIMATE_TARGET_TEMPERATURE,
        "turn_on": _CLIMATE_TURN_ON,
        "turn_off": _CLIMATE_TURN_OFF,
    },
    "cover": {
        "open": _COVER_OPEN | _COVER_SET_POSITION,
        "close": _COVER_CLOSE | _COVER_SET_POSITION,
        "stop": _COVER_STOP,
        "set_position": _COVER_SET_POSITION,
    },
    "media_player": {
        "turn_on": _MEDIA_TURN_ON,
        "turn_off": _MEDIA_TURN_OFF,
        "play_pause": _MEDIA_PAUSE | _MEDIA_PLAY,
        "next": _MEDIA_NEXT,
        "previous": _MEDIA_PREVIOUS,
        "set_volume": _MEDIA_VOLUME_SET,
        "mute": _MEDIA_VOLUME_MUTE,
    },
}

# The same for a cover that only turns its slats (only_tilts).
_TILT_FEATURES: dict[str, int] = {
    "open": _COVER_OPEN_TILT | _COVER_SET_TILT_POSITION,
    "close": _COVER_CLOSE_TILT | _COVER_SET_TILT_POSITION,
    "stop": _COVER_STOP_TILT,
    "set_position": 0,
}


def _with_plurals(words: str) -> frozenset[str]:
    return frozenset(form for word in words.split() for form in (word, f"{word}s"))


# What a cover without a device class is called when it lets someone in, and what hangs in front of
# one ("Garage Window Blinds").
_ACCESS_WORDS = _with_plurals("garage gate")
_SHADE_WORDS = _with_plurals("window shade blind curtain awning shutter screen")


class ScopeError(ValueError):
    """Raised for a malformed scope."""


class ActionError(Exception):
    """Raised when a guest action is refused. `code` is the API error string."""

    def __init__(self, code: str, message: str = "") -> None:
        """Initialize with an API error code: not_allowed or bad_value."""
        super().__init__(message or code)
        self.code = code


def split_entity_id(entity_id: str) -> tuple[str, str]:
    """Split an entity id into (domain, object_id)."""
    domain, _, object_id = entity_id.partition(".")
    return domain, object_id


def _valid_entity_id(entity_id: str) -> bool:
    domain, object_id = split_entity_id(entity_id)
    return bool(domain) and bool(object_id) and len(entity_id) <= MAX_ID_LENGTH


def _str_list(data: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """Read an optional list of non-empty strings, de-duplicated, order preserved."""
    raw = data.get(key, [])
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple):
        raise ScopeError(f"{key} must be a list")
    if len(raw) > MAX_SCOPE_ITEMS:
        raise ScopeError(f"{key} has too many items")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item or len(item) > MAX_ID_LENGTH:
            raise ScopeError(f"{key} must contain non-empty strings")
        if item not in out:
            out.append(item)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class Scope:
    """What a pass may see and control (API.md, "Scope")."""

    capabilities: tuple[str, ...] = ()
    all_areas: bool = False
    areas: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Any) -> Scope:
        """Validate and build a scope from a JSON-like dict. Unknown keys are ignored."""
        if not isinstance(data, Mapping):
            raise ScopeError("scope must be an object")
        capabilities = _str_list(data, "capabilities")
        unknown = [cap for cap in capabilities if cap not in CAPABILITIES]
        if unknown:
            raise ScopeError(f"unknown capabilities: {', '.join(unknown)}")
        all_areas = data.get("all_areas", False)
        if not isinstance(all_areas, bool):
            raise ScopeError("all_areas must be a boolean")
        entities = _str_list(data, "entities")
        exclude = _str_list(data, "exclude")
        for entity_id in (*entities, *exclude):
            if not _valid_entity_id(entity_id):
                raise ScopeError(f"invalid entity id: {entity_id}")
        return cls(
            capabilities=capabilities,
            all_areas=all_areas,
            areas=_str_list(data, "areas"),
            devices=_str_list(data, "devices"),
            entities=entities,
            exclude=exclude,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the API / storage form."""
        return {
            "capabilities": list(self.capabilities),
            "all_areas": self.all_areas,
            "areas": list(self.areas),
            "devices": list(self.devices),
            "entities": list(self.entities),
            "exclude": list(self.exclude),
        }

    @property
    def domains(self) -> frozenset[str]:
        """Domains enabled by this scope's capabilities."""
        return frozenset(
            domain for cap in self.capabilities for domain in CAPABILITY_DOMAINS[cap]
        )


@dataclass(frozen=True, slots=True)
class EntityRecord:
    """The registry facts scope resolution needs about one entity."""

    entity_id: str
    area_id: str | None = None
    device_id: str | None = None
    disabled: bool = False
    hidden: bool = False
    entity_category: str | None = None
    # The effective device class (the user's override, else the integration's, else the
    # state's). Used to keep garage doors and gates out of "covers" (rule 5).
    device_class: str | None = None
    # What a scene or group controls: its state's `entity_id` attribute (rule 6). Empty for
    # anything else, for scenes that don't list it (many vendor scenes), and for a group that
    # is unavailable.
    members: tuple[str, ...] = ()
    # What it's called, for a cover that has no device class (rule 5).
    name: str = ""
    # Made by Home Assistant's group integration, so it has members even when it lists none.
    is_group: bool = False

    @property
    def domain(self) -> str:
        """Entity domain."""
        return split_entity_id(self.entity_id)[0]

    @property
    def is_access_cover(self) -> bool:
        """A garage door, gate or door cover: opening it lets someone in.

        Many garage openers don't set a device class. Then the name has to say it, as in the apps.
        """
        if self.domain != "cover":
            return False
        if self.device_class:
            return self.device_class in ACCESS_COVER_CLASSES
        words = set(_words_of(self.name))
        return not words.isdisjoint(_ACCESS_WORDS) and words.isdisjoint(_SHADE_WORDS)


@dataclass(slots=True)
class RegistrySnapshot:
    """A plain snapshot of the entity, device and area registries.

    Entities that only exist in the state machine (no registry entry) are included as
    records without area or device, so they can still be listed explicitly.
    """

    entities: dict[str, EntityRecord] = field(default_factory=dict)
    device_areas: dict[str, str | None] = field(default_factory=dict)
    area_names: dict[str, str] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        entities: Iterable[EntityRecord | Mapping[str, Any]],
        devices: Iterable[Mapping[str, Any]] = (),
        areas: Mapping[str, str] | None = None,
    ) -> RegistrySnapshot:
        """Build from plain records: entities, devices {id, area_id}, areas {id: name}."""
        records: dict[str, EntityRecord] = {}
        for item in entities:
            record = item if isinstance(item, EntityRecord) else EntityRecord(**item)
            records[record.entity_id] = record
        return cls(
            entities=records,
            device_areas={d["id"]: d.get("area_id") for d in devices},
            area_names=dict(areas or {}),
        )

    def area_of(self, record: EntityRecord) -> str | None:
        """An entity's area: its own, or else its device's."""
        if record.area_id:
            return record.area_id
        if record.device_id:
            return self.device_areas.get(record.device_id)
        return None


def resolve_scope(scope: Scope, snapshot: RegistrySnapshot) -> dict[str, str | None]:
    """Resolve a scope to {entity_id: area_id}, sorted by entity id (API.md rules 1-6)."""
    domains = scope.domains
    grants_entry = "locks" in scope.capabilities
    explicit = set(scope.entities)
    devices = set(scope.devices)
    areas = set(scope.areas)
    excluded = set(scope.exclude)
    resolved: dict[str, str | None] = {}

    for record in snapshot.entities.values():
        entity_id = record.entity_id
        if entity_id in excluded or record.domain not in domains:
            continue  # Rules 3 and 4.
        if record.is_access_cover and not grants_entry:
            continue  # Rule 5, explicit entities included.
        area_id = snapshot.area_of(record)
        if entity_id in explicit:
            resolved[entity_id] = area_id
            continue
        # Rule 2: expansion skips disabled, hidden, categorized and unsupported entities.
        if (
            record.disabled
            or record.hidden
            or record.entity_category is not None
            or record.domain not in SUPPORTED_DOMAINS
        ):
            continue
        if (record.device_id is not None and record.device_id in devices) or (
            area_id is not None and (scope.all_areas or area_id in areas)
        ):
            resolved[entity_id] = area_id

    # Rule 6: a scene or group acts on its members, and Home Assistant forwards a call through
    # groups inside groups, so every entity reached that way must be one the pass could reach.
    def member_allowed(record: EntityRecord, via_expansion: bool) -> bool:
        if record.entity_id in excluded:
            return False
        if record.domain not in domains:
            return False  # Includes locks without `locks` and every alarm panel.
        if record.is_access_cover and not grants_entry:
            return False  # Rule 5.
        if not via_expansion:
            return True  # Listed explicitly: the owner chose it, wherever its members are.
        member_area = snapshot.area_of(record)
        return (
            record.entity_id in explicit
            or (record.device_id is not None and record.device_id in devices)
            or scope.all_areas
            or (member_area is not None and member_area in areas)
        )

    def reach_allowed(root: str) -> bool:
        via_expansion = root not in explicit
        seen = {root}
        queue = [root]
        while queue:
            record = snapshot.entities.get(queue.pop())
            if record is None:
                return False  # Nothing is known about it: it could be anything.
            if record.entity_id != root and not member_allowed(record, via_expansion):
                return False
            if via_expansion and record.domain == "scene" and not record.members:
                return False  # A scene that doesn't say what it changes can't be checked.
            if record.is_group and not record.members:
                return False  # Unavailable: its members are only known again once it's back.
            for member in record.members:
                if member not in seen:
                    seen.add(member)
                    queue.append(member)
        return True

    for entity_id in list(resolved):
        if not reach_allowed(entity_id):
            del resolved[entity_id]

    return dict(sorted(resolved.items()))


def _features(attributes: Mapping[str, Any]) -> int | None:
    """An entity's supported features, or None when it doesn't say."""
    features = attributes.get("supported_features")
    if not isinstance(features, int) or isinstance(features, bool):
        return None
    return int(features)


def only_tilts(domain: str, attributes: Mapping[str, Any]) -> bool:
    """True for a cover that turns its slats but doesn't travel (a blind tilt motor).

    Open, close and stop mean its slats, as in the apps.
    """
    features = _features(attributes) if domain == "cover" else None
    if not features or features & (_COVER_OPEN | _COVER_CLOSE | _COVER_SET_POSITION):
        return False
    return bool(
        features & (_COVER_OPEN_TILT | _COVER_CLOSE_TILT | _COVER_SET_TILT_POSITION)
    )


def entity_actions(domain: str, attributes: Mapping[str, Any]) -> list[str]:
    """Actions offered for an entity, hiding ones its supported features rule out."""
    actions = list(DOMAIN_ACTIONS.get(domain, ()))
    if domain == "light":
        modes = attributes.get("supported_color_modes")
        if (
            isinstance(modes, list | tuple | set | frozenset)
            and modes
            and all(str(mode) in _LIGHT_NON_DIMMABLE_MODES for mode in modes)
        ):
            actions.remove("set_brightness")
        return actions
    features = _features(attributes)
    required = (
        _TILT_FEATURES if only_tilts(domain, attributes) else _ACTION_FEATURES.get(domain)
    )
    if not required or features is None:
        return actions
    return [a for a in actions if a not in required or features & required[a]]


# --- GuestEntity -------------------------------------------------------------------------

_PASSTHROUGH_NUMBERS = (
    "current_temperature",
    "temperature",
    "target_temp_low",
    "target_temp_high",
    "min_temp",
    "max_temp",
    "target_temp_step",
    "percentage",
    "current_position",
)
_PASSTHROUGH_STRINGS = ("hvac_action", "media_title", "media_artist", "icon")

_HEX_CHARACTERS = frozenset("0123456789ABCDEF")
_SERIAL_CHARACTERS = _HEX_CHARACTERS | frozenset(string.ascii_uppercase)
_WORDS = re.compile(r"[^\W\d_]+|\d+")

# The words that go into _says_enough, the same in the apps (home-builder.ts, TypedNames.kt).
NAME_WORDS = {
    # Say where on a device, or which part of it.
    "places": frozenset(
        "high medium low main left right middle center centre top bottom upper lower front back "
        "rear side inside outside power status state channel output input relay on off zone port "
        "gang station usb".split()
    ),
    # Say what kind of thing it is, and not which one.
    "kinds": frozenset(
        "light lights switch outlet fan thermostat water heater humidifier cover door lock valve "
        "player tv speaker camera robot alarm siren sensor car printer lamp lamps bulb bulbs plug "
        "socket strip dimmer blind blinds shade shades curtain curtains window ac remote button "
        "motion contact presence occupancy temperature humidity battery".split()
    ),
    # What a device is called that other things hang on, and what those are.
    "fittings": frozenset(
        "plug outlet socket switch dimmer relay strip module adapter bulb smart power wall mini "
        "dual".split()
    ),
    "onFittings": frozenset(
        "fan light lights lamp lamps heater humidifier tv speaker printer camera ac".split()
    ),
    # What product names begin with when that isn't the maker's own name.
    "brands": frozenset(
        "philips hue tradfri kasa tapo echo nest homepod caseta bravia webos wemo chromecast "
        "roomba myq".split()
    ),
}
# "(Den)", "& Den", "By the Window", but not "In-Law Suite".
_REST_OF_PHRASE = re.compile(
    r"\s*[(\[{&+/,]|(in|of|by|at|to|for|from|and|with)\s", re.IGNORECASE
)
# Which one of several, and no model number: "2", "1st".
_COUNT = re.compile(r"\d{1,2}(st|nd|rd|th)?", re.IGNORECASE)


def _finite(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def guest_attributes(
    domain: str, attributes: Mapping[str, Any], temperature_unit: str | None
) -> dict[str, Any]:
    """Whitelist and convert state attributes for guests (API.md, "GuestEntity")."""
    out: dict[str, Any] = {}
    if domain == "light":
        brightness = _finite(attributes.get("brightness"))
        if brightness is not None:
            out["brightness_pct"] = max(0, min(100, round(brightness / 255 * 100)))
    for key in _PASSTHROUGH_NUMBERS:
        value = _finite(attributes.get(key))
        if value is not None:
            out[key] = value
    for key in _PASSTHROUGH_STRINGS:
        value = attributes.get(key)
        if value is not None:
            out[key] = str(value)
    modes = attributes.get("hvac_modes")
    if isinstance(modes, list | tuple):
        out["hvac_modes"] = [str(mode) for mode in modes]
    volume = _finite(attributes.get("volume_level"))
    if volume is not None:
        out["volume_level"] = max(0, min(100, round(volume * 100)))
    muted = attributes.get("is_volume_muted")
    if isinstance(muted, bool):
        out["is_volume_muted"] = muted
    if domain == "climate" and temperature_unit:
        out["temperature_unit"] = temperature_unit
    return out


def _closed_tilts(attributes: Mapping[str, Any]) -> list[int]:
    """The angles at which slats let nothing through: 0, and for some the other end too."""
    raw = attributes.get("closed_tilt_positions")
    found = [_finite(v) for v in raw] if isinstance(raw, list | tuple) else []
    return [round(v) for v in found if v is not None and 0 <= v <= 100] or [0]


def _open_tilt(attributes: Mapping[str, Any]) -> int:
    """The angle at which slats are open: 100, unless the cover says it's another."""
    angle = _finite(attributes.get("open_tilt_position"))
    return round(angle) if angle is not None and 0 <= angle <= 100 else 100


def guest_state(domain: str, state: str, attributes: Mapping[str, Any]) -> str:
    """The state guests see: Home Assistant's own.

    A cover that only turns its slats can leave its state unknown and say how they lie: then
    that is what it is, open or closed.
    """
    if state == "unknown" and only_tilts(domain, attributes):
        angle = _finite(attributes.get("current_tilt_position"))
        if angle is not None:
            return "closed" if int(angle) in _closed_tilts(attributes) else "open"
    return state


def _is_serial(word: str) -> bool:
    """True for "0123456789AB" or "0123456789ABCDE": hex from 8 characters, or letters and digits."""
    if len(word) < 8 or not _SERIAL_CHARACTERS.issuperset(word):
        return False
    digits = sum(char.isdigit() for char in word)
    if digits and _HEX_CHARACTERS.issuperset(word):
        return True
    return len(word) >= 10 and digits >= 3 and len(word) - digits >= 2


def _once_each(words: list[str]) -> list[str]:
    """Without a phrase that directly repeats: "Front Door Front Door Lock" is "Front Door Lock"."""
    folded = [word.casefold() for word in words]
    for size in range(1, len(words) // 2 + 1):
        for start in range(len(words) - 2 * size + 1):
            middle, end = start + size, start + 2 * size
            if folded[start:middle] == folded[middle:end]:
                return _once_each(words[:middle] + words[end:])
    return words


def _tidy(name: str) -> list[str]:
    """The words of a name an integration put together, without serial numbers and repeats."""
    words = [word for word in name.replace("_", " ").split() if not _is_serial(word)]
    return _once_each(words)


def clean_name(name: str) -> str:
    """The name as the owner's app shows it (HomeBuilder.prettify), for guests to read.

    Integrations bake serial numbers and MAC addresses into names, which a guest shouldn't see.
    """
    if " " not in name and "_" not in name:
        return name
    return " ".join(_tidy(name)) or name


def _overlap(left: list[str], right: list[str]) -> int:
    """How many words `right` starts with that `left` already ends with."""
    ends, starts = [w.casefold() for w in left], [w.casefold() for w in right]
    for size in range(min(len(left), len(right)), 0, -1):
        if ends[-size:] == starts[:size]:
            return size
    return 0


@dataclass(frozen=True, slots=True)
class DeviceLabel:
    """What a device is called, by its integration and by someone, and what was bought."""

    name: str | None = None
    name_by_user: str | None = None
    manufacturer: str | None = None
    model: str | None = None


@dataclass(frozen=True, slots=True)
class EntityLabel:
    """What an entity is called: by Home Assistant (friendly_name), by someone, if anyone, and by
    its integration (original_name)."""

    name: str
    typed: str | None = None
    device: DeviceLabel | None = None
    original: str | None = None


def _words_of(name: str) -> list[str]:
    """Its words and its numbers, each by itself: "H2C light" is h, 2, c and light. A sign such as
    "½" is neither."""
    return [w for w in _WORDS.findall(name.casefold()) if w.isalpha() or w.isdecimal()]


def _ends_with(name: str, end: str) -> bool:
    """Whether a name ends with another as whole words."""
    rest, tail = name[: -len(end)], name[-len(end) :]
    return tail.casefold() == end.casefold() and (not rest or rest[-1] in " -:")


def _says_enough(name: str, front: str, bought: DeviceLabel | None) -> bool:
    """Whether a name says which thing it is without its device's, `front`.

    A number or a letter never does ("2"). A place on it ("Left"), a kind of thing ("Lock", "Wall
    Switch") and the rest of a phrase ("(Den)") don't either, except on a device that says less: one
    that goes by what was `bought` ("Hue White 1234"), or a plug or a switch with the thing on it.
    """
    every = _words_of(re.sub("a/c", "AC", name, flags=re.IGNORECASE))
    words = [word for word in every if not word[0].isdigit()]
    telling = [word for word in words if not re.fullmatch(r"[a-z]", word)]
    if every and not telling and len(words) < 2:
        return False
    # "Smart Lock" says as much as "Lock", and "Motion Sensor" as "Motion".
    kind = [word for word in telling if word != "smart"]
    if len(kind) == 2 and kind[1] == "sensor":
        kind = kind[:1]
    one = kind[0] if len(kind) == 1 else ""
    vague = (
        one in NAME_WORDS["kinds"]
        or NAME_WORDS["places"].issuperset(kind)
        or NAME_WORDS["fittings"].issuperset(kind)
    )
    if not vague and not _REST_OF_PHRASE.match(name):
        return True
    if bought is not None and _is_product(bought, front):
        return True
    device = {word for word in _words_of(front) if not word[0].isdigit()}
    return one in NAME_WORDS["onFittings"] and bool(device) and device <= NAME_WORDS["fittings"]


def _is_product(device: DeviceLabel, name: str) -> bool:
    """Whether a device goes by what was bought ("LG webOS TV", "ZEN72"), and not by what it is in
    this home ("Bedroom 2")."""
    words = _words_of(name)
    if not words:
        return False
    return (
        words[0] in NAME_WORDS["brands"]
        or words[:1] == _words_of(device.manufacturer or "")[:1]
        or set(words) <= set(_words_of(device.model or ""))
        or any(
            any(char.isdigit() for char in code) and not _COUNT.fullmatch(code)
            for code in re.findall(r"[^\W_]+", name)
        )
    )


def _joined(device: str, own: str) -> str:
    """The device's name, then the entity's as it is. Words both have are said once: "Front Door"
    and "Door Lock", "Fan Bathroom" and "Fan"."""
    if any(char.isalpha() for char in own):
        front, words = device.split(" "), own.split(" ")
        if shared := _overlap(front, words):
            return " ".join([*front[:-shared], own])
        folded, own_folded = [w.casefold() for w in front], [w.casefold() for w in words]
        size = len(words)
        within = any(folded[i : i + size] == own_folded for i in range(len(front) - size + 1))
        if within and (size > 1 or own_folded[0] in NAME_WORDS["kinds"]):
            return device
    return f"{device} {own}"


def _typed_name(label: EntityLabel) -> tuple[str, str | None] | None:
    """What someone typed for an entity, to show by itself and with its device's name.

    None when nobody typed one. The second is None unless Home Assistant puts the device's name
    in front. It does since 2026.11, and what people had typed before lost it if they began with
    it: "Front Door Lock" on "Front Door" is kept as "Lock". So the first is as it was typed, except
    where that doesn't say enough without the device's (_says_enough).

    Two that look typed or don't: the device's own name typed for the entity too, of which nothing
    is kept, and what Home Assistant saves of an integration's name when someone renames the device
    ("USB Ports" of "Power Strip USB Ports").
    """
    typed, device = label.typed, label.device
    if typed is None:
        return None
    called = (device.name_by_user or device.name) if device else None
    if not typed.strip():
        return (called, None) if called and label.name == called else None
    if device is None or not called or label.name != f"{called} {typed}":
        return typed, None
    if device.name_by_user and _ends_with(label.original or "", typed):
        return None
    front = called if device.name_by_user else clean_name(called)
    whole = _joined(front, typed)
    enough = _says_enough(typed, front, None if device.name_by_user else device)
    return (typed if enough else whole), whole


def guest_name(label: EntityLabel, beside: Iterable[EntityLabel] = ()) -> str:
    """An entity's name for guests to read, as the owner's apps show it (HomeBuilder).

    What someone typed is shown just as they typed it, and what an integration put together is
    tidied. `beside` is what else the pass has in the same room: two that someone called the
    same say whose they are, where that tells them apart.
    """
    typed = _typed_name(label)
    if typed is not None:
        name, whole = typed
        if whole is not None and whole != name:
            alike = (
                other[1] or other[0]
                for other in map(_typed_name, beside)
                if other and other[0].casefold() == name.casefold()
            )
            if any(other.casefold() != whole.casefold() for other in alike):
                return whole
        return name
    called = label.device.name_by_user if label.device else None
    if label.name == called:
        return label.name
    words, head = label.name.split(), (called or "").split()
    if not head or words[: len(head)] != head:
        return clean_name(label.name)
    # Where the two meet, words both have are said once: "Front Door" and "Front Door Lock".
    rest = _tidy(" ".join(words[len(head) :]))
    return " ".join(head + rest[_overlap(head, rest) :])


def guest_entity(
    entity_id: str,
    *,
    name: str,
    state: str,
    attributes: Mapping[str, Any],
    area_id: str | None,
    temperature_unit: str | None = None,
) -> dict[str, Any]:
    """Build the GuestEntity dict for one entity. `name` is what guests read (guest_name)."""
    domain = split_entity_id(entity_id)[0]
    return {
        "entity_id": entity_id,
        "name": name,
        "domain": domain,
        "area_id": area_id,
        "state": guest_state(domain, state, attributes),
        "attributes": guest_attributes(domain, attributes, temperature_unit),
        "actions": entity_actions(domain, attributes),
    }


# --- Action translation ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ServiceCall:
    """A whitelisted Home Assistant service call produced from a guest action."""

    domain: str
    service: str
    data: dict[str, Any]
    value: Any = None  # The validated value, for activity and bus events.


def _number(value: Any) -> float:
    number = _finite(value)
    if number is None:
        raise ActionError("bad_value", "value must be a number")
    try:
        return float(number)
    except OverflowError:
        raise ActionError("bad_value", "value is out of range") from None


def _percent(value: Any) -> int:
    number = _number(value)
    if not 0 <= number <= 100:
        raise ActionError("bad_value", "value must be between 0 and 100")
    return round(number)


# (domain, action) -> service name for actions without a value.
_SIMPLE_SERVICES: dict[tuple[str, str], str] = {
    **{
        (domain, action): action
        for domain in ("light", "switch", "input_boolean", "fan")
        for action in ("turn_on", "turn_off", "toggle")
    },
    ("climate", "turn_on"): "turn_on",
    ("climate", "turn_off"): "turn_off",
    ("lock", "lock"): "lock",
    ("lock", "unlock"): "unlock",
    ("media_player", "turn_on"): "turn_on",
    ("media_player", "turn_off"): "turn_off",
    ("media_player", "play_pause"): "media_play_pause",
    ("media_player", "next"): "media_next_track",
    ("media_player", "previous"): "media_previous_track",
    ("scene", "activate"): "turn_on",
}


def _cover_call(
    target: dict[str, Any], action: str, attributes: Mapping[str, Any]
) -> ServiceCall:
    """Open, close or stop a cover by a service it has.

    Home Assistant refuses the ones a cover doesn't declare, so one that only takes a position is
    sent to its end, and one that only turns its slats turns those. The apps do the same
    (`HomeActions.coverService`, `coverCall`).
    """
    features = _features(attributes)
    tilts = only_tilts("cover", attributes)
    if action == "stop":
        return ServiceCall("cover", "stop_cover_tilt" if tilts else "stop_cover", target)
    opens = action == "open"
    if tilts:
        if features & (_COVER_OPEN_TILT if opens else _COVER_CLOSE_TILT):
            return ServiceCall("cover", f"{action}_cover_tilt", target)
        angle = _open_tilt(attributes) if opens else _closed_tilts(attributes)[0]
        return ServiceCall(
            "cover", "set_cover_tilt_position", {**target, "tilt_position": angle}
        )
    if features is not None and not features & (_COVER_OPEN if opens else _COVER_CLOSE):
        position = 100 if opens else 0
        return ServiceCall("cover", "set_cover_position", {**target, "position": position})
    return ServiceCall("cover", f"{action}_cover", target)


def translate_action(
    entity_id: str, attributes: Mapping[str, Any], action: Any, value: Any = None
) -> ServiceCall:
    """Validate a guest action and translate it into a service call.

    The caller has already checked that the entity is in the pass's resolved scope.
    Raises ActionError("not_allowed") for an action the entity does not offer and
    ActionError("bad_value") for a missing or invalid value.
    """
    domain = split_entity_id(entity_id)[0]
    if not isinstance(action, str) or action not in entity_actions(domain, attributes):
        raise ActionError("not_allowed", "action not allowed for this entity")
    target = {"entity_id": entity_id}

    if (domain, action) in _SIMPLE_SERVICES:
        return ServiceCall(domain, _SIMPLE_SERVICES[(domain, action)], target)

    if domain == "cover" and action in ("open", "close", "stop"):
        return _cover_call(target, action, attributes)
    if domain == "light" and action == "set_brightness":
        pct = _percent(value)
        return ServiceCall("light", "turn_on", {**target, "brightness_pct": pct}, pct)
    if domain == "fan" and action == "set_percentage":
        pct = _percent(value)
        return ServiceCall("fan", "set_percentage", {**target, "percentage": pct}, pct)
    if domain == "cover" and action == "set_position":
        pct = _percent(value)
        return ServiceCall(
            "cover", "set_cover_position", {**target, "position": pct}, pct
        )
    if domain == "media_player" and action == "set_volume":
        pct = _percent(value)
        return ServiceCall(
            "media_player", "volume_set", {**target, "volume_level": pct / 100}, pct
        )
    if domain == "media_player" and action == "mute":
        if not isinstance(value, bool):
            raise ActionError("bad_value", "value must be a boolean")
        return ServiceCall(
            "media_player", "volume_mute", {**target, "is_volume_muted": value}, value
        )
    if domain == "climate" and action == "set_temperature":
        temp = _number(value)
        low = _finite(attributes.get("min_temp"))
        high = _finite(attributes.get("max_temp"))
        if low is not None:
            temp = max(temp, float(low))
        if high is not None:
            temp = min(temp, float(high))
        return ServiceCall(
            "climate", "set_temperature", {**target, "temperature": temp}, temp
        )
    if domain == "climate" and action == "set_hvac_mode":
        modes = attributes.get("hvac_modes")
        allowed = [str(m) for m in modes] if isinstance(modes, list | tuple) else []
        if not isinstance(value, str) or value not in allowed:
            raise ActionError("bad_value", "unsupported hvac mode")
        return ServiceCall(
            "climate", "set_hvac_mode", {**target, "hvac_mode": value}, value
        )

    raise ActionError("not_allowed", "action not allowed for this entity")
