"""Admin-only websocket commands backing the Z-Wave Alarm configuration panel.

Every command is gated by `require_admin`. Alarm codes are write-only: they are accepted by
`user/create` and `user/set_code` and are never echoed back, only `hasCode` is exposed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

import zwave_alarm_client as api

from .const import CONF_SSL, DOMAIN, entry_token
from .fault_state import faulted_sensors
from .guest_schedule_state import GUEST_WEEKDAYS, InvalidSchedule, check_mode_schedule, check_schedule, normalize_time, schedule_fields
from .lock_mode_state import MODES, sync_summary
from .panel_state import map_panel_mode
from .rate_limit import mask_secrets, too_many_requests_message

_LOGGER = logging.getLogger(__name__)

# Codes are checked in `_command`, not by the schema: HA echoes a failing value in the error message and
# logs it, which would leak (partial) codes. The schema therefore accepts any object.
CODE_SCHEMA = object
_CODE_RE = re.compile(r"^\d{4,12}$")
ROLE_SCHEMA = vol.In(["administrator", "member", "guest", "installer"])
# People's codes are exactly four digits (the service rejects anything else); lock codes keep their own 4-8 digit rule.
_USER_CODE_RE = re.compile(r"^\d{4}$")


class InvalidUserCode(api.BadRequest):
    """A person's code that is not exactly four digits (never carries the code itself)."""


def _check_user_codes(msg: dict[str, Any]) -> None:
    for key in ("code", "confirm_code"):
        if key in msg and not (isinstance(msg[key], str) and _USER_CODE_RE.match(msg[key])):
            raise InvalidUserCode("A code must be exactly 4 digits.")
CATEGORY_SCHEMA = vol.In(["intrusion", "life-safety"])

class LockNotEnrolled(api.NotFound):
    """The lock is unknown to, or not enrolled in, the alarm system: nothing may be done to it from the panel."""


class LockUnsupported(api.BadRequest):
    """The lock's model or firmware lacks the capability the command needs (e.g. year-day schedules on a BE469ZP)."""


class LockScheduleUnknown(api.BadRequest):
    """The lock has not yet reported whether it has slots for this schedule kind (capability `null`)."""


# Client exception -> websocket error code (most specific first; the panel maps codes to text).
_ERROR_CODES: list[tuple[type[Exception], str]] = [
    (LockNotEnrolled, "lock_not_enrolled"),
    (LockUnsupported, "lock_unsupported"),
    (LockScheduleUnknown, "lock_schedule_unknown"),
    (api.LockNotSecure, "lock_not_secure"),  # a Conflict subclass: must precede it
    (api.LockUnavailable, "lock_unavailable"),  # a CannotConnect subclass: must precede it
    (api.ScheduleKindUnsupported, "schedule_kind_unsupported"),  # a BadRequest subclass: must precede it
    (api.ZoneNotEmpty, "zone_not_empty"),
    (api.ZoneInUse, "zone_in_use"),
    (InvalidUserCode, "invalid_code"),  # a BadRequest subclass: must precede it
    (api.ScheduleConflict, "schedule_conflict"),  # a Conflict subclass: must precede it
    (api.CodeInUse, "code_in_use"),
    (api.CodeLimit, "code_limit"),
    (api.Conflict, "conflict"),
    (api.NotFound, "not_found"),
    (api.BadRequest, "invalid_request"),
    (api.InvalidAuth, "invalid_auth"),
    (api.Forbidden, "forbidden"),
    (api.AccountLocked, "account_locked"),
    (api.TooManyRequests, "too_many_requests"),
    (api.ServiceUnavailable, "service_unavailable"),  # a CannotConnect subclass: must precede it
    (api.CannotConnect, "cannot_connect"),
]


_SCHEDULE_FIELDS = ("name", "days", "all_day", "start", "end", "time_zone")


class _Call:
    """A resolved config entry plus the connection args the client's `async_*` functions take."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.args = (
            async_get_clientsession(hass),
            entry.data[CONF_HOST],
            entry.data[CONF_PORT],
            entry_token(entry),
        )
        self.kwargs = {"secure": entry.data.get(CONF_SSL, False)}

    async def __call__(self, func: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        return await func(*self.args, *args, **kwargs, **self.kwargs)


def _resolve_entry(hass: HomeAssistant, entry_id: str | None) -> ConfigEntry | None:
    entries = [e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED]
    if entry_id is not None:
        return next((e for e in entries if e.entry_id == entry_id), None)
    return entries[0] if len(entries) == 1 else None


def _command(schema: dict[Any, Any]) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., None]]:
    """Wrap `handler(call, msg) -> result` as an admin-only async websocket command with uniform error mapping."""

    def decorator(handler: Callable[..., Awaitable[Any]]) -> Callable[..., None]:
        @websocket_api.websocket_command({**schema, vol.Optional("entry_id"): str})
        @websocket_api.require_admin
        @websocket_api.async_response
        async def wrapper(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
            code = msg.get("code")
            if "code" in msg and not (isinstance(code, str) and _CODE_RE.match(code)):
                connection.send_error(msg["id"], "invalid_code", "The code must be 4 to 12 digits")
                return
            entry = _resolve_entry(hass, msg.get("entry_id"))
            if entry is None:
                connection.send_error(msg["id"], "entry_not_found", "No loaded Z-Wave Alarm entry (pass entry_id)")
                return
            try:
                result = await handler(hass, _Call(hass, entry), msg)
            except api.ZwaveAlarmError as err:
                error_code = next((c for exc, c in _ERROR_CODES if isinstance(err, exc)), "unknown")
                # str(err) is the service's message; request bodies (codes) are never part of it.
                # Whatever the service said, a code the caller sent is never echoed back.
                message = mask_secrets(str(err), (msg.get("code"), msg.get("confirm_code")))
                if isinstance(err, api.TooManyRequests):
                    message = too_many_requests_message(err.retry_after)
                connection.send_error(msg["id"], error_code, message or error_code)
            else:
                connection.send_result(msg["id"], result)

        wrapper.__name__ = handler.__name__
        return wrapper

    return decorator


def _ha_people(hass: HomeAssistant) -> list[dict[str, Any]]:
    return [
        {"entity_id": s.entity_id, "name": s.name, "user_id": s.attributes.get("user_id")}
        for s in hass.states.async_all("person")
    ]


def _zwave_device_names(hass: HomeAssistant) -> dict[int, str]:
    """Z-Wave node id -> the name Home Assistant shows for its device (the user's rename wins).

    Z-Wave JS registers each node as a device with identifier ("zwave_js", "<home_id>-<node_id>"). Other
    integrations may register longer or malformed identifiers, so only well-formed ones are read, by their
    first two items.
    """
    names: dict[int, str] = {}
    for device in dr.async_get(hass).devices.values():
        for identifier in device.identifiers:
            if not isinstance(identifier, (tuple, list)) or len(identifier) < 2:
                continue
            domain, ident = identifier[:2]
            if domain != "zwave_js" or not isinstance(ident, str):
                continue
            node_id = ident.rpartition("-")[2]
            if node_id.isdigit() and (name := device.name_by_user or device.name):
                names[int(node_id)] = name
    return names


def _with_ha_names(zones: list[dict[str, Any]], discoverable: list[dict[str, Any]], names: dict[int, str]):
    """Attach `haName` to every discoverable node and assigned sensor whose Z-Wave device HA knows."""

    def tag(item: dict[str, Any]) -> dict[str, Any]:
        name = names.get(item.get("zwaveNodeId"))
        return {**item, "haName": name} if name else item

    return (
        [{**zone, "sensors": [tag(s) for s in zone.get("sensors", [])]} for zone in zones],
        [tag(d) for d in discoverable],
    )


def _panel_summary(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any] | None:
    """The alarm's live state from the coordinator (what the dashboard headlines), or `None` before the first snapshot."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    panel = coordinator.data.panel if coordinator is not None and coordinator.data is not None else None
    if not panel:
        return None
    try:
        state = map_panel_mode(panel["mode"])
    except (KeyError, ValueError):
        state = None
    return {
        "state": state,
        "armed_mode": panel.get("armedMode"),
        "pending_delay_ends_at": panel.get("pendingDelayEndsAt"),
    }


def _keypads_summary(hass: HomeAssistant, entry: ConfigEntry) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The keypads and keypad settings the coordinator last received; empty and `None` before a snapshot or on older services."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    data = coordinator.data if coordinator is not None else None
    if data is None:
        return [], None
    return getattr(data, "keypads", []), getattr(data, "keypad_settings", None)


def _modes(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, dict[str, int]] | None:
    """Per-mode entry/exit delays the coordinator last received; `None` before a snapshot or on a service older than 3.0.0."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    data = coordinator.data if coordinator is not None else None
    return getattr(data, "modes", None)


def _mode_schedules(hass: HomeAssistant, entry: ConfigEntry) -> list[dict[str, Any]]:
    """The mode schedules the coordinator last received; empty before a snapshot or on a service older than 3.6.0."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    data = coordinator.data if coordinator is not None else None
    return list(getattr(data, "mode_schedules", None) or [])


def _sirens(hass: HomeAssistant, entry: ConfigEntry) -> list[dict[str, Any]]:
    """The enrolled sirens the coordinator last received; empty before a snapshot or on a service older than 3.3.0."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    data = coordinator.data if coordinator is not None else None
    return list(getattr(data, "sirens", None) or [])


def _alarm_events(hass: HomeAssistant, entry: ConfigEntry) -> list[dict[str, Any]]:
    """The open alarm events the coordinator last received; empty before a snapshot or on a service older than 3.2.0."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    data = coordinator.data if coordinator is not None else None
    return list(getattr(data, "alarm_events", None) or [])


def _lock_view(lock: dict[str, Any]) -> dict[str, Any]:
    """An enrolled lock as the panel sees it: the service's summary plus the resolved capability flags."""
    return {**lock, "capabilities": api.lock_capabilities(lock)}


def _lock_summaries(hass: HomeAssistant, entry: ConfigEntry) -> list[dict[str, Any]]:
    """Enrolled locks from the coordinator (the service sends no others); empty before the first snapshot."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None or coordinator.data is None:
        return []
    return [_lock_view(lock) for lock in getattr(coordinator.data, "locks", [])]


def _require_lock(hass: HomeAssistant, call: "_Call", node_id: int) -> dict[str, Any]:
    """The enrolled lock `node_id`, or `LockNotEnrolled`."""
    lock = next((k for k in _lock_summaries(hass, call.entry) if k["nodeId"] == node_id), None)
    if lock is None:
        raise LockNotEnrolled(f"Lock {node_id} is not enrolled in the alarm system.")
    return lock


def _require_secure(lock: dict[str, Any]) -> None:
    """User codes and schedules need S0/S2; `secure` is `None` while unknown, which the service itself judges."""
    if lock["capabilities"].get("secure") is False:
        raise api.LockNotSecure(f"Lock {lock['nodeId']} was included without S0/S2: exclude it and include it again securely.")


def _require_user_codes(hass: HomeAssistant, call: "_Call", node_id: int) -> dict[str, Any]:
    lock = _require_lock(hass, call, node_id)
    if not lock["capabilities"].get("userCodes"):
        raise LockUnsupported(f"Lock {node_id} ({lock.get('model')}) does not support user codes.")
    _require_secure(lock)
    return lock


def _require_schedule_kind(hass: HomeAssistant, call: "_Call", node_id: int, kind: str) -> dict[str, Any]:
    """The lock, if `kind` schedules are supported (`True`); `False` is unsupported, `None` is not reported yet."""
    lock = _require_lock(hass, call, node_id)
    supported = api.lock_supports_schedule(lock, kind)
    if supported is False:
        raise LockUnsupported(f"Lock {node_id} ({lock.get('model')}) has no {kind} schedule slots.")
    if supported is None:
        raise LockScheduleUnknown(f"Lock {node_id} has not reported its {kind} schedule slots yet; refresh the lock and retry.")
    _require_secure(lock)
    return lock


def _fault_summary(zones: list[dict[str, Any]]) -> dict[str, int]:
    """Counts of faulted sensors overall and by reason, for the dashboard's health card."""
    faults = faulted_sensors(zones)
    return {
        "fault_count": len(faults),
        "offline": sum("offline" in f["reasons"] for f in faults),
        "low_battery": sum("low_battery" in f["reasons"] for f in faults),
    }


async def _ha_users(hass: HomeAssistant) -> list[dict[str, Any]]:
    return [
        {"id": u.id, "name": u.name, "is_admin": u.is_admin}
        for u in await hass.auth.async_get_users()
        if u.is_active and not u.system_generated
    ]


@_command({vol.Required("type"): "zwave_alarm/overview"})
async def ws_overview(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> dict[str, Any]:
    """Everything the panel renders, in one round trip."""
    zones = await call(api.async_get_zones)
    # Discovery needs the zwave-js driver, which can lag behind the service: show everything else
    # and report only discovery as unavailable.
    try:
        discoverable, discoverable_error = await call(api.async_list_discoverable_sensors), None
    except api.ServiceUnavailable as err:
        discoverable, discoverable_error = [], {"code": "service_unavailable", "message": str(err)}
    faults = _fault_summary(zones)
    keypads, keypad_settings = _keypads_summary(hass, call.entry)
    # Paired-but-not-enrolled locks (admin-only `GET /locks/available`) are only ever offered for enrolment, never
    # made devices; an older service without the endpoint simply has none to offer.
    try:
        available_locks, available_locks_error = await call(api.async_list_discoverable_locks), None
    except api.ZwaveAlarmError as err:
        available_locks = []
        available_locks_error = None if isinstance(err, api.NotFound) else {"code": "service_unavailable", "message": str(err)}
    zones, discoverable = _with_ha_names(zones, discoverable, _zwave_device_names(hass))
    return {
        "panel": _panel_summary(hass, call.entry),
        "fault_count": faults["fault_count"],
        "faults": {"offline": faults["offline"], "low_battery": faults["low_battery"]},
        "zones": zones,
        "discoverable": discoverable,
        "discoverable_error": discoverable_error,
        "users": await call(api.async_list_users),
        "ha_people": _ha_people(hass),
        "ha_users": await _ha_users(hass),
        "keypads": keypads,
        "keypad_settings": keypad_settings,
        "modes": _modes(hass, call.entry),
        "alarm_events": _alarm_events(hass, call.entry),
        "sirens": _sirens(hass, call.entry),
        "mode_schedules": _mode_schedules(hass, call.entry),
        "locks": _lock_summaries(hass, call.entry),
        "discoverable_locks": available_locks,
        "discoverable_locks_error": available_locks_error,
    }


# --- Zones ------------------------------------------------------------------


@_command({vol.Required("type"): "zwave_alarm/zone/create", vol.Required("name"): vol.All(str, vol.Length(min=1)),
           vol.Optional("description"): vol.Any(str, None)})
async def ws_zone_create(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    zone = await call(api.async_create_zone, msg["name"])
    if msg.get("description"):
        zone = await call(api.async_update_zone, zone["id"], {"description": msg["description"]})
    return zone


@_command({vol.Required("type"): "zwave_alarm/zone/update", vol.Required("zone_id"): str,
           vol.Optional("name"): vol.All(str, vol.Length(min=1)), vol.Optional("description"): vol.Any(str, None)})
async def ws_zone_update(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    update = {k: msg[k] for k in ("name", "description") if k in msg}
    return await call(api.async_update_zone, msg["zone_id"], update)


@_command({vol.Required("type"): "zwave_alarm/zone/delete", vol.Required("zone_id"): str,
           vol.Optional("force", default=False): bool})
async def ws_zone_delete(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    await call(api.async_delete_zone, msg["zone_id"], force=msg["force"])


# --- Sensors ----------------------------------------------------------------


PLACEMENT_SCHEMA = vol.In(["MAIN_DOOR", "SECONDARY_DOOR", "WINDOW", "ENTRYWAY", "ROOM", "GLASS_BREAK"])
ARMED_SCHEMA = vol.All(
    vol.Schema({vol.Optional("home"): bool, vol.Optional("away"): bool}), vol.Length(min=1)
)
DELAY_SCHEMA = vol.All(int, vol.Range(min=0, max=180))
_MODE_DELAYS_SCHEMA = vol.All(
    vol.Schema(
        {vol.Optional("entryDelaySec"): DELAY_SCHEMA, vol.Optional("exitDelaySec"): DELAY_SCHEMA, vol.Optional("chirpsEnabled"): bool}
    ),
    vol.Length(min=1),
)
# Disarmed has no delays, only whether sensors chirp.
_DISARMED_SCHEMA = vol.All(vol.Schema({vol.Optional("chirpsEnabled"): bool}), vol.Length(min=1))
CHIRP_TONE_SCHEMA = vol.In(["none", "double_beep", "guitar", "wind_chimes", "bing_bong", "doorbell"])


@_command({vol.Required("type"): "zwave_alarm/sensor/assign", vol.Required("zone_id"): str,
           vol.Required("zwave_node_id"): int, vol.Required("name"): vol.All(str, vol.Length(min=1)),
           vol.Required("category"): CATEGORY_SCHEMA, vol.Optional("placement"): PLACEMENT_SCHEMA,
           vol.Optional("armed"): ARMED_SCHEMA, vol.Optional("alerts_only"): bool,
           vol.Optional("chirp_tone"): CHIRP_TONE_SCHEMA})
async def ws_sensor_assign(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    return await call(
        api.async_assign_sensor,
        msg["zone_id"],
        msg["zwave_node_id"],
        msg["name"],
        msg["category"],
        placement=msg.get("placement"),
        armed=msg.get("armed"),
        alerts_only=msg.get("alerts_only"),
        chirp_tone=msg.get("chirp_tone"),
    )


def _placement_update(msg: dict[str, Any]) -> dict[str, Any]:
    update: dict[str, Any] = {}
    if "placement" in msg:
        update["placement"] = msg["placement"]
    if "armed" in msg:
        update["armed"] = msg["armed"]
    if "alerts_only" in msg:
        update["alertsOnly"] = msg["alerts_only"]
    if "chirp_tone" in msg:
        update["chirpTone"] = msg["chirp_tone"]
    return update


@_command({vol.Required("type"): "zwave_alarm/sensor/update", vol.Required("sensor_id"): str,
           vol.Optional("name"): vol.All(str, vol.Length(min=1)), vol.Optional("category"): CATEGORY_SCHEMA,
           vol.Optional("zone_id"): str, vol.Optional("placement"): PLACEMENT_SCHEMA,
           vol.Optional("armed"): ARMED_SCHEMA, vol.Optional("alerts_only"): bool,
           vol.Optional("chirp_tone"): CHIRP_TONE_SCHEMA})
async def ws_sensor_update(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    update = {"name": msg["name"]} if "name" in msg else {}
    update.update(_placement_update(msg))
    if "category" in msg:
        update["category"] = msg["category"]
    if "zone_id" in msg:
        update["zoneId"] = msg["zone_id"]
    return await call(api.async_update_sensor, msg["sensor_id"], update)


@_command({vol.Required("type"): "zwave_alarm/modes/update", vol.Optional("armed_home"): _MODE_DELAYS_SCHEMA,
           vol.Optional("armed_away"): _MODE_DELAYS_SCHEMA, vol.Optional("disarmed"): _DISARMED_SCHEMA})
async def ws_modes_update(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Per-mode entry/exit delay (0-180 s) and chirps; only what is passed changes, and the new config is pushed to the
    entities and the panel."""
    changes = {mode: msg[mode] for mode in ("armed_home", "armed_away", "disarmed") if mode in msg}
    if not changes:
        raise api.BadRequest("Pass armed_home, armed_away and/or disarmed.")
    return await hass.data[DOMAIN][call.entry.entry_id].async_update_modes(changes)


@_command({vol.Required("type"): "zwave_alarm/sensor/unassign", vol.Required("sensor_id"): str})
async def ws_sensor_unassign(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    await call(api.async_unassign_sensor, msg["sensor_id"])


# --- Arming ------------------------------------------------------------------


@_command({vol.Required("type"): "zwave_alarm/arm", vol.Required("mode"): vol.In(["armed_home", "armed_away"]),
           vol.Optional("bypass"): [str]})
async def ws_arm(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Arm from the panel. Faulted sensors come back as `{needs_bypass: [...]}` (not an error) so the panel can ask
    the person to confirm; resending with `bypass` set to those ids arms with them left out until disarm."""
    try:
        await call(api.async_arm, msg["mode"], msg.get("bypass") or None, "app")
    except api.NeedsBypass as err:
        return {"needs_bypass": err.faulted}
    return {"needs_bypass": []}


@_command({vol.Required("type"): "zwave_alarm/panic", vol.Required("kind"): vol.In(["PANIC", "FIRE", "MEDICAL", "SOS"]),
           vol.Optional("service"): vol.In(["police", "fire", "medical"])})
async def ws_panic(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Raise a real panic alarm from the panel."""
    return await hass.data[DOMAIN][call.entry.entry_id].async_panic(msg["kind"], msg.get("service"))


@_command({vol.Required("type"): "zwave_alarm/silence"})
async def ws_silence(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Mute the sounding sirens; the alarm stays open."""
    return {"silenced": await hass.data[DOMAIN][call.entry.entry_id].async_silence()}


@_command({vol.Required("type"): "zwave_alarm/siren/put", vol.Required("node_id"): vol.All(int, vol.Range(min=1)),
           vol.Required("kind"): vol.In(["BASE", "DOME", "OUTDOOR"]), vol.Optional("name"): vol.All(str, vol.Length(min=1)),
           vol.Optional("duration_sec"): vol.All(int, vol.Range(min=60, max=600))})
async def ws_siren_put(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Enroll or update a siren (administrator on the service). Only an outdoor siren has a duration."""
    if "duration_sec" in msg and msg["kind"] != "OUTDOOR":
        raise api.BadRequest("Only an outdoor siren has a configurable duration.")
    return await call(api.async_put_siren, msg["node_id"], msg["kind"], msg.get("name"), msg.get("duration_sec"))


@_command({vol.Required("type"): "zwave_alarm/siren/delete", vol.Required("node_id"): vol.All(int, vol.Range(min=1))})
async def ws_siren_delete(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    await call(api.async_delete_siren, msg["node_id"])


# --- People and codes -------------------------------------------------------


@_command({vol.Required("type"): "zwave_alarm/user/create", vol.Required("name"): vol.All(str, vol.Length(min=1)),
           vol.Required("role"): ROLE_SCHEMA, vol.Optional("code"): CODE_SCHEMA, vol.Optional("confirm_code"): CODE_SCHEMA,
           vol.Optional("ha_person_id"): vol.Any(str, None), vol.Optional("ha_user_id"): vol.Any(str, None),
           vol.Optional("guest_expires_at"): vol.Any(str, int, None), vol.Optional("guest_zone_id"): vol.Any(str, None)})
async def ws_user_create(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    _check_user_codes(msg)
    return await call(
        api.async_create_user,
        msg["name"],
        msg["role"],
        msg.get("code"),
        confirm_code=msg.get("confirm_code"),
        guest_expires_at=msg.get("guest_expires_at"),
        guest_zone_id=msg.get("guest_zone_id"),
        ha_person_id=msg.get("ha_person_id"),
        ha_user_id=msg.get("ha_user_id"),
    )


_USER_FIELDS = {
    "name": "name", "role": "role", "ha_person_id": "haPersonId", "ha_user_id": "haUserId",
    "guest_expires_at": "guestExpiresAt", "guest_zone_id": "guestZoneId",
}


@_command({vol.Required("type"): "zwave_alarm/user/update", vol.Required("user_id"): str,
           vol.Optional("name"): vol.All(str, vol.Length(min=1)), vol.Optional("role"): ROLE_SCHEMA,
           vol.Optional("ha_person_id"): vol.Any(str, None), vol.Optional("ha_user_id"): vol.Any(str, None),
           vol.Optional("guest_expires_at"): vol.Any(str, int, None), vol.Optional("guest_zone_id"): vol.Any(str, None)})
async def ws_user_update(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    update = {wire: msg[key] for key, wire in _USER_FIELDS.items() if key in msg}
    return await call(api.async_update_user, msg["user_id"], update)


@_command({vol.Required("type"): "zwave_alarm/user/delete", vol.Required("user_id"): str})
async def ws_user_delete(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    await call(api.async_delete_user, msg["user_id"])


def _lock_sync_result(hass: HomeAssistant, call: _Call, sync: list[dict[str, Any]]) -> dict[str, Any]:
    """Each lock's result of pushing or clearing a code on it; never the code. Empty before service 3.7.0."""
    coordinator = hass.data.get(DOMAIN, {}).get(call.entry.entry_id)
    names = coordinator.lock_names() if coordinator is not None and hasattr(coordinator, "lock_names") else {}
    return {"lock_sync": sync_summary(sync, names)}


@_command({vol.Required("type"): "zwave_alarm/user/set_code", vol.Required("user_id"): str,
           vol.Required("code"): CODE_SCHEMA, vol.Optional("confirm_code"): CODE_SCHEMA})
async def ws_user_set_code(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> dict[str, Any]:
    _check_user_codes(msg)
    return _lock_sync_result(hass, call, await call(api.async_set_user_code, msg["user_id"], msg["code"], msg.get("confirm_code")))


@_command({vol.Required("type"): "zwave_alarm/user/clear_code", vol.Required("user_id"): str})
async def ws_user_clear_code(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> dict[str, Any]:
    return _lock_sync_result(hass, call, await call(api.async_clear_user_code, msg["user_id"]))


@_command({vol.Required("type"): "zwave_alarm/user/set_duress_code", vol.Required("user_id"): str,
           vol.Required("code"): CODE_SCHEMA, vol.Optional("confirm_code"): CODE_SCHEMA})
async def ws_user_set_duress_code(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    """The duress code disarms visibly and silently asks for police. Only an administrator can have one."""
    _check_user_codes(msg)
    await call(api.async_set_duress_code, msg["user_id"], msg["code"], msg.get("confirm_code"))


@_command({vol.Required("type"): "zwave_alarm/user/clear_duress_code", vol.Required("user_id"): str})
async def ws_user_clear_duress_code(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    await call(api.async_delete_duress_code, msg["user_id"])


# --- Guest schedules ---------------------------------------------------------

WEEKDAY_SCHEMA = vol.In(GUEST_WEEKDAYS)
_TIME = vol.All(str, vol.Match(r"^\d{2}:\d{2}(:\d{2})?$"))
_SCHEDULE_FIELDS_SCHEMA = {
    vol.Optional("name"): vol.All(str, vol.Length(min=1)),
    vol.Optional("days"): [WEEKDAY_SCHEMA],
    vol.Optional("all_day"): bool,
    vol.Optional("start"): vol.Any(_TIME, None),
    vol.Optional("end"): vol.Any(_TIME, None),
    vol.Optional("time_zone"): vol.Any(str, None),
}


def _checked(fields: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    """The client's fields from a payload, after the checks the service makes (a clear message, no round trip).

    An update (`partial`) is only checked for what it carries: the service re-checks it merged with the stored schedule.
    """
    try:
        built = schedule_fields(fields)
        if partial:
            check_schedule(built.get("days"), True, None, None)
            if built.get("start") is not None and built.get("start") == built.get("end"):
                raise InvalidSchedule("The start and end time must differ.")
        else:
            check_schedule(built["days"], built.get("all_day", False), built.get("start"), built.get("end"))
    except InvalidSchedule as err:
        raise api.BadRequest(str(err)) from err
    return built


@_command({vol.Required("type"): "zwave_alarm/guest_schedule/list", vol.Required("user_id"): str})
async def ws_guest_schedule_list(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    return await call(api.async_get_guest_schedules, msg["user_id"])


@_command({vol.Required("type"): "zwave_alarm/guest_schedule/create", vol.Required("user_id"): str,
           vol.Required("name"): vol.All(str, vol.Length(min=1)), vol.Required("days"): [WEEKDAY_SCHEMA],
           vol.Optional("all_day"): bool, vol.Optional("start"): vol.Any(_TIME, None), vol.Optional("end"): vol.Any(_TIME, None),
           vol.Optional("time_zone"): vol.Any(str, None)})
async def ws_guest_schedule_create(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    fields = _checked({k: v for k, v in msg.items() if k in ("name", "days", "all_day", "start", "end", "time_zone")})
    name, days = fields.pop("name"), fields.pop("days")
    return await hass.data[DOMAIN][call.entry.entry_id].async_create_guest_schedule(msg["user_id"], name, days, **fields)


@_command({vol.Required("type"): "zwave_alarm/guest_schedule/update", vol.Required("user_id"): str,
           vol.Required("schedule_id"): str, **_SCHEDULE_FIELDS_SCHEMA})
async def ws_guest_schedule_update(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    fields = _checked({k: v for k, v in msg.items() if k in _SCHEDULE_FIELDS}, partial=True)
    if not fields:
        raise api.BadRequest("Change at least one field.")
    return await call(api.async_update_guest_schedule, msg["user_id"], msg["schedule_id"], **fields)


@_command({vol.Required("type"): "zwave_alarm/guest_schedule/delete", vol.Required("user_id"): str,
           vol.Required("schedule_id"): str})
async def ws_guest_schedule_delete(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    await call(api.async_delete_guest_schedule, msg["user_id"], msg["schedule_id"])


# --- History and mode schedules ---------------------------------------------

_EVENT_FILTERS = {
    vol.Optional("event_type"): vol.Any(str, [str]),
    vol.Optional("device_id"): str,
    vol.Optional("user_id"): str,
    vol.Optional("since"): vol.All(int, vol.Range(min=0)),
    vol.Optional("until"): vol.All(int, vol.Range(min=0)),
    vol.Optional("before"): str,
    vol.Optional("limit"): vol.All(int, vol.Range(min=1, max=500)),
}


@_command({vol.Required("type"): "zwave_alarm/events", **_EVENT_FILTERS})
async def ws_events(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """History, newest first. Filter by `event_type` (one or a list), `device_id`, `user_id`, `since`/`until` (epoch ms);
    page with `before` (the id of the oldest event already shown)."""
    filters = {k: msg[k] for k in ("device_id", "user_id", "since", "until", "before", "limit") if k in msg}
    if "event_type" in msg:
        filters["type"] = msg["event_type"]
    return await call(api.async_get_events, **filters)


MODE_SCHEMA = vol.In(["disarmed", "armed_home", "armed_away"])


def _mode_schedule_fields(msg: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    fields = {k: msg[k] for k in keys if k in msg}
    try:
        check_mode_schedule(fields.get("mode"), fields.get("time"), fields.get("days"))
        if "time" in fields:
            fields["time"] = normalize_time(fields["time"])
    except InvalidSchedule as err:
        raise api.BadRequest(str(err)) from err
    return fields


@_command({vol.Required("type"): "zwave_alarm/mode_schedule/list"})
async def ws_mode_schedule_list(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    return await call(api.async_get_mode_schedules)


@_command({vol.Required("type"): "zwave_alarm/mode_schedule/create", vol.Required("name"): vol.All(str, vol.Length(min=1)),
           vol.Required("mode"): MODE_SCHEMA, vol.Required("time"): _TIME, vol.Required("days"): [WEEKDAY_SCHEMA],
           vol.Optional("enabled"): bool, vol.Optional("time_zone"): vol.Any(str, None)})
async def ws_mode_schedule_create(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    f = _mode_schedule_fields(msg, ("name", "mode", "time", "days", "enabled", "time_zone"))
    return await hass.data[DOMAIN][call.entry.entry_id].async_create_mode_schedule(
        f["name"], f["mode"], f["time"], f["days"], f.get("enabled"), f.get("time_zone")
    )


@_command({vol.Required("type"): "zwave_alarm/mode_schedule/update", vol.Required("schedule_id"): str,
           vol.Optional("name"): vol.All(str, vol.Length(min=1)), vol.Optional("mode"): MODE_SCHEMA, vol.Optional("time"): _TIME,
           vol.Optional("days"): [WEEKDAY_SCHEMA], vol.Optional("enabled"): bool, vol.Optional("time_zone"): vol.Any(str, None)})
async def ws_mode_schedule_update(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    fields = _mode_schedule_fields(msg, ("name", "mode", "time", "days", "enabled", "time_zone"))
    if not fields:
        raise api.BadRequest("Change at least one field.")
    return await hass.data[DOMAIN][call.entry.entry_id].async_update_mode_schedule(msg["schedule_id"], **fields)


@_command({vol.Required("type"): "zwave_alarm/mode_schedule/delete", vol.Required("schedule_id"): str})
async def ws_mode_schedule_delete(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    await hass.data[DOMAIN][call.entry.entry_id].async_delete_mode_schedule(msg["schedule_id"])


# --- Lock automation ----------------------------------------------------------

_ACTION = vol.Any("lock", "unlock", None)


@_command({vol.Required("type"): "zwave_alarm/lock/mode_settings", vol.Required("node_id"): int,
           vol.Optional("arm_on_lock_with_code"): bool, vol.Optional("arm_on_one_touch"): bool,
           vol.Optional("disarm_on_unlock"): bool,
           vol.Optional("actions"): vol.All(vol.Schema({vol.Optional(m): _ACTION for m in MODES}), vol.Length(min=1))})
async def ws_lock_mode_settings(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Change what a lock does with the alarm (administrator or installer on the service); only what is passed changes."""
    names = {"arm_on_lock_with_code": "armOnLockWithCode", "arm_on_one_touch": "armOnOneTouch", "disarm_on_unlock": "disarmOnUnlock"}
    fields: dict[str, Any] = {wire: msg[key] for key, wire in names.items() if key in msg}
    if "actions" in msg:
        fields["actions"] = msg["actions"]
    if not fields:
        raise api.BadRequest("Change at least one setting.")
    return await hass.data[DOMAIN][call.entry.entry_id].async_put_lock_mode_settings(msg["node_id"], **fields)


# --- Keypads ----------------------------------------------------------------


@_command({vol.Required("type"): "zwave_alarm/keypad_settings/update", vol.Optional("require_code_to_arm"): bool,
           vol.Optional("volume"): vol.All(int, vol.Range(min=0, max=99))})
async def ws_keypad_settings_update(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Keypad-wide settings; only what is passed changes. `volume` is 0-99 (chirps, countdown tones, announcements)."""
    update: dict[str, Any] = {}
    if "require_code_to_arm" in msg:
        update["requireCodeToArm"] = msg["require_code_to_arm"]
    if "volume" in msg:
        update["volume"] = msg["volume"]
    if not update:
        raise api.BadRequest("Change at least one keypad setting.")
    return await call(api.async_update_keypad_settings, update)


# --- Locks ------------------------------------------------------------------

SCHEDULE_KIND_SCHEMA = vol.In(["weekDay", "yearDay", "dailyRepeating"])
_SCHEDULE_KINDS = ("weekDay", "yearDay", "dailyRepeating")
USER_SLOT = vol.All(int, vol.Range(min=1, max=255))


@_command({vol.Required("type"): "zwave_alarm/lock/enroll", vol.Required("node_id"): int})
async def ws_lock_enroll(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Add a paired lock to the alarm system (idempotent); its device appears once the service pushes the lock."""
    return await call(api.async_enroll_lock, msg["node_id"])


@_command({vol.Required("type"): "zwave_alarm/lock/unenroll", vol.Required("node_id"): int})
async def ws_lock_unenroll(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> dict[str, Any]:
    """Remove a lock from the alarm system (it stays paired); its device is removed when the service pushes that."""
    result = await call(api.async_unenroll_lock, msg["node_id"])
    # The service clears the lock's codes and schedules first; when it could not (an unreachable lock) it still
    # unenrols and reports `cleared: false` with the failures, which the panel shows.
    return {"node_id": result["nodeId"], "cleared": result["cleared"], "failures": result["failures"]}


@_command({vol.Required("type"): "zwave_alarm/lock/refresh", vol.Required("node_id"): int})
async def ws_lock_refresh(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    _require_lock(hass, call, msg["node_id"])
    return _lock_view(await call(api.async_refresh_lock, msg["node_id"]))


@_command({vol.Required("type"): "zwave_alarm/lock/settings", vol.Required("node_id"): int,
           vol.Required("settings"): dict})
async def ws_lock_settings(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    lock = _require_lock(hass, call, msg["node_id"])
    unsupported = sorted(set(msg["settings"]) - set(lock.get("supportedSettings", [])))
    if unsupported:
        raise LockUnsupported(f"Lock {msg['node_id']} does not support: {', '.join(unsupported)}")
    return _lock_view(await call(api.async_update_lock_settings, msg["node_id"], msg["settings"]))


@_command({vol.Required("type"): "zwave_alarm/lock/users", vol.Required("node_id"): int})
async def ws_lock_users(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    _require_user_codes(hass, call, msg["node_id"])
    return await call(api.async_list_lock_users, msg["node_id"])


@_command({vol.Required("type"): "zwave_alarm/lock/user/set_code", vol.Required("node_id"): int,
           vol.Required("user_id"): USER_SLOT, vol.Required("code"): CODE_SCHEMA,
           vol.Optional("status"): vol.In(["enabled", "disabled"])})
async def ws_lock_user_set_code(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    lock = _require_user_codes(hass, call, msg["node_id"])
    if msg["user_id"] > lock["capabilities"]["userSlots"]:
        raise LockUnsupported(f"Lock {msg['node_id']} has only {lock['capabilities']['userSlots']} user slots.")
    return await call(
        api.async_set_lock_user_code, msg["node_id"], msg["user_id"], msg["code"],
        status=msg.get("status"), pin_length=(lock.get("settings") or {}).get("pinLength"),
    )


@_command({vol.Required("type"): "zwave_alarm/lock/user/clear_code", vol.Required("node_id"): int,
           vol.Required("user_id"): USER_SLOT})
async def ws_lock_user_clear_code(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    _require_user_codes(hass, call, msg["node_id"])
    await call(api.async_clear_lock_user_code, msg["node_id"], msg["user_id"])


@_command({vol.Required("type"): "zwave_alarm/lock/schedules", vol.Required("node_id"): int,
           vol.Required("user_id"): USER_SLOT})
async def ws_lock_schedules(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> Any:
    """Every schedule slot of one user, for the kinds this lock supports.

    Read one slot at a time: a battery lock answers slowly and drops bursts of Z-Wave traffic.
    """
    lock = _require_lock(hass, call, msg["node_id"])
    flags = {kind: api.lock_supports_schedule(lock, kind) for kind in _SCHEDULE_KINDS}
    if not any(flag is not False for flag in flags.values()):
        raise LockUnsupported(f"Lock {msg['node_id']} ({lock.get('model')}) does not support schedules.")
    _require_secure(lock)
    kinds: dict[str, list[dict[str, Any]]] = {}
    for kind, flag in flags.items():
        if flag is not True:
            continue
        slots = []
        for slot_id in range(1, int((lock.get("scheduleSlots") or {}).get(kind) or 0) + 1):
            slot = await call(api.async_get_lock_schedule, msg["node_id"], msg["user_id"], kind, slot_id)
            slots.append({"slot_id": slot_id, "schedule": slot["schedule"]})
        kinds[kind] = slots
    # Kinds the lock has not reported yet are named, so the panel can say "not reported yet" instead of hiding them.
    return {"user_id": msg["user_id"], "kinds": kinds, "unknown": [k for k, flag in flags.items() if flag is None]}


@_command({vol.Required("type"): "zwave_alarm/lock/schedule/set", vol.Required("node_id"): int,
           vol.Required("user_id"): USER_SLOT, vol.Required("kind"): SCHEDULE_KIND_SCHEMA,
           vol.Required("slot_id"): vol.All(int, vol.Range(min=1)), vol.Required("schedule"): dict})
async def ws_lock_schedule_set(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    lock = _require_schedule_kind(hass, call, msg["node_id"], msg["kind"])
    slots = int((lock.get("scheduleSlots") or {}).get(msg["kind"]) or 0)
    if msg["slot_id"] > slots:
        raise LockUnsupported(f"Lock {msg['node_id']} has only {slots} {msg['kind']} slots.")
    await call(api.async_set_lock_schedule, msg["node_id"], msg["user_id"], msg["kind"], msg["slot_id"], msg["schedule"])


@_command({vol.Required("type"): "zwave_alarm/lock/schedule/clear", vol.Required("node_id"): int,
           vol.Required("user_id"): USER_SLOT, vol.Required("kind"): SCHEDULE_KIND_SCHEMA,
           vol.Required("slot_id"): vol.All(int, vol.Range(min=1))})
async def ws_lock_schedule_clear(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    _require_schedule_kind(hass, call, msg["node_id"], msg["kind"])
    await call(api.async_clear_lock_schedule, msg["node_id"], msg["user_id"], msg["kind"], msg["slot_id"])


@_command({vol.Required("type"): "zwave_alarm/lock/schedule/enabled", vol.Required("node_id"): int,
           vol.Required("user_id"): USER_SLOT, vol.Required("enabled"): bool})
async def ws_lock_schedule_enabled(hass: HomeAssistant, call: _Call, msg: dict[str, Any]) -> None:
    lock = _require_lock(hass, call, msg["node_id"])
    if all(api.lock_supports_schedule(lock, kind) is False for kind in _SCHEDULE_KINDS):
        raise LockUnsupported(f"Lock {msg['node_id']} ({lock.get('model')}) does not support schedules.")
    _require_secure(lock)
    await call(api.async_set_lock_schedules_enabled, msg["node_id"], msg["user_id"], msg["enabled"])


COMMANDS = (
    ws_overview, ws_zone_create, ws_zone_update, ws_zone_delete,
    ws_sensor_assign, ws_sensor_update, ws_sensor_unassign, ws_modes_update, ws_arm, ws_panic, ws_silence, ws_siren_put, ws_siren_delete, ws_user_set_duress_code, ws_user_clear_duress_code,
    ws_events, ws_mode_schedule_list, ws_mode_schedule_create, ws_mode_schedule_update, ws_mode_schedule_delete,
    ws_guest_schedule_list, ws_guest_schedule_create, ws_guest_schedule_update, ws_guest_schedule_delete,
    ws_user_create, ws_user_update, ws_user_delete, ws_user_set_code, ws_user_clear_code,
    ws_keypad_settings_update, ws_lock_mode_settings,
    ws_lock_enroll, ws_lock_unenroll, ws_lock_refresh, ws_lock_settings, ws_lock_users,
    ws_lock_user_set_code, ws_lock_user_clear_code,
    ws_lock_schedules, ws_lock_schedule_set, ws_lock_schedule_clear, ws_lock_schedule_enabled,
)


def async_register_commands(hass: HomeAssistant) -> None:
    for command in COMMANDS:
        websocket_api.async_register_command(hass, command)
