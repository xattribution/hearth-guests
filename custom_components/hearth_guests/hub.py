"""Runtime object for Hearth Guests.

The hub owns the pass book, its storage, the expiry timer, the activity log, the shared APK
and the open guest event streams. HTTP views and websocket commands look it up through
`hass.data[DOMAIN]` on every request, so they keep working across config entry reloads.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
from datetime import datetime
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    HassJob,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .apk import ApkStore
from .const import (
    ACTIVITY_MAX,
    API_VERSION,
    FEATURES,
    CONF_LAN_ONLY,
    DEFAULT_LAN_ONLY,
    DOMAIN,
    EVENT_ACTION,
    EVENT_PASS_CREATED,
    EVENT_PASS_EXPIRED,
    LAST_SEEN_SAVE_DELAY,
    LINK_HOSTS_MAX,
    PRESETS,
    SIGNAL_PASSES_CHANGED,
    STORAGE_DIR,
    STORAGE_KEY,
    STORAGE_VERSION,
    URL_LANDING,
    VERSION,
)
from .netcheck import is_lan_host, url_host
from .passes import STATUS_ACTIVE, STATUS_PAUSED, UNSET, Pass, PassBook, format_datetime
from .ratelimit import ActionLimiter, BadTokenLimiter
from .scope import (
    ActionError,
    DeviceLabel,
    EntityLabel,
    EntityRecord,
    RegistrySnapshot,
    Scope,
    guest_entity,
    guest_name,
    resolve_scope,
    translate_action,
)
from .streams import GuestStream, GuestStreams

_LOGGER = logging.getLogger(__name__)

# How long a guest action waits for the service call before answering ok anyway.
SERVICE_CALL_TIMEOUT = 10
# last_seen is only persisted when it moved by more than this (avoids a write per request).
LAST_SEEN_RESOLUTION = 60

# Registry changes that can move an entity in or out of a pass, or that rename it: another in the
# room may then need its device's name too (guest_name). Others happen all the time (a media
# player's features change with what it plays).
SCOPE_FIELDS = frozenset(
    {
        "area_id",
        "device_class",
        "device_id",
        "disabled_by",
        "entity_category",
        "entity_id",
        "hidden_by",
        "name",
        "name_by_user",
        "original_device_class",
    }
)

END_EXPIRED = "expired"
END_PAUSED = "paused"
END_DELETED = "deleted"


def _members(state: State | None) -> tuple[str, ...]:
    """What a scene or group acts on: its `entity_id` attribute (scope rule 6)."""
    value = state.attributes.get("entity_id") if state else None
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list | tuple):
        return tuple(str(v) for v in value if isinstance(v, str))
    return ()


@callback
def members_changed(data: Mapping[str, Any]) -> bool:
    """True for a state change that gives a group other members (it came back, or was edited)."""
    return _members(data["old_state"]) != _members(data["new_state"])


@callback
def _moves_entities(data: Mapping[str, Any]) -> bool:
    """True for a registry change that can alter what a pass reaches, or what that is called."""
    return "changes" not in data or not SCOPE_FIELDS.isdisjoint(data["changes"])


class GuestHub:
    """Everything Hearth Guests keeps at runtime."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize."""
        self.hass = hass
        self.entry = entry
        self.store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY, private=True
        )
        self.book = PassBook()
        self.activity: deque[dict[str, Any]] = deque(maxlen=ACTIVITY_MAX)
        # The hosts of the addresses the owner chose for links, oldest first (views.py).
        self.link_hosts: deque[str] = deque(maxlen=LINK_HOSTS_MAX)
        self.limiter = BadTokenLimiter()
        self.action_limiter = ActionLimiter()
        self.apk = ApkStore(hass.config.path(".storage", STORAGE_DIR))
        self.apk_meta: dict[str, Any] | None = None
        self.apk_lock = asyncio.Lock()
        self._streams = GuestStreams()
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._unsub_scope: list[CALLBACK_TYPE] = []

    # --- lifecycle -------------------------------------------------------------------

    async def async_load(self) -> None:
        """Load passes and activity, announce expiries missed while HA was down."""
        data = await self.store.async_load() or {}
        self.book = PassBook.from_storage(data.get("passes", []))
        self.activity.extend(
            item for item in data.get("activity", []) if isinstance(item, dict)
        )
        self.link_hosts.extend(
            host for host in data.get("link_hosts", []) if isinstance(host, str)
        )
        self.apk_meta = await self.hass.async_add_executor_job(self.apk.load_meta)
        if self._process_deadlines(dt_util.utcnow()):
            await self._async_save()
        self._schedule_next()
        # Open pages follow the scope as it is now, not as it was when they connected.
        self._unsub_scope = [
            self.hass.bus.async_listen(event, self._rescope_streams, event_filter)
            for event, event_filter in (
                (er.EVENT_ENTITY_REGISTRY_UPDATED, _moves_entities),
                (dr.EVENT_DEVICE_REGISTRY_UPDATED, _moves_entities),
                (ar.EVENT_AREA_REGISTRY_UPDATED, _moves_entities),
                (EVENT_STATE_CHANGED, members_changed),
            )
        ]

    async def async_unload(self) -> None:
        """Stop the timer and listeners, close all streams and flush storage."""
        while self._unsub_scope:
            self._unsub_scope.pop()()
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        self._streams.close_all()
        await self._async_save()

    def _data(self) -> dict[str, Any]:
        return {
            "passes": self.book.to_storage(),
            "activity": list(self.activity),
            "link_hosts": list(self.link_hosts),
        }

    async def _async_save(self) -> None:
        await self.store.async_save(self._data())

    @callback
    def _schedule_save(self, delay: float = LAST_SEEN_SAVE_DELAY) -> None:
        # An unloaded hub's passes are old: never written over the current one's.
        if get_hub(self.hass) is self:
            self.store.async_delay_save(self._data, delay)

    # --- options / info --------------------------------------------------------------

    @property
    def lan_only(self) -> bool:
        """Whether guest endpoints are restricted to the local network."""
        return bool(self.entry.options.get(CONF_LAN_ONLY, DEFAULT_LAN_ONLY))

    @callback
    def guest_base_url(self) -> str | None:
        """HA's internal URL, used for links when the client sends no base URL."""
        try:
            return get_url(
                self.hass, allow_external=False, allow_cloud=False, prefer_external=False
            )
        except NoURLAvailableError:
            return None

    @callback
    def remote_base_url(self) -> str | None:
        """HA's external URL (Nabu Casa first), used for passes that work away from home."""
        try:
            return get_url(
                self.hass,
                allow_internal=False,
                allow_ip=False,
                prefer_cloud=True,
            )
        except NoURLAvailableError:
            return None

    @callback
    def info(self) -> dict[str, Any]:
        """Payload of hearth_guests/info."""
        return {
            "api_version": API_VERSION,
            "version": VERSION,
            "lan_only": self.lan_only,
            "guest_base_url": self.guest_base_url(),
            "remote_base_url": self.remote_base_url(),
            "features": list(FEATURES),
            "apk": dict(self.apk_meta) if self.apk_meta else None,
            "presets": [dict(preset) for preset in PRESETS],
            "active_count": len(self.book.active_passes(dt_util.utcnow())),
        }

    # --- registries and entities -----------------------------------------------------

    @callback
    def snapshot(self) -> RegistrySnapshot:
        """Snapshot the entity, device and area registries plus state-only entities."""
        records: dict[str, EntityRecord] = {}

        def state_name(entity_id: str) -> str:
            state = self.hass.states.get(entity_id)
            return state.name if state else ""

        def state_class(entity_id: str) -> str | None:
            state = self.hass.states.get(entity_id)
            value = state.attributes.get("device_class") if state else None
            return str(value) if value else None

        for entry in er.async_get(self.hass).entities.values():
            device_class = entry.device_class or entry.original_device_class
            records[entry.entity_id] = EntityRecord(
                entity_id=entry.entity_id,
                area_id=entry.area_id,
                device_id=entry.device_id,
                disabled=entry.disabled_by is not None,
                hidden=entry.hidden_by is not None,
                entity_category=(
                    str(entry.entity_category) if entry.entity_category else None
                ),
                device_class=(
                    str(device_class) if device_class else state_class(entry.entity_id)
                ),
                members=_members(self.hass.states.get(entry.entity_id)),
                name=state_name(entry.entity_id),
                is_group=entry.platform == "group",
            )
        for entity_id in self.hass.states.async_entity_ids():
            if entity_id not in records:
                records[entity_id] = EntityRecord(
                    entity_id=entity_id,
                    device_class=state_class(entity_id),
                    members=_members(self.hass.states.get(entity_id)),
                    name=state_name(entity_id),
                )
        devices = dr.async_get(self.hass)
        return RegistrySnapshot(
            entities=records,
            device_areas={
                device.id: device.area_id
                for device_id in {r.device_id for r in records.values() if r.device_id}
                if (device := devices.async_get(device_id)) is not None
            },
            area_names={
                area.id: area.name for area in ar.async_get(self.hass).async_list_areas()
            },
        )

    @callback
    def resolve(
        self, scope: Scope, snapshot: RegistrySnapshot | None = None
    ) -> dict[str, str | None]:
        """Resolve a scope against the live registries."""
        return resolve_scope(scope, snapshot or self.snapshot())

    @callback
    def _label(self, state: State) -> EntityLabel:
        """What an entity is called (guest_name)."""
        entry = er.async_get(self.hass).async_get(state.entity_id)
        if entry is None:
            return EntityLabel(state.name)
        device = (
            dr.async_get(self.hass).async_get(entry.device_id) if entry.device_id else None
        )
        return EntityLabel(
            state.name,
            entry.name,
            DeviceLabel(device.name, device.name_by_user, device.manufacturer, device.model)
            if device is not None
            else None,
            entry.original_name,
        )

    @callback
    def guest_entity(
        self, entity_id: str, resolved: Mapping[str, str | None]
    ) -> dict[str, Any] | None:
        """GuestEntity for one entity of a resolved scope, or None when it has no state."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        area_id = resolved[entity_id]
        beside = (
            self._label(other)
            for other_id, area in resolved.items()
            if area == area_id
            and other_id != entity_id
            and (other := self.hass.states.get(other_id)) is not None
        )
        return guest_entity(
            entity_id,
            name=guest_name(self._label(state), beside),
            state=state.state,
            attributes=state.attributes,
            area_id=area_id,
            temperature_unit=self.hass.config.units.temperature_unit,
        )

    @callback
    def guest_entities(self, resolved: dict[str, str | None]) -> list[dict[str, Any]]:
        """GuestEntities for a resolved scope (entities without a state are skipped)."""
        entities = (self.guest_entity(entity_id, resolved) for entity_id in resolved)
        return [entity for entity in entities if entity is not None]

    @callback
    def session(self, pass_: Pass) -> dict[str, Any]:
        """Payload of GET /guest/session."""
        snapshot = self.snapshot()
        resolved = self.resolve(pass_.scope, snapshot)
        entities = self.guest_entities(resolved)
        area_ids = {entity["area_id"] for entity in entities if entity["area_id"]}
        areas = sorted(
            (
                {"area_id": area_id, "name": snapshot.area_names.get(area_id, area_id)}
                for area_id in area_ids
            ),
            key=lambda area: (area["name"].casefold(), area["area_id"]),
        )
        return {
            "api_version": API_VERSION,
            "version": VERSION,
            "pass": pass_.guest_info(),
            "server_time": dt_util.utcnow().replace(microsecond=0).isoformat(),
            "home_name": self.hass.config.location_name,
            "areas": areas,
            "entities": entities,
        }

    # --- owner view of passes --------------------------------------------------------

    @callback
    def remember_link_host(self, base_url: str | None) -> None:
        """Keep the address an owner makes links with: guests may open those by that name.

        Only ever from an owner's command, never from what a guest's request says about itself.
        Old ones stay for the links already handed out.
        """
        host = url_host(base_url)
        if host is None or is_lan_host(host) or host in self.link_hosts:
            return
        self.link_hosts.append(host)
        self._schedule_save(0)

    def link(self, token: str, base_url: str | None) -> str | None:
        """The landing URL encoded in the QR."""
        base = (base_url or self.guest_base_url() or "").rstrip("/")
        if not base:
            return None
        return f"{base}{URL_LANDING}#t={token}"

    @callback
    def pass_payload(
        self,
        pass_: Pass,
        base_url: str | None = None,
        snapshot: RegistrySnapshot | None = None,
    ) -> dict[str, Any]:
        """The owner's view of a pass (API.md, "Pass object")."""
        now = dt_util.utcnow()
        return {
            "id": pass_.id,
            "name": pass_.name,
            "created_at": format_datetime(pass_.created_at),
            "expires_at": format_datetime(pass_.expires_at),
            "active": pass_.active,
            "status": pass_.status(now),
            "last_seen": format_datetime(pass_.last_seen),
            "scope": pass_.scope.to_dict(),
            "entity_count": len(self.resolve(pass_.scope, snapshot)),
            "token": pass_.token,
            "link": self.link(pass_.token, base_url),
            "remote": pass_.remote,
            "remote_link": self.link(pass_.token, self.remote_base_url())
            if pass_.remote and self.remote_base_url()
            else None,
        }

    # --- pass mutations (owner) ------------------------------------------------------

    async def async_create(
        self,
        *,
        name: Any,
        scope: Scope,
        expires_at: datetime | None,
        duration_minutes: int | None,
        remote: bool = False,
    ) -> Pass:
        """Create a pass and announce it."""
        pass_ = self.book.create(
            name=name,
            scope=scope,
            now=dt_util.utcnow(),
            expires_at=expires_at,
            duration_minutes=duration_minutes,
            remote=remote,
        )
        _LOGGER.info("Guest pass %s (%s) created", pass_.id, pass_.name)
        self.hass.bus.async_fire(
            EVENT_PASS_CREATED, {"pass_id": pass_.id, "name": pass_.name}
        )
        await self._async_changed()
        return pass_

    async def async_update(
        self,
        pass_id: str,
        *,
        name: Any = UNSET,
        scope: Any = UNSET,
        expires_at: Any = UNSET,
        active: Any = UNSET,
        remote: Any = UNSET,
    ) -> Pass:
        """Update a pass and tell its open streams."""
        pass_ = self.book.get(pass_id)
        before = (pass_.name, pass_.expires_at)
        old_scope = pass_.scope
        was_remote = pass_.remote
        self.book.update(
            pass_id,
            now=dt_util.utcnow(),
            name=name,
            scope=scope,
            expires_at=expires_at,
            active=active,
            remote=remote,
        )
        if was_remote and not pass_.remote:
            # Turning "away from home" off ends streams that came in from outside; they
            # reconnect and the LAN check decides.
            self._close_streams(pass_.id)
        self._notify_streams(pass_, before, scope_changed=pass_.scope != old_scope)
        await self._async_changed()
        return pass_

    async def async_extend(self, pass_id: str, minutes: int) -> Pass:
        """Extend (or shorten) a pass."""
        pass_ = self.book.get(pass_id)
        before = (pass_.name, pass_.expires_at)
        self.book.extend(pass_id, minutes, now=dt_util.utcnow())
        self._notify_streams(pass_, before, scope_changed=False)
        await self._async_changed()
        return pass_

    async def async_rotate(self, pass_id: str) -> Pass:
        """New token; streams opened with the old one are closed."""
        pass_ = self.book.rotate(pass_id)
        self._close_streams(pass_id)
        _LOGGER.info("Guest pass %s (%s) token rotated", pass_.id, pass_.name)
        await self._async_changed()
        return pass_

    async def async_delete(self, pass_id: str) -> None:
        """Delete a pass and end its streams."""
        pass_ = self.book.delete(pass_id)
        self._end_streams(pass_id, END_DELETED)
        self.action_limiter.forget(pass_id)
        _LOGGER.info("Guest pass %s (%s) deleted", pass_.id, pass_.name)
        await self._async_changed()

    async def _async_changed(self) -> None:
        """After any owner change: announce expiries, persist, re-arm the timer."""
        self._process_deadlines(dt_util.utcnow())
        await self._async_save()
        self._schedule_next()
        async_dispatcher_send(self.hass, SIGNAL_PASSES_CHANGED)

    # --- expiry timer ----------------------------------------------------------------

    @callback
    def _process_deadlines(self, now: datetime) -> bool:
        """Announce new expiries and purge old passes. Returns True if anything changed."""
        expired = self.book.due_expiries(now)
        for pass_ in expired:
            _LOGGER.info("Guest pass %s (%s) expired", pass_.id, pass_.name)
            self._end_streams(pass_.id, END_EXPIRED)
            self.hass.bus.async_fire(
                EVENT_PASS_EXPIRED, {"pass_id": pass_.id, "name": pass_.name}
            )
        purged = self.book.purge(now)
        for pass_ in purged:
            _LOGGER.debug("Purged guest pass %s (%s)", pass_.id, pass_.name)
            self._close_streams(pass_.id)
            self.action_limiter.forget(pass_.id)
        return bool(expired or purged)

    @callback
    def _schedule_next(self) -> None:
        """(Re)arm the timer for the next expiry or purge."""
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        deadline = self.book.next_deadline(dt_util.utcnow())
        if deadline is not None:
            self._unsub_timer = async_track_point_in_utc_time(
                self.hass,
                HassJob(
                    self._handle_deadline,
                    f"{DOMAIN} pass expiry",
                    cancel_on_shutdown=True,
                ),
                deadline,
            )

    @callback
    def _handle_deadline(self, _now: datetime) -> None:
        self._unsub_timer = None
        if self._process_deadlines(dt_util.utcnow()):
            self._schedule_save(0)
            async_dispatcher_send(self.hass, SIGNAL_PASSES_CHANGED)
        self._schedule_next()

    # --- streams ---------------------------------------------------------------------

    @callback
    def open_stream(self, pass_: Pass) -> GuestStream:
        """Register a new event stream for a pass."""
        return self._streams.open(pass_.id)

    @callback
    def release_stream(self, stream: GuestStream) -> None:
        """Forget a stream once its response has finished."""
        self._streams.release(stream)

    @callback
    def close_all_streams(self) -> None:
        """Close every guest stream: pages reconnect, and the current rules decide again."""
        self._streams.close_all()

    def stream_count(self, pass_id: str) -> int:
        """Open streams for a pass (used by tests and diagnostics)."""
        return len(self._streams.of(pass_id))

    @callback
    def _rescope_streams(self, _event: Event[Any]) -> None:
        self._streams.rescope_all()

    @callback
    def _end_streams(self, pass_id: str, reason: str) -> None:
        for stream in self._streams.of(pass_id):
            stream.push("ended", {"reason": reason})
            stream.close()

    @callback
    def _close_streams(self, pass_id: str) -> None:
        for stream in self._streams.of(pass_id):
            stream.close()

    @callback
    def _notify_streams(
        self, pass_: Pass, before: tuple[str, datetime | None], *, scope_changed: bool
    ) -> None:
        """Tell open streams about an owner change (expiry is handled by the timer)."""
        status = pass_.status(dt_util.utcnow())
        if status == STATUS_PAUSED:
            self._end_streams(pass_.id, END_PAUSED)
            return
        if status != STATUS_ACTIVE:
            return
        for stream in self._streams.of(pass_.id):
            if before != (pass_.name, pass_.expires_at):
                stream.push("session", {"pass": pass_.guest_info()})
            if scope_changed:
                stream.rescope()

    # --- guests ----------------------------------------------------------------------

    @callback
    def touch(self, pass_: Pass) -> None:
        """Record that the guest used the pass."""
        now = dt_util.utcnow()
        last = pass_.last_seen
        self.book.touch(pass_, now)
        if last is None or (now - last).total_seconds() >= LAST_SEEN_RESOLUTION:
            self._schedule_save()

    async def async_action(
        self, pass_: Pass, entity_id: Any, action: Any, value: Any
    ) -> None:
        """Run one guest action. Raises ActionError, or HomeAssistantError on failure.

        The scope is resolved again here, at request time, and the pass is re-checked. Once
        started, the action is recorded even when the guest doesn't wait for the answer.
        """
        if pass_.status(dt_util.utcnow()) != STATUS_ACTIVE or (
            self.book.passes.get(pass_.id) is not pass_
        ):
            raise ActionError("not_allowed", "pass is not active")
        if not isinstance(entity_id, str):
            raise ActionError("bad_value", "entity_id must be a string")
        if entity_id not in self.resolve(pass_.scope):
            raise ActionError("not_allowed", "entity is outside the scope")
        state = self.hass.states.get(entity_id)
        if state is None:
            raise ActionError("not_allowed", "entity has no state")
        call = translate_action(entity_id, state.attributes, action, value)

        service_call = self.hass.async_create_task(
            self.hass.services.async_call(
                call.domain, call.service, call.data, blocking=True, context=Context()
            ),
            f"{DOMAIN} guest action",
        )

        async def finish() -> Exception | None:
            await asyncio.wait({service_call}, timeout=SERVICE_CALL_TIMEOUT)
            if not service_call.done():
                _LOGGER.debug("Guest action %s on %s still running", action, entity_id)
            elif (err := service_call.exception()) is not None:
                return err
            # A reload may have replaced this hub, and its storage, meanwhile.
            hub = get_hub(self.hass) or self
            hub._record_activity(pass_, entity_id, call.service, action, call.value)
            return None

        # A task of its own: a guest who hangs up cancels the request, not the record.
        error = await asyncio.shield(
            self.hass.async_create_task(finish(), f"{DOMAIN} guest action record")
        )
        if isinstance(error, HomeAssistantError):
            raise error
        if error is not None:
            raise HomeAssistantError(str(error) or type(error).__name__) from error

    @callback
    def _record_activity(
        self, pass_: Pass, entity_id: str, service: str, action: str, value: Any
    ) -> None:
        _LOGGER.debug(
            "Guest %s (%s): %s %s via %s", pass_.id, pass_.name, action, entity_id, service
        )
        self.activity.appendleft(
            {
                "at": dt_util.utcnow().replace(microsecond=0).isoformat(),
                "pass_id": pass_.id,
                "pass_name": pass_.name,
                "entity_id": entity_id,
                "action": action,
                "value": value,
            }
        )
        self._schedule_save()
        self.hass.bus.async_fire(
            EVENT_ACTION,
            {
                "pass_id": pass_.id,
                "name": pass_.name,
                "entity_id": entity_id,
                "action": action,
                "value": value,
            },
        )

    @callback
    def activity_for(self, pass_id: str | None, limit: int) -> list[dict[str, Any]]:
        """Activity, newest first, optionally for one pass."""
        items = (a for a in self.activity if pass_id is None or a["pass_id"] == pass_id)
        out: list[dict[str, Any]] = []
        for item in items:
            if len(out) >= limit:
                break
            out.append(dict(item))
        return out

    @callback
    def active_guests(self) -> list[dict[str, Any]]:
        """Active passes for the sensor: names and expiry times."""
        return [
            {"name": p.name, "expires_at": format_datetime(p.expires_at)}
            for p in self.book.active_passes(dt_util.utcnow())
        ]


def get_hub(hass: HomeAssistant) -> GuestHub | None:
    """The loaded hub, or None when the integration is not set up."""
    return hass.data.get(DOMAIN)
