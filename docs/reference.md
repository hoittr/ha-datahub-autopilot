# Reference

How the Signal K backend works, every entity, what "unavailable" means, the six
services and the two events.

Part of the documentation of [Marine Autopilot Remote](../README.md). The safety
rules are in the README: [read them first](../README.md#safety). When in doubt,
press STANDBY on the p70 and steer by hand.

## How it works (Signal K backend)

Your Signal K server (for most people: **Venus OS Large on a Victron Cerbo GX**,
which is on the NMEA2000 backbone through a VE.Can port) runs the
[`signalk-autopilot`](https://github.com/SignalK/signalk-autopilot) plugin. That
plugin speaks Raymarine's proprietary NMEA2000 messages: the **±1/±10 keypad
presses** (PGN 126720), **mode changes** (PGN 126208; this integration sends
Auto and Standby only), and **locked-heading commands**. Home Assistant sends
mode and course commands to Signal K as REST requests, sends each keypress over
the Signal K WebSocket (a frame on an open socket goes out exactly once, where
an HTTP request can be silently repeated after a dropped connection: a doubled
nudge), and mirrors the pilot's live state over that same WebSocket.

```
  Phone (±1/±10)
    |  WiFi/LAN
    v
  Home Assistant         this integration
    |  REST/WS
    v
  Signal K (Cerbo GX)    signalk-autopilot plugin
    |  N2K (PGN 126720/126208)
    v
  EV pilot in AUTO
```

The plugin sends Raymarine's own keypad and mode messages, so the pilot should
ask for no confirmation, and each press should be one bounded course change in
the pilot's normal Auto mode. That is the design. At the dock, on one boat, it
is also what was seen: Auto, Standby and the ±1 and ±10 keys raised no prompt on
the p70, and each key changed the p70's locked heading by exactly its amount
(see [Field status](../README.md#field-status)). How the boat answers under way
has not yet been tried. The pilot is the source of truth: press +10 on the p70
itself and HA's readout updates too. A mode or course command counts as done
when the pilot's own broadcast shows it, not when the plugin says so.

## Entities

With the default name ("Autopilot remote"):

| Entity | Purpose |
|---|---|
| `switch.autopilot_remote_steering` | **Engage / disengage.** Signal K: on = the pilot is steering (Auto, Wind vane or Track), off = the pilot says Standby. Turning it on engages Auto, from Standby only; turning it off sends Standby. DataHub: start/stop streaming. Attributes: `backend`, `heading_source`, `last_disengage_reason`, `pilot_state` (Signal K), and while engaged `engaged_at` (when the remote saw the pilot engage) and `auto_stop_in_s` (DataHub). |
| `button.autopilot_remote_port_10` / `_port_1` / `_starboard_1` / `_starboard_10` | Course nudges: one Raymarine keypress each on Signal K. Available while the pilot is in Auto or Wind (Signal K) or while streaming is engaged (DataHub). |
| `button.autopilot_remote_standby` | **Standby, always available** (Signal K only). Sends Standby whatever the remote knows about the pilot, also while the switch is unavailable. Fails unless the pilot itself confirms; the error says whether the command went out. |
| `sensor.autopilot_remote_locked_heading` | **The readout**: the pilot's locked heading in whole degrees (°M on Signal K; °T on DataHub). Unknown when not engaged. |
| `sensor.autopilot_remote_pilot_state` | Standby / Auto / Wind vane / Track (Signal K only). |
| `number.autopilot_remote_target_heading` | Dial an absolute course (Signal K: Auto mode only). At most **30° per entry** from the locked heading shown; for more, use the `set_heading` service. |
| `sensor.autopilot_remote_boat_heading` | Live boat heading (°M on Signal K; °T on DataHub). |
| `sensor.autopilot_remote_speed_over_ground` | SOG (kn). |
| `sensor.autopilot_remote_rudder_angle` | Rudder angle (diagnostic). Needs a rudder reference on the bus; without one it stays unknown. |
| `binary_sensor.autopilot_remote_data_link` | Link to Signal K / DataHub is up (diagnostic). On Signal K it says nothing about the pilot: see below. Installs upgraded from v1 keep the old id `…_datahub_link`. Home Assistant names it Data link; the README and the example dashboard call it Link. |
| `sensor.autopilot_remote_streamed_heading` | DataHub only (diagnostic): the ramped heading actually on the wire. |

<p align="center">
  <img src="images/device-page-light.png" width="640" alt="The device page of a Signal K remote in Home Assistant with the pilot in Auto. Controls: Port 1, Port 10, Standby, Starboard 1, Starboard 10, the Steering switch, on, and Target heading 235°. Sensors: Boat heading 236°, Locked heading 235°, Pilot state Auto and Speed over ground 6.3 kn. Diagnostic: Data link Connected and Rudder angle -1.0°">
</p>

*The device page of a Signal K remote, pilot in Auto: the entities under the
names Home Assistant gives them. The picture was made with a simulated pilot,
not on a boat.*

### What "unavailable" means (Signal K backend)

Signal K never expires a value and replays its cache to every new connection, so
the integration judges each value by its own timestamp against the server's
clock:

- The Steering switch, Pilot state and Locked heading are available only while
  the link is up **and** the pilot's own state message is less than 10 s old.
  The nudge buttons and the dial additionally need Auto/Wind and Auto.
- Boat heading, SOG and rudder angle are available while the link is up and read
  *unknown* when their own data is older than 10 s.
- So: Data link on with the switch unavailable means Signal K is reachable but
  the pilot is silent (switched off, or its bus connection is down).
- A pilot mode the integration does not know shows the switch as *unknown*:
  neither on nor off.
- Home Assistant **silently skips** an action on an unavailable entity:
  `button.press` on a greyed-out nudge and `switch.turn_off` on an unavailable
  switch report success and send nothing. In automations, scripts and voice
  commands call the services below instead: they say why nothing was sent, and
  `datahub_autopilot.disengage` sends Standby even when the remote is blind.
- The **Standby button** is the exception: it is never unavailable while the
  integration is loaded, so on a dashboard it still works when the switch is
  greyed out.

## Services

Every service takes an optional `config_entry_id` naming the remote it is for.
With one remote you never need it. With several (say Signal K next to a leftover
DataHub entry) every service except `disengage` refuses to guess: *"Several
autopilot remotes are loaded (…): pass config_entry_id to say which one this
command is for. Nothing was sent"*. `disengage` without an id, or with one that
matches no loaded remote, goes to **all** remotes. In the UI pick the remote in
the *Autopilot remote* field; in YAML a template finds the id from any of the
remote's entities:

```yaml
service: datahub_autopilot.adjust_heading
data:
  degrees: -10
  config_entry_id: "{{ config_entry_id('switch.autopilot_remote_steering') }}"
```

Errors from a service start with the remote's name and backend, e.g. *"Autopilot
remote (Signal K): Pilot is in 'standby' — nudges need Auto or Wind mode (engage
first)"*.

```yaml
# Nudge: whole degrees, sent as ±10 and ±1 keypresses 0.3 s apart
# (-23 = -10, -10, -1, -1, -1). Signal K: pilot in Auto or Wind.
service: datahub_autopilot.adjust_heading
data:
  degrees: -10
```

OK means every key was sent. A run stops if the pilot leaves Auto/Wind, if
`disengage` is called or if a key is not acknowledged, and the error says how
far it got: *"applied 3 of 12 keypresses (-30 of -120 deg): …"*. In Wind mode
the same keys change the wind angle (per the plugin's README).

A fraction is rounded to the nearest whole degree, halves away from zero (0.5 is
one key, 2.5 is three); an amount of less than half a degree is refused, not
reported as done.

Course commands (`adjust_heading`, the nudge buttons, `set_heading`, the dial,
`tack` and `advance_waypoint`) run one at a time. One that finds another still
running waits at most 2 s and then fails with *"another course command is in
progress; nothing was sent"*: a key goes out when it is pressed or not at all,
never ten seconds later behind a course change the pilot was slow to confirm.
For up to a second after a mode change the plugin can refuse one of them for the
mode the pilot has just left; the plugin has then sent nothing, and the command
is offered once more after 1 s, once per call, if the pilot still reports a mode
that allows it and no `disengage` has come.

```yaml
# Dial an absolute course, however large the turn (0-360; Signal K: degrees
# magnetic, pilot in Auto; DataHub: degrees true)
service: datahub_autopilot.set_heading
data:
  heading: 235
```

On Signal K this returns OK when the pilot reports a locked heading within 1° of
the request, and fails after 10 s with *"the pilot did not confirm the new
course (locked heading reads …)"*.

```yaml
# Engage: Signal K puts the pilot in Auto, from Standby only
service: datahub_autopilot.engage
```

Already in Auto: nothing is sent. Steering in Wind or Track: refused (*"already
steering in wind; mode not changed"*). No live pilot data: refused (*"pilot
state unknown (no live data from the pilot)"*).

```yaml
# Disengage: Signal K sends STANDBY (attend the helm). Always sent, whatever
# the remote believes the pilot's state to be; also stops a running nudge.
service: datahub_autopilot.disengage
```

On Signal K this returns OK when the pilot itself reports Standby after the
command (over the stream; when the stream is down, read from Signal K's REST
API). If the plugin says done but the pilot stays silent, it fails after a few
seconds with *"Standby was sent but is NOT confirmed: Signal K has no live data
from the pilot, check the p70"*. It also drops every course command that was
still waiting for its turn (*"stopped by a disengage command; nothing was
sent"*), and until it returns every other command to that remote is refused (*"a
Standby command is in progress; nothing was sent"*); a second `disengage` is
sent like the first. Unlike the other services it is never rejected for its data
or its target: a target, an `entity_id`, extra fields or an empty
`config_entry_id` are ignored, so an automation written for v2.0.0 still gets
its Standby out. A `config_entry_id` that matches no loaded remote (an entry
that was deleted and added again has a new id) sends Standby to **all** loaded
remotes and logs a warning naming the id. Only with no remote loaded at all is
it an error.

```yaml
# Auto-tack, the p70's two-key tack (Signal K only; pilot in Auto or Wind)
service: datahub_autopilot.tack
data:
  direction: port
```

`direction` is **the way the bow turns**: `port` sends the -1 and -10 keys
together (Raymarine's "tack to port"), `starboard` the +1 and +10 keys. It is a
tack only if that is the side the wind is on; give the other side and you are
asking the pilot to turn away from the wind: a bear-away, possibly a gybe.
Nothing here checks the wind, and how far the pilot turns (its AutoTack angle,
and what it does in Auto rather than Wind vane mode) has not been verified.

```yaml
# Send the Raymarine "advance waypoint" command (Signal K only). Accepted only
# while the pilot is live in Track mode; otherwise nothing is sent.
service: datahub_autopilot.advance_waypoint
```

## Events

| Event | Data |
|---|---|
| `datahub_autopilot_engaged` | `entry_id`, `heading`, `source` |
| `datahub_autopilot_disengaged` | `entry_id`, `reason`, `auto`, `last_heading` |

Signal K backend: both come from the pilot's own state broadcast, so they fire
the same way whether the change was made in HA or on the p70.

- **engaged**: the pilot went from Standby to Auto, Wind or Track. `heading` is
  the locked heading the pilot reported for this engagement (whole °M). The
  event waits up to 2 s for it; if the pilot reports none in that time,
  `heading` is `null`, so templates must allow for that. `source` reads e.g.
  `pilot state -> auto`.
- **disengaged**: the pilot went to Standby. `reason` reads
  `pilot state -> standby`, `auto` is always `false`, `last_heading` is the last
  locked heading seen, or `null`.
- Nothing fires for a change between Auto, Wind and Track, for the state found
  when Home Assistant starts or the integration is reloaded, or when the pilot's
  data goes stale or the link drops (for that, watch the Steering switch going
  `unavailable`). If the pilot changed mode while the remote could not see it,
  the event fires when its data is back.
- **A pilot that loses power fires no disengaged event.** It stops talking, so
  all the remote sees is the Steering switch going from `on` to `unavailable`:
  the same as a dropped link. The third example automation alerts on exactly
  that, and its message says what is known: the remote cannot see the pilot,
  which may or may not still be steering.

DataHub backend: engaged when streaming starts (`heading` in °T, `source` is
`heading sensor (HDT)` or `COG`), disengaged when it stops. `auto` is `true`
when a watchdog, an internal error or a reload/shutdown stopped the stream
rather than you.
