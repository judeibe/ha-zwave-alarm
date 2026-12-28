"""End-to-end tests: a real Home Assistant core against a fake Z-Wave Alarm service (REST + WebSocket)."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pytest
import voluptuous as vol
import zwave_alarm_client as api
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.zwave_alarm.const import CONF_ACCESS_TOKEN, CONF_SSL, DOMAIN

SENSOR = {
    "id": "s1", "zwaveNodeId": 2, "zoneId": "z1", "name": "Front door", "category": "intrusion",
    "currentState": "normal", "batteryLevel": 90, "connectivityStatus": "online", "updatedAt": 0,
}
ZONES = [{"id": "z1", "name": "Downstairs", "sensors": [SENSOR]}]
KEYPAD = {
    "nodeId": 12, "adapterId": "ring-keypad-v2", "label": "Ring Keypad v2",
    "capabilities": ["arm_disarm", "emergency", "indicators", "chime"],
    "chimeSounds": ["double_beep", "guitar", "wind_chimes", "bing_bong", "doorbell"],
    "connectivityStatus": "online", "batteryLevel": 87,
}
BE469 = {
    "nodeId": 21, "model": "BE469", "label": "Front Door Lock", "connectivityStatus": "online", "batteryLevel": 80,
    "supportedSettings": [
        "beeper", "vacationMode", "lockAndLeave", "autoLock", "pinLength",
        "alarmMode", "alertSensitivity", "tamperSensitivity", "kickSensitivity", "localControls",
    ],
    "settings": {
        "beeper": True, "vacationMode": False, "lockAndLeave": False, "autoLock": True, "pinLength": 4,
        "alarmMode": "alert", "alertSensitivity": 3, "tamperSensitivity": 1, "kickSensitivity": 0, "localControls": True,
    },
    "diagnostics": {
        "electronicTransitionCount": 120, "mechanicalTransitionCount": 14, "electronicFailedCount": 2,
        "electronicHighPreloadTransitionCount": 1, "bootloaderVersion": 3,
        "userSlotBitField": [259, 0, 0, 0], "occupiedUserSlots": [1, 2, 9],
    },
    "scheduleSlots": {"weekDay": 7, "yearDay": 7, "dailyRepeating": 7},
    "userSlotCount": 30,
}
BE468 = {
    "nodeId": 22, "model": "BE468", "label": "Back Door Lock", "connectivityStatus": "online", "batteryLevel": 55,
    "supportedSettings": ["beeper", "vacationMode", "lockAndLeave", "autoLock", "pinLength"],
    "settings": {
        "beeper": False, "vacationMode": True, "lockAndLeave": True, "autoLock": False, "pinLength": 6,
        "alarmMode": None, "alertSensitivity": None, "tamperSensitivity": None, "kickSensitivity": None, "localControls": None,
    },
    "diagnostics": {
        "electronicTransitionCount": 3, "mechanicalTransitionCount": 0, "electronicFailedCount": 0,
        "electronicHighPreloadTransitionCount": 0, "bootloaderVersion": 2, "userSlotBitField": [0, 0, 0, 0], "occupiedUserSlots": [],
    },
    "scheduleSlots": {"weekDay": 4, "yearDay": 4, "dailyRepeating": 0},
    "userSlotCount": 30,
}
PANEL = {"mode": "armed_away", "pendingDelayEndsAt": None, "disarmedZoneIds": []}


class FakeService:
    """Serves /panel, /zones, /panel/disarm and /stream; tests push messages via `broadcast`."""

    def __init__(self) -> None:
        self.zones = copy.deepcopy(ZONES)
        self.sockets: list[web.WebSocketResponse] = []
        self.connected = asyncio.Event()
        self.disarm_response: dict[str, Any] = {"mode": "disarmed", "pendingDelayEndsAt": None}
        self.disarm_calls: list[dict] = []
        self.keypads: list[dict] | None = [copy.deepcopy(KEYPAD)]
        self.locks: list[dict] | None = None
        self.lock_calls: list[tuple] = []
        self.lock_status = 200  # non-2xx makes every lock write fail with the matching error body
        self.schedule: dict | None = {"weekday": 1, "startHour": 8, "startMinute": 0, "stopHour": 17, "stopMinute": 30}
        self.keypad_settings: dict | None = {"requireCodeToArm": False}
        self.keypad_settings_calls: list[dict] = []
        self.keypad_settings_status = 200
        self.arm_calls: list[dict] = []
        self.disarm_status = 200
        self.disarm_error_message = ""
        self.retry_after: int | None = None
        self.echo_code = False  # the code route's error message repeats the code it was sent
        self.sensor_calls: list[tuple] = []
        self.sensor_status = 200
        self.mode_schedule_calls: list[tuple] = []
        self.mode_schedules: list[dict] | None = None  # the snapshot's `modeSchedules`; None leaves it out like an older service
        self.mode_schedule_status = 200
        self.event_queries: list[dict] = []
        self.schedule_calls: list[tuple] = []
        self.schedule_status = 200
        self.code_calls: list[tuple] = []
        self.lock_sync: list[dict] | None = None  # a 3.7.0 service answers a code route with 200 {lockSync}
        self.mode_settings_status = 200
        self.code_status = 204
        self.code_error = "code_in_use"
        self.sirens: list[dict] | None = None  # the snapshot's `sirens`; None leaves it out like an older service
        self.siren_calls: list[tuple] = []
        self.siren_status = 200
        self.panic_calls: list[dict] = []
        self.silence_calls = 0
        self.silence_status = 200
        self.alarm_events: list[dict] | None = None  # the snapshot's `alarmEvents`; None leaves it out like an older service
        self.arm_faulted: list[dict] = []  # non-empty: an arm without `bypass` covering them is refused with 409 needs_bypass
        self.modes_calls: list[dict] = []
        self.modes_status = 200
        self.modes: dict | None = {"armed_home": {"entryDelaySec": 60, "exitDelaySec": 60}, "armed_away": {"entryDelaySec": 45, "exitDelaySec": 30}}
        self.chime_calls: list[dict] = []
        self.chime_status = 204
        self.auth_headers: list[str | None] = []
        self.require_token: str | None = None  # set: every request without `Authorization: Bearer <it>` gets 401
        self.seen_auth: list[str | None] = []  # the Authorization header of every request, whatever the route

    def _note(self, request: web.Request) -> None:
        self.auth_headers.append(request.headers.get("Authorization"))

    async def panel(self, request: web.Request) -> web.Response:
        self._note(request)
        return web.json_response(PANEL)

    async def zones_handler(self, request: web.Request) -> web.Response:
        return web.json_response(self.zones)

    async def disarm(self, request: web.Request) -> web.Response:
        self.disarm_calls.append(await request.json())
        if self.disarm_status == 500:
            return web.json_response({"error": {"code": "internal", "message": self.disarm_error_message}}, status=500)
        if self.disarm_status == 429:
            headers = {"Retry-After": str(self.retry_after)} if self.retry_after is not None else {}
            return web.json_response({"error": {"code": "too_many_requests", "message": "slow down"}}, status=429, headers=headers)
        return web.json_response(self.disarm_response)

    async def chime(self, request: web.Request) -> web.Response:
        self._note(request)
        self.chime_calls.append({"node_id": int(request.match_info["node_id"]), **await request.json()})
        if self.chime_status == 204:
            return web.Response(status=204)
        return web.json_response({"error": {"code": "bad_request", "message": "nope"}}, status=self.chime_status)

    async def panic(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json()
        self.panic_calls.append(body)
        kind = {"FIRE": "FIRE_MEDICAL", "MEDICAL": "FIRE_MEDICAL"}.get(body["type"], body["type"])
        return web.json_response(
            {"id": "e-panic", "type": kind, "service": body.get("service"), "triggerDeviceId": None, "startedAt": 100,
             "sirenState": "none" if body["type"] == "MEDICAL" else "sounding", "dispatchState": "queued",
             "cancelledAt": None, "endedAt": None, "details": None},
            status=201,
        )

    async def silence(self, request: web.Request) -> web.Response:
        self._note(request)
        self.silence_calls += 1
        if self.silence_status != 200:
            return web.json_response({"error": {"code": "conflict", "message": "Nothing is sounding."}}, status=409)
        return web.json_response({"silenced": [{**self.alarm_events[0], "sirenState": "silenced"}]})

    async def put_siren(self, request: web.Request) -> web.Response:
        self._note(request)
        node_id, body = int(request.match_info["node_id"]), await request.json()
        self.siren_calls.append(("put", node_id, body))
        if self.siren_status != 200:
            return web.json_response({"error": {"code": "forbidden", "message": "no"}}, status=self.siren_status)
        siren = {"nodeId": node_id, "kind": body["kind"], "name": body.get("name") or f"Siren {node_id}",
                 "durationSec": body.get("durationSec", 600 if body["kind"] != "OUTDOOR" else 180), "createdAt": 1}
        return web.json_response(siren)

    async def delete_siren(self, request: web.Request) -> web.Response:
        self._note(request)
        self.siren_calls.append(("delete", int(request.match_info["node_id"])))
        return web.Response(status=204)

    async def user_code(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json() if request.can_read_body else {}
        self.code_calls.append((request.method, request.match_info["user_id"], request.path.rsplit("/", 1)[-1], body))
        if self.code_status == 204 and self.lock_sync is not None:
            return web.json_response({"lockSync": copy.deepcopy(self.lock_sync)})
        if self.code_status == 204:
            return web.Response(status=204)
        message = f"{body.get('code')} is not allowed" if self.echo_code else "nope"
        return web.json_response({"error": {"code": self.code_error, "message": message}}, status=self.code_status)

    async def put_mode_settings(self, request: web.Request) -> web.Response:
        self._note(request)
        node_id, body = int(request.match_info["node_id"]), await request.json()
        self.lock_calls.append(("mode-settings", node_id, copy.deepcopy(body)))
        if self.mode_settings_status != 200:
            return web.json_response({"error": {"code": "forbidden", "message": "no"}}, status=self.mode_settings_status)
        lock = next(lk for lk in self.locks if lk["nodeId"] == node_id)
        current = lock["modeSettings"]
        actions = {**current["actions"], **body.pop("actions", {})}
        lock["modeSettings"] = {**current, **body, "actions": actions}
        return web.json_response(lock["modeSettings"])

    async def create_user(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json()
        self.code_calls.append(("POST", "", "users", body))
        if self.code_status != 204:
            return web.json_response({"error": {"code": self.code_error, "message": "nope"}}, status=self.code_status)
        return web.json_response(
            {"id": "u-new", "name": body["name"], "role": body["role"], "guestExpiresAt": 1700172800000, "hasCode": True},
            status=201,
        )

    async def user_schedules(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json() if request.can_read_body else {}
        user_id, schedule_id = request.match_info["user_id"], request.match_info.get("schedule_id")
        self.schedule_calls.append((request.method, user_id, schedule_id, body))
        if self.schedule_status != 200:
            code = {400: "bad_request", 404: "not_found"}[self.schedule_status]
            return web.json_response({"error": {"code": code, "message": f"service said {code}"}}, status=self.schedule_status)
        schedule = {"id": schedule_id or "sch1", "userId": user_id, "name": "Cleaners", "days": ["mon"], "allDay": False,
                    "start": "08:00", "end": "17:30", "timeZone": None, "createdAt": 1, **body}
        if request.method == "GET":
            return web.json_response([schedule])
        if request.method == "DELETE":
            return web.Response(status=204)
        return web.json_response(schedule, status=201 if request.method == "POST" else 200)

    async def mode_schedules_handler(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json() if request.can_read_body else {}
        schedule_id = request.match_info.get("schedule_id")
        self.mode_schedule_calls.append((request.method, schedule_id, body))
        if self.mode_schedule_status == 409:
            return web.json_response(
                {"error": {"code": "schedule_conflict", "message": "Clashes.", "conflictsWith": "m-other"}}, status=409
            )
        schedule = {"id": schedule_id or "m-new", "name": "Night", "mode": "armed_home", "time": "22:00", "days": ["mon"],
                    "enabled": True, "timeZone": None, "createdAt": 1, "lastRunAt": None, **body}
        if request.method == "GET":
            return web.json_response([schedule])
        if request.method == "DELETE":
            return web.Response(status=204)
        return web.json_response(schedule, status=201 if request.method == "POST" else 200)

    async def events_handler(self, request: web.Request) -> web.Response:
        self._note(request)
        self.event_queries.append(dict(request.query))
        return web.json_response([{"id": "ev1", "type": "tamper", "source": "system", "sourceUserId": None, "relatedZoneId": None,
                                   "relatedSensorId": None, "details": "Cover removed", "occurredAt": 5, "actor": None,
                                   "deviceId": "s1", "deviceName": "Front door"}])

    async def arm(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json()
        self.arm_calls.append(body)
        pending = [f for f in self.arm_faulted if f["sensorId"] not in body.get("bypass", [])]
        if pending:
            return web.json_response(
                {"error": {"code": "needs_bypass", "message": "Faulted sensors need a bypass.", "faulted": pending}}, status=409
            )
        return web.json_response(
            {"mode": "arming", "armedMode": body["mode"], "pendingDelayEndsAt": None, "exitEndsAt": 1700000060000,
             "bypassedDeviceIds": body.get("bypass", [])}
        )

    async def patch_sensor(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json()
        self.sensor_calls.append((request.match_info["sensor_id"], body))
        if self.sensor_status != 200:
            return web.json_response({"error": {"code": "forbidden", "message": "no"}}, status=self.sensor_status)
        sensor = next(x for z in self.zones for x in z["sensors"] if x["id"] == request.match_info["sensor_id"])
        sensor.update(body)
        return web.json_response(sensor)

    quick_exit_error: tuple[int, str] | None = None
    quick_exit_calls: list[str] = []

    async def post_quick_exit(self, request: web.Request) -> web.Response:
        self._note(request)
        self.quick_exit_calls.append(request.match_info["sensor_id"])
        if self.quick_exit_error:
            status, code = self.quick_exit_error
            return web.json_response({"error": {"code": code, "message": code}}, status=status)
        return web.json_response({"sensorId": request.match_info["sensor_id"], "expiresAt": 1700000005000})

    async def patch_modes(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json()
        self.modes_calls.append(body)
        if self.modes_status != 200:
            return web.json_response({"error": {"code": "bad_request", "message": "no"}}, status=self.modes_status)
        for mode, changes in body.items():
            self.modes[mode] = {**self.modes[mode], **changes}
        return web.json_response(self.modes)

    async def patch_keypad_settings(self, request: web.Request) -> web.Response:
        self._note(request)
        body = await request.json()
        self.keypad_settings_calls.append(body)
        if self.keypad_settings_status != 200:
            return web.json_response({"error": {"code": "forbidden", "message": "no"}}, status=self.keypad_settings_status)
        self.keypad_settings = {**self.keypad_settings, **body}
        return web.json_response(self.keypad_settings)

    def _lock_failure(self) -> web.Response | None:
        if self.lock_status < 300:
            return None
        code = {400: "bad_request", 401: "unauthorized", 404: "not_found", 502: "lock_unavailable"}.get(self.lock_status, "internal")
        return web.json_response({"error": {"code": code, "message": f"lock said {code}"}}, status=self.lock_status)

    async def lock_settings(self, request: web.Request) -> web.Response:
        node_id, body = int(request.match_info["node_id"]), await request.json()
        self.lock_calls.append(("settings", node_id, body))
        if (failure := self._lock_failure()) is not None:
            return failure
        lock = next(lk for lk in self.locks if lk["nodeId"] == node_id)
        lock["settings"] = {**lock["settings"], **body}
        return web.json_response(lock)

    async def lock_schedule(self, request: web.Request) -> web.Response:
        info = request.match_info
        key = (request.method.lower(), int(info["node_id"]), int(info["user_id"]), info["kind"], int(info["slot_id"]))
        self.lock_calls.append((*key, *([await request.json()] if request.method == "PUT" else [])))
        if (failure := self._lock_failure()) is not None:
            return failure
        if request.method == "GET":
            return web.json_response({"kind": key[3], "userId": key[2], "slotId": key[4], "schedule": self.schedule})
        return web.Response(status=204)

    async def lock_state(self, request: web.Request) -> web.Response:
        node_id, body = int(request.match_info["node_id"]), await request.json()
        self.lock_calls.append(("state", node_id, body))
        if (failure := self._lock_failure()) is not None:
            return failure
        # The bolt moves after the lock answers, so the reply still carries the old state; tests push `lock.changed`.
        return web.json_response(next(lk for lk in self.locks if lk["nodeId"] == node_id))

    async def lock_schedules_enabled(self, request: web.Request) -> web.Response:
        info = request.match_info
        self.lock_calls.append(("enabled", int(info["node_id"]), int(info["user_id"]), await request.json()))
        return self._lock_failure() or web.Response(status=204)

    async def stream(self, request: web.Request) -> web.StreamResponse:
        self._note(request)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        snapshot = {"type": "snapshot", "panel": PANEL, "zones": copy.deepcopy(self.zones)}
        if self.keypads is not None:
            snapshot["keypads"] = copy.deepcopy(self.keypads)
        if self.mode_schedules is not None:
            snapshot["modeSchedules"] = copy.deepcopy(self.mode_schedules)
        if self.sirens is not None:
            snapshot["sirens"] = copy.deepcopy(self.sirens)
        if self.alarm_events is not None:
            snapshot["alarmEvents"] = copy.deepcopy(self.alarm_events)
        if self.modes is not None:
            snapshot["modes"] = copy.deepcopy(self.modes)
        if self.keypad_settings is not None:
            snapshot["keypadSettings"] = copy.deepcopy(self.keypad_settings)
        if self.locks is not None:
            snapshot["locks"] = copy.deepcopy(self.locks)
        await ws.send_json(snapshot)
        self.connected.set()
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                break
        return ws

    async def broadcast(self, message: dict) -> None:
        for ws in self.sockets:
            await ws.send_json(message)

    async def drop_connections(self) -> None:
        for ws in self.sockets:
            await ws.close()
        self.sockets.clear()
        self.connected.clear()


def _app(fake: FakeService) -> web.Application:
    """The fake service routes; a second server over the same fake lets a test move the entry to another port."""

    @web.middleware
    async def _auth(request: web.Request, handler):
        header = request.headers.get("Authorization")
        fake.seen_auth.append(header)
        if fake.require_token is not None and header != f"Bearer {fake.require_token}":
            return web.json_response({"error": {"code": "unauthorized", "message": "Invalid token"}}, status=401)
        return await handler(request)

    app = web.Application(middlewares=[_auth])
    app.router.add_get("/api/v1/panel", fake.panel)
    app.router.add_get("/api/v1/zones", fake.zones_handler)
    app.router.add_post("/api/v1/panel/disarm", fake.disarm)
    app.router.add_post("/api/v1/keypads/{node_id}/chime", fake.chime)
    app.router.add_put("/api/v1/sirens/{node_id}", fake.put_siren)
    app.router.add_delete("/api/v1/sirens/{node_id}", fake.delete_siren)
    app.router.add_post("/api/v1/users", fake.create_user)
    app.router.add_put("/api/v1/locks/{node_id}/mode-settings", fake.put_mode_settings)
    app.router.add_route("*", "/api/v1/users/{user_id}/code", fake.user_code)
    app.router.add_route("*", "/api/v1/users/{user_id}/duress-code", fake.user_code)
    app.router.add_route("*", "/api/v1/users/{user_id}/schedules", fake.user_schedules)
    app.router.add_route("*", "/api/v1/users/{user_id}/schedules/{schedule_id}", fake.user_schedules)
    app.router.add_get("/api/v1/events", fake.events_handler)
    app.router.add_route("*", "/api/v1/mode-schedules", fake.mode_schedules_handler)
    app.router.add_route("*", "/api/v1/mode-schedules/{schedule_id}", fake.mode_schedules_handler)
    app.router.add_post("/api/v1/panel/arm", fake.arm)
    app.router.add_post("/api/v1/panel/panic", fake.panic)
    app.router.add_post("/api/v1/panel/silence", fake.silence)
    app.router.add_patch("/api/v1/modes", fake.patch_modes)
    app.router.add_patch("/api/v1/sensors/{sensor_id}", fake.patch_sensor)
    app.router.add_post("/api/v1/sensors/{sensor_id}/quick-exit", fake.post_quick_exit)
    app.router.add_patch("/api/v1/keypad-settings", fake.patch_keypad_settings)
    app.router.add_patch("/api/v1/locks/{node_id}/settings", fake.lock_settings)
    app.router.add_put("/api/v1/locks/{node_id}/state", fake.lock_state)
    app.router.add_put("/api/v1/locks/{node_id}/users/{user_id}/schedules/enabled", fake.lock_schedules_enabled)
    app.router.add_route("*", "/api/v1/locks/{node_id}/users/{user_id}/schedules/{kind}/{slot_id}", fake.lock_schedule)
    app.router.add_get("/api/v1/stream", fake.stream)
    return app


@pytest.fixture
async def service(socket_enabled):
    fake = FakeService()
    server = TestServer(_app(fake), host="127.0.0.1")
    await server.start_server()
    fake.port = server.port
    yield fake
    await server.close()


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations, socket_enabled):
    yield


@pytest.fixture
async def setup(hass: HomeAssistant, service: FakeService):
    """Returns an async factory that adds+sets up an entry, and unloads every entry on teardown.

    Unloading cancels the coordinator's stream task so the fake server can close.
    """
    entries: list[MockConfigEntry] = []

    async def _setup(version: int = 2, **extra: Any) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_HOST: "127.0.0.1", CONF_PORT: service.port, CONF_SSL: False, **extra},
            version=version,
            unique_id=f"127.0.0.1:{service.port}",
        )
        entry.add_to_hass(hass)
        entries.append(entry)
        await hass.config_entries.async_setup(entry.entry_id)
        return entry

    yield _setup

    for entry in entries:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


def _device(hass: HomeAssistant, entry: MockConfigEntry, identifier: str):
    """Look a device up by identifier on both older and newer Home Assistant (`async_get_device` was deprecated)."""
    registry = dr.async_get(hass)
    if hasattr(registry, "async_get_device_by_identifier"):
        return registry.async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)
    return registry.async_get_device(identifiers={(DOMAIN, identifier)})


async def _entity(hass: HomeAssistant, entity_id: str):
    """The state of an entity that is added after the first snapshot; waits for it instead of guessing a delay."""
    for _ in range(100):
        if (state := hass.states.get(entity_id)) is not None:
            return state
        await asyncio.sleep(0.05)
    raise AssertionError(f"{entity_id} never appeared")


async def _settle(hass: HomeAssistant, service: FakeService) -> None:
    await asyncio.wait_for(service.connected.wait(), 5)
    # `connected` is set as the snapshot is sent, not when it has been applied: wait for the coordinator to hold it, so
    # the listeners that add entities (keypads, delays, sirens, ...) have run before a test looks for them.
    for _ in range(100):
        coordinators = list(hass.data.get(DOMAIN, {}).values())
        if coordinators and all(c.data is not None for c in coordinators):
            break
        await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()


async def test_entities_follow_snapshot_and_pushed_events(hass: HomeAssistant, service: FakeService, setup) -> None:
    entry = await setup()
    await _settle(hass, service)

    panel = hass.states.get("alarm_control_panel.zwave_alarm")
    assert panel.state == "armed_away"
    assert hass.states.get("binary_sensor.zwave_alarm_zone_downstairs").state == "off"
    assert hass.states.get("sensor.zwave_alarm_fault_count").state == "0"

    await service.broadcast({"type": "sensor.changed", "sensorId": "s1", "zoneId": "z1", "currentState": "breached", "category": "intrusion"})
    await service.broadcast({"type": "sensor.fault", "sensorId": "s1", "connectivityStatus": "online", "batteryLevel": 5})
    await service.broadcast({
        "type": "panel.changed", "mode": "alarm_triggered", "pendingDelayEndsAt": None,
        "disarmedZoneIds": [], "triggeredBy": {"sensorId": "s1", "zoneId": "z1"},
    })
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    assert hass.states.get("binary_sensor.zwave_alarm_zone_downstairs").state == "on"
    fault = hass.states.get("sensor.zwave_alarm_fault_count")
    assert fault.state == "1"
    assert fault.attributes["sensors"] == [{"name": "Front door", "zone": "Downstairs", "reasons": ["low_battery"]}]
    panel = hass.states.get("alarm_control_panel.zwave_alarm")
    assert panel.state == "triggered"
    assert panel.attributes["triggered_by_zone"] == "Downstairs"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "unavailable"


async def test_zone_restricted_guest_disarm_is_visible(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await service.broadcast({"type": "panel.changed", "mode": "armed_away", "pendingDelayEndsAt": None, "disarmedZoneIds": ["z1"], "triggeredBy": None})
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "armed_away"
    assert hass.states.get("alarm_control_panel.zwave_alarm").attributes["disarmed_zones"] == ["Downstairs"]
    assert hass.states.get("binary_sensor.zwave_alarm_zone_downstairs").attributes["disarmed"] is True


async def test_security_event_entity_exposes_cleared_by(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await service.broadcast({
        "type": "event.recorded",
        "event": {"id": "e1", "type": "alarm_cleared", "occurredAt": 5, "details": "Cleared by Owner"},
    })
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    state = hass.states.get("event.zwave_alarm_security_events")
    assert state.attributes["event_type"] == "alarm_cleared"
    assert state.attributes["details"] == "Cleared by Owner"


async def test_zone_added_later_gets_an_entity(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)
    assert hass.states.get("binary_sensor.zwave_alarm_zone_garage") is None

    service.zones.append({
        "id": "z2", "name": "Garage",
        "sensors": [{**SENSOR, "id": "s2", "zoneId": "z2", "name": "Garage door"}],
    })
    await service.broadcast({"type": "sensor.changed", "sensorId": "s2", "zoneId": "z2", "currentState": "breached", "category": "intrusion"})
    await asyncio.sleep(0.2)
    await hass.async_block_till_done()

    assert hass.states.get("binary_sensor.zwave_alarm_zone_garage").state == "on"


async def test_entities_unavailable_while_disconnected(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await service.drop_connections()
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    for entity_id in (
        "alarm_control_panel.zwave_alarm",
        "binary_sensor.zwave_alarm_zone_downstairs",
        "sensor.zwave_alarm_fault_count",
    ):
        assert hass.states.get(entity_id).state == "unavailable"


async def test_disarm_passes_code_and_updates_state(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(
        "alarm_control_panel", "alarm_disarm", {"entity_id": "alarm_control_panel.zwave_alarm", "code": "1234"}, blocking=True
    )

    assert service.disarm_calls == [{"code": "1234"}]
    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "disarmed"


async def test_no_token_is_sent(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    assert service.auth_headers and set(service.auth_headers) == {None}
    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "armed_away"


async def test_legacy_entry_token_is_dropped(hass: HomeAssistant, service: FakeService, setup) -> None:
    entry = await setup(version=1, access_token="stale-token")
    await _settle(hass, service)

    assert entry.version == 2
    assert "access_token" not in entry.data
    assert set(service.auth_headers) == {None}
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def test_config_flow_asks_only_for_connection_details(hass: HomeAssistant, service: FakeService) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert set(result["data_schema"].schema) == {CONF_HOST, CONF_PORT, CONF_SSL, CONF_ACCESS_TOKEN}

    # Any host and port: a bare IP with no token still works, and no token is stored or sent.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: service.port}
    )
    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_HOST: "127.0.0.1", CONF_PORT: service.port, CONF_SSL: False}
    assert set(service.auth_headers) == {None}
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_config_flow_stores_the_token_and_sends_it(hass: HomeAssistant, service: FakeService) -> None:
    service.require_token = "secret"
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: service.port, CONF_ACCESS_TOKEN: " secret "}
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_ACCESS_TOKEN] == "secret"  # surrounding whitespace is trimmed
    assert "Bearer secret" in service.seen_auth
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_config_flow_rejects_a_missing_or_wrong_token_then_accepts_the_right_one(hass: HomeAssistant, service: FakeService) -> None:
    service.require_token = "secret"
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    base = {CONF_HOST: "127.0.0.1", CONF_PORT: service.port}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], base)
    assert result["type"] == "form" and result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**base, CONF_ACCESS_TOKEN: "wrong"})
    assert result["type"] == "form" and result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**base, CONF_ACCESS_TOKEN: "secret"})
    assert result["type"] == "create_entry"
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_config_flow_unreachable_host_is_cannot_connect(hass: HomeAssistant, service: FakeService) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: 1})
    assert result["type"] == "form" and result["errors"] == {"base": "cannot_connect"}


async def test_entry_token_is_sent_on_every_request_and_the_stream(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.require_token = "secret"
    await setup(access_token="secret")
    await _settle(hass, service)
    await hass.services.async_call(
        "alarm_control_panel", "alarm_disarm", {"entity_id": "alarm_control_panel.zwave_alarm", "code": "1234"}, blocking=True
    )

    assert service.disarm_calls == [{"code": "1234"}]
    assert service.seen_auth and set(service.seen_auth) == {"Bearer secret"}
    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "disarmed"


async def test_an_entry_with_an_empty_token_sends_none(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup(access_token="")
    await _settle(hass, service)
    assert set(service.seen_auth) == {None}


@pytest.mark.parametrize("token", [None, "wrong"])
async def test_setup_with_a_refused_token_starts_reauth_and_creates_no_entities(
    hass: HomeAssistant, service: FakeService, setup, token
) -> None:
    service.require_token = "secret"
    entry = await setup(**({CONF_ACCESS_TOKEN: token} if token else {}))
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert hass.states.get("alarm_control_panel.zwave_alarm") is None
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["reauth"]
    assert not service.sockets


async def test_setup_with_an_unreachable_service_is_retried(hass: HomeAssistant, service: FakeService) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "127.0.0.1", CONF_PORT: 1, CONF_SSL: False}, version=2, unique_id="127.0.0.1:1"
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


async def _rotate_token(hass: HomeAssistant, service: FakeService, monkeypatch, new: str) -> None:
    """The service starts refusing the entry's token; the stream drops and tries to reconnect."""
    monkeypatch.setattr("custom_components.zwave_alarm.coordinator.next_backoff", lambda *a, **k: 0.05)
    service.require_token = new
    await service.drop_connections()
    for _ in range(100):
        if hass.config_entries.flow.async_progress_by_handler(DOMAIN):
            break
        await asyncio.sleep(0.05)
    await hass.async_block_till_done()


async def test_a_token_refused_while_running_starts_reauth_and_stops_retrying(
    hass: HomeAssistant, service: FakeService, setup, monkeypatch
) -> None:
    service.require_token = "secret"
    await setup(access_token="secret")
    await _settle(hass, service)

    await _rotate_token(hass, service, monkeypatch, "rotated")

    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)] == ["reauth"]
    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "unavailable"
    attempts = len(service.seen_auth)
    await asyncio.sleep(0.4)  # many backoff periods
    assert len(service.seen_auth) == attempts  # the retry loop has stopped


async def test_reauth_with_the_new_token_reloads_the_entry(hass: HomeAssistant, service: FakeService, setup, monkeypatch) -> None:
    service.require_token = "secret"
    entry = await setup(access_token="secret")
    await _settle(hass, service)
    await _rotate_token(hass, service, monkeypatch, "rotated")
    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]

    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_ACCESS_TOKEN: "still-wrong"})
    assert result["type"] == "form" and result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_ACCESS_TOKEN: "rotated"})
    assert result["type"] == "abort" and result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    await _settle(hass, service)

    assert entry.data[CONF_ACCESS_TOKEN] == "rotated"
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "armed_away"


async def test_a_token_refused_on_an_action_starts_reauth(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.require_token = "secret"
    entry = await setup(access_token="secret")
    await _settle(hass, service)
    service.require_token = "rotated"

    with pytest.raises(HomeAssistantError, match="access token"):
        await hass.services.async_call(
            DOMAIN, "keypad_chime", {"device_id": _keypad_device_id(hass, entry), "sound": "doorbell"}, blocking=True
        )
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)] == ["reauth"]


async def test_a_forbidden_action_is_an_error_not_a_reauth(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.require_token = "secret"
    entry = await setup(access_token="secret")
    await _settle(hass, service)
    service.chime_status = 403

    with pytest.raises(HomeAssistantError, match="only lets"):
        await hass.services.async_call(
            DOMAIN, "keypad_chime", {"device_id": _keypad_device_id(hass, entry), "sound": "doorbell"}, blocking=True
        )
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_moves_the_entry_and_keeps_its_entities(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.require_token = "secret"
    entry = await setup(access_token="secret")
    await _settle(hass, service)
    entity_registry = er.async_get(hass)
    before = {e.entity_id: (e.unique_id, e.device_id) for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)}
    assert before and entry.unique_id == f"127.0.0.1:{service.port}"
    entry_id = entry.entry_id

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] == "form" and result["step_id"] == "reconfigure"
    assert set(result["data_schema"].schema) == {CONF_HOST, CONF_PORT, CONF_SSL, CONF_ACCESS_TOKEN}
    moved = TestServer(_app(service), host="127.0.0.1")  # the same service, now reachable on another address
    await moved.start_server()
    service.connected.clear()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: moved.port})
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    await _settle(hass, service)

    assert entry.entry_id == entry_id
    assert entry.unique_id == f"127.0.0.1:{moved.port}" != f"127.0.0.1:{service.port}"  # the unique id really moved
    assert entry.data[CONF_PORT] == moved.port
    assert entry.data[CONF_ACCESS_TOKEN] == "secret"  # an empty token field keeps the stored one
    after = {e.entity_id: (e.unique_id, e.device_id) for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)}
    assert after == before  # same entities, same devices: history and automations survive
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "armed_away"
    await hass.config_entries.async_unload(entry.entry_id)
    await moved.close()


async def test_reconfigure_refuses_an_address_another_entry_uses(hass: HomeAssistant, service: FakeService, setup) -> None:
    entry = await setup()
    await _settle(hass, service)
    other = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "hub.local", CONF_PORT: 3000, CONF_SSL: False}, version=2, unique_id="hub.local:3000",
    )
    other.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: "hub.local", CONF_PORT: 3000})
    assert result["type"] == "abort" and result["reason"] == "already_configured"
    assert entry.unique_id == f"127.0.0.1:{service.port}" and entry.data[CONF_HOST] == "127.0.0.1"


async def test_reconfigure_reports_a_bad_address_and_a_bad_token(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.require_token = "secret"
    entry = await setup(access_token="secret")
    await _settle(hass, service)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: 1})
    assert result["type"] == "form" and result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: service.port, CONF_ACCESS_TOKEN: "wrong"}
    )
    assert result["type"] == "form" and result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_ACCESS_TOKEN] == "secret"


async def _push(hass: HomeAssistant, service: FakeService, message: dict) -> None:
    await service.broadcast(message)
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()


async def test_keypad_gets_a_device_and_entities_from_the_snapshot(hass: HomeAssistant, service: FakeService, setup) -> None:
    entry = await setup()
    await _settle(hass, service)

    device = _device(hass, entry, f"{entry.entry_id}_keypad_12")
    assert device.name == "Ring Keypad v2"
    assert device.model == "ring-keypad-v2"
    assert device.via_device_id is not None

    assert hass.states.get("binary_sensor.ring_keypad_v2_connectivity").state == "on"
    assert hass.states.get("sensor.ring_keypad_v2_battery").state == "87"
    assert hass.states.get("event.ring_keypad_v2_keypad_input").state == "unknown"


async def test_keypad_changed_updates_sensors_and_discovers_new_keypads(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await _push(hass, service, {"type": "keypad.changed", "keypad": {**KEYPAD, "connectivityStatus": "offline", "batteryLevel": None}})
    assert hass.states.get("binary_sensor.ring_keypad_v2_connectivity").state == "off"
    assert hass.states.get("sensor.ring_keypad_v2_battery").state == "unknown"

    await _push(hass, service, {"type": "keypad.changed", "keypad": {**KEYPAD, "nodeId": 30, "label": "Hall Keypad"}})
    assert hass.states.get("binary_sensor.hall_keypad_connectivity").state == "on"
    assert hass.states.get("sensor.hall_keypad_battery").state == "87"


async def test_keypad_event_fires_only_that_keypads_event_entity(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)
    await _push(hass, service, {"type": "keypad.changed", "keypad": {**KEYPAD, "nodeId": 30, "label": "Hall Keypad"}})

    await _push(hass, service, {
        "type": "keypad.event", "nodeId": 12, "adapterId": "ring-keypad-v2", "input": {"kind": "emergency", "emergency": "fire"},
    })

    state = hass.states.get("event.ring_keypad_v2_keypad_input")
    assert state.attributes["event_type"] == "emergency"
    assert state.attributes["emergency"] == "fire"
    assert state.attributes["adapter_id"] == "ring-keypad-v2"
    assert hass.states.get("event.hall_keypad_keypad_input").state == "unknown"


async def test_rejected_code_fires_the_keypad_event_with_node_adapter_and_attempts_but_no_code(
    hass: HomeAssistant, service: FakeService, setup
) -> None:
    await setup()
    await _settle(hass, service)
    await _push(hass, service, {"type": "keypad.changed", "keypad": {**KEYPAD, "nodeId": 30, "label": "Hall Keypad"}})

    # A server never sends these, so this also proves nothing code-like is copied through.
    await _push(hass, service, {
        "type": "keypad.event", "nodeId": 12, "adapterId": "ring-keypad-v2",
        "input": {"kind": "code_rejected", "attempts": 2, "code": "4821", "reason": "locked", "userId": "u1"},
    })

    state = hass.states.get("event.ring_keypad_v2_keypad_input")
    assert state.attributes["event_type"] == "code_rejected"
    assert state.attributes["keypad_node_id"] == 12
    assert state.attributes["adapter_id"] == "ring-keypad-v2"
    assert state.attributes["attempts"] == 2
    assert "4821" not in str(state.as_dict()) and "locked" not in str(state.as_dict()) and "u1" not in str(state.as_dict())
    assert hass.states.get("event.hall_keypad_keypad_input").state == "unknown"


async def test_each_rejected_attempt_fires_with_a_rising_count_and_old_kinds_still_work(
    hass: HomeAssistant, service: FakeService, setup
) -> None:
    await setup()
    await _settle(hass, service)

    for attempts in (1, 2, 3):
        await _push(hass, service, {
            "type": "keypad.event", "nodeId": 12, "adapterId": "ring-keypad-v2",
            "input": {"kind": "code_rejected", "attempts": attempts},
        })
        assert hass.states.get("event.ring_keypad_v2_keypad_input").attributes["attempts"] == attempts

    await _push(hass, service, {"type": "keypad.event", "nodeId": 12, "adapterId": "ring-keypad-v2", "input": {"kind": "disarm"}})
    state = hass.states.get("event.ring_keypad_v2_keypad_input")
    assert state.attributes["event_type"] == "disarm"
    assert "attempts" not in state.attributes and "keypad_node_id" not in state.attributes


async def test_a_recorded_rejected_code_reaches_the_security_events_entity(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await _push(hass, service, {"type": "event.recorded", "event": {
        "id": "e1", "type": "keypad_code_rejected", "source": "system", "sourceUserId": None, "details": "Code rejected at keypad",
        "occurredAt": 1_700_000_000_000, "actor": "System", "deviceId": "node-12", "deviceName": "Ring Keypad",
    }})

    state = hass.states.get("event.zwave_alarm_security_events")
    assert state.attributes["event_type"] == "keypad_code_rejected"
    assert state.attributes["device_id"] == "node-12"
    assert state.attributes["details"] == "Code rejected at keypad"


async def test_unknown_keypad_event_kind_is_ignored(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await _push(hass, service, {"type": "keypad.event", "nodeId": 12, "adapterId": "ring-keypad-v2", "input": {"kind": "wave_hello"}})
    await _push(hass, service, {"type": "keypad.event", "nodeId": 12, "adapterId": "ring-keypad-v2", "input": {"kind": "arm_home"}})

    assert hass.states.get("event.ring_keypad_v2_keypad_input").attributes["event_type"] == "arm_home"


async def test_snapshot_without_keypads_creates_none(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.keypads = None
    await setup()
    await _settle(hass, service)

    assert hass.states.get("binary_sensor.ring_keypad_v2_connectivity") is None
    assert hass.states.get("alarm_control_panel.zwave_alarm").state == "armed_away"


async def test_keypad_entities_unavailable_while_disconnected(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await service.drop_connections()
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    for entity_id in (
        "binary_sensor.ring_keypad_v2_connectivity", "sensor.ring_keypad_v2_battery", "event.ring_keypad_v2_keypad_input",
    ):
        assert hass.states.get(entity_id).state == "unavailable"


@pytest.fixture
def chime_calls(service: FakeService) -> list[dict]:
    """Chime requests the fake service received, sent by the real zwave-alarm-client."""
    return service.chime_calls


def _keypad_device_id(hass: HomeAssistant, entry: MockConfigEntry, node_id: int = 12) -> str:
    return _device(hass, entry, f"{entry.entry_id}_keypad_{node_id}").id


async def test_chime_service_calls_the_client(hass: HomeAssistant, service: FakeService, setup, chime_calls) -> None:
    entry = await setup()
    await _settle(hass, service)

    await hass.services.async_call(
        DOMAIN, "keypad_chime", {"device_id": _keypad_device_id(hass, entry), "sound": "doorbell", "volume": 60}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN, "keypad_chime", {"entity_id": "event.ring_keypad_v2_keypad_input", "sound": "guitar"}, blocking=True
    )

    assert chime_calls == [
        {"node_id": 12, "sound": "doorbell", "volume": 60},
        {"node_id": 12, "sound": "guitar"},
    ]


@pytest.mark.parametrize("data", [{"sound": "doorbell", "volume": 100}, {"sound": "doorbell", "volume": -1}, {"volume": 5}])
async def test_chime_service_rejects_bad_data(hass: HomeAssistant, service: FakeService, setup, chime_calls, data) -> None:
    entry = await setup()
    await _settle(hass, service)

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "keypad_chime", {"device_id": _keypad_device_id(hass, entry), **data}, blocking=True)
    assert chime_calls == []


async def test_chime_service_rejects_unsupported_sound_and_capability(hass: HomeAssistant, service: FakeService, setup, chime_calls) -> None:
    entry = await setup()
    await _settle(hass, service)
    await _push(hass, service, {
        "type": "keypad.changed",
        "keypad": {**KEYPAD, "nodeId": 30, "label": "Hall Keypad", "capabilities": ["arm_disarm"], "chimeSounds": []},
    })

    with pytest.raises(ServiceValidationError, match="does not support the sound"):
        await hass.services.async_call(
            DOMAIN, "keypad_chime", {"device_id": _keypad_device_id(hass, entry), "sound": "kazoo"}, blocking=True
        )
    with pytest.raises(ServiceValidationError, match="Hall Keypad does not support chimes"):
        await hass.services.async_call(
            DOMAIN, "keypad_chime", {"device_id": _keypad_device_id(hass, entry, 30), "sound": "doorbell"}, blocking=True
        )
    assert chime_calls == []


async def test_chime_service_needs_a_keypad_target(hass: HomeAssistant, service: FakeService, setup, chime_calls) -> None:
    entry = await setup()
    await _settle(hass, service)
    panel_device = _device(hass, entry, entry.entry_id)

    with pytest.raises(ServiceValidationError, match="No Z-Wave Alarm keypad"):
        await hass.services.async_call(DOMAIN, "keypad_chime", {"device_id": panel_device.id, "sound": "doorbell"}, blocking=True)
    assert chime_calls == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [(404, ServiceValidationError), (400, ServiceValidationError), (401, HomeAssistantError), (500, HomeAssistantError)],
)
async def test_chime_service_maps_client_errors(hass: HomeAssistant, service: FakeService, setup, status, expected) -> None:
    service.chime_status = status
    entry = await setup()
    await _settle(hass, service)

    with pytest.raises(expected) as caught:
        await hass.services.async_call(
            DOMAIN, "keypad_chime", {"device_id": _keypad_device_id(hass, entry), "sound": "doorbell"}, blocking=True
        )
    assert type(caught.value) is expected


async def test_chime_service_maps_unreachable_service(hass: HomeAssistant, service: FakeService, setup, monkeypatch) -> None:
    async def unreachable(*args, **kwargs):
        raise api.CannotConnect

    monkeypatch.setattr(api, "async_chime_keypad", unreachable)
    entry = await setup()
    await _settle(hass, service)

    with pytest.raises(HomeAssistantError, match="Could not reach"):
        await hass.services.async_call(
            DOMAIN, "keypad_chime", {"device_id": _keypad_device_id(hass, entry), "sound": "doorbell"}, blocking=True
        )


# --- Schlage locks -----------------------------------------------------------------------------------------------------


@pytest.fixture
def locks(service: FakeService) -> FakeService:
    """The fake service reporting a BE469 and a BE468; lock writes reach it through the real client."""
    service.locks = [copy.deepcopy(BE469), copy.deepcopy(BE468)]
    return service


def _lock_device_id(hass: HomeAssistant, entry: MockConfigEntry, node_id: int = 21) -> str:
    return _device(hass, entry, f"{entry.entry_id}_lock_{node_id}").id


async def test_be469_gets_every_lock_entity(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)

    device = _device(hass, entry, f"{entry.entry_id}_lock_21")
    assert (device.name, device.manufacturer, device.model) == ("Front Door Lock", "Schlage", "BE469")

    expected = {
        "switch.front_door_lock_beeper": "on",
        "switch.front_door_lock_vacation_mode": "off",
        "switch.front_door_lock_lock_leave": "off",
        "switch.front_door_lock_auto_lock": "on",
        "switch.front_door_lock_local_controls": "on",
        "select.front_door_lock_alarm_mode": "alert",
        "select.front_door_lock_alert_sensitivity": "medium",
        "select.front_door_lock_tamper_sensitivity": "most_sensitive",
        "select.front_door_lock_kick_sensitivity": "unknown",  # 0 means the sensor isn't supported
        "number.front_door_lock_pin_length": "4",
        "sensor.front_door_lock_battery": "80",
        "sensor.front_door_lock_electronic_transitions": "120",
        "sensor.front_door_lock_mechanical_transitions": "14",
        "sensor.front_door_lock_electronic_failed_transitions": "2",
        "sensor.front_door_lock_electronic_high_preload_transitions": "1",
        "sensor.front_door_lock_occupied_user_slots": "3",
        "sensor.front_door_lock_bootloader_version": "3",
        "binary_sensor.front_door_lock_connectivity": "on",
    }
    for entity_id, state in expected.items():
        assert hass.states.get(entity_id).state == state, entity_id
    assert hass.states.get("sensor.front_door_lock_occupied_user_slots").attributes["slots"] == [1, 2, 9]


async def test_entities_are_built_from_supported_settings(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)

    assert hass.states.get("switch.back_door_lock_vacation_mode").state == "on"
    assert hass.states.get("number.back_door_lock_pin_length").state == "6"
    for entity_id in (  # a BE468 lists none of the BE469-only settings, even though it reports them as null
        "switch.back_door_lock_local_controls", "select.back_door_lock_alarm_mode",
        "select.back_door_lock_alert_sensitivity", "select.back_door_lock_tamper_sensitivity",
        "select.back_door_lock_kick_sensitivity",
    ):
        assert hass.states.get(entity_id) is None, entity_id


async def test_unreported_values_are_unknown(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["settings"]["beeper"] = None
    locks.locks[0]["settings"]["pinLength"] = None
    locks.locks[0]["diagnostics"].update(electronicFailedCount=None, occupiedUserSlots=None, bootloaderVersion=None)
    locks.locks[0]["batteryLevel"] = None
    await setup()
    await _settle(hass, service)

    for entity_id in (
        "switch.front_door_lock_beeper", "number.front_door_lock_pin_length", "sensor.front_door_lock_electronic_failed_transitions",
        "sensor.front_door_lock_occupied_user_slots", "sensor.front_door_lock_bootloader_version", "sensor.front_door_lock_battery",
    ):
        assert hass.states.get(entity_id).state == "unknown", entity_id


async def test_snapshot_without_locks_creates_none(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    assert hass.states.get("switch.front_door_lock_beeper") is None


async def test_switch_writes_the_setting_and_updates_at_once(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.front_door_lock_beeper"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.front_door_lock_local_controls"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.back_door_lock_beeper"}, blocking=True)

    assert locks.lock_calls == [
        ("settings", 21, {"beeper": False}),
        ("settings", 21, {"localControls": True}),
        ("settings", 22, {"beeper": True}),
    ]
    assert hass.states.get("switch.front_door_lock_beeper").state == "off"
    assert hass.states.get("switch.back_door_lock_beeper").state == "on"


async def test_selects_write_option_values(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)

    for entity, option in (
        ("alarm_mode", "forced_entry"), ("kick_sensitivity", "least_sensitive"), ("alert_sensitivity", "low"),
    ):
        await hass.services.async_call(
            "select", "select_option", {"entity_id": f"select.front_door_lock_{entity}", "option": option}, blocking=True
        )

    assert locks.lock_calls == [
        ("settings", 21, {"alarmMode": "forced_entry"}),
        ("settings", 21, {"kickSensitivity": 5}),
        ("settings", 21, {"alertSensitivity": 4}),
    ]
    assert hass.states.get("select.front_door_lock_alarm_mode").state == "forced_entry"
    assert hass.states.get("select.front_door_lock_kick_sensitivity").state == "least_sensitive"


async def test_pin_length_is_limited_to_4_through_8(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call("number", "set_value", {"entity_id": "number.front_door_lock_pin_length", "value": 8}, blocking=True)
    for bad in (3, 9):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "number", "set_value", {"entity_id": "number.front_door_lock_pin_length", "value": bad}, blocking=True
            )

    assert locks.lock_calls == [("settings", 21, {"pinLength": 8})]
    assert hass.states.get("number.front_door_lock_pin_length").state == "8"


@pytest.mark.parametrize(("status", "expected", "message"), [
    (400, ServiceValidationError, "lock said bad_request"),
    (404, ServiceValidationError, "lock said not_found"),
    (401, HomeAssistantError, "refused"),
    (502, HomeAssistantError, "did not respond"),  # LockUnavailable, not "service unreachable"
    (500, HomeAssistantError, "Could not reach"),  # the client treats a 5xx as an unreachable service
])
async def test_lock_write_errors_map_to_home_assistant_errors(hass, service, setup, locks, status, expected, message) -> None:
    await setup()
    await _settle(hass, service)
    locks.lock_status = status

    with pytest.raises(expected, match=message) as caught:
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.front_door_lock_beeper"}, blocking=True)
    assert type(caught.value) is expected
    assert hass.states.get("switch.front_door_lock_beeper").state == "on"  # a failed write leaves the state untouched


async def test_unreachable_service_is_reported_as_such(hass, service, setup, locks, monkeypatch) -> None:
    async def unreachable(*args, **kwargs):
        raise api.CannotConnect

    monkeypatch.setattr(api, "async_update_lock_settings", unreachable)
    await setup()
    await _settle(hass, service)

    with pytest.raises(HomeAssistantError, match="Could not reach"):
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.front_door_lock_beeper"}, blocking=True)


async def test_lock_changed_updates_entities_and_discovers_new_locks(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)

    changed = {**BE469, "batteryLevel": 9, "connectivityStatus": "offline",
               "settings": {**BE469["settings"], "vacationMode": True},
               "diagnostics": {**BE469["diagnostics"], "occupiedUserSlots": [4], "electronicFailedCount": 5}}
    await _push(hass, service, {"type": "lock.changed", "lock": changed})
    assert hass.states.get("sensor.front_door_lock_battery").state == "9"
    assert hass.states.get("binary_sensor.front_door_lock_connectivity").state == "off"
    assert hass.states.get("switch.front_door_lock_vacation_mode").state == "on"
    assert hass.states.get("sensor.front_door_lock_occupied_user_slots").state == "1"
    assert hass.states.get("sensor.front_door_lock_electronic_failed_transitions").state == "5"

    await _push(hass, service, {"type": "lock.changed", "lock": {**BE468, "nodeId": 30, "label": "Garage Lock"}})
    assert hass.states.get("switch.garage_lock_beeper").state == "off"
    assert hass.states.get("select.garage_lock_alarm_mode") is None


async def test_lock_entities_unavailable_while_disconnected(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)

    await service.drop_connections()
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()

    for entity_id in (
        "switch.front_door_lock_beeper", "select.front_door_lock_alarm_mode", "number.front_door_lock_pin_length",
        "sensor.front_door_lock_battery", "binary_sensor.front_door_lock_connectivity",
    ):
        assert hass.states.get(entity_id).state == "unavailable"


async def test_set_lock_schedule_sends_the_services_encoding(hass, service, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)

    await hass.services.async_call(DOMAIN, "set_lock_schedule", {
        "device_id": _lock_device_id(hass, entry), "user_id": 3, "slot": 2, "schedule_type": "weekday",
        "weekday": "monday", "start_time": "08:00:00", "end_time": "17:30:00",
    }, blocking=True)
    await hass.services.async_call(DOMAIN, "set_lock_schedule", {
        "device_id": [_lock_device_id(hass, entry)], "user_id": 3, "slot": 1, "schedule_type": "yearday",
        "start": "2026-01-02 00:00:00", "end": "2026-01-09 23:59:00",
    }, blocking=True)
    await hass.services.async_call(DOMAIN, "set_lock_schedule", {
        "device_id": _lock_device_id(hass, entry), "user_id": 4, "slot": 1, "schedule_type": "daily_repeating",
        "weekdays": ["sunday", "friday"], "start_time": "08:00:00", "duration": {"hours": 9, "minutes": 30},
    }, blocking=True)

    assert locks.lock_calls == [
        ("put", 21, 3, "weekDay", 2, {"weekday": 1, "startHour": 8, "startMinute": 0, "stopHour": 17, "stopMinute": 30}),
        ("put", 21, 3, "yearDay", 1, {
            "startYear": 26, "startMonth": 1, "startDay": 2, "startHour": 0, "startMinute": 0,
            "stopYear": 26, "stopMonth": 1, "stopDay": 9, "stopHour": 23, "stopMinute": 59,
        }),
        ("put", 21, 4, "dailyRepeating", 1, {
            "weekdays": [0, 5], "startHour": 8, "startMinute": 0, "durationHour": 9, "durationMinute": 30,
        }),
    ]


@pytest.mark.parametrize(("node_id", "extra", "message"), [
    (21, {"end_time": "07:00:00"}, "Invalid schedule"),  # stop before start
    (21, {"slot": 8}, "slot 8 does not exist"),  # the BE469 has 7 weekday slots
    (22, {"schedule_type": "daily_repeating", "weekdays": ["monday"], "duration": "01:00:00"}, "does not support"),  # the BE468 has none
])
async def test_set_lock_schedule_rejects_bad_requests(hass, service, setup, locks, node_id, extra, message) -> None:
    entry = await setup()
    await _settle(hass, service)
    data = {
        "device_id": _lock_device_id(hass, entry, node_id), "user_id": 3, "slot": 2, "schedule_type": "weekday",
        "weekday": "monday", "start_time": "08:00:00", "end_time": "17:30:00",
    }

    with pytest.raises(ServiceValidationError, match=message):
        await hass.services.async_call(DOMAIN, "set_lock_schedule", {**data, **extra}, blocking=True)
    assert locks.lock_calls == []


async def test_set_lock_schedule_validates_every_target_before_writing(hass, service, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match="slot 6 does not exist"):  # BE469 has 7 slots, BE468 only 4
        await hass.services.async_call(DOMAIN, "set_lock_schedule", {
            "device_id": [_lock_device_id(hass, entry, 21), _lock_device_id(hass, entry, 22)], "user_id": 1, "slot": 6,
            "schedule_type": "weekday", "weekday": "monday", "start_time": "08:00:00", "end_time": "09:00:00",
        }, blocking=True)
    assert locks.lock_calls == []


async def test_schedule_services_need_a_lock_target(hass, service, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match="No Z-Wave Alarm lock"):
        await hass.services.async_call(
            DOMAIN, "set_lock_schedules_enabled", {"device_id": _device(hass, entry, entry.entry_id).id, "user_id": 1, "enabled": True}, blocking=True
        )
    assert locks.lock_calls == []


@pytest.mark.parametrize("data", [
    {"user_id": 0}, {"user_id": 31}, {"slot": 0}, {"schedule_type": "hourly"}, {"weekday": "someday"}, {"start_time": "25:00:00"},
])
async def test_set_lock_schedule_rejects_bad_data(hass, service, setup, locks, data) -> None:
    entry = await setup()
    await _settle(hass, service)
    base = {"device_id": _lock_device_id(hass, entry), "user_id": 1, "slot": 1, "schedule_type": "weekday",
            "weekday": "monday", "start_time": "08:00:00", "end_time": "09:00:00"}

    with pytest.raises((vol.Invalid, ServiceValidationError)):
        await hass.services.async_call(DOMAIN, "set_lock_schedule", {**base, **data}, blocking=True)
    assert locks.lock_calls == []


async def test_year_day_schedule_outside_2000_2099_is_rejected(hass, service, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match="2000 and 2099"):
        await hass.services.async_call(DOMAIN, "set_lock_schedule", {
            "device_id": _lock_device_id(hass, entry), "user_id": 1, "slot": 1, "schedule_type": "yearday",
            "start": "2100-01-01 00:00:00", "end": "2100-01-02 00:00:00",
        }, blocking=True)
    assert locks.lock_calls == []


async def test_clear_lock_schedule_and_enable_disable(hass, service, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)
    device_id = _lock_device_id(hass, entry)

    await hass.services.async_call(
        DOMAIN, "clear_lock_schedule", {"device_id": device_id, "user_id": 3, "slot": 2, "schedule_type": "yearday"}, blocking=True
    )
    await hass.services.async_call(DOMAIN, "set_lock_schedules_enabled", {"device_id": device_id, "enabled": False, "user_id": 3}, blocking=True)
    await hass.services.async_call(DOMAIN, "set_lock_schedules_enabled", {"device_id": device_id, "enabled": True, "user_id": 4}, blocking=True)

    assert locks.lock_calls == [
        ("delete", 21, 3, "yearDay", 2),
        ("enabled", 21, 3, {"enabled": False}),
        ("enabled", 21, 4, {"enabled": True}),
    ]


async def test_get_lock_schedule_returns_the_slot(hass, service, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)

    response = await hass.services.async_call(
        DOMAIN, "get_lock_schedule", {"device_id": _lock_device_id(hass, entry), "user_id": 3, "slot": 1, "schedule_type": "weekday"},
        blocking=True, return_response=True,
    )

    assert response == {"Front Door Lock": {"kind": "weekDay", "userId": 3, "slotId": 1, "schedule": locks.schedule}}
    assert locks.lock_calls == [("get", 21, 3, "weekDay", 1)]


async def test_schedule_service_maps_lock_errors(hass, service, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)
    data = {"device_id": _lock_device_id(hass, entry), "user_id": 3, "slot": 1, "schedule_type": "weekday"}

    locks.lock_status = 400
    with pytest.raises(ServiceValidationError, match="bad_request"):
        await hass.services.async_call(DOMAIN, "clear_lock_schedule", data, blocking=True)
    locks.lock_status = 502
    with pytest.raises(HomeAssistantError, match="did not respond"):
        await hass.services.async_call(DOMAIN, "clear_lock_schedule", data, blocking=True)


SWITCH = "switch.z_wave_alarm_keypad_requires_pin_to_arm"


async def test_keypad_pin_switch_follows_the_snapshot(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.keypad_settings = {"requireCodeToArm": True}
    await setup()
    await _settle(hass, service)

    assert hass.states.get(SWITCH).state == "on"


async def test_keypad_pin_switch_writes_the_setting_and_shows_it_at_once(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)
    assert hass.states.get(SWITCH).state == "off"

    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert service.keypad_settings_calls == [{"requireCodeToArm": True}]
    assert hass.states.get(SWITCH).state == "on"

    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert service.keypad_settings_calls[-1] == {"requireCodeToArm": False}
    assert hass.states.get(SWITCH).state == "off"


async def test_keypad_pin_switch_follows_a_change_made_elsewhere(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await _push(hass, service, {"type": "keypad.settings", "settings": {"requireCodeToArm": True}})

    assert hass.states.get(SWITCH).state == "on"


async def test_keypad_pin_switch_refused_by_the_service_raises_and_stays_put(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.keypad_settings_status = 403
    await setup()
    await _settle(hass, service)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == "off"


async def test_no_keypad_pin_switch_without_keypads_or_on_an_older_service(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.keypads = None
    await setup()
    await _settle(hass, service)
    assert hass.states.get(SWITCH) is None


async def test_no_keypad_pin_switch_when_the_service_has_no_keypad_settings(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.keypad_settings = None
    await setup()
    await _settle(hass, service)
    assert hass.states.get(SWITCH) is None


# --- Lock lifecycle: a device exists only while the service reports (enrolls) the lock -----------------------------------


async def test_paired_locks_never_create_devices_or_entities(hass: HomeAssistant, service: FakeService, setup) -> None:
    """Paired-but-not-enrolled locks are only in `GET /locks/available`; the snapshot carries none, so none exist in HA."""
    service.locks = []
    entry = await setup()
    await _settle(hass, service)

    assert _device(hass, entry, f"{entry.entry_id}_lock_21") is None
    assert not [st for st in hass.states.async_all() if "_lock_" in st.entity_id or "door_lock" in st.entity_id]


async def test_enrolling_adds_and_unenrolling_removes_the_lock_device(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.locks = []
    entry = await setup()
    await _settle(hass, service)

    await _push(hass, service, {"type": "lock.changed", "lock": copy.deepcopy(BE469)})
    assert _device(hass, entry, f"{entry.entry_id}_lock_21") is not None
    assert hass.states.get("sensor.front_door_lock_battery").state == "80"

    await _push(hass, service, {"type": "lock.removed", "nodeId": 21})
    assert _device(hass, entry, f"{entry.entry_id}_lock_21") is None
    assert hass.states.get("sensor.front_door_lock_battery") is None

    await _push(hass, service, {"type": "lock.changed", "lock": copy.deepcopy(BE469)})  # re-enrol
    assert _device(hass, entry, f"{entry.entry_id}_lock_21") is not None
    assert hass.states.get("sensor.front_door_lock_battery").state == "80"


async def test_only_the_unenrolled_lock_loses_its_device(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    entry = await setup()
    await _settle(hass, service)
    await _push(hass, service, {"type": "lock.removed", "nodeId": 21})
    assert _device(hass, entry, f"{entry.entry_id}_lock_21") is None
    assert _device(hass, entry, f"{entry.entry_id}_lock_{BE468['nodeId']}") is not None


async def test_stale_lock_device_is_pruned_on_the_first_snapshot(hass: HomeAssistant, service: FakeService, setup) -> None:
    """A lock unenrolled while HA was down must not linger as a device."""
    service.locks = []
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "127.0.0.1", CONF_PORT: service.port, CONF_SSL: False}, version=2,
        unique_id=f"127.0.0.1:{service.port}",
    )
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{entry.entry_id}_lock_21")}, name="Old lock"
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass, service)
    assert _device(hass, entry, f"{entry.entry_id}_lock_21") is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_an_enrolled_lock_device_cannot_be_deleted_by_hand(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    from custom_components.zwave_alarm import async_remove_config_entry_device

    entry = await setup()
    await _settle(hass, service)
    assert not await async_remove_config_entry_device(hass, entry, _device(hass, entry, f"{entry.entry_id}_lock_21"))
    assert await async_remove_config_entry_device(hass, entry, _device(hass, entry, f"{entry.entry_id}_keypad_12"))


# --- The lock entity ---------------------------------------------------------------------------------------------------


async def test_lock_entity_follows_the_reported_bolt_state(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["locked"] = True
    entry = await setup()
    await _settle(hass, service)

    assert hass.states.get("lock.front_door_lock").state == "locked"
    assert hass.states.get("lock.back_door_lock").state == "unknown"  # the BE468 hasn't reported its bolt

    await _push(hass, service, {"type": "lock.changed", "lock": {**locks.locks[0], "locked": False}})
    assert hass.states.get("lock.front_door_lock").state == "unlocked"
    del entry


async def test_lock_and_unlock_send_the_command_but_wait_for_the_pushed_state(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["locked"] = False
    await setup()
    await _settle(hass, service)

    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    assert locks.lock_calls == [("state", 21, {"locked": True})]
    assert hass.states.get("lock.front_door_lock").state == "locking"  # the reply still showed the old state: not applied

    await _push(hass, service, {"type": "lock.changed", "lock": {**locks.locks[0], "locked": True}})
    assert hass.states.get("lock.front_door_lock").state == "locked"

    await hass.services.async_call("lock", "unlock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    assert locks.lock_calls[-1] == ("state", 21, {"locked": False})


@pytest.mark.parametrize(("status", "expected", "message"), [
    (502, HomeAssistantError, "did not respond"),
    (404, ServiceValidationError, "could not find"),
])
async def test_lock_command_failures_become_clear_errors(hass, service, setup, locks, status, expected, message) -> None:
    await setup()
    await _settle(hass, service)
    locks.lock_status = status
    with pytest.raises(expected, match=message):
        await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)


async def test_lock_entity_goes_away_when_the_lock_is_removed(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)
    assert hass.states.get("lock.front_door_lock") is not None
    await _push(hass, service, {"type": "lock.removed", "nodeId": 21})
    assert hass.states.get("lock.front_door_lock") is None
    assert hass.states.get("lock.back_door_lock") is not None


async def test_schedule_services_refuse_kinds_the_lock_lacks_or_has_not_reported(hass, service, setup, locks) -> None:
    locks.locks[0]["capabilities"] = {
        "secure": True, "userCodes": True, "alarmSettings": True,
        "schedules": {"weekDay": True, "yearDay": False, "dailyRepeating": None},
    }
    await setup()
    await _settle(hass, service)
    device_id = _lock_device_id(hass, hass.config_entries.async_entries(DOMAIN)[0])
    base = {"device_id": device_id, "user_id": 1, "slot": 1}

    with pytest.raises(ServiceValidationError, match="does not support yearday"):
        await hass.services.async_call(DOMAIN, "clear_lock_schedule", {**base, "schedule_type": "yearday"}, blocking=True)
    with pytest.raises(ServiceValidationError, match="has not reported its daily_repeating"):
        await hass.services.async_call(DOMAIN, "clear_lock_schedule", {**base, "schedule_type": "daily_repeating"}, blocking=True)
    assert locks.lock_calls == []


# --- Pending states: locking / unlocking ------------------------------------------------------------------------------


async def _entity_state(hass: HomeAssistant, entity_id: str = "lock.front_door_lock") -> str:
    return hass.states.get(entity_id).state


async def test_locking_shows_until_the_lock_reports_the_bolt_thrown(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["locked"] = False
    await setup()
    await _settle(hass, service)

    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    assert await _entity_state(hass) == "locking"  # the reply still showed the old state: not taken as the new one

    await _push(hass, service, {"type": "lock.changed", "lock": {**locks.locks[0], "locked": True}})
    assert await _entity_state(hass) == "locked"


async def test_unlocking_shows_until_the_lock_reports_the_bolt_retracted(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["locked"] = True
    await setup()
    await _settle(hass, service)

    await hass.services.async_call("lock", "unlock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    assert await _entity_state(hass) == "unlocking"
    await _push(hass, service, {"type": "lock.changed", "lock": {**locks.locks[0], "locked": False}})
    assert await _entity_state(hass) == "unlocked"


async def test_an_unrelated_update_keeps_the_pending_state(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["locked"] = False
    await setup()
    await _settle(hass, service)
    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    await _push(hass, service, {"type": "lock.changed", "lock": {**locks.locks[0], "locked": False, "batteryLevel": 50}})
    assert await _entity_state(hass) == "locking"


async def test_a_jammed_bolt_falls_back_to_the_last_reported_state_after_the_timeout(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.zwave_alarm.lock import LOCK_PENDING_TIMEOUT

    locks.locks[0]["locked"] = False
    await setup()
    await _settle(hass, service)
    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    assert await _entity_state(hass) == "locking"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=LOCK_PENDING_TIMEOUT - 1))
    await hass.async_block_till_done()
    assert await _entity_state(hass) == "locking"  # not yet
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=LOCK_PENDING_TIMEOUT + 1))
    await hass.async_block_till_done()
    assert await _entity_state(hass) == "unlocked"


@pytest.mark.parametrize(("status", "expected"), [(502, HomeAssistantError), (404, ServiceValidationError)])
async def test_a_failed_command_clears_the_pending_state(hass, service, setup, locks, status, expected) -> None:
    locks.locks[0]["locked"] = False
    await setup()
    await _settle(hass, service)
    locks.lock_status = status
    with pytest.raises(expected):
        await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    assert await _entity_state(hass) == "unlocked"


async def test_removal_during_a_pending_state_cancels_the_timer(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["locked"] = False
    await setup()
    await _settle(hass, service)
    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    assert await _entity_state(hass) == "locking"

    await _push(hass, service, {"type": "lock.removed", "nodeId": 21})
    assert hass.states.get("lock.front_door_lock") is None
    await hass.async_block_till_done()  # a leftover timer would fail the test's lingering-timer check


async def test_unloading_during_a_pending_state_cancels_the_timer(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["locked"] = False
    entry = await setup()
    await _settle(hass, service)
    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_locking_an_already_locked_lock_does_not_stay_pending(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    locks.locks[0]["locked"] = True
    await setup()
    await _settle(hass, service)
    await hass.services.async_call("lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True)
    assert locks.lock_calls == [("state", 21, {"locked": True})]
    assert await _entity_state(hass) == "locked"


DELAY = "number.z_wave_alarm_away_exit_delay"


async def test_delay_numbers_follow_the_snapshot(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    assert (await _entity(hass, "number.z_wave_alarm_home_entry_delay")).state == "60"
    assert (await _entity(hass, DELAY)).state == "30"


async def test_delay_number_writes_one_mode_and_shows_it_at_once(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)
    await _entity(hass, DELAY)  # added by a listener after the snapshot; calling the service first can race it

    await hass.services.async_call("number", "set_value", {"entity_id": DELAY, "value": 90}, blocking=True)

    assert service.modes_calls == [{"armed_away": {"exitDelaySec": 90}}]
    assert hass.states.get(DELAY).state == "90"
    assert hass.states.get("number.z_wave_alarm_home_exit_delay").state == "60"


async def test_delay_number_follows_panel_changed(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)
    await _entity(hass, DELAY)
    modes = {**service.modes, "armed_away": {"entryDelaySec": 5, "exitDelaySec": 6}}

    await _push(hass, service, {"type": "panel.changed", "mode": "disarmed", "pendingDelayEndsAt": None, "modes": modes})

    assert hass.states.get("number.z_wave_alarm_away_entry_delay").state == "5"


async def test_delay_number_above_180_is_refused_before_the_service(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)
    await _entity(hass, DELAY)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("number", "set_value", {"entity_id": DELAY, "value": 181}, blocking=True)
    assert service.modes_calls == []


async def test_delay_number_refused_by_the_service_raises_and_stays_put(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.modes_status = 400
    await setup()
    await _settle(hass, service)
    await _entity(hass, DELAY)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("number", "set_value", {"entity_id": DELAY, "value": 90}, blocking=True)
    assert hass.states.get(DELAY).state == "30"


async def test_no_delay_numbers_on_a_service_without_modes(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.modes = None
    await setup()
    await _settle(hass, service)

    assert hass.states.get(DELAY) is None


ALARM = "alarm_control_panel.zwave_alarm"
FRONT_DOOR = {"sensorId": "s1", "name": "Front door", "zoneId": "z1", "reason": "open"}


async def test_arm_refused_for_faulted_sensors_names_them(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.arm_faulted = [FRONT_DOOR]
    await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match=r"Front door \(open\)"):
        await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": ALARM}, blocking=True)
    assert service.arm_calls == [{"mode": "armed_away"}]


async def test_arm_action_bypasses_the_listed_sensors(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.arm_faulted = [FRONT_DOOR]
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(
        DOMAIN, "arm", {"entity_id": ALARM, "mode": "armed_home", "bypass": ["s1"], "source": "app"}, blocking=True
    )

    assert service.arm_calls == [{"mode": "armed_home", "bypass": ["s1"], "source": "app"}]
    attrs = hass.states.get(ALARM).attributes
    assert attrs["bypassed_device_ids"] == ["s1"]
    assert attrs["exit_ends_at"] == 1700000060000
    assert attrs["armed_mode"] == "armed_home"


async def test_arm_action_without_bypass_still_refused_for_other_faults(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.arm_faulted = [FRONT_DOOR, {**FRONT_DOOR, "sensorId": "s2", "name": "Garage", "reason": "offline"}]
    await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match=r"Garage \(offline\)"):
        await hass.services.async_call(DOMAIN, "arm", {"entity_id": ALARM, "mode": "armed_away", "bypass": ["s1"]}, blocking=True)


async def test_panel_changed_carries_timers_and_bypass_to_the_attributes(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await _push(hass, service, {
        "type": "panel.changed", "mode": "alarm_pending", "pendingDelayEndsAt": 5, "entryEndsAt": 5000,
        "exitEndsAt": None, "bypassedDeviceIds": ["s9"],
    })

    attrs = hass.states.get(ALARM).attributes
    assert (attrs["entry_ends_at"], attrs["exit_ends_at"], attrs["bypassed_device_ids"]) == (5000, None, ["s9"])


async def test_a_keypad_missing_from_one_snapshot_does_not_get_its_entities_added_twice(
    hass: HomeAssistant, service: FakeService, setup, caplog: pytest.LogCaptureFixture
) -> None:
    await setup()
    await _settle(hass, service)
    assert hass.states.get("binary_sensor.ring_keypad_v2_connectivity") is not None

    # A snapshot sent before the service rediscovered its keypad (e.g. right after a restart) lists none; the keypad
    # then comes back. Its entities were never removed, so they must not be added a second time.
    await _push(hass, service, {"type": "snapshot", "panel": PANEL, "zones": copy.deepcopy(service.zones), "keypads": []})
    await _push(hass, service, {"type": "keypad.changed", "keypad": copy.deepcopy(KEYPAD)})

    assert "does not generate unique IDs" not in caplog.text
    assert hass.states.get("binary_sensor.ring_keypad_v2_connectivity").state == "on"


BURGLARY_EVENT = {
    "id": "e1", "type": "BURGLARY", "service": None, "triggerDeviceId": "s1", "startedAt": 50, "sirenState": "sounding",
    "dispatchState": "held", "cancelledAt": None, "endedAt": None, "details": None,
}
EVENT_SENSOR = "sensor.zwave_alarm_alarm_event"
SIREN_SENSOR = "binary_sensor.zwave_alarm_siren_sounding"


async def test_alarm_event_entities_follow_the_snapshot_and_the_stream(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.alarm_events = [BURGLARY_EVENT]
    await setup()
    await _settle(hass, service)

    event = await _entity(hass, EVENT_SENSOR)
    assert event.state == "burglary"
    assert event.attributes["siren_state"] == "sounding"
    assert event.attributes["dispatch_state"] == "held"
    assert (await _entity(hass, SIREN_SENSOR)).state == "on"

    await _push(hass, service, {"type": "alarm.event", "event": {**BURGLARY_EVENT, "sirenState": "silenced"}})
    assert hass.states.get(EVENT_SENSOR).attributes["siren_state"] == "silenced"
    assert hass.states.get(SIREN_SENSOR).state == "off"

    await _push(hass, service, {"type": "alarm.event", "event": {**BURGLARY_EVENT, "endedAt": 99}})
    assert hass.states.get(EVENT_SENSOR).state == "none"


async def test_alarm_event_sensor_is_none_on_a_service_without_events(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    assert (await _entity(hass, EVENT_SENSOR)).state == "none"
    assert hass.states.get(SIREN_SENSOR).state == "off"


async def test_panic_action_raises_the_alarm_and_shows_it_at_once(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(DOMAIN, "panic", {"entity_id": ALARM, "type": "sos", "service": "fire"}, blocking=True)

    assert service.panic_calls == [{"type": "SOS", "service": "fire"}]
    assert hass.states.get(EVENT_SENSOR).state == "sos"
    assert hass.states.get(SIREN_SENSOR).state == "on"


async def test_medical_panic_does_not_sound_the_siren(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(DOMAIN, "panic", {"entity_id": ALARM, "type": "medical"}, blocking=True)

    assert service.panic_calls == [{"type": "MEDICAL"}]
    assert hass.states.get(EVENT_SENSOR).state == "fire_medical"
    assert hass.states.get(SIREN_SENSOR).state == "off"


async def test_panic_action_rejects_an_unknown_type(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "panic", {"entity_id": ALARM, "type": "burglary"}, blocking=True)
    assert service.panic_calls == []


async def test_silence_action_mutes_the_siren_but_keeps_the_event(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.alarm_events = [BURGLARY_EVENT]
    await setup()
    await _settle(hass, service)
    await _entity(hass, SIREN_SENSOR)

    await hass.services.async_call(DOMAIN, "silence", {"entity_id": ALARM}, blocking=True)

    assert service.silence_calls == 1
    assert hass.states.get(SIREN_SENSOR).state == "off"
    assert hass.states.get(EVENT_SENSOR).state == "burglary"


async def test_silence_with_nothing_sounding_raises(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.silence_status = 409
    await setup()
    await _settle(hass, service)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "silence", {"entity_id": ALARM}, blocking=True)


OUTDOOR = {"nodeId": 14, "kind": "OUTDOOR", "name": "Garden", "durationSec": 180, "createdAt": 1}
BASE_SIREN = {"nodeId": 3, "kind": "BASE", "name": "Base", "durationSec": 600, "createdAt": 1}
GARDEN_DURATION = "number.zwave_alarm_siren_14_duration"


async def test_outdoor_siren_gets_a_duration_number_and_the_base_siren_a_read_only_sensor(
    hass: HomeAssistant, service: FakeService, setup
) -> None:
    service.sirens = [OUTDOOR, BASE_SIREN]
    await setup()
    await _settle(hass, service)

    assert (await _entity(hass, GARDEN_DURATION)).state == "180"
    assert (await _entity(hass, "sensor.zwave_alarm_siren_3_duration")).state == "600"
    assert hass.states.get("number.zwave_alarm_siren_3_duration") is None


async def test_siren_duration_number_writes_the_outdoor_siren(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.sirens = [OUTDOOR]
    await setup()
    await _settle(hass, service)
    await _entity(hass, GARDEN_DURATION)

    await hass.services.async_call("number", "set_value", {"entity_id": GARDEN_DURATION, "value": 300}, blocking=True)

    assert service.siren_calls == [("put", 14, {"kind": "OUTDOOR", "durationSec": 300})]
    assert hass.states.get(GARDEN_DURATION).state == "300"


async def test_siren_duration_follows_the_stream_and_a_removed_siren_goes_unavailable(
    hass: HomeAssistant, service: FakeService, setup
) -> None:
    service.sirens = [OUTDOOR]
    await setup()
    await _settle(hass, service)
    await _entity(hass, GARDEN_DURATION)

    await _push(hass, service, {"type": "siren.changed", "siren": {**OUTDOOR, "durationSec": 90}})
    assert hass.states.get(GARDEN_DURATION).state == "90"

    await _push(hass, service, {"type": "siren.removed", "nodeId": 14})
    assert hass.states.get(GARDEN_DURATION).state == "unavailable"


async def test_set_siren_action_enrolls_a_siren_and_remove_siren_removes_it(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(
        DOMAIN, "set_siren", {"entity_id": ALARM, "node_id": 14, "kind": "outdoor", "name": "Garden", "duration": 120}, blocking=True
    )
    assert service.siren_calls == [("put", 14, {"kind": "OUTDOOR", "name": "Garden", "durationSec": 120})]
    assert (await _entity(hass, GARDEN_DURATION)).state == "120"

    await hass.services.async_call(DOMAIN, "remove_siren", {"entity_id": ALARM, "node_id": 14}, blocking=True)
    assert service.siren_calls[-1] == ("delete", 14)
    assert hass.states.get(GARDEN_DURATION).state == "unavailable"


async def test_set_siren_refuses_a_duration_on_a_base_siren(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match="outdoor"):
        await hass.services.async_call(
            DOMAIN, "set_siren", {"entity_id": ALARM, "node_id": 3, "kind": "base", "duration": 120}, blocking=True
        )
    assert service.siren_calls == []


async def test_set_siren_refused_by_the_service_raises(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.siren_status = 403
    await setup()
    await _settle(hass, service)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "set_siren", {"entity_id": ALARM, "node_id": 14, "kind": "outdoor"}, blocking=True)


TAMPER = "binary_sensor.zwave_alarm_tamper_front_door"


async def test_tamper_sensor_follows_the_snapshot_and_sensor_fault(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.zones[0]["sensors"][0]["tampered"] = False
    await setup()
    await _settle(hass, service)
    sensor_id = service.zones[0]["sensors"][0]["id"]
    assert (await _entity(hass, TAMPER)).state == "off"

    await _push(hass, service, {
        "type": "sensor.fault", "sensorId": sensor_id, "connectivityStatus": "online", "batteryLevel": 90, "tampered": True,
    })
    assert hass.states.get(TAMPER).state == "on"
    assert hass.states.get("sensor.zwave_alarm_fault_count").state == "1"


async def test_tamper_sensor_is_unknown_on_a_service_that_does_not_report_it(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    assert (await _entity(hass, TAMPER)).state == "unknown"


async def test_set_user_code_action_sends_both_codes_and_logs_neither(hass: HomeAssistant, service: FakeService, setup, caplog) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(DOMAIN, "set_user_code", {"user_id": "u1", "code": "4821", "confirm_code": "4821"}, blocking=True)

    assert service.code_calls == [("PUT", "u1", "code", {"code": "4821", "confirmCode": "4821"})]
    assert "4821" not in caplog.text


async def test_clear_user_code_and_the_duress_code_actions(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(DOMAIN, "clear_user_code", {"user_id": "u1"}, blocking=True)
    await hass.services.async_call(DOMAIN, "set_duress_code", {"user_id": "u1", "code": "2468"}, blocking=True)
    await hass.services.async_call(DOMAIN, "clear_duress_code", {"user_id": "u1"}, blocking=True)

    assert [(m, path) for m, _, path, _ in service.code_calls] == [("DELETE", "code"), ("PUT", "duress-code"), ("DELETE", "duress-code")]
    assert service.code_calls[1][3] == {"code": "2468"}


@pytest.mark.parametrize("bad", ["123", "12345", "12a4", ""])
async def test_code_actions_reject_a_code_that_is_not_four_digits_without_quoting_it(
    hass: HomeAssistant, service: FakeService, setup, bad
) -> None:
    await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "set_user_code", {"user_id": "u1", "code": bad}, blocking=True)
    assert bad == "" or bad not in str(err.value)
    assert service.code_calls == []


@pytest.mark.parametrize(
    ("status", "error", "message"),
    [(409, "code_in_use", "already uses that code"), (409, "code_limit", "most codes"), (429, "too_many_requests", "Too many attempts")],
)
async def test_code_actions_explain_a_refused_code(
    hass: HomeAssistant, service: FakeService, setup, status, error, message
) -> None:
    service.code_status, service.code_error = status, error
    await setup()
    await _settle(hass, service)

    with pytest.raises((ServiceValidationError, HomeAssistantError), match=message):
        await hass.services.async_call(DOMAIN, "set_user_code", {"user_id": "u1", "code": "4821"}, blocking=True)


async def test_create_installer_returns_the_expiry_but_never_the_code(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    result = await hass.services.async_call(
        DOMAIN, "create_installer", {"name": "Pat", "code": "4821", "confirm_code": "4821"}, blocking=True, return_response=True
    )

    assert result == {"user_id": "u-new", "name": "Pat", "role": "installer", "expires_at": 1700172800000}
    assert "4821" not in str(result)
    assert service.code_calls == [("POST", "", "users", {"name": "Pat", "role": "installer", "code": "4821", "confirmCode": "4821"})]


async def test_code_actions_are_administrator_only(hass: HomeAssistant, service: FakeService, setup, hass_read_only_user) -> None:
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    await setup()
    await _settle(hass, service)

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "set_user_code", {"user_id": "u1", "code": "4821"}, blocking=True, context=Context(user_id=hass_read_only_user.id)
        )
    assert service.code_calls == []


async def test_add_guest_schedule_sends_home_assistants_time_zone_and_trims_times(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    result = await hass.services.async_call(
        DOMAIN, "add_guest_schedule",
        {"user_id": "g1", "name": "Cleaners", "days": ["mon", "thu"], "start": "08:00:00", "end": "17:30:00"},
        blocking=True, return_response=True,
    )

    method, user_id, _, body = service.schedule_calls[0]
    assert (method, user_id) == ("POST", "g1")
    assert body == {"name": "Cleaners", "days": ["mon", "thu"], "start": "08:00", "end": "17:30", "timeZone": hass.config.time_zone}
    assert result["id"] == "sch1"


async def test_add_guest_schedule_lets_the_caller_choose_the_time_zone_and_all_day(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(
        DOMAIN, "add_guest_schedule",
        {"user_id": "g1", "name": "Weekend", "days": ["sat", "sun"], "all_day": True, "time_zone": "America/Chicago"},
        blocking=True, return_response=True,
    )

    assert service.schedule_calls[0][3] == {"name": "Weekend", "days": ["sat", "sun"], "allDay": True, "timeZone": "America/Chicago"}


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"name": "x", "days": ["mon"]}, "start and an end"),
        ({"name": "x", "days": ["mon"], "start": "08:00", "end": "08:00"}, "differ"),
        ({"name": "x", "days": ["mon", "mon"], "all_day": True}, "once"),
    ],
)
async def test_add_guest_schedule_explains_a_schedule_the_service_would_refuse(
    hass: HomeAssistant, service: FakeService, setup, data, message
) -> None:
    await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match=message):
        await hass.services.async_call(DOMAIN, "add_guest_schedule", {"user_id": "g1", **data}, blocking=True, return_response=True)
    assert service.schedule_calls == []


async def test_list_update_and_remove_guest_schedule_actions(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    listed = await hass.services.async_call(DOMAIN, "list_guest_schedules", {"user_id": "g1"}, blocking=True, return_response=True)
    assert [s["id"] for s in listed["schedules"]] == ["sch1"]

    await hass.services.async_call(
        DOMAIN, "update_guest_schedule", {"user_id": "g1", "schedule_id": "sch1", "name": "Renamed"}, blocking=True, return_response=True
    )
    assert service.schedule_calls[-1] == ("PATCH", "g1", "sch1", {"name": "Renamed"})  # only what was passed

    await hass.services.async_call(DOMAIN, "remove_guest_schedule", {"user_id": "g1", "schedule_id": "sch1"}, blocking=True)
    assert service.schedule_calls[-1][:3] == ("DELETE", "g1", "sch1")


async def test_update_guest_schedule_needs_a_change(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match="at least one"):
        await hass.services.async_call(
            DOMAIN, "update_guest_schedule", {"user_id": "g1", "schedule_id": "sch1"}, blocking=True, return_response=True
        )


@pytest.mark.parametrize(("status", "message"), [(400, "service said bad_request"), (404, "could not find")])
async def test_guest_schedule_errors_are_explained(hass: HomeAssistant, service: FakeService, setup, status, message) -> None:
    service.schedule_status = status
    await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match=message):
        await hass.services.async_call(DOMAIN, "remove_guest_schedule", {"user_id": "g1", "schedule_id": "nope"}, blocking=True)


async def test_guest_schedule_actions_are_administrator_only(hass: HomeAssistant, service: FakeService, setup, hass_read_only_user) -> None:
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    await setup()
    await _settle(hass, service)

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "list_guest_schedules", {"user_id": "g1"}, blocking=True, return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )


NIGHT = {"id": "m1", "name": "Night", "mode": "armed_home", "time": "22:00", "days": ["mon", "tue"], "enabled": True,
         "timeZone": "America/Chicago", "createdAt": 1, "lastRunAt": 99}
NIGHT_SWITCH = "switch.zwave_alarm_schedule_night"


async def test_mode_schedule_switch_follows_the_snapshot_and_shows_the_schedule(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.mode_schedules = [NIGHT]
    await setup()
    await _settle(hass, service)

    state = await _entity(hass, NIGHT_SWITCH)
    assert state.state == "on"
    assert (state.attributes["mode"], state.attributes["time"], state.attributes["days"]) == ("armed_home", "22:00", ["mon", "tue"])
    assert (state.attributes["time_zone"], state.attributes["last_run_at"]) == ("America/Chicago", 99)


async def test_mode_schedule_switch_toggles_enabled_and_follows_the_stream(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.mode_schedules = [NIGHT]
    await setup()
    await _settle(hass, service)
    await _entity(hass, NIGHT_SWITCH)

    await hass.services.async_call("switch", "turn_off", {"entity_id": NIGHT_SWITCH}, blocking=True)
    assert service.mode_schedule_calls == [("PATCH", "m1", {"enabled": False})]
    assert hass.states.get(NIGHT_SWITCH).state == "off"

    await _push(hass, service, {"type": "mode-schedule.changed", "schedule": {**NIGHT, "enabled": True, "time": "23:00"}})
    assert hass.states.get(NIGHT_SWITCH).state == "on" and hass.states.get(NIGHT_SWITCH).attributes["time"] == "23:00"

    await _push(hass, service, {"type": "mode-schedule.removed", "id": "m1"})
    assert hass.states.get(NIGHT_SWITCH).state == "unavailable"


async def test_add_mode_schedule_uses_home_assistants_time_zone_and_trims_the_time(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    result = await hass.services.async_call(
        DOMAIN, "add_mode_schedule", {"name": "Night", "mode": "armed_home", "time": "22:00:00", "days": ["mon", "fri"]},
        blocking=True, return_response=True,
    )

    _, _, body = service.mode_schedule_calls[0]
    assert body == {"name": "Night", "mode": "armed_home", "time": "22:00", "days": ["mon", "fri"], "timeZone": hass.config.time_zone}
    assert result["id"] == "m-new"
    assert (await _entity(hass, "switch.zwave_alarm_schedule_night")).state == "on"  # published at once


async def test_mode_schedule_actions_list_update_and_remove(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.mode_schedules = [NIGHT]
    await setup()
    await _settle(hass, service)

    listed = await hass.services.async_call(DOMAIN, "list_mode_schedules", {}, blocking=True, return_response=True)
    assert [x["id"] for x in listed["schedules"]] == ["m-new"]
    await hass.services.async_call(DOMAIN, "update_mode_schedule", {"schedule_id": "m1", "enabled": False}, blocking=True, return_response=True)
    assert service.mode_schedule_calls[-1] == ("PATCH", "m1", {"enabled": False})
    await hass.services.async_call(DOMAIN, "remove_mode_schedule", {"schedule_id": "m1"}, blocking=True)
    assert service.mode_schedule_calls[-1][:2] == ("DELETE", "m1")


async def test_a_clashing_mode_schedule_is_explained(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.mode_schedule_status = 409
    await setup()
    await _settle(hass, service)

    with pytest.raises(ServiceValidationError, match=r"Another enabled schedule \(m-other\)"):
        await hass.services.async_call(
            DOMAIN, "add_mode_schedule", {"name": "Night", "mode": "armed_home", "time": "22:00", "days": ["mon"]},
            blocking=True, return_response=True,
        )


@pytest.mark.parametrize("data", [{"mode": "armed_night"}, {"days": []}])
async def test_update_mode_schedule_rejects_a_bad_field_before_the_service(hass: HomeAssistant, service: FakeService, setup, data) -> None:
    await setup()
    await _settle(hass, service)

    with pytest.raises((ServiceValidationError, vol.Invalid)):
        await hass.services.async_call(DOMAIN, "update_mode_schedule", {"schedule_id": "m1", **data}, blocking=True, return_response=True)
    assert service.mode_schedule_calls == []


async def test_get_history_sends_the_filters_and_returns_who_and_which_device(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    result = await hass.services.async_call(
        DOMAIN, "get_history", {"event_type": ["tamper", "code_changed"], "device_id": "s1", "limit": 20}, blocking=True, return_response=True
    )

    query = service.event_queries[0]
    assert query["type"] == "tamper,code_changed" and query["deviceId"] == "s1" and query["limit"] == "20"
    assert result["events"][0]["deviceName"] == "Front door"


async def test_new_event_types_reach_the_security_event_entity_with_actor_and_device(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    await _push(hass, service, {"type": "event.recorded", "event": {
        "id": "e9", "type": "mode_schedule_applied", "occurredAt": 7, "details": "Night", "actor": "Schedule Night",
        "deviceId": None, "deviceName": None}})

    state = hass.states.get("event.zwave_alarm_security_events")
    assert state.attributes["event_type"] == "mode_schedule_applied"
    assert state.attributes["actor"] == "Schedule Night"


async def test_history_and_schedule_actions_are_administrator_only(hass: HomeAssistant, service: FakeService, setup, hass_read_only_user) -> None:
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    await setup()
    await _settle(hass, service)

    for name, data in (("get_history", {}), ("list_mode_schedules", {}), ("remove_mode_schedule", {"schedule_id": "m1"})):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(DOMAIN, name, data, blocking=True, return_response=name != "remove_mode_schedule",
                                           context=Context(user_id=hass_read_only_user.id))
    assert service.mode_schedule_calls == [] and service.event_queries == []


MODE_SETTINGS = {"armOnLockWithCode": False, "armOnOneTouch": True, "disarmOnUnlock": False,
                 "actions": {"disarmed": None, "armed_home": "lock", "armed_away": None}}


def _lock_with_mode_settings(service: FakeService) -> FakeService:
    service.locks = [{**copy.deepcopy(BE469), "modeSettings": copy.deepcopy(MODE_SETTINGS)}]
    return service


async def test_lock_mode_entities_follow_the_snapshot(hass: HomeAssistant, service: FakeService, setup) -> None:
    _lock_with_mode_settings(service)
    await setup()
    await _settle(hass, service)

    await _entity(hass, "switch.front_door_lock_arm_on_lock_with_code")
    states = {s.entity_id: s.state for s in hass.states.async_all() if "front_door_lock" in s.entity_id}
    assert states["switch.front_door_lock_arm_on_lock_with_code"] == "off"
    assert states["switch.front_door_lock_arm_on_one_touch_lock"] == "on"
    assert states["switch.front_door_lock_disarm_on_unlock"] == "off"
    assert states["select.front_door_lock_when_disarmed"] == "none"
    assert states["select.front_door_lock_when_home"] == "lock"
    assert states["select.front_door_lock_when_away"] == "none"


async def test_a_lock_without_mode_settings_gets_none_of_them(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)

    assert not [s for s in hass.states.async_all() if "arm_on_lock" in s.entity_id or "when_away" in s.entity_id]


async def test_lock_mode_switch_writes_one_field(hass: HomeAssistant, service: FakeService, setup) -> None:
    _lock_with_mode_settings(service)
    await setup()
    await _settle(hass, service)
    await _entity(hass, "switch.front_door_lock_arm_on_lock_with_code")

    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.front_door_lock_arm_on_lock_with_code"}, blocking=True)

    assert service.lock_calls == [("mode-settings", 21, {"armOnLockWithCode": True})]
    assert hass.states.get("switch.front_door_lock_arm_on_lock_with_code").state == "on"


async def test_lock_mode_select_changes_only_its_mode_and_none_clears_it(hass: HomeAssistant, service: FakeService, setup) -> None:
    _lock_with_mode_settings(service)
    await setup()
    await _settle(hass, service)
    await _entity(hass, "select.front_door_lock_when_away")

    await hass.services.async_call("select", "select_option", {"entity_id": "select.front_door_lock_when_away", "option": "unlock"}, blocking=True)
    await hass.services.async_call("select", "select_option", {"entity_id": "select.front_door_lock_when_home", "option": "none"}, blocking=True)

    assert service.lock_calls == [("mode-settings", 21, {"actions": {"armed_away": "unlock"}}), ("mode-settings", 21, {"actions": {"armed_home": None}})]
    assert hass.states.get("select.front_door_lock_when_away").state == "unlock"
    assert hass.states.get("select.front_door_lock_when_home").state == "none"


async def test_a_member_cannot_change_a_lock_automation_and_the_entity_keeps_its_value(hass: HomeAssistant, service: FakeService, setup) -> None:
    _lock_with_mode_settings(service)
    service.mode_settings_status = 403
    await setup()
    await _settle(hass, service)
    await _entity(hass, "switch.front_door_lock_arm_on_lock_with_code")

    with pytest.raises(HomeAssistantError, match="administrator or installer"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.front_door_lock_arm_on_lock_with_code"}, blocking=True)
    assert hass.states.get("switch.front_door_lock_arm_on_lock_with_code").state == "off"


async def test_lock_event_fires_on_the_locks_activity_entity_with_who_and_how(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)
    activity = "event.front_door_lock_activity"
    await _entity(hass, activity)

    await _push(hass, service, {"type": "lock.event", "nodeId": 21, "kind": "armed", "userId": "u1", "method": "keypad"})
    state = hass.states.get(activity)
    assert (state.attributes["event_type"], state.attributes["user_id"], state.attributes["method"]) == ("armed", "u1", "keypad")

    before = state.state
    await _push(hass, service, {"type": "lock.event", "nodeId": 22, "kind": "locked", "userId": None, "method": "manual"})  # another lock
    await _push(hass, service, {"type": "lock.event", "nodeId": 21, "kind": "exploded", "userId": None, "method": "manual"})  # unknown kind
    assert hass.states.get(activity).state == before


async def test_set_user_code_returns_each_locks_result_and_names_the_failed_one(hass: HomeAssistant, service: FakeService, setup, locks, caplog) -> None:
    service.lock_sync = [{"nodeId": 21, "slot": 3, "status": "synced"}, {"nodeId": 22, "slot": 3, "status": "failed", "message": "lock asleep"}]
    await setup()
    await _settle(hass, service)

    result = await hass.services.async_call(
        DOMAIN, "set_user_code", {"user_id": "u1", "code": "4821", "confirm_code": "4821"}, blocking=True, return_response=True
    )

    assert [(x["lock"], x["status"]) for x in result["lock_sync"]] == [("Front Door Lock", "synced"), ("Back Door Lock", "failed")]
    assert result["lock_sync"][1]["message"] == "lock asleep"
    assert "4821" not in str(result) and "4821" not in caplog.text


async def test_clear_user_code_returns_the_lock_results_and_an_older_service_returns_none(hass: HomeAssistant, service: FakeService, setup, locks) -> None:
    await setup()
    await _settle(hass, service)

    old = await hass.services.async_call(DOMAIN, "clear_user_code", {"user_id": "u1"}, blocking=True, return_response=True)
    assert old == {"lock_sync": []}  # a 204 from a service before 3.7.0

    service.lock_sync = [{"nodeId": 21, "slot": 3, "status": "synced"}]
    new = await hass.services.async_call(DOMAIN, "clear_user_code", {"user_id": "u1"}, blocking=True, return_response=True)
    assert new["lock_sync"][0]["status"] == "synced"


def _with_chirps(service: FakeService) -> FakeService:
    service.modes = {
        "armed_home": {"entryDelaySec": 60, "exitDelaySec": 60, "chirpsEnabled": False},
        "armed_away": {"entryDelaySec": 45, "exitDelaySec": 30, "chirpsEnabled": True},
        "disarmed": {"chirpsEnabled": False},
    }
    service.keypad_settings = {"requireCodeToArm": False, "volume": 55}
    service.zones[0]["sensors"][0]["chirpTone"] = "double_beep"
    return service


async def test_chirp_switches_follow_the_snapshot_and_a_service_without_chirps_gets_none(hass: HomeAssistant, service: FakeService, setup) -> None:
    _with_chirps(service)
    await setup()
    await _settle(hass, service)

    assert (await _entity(hass, "switch.z_wave_alarm_chirps_when_armed_away")).state == "on"
    assert hass.states.get("switch.z_wave_alarm_chirps_when_armed_home").state == "off"
    assert hass.states.get("switch.z_wave_alarm_chirps_when_disarmed").state == "off"


async def test_no_chirp_switches_before_service_3_8(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    assert not [s for s in hass.states.async_all() if "chirps_when" in s.entity_id]


async def test_chirp_switch_sends_only_its_mode_and_follows_panel_changed(hass: HomeAssistant, service: FakeService, setup) -> None:
    _with_chirps(service)
    await setup()
    await _settle(hass, service)
    await _entity(hass, "switch.z_wave_alarm_chirps_when_disarmed")

    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.z_wave_alarm_chirps_when_disarmed"}, blocking=True)
    assert service.modes_calls == [{"disarmed": {"chirpsEnabled": True}}]
    assert hass.states.get("switch.z_wave_alarm_chirps_when_disarmed").state == "on"

    await _push(hass, service, {"type": "panel.changed", "mode": "disarmed", "pendingDelayEndsAt": None,
                                "modes": {**service.modes, "armed_away": {**service.modes["armed_away"], "chirpsEnabled": False}}})
    assert hass.states.get("switch.z_wave_alarm_chirps_when_armed_away").state == "off"


async def test_a_refused_chirp_change_says_it_needs_an_administrator_and_keeps_the_value(hass: HomeAssistant, service: FakeService, setup) -> None:
    _with_chirps(service)
    service.modes_status = 403
    await setup()
    await _settle(hass, service)
    await _entity(hass, "switch.z_wave_alarm_chirps_when_disarmed")

    with pytest.raises(HomeAssistantError, match="only lets an administrator make this mode setting"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.z_wave_alarm_chirps_when_disarmed"}, blocking=True)
    assert hass.states.get("switch.z_wave_alarm_chirps_when_disarmed").state == "off"



async def test_the_chirp_tone_action_and_a_refusal(hass: HomeAssistant, service: FakeService, setup) -> None:
    _with_chirps(service)
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(DOMAIN, "set_sensor_chirp_tone", {"sensor_id": "s1", "tone": "guitar"}, blocking=True)
    assert service.sensor_calls == [("s1", {"chirpTone": "guitar"})]
    service.sensor_status = 403
    with pytest.raises(HomeAssistantError, match="administrator"):
        await hass.services.async_call(DOMAIN, "set_sensor_chirp_tone", {"sensor_id": "s1", "tone": "doorbell"}, blocking=True)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "set_sensor_chirp_tone", {"sensor_id": "s1", "tone": "siren"}, blocking=True)


async def test_keypad_volume_number_follows_the_snapshot_and_writes(hass: HomeAssistant, service: FakeService, setup) -> None:
    _with_chirps(service)
    await setup()
    await _settle(hass, service)

    assert (await _entity(hass, "number.z_wave_alarm_keypad_volume")).state == "55"
    await hass.services.async_call("number", "set_value", {"entity_id": "number.z_wave_alarm_keypad_volume", "value": 20}, blocking=True)
    assert service.keypad_settings_calls == [{"volume": 20}]
    assert hass.states.get("number.z_wave_alarm_keypad_volume").state == "20"
    await _push(hass, service, {"type": "keypad.settings", "settings": {"requireCodeToArm": False, "volume": 70}})
    assert hass.states.get("number.z_wave_alarm_keypad_volume").state == "70"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("number", "set_value", {"entity_id": "number.z_wave_alarm_keypad_volume", "value": 120}, blocking=True)


async def test_no_keypad_volume_before_service_3_8(hass: HomeAssistant, service: FakeService, setup) -> None:
    await setup()
    await _settle(hass, service)

    assert hass.states.get("number.z_wave_alarm_keypad_volume") is None


async def test_chirps_and_volume_actions(hass: HomeAssistant, service: FakeService, setup) -> None:
    _with_chirps(service)
    await setup()
    await _settle(hass, service)

    await hass.services.async_call(DOMAIN, "set_chirps", {"mode": "armed_home", "enabled": True}, blocking=True)
    assert service.modes_calls == [{"armed_home": {"chirpsEnabled": True}}]
    await hass.services.async_call(DOMAIN, "set_keypad_volume", {"volume": 33}, blocking=True)
    assert service.keypad_settings_calls == [{"volume": 33}]
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "set_keypad_volume", {"volume": 100}, blocking=True)


async def test_a_429_on_disarm_says_how_long_to_wait_and_does_not_retry(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.disarm_status, service.retry_after = 429, 42
    await setup()
    await _settle(hass, service)

    with pytest.raises(HomeAssistantError, match="Try again in 42 seconds"):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": "alarm_control_panel.zwave_alarm", "code": "9999"}, blocking=True
        )
    assert len(service.disarm_calls) == 1  # no retry loop against a rate limit


async def test_a_429_without_retry_after_still_reads_clearly(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.disarm_status = 429
    await setup()
    await _settle(hass, service)

    with pytest.raises(HomeAssistantError, match="Wait a minute"):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": "alarm_control_panel.zwave_alarm", "code": "9999"}, blocking=True
        )


@pytest.mark.parametrize(("status", "error"), [(400, "bad_request"), (409, "code_in_use"), (409, "conflict")])
@pytest.mark.parametrize("action", ["set_user_code", "set_duress_code"])
async def test_a_service_message_that_repeats_a_code_never_reaches_an_error_or_the_log(
    hass: HomeAssistant, service: FakeService, setup, caplog, action, status, error
) -> None:
    service.code_status, service.code_error, service.echo_code = status, error, True
    await setup()
    await _settle(hass, service)

    with pytest.raises((HomeAssistantError, ServiceValidationError)) as err:
        await hass.services.async_call(DOMAIN, action, {"user_id": "u1", "code": "4821", "confirm_code": "4821"}, blocking=True)

    assert "4821" not in str(err.value) and "4821" not in caplog.text


async def test_a_disarm_error_that_repeats_the_code_is_masked(hass: HomeAssistant, service: FakeService, setup, caplog) -> None:
    service.disarm_response = {}  # the fake answers 200; make it fail instead
    await setup()
    await _settle(hass, service)
    service.disarm_status = 500
    service.disarm_error_message = "bad code 9999"

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": "alarm_control_panel.zwave_alarm", "code": "9999"}, blocking=True
        )
    assert "9999" not in str(err.value) and "9999" not in caplog.text


async def _add_sensor_subentry(hass: HomeAssistant, service: FakeService, entry: MockConfigEntry, sensor_id: str = "s1") -> None:
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "sensor"), context={"source": "user"})
    assert result["step_id"] == "user"
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"sensor_id": sensor_id})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    await _settle(hass, service)  # the entry reloads to pick up the new subentry


def _setting_entity(hass: HomeAssistant, entry: MockConfigEntry, setting: str) -> str | None:
    from homeassistant.helpers import entity_registry as er

    return next(
        (e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) if e.unique_id.endswith(f"_subentry_s1_{setting}")),
        None,
    )


async def test_sensor_subentry_only_picks_the_sensor_and_settings_are_device_entities(hass: HomeAssistant, service: FakeService, setup) -> None:
    entry = await setup()
    await _settle(hass, service)
    await _add_sensor_subentry(hass, service, entry)
    sub = next(iter(entry.subentries.values()))
    assert sub.unique_id == "s1" and sub.data == {}
    assert service.sensor_calls == []  # adding changes nothing on the service

    for setting in ("sensor_kind", "entryway", "is_interior", "chime_enabled", "chime_sound", "quick_exit_enabled"):
        assert _setting_entity(hass, entry, setting), setting

    again = await hass.config_entries.subentries.async_init((entry.entry_id, "sensor"), context={"source": "user"})
    assert again["type"] == "abort" and again["reason"] == "no_supported_sensors"


async def test_setting_entities_patch_the_service_and_read_back(hass: HomeAssistant, service: FakeService, setup) -> None:
    entry = await setup()
    await _settle(hass, service)
    await _add_sensor_subentry(hass, service, entry)
    ent = lambda k: _setting_entity(hass, entry, k)  # noqa: E731

    await hass.services.async_call("select", "select_option", {"entity_id": ent("sensor_kind"), "option": "window"}, blocking=True)
    await hass.services.async_call("text", "set_value", {"entity_id": ent("entryway"), "value": " Front "}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": ent("chime_enabled")}, blocking=True)
    await hass.services.async_call("select", "select_option", {"entity_id": ent("chime_sound"), "option": "doorbell"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": ent("quick_exit_enabled")}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": ent("is_interior")}, blocking=True)
    assert [c for _, c in service.sensor_calls] == [
        {"sensorKind": "window"}, {"entryway": "Front"}, {"chimeEnabled": True}, {"chimeSound": "doorbell"},
        {"quickExitEnabled": True}, {"isInterior": True},
    ]
    assert hass.states.get(ent("sensor_kind")).state == "window"
    assert hass.states.get(ent("entryway")).state == "Front"
    assert hass.states.get(ent("chime_sound")).state == "doorbell"
    assert hass.states.get(ent("quick_exit_enabled")).state == "on"


async def test_a_refused_setting_change_raises(hass: HomeAssistant, service: FakeService, setup) -> None:
    entry = await setup()
    await _settle(hass, service)
    await _add_sensor_subentry(hass, service, entry)
    service.sensor_status = 403
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("switch", "turn_on", {"entity_id": _setting_entity(hass, entry, "chime_enabled")}, blocking=True)


async def test_life_safety_sensor_gets_no_chime_entities(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.zones[0]["sensors"][0]["category"] = "life-safety"
    entry = await setup()
    await _settle(hass, service)
    await _add_sensor_subentry(hass, service, entry)
    assert _setting_entity(hass, entry, "entryway")
    assert _setting_entity(hass, entry, "chime_enabled") is None and _setting_entity(hass, entry, "chime_sound") is None


@pytest.mark.parametrize(
    ("error", "message"),
    [
        ((409, "quick_exit_unavailable"), "armed Home"),
        ((409, "quick_exit_disabled"), "Turn on its Quick exit"),
        ((403, "forbidden"), "administrator"),
    ],
)
async def test_quick_exit_button_surfaces_clear_errors(hass: HomeAssistant, service: FakeService, setup, error, message) -> None:
    entry = await setup()
    await _settle(hass, service)
    await _add_sensor_subentry(hass, service, entry)
    button = _setting_entity(hass, entry, "quick_exit")
    assert button and button.startswith("button.")
    service.quick_exit_error = error
    with pytest.raises(HomeAssistantError, match=message):
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)


async def test_quick_exit_button_posts_and_life_safety_has_none(hass: HomeAssistant, service: FakeService, setup) -> None:
    entry = await setup()
    await _settle(hass, service)
    await _add_sensor_subentry(hass, service, entry)
    service.quick_exit_calls.clear()
    await hass.services.async_call("button", "press", {"entity_id": _setting_entity(hass, entry, "quick_exit")}, blocking=True)
    assert service.quick_exit_calls == ["s1"]


async def test_life_safety_sensor_gets_no_quick_exit_button(hass: HomeAssistant, service: FakeService, setup) -> None:
    service.zones[0]["sensors"][0]["category"] = "life-safety"
    entry = await setup()
    await _settle(hass, service)
    await _add_sensor_subentry(hass, service, entry)
    assert _setting_entity(hass, entry, "quick_exit") is None
