"""Pure keypad logic: state folding and event payload mapping, tested without Home Assistant."""

from custom_components.zwave_alarm.coordinator_state import StreamState, apply_event
from custom_components.zwave_alarm.keypad_state import (
    KEYPAD_EVENT_TYPES, keypad_battery_level, keypad_event_payload, keypad_is_online,
)

KEYPAD = {"nodeId": 12, "connectivityStatus": "online", "batteryLevel": 87}


def _state(keypads=None) -> StreamState:
    return StreamState(panel={"mode": "disarmed"}, zones=[], keypads=keypads or [])


def test_snapshot_carries_keypads() -> None:
    state = apply_event(_state(), {"type": "snapshot", "panel": {"mode": "disarmed"}, "zones": [], "keypads": [KEYPAD]})
    assert state.keypads == [KEYPAD]


def test_snapshot_carries_keypad_settings_and_a_missing_one_clears_them() -> None:
    snapshot = {"type": "snapshot", "panel": {"mode": "disarmed"}, "zones": []}
    state = apply_event(_state(), {**snapshot, "keypadSettings": {"requireCodeToArm": True}})
    assert state.keypad_settings == {"requireCodeToArm": True}
    assert apply_event(state, snapshot).keypad_settings is None


def test_keypad_settings_event_replaces_the_settings() -> None:
    state = apply_event(_state(), {"type": "keypad.settings", "settings": {"requireCodeToArm": True}})
    assert state.keypad_settings == {"requireCodeToArm": True}


def test_snapshot_without_keypads_clears_them() -> None:
    state = apply_event(_state([KEYPAD]), {"type": "snapshot", "panel": {"mode": "disarmed"}, "zones": []})
    assert state.keypads == []


def test_keypad_changed_adds_then_replaces() -> None:
    state = apply_event(_state(), {"type": "keypad.changed", "keypad": KEYPAD})
    assert state.keypads == [KEYPAD]
    updated = {**KEYPAD, "batteryLevel": 10, "connectivityStatus": "offline"}
    state = apply_event(state, {"type": "keypad.changed", "keypad": updated})
    assert state.keypads == [updated]


def test_keypad_changed_keeps_nodes_sorted_and_other_state() -> None:
    other = {**KEYPAD, "nodeId": 3}
    state = apply_event(_state([KEYPAD]), {"type": "keypad.changed", "keypad": other})
    assert [k["nodeId"] for k in state.keypads] == [3, 12]
    assert state.panel == {"mode": "disarmed"}


def test_panel_changed_preserves_keypads() -> None:
    state = apply_event(
        _state([KEYPAD]),
        {"type": "panel.changed", "mode": "armed_away", "pendingDelayEndsAt": None, "disarmedZoneIds": []},
    )
    assert state.keypads == [KEYPAD]


def test_keypad_event_does_not_change_state() -> None:
    state = _state([KEYPAD])
    assert apply_event(state, {"type": "keypad.event", "nodeId": 12, "input": {"kind": "arm_away"}}) is state


def test_event_payload_for_each_known_kind() -> None:
    for kind in ("code_entered", "arm_away", "arm_home", "disarm", "cancel"):
        event = {"type": "keypad.event", "nodeId": 12, "adapterId": "ring-keypad-v2", "input": {"kind": kind}}
        assert keypad_event_payload(event) == (12, kind, {"adapter_id": "ring-keypad-v2"})


def test_emergency_payload_carries_the_emergency_kind() -> None:
    event = {"nodeId": 12, "adapterId": "a", "input": {"kind": "emergency", "emergency": "fire"}}
    assert keypad_event_payload(event) == (12, "emergency", {"adapter_id": "a", "emergency": "fire"})


def test_code_rejected_payload_carries_the_keypad_adapter_and_attempt_count() -> None:
    event = {"type": "keypad.event", "nodeId": 12, "adapterId": "ring-keypad-v2", "input": {"kind": "code_rejected", "attempts": 2}}
    assert keypad_event_payload(event) == (12, "code_rejected", {"adapter_id": "ring-keypad-v2", "keypad_node_id": 12, "attempts": 2})


def test_code_rejected_with_a_malformed_attempt_count_still_fires_without_it() -> None:
    for attempts in (None, "2", 2.5, True):
        event = {"nodeId": 12, "adapterId": "a", "input": {"kind": "code_rejected", "attempts": attempts}}
        assert keypad_event_payload(event) == (12, "code_rejected", {"adapter_id": "a", "keypad_node_id": 12, "attempts": None})
    assert keypad_event_payload({"nodeId": 12, "adapterId": "a", "input": {"kind": "code_rejected"}})[2]["attempts"] is None


def test_code_rejected_is_a_known_kind_and_the_old_kinds_are_unchanged() -> None:
    assert KEYPAD_EVENT_TYPES == ["code_entered", "arm_away", "arm_home", "disarm", "cancel", "emergency", "code_rejected"]
    event = {"nodeId": 12, "adapterId": "a", "input": {"kind": "code_entered", "attempts": 3}}
    assert keypad_event_payload(event) == (12, "code_entered", {"adapter_id": "a"})


def test_code_rejected_never_forwards_a_code_or_anything_else_it_was_sent() -> None:
    event = {
        "nodeId": 12, "adapterId": "ring-keypad-v2",
        "input": {"kind": "code_rejected", "attempts": 1, "code": "4821", "pin": "4821", "userId": "u1", "reason": "locked"},
    }
    payload = keypad_event_payload(event)
    assert set(payload[2]) == {"adapter_id", "keypad_node_id", "attempts"}
    assert "4821" not in str(payload) and "u1" not in str(payload) and "locked" not in str(payload)


def test_payload_never_forwards_a_code() -> None:
    event = {"nodeId": 12, "input": {"kind": "code_entered", "code": "1234"}}
    assert "1234" not in str(keypad_event_payload(event))


def test_unknown_or_malformed_events_are_ignored() -> None:
    assert keypad_event_payload({"nodeId": 12, "input": {"kind": "wave_hello"}}) is None
    assert keypad_event_payload({"nodeId": 12, "input": {}}) is None
    assert keypad_event_payload({"nodeId": 12}) is None
    assert keypad_event_payload({"input": {"kind": "arm_away"}}) is None


def test_online_and_battery_helpers() -> None:
    assert keypad_is_online(KEYPAD)
    assert not keypad_is_online({"connectivityStatus": "offline"})
    assert keypad_battery_level(KEYPAD) == 87
    assert keypad_battery_level({"batteryLevel": None}) is None
    assert keypad_battery_level({}) is None
