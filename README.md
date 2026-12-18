# Marine Autopilot Remote for Home Assistant

Steer a **Raymarine Evolution autopilot** (EV-100/EV-200, p70/p70s head) from your
phone — port/starboard nudge buttons, a locked-heading readout, engage/standby, and
tack. A true "steer from the bow" remote.

**Two backends:**

| | Signal K *(recommended)* | DataHub Track-mode *(legacy)* |
|---|---|---|
| Path | HA → Signal K (e.g. Cerbo GX) → Raymarine key/mode commands on NMEA2000 | HA → PredictWind DataHub → synthetic route → pilot in Track |
| Pilot mode | Plain **Auto** — no route, no nav data | Track (engage manually on the p70) |
| Confirmation prompts | **None expected**: ±1/±10 are sent as Raymarine keypad presses (not yet confirmed on a real pilot, see safety) | One per Track engage *minimum*; see Known issues |
| Extras | Tack, remote Auto/Standby, pilot-state sensor, no GPS fix needed | Max-runtime & stale-GPS watchdogs |

| Entities | |
|---|---|
| **Buttons** | Port 10, Port 1, Starboard 1, Starboard 10, Standby (Signal K) |
| **Readout** | Locked heading, pilot state, boat heading, SOG, rudder angle |
| **Control** | Steering switch (Auto/Standby), target-heading dial, 6 services |

---

## ⚠️ Read this first — safety

This integration commands a machine that physically moves your rudder.

- **Field status of v2.1.0.** The Signal K backend has been tested end to end
  against a real Signal K server (2.37.0) running the real signalk-autopilot plugin
  (2.6.0), with a *simulated* EV-1 on the bus. It has **not yet commanded a real
  pilot.** Everything this README says about what the pilot itself does (no
  confirmation prompt, every keypress honoured, how it tacks) is an expectation
  from the plugin's source and Raymarine's p70 manual, not an observation. Prove it
  on your boat with the [dockside first-run checklist](#dockside-first-run-checklist)
  before you rely on it.
- **Someone must be able to reach STANDBY on the p70 at all times.** This remote is
  a convenience layer, not a substitute for a watch.
- **With the Signal K backend, turning the Steering switch OFF puts the pilot in
  STANDBY** — the boat is instantly hand-steering. That is exactly what the Standby
  button on the p70 does; treat the switch with the same respect. Turning it ON
  from Standby puts the pilot in **Auto**: it takes the helm on the heading the
  boat has at that moment.
- **Keep the Steering switch away from voice assistants and bulk actions.** Home
  Assistant exposes switches to Assist by default, and "turn off all switches", an
  area-wide or `entity_id: all` action, or a scene reaches this one like any other:
  off is Standby under way, on is Auto while somebody is steering by hand. Un-expose
  it (Settings → Voice assistants → Expose) and keep it, and the Target heading
  number, out of groups, scenes and "all" actions. The same goes for the **Standby
  button**: a press is Standby under way, and a `button.press` aimed at an area or
  at `all` presses it together with the nudges.
- The pilot — not Home Assistant — does the steering. If HA, WiFi, or Signal K die,
  the pilot simply keeps steering its locked heading and you walk back to the p70.
  With the Signal K backend nothing is sent to the pilot when HA stops, restarts or
  reloads the integration. It follows that a dead remote cannot stop the pilot
  either.
- **Nudges are bounded; `set_heading` is not.** A nudge button is one ±1° or ±10°
  keypress. The *Target heading* dial accepts at most **30° per entry** (a number
  box sends whatever is in it when it loses focus: "23" on the way to "235").
  The `set_heading` service has **no limit**: any course, however large the turn,
  at once. `adjust_heading` takes up to ±180° and sends it as a run of keypresses.
- **"OK" after a nudge or a tack means the key was sent, not that the pilot
  turned.** The pilot does not acknowledge a keypress: watch the locked heading.
  Engage, disengage and `set_heading` are different: they return OK when the
  pilot's own broadcast shows the new mode or course.
- **A disengage is OK only when the pilot itself has reported Standby after the
  command.** Standby is always sent, also when the remote cannot see the pilot. If
  the pilot then does not answer (switched off, or Signal K has lost the Raymarine
  bus), the call fails with *"Standby was sent but is NOT confirmed: … check the
  p70"*: the command went out and nobody knows whether the pilot acted on it. The
  plugin's own "done" is not taken for an answer, because it reads Signal K's last
  stored value, however old. While a Standby is in progress the remote sends
  nothing else. An engage or course change still on its way to Signal K is
  withdrawn first (its connection is reset), and so is a nudge or tack key that
  Signal K has not acknowledged half a second later: what was still queued on
  the Home Assistant side is then never delivered. What had already left it
  cannot be recalled and can still be carried out, also after the Standby.
- **Old data is never shown as current.** When the pilot's data is more than 10 s
  old, the Steering switch, Pilot state and Locked heading go *unavailable*
  instead of keeping their last value: "off" always means "the pilot says
  Standby". Unavailable means the remote cannot see the pilot, and nothing else:
  the pilot may be steering as before, or it may have lost power, in which case
  nobody is steering. Go to the helm.
- **When the switch is unavailable, use the Standby button.** Home Assistant drops
  an action on an unavailable entity without an error, so the greyed-out switch
  cannot be turned off. The **Standby button** (Signal K backend) is available
  whenever the integration is loaded and always sends the command, as does the
  `disengage` service.
- **First trials:** dockside first, then open water, daylight, sea room; a ±1°
  nudge before a ±10°. Use the [checklist](#dockside-first-run-checklist).

## How it works (Signal K backend)

Your Signal K server (for most people: **Venus OS Large on a Victron Cerbo GX**,
which is on the NMEA2000 backbone through a VE.Can port) runs the
[`signalk-autopilot`](https://github.com/SignalK/signalk-autopilot) plugin. That
plugin speaks Raymarine's proprietary NMEA2000 messages: the **±1/±10 keypad
presses** (PGN 126720), **mode changes** (PGN 126208; this integration sends Auto
and Standby only), and **locked-heading commands**. Home Assistant sends mode and
course commands to Signal K as REST requests, sends each keypress over the Signal K
WebSocket (a frame on an open socket goes out exactly once, where an HTTP request
can be silently repeated after a dropped connection: a doubled nudge), and mirrors
the pilot's live state over that same WebSocket.

```
┌────────┐   WiFi/LAN   ┌────────────────┐  REST/WS   ┌──────────────┐  N2K (PGN 126720/126208) ┌──────────┐
│ Phone  │─────────────▶│ Home Assistant │───────────▶│ Signal K     │─────────────────────────▶│ EV pilot │
│ (±1/10)│              │ this integration│           │ (Cerbo GX)   │                          │ in AUTO  │
└────────┘              └────────────────┘            └──────────────┘                          └──────────┘
```

The plugin sends Raymarine's own keypad and mode messages, so **no confirmation
prompt is expected**: each press should be one bounded course change in the pilot's
normal Auto mode. That is the design, and it is still to be confirmed on a real
pilot (see safety). The pilot is the source of truth: press +10 on the p70 itself
and HA's readout updates too. A mode or course command counts as done when the
pilot's own broadcast shows it, not when the plugin says so.

## Prerequisites (Signal K backend)

1. A **Signal K server connected to the NMEA2000 backbone the EV-1 is on**. The
   tested path is a Victron **Cerbo GX**:
   - Cable a VE.Can port to a spare N2K tee (Victron cable `ASS030520200`; no
     terminator in that port's second RJ45; **remove the fuse** in the cable's power
     lead — your backbone is already powered).
   - Set that port's profile to *VE.Can & NMEA2000 (250 kbit/s)*.
   - Switch to **Venus OS Large** (Settings → General → Firmware → Online updates →
     Image type: Large; on older Venus versions Settings → Firmware → Online
     updates) and enable Signal K.
   - Signal K needs an NMEA 2000 connection on the CAN interface that port uses:
     `can0` on the original Cerbo GX; on the Cerbo GX **MK2** and Ekrano, VE.Can 1
     is `vecan0` (Signal K's preconfigured connection) and VE.Can 2 is `vecan1`.
     If the Raymarine backbone is on a port without a connection, add one (Server →
     Data Connections). The author's MK2 has the Victron bus on `vecan0` and the
     Raymarine backbone on `vecan1`, through a second connection.
   - **Check, and do not change a connection that passes:** open
     `http://venus.local:3000/signalk/v1/api/sources` and find the entry whose
     `n2k.modelVersion` is `Raymarine EV-1 Course Computer`; its `n2k.src` is the
     pilot's address (normally 204). With the pilot switched on,
     `steering.autopilot.state` in the Data Browser updates about once a second.
     Signal K shows that path on its own, without the plugin, so seeing it does
     not prove the plugin is installed.
2. The **`signalk-autopilot` plugin**. In the Signal K Appstore, search for
   "autopilot" (the package is `@signalk/signalk-autopilot`, listed as "Signal K
   autopilot") and install it. Restart Signal K, then under
   Server → Plugin Config → "Autopilot Control":
   - Enable it, *Autopilot Type*: **Raymarine NMEA2000**.
   - *Raymarine NMEA2000 ID*: the pilot's address from step 1, **204** unless yours
     differs. The form says **"No EV-1 Found"** on this stack: expected, not an
     error (its discovery looks for a field this Signal K version does not
     publish). The plugin always sends to the configured ID and never updates it
     by itself.
   - Leave *Act as the Raymarine p70 control head (WARNING: unknown consequences)*
     **unticked**.
   - *Enable Autopilot V2 API* may stay on: with it the plugin re-publishes the
     pilot state under its own name, and the integration ignores that copy once it
     has seen the pilot's own NMEA 2000 data. (The plugin's README says KIP's
     autopilot widget needs it off. Either setting works here.)
   - The plugin's commands go out on **every** NMEA 2000 connection of the server,
     so on a Cerbo they are also transmitted on the Victron VE.Can bus. They are
     addressed to the pilot's ID and harmless there as long as no device on that
     bus holds the same address (none does on the author's boat).
3. If Signal K security is enabled, a **user with Read/Write (or Admin)
   permission**. A read-only user can watch but not command, and the setup refuses
   it. With security disabled, leave the username empty.

## Installation

**HACS:** ⋮ → Custom repositories → `https://github.com/hoittr/ha-datahub-autopilot`
(Integration) → Download → restart HA.

**Manual:** copy `custom_components/datahub_autopilot/` into `config/custom_components/`
and restart. **Release zip:** unzip `datahub_autopilot-<version>.zip` into
`config/custom_components/`.

Needs Home Assistant 2024.6 or newer. The test suite runs on 2024.6 (Python 3.12),
2025.4 (Python 3.13) and 2026.10 (Python 3.14).

## Upgrading from v1

v1 only knew the DataHub. v2 kept the service names and entity ids, but on a Signal
K remote they now command the real pilot. Before you add Signal K:

1. **Search your automations and scripts for `datahub_autopilot.` calls.** The v1
   examples shipped a "disengage when stationary" automation that calls
   `datahub_autopilot.disengage` when SOG stays under 0.5 kn for 3 minutes. On
   Signal K, `disengage` means **STANDBY**: stemming a tide or becalmed in Auto,
   that automation would hand you the helm unasked. Delete it. The v1 "watchdog
   disengaged" alert (`event_data: auto: true`) never fires on Signal K, and the v1
   "engaged" message tells you to select TRACK. Start again from the current
   `examples/automations.yaml`.
2. **Delete the DataHub entry before you add Signal K** (or give the new remote
   another name). Both default to "Autopilot remote", and entity ids come from the
   name: the ids in this README, the dashboard and the examples belong to whichever
   entry had the name first. The setup now refuses a second remote with a name
   already in use. If you added Signal K next to the DataHub entry under v2.0.0,
   your Signal K entities carry `_2` ids (`switch.autopilot_remote_steering_2`, …)
   and the documented ids still drive the DataHub entry: delete both entries and
   add Signal K again.
3. **With more than one remote, say which one you mean.** Every service except
   `disengage` now refuses to act until you pass `config_entry_id`; `disengage`
   goes to all of them (see [Services](#services)).

A DataHub entry upgraded from v1 keeps its entity ids, including
`binary_sensor.autopilot_remote_datahub_link`. There is no way back: v1.0.0 cannot
load an entry that v2 has migrated (from reading the code; not tried).

Also new in 2.1.0, if you ran 2.0.0: entities go *unavailable* instead of showing
old data (a test for the switch being `off` now matches only a live Standby);
`engage` never takes the pilot out of Wind or Track; the dial is limited to 30° per
entry; the engaged event's `heading` can be `null`; a Signal K entry can be
edited with **Reconfigure**; there is a **Standby button** that works while the
switch is unavailable; `disengage` fails unless the pilot itself confirms Standby;
a course command that would have to wait more than 2 s for another one is
dropped instead of being sent late; an engage or course change that Signal K
does not answer is withdrawn (its connection is reset, so that nothing is left
queued on the Home Assistant side); nothing else is sent while a Standby is in
progress; and `advance_waypoint` needs the pilot live in Track.

## Configuration

Settings → Devices & Services → Add Integration → **Marine Autopilot Remote**:

1. **Pick the backend** — Signal K (recommended) or DataHub Track-mode (legacy).
2. Signal K: host (`venus.local` or the Cerbo's IP), port (`3000`), optional
   username/password, *Use SSL/TLS*, *Verify the SSL certificate* (only used with
   SSL; turn it off for Signal K's own self-signed certificate) and a name. Before
   it finishes, the flow checks that the server is a Signal K server, that a
   secured server was given a login, that the login works, that the user is not
   read-only, and that the signalk-autopilot plugin is installed and enabled (when
   the server can tell; an older server that cannot is let through). These checks
   only read: nothing is sent to the pilot during setup.
3. DataHub: the DataHub's IP (see the legacy section below).

The name must differ from every other autopilot remote, because the entity ids are
built from it.

To change the host, port, SSL settings or credentials of a Signal K remote later
(for example after enabling Signal K security), open the entry's ⋮ menu →
**Reconfigure**. It runs the same checks and keeps entity ids and history.
*Configure* only holds the DataHub streaming options.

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
| `binary_sensor.autopilot_remote_data_link` | Link to Signal K / DataHub is up (diagnostic). On Signal K it says nothing about the pilot: see below. Installs upgraded from v1 keep the old id `…_datahub_link`. |
| `sensor.autopilot_remote_streamed_heading` | DataHub only (diagnostic): the ramped heading actually on the wire. |

**What "unavailable" means (Signal K backend).** Signal K never expires a value and
replays its cache to every new connection, so the integration judges each value by
its own timestamp against the server's clock:

- The Steering switch, Pilot state and Locked heading are available only while the
  link is up **and** the pilot's own state message is less than 10 s old. The nudge
  buttons and the dial additionally need Auto/Wind and Auto.
- Boat heading, SOG and rudder angle are available while the link is up and read
  *unknown* when their own data is older than 10 s.
- So: Data link on with the switch unavailable means Signal K is reachable but the
  pilot is silent (switched off, or its bus connection is down).
- A pilot mode the integration does not know shows the switch as *unknown*: neither
  on nor off.
- Home Assistant **silently skips** an action on an unavailable entity:
  `button.press` on a greyed-out nudge and `switch.turn_off` on an unavailable
  switch report success and send nothing. In automations, scripts and voice
  commands call the services below instead: they say why nothing was sent, and
  `datahub_autopilot.disengage` sends Standby even when the remote is blind.
- The **Standby button** is the exception: it is never unavailable while the
  integration is loaded, so on a dashboard it still works when the switch is
  greyed out.

## Services

Every service takes an optional `config_entry_id` naming the remote it is for. With
one remote you never need it. With several (say Signal K next to a leftover DataHub
entry) every service except `disengage` refuses to guess: *"Several autopilot
remotes are loaded (…): pass config_entry_id to say which one this command is for.
Nothing was sent"*. `disengage` without an id, or with one that matches no loaded
remote, goes to **all** remotes. In the UI pick the remote in the *Autopilot
remote* field; in YAML a template finds the id from any of the remote's entities:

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
`disengage` is called or if a key is not acknowledged, and the error says how far
it got: *"applied 3 of 12 keypresses (-30 of -120 deg): …"*. In Wind mode the same
keys change the wind angle (per the plugin's README).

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
the request, and fails after 10 s with *"the pilot did not confirm the new course
(locked heading reads …)"*.

```yaml
# Engage: Signal K puts the pilot in Auto, from Standby only
service: datahub_autopilot.engage
```

Already in Auto: nothing is sent. Steering in Wind or Track: refused (*"already
steering in wind; mode not changed"*). No live pilot data: refused (*"pilot state
unknown (no live data from the pilot)"*).

```yaml
# Disengage: Signal K sends STANDBY (attend the helm). Always sent, whatever
# the remote believes the pilot's state to be; also stops a running nudge.
service: datahub_autopilot.disengage
```

On Signal K this returns OK when the pilot itself reports Standby after the
command (over the stream; when the stream is down, read from Signal K's REST API).
If the plugin says done but the pilot stays silent, it fails after a few seconds
with *"Standby was sent but is NOT confirmed: Signal K has no live data from the
pilot, check the p70"*. It also drops every course command that was still waiting
for its turn (*"stopped by a disengage command; nothing was sent"*), and until it
returns every other command to that remote is refused (*"a Standby command is in
progress; nothing was sent"*); a second `disengage` is sent like the first.
Unlike the other services it is never rejected for its data or its target: a
target, an `entity_id`, extra fields or an empty `config_entry_id` are ignored,
so an automation written for v2.0.0 still gets its Standby out. A
`config_entry_id` that matches no loaded remote (an entry that was deleted and
added again has a new id) sends Standby to **all** loaded remotes and logs a
warning naming the id. Only with no remote loaded at all is it an error.

```yaml
# Auto-tack, the p70's two-key tack (Signal K only; pilot in Auto or Wind)
service: datahub_autopilot.tack
data:
  direction: port
```

`direction` is **the way the bow turns**: `port` sends the -1 and -10 keys together
(Raymarine's "tack to port"), `starboard` the +1 and +10 keys. It is a tack only if
that is the side the wind is on; give the other side and you are asking the pilot
to turn away from the wind: a bear-away, possibly a gybe. Nothing here checks the
wind, and how far the pilot turns (its AutoTack angle, and what it does in Auto
rather than Wind vane mode) has not been verified.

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

Signal K backend: both come from the pilot's own state broadcast, so they fire the
same way whether the change was made in HA or on the p70.

- **engaged**: the pilot went from Standby to Auto, Wind or Track. `heading` is the
  locked heading the pilot reported for this engagement (whole °M). The event waits
  up to 2 s for it; if the pilot reports none in that time, `heading` is `null`, so
  templates must allow for that. `source` reads e.g. `pilot state -> auto`.
- **disengaged**: the pilot went to Standby. `reason` reads `pilot state ->
  standby`, `auto` is always `false`, `last_heading` is the last locked heading
  seen, or `null`.
- Nothing fires for a change between Auto, Wind and Track, for the state found when
  Home Assistant starts or the integration is reloaded, or when the pilot's data
  goes stale or the link drops (for that, watch the Steering switch going
  `unavailable`). If the pilot changed mode while the remote could not see it, the
  event fires when its data is back.
- **A pilot that loses power fires no disengaged event.** It stops talking, so all
  the remote sees is the Steering switch going from `on` to `unavailable`: the same
  as a dropped link. The third example automation alerts on exactly that, and its
  message says what is known: the remote cannot see the pilot, which may or may
  not still be steering.

DataHub backend: engaged when streaming starts (`heading` in °T, `source` is `heading
sensor (HDT)` or `COG`), disengaged when it stops. `auto` is `true` when a watchdog,
an internal error or a reload/shutdown stopped the stream rather than you.

## Dashboard

Ready to paste (`examples/dashboard-remote.yaml`), core cards only. The nudge cards
need the explicit `tap_action`: without it a tap on a button entity only opens its
more-info dialog. With it, one tap is one real course change, with no confirmation.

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
  - type: button
    entity: button.autopilot_remote_standby
    name: STANDBY
    icon: mdi:hand-back-left
    icon_height: 60px
    tap_action:
      action: call-service
      service: button.press
      target:
        entity_id: button.autopilot_remote_standby
    hold_action:
      action: none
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
        tap_action:
          action: call-service
          service: button.press
          target:
            entity_id: button.autopilot_remote_port_10
        hold_action:
          action: none
      - type: button
        entity: button.autopilot_remote_port_1
        name: −1°
        icon: mdi:chevron-left
        icon_height: 60px
        tap_action:
          action: call-service
          service: button.press
          target:
            entity_id: button.autopilot_remote_port_1
        hold_action:
          action: none
      - type: button
        entity: button.autopilot_remote_starboard_1
        name: +1°
        icon: mdi:chevron-right
        icon_height: 60px
        tap_action:
          action: call-service
          service: button.press
          target:
            entity_id: button.autopilot_remote_starboard_1
        hold_action:
          action: none
      - type: button
        entity: button.autopilot_remote_starboard_10
        name: +10°
        icon: mdi:rotate-right
        icon_height: 60px
        tap_action:
          action: call-service
          service: button.press
          target:
            entity_id: button.autopilot_remote_starboard_10
        hold_action:
          action: none
  - type: entities
    entities:
      - entity: number.autopilot_remote_target_heading
        name: Dial a course (max 30° per entry)
```

A tap on a greyed-out nudge card does nothing and shows no error (see
[Entities](#entities)), and neither does the switch while it is unavailable. The
STANDBY card is never greyed out: one tap sends Standby (attend the helm), and an
error after it means the pilot did not confirm. It exists on the Signal K backend
only; on a DataHub remote delete that card. More automations (pilot-disengaged
phone alert, remote-blind alert, voice steering scripts) in
`examples/automations.yaml`.

## Dockside first-run checklist

The Signal K backend has not been run against a real pilot yet, so the first use is
a commissioning trial. Keep a hand near the p70, and stop at the first step that
does not behave as described: press STANDBY on the p70 and steer by hand.

**At the dock** (in Auto the pilot moves the rudder, and a moored boat cannot
answer it: keep clear of the wheel and keep each spell in Auto short):

1. Pilot in Standby. HA shows Link on, Pilot state *Standby*, the Steering switch
   off, the nudge buttons greyed out, Locked heading unknown, and a Boat heading
   that matches the p70's (when the p70 is set to show magnetic). Watch for a
   minute: Pilot state must stay *Standby*, without a flicker to unavailable.
2. Press **Auto on the p70**. Within a second or two: Pilot state *Auto*, switch
   on, Locked heading equal to the p70's. Watch for a minute: the switch must stay
   on, without a flicker to unavailable. (A flicker would mean the pilot repeats
   its state less often than every 10 s: do not use the remote, report it.)
3. Press **Standby on the p70**: switch off, Locked heading unknown.
4. Turn the **Steering switch on in HA**: the p70 shows Auto with no confirmation
   prompt, and HA reports no error. Turn it off: the p70 shows Standby and HA
   reports no error within a second or two. (If HA says *"Standby was sent but is
   NOT confirmed"* while the p70 shows Standby, the pilot's report is not reaching
   the remote in time: stop and report it.)
5. In Auto, press **+1** in HA: the p70's locked heading rises by exactly 1, with
   no prompt, and HA's Locked heading follows. Then −1. Only then **+10** and −10.
   Then call `adjust_heading` with `degrees: 3`: exactly +3 (three keys 0.3 s
   apart, all honoured), and with `degrees: 12`: exactly +12 (one +10 and two +1).
   Last, go to Standby, engage from HA and press **+1** within a second: it must
   be accepted, possibly a second late. (An error ending *"(refused twice; pilot
   state reads 'auto')"* means the plugin's idea of the pilot lags: report it.)
6. Back in Standby, switch the pilot's power off: within about 10 s the Steering
   switch, Pilot state and Locked heading go *unavailable* while Link stays on.
   The Standby button stays available: press it. With the pilot off, HA must
   answer *"Standby was sent but is NOT confirmed: Signal K has no live data from
   the pilot, check the p70"* after a few seconds (an OK here would mean the
   remote takes Signal K's stored value for the pilot's answer: report it).
   Power the pilot back on: the entities return by themselves, and the Standby
   button now reports no error.
   Optional, still in Standby: take the Cerbo off the network (pull its cable or
   switch its Wi-Fi off) and, within a few seconds, turn the Steering switch on
   in HA. After about 10 s HA must report an error (*"no connection within 10 s
   … nothing was sent"* or *"… the request was withdrawn …"*; if you were slower
   than 10 s the switch is already unavailable, which is as good). Reconnect the
   Cerbo and watch the p70 for a minute: it must stay in Standby.

**Under way, with sea room, in daylight:**

7. Engage from HA and repeat step 5: the boat turns the right way (port buttons
   turn the bow to port) by the right amount, and the switch stays on throughout.
8. Call `set_heading` for a course 10-20° off the present one: the call returns OK
   within a few seconds, with no prompt on the p70 and HA's Locked heading already
   showing the new course, and the boat settles on it. Note which way
   round the pilot turns (expected: the short way). Then a small change on the
   dial; then try one of more than 30° on the dial: it must be refused.
9. When heading roughly north anyway, call `set_heading` with `heading: 0`: the
   Locked heading must read 0. (The integration sends 000.1°, because Signal K
   drops a locked heading of exactly 000 and it would never read back.)
10. Select **Wind vane** and **Track** on the p70 in turn: Pilot state follows and
    the switch stays on. Note what Locked heading shows in each: the pilot may
    report no compass lock in these modes, and the sensor then reads unknown.
    Calling `datahub_autopilot.engage` must be refused (*"already steering in wind;
    mode not changed"*). In Auto, `advance_waypoint` must be refused (*"Pilot is in
    'auto' — advancing a waypoint needs Track mode"*). In Track, when the pilot
    announces a waypoint arrival, call it once and note whether the pilot turns
    onto the next leg and whether the p70 still asks. Then disengage from Track
    and check that Standby is confirmed.
11. **Tack last**, in Wind vane mode, crew ready, knowing the pilot's AutoTack
    angle: call `tack` with the side the wind is on. HA returns OK at once, which
    only means the keys were sent. Note whether the p70 asks for confirmation,
    which way the boat turns and how far. If nothing happens, do not call it
    again: tack from the p70.
12. Disengage from HA with a hand on the wheel: the helm is free at once and HA
    reports no error.

## Troubleshooting (Signal K backend)

Setup:

| Symptom | Cause / fix |
|---|---|
| *"Could not reach the server…"* | Wrong host/port, or HA can't reach the Cerbo. `venus.local` does not resolve from every HA install: try the Cerbo's IP. From the HA host: `curl http://venus.local:3000/signalk`. |
| *"This Signal K server has security enabled…"* | Security is on and no username was given. Enter a user with Read/Write permission (Signal K admin UI → Security → Users). |
| *"Signal K rejected the username/password."* | Wrong user name or password. (With security off any username is accepted and kept for the day security is switched on.) |
| *"This Signal K user is read-only…"* | Give the user Read/Write, or use another user. |
| *"The signalk-autopilot plugin is not installed or not enabled…"* | Install and enable it, restart Signal K (Prerequisites, step 2). |
| *"Another autopilot remote already uses this name…"* | See [Upgrading from v1](#upgrading-from-v1). |

In use:

| Symptom | Cause / fix |
|---|---|
| Everything unavailable, Link **off** | HA has no connection to Signal K; it retries by itself (after 5 s, then more slowly, up to 60 s). The HA log says why, once per outage. If it says *"Signal K requires a login"* or *"Signal K rejected the username/password"*, security was switched on or the credentials changed: use **Reconfigure**. |
| Switch, Pilot state and Locked heading unavailable, Link **on** | Signal K is up but has heard nothing from the pilot for 10 s: pilot or instruments off, or Signal K's connection to the Raymarine bus is down. The pilot may still be steering, or may have lost power: go to the helm. The Standby button and `disengage` still send Standby. |
| Buttons greyed out | The pilot isn't in Auto/Wind, or its data is stale. Engage first (switch, or Auto on the p70). |
| Rudder angle stays unknown | Signal K has no `steering.rudderAngle`: the pilot only sends it when a rudder reference transducer is fitted (the author's boat sends none). |
| *"pilot state unknown (no live data from the pilot)"* | The command was refused because the remote cannot see the pilot (row two). `disengage` and the Standby button are still sent. |
| *"Standby was sent but is NOT confirmed: … check the p70"* | Standby went out, the plugin took it, and the pilot did not report Standby afterwards: it is silent (*"Signal K has no live data from the pilot"*, *"the pilot has not reported since the command"*) or still reports another mode (*"the pilot still reports 'auto'"*). Look at the p70 and steer by hand if in doubt; then see row two. If the part in between is *"Signal K gave no answer within 10 s (timed out); …"*, Signal K itself did not answer and nobody knows whether the plugin took the command: see the two timeout rows below. |
| *"Signal K has no handler for this command: is the signalk-autopilot plugin installed and enabled?"* | Signal K answered `PUT not supported for steering.autopilot…`: the plugin is missing, disabled, or Signal K was not restarted after installing it. Pilot state still displays without the plugin. |
| *"Autopilot command failed: Did not receive change confirmation standby != auto"* on engage/disengage | The plugin sent the mode command, and for 7 s the pilot did not report the new mode: the command is not reaching the pilot, or the pilot did not accept it. Check the plugin's *Raymarine NMEA2000 ID* against the pilot's address (Prerequisites, step 1), and what the p70 shows. |
| *"…the pilot did not confirm the new course (locked heading reads …)"* | Same cause, for `set_heading` and the dial. (The plugin's own "Did not receive change confirmation" verdict on a course change is ignored: it compares rounded numbers for exact equality and fails even when the pilot obeyed.) |
| Nudges or tack report OK but the pilot doesn't react | OK only means the key was sent. Same checks as the two rows above. |
| *"Autopilot command failed: Autopilot not in auto or wind mode (refused twice; pilot state reads 'auto')"* (nudge); the same with *"…not in wind or auto mode…"* (tack), *"…not in auto mode…"* (`set_heading`, dial), *"…not in track mode…"* (`advance_waypoint`) | The plugin refused the command, twice and 1 s apart, although the pilot itself reports a mode that allows it: the plugin's view of the pilot lags by more than the second it can take after a mode change. Nothing was sent to the pilot. Look at `steering.autopilot.state` in Signal K's Data Browser, then try again. Without the part in brackets the command was not offered again: the pilot had left the mode by then, or the one retry of a nudge run was already used. |
| *"Pilot is in 'auto' — advancing a waypoint needs Track mode"* | `advance_waypoint` is sent only while the pilot is live in Track. |
| *"a Standby command is in progress; nothing was sent"* | The command came while a `disengage` (or the switch going off, or the Standby button) had not returned yet. Nothing but another Standby is sent in that time. Wait for the Standby to finish, look at the pilot state, then decide again. |
| *"applied 3 of 12 keypresses (-30 of -120 deg): …"* | A nudge run stopped part-way, for the reason after the colon. Read the locked heading before sending anything else. |
| *"Not connected to Signal K at … — nothing was sent"* | The link dropped just as a nudge, tack or waypoint advance was about to go out: they need the live link (row one). |
| *"another course command is in progress; nothing was sent"* | A nudge, tack or course change found another one still running after 2 s (usually a `set_heading` waiting for the pilot to confirm) and was dropped. Nothing was sent: read the locked heading, then send it again if you still want it. |
| *"stopped by a disengage command; nothing was sent"* | The command was waiting for its turn when `disengage` (or the switch, or the Standby button) was used. It was dropped, also if the Standby itself failed. |
| *"Signal K did not acknowledge the keypress within 5 s (timed out); it may or may not have been sent"* | Signal K did not answer a keypress: usually a stalled Wi-Fi link. The integration resets the connection at once, so nothing still queued on the Home Assistant side is delivered when the link recovers. A key that Signal K had already received can still be carried out. Link goes off and comes back by itself. Read the locked heading before pressing again. A key that is still unacknowledged half a second after a `disengage` is ended the same way, without waiting out the 5 s; its call then fails with *"the Signal K stream closed before the keypress was acknowledged; it may or may not have been sent"*. |
| *"Signal K request failed: no answer within 10 s (timed out); the request was withdrawn: nothing still queued on the Home Assistant side will be delivered, but what had already left it may still be carried out, even late"* | Signal K did not answer an engage or a course change in time: usually a stalled Wi-Fi link. The integration reset that connection before closing it, so what was still queued on the Home Assistant side is not delivered when the link recovers. A request that had already left Home Assistant (held by a network hop on the way, or by a Signal K server that hangs) cannot be recalled: it is carried out when that recovers, which was measured at 20 s after the error. So watch the pilot state, and do not take the failure to mean that nothing will happen. For Standby the same reads *"Standby was sent but is NOT confirmed: Signal K gave no answer within 10 s (timed out); the request was withdrawn: nothing still queued on the Home Assistant side will be delivered, but what had already left it may still be carried out, even late, check the p70"*. If it ends *"…the command may or may not have reached the pilot"* instead, the connection could not be reset (the HA log says *"Late delivery protection is unavailable with this aiohttp version"*) and the request can also arrive late from Home Assistant's own side. |
| *"Signal K request failed: no connection within 10 s (timed out); nothing was sent"* | The same stalled link, with no connection to Signal K open for the command: none came about in time, so nothing was written and nothing can arrive later. For Standby it reads *"Standby could NOT be sent: Signal K gave no connection within 10 s (timed out), check the p70"*: the pilot has not been told anything, go to the helm. |
| *"stopped by a disengage command: the request was withdrawn: nothing still queued on the Home Assistant side will be delivered, but what had already left it may still be carried out, even late"* | An engage or a course change was still on its way to Signal K when `disengage` (or the switch, or the Standby button) was used. It was withdrawn in the same way before the Standby went out. If it reads *"stopped by a disengage command: the request could not be withdrawn from its connection and may still reach the pilot"*, the connection could not be reset (see the log line above): look at the pilot state after the Standby. |
| *"Nothing was sent: Signal K reports that this connection has no write permission…"* | The Signal K user is read-only, or the server lets you read without a login but not command. **Reconfigure** with a Read/Write user, or give the user Read/Write in Signal K: the integration asks again at the next command, without a reconnect (a nudge can still be refused for up to a minute after the change). |
| *"Signal K refused the command: this connection has no write permission…"* | The same, found out by Signal K itself after the command was sent to it. |
| *"Refusing a 143° change from the Target heading dial (limit 30° per entry)…"* | The dial's limit. For a big course change call `set_heading`. |
| Everything dead after a Venus firmware update | Root password resets (SSH keys survive). Signal K config and plugins live on `/data` and survive. Check that the EV-1 is still listed under Signal K's sources (Prerequisites, step 1). |
| Locked heading differs from the p70 by a constant amount | This integration shows **magnetic**. The p70 shows magnetic or true depending on its own setting; the difference is your local variation. |

Settings → Devices & Services → the remote → ⋮ → **Download diagnostics** shows what
the integration currently sees (link, pilot state, the age of each value, whether
it is logged in and may write, and `late_delivery_protection`: whether a command
that gets no answer can be withdrawn). Credentials are redacted and no position
is included.

## Legacy: the DataHub Track-mode backend

The original backend streams an OpenCPN-style synthetic route (XTE/RMB/APB/BOD at
1 Hz, ramped ≤3°/s) to a PredictWind DataHub (UDP 11101), which converts it to N2K
navigation PGNs for a pilot in **Track** mode. It requires the DataHub Autopilot
feature (Services → NMEA → Advanced), manual Track engagement on the p70, and a
continuous stream (max-runtime and stale-GPS watchdogs auto-disengage loudly).

On this backend the Steering switch only starts and stops the stream, headings are
degrees true, the Target heading dial has the same 30° limit, and `tack` and
`advance_waypoint` are refused.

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
# Pure unit tests (NMEA generator, Signal K conversion helpers): pytest only
python3 -m pytest tests/ -q --ignore=tests/ha

# The integration inside a real Home Assistant core, against fake Signal K and
# DataHub servers on 127.0.0.1 (about 9 minutes). requirements-test.txt is
# Home Assistant 2026.12 on Python 3.14, through Home Assistant's own test
# plugin, pytest-homeassistant. CI also runs 2026.10, 2025.4 (Python 3.13) and
# 2024.6, the minimum (Python 3.12), through the older
# pytest-homeassistant-custom-component, and whatever Home Assistant is
# newest, unpinned (only the weekly run fails on that one).
pip install -r requirements-test.txt
python3 -m pytest tests/ha -q
```

The pure suite includes a golden differential test locking the legacy NMEA generator
to the original field-tested implementation. Neither suite talks to a boat.

## License

MIT — see [LICENSE](LICENSE). No warranty: you are sending steering commands to a
boat. Read the safety section again.
