# DataHub Autopilot Remote for Home Assistant

Steer a **Raymarine Evolution autopilot** (EV-100/EV-200, p70/p70s head) from your
phone — through a **PredictWind DataHub** — with port/starboard nudge buttons and a
locked-heading readout. A true "steer from the bow" remote, built on a method proven
end-to-end on the water: *phone → Home Assistant → DataHub → NMEA2000 → EV pilot →
rudder.*

| | |
|---|---|
| **Buttons** | Port 10°, Port 1°, Starboard 1°, Starboard 10° |
| **Readout** | Locked heading (°T), streamed heading, boat heading, rudder angle, SOG |
| **Control** | Steering switch (engage/disengage), target-heading dial, 4 services |
| **Safety** | Ramped course changes, max-runtime watchdog, stale-GPS auto-stop |

---

## ⚠️ Read this first — safety

This integration commands a machine that physically moves your rudder.

- **Someone must be able to reach STANDBY on the p70 at all times.** That is the
  instant disengage back to hand steering. This remote is a convenience layer, not a
  substitute for a watch.
- **Do not leave it engaged at anchor.** At ~0 kn the boat can't turn, and the pilot
  will wind the rudder to the stops chasing a heading it can never reach. Use the
  pilot's Standby at anchor. The real test of steering is **underway with way on**.
- **First trials:** do them in open water, in daylight, with sea room, and verify the
  boat responds to a small nudge (±1°) before trusting bigger changes.
- Home Assistant, your WiFi, and the DataHub are all links in the chain. If any of
  them dies, the stream stops — and the pilot then **drops out of Track following on
  stale data** (a Raymarine behavior that acts as a useful dead-man's switch), but it
  will announce that on the p70, not silently hand-steer for you.

## How it works

The DataHub's **Autopilot** feature converts inbound NMEA0183 navigation sentences
(`XTE`/`APB`/`RMB`) into NMEA2000 navigation PGNs (129283/129284/129285) on the
boat's backbone. A Raymarine Evolution pilot in **TRACK mode** follows those PGNs.

This integration exploits that: it connects to the DataHub's NMEA feed
(TCP 11102) to read your live GPS position and heading, and while engaged it streams
a **synthetic one-waypoint route** — projected a few miles ahead of the boat on the
locked heading — to the DataHub's input (UDP 11101) once per second. To the pilot it
looks exactly like a chartplotter navigating to a waypoint. Press **Starboard 10°**
and the waypoint swings 10° to starboard; the pilot follows.

Heading changes are **ramped at ≤3°/second** on the wire, so even a 90° turn is
executed as a smooth 30-second swing rather than a lurch.

**About the p70's confirmation prompts (read this):** Raymarine requires a
confirmation on the head for every Track engagement and every perceived waypoint
change — there is no magnitude threshold and no setting to disable it. Expect **one
confirm on the p70 each time you engage Track**. Beyond that, prompt-free operation
depends entirely on the DataHub keeping its NMEA2000 waypoint identity stable while
the synthetic waypoint moves: if your DataHub firmware mints a new waypoint identity
per update, the p70 will re-prompt continuously and this method is not usable until
that is fixed (see Known issues).

```
┌────────┐   WiFi    ┌────────────────┐  UDP 11101   ┌─────────┐  N2K PGNs   ┌──────────┐
│ Phone  │──────────▶│ Home Assistant │─────────────▶│ DataHub │────────────▶│ EV pilot │
│ (±1/10)│           │ this integration│  XTE/RMB/    │ converts│ 129283/4/5  │ in TRACK │
└────────┘           │  ramps ≤3°/s   │  APB/BOD @1Hz└─────────┘             └──────────┘
                     └───────▲────────┘
                             │ TCP 11102 (live GPS/heading/rudder)
```

**What this cannot do** (DataHub limitations, confirmed by testing): it cannot press
the pilot's buttons. **You must put the pilot in TRACK mode on the p70 yourself**, and
Auto/Standby mode changes stay manual. In plain Auto (heading) mode the pilot ignores
the streamed route entirely — which is also your fallback: pilot in Auto = remote
inert.

## Prerequisites

1. **PredictWind DataHub** with the Autopilot conversion enabled:
   *Services → NMEA → Advanced → tick **Autopilot** → Save & Apply*, with the NMEA
   source set to your N2K backbone (e.g. **NMEA2000 on CAN0**).
2. **Raymarine Evolution pilot** (EV-100/200, ACU, p70/p70s) on the same N2K backbone.
3. **Home Assistant** 2024.6 or newer, on a network that can reach the DataHub
   (typically the DataHub's own WiFi, where it is `10.10.10.1`).
4. A GPS fix and a heading source on the bus (the EV's own sensor provides heading;
   the integration reads it as `HDT` from the DataHub feed).

## Installation

### Option A — HACS (recommended)

1. HACS → ⋮ menu → **Custom repositories**.
2. Repository: `https://github.com/hoittr/ha-datahub-autopilot`, type
   **Integration**, **Add**.
3. Find **DataHub Autopilot Remote** in HACS, **Download**, restart Home Assistant.

### Option B — manual

1. Copy the `custom_components/datahub_autopilot/` folder into your Home Assistant
   `config/custom_components/` directory (create `custom_components` if needed):

   ```
   config/
   └── custom_components/
       └── datahub_autopilot/
           ├── __init__.py
           ├── manifest.json
           └── ...
   ```

2. Restart Home Assistant.

### Option C — from the release zip

Each GitHub release has a `datahub_autopilot-<version>.zip` attached (built by the
release workflow; locally reproducible with `scripts/package.sh`). Unzip it into
`config/custom_components/` (it contains the `datahub_autopilot` folder), then
restart.

## Configuration

1. **Settings → Devices & Services → Add Integration → DataHub Autopilot Remote.**
2. Enter the DataHub's IP (default `10.10.10.1`) and a name. The flow verifies it can
   reach the NMEA feed before finishing.

Everything else is tunable later under **Configure** on the integration card:

| Option | Default | What it does |
|---|---|---|
| Ramp rate | `3.0 °/s` | Max rate the streamed heading changes — keeps course changes smooth (a 90° turn becomes a 30 s swing). Lower = gentler. |
| Max runtime | `60 min` | Safety watchdog: auto-disengages after this long engaged. `0` disables (not recommended). |
| GPS stale timeout | `10 s` | Auto-disengage if the DataHub stops sending GPS fixes. |
| Waypoint projection distance | `3.0 nm` | How far ahead the synthetic waypoint sits. No reason to change it. |
| Magnetic variation | `-12 °E` | Cosmetic magnetic bearing in the BOD sentence (−12 = 12°W). Set your local variation; the pilot steers on the true bearings either way. |
| COG fallback | `on` | If no fresh HDT heading exists when engaging, lock to GPS course-over-ground instead — only above the minimum SOG below. |
| Min speed for COG fallback | `1.0 kn` | COG is noise when stationary; never lock to it below this speed. |
| UDP / TCP port | `11101` / `11102` | DataHub firmware defaults. Leave alone. |

## Entities

With the default name ("Autopilot remote") you get:

| Entity | Type | Purpose |
|---|---|---|
| `switch.autopilot_remote_steering` | Switch | **Engage/disengage.** On = current heading locked and streaming. Attributes: `heading_source`, `engaged_at`, `auto_stop_in_s`, `last_disengage_reason`. |
| `button.autopilot_remote_port_10` | Button | Nudge 10° to port. |
| `button.autopilot_remote_port_1` | Button | Nudge 1° to port. |
| `button.autopilot_remote_starboard_1` | Button | Nudge 1° to starboard. |
| `button.autopilot_remote_starboard_10` | Button | Nudge 10° to starboard. |
| `sensor.autopilot_remote_locked_heading` | Sensor | **The readout**: locked heading, °T. Blank when not engaged. Attributes: `streamed_heading`, `ramping`, `heading_source`. |
| `number.autopilot_remote_target_heading` | Number | Dial an absolute course (0–359 °T). |
| `sensor.autopilot_remote_boat_heading` | Sensor | Live boat heading (HDT) from the bus. |
| `sensor.autopilot_remote_speed_over_ground` | Sensor | SOG in knots. |
| `sensor.autopilot_remote_streamed_heading` | Sensor (diagnostic) | The ramped heading actually on the wire — watch it swing during a turn. |
| `sensor.autopilot_remote_rudder_angle` | Sensor (diagnostic) | Live rudder angle (RSA). |
| `binary_sensor.autopilot_remote_datahub_link` | Binary sensor (diagnostic) | TCP feed to the DataHub is up. |

The buttons and the number are **deliberately greyed out until steering is engaged** —
a press can never do anything unless you've explicitly engaged first.

## Using it on the water

1. **Get underway** with way on, pilot in Standby or Auto, hand on the helm.
2. In Home Assistant, turn on **Steering**. The integration locks the boat's current
   heading and starts streaming — the locked-heading readout lights up. (If it
   refuses, it will tell you why: no GPS fix, no heading, no DataHub.)
3. On the **p70**, engage **TRACK** mode. The pilot picks up the synthetic waypoint
   and steers the locked heading. Because the locked heading *is* your current
   heading, nothing lurches.
4. Walk to the bow. Nudge with **±1° / ±10°**, or dial a course into **Target
   heading**. Watch the locked-heading readout; the streamed-heading diagnostic shows
   the ramp in progress during bigger turns.
5. Done: press **STANDBY on the p70** (always the primary disengage), then turn the
   **Steering** switch off.

If Home Assistant restarts, WiFi drops, or the GPS feed goes stale, streaming stops
and the pilot falls out of Track following on stale data — it will alarm on the p70.
The integration also raises a persistent notification whenever it auto-disengages.

## Services

All four services are available for automations and scripts:

```yaml
# Nudge 10° to port (same as the button)
service: datahub_autopilot.adjust_heading
data:
  degrees: -10
```

```yaml
# Steer an absolute course (ramped on the wire, so a big change = smooth swing)
service: datahub_autopilot.set_heading
data:
  heading: 235
```

```yaml
# Engage (lock current heading) / disengage
service: datahub_autopilot.engage
```

```yaml
service: datahub_autopilot.disengage
```

## Events

For automations, the integration fires:

- `datahub_autopilot_engaged` — data: `heading`, `source`, `entry_id`
- `datahub_autopilot_disengaged` — data: `reason`, `auto`, `last_heading`,
  `entry_id`. `auto` is `true` whenever the integration stopped itself — the
  max-runtime watchdog, stale GPS, an internal streaming error, or an
  integration reload/shutdown — and `false` only when you switched it off or
  called the disengage service.

One honest limitation: if Home Assistant itself crashes or loses power, no event
fires at all. The backstop for that case is the pilot's own behavior — it drops
out of Track following and alarms on the p70 when its nav data goes stale.

## Dashboard

A ready-to-paste remote using only core cards (`examples/dashboard-remote.yaml`):

```yaml
type: vertical-stack
cards:
  - type: entities
    entities:
      - entity: switch.autopilot_remote_steering
        name: Steering (stream to pilot)
      - entity: binary_sensor.autopilot_remote_datahub_link
        name: DataHub link
  - type: conditional
    conditions:
      - condition: state
        entity: switch.autopilot_remote_steering
        state: "off"
    card:
      type: markdown
      content: >-
        ⚠️ **Not engaged.** The pilot is not being steered from here. Turn on
        Steering, then select TRACK on the p70.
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
        name: Dial a course (°T)
```

It looks like this: engage switch on top, a warning banner when idle, a big
LOCKED/Boat/SOG row, four fat nudge buttons sized for a phone in one hand on a moving
foredeck, and a dial-a-course box at the bottom.

## Automation examples

More in `examples/automations.yaml` — highlights:

**Phone alert whenever the integration stops itself** (max-runtime watchdog, stale
GPS, internal error, or a reload/shutdown — anything with `auto: true`; a hard HA
crash can't alert from HA, see Events above):

```yaml
automation:
  - alias: "Autopilot remote: watchdog disengaged"
    trigger:
      - platform: event
        event_type: datahub_autopilot_disengaged
        event_data:
          auto: true
    action:
      - service: notify.mobile_app_YOUR_PHONE
        data:
          title: "⚠️ Autopilot remote stopped"
          message: >-
            Streaming stopped: {{ trigger.event.data.reason }}.
            The pilot will drop Track on stale data — check the helm.
          data:
            push:
              sound:
                name: default
                critical: 1
                volume: 1.0
```

**Belt-and-braces anchor guard — never stream when the boat isn't moving:**

```yaml
automation:
  - alias: "Autopilot remote: disengage when stationary"
    trigger:
      - platform: numeric_state
        entity_id: sensor.autopilot_remote_speed_over_ground
        below: 0.5
        for: "00:03:00"
    condition:
      - condition: state
        entity_id: switch.autopilot_remote_steering
        state: "on"
    action:
      - service: datahub_autopilot.disengage
      - service: notify.mobile_app_YOUR_PHONE
        data:
          message: "Autopilot remote disengaged: boat appears stationary."
```

**Voice steering** (expose these scripts to Assist/Google/Alexa):

```yaml
script:
  helm_port_ten:
    alias: "Port ten"
    sequence:
      - service: button.press
        target:
          entity_id: button.autopilot_remote_port_10
  helm_starboard_ten:
    alias: "Starboard ten"
    sequence:
      - service: button.press
        target:
          entity_id: button.autopilot_remote_starboard_10
```

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Config flow says *cannot connect* | HA isn't on the DataHub's network, or wrong IP. From the HA host: `nc -vz 10.10.10.1 11102`. |
| Steering switch refuses with *no fresh GPS fix* | The DataHub isn't forwarding position. Check its NMEA source is the N2K bus and the GPS is up. |
| Refuses with *no usable heading* | No `HDT` on the feed and the boat is too slow for COG fallback. Get underway, or check the EV sensor is publishing heading. |
| Engaged in HA but the pilot does nothing | The pilot isn't in **TRACK** mode (engage it on the p70), or the DataHub Autopilot feature isn't enabled (Services → NMEA → Advanced). |
| p70 asks to confirm once when you engage Track | Normal and unavoidable — Raymarine requires it for any non-Raymarine nav source. |
| p70 prompts repeatedly / continuously | The pilot is seeing the waypoint identity change or its nav data flapping: DataHub conversion dropping out (check the DataHub link sensor and reboot the DataHub), another nav source feeding the pilot, or DataHub firmware minting a new waypoint identity on every update (see Known issues — not fixable from this side). |
| Pilot drops out of Track at random | Anything interrupting the 1 Hz stream: WiFi dropouts between HA and the DataHub, HA restarts. Check `binary_sensor…datahub_link` history. |
| Buttons greyed out | By design: engage the Steering switch first. |
| Everything works but the boat doesn't turn | You're at ~0 kn. No water over the rudder = no turning. See the safety section. |

## Known issues (field-tested 2026-08)

On-water testing against a DataHub (FW 4.x) surfaced defects **in the DataHub's
conversion**, not in this integration — all reported to PredictWind:

- **Output starvation:** the DataHub's converted route data dropped off the N2K bus
  in 3–10 s bursts (up to 80% absent), measured identically for two independent
  senders while all its other output flowed cleanly. Each dropout knocks the pilot
  out of Track and forces a re-confirm. A DataHub power-cycle is the first remedy.
- **Arrival flags latched on:** the injected "not arrived" flags (`V,V`) come back
  asserted (`A,A`) on the bus, which can re-trigger the pilot's waypoint-advance
  cycle by itself.
- **Waypoint identity churn:** the p70's Waypoint Advance prompt fires on waypoint
  *name/ID* change (Raymarine-documented). The DataHub assigns its own numeric
  waypoint identities, and with a continuously moving synthetic waypoint it can
  mint a new identity per update → continuous confirm prompts. The feature was
  designed for apps sending one *static* waypoint per leg (AquaMap/OpenCPN), so
  this usage is outside its tested envelope.

If you hit continuous prompting, the robust long-term alternative is driving the
Evolution pilot in AUTO mode directly over NMEA2000 (locked-heading commands via an
isolated USB-CAN adapter) — no Track mode, no conversion, no prompts. A future
version of this integration may add that as a second backend.

## Design notes & limitations

- **Track-mode method:** the pilot follows a route it *believes* comes from a
  chartplotter. Mode changes (Standby/Auto/Track) remain physical-only — the DataHub
  "does not send controls for the autopilot heads" per PredictWind, confirmed by
  testing. If you want prompt-free keypad emulation (PGN 126720) in plain Auto mode,
  that requires hardware on the N2K bus (e.g. an isolated USB-CAN adapter); that is a
  different, complementary project.
- The stream **must be continuous**; the integration sends at 1 Hz and treats any
  stall (stale GPS, dead link, HA shutdown) as a reason to disengage loudly.
- Heading changes are executed by moving the synthetic waypoint, never by big jumps:
  the on-wire heading ramps at the configured rate toward the target.
- The four sentences on the wire per second: `ECXTE` (zero cross-track error),
  `ECRMB` (bearing + range to the projected waypoint), `ECAPB` (bearing to steer),
  `ECBOD` — the same set OpenCPN emits for an active route, which is exactly what the
  DataHub's converter expects.

## Development

```bash
python3 -m pytest tests/ -v
```

The test suite includes a golden differential test that compares generated sentences
byte-for-byte against the original field-proven generator script.

## License

MIT — see [LICENSE](LICENSE). No warranty: you are streaming steering commands at a
boat. Read the safety section again.
