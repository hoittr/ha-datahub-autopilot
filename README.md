# Marine Autopilot Remote for Home Assistant

Steer a **Raymarine Evolution autopilot** (EV-100/EV-200, p70/p70s head) from your
phone — port/starboard nudge buttons, a locked-heading readout, engage/standby, and
tack. A true "steer from the bow" remote.

**Two backends:**

| | Signal K *(recommended)* | DataHub Track-mode *(legacy)* |
|---|---|---|
| Path | HA → Signal K (e.g. Cerbo GX) → real Raymarine key/mode commands on NMEA2000 | HA → PredictWind DataHub → synthetic route → pilot in Track |
| Pilot mode | Plain **Auto** — no route, no nav data | Track (engage manually on the p70) |
| Confirmation prompts | **None** — ±1/±10 are genuine keypad presses | One per Track engage *minimum*; see Known issues |
| Extras | Tack, remote Auto/Standby, pilot-state sensor, works at any speed | Max-runtime & stale-GPS watchdogs |

| Entities | |
|---|---|
| **Buttons** | Port 10, Port 1, Starboard 1, Starboard 10 |
| **Readout** | Locked heading, pilot state, boat heading, SOG, rudder angle |
| **Control** | Steering switch (Auto/Standby), target-heading dial, 6 services |

---

## ⚠️ Read this first — safety

This integration commands a machine that physically moves your rudder.

- **Someone must be able to reach STANDBY on the p70 at all times.** This remote is
  a convenience layer, not a substitute for a watch.
- **With the Signal K backend, turning the Steering switch OFF puts the pilot in
  STANDBY** — the boat is instantly hand-steering. That is exactly what the Standby
  button on the p70 does; treat the switch with the same respect.
- The pilot — not Home Assistant — does the steering. If HA, WiFi, or Signal K die,
  the pilot simply keeps steering its locked heading and you walk back to the p70.
- **First trials:** dockside first (pilot in Standby, watch it accept mode changes),
  then open water, daylight, sea room; verify a ±1° nudge before trusting ±10°.

## How it works (Signal K backend)

Your Signal K server (for most people: **Venus OS Large on a Victron Cerbo GX**,
which is on the NMEA2000 backbone through its VE.Can port) runs the
[`signalk-autopilot`](https://github.com/SignalK/signalk-autopilot) plugin. That
plugin speaks Raymarine's proprietary NMEA2000 messages: the **±1/±10 keypad
presses** (PGN 126720), **mode changes** (Auto/Standby/Track via PGN 126208), and
**locked-heading commands**. Home Assistant sends simple REST requests to Signal K
and mirrors the pilot's live state over a WebSocket.

```
┌────────┐   WiFi/LAN   ┌────────────────┐  REST/WS   ┌──────────────┐  N2K (PGN 126720/126208) ┌──────────┐
│ Phone  │─────────────▶│ Home Assistant │───────────▶│ Signal K     │─────────────────────────▶│ EV pilot │
│ (±1/10)│              │ this integration│           │ (Cerbo GX)   │                          │ in AUTO  │
└────────┘              └────────────────┘            └──────────────┘                          └──────────┘
```

Because these are the same messages a Raymarine wired remote sends, there are **no
confirmation prompts** — each press is a bounded, prompt-free course change in the
pilot's normal Auto mode. The pilot is the source of truth: press +10 on the p70
itself and HA's readout updates too.

## Prerequisites (Signal K backend)

1. A **Signal K server connected to your NMEA2000 backbone**. The tested path is a
   Victron **Cerbo GX**:
   - Cable its VE.Can port to a spare N2K tee (Victron cable `ASS030520200`; no
     terminator in the Cerbo's second RJ45; **remove the fuse** in the cable's power
     lead — your backbone is already powered).
   - Set the VE.Can profile to *VE.Can & NMEA2000 (250 kbit/s)*.
   - Switch to **Venus OS Large** (Settings → Firmware → Online updates → Image
     type: Large) and enable Signal K.
   - Cerbo GX **MK2**/Ekrano note: the CAN interface is `vecan0`, but Signal K's
     preconfigured connection says `can0` — edit the connection and restart Signal K
     (known issue, fixed in Venus v3.70).
2. **`signalk-autopilot` plugin** installed from the Signal K Appstore and
   configured for *Raymarine NMEA 2000* (it auto-discovers the EV-1).
3. If Signal K security is enabled, a **username/password with write permission**.

## Installation

**HACS:** ⋮ → Custom repositories → `https://github.com/hoittr/ha-datahub-autopilot`
(Integration) → Download → restart HA.

**Manual:** copy `custom_components/datahub_autopilot/` into `config/custom_components/`
and restart. **Release zip:** unzip `datahub_autopilot-<version>.zip` into
`config/custom_components/`.

## Configuration

Settings → Devices & Services → Add Integration → **Marine Autopilot Remote**:

1. **Pick the backend** — Signal K (recommended) or DataHub Track-mode (legacy).
2. Signal K: host (`venus.local` or the Cerbo's IP), port (`3000`), optional
   username/password, SSL. The flow verifies the server before finishing.
3. DataHub: the DataHub's IP (see the legacy section below).

## Entities

With the default name ("Autopilot remote"):

| Entity | Purpose |
|---|---|
| `switch.autopilot_remote_steering` | **Engage / disengage.** Signal K: Auto/Standby. DataHub: start/stop streaming. Attributes: `backend`, `heading_source`, `last_disengage_reason` (+ `pilot_state` on Signal K). |
| `button.autopilot_remote_port_10` / `_port_1` / `_starboard_1` / `_starboard_10` | Course nudges — real Raymarine keypresses on Signal K. Enabled when the pilot is in Auto/Wind mode (Signal K) or while streaming is engaged (DataHub). |
| `sensor.autopilot_remote_locked_heading` | **The readout**: the pilot's actual target heading (°M on Signal K — what the p70 shows; °T on DataHub). Blank when not engaged. |
| `sensor.autopilot_remote_pilot_state` | Standby / Auto / Wind vane / Track (Signal K only). |
| `number.autopilot_remote_target_heading` | Dial an absolute course (Signal K: Auto mode only). |
| `sensor.autopilot_remote_boat_heading` | Live boat heading. |
| `sensor.autopilot_remote_speed_over_ground` | SOG (kn). |
| `sensor.autopilot_remote_rudder_angle` | Rudder angle (diagnostic). |
| `binary_sensor.autopilot_remote_data_link` | Link to Signal K / DataHub is up (diagnostic). Note: installs upgraded from v1 keep the old id `…_datahub_link`. |

## Services

```yaml
# Nudge — the real ±1/±10 keypress
service: datahub_autopilot.adjust_heading
data:
  degrees: -10
```

```yaml
# Dial an absolute course (Signal K: degrees magnetic, pilot in Auto)
service: datahub_autopilot.set_heading
data:
  heading: 235
```

```yaml
# Engage the pilot in Auto / drop to Standby
service: datahub_autopilot.engage
```

```yaml
service: datahub_autopilot.disengage
```

```yaml
# Tack through the wind (Signal K only)
service: datahub_autopilot.tack
data:
  direction: port
```

```yaml
# Confirm a waypoint-advance prompt remotely (Signal K only)
service: datahub_autopilot.advance_waypoint
```

## Events

- `datahub_autopilot_engaged` — the pilot left Standby (from HA **or** the p70).
- `datahub_autopilot_disengaged` — the pilot entered Standby / streaming stopped.
  Data: `reason`, `auto` (true only for the DataHub backend's watchdogs),
  `last_heading`.

## Dashboard

Ready to paste (`examples/dashboard-remote.yaml`), core cards only:

```yaml
type: vertical-stack
cards:
  - type: entities
    entities:
      - entity: switch.autopilot_remote_steering
        name: Pilot (Auto / Standby)
      - entity: sensor.autopilot_remote_pilot_state
        name: Pilot state
      - entity: binary_sensor.autopilot_remote_data_link
        name: Link
  - type: glance
    columns: 3
    entities:
      - entity: sensor.autopilot_remote_locked_heading
        name: LOCKED
      - entity: sensor.autopilot_remote_boat_heading
        name: Boat
      - entity: sensor.autopilot_remote_speed_over_ground
        name: SOG
  - type: horizontal-stack
    cards:
      - type: button
        entity: button.autopilot_remote_port_10
        name: −10°
        icon: mdi:rotate-left
        icon_height: 60px
      - type: button
        entity: button.autopilot_remote_port_1
        name: −1°
        icon: mdi:chevron-left
        icon_height: 60px
      - type: button
        entity: button.autopilot_remote_starboard_1
        name: +1°
        icon: mdi:chevron-right
        icon_height: 60px
      - type: button
        entity: button.autopilot_remote_starboard_10
        name: +10°
        icon: mdi:rotate-right
        icon_height: 60px
  - type: entities
    entities:
      - entity: number.autopilot_remote_target_heading
        name: Dial a course
```

More automations (pilot-disengaged phone alert, voice steering scripts) in
`examples/automations.yaml`.

## Troubleshooting (Signal K backend)

| Symptom | Cause / fix |
|---|---|
| Config flow: *cannot connect* | Wrong host/port, or HA can't reach the Cerbo. From HA: `curl http://venus.local:3000/signalk`. |
| Config flow: *invalid auth* | Signal K security is enabled; the user needs **write/admin** permission (Signal K admin UI → Security). |
| Buttons greyed out | Pilot isn't in Auto/Wind. Engage first (switch, or Auto on the p70). |
| Nudge fails: *"Autopilot not in wind or auto"* | signalk-autopilot isn't *receiving* pilot state — usually the Signal K↔N2K connection. On Cerbo MK2 change the connection interface from `can0` to `vecan0` and restart Signal K. |
| Commands "succeed" but the pilot doesn't react | Signal K's N2K connection must have **output events enabled** (default on Venus). Verify the plugin found the EV-1 (its log shows the discovered address, typically 204). |
| Everything dead after a Venus firmware update | Root password resets (SSH keys survive). Signal K config and plugins live on `/data` and survive. Re-check the connection interface name. |
| Locked heading differs from the p70 by ~13° | It doesn't — the p70 and this integration both show **magnetic**. If you compare against a true-heading source, expect local variation. |

## Legacy: the DataHub Track-mode backend

The original backend streams an OpenCPN-style synthetic route (XTE/RMB/APB/BOD at
1 Hz, ramped ≤3°/s) to a PredictWind DataHub (UDP 11101), which converts it to N2K
navigation PGNs for a pilot in **Track** mode. It requires the DataHub Autopilot
feature (Services → NMEA → Advanced), manual Track engagement on the p70, and a
continuous stream (max-runtime and stale-GPS watchdogs auto-disengage loudly).

### Known issues (field-tested 2026-08, reported to PredictWind)

- **Raymarine requires a head-unit confirmation** on every Track engagement and
  every perceived waypoint change — there is no threshold and no setting to disable
  it. Prompt-free Track operation therefore depends entirely on the DataHub keeping
  its N2K waypoint identity stable.
- Measured on-water: the DataHub's conversion **dropped route data in 3–10 s bursts**
  (up to 80% absent), **latched arrival flags on** (injected `V,V` came back `A,A`),
  and **churned waypoint identity** — each independently re-triggers the p70's
  confirm prompt. The feature was designed for apps sending one static waypoint per
  leg, not a continuously moving one.

Until PredictWind addresses those, treat this backend as experimental. It remains
useful for bench testing and as a data source — and it's why the Signal K backend
exists.

## Development

```bash
python3 -m pytest tests/ -v
```

The suite includes a golden differential test locking the legacy NMEA generator to
the original field-tested implementation, plus unit tests for the Signal K
conversion helpers.

## License

MIT — see [LICENSE](LICENSE). No warranty: you are sending steering commands to a
boat. Read the safety section again.
