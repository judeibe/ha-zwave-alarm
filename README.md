# Z-Wave Alarm for Home Assistant

Custom component for the [Z-Wave Alarm service](https://github.com/judeibe/zwave_alarm). Install through [HACS](https://hacs.xyz) as a custom repository (category: Integration) or copy `custom_components/zwave_alarm` into your Home Assistant config directory.

It talks to the service through the [`zwave-alarm-client`](https://github.com/judeibe/zwave-alarm-client) package (installed automatically from PyPI via `manifest.json`), so client fixes ship without a component change.

**Testing:** `pip install -r requirements-test.txt && pytest` (Python 3.13). `tests/test_integration.py` boots a real Home Assistant against a fake service (REST + WebSocket); the `*_state.py` modules hold the pure logic and are also unit tested without Home Assistant. HTTP client tests live in the client repo.

**Releases:** versions are produced by [semantic-release](https://semantic-release.gitbook.io) from [Conventional Commits](https://www.conventionalcommits.org) pushed to `main` (`fix:` is a patch, `feat:` a minor, `!` or `BREAKING CHANGE:` a major). The release job rewrites `custom_components/zwave_alarm/manifest.json` with the new version, commits it as `chore(release): vX.Y.Z [skip ci]`, and tags and publishes the GitHub release. Never edit the manifest version by hand; the checked-in `1.0.0` is only the baseline until the first release.

## Entities

| Entity | Purpose |
|---|---|
| `alarm_control_panel.zwave_alarm` | Arm away/home and disarm (code required). Attributes: `armed_mode`, `pending_delay_ends_at`, `disarmed_zones`, `triggered_by_zone`, `triggered_by_sensor_id`. |
| `binary_sensor.zwave_alarm_zone_<zone>` | `on` while any sensor in the zone is breached; one per zone, including zones added after setup. Attributes: `sensors` (name, category, state) and `disarmed` (a zone-restricted guest disarmed this zone, FR-010a). |
| `sensor.zwave_alarm_fault_count` | Sensors offline or low on battery; attribute `sensors` lists each with its zone and reason. |
| `event.zwave_alarm_security_events` | One event per `SecurityEvent` the service records (`armed`, `disarmed`, `breach`, `alarm_triggered`, `alarm_cleared`, `device_fault`, `lockout`, `guest_code_used`), with `details` such as "Cleared by Owner". |

Each keypad the service discovers (for example a Ring Keypad v2) becomes its own device with these entities, kept live by `keypad.changed` and the snapshot:

| Entity | Purpose |
|---|---|
| `event.<keypad>_keypad_input` | One event per button press: `code_entered`, `arm_away`, `arm_home`, `disarm`, `cancel` or `emergency` (attribute `emergency`: `fire`, `police` or `medical`), and `code_rejected` when a code typed at the keypad is refused (see below). The entered code is never exposed. Unknown kinds are ignored. |
| `binary_sensor.<keypad>_connectivity` | `on` while the keypad is online. |
| `sensor.<keypad>_battery` | Battery percentage; `unknown` when the keypad doesn't report one. |

One keypad-wide setting is a switch on the Z-Wave Alarm device (it appears once a keypad exists and needs a service with keypad settings):

| Entity | Purpose |
|---|---|
| `switch.z_wave_alarm_keypad_requires_pin_to_arm` | On = arming from a keypad needs a valid user PIN (type the PIN, then press Arm Away or Arm Home). Off = the Arm buttons arm without one. Disarming always needs a PIN. Stored by the service, so it survives restarts, and kept live by the snapshot and `keypad.settings`. |

PINs belong to people: set them on the panel's **People** page. The panel's **Keypads** page lists each keypad (online/offline, battery) and has the same PIN-to-arm toggle.

The `zwave_alarm.keypad_chime` action plays a chime on the selected keypad devices with a `sound` and an optional `volume` from 0 to 99.

### Rejected keypad codes

A service that records rejected codes sends a `keypad.event` with `input.kind` `code_rejected` for every refused attempt: an unknown code, a locked account, an expired guest code, a guest outside their schedule, or a duress code used to arm. It is not sent when no code was typed, or for a wrong code typed while the panel is already disarmed. The keypad's `event.<keypad>_keypad_input` entity fires `code_rejected` with these attributes:

| Attribute | Meaning |
|---|---|
| `keypad_node_id` | Z-Wave node id of the keypad that refused the code. |
| `adapter_id` | The keypad's adapter, for example `ring-keypad-v2`. |
| `attempts` | Rejected codes on this keypad in its current 60 second window, counting this one (1, 2, 3, ...). `None` if the service didn't send a number. |

Neither the event nor its attributes carry the entered code, the user it matched or the reason it was refused (a reason would tell anyone who can read the history that a guess matched a real account).

The service also records one `keypad_code_rejected` security event per keypad per 60 second window, which fires `event.zwave_alarm_security_events` once (attribute `device_id` is `node-<n>`, `details` is "Code rejected at keypad") and shows in the panel's **History** page under **Codes**. Its count is not in the push; read it from the keypad entity's `attempts`, or from the service's history. The keypad entity is the one to automate on, because it fires on every attempt:

```yaml
alias: "Z-Wave Alarm: wrong codes at a keypad"
triggers:
  - trigger: state
    entity_id: event.ring_keypad_v2_keypad_input
conditions:
  - condition: template
    value_template: >-
      {{ trigger.to_state.attributes.event_type == 'code_rejected'
         and trigger.to_state.attributes.attempts | int(0) >= 3 }}
actions:
  - action: notify.mobile_app_your_phone # replace with your Companion App notify service
    data:
      title: "Wrong codes at the keypad"
      message: >-
        {{ trigger.to_state.attributes.attempts }} rejected codes at keypad
        {{ trigger.to_state.attributes.keypad_node_id }}
mode: queued
```

Locking a keypad out after repeated rejections and built-in alerting are follow-ups; for now the automation above is the way to react.

## Schlage locks (BE469 and BE468)

A Schlage lock becomes a device only after an administrator has added it to the alarm system (the **Locks** tab of the panel lists paired locks under "Paired, not added"). The service sends enrolled locks only, so a lock that is merely paired never gets a device or entities. Removing a lock from the alarm (or the lock leaving the Z-Wave network) removes its device, and an enrolled lock's device can't be deleted by hand. Removing it first erases its user codes and schedules from the lock; if the lock doesn't answer it is still removed and the panel says the clear failed. Each enrolled lock is kept live by `lock.changed` and the snapshot.

The **Locks** tab also manages each lock's user codes (write-only PINs) and Schedule Entry Lock schedules. It offers only what the lock reports it supports: a schedule type the lock has no slots for (for example year-day on some BE469ZP firmware) is hidden, one it hasn't reported yet says so, and a lock included without S0/S2 can't have codes or schedules managed. The settings are configuration entities and the counters are diagnostics. A value the lock hasn't reported yet shows as `unknown`.

| Entity | Parameter | Notes |
|---|---|---|
| `switch.<lock>_beeper`, `_vacation_mode`, `_lock_leave`, `_auto_lock` | 0x03, 0x04, 0x05, 0x0F | On both models. |
| `number.<lock>_pin_length` | 0x10 | 4-8 digits. Changing it doesn't rewrite codes already on the lock; set them again at the new length. |
| `select.<lock>_alarm_mode` | 0x07 | `off`, `alert`, `tamper`, `forced_entry`. **BE469 only.** |
| `select.<lock>_alert_sensitivity`, `_tamper_sensitivity`, `_kick_sensitivity` | 0x08-0x0A | `most_sensitive` (1), `high` (2), `medium` (3), `low` (4), `least_sensitive` (5). 2 and 4 are undocumented intermediate values. `unknown` when the lock reports 0 (not supported). **BE469 only.** |
| `switch.<lock>_local_controls` | 0x0B | On = local controls enabled. **BE469 only.** |
| `sensor.<lock>_electronic_transitions`, `_mechanical_transitions`, `_electronic_failed_transitions`, `_electronic_high_preload_transitions` | 0x0C, 0x0D, 0x0E, 0x11 | Read-only lifetime counters. |
| `sensor.<lock>_occupied_user_slots` | 0x06 | Number of occupied user code slots; attribute `slots` lists them (1-30). |
| `sensor.<lock>_bootloader_version` | 0x12 | Read-only. |
| `lock.<lock>` | | The bolt: locked, unlocked, or `unknown` until the lock reports it. Lock and unlock are sent to the service and the entity shows `locking` or `unlocking` until the lock reports the new state, which the entity never assumes from the reply. If the lock doesn't report it within 30 seconds (a jammed bolt) it falls back to the last reported state, and a command that fails clears it at once. A lock that doesn't answer raises a Home Assistant error. |
| `sensor.<lock>_battery`, `binary_sensor.<lock>_connectivity` | | Diagnostics. |

Entities are created from the lock's `supportedSettings`, so the BE469-only ones never appear on a BE468. Values are `unknown` until the lock reports them. Settings are written with `PATCH /locks/{id}/settings`; a lock that doesn't answer (`502 lock_unavailable`) raises a Home Assistant error and leaves the entity as it was.

### Lock schedule actions

These use the lock's Schedule Entry Lock command class. Each user (1-30) has a limited number of slots per schedule type, which the lock reports; a slot beyond that is rejected before anything is sent, and so is a schedule type the lock has no slots for or hasn't reported yet.

| Action | Purpose |
|---|---|
| `zwave_alarm.set_lock_schedule` | Writes one schedule (weekdays are names and dates are full dates in the action; the integration sends the service's numeric weekdays and two-digit years, so only 2000-2099 work): `weekday` (`weekday`, `start_time`, `end_time`), `yearday` (`start`, `end`) or `daily_repeating` (`weekdays`, `start_time`, `duration`). Start must be before the end, and a daily repeating duration must be under 24 hours. |
| `zwave_alarm.clear_lock_schedule` | Clears one slot. |
| `zwave_alarm.set_lock_schedules_enabled` | Turns schedule enforcement on or off for one user. |
| `zwave_alarm.get_lock_schedule` | Returns one stored schedule slot (response data); `schedule` is empty for an unused slot. |

```yaml
action: zwave_alarm.set_lock_schedule
data:
  device_id: 0f3c...   # a Schlage lock device
  user_id: 3
  slot: 1
  schedule_type: daily_repeating
  weekdays: [monday, tuesday, wednesday, thursday, friday]
  start_time: "08:00:00"
  duration: "09:30:00"
```

Locks need a Z-Wave Alarm service and `zwave-alarm-client` (0.5.0 or later) that include the lock API.

All entities go `unavailable` while the service is unreachable (never `disarmed`). Setup asks for the host and port, plus an optional **Access token**: leave it empty while the service's authentication is off. The config flow has a "Use HTTPS/WSS" option for deployments behind TLS. Any host and port work, including a plain IP address, so Home Assistant Container and Core installs need nothing special.

### Using the Z-Wave Alarm Home Assistant app

If the service runs as the Home Assistant app, point the integration at the app's **internal hostname**, not at an ingress URL (ingress needs a signed-in Home Assistant session and cannot be used by an integration):

1. Open the app in **Settings > Apps** and copy the hostname from its **Info** page. It is the app id with `_` replaced by `-`, so it starts with a short hash of the repository URL that you must read off the page rather than guess.
2. Add the integration and enter that hostname as the **Host** and the API port (3000 by default) as the **Port**. The API port is off by default in the app, so turn it on in the app's **Network** section first if Home Assistant reaches the app over the host's address; the internal hostname needs no port mapping.
3. With authentication on (the app's default), create a **Home Assistant link** token in the app's web interface and paste it into **Access token**. The token is shown once.

If the repository URL (or branch) changes, the hash in the hostname changes with it. Use **Reconfigure** on the integration entry to enter the new host or port: the entry keeps its entities, devices and automations. If the service rejects the token (revoked or rotated), Home Assistant shows a **Repair** and asks for a new one; entities stay `unavailable` until you enter it.

This repo contains `custom_components/zwave_alarm`, the Home Assistant custom component built in Phase 03. It exposes this service's alarm panel and sensors as native Home Assistant entities (`alarm_control_panel.zwave_alarm`, `binary_sensor.zwave_alarm_zone_<zone>`, `sensor.zwave_alarm_fault_count`), kept live via a WebSocket connection to `/api/v1/stream`.

Installation and config-flow setup are covered in `specs/001-zwave-alarm-ha-integration/quickstart.md`, section 4. This README covers the remote-notification pattern from **FR-013**.

## Configuration panel

Administrators get a **Z-Wave Alarm** sidebar panel (also at `/zwave-alarm`; hide the sidebar entry in the integration's options) to:

- add discovered Z-Wave devices as sensors and move or unassign them,
- create, rename and delete zones,
- see the keypads the service found and choose whether arming from them needs a PIN,
- onboard Home Assistant `person` entities as alarm users and set, replace or clear their codes.

The panel is a React app using React Router, built to a single ES module (`custom_components/zwave_alarm/frontend/zwave-alarm-panel.js`) that is **committed**, because HACS installs from the repo. Source is in `panel/`; after changing it run `npm ci && npm run check` there and commit the rebuilt bundle (CI fails if it is stale).

Alarm codes are write-only: they are sent once and never read back, only whether a code is set. The panel and its websocket commands (`zwave_alarm/*`) are admin-only. Needs a Z-Wave Alarm service with the config-panel API.

## Remote notifications are delegated to Home Assistant (FR-013)

Per `spec.md`'s FR-013 and Clarifications, this service's own responsibility for alarm notification stops at the **local audible siren** — a configured Z-Wave siren/alert device is the authoritative, no-Home-Assistant-required notification (see `src/alarm/siren.ts`). Any additional remote notification (push, SMS, email) is intentionally *not* built into the alarm system itself. Instead, it's delivered through a Home Assistant automation built on top of `alarm_control_panel.zwave_alarm`'s exposed state, once the custom component is installed (User Story 3, Phase 03).

This keeps the native alarm fully functional with zero notification configuration, while still letting a Home Assistant user get a push notification, SMS, sirens elsewhere in the house, or anything else Home Assistant's automation/notify platforms support.

## Sample automation: mobile notification on trigger

The following automation watches `alarm_control_panel.zwave_alarm` for a transition into the `triggered` state and sends a mobile push notification via the Home Assistant Companion App's `notify.mobile_app_<your_device>` service (satisfying User Story 3's first acceptance scenario: "a notification is sent to all designated recipients").

```yaml
alias: "Z-Wave Alarm: notify on trigger"
description: >
  Sends a mobile push notification when the Z-Wave Alarm's
  alarm_control_panel entity transitions into the triggered state.
triggers:
  - trigger: state
    entity_id: alarm_control_panel.zwave_alarm
    to: "triggered"
conditions: []
actions:
  - action: notify.mobile_app_your_phone # replace with your Companion App notify service
    data:
      title: "Alarm Triggered"
      message: "The Z-Wave Alarm has been triggered."
      data:
        # Optional: makes the notification a persistent, high-priority alert
        # on Android/iOS Companion Apps rather than a silent banner.
        priority: high
        ttl: 0
mode: single
```

Replace `notify.mobile_app_your_phone` with the actual `notify.mobile_app_<device>` service created by the [Home Assistant Companion App](https://www.home-assistant.io/integrations/mobile_app/) for each recipient's phone — add one `action` entry per recipient to notify more than one person.

## Sample automation: "cleared, and by whom" follow-up

`alarm_cleared` events recorded by this service (see `src/events/event-repository.ts` and `GET /api/v1/events`) carry a human-readable `details` string such as `"Cleared by Owner"` or `"Cleared by Home Assistant"` (User Story 3's second acceptance scenario). The `alarm_control_panel.zwave_alarm` entity's state transitions from `triggered` back to `disarmed` at the same moment, so a companion automation can send a follow-up notification confirming the alarm was cleared:

```yaml
alias: "Z-Wave Alarm: notify on clear"
description: >
  Sends a mobile push notification when the Z-Wave Alarm returns to
  disarmed after having been triggered.
triggers:
  - trigger: state
    entity_id: alarm_control_panel.zwave_alarm
    from: "triggered"
    to: "disarmed"
conditions: []
actions:
  - action: notify.mobile_app_your_phone # replace with your Companion App notify service
    data:
      title: "Alarm Cleared"
      message: "The Z-Wave Alarm has been disarmed."
mode: single
```

The `alarm_control_panel` state alone doesn't say who cleared the alarm; use the security event entity instead, which carries that text in its `details` attribute:

```yaml
alias: "Z-Wave Alarm: notify who cleared it"
triggers:
  - trigger: state
    entity_id: event.zwave_alarm_security_events
conditions:
  - condition: template
    value_template: "{{ trigger.to_state.attributes.event_type == 'alarm_cleared' }}"
actions:
  - action: notify.mobile_app_your_phone # replace with your Companion App notify service
    data:
      title: "Alarm Cleared"
      message: "{{ trigger.to_state.attributes.details }}"
mode: queued
```
