# Marine Autopilot Remote for Home Assistant

Steer a **Raymarine Evolution autopilot** from your phone: ±1° and ±10° course
buttons, Auto and Standby, and the pilot's locked heading, on a Home Assistant
dashboard. Commands go through a Signal K server, for most people a Victron
Cerbo GX.

[![Validate][badge-validate]][validate]
[![Field status: dockside steps only][badge-status]](#field-status)
[![Release][badge-release]][releases]
[![HACS: custom repository][badge-hacs]][hacs]
[![Home Assistant 2024.6 or newer][badge-ha]][home-assistant]
[![License: MIT][badge-license]][license]

> [!WARNING]
> **This integration commands a machine that physically moves your rudder.**
> Someone must be able to reach STANDBY on the p70 at all times, and a dead
> remote cannot stop the pilot. On a real pilot the Signal K backend has run the
> dockside steps of its checklist, on one boat. It has not yet been tried under
> way. Read [Field status](#field-status) and [Safety](#safety) before you
> install it.

**On this page:** [Will it work on my boat?](#will-it-work-on-my-boat) ·
[Field status](#field-status) · [Safety](#safety) ·
[Quick start](#quick-start) ·
[Commissioning checklist](#commissioning-checklist) ·
[If something looks wrong](#if-something-looks-wrong) ·
[Documentation](#documentation)

<p align="center">
  <img src="https://raw.githubusercontent.com/hoittr/ha-datahub-autopilot/master/docs/images/dashboard-auto-light.png" width="260" align="top" alt="The example dashboard at phone width with the pilot in Auto: the Steering switch on, Pilot state Auto, Link connected, the STANDBY card, locked heading 235°, the four nudge buttons, the course dial and a one-hour history graph">
  <img src="https://raw.githubusercontent.com/hoittr/ha-datahub-autopilot/master/docs/images/dashboard-standby-light.png" width="260" align="top" alt="The same dashboard with the pilot in Standby: the Steering switch off, Pilot state Standby, a Pilot in Standby notice, locked heading unknown, and the four nudge buttons and the course dial greyed out">
</p>

*The example dashboard, core cards only, as Home Assistant shows it at phone
width: first with the pilot in Auto, then in Standby. Both pictures were made
with a simulated pilot, not on a boat.*

## What you get

- **Four course buttons.** Port 10, Port 1, Starboard 1 and Starboard 10. One
  tap is one Raymarine keypress.
- **Auto and Standby from the phone.** A Steering switch, and a Standby button
  that stays available when the remote cannot see the pilot.
- **The pilot's own state on the dashboard.** Standby, Auto, Wind vane or
  Track, the locked heading, boat heading, SOG, and rudder angle when a rudder
  reference is fitted. The pilot is the source of truth: press +10 on the p70
  itself and HA's readout updates too. Wind vane and Track have not yet been
  seen on a real pilot. The rudder angle reaches Signal K from the real pilot;
  its sensor in Home Assistant was not checked.
- **Old data is never shown as current.** When the pilot's data is more than
  10 s old, the Steering switch, Pilot state and Locked heading go unavailable.
- **A Target heading dial, six services and two events.** For automations,
  phone alerts and voice: `adjust_heading`, `set_heading`, `engage`,
  `disengage`, `tack` and `advance_waypoint`. The dial, `set_heading`, `tack`
  and `advance_waypoint` have not yet been tried on a real pilot.
- **Local.** The integration talks to the server you set it up with, on the
  boat network, and to nothing else.

The dockside steps that were run on a real pilot, on one boat, cover part of
this list: Auto and Standby (shown and commanded), the locked heading and the
boat heading, the four nudges, `adjust_heading`, the Standby button, and the
Steering switch, Pilot state and Locked heading going unavailable when the
pilot is powered off. They cover nothing else in it, and nothing has been tried
under way: see [Field status](#field-status).

A second, legacy backend drives a PredictWind DataHub with the pilot in Track
mode. Treat it as experimental and read
[Legacy: the DataHub Track-mode backend](#legacy-the-datahub-track-mode-backend)
and its Known issues first. Unless it says otherwise, this page is about the
Signal K backend.

## Will it work on my boat?

| You need | The one stack it has run on (at the dock) |
|---|---|
| A **Raymarine Evolution autopilot** (EV-100/EV-200) with a p70 or p70s control head | EV-1 course computer, ACU-400 and p70s control head, on NMEA 2000 |
| A **Signal K server** connected to the NMEA 2000 backbone the pilot is on. For most people: a Victron Cerbo GX running Venus OS Large, cabled to the backbone through a VE.Can port | Victron Cerbo GX MK2, Venus OS Large, Signal K server 2.37.0 |
| The **[signalk-autopilot][plugin] plugin** on that server | `@signalk/signalk-autopilot` 2.6.0, type Raymarine NMEA2000 |
| **Home Assistant 2024.6 or newer** that can reach the Signal K server on the boat network | Home Assistant 2026.12.2, this integration v2.1.0 |

The settings on that boat: pilot address 204, *Act as the Raymarine p70 control
head* unticked, *Enable Autopilot V2 API* on, Signal K security off.

```
  Phone or tablet        the Home Assistant app or a browser
    |  Wi-Fi
    v
  Home Assistant         this integration
    |  boat network
    v
  Signal K server        the signalk-autopilot plugin
    |  NMEA 2000: Raymarine keypad and mode messages
    v
  Raymarine EV-1         its p70 control head is on the same bus
```

Commands go down this chain and the pilot's own state comes back up it. The
pilot does the steering: Home Assistant has the plugin send it Raymarine's own
keypad and mode messages, and shows what the pilot itself reports.

- **Not needed:** a route, navigation data or a GPS fix. The pilot runs in its
  normal Auto mode. A rudder reference is needed only for the Rudder angle
  sensor.
- **Not tried:** any other autopilot, control head or Signal K hardware. The
  integration is written for Raymarine Evolution pilots, and on a real pilot
  the Signal K backend has so far run on the one stack in the right-hand
  column.
- **Still needed:** the p70, within someone's reach. This remote is a
  convenience layer, not a substitute for a watch.

## Field status

**The Signal K backend, on a real pilot: the dockside steps of the checklist
have been run, on one boat. Not yet tried under way.**

On 2026-12-18 the six "At the dock" steps, 1 to 6, of the
[commissioning checklist](#commissioning-checklist) were run on the author's
boat, with v2.1.0 of this integration and the stack in the table above. Every
step behaved as the checklist describes. Seen on that pilot, at the dock:

- **The mirror.** Auto and Standby pressed on the p70 show in Home Assistant
  within a second or two. The Locked heading equals the p70's. Over a minute in
  each mode nothing flickers to unavailable: the pilot repeats its state more
  often than every 10 s.
- **Auto and Standby from Home Assistant.** Both work with no confirmation
  prompt on the p70, and the pilot confirms Standby within a second or two.
- **Nudges.** +1, −1, +10 and −10 from Home Assistant change the p70's locked
  heading by exactly that amount, with no prompt. `adjust_heading` with 3 gives
  exactly +3 and with 12 exactly +12: every key of a run sent 0.3 s apart is
  honoured. A nudge within a second of engaging is accepted.
- **The pilot powered off.** The Steering switch, Pilot state and Locked
  heading go unavailable within about 10 s while Link stays on. The Standby
  button stays available and answers *"Standby was sent but is NOT confirmed:
  Signal K has no live data from the pilot, check the p70"*. When the pilot is
  powered up again the entities return by themselves.

**Not yet tried on a real pilot:** checklist steps 7 to 12, which is everything
under way.

- How the boat answers nudges at sea.
- `set_heading` and the Target heading dial, including which way round the
  pilot turns and a heading of 0.
- Wind vane and Track modes: the mirroring, the engage refusal,
  `advance_waypoint`.
- `tack`.
- Disengaging under way.

What this documentation says about those is an expectation from the plugin's
source and Raymarine's p70 manual, not an observation.

The dockside steps were run on v2.1.0. v2.1.1 changes how the entities publish
their state, not what is sent to the pilot: each entity now publishes one
consistent reading per update. Before, in a window of a few microseconds at
the moment the pilot's data went stale, the Steering switch could read off (or
unknown) for up to a second instead of unavailable. The details are in the
[Changelog][changelog].

The automated tests run the integration inside Home Assistant 2024.6, 2025.4,
2026.10 and 2026.12 against simulated Signal K and DataHub servers. Earlier,
the Signal K backend was tested end to end against a real Signal K server
(2.37.0) running the real signalk-autopilot plugin (2.6.0), with a *simulated*
EV-1 on the bus. None of that talks to a boat.

<a name="safety"></a>

## ⚠️ Safety: read this before you install

This integration commands a machine that physically moves your rudder.

### Who is steering

- **Someone must be able to reach STANDBY on the p70 at all times.** This remote
  is a convenience layer, not a substitute for a watch.
- **The pilot — not Home Assistant — does the steering.** If HA, WiFi, or
  Signal K die, the pilot simply keeps steering its locked heading and you walk
  back to the p70. With the Signal K backend nothing is sent to the pilot when
  HA stops, restarts or reloads the integration. It follows that **a dead remote
  cannot stop the pilot either.**

### What the controls do

- **With the Signal K backend, turning the Steering switch OFF puts the pilot in
  STANDBY** — the boat is instantly hand-steering. That is exactly what the
  Standby button on the p70 does; treat the switch with the same respect.
  Turning it ON from Standby puts the pilot in **Auto**: it takes the helm on
  the heading the boat has at that moment.
- **Nudges are bounded; `set_heading` is not.** A nudge button is one ±1° or
  ±10° keypress. The *Target heading* dial accepts at most **30° per entry** (a
  number box sends whatever is in it when it loses focus: "23" on the way to
  "235"). The `set_heading` service has **no limit**: any course, however large
  the turn, at once. `adjust_heading` takes up to ±180° and sends it as a run of
  keypresses. In Wind mode the same keys change the wind angle (per the plugin's
  README).
- **`tack` turns the bow to the side you give, and nothing checks the wind.**
  `direction` is **the way the bow turns**: `port` sends the -1 and -10 keys
  together (Raymarine's "tack to port"), `starboard` the +1 and +10 keys. It is
  a tack only if that is the side the wind is on; give the other side and you
  are asking the pilot to turn away from the wind: a bear-away, possibly a gybe.
  Nothing here checks the wind, and how far the pilot turns (its AutoTack angle,
  and what it does in Auto rather than Wind vane mode) has not been verified.
- **Keep the Steering switch away from voice assistants and bulk actions.** Home
  Assistant exposes switches to Assist by default, and "turn off all switches",
  an area-wide or `entity_id: all` action, or a scene reaches this one like any
  other: off is Standby under way, on is Auto while somebody is steering by
  hand. Un-expose it (Settings → Voice assistants → Expose) and keep it, and the
  Target heading number, out of groups, scenes and "all" actions. The same goes
  for the **Standby button**: a press is Standby under way, and a `button.press`
  aimed at an area or at `all` presses it together with the nudges.

### What the remote tells you, and what it cannot

- **"OK" after a nudge or a tack means the key was sent, not that the pilot
  turned.** The pilot does not acknowledge a keypress: watch the locked heading.
  Engage, disengage and `set_heading` are different: they return OK when the
  pilot's own broadcast shows the new mode or course.
- **A disengage is OK only when the pilot itself has reported Standby after the
  command.** Standby is always sent, also when the remote cannot see the pilot.
  If the pilot then does not answer (switched off, or Signal K has lost the
  Raymarine bus), the call fails with *"Standby was sent but is NOT confirmed: …
  check the p70"*: the command went out and nobody knows whether the pilot acted
  on it. The plugin's own "done" is not taken for an answer, because it reads
  Signal K's last stored value, however old.
- **While a Standby is in progress the remote sends nothing else.** An engage or
  course change still on its way to Signal K is withdrawn first (its connection
  is reset), and so is a nudge or tack key that Signal K has not acknowledged
  half a second later: what was still queued on the Home Assistant side is then
  never delivered. What had already left it cannot be recalled and can still be
  carried out, also after the Standby.
- **Old data is never shown as current.** When the pilot's data is more than
  10 s old, the Steering switch, Pilot state and Locked heading go *unavailable*
  instead of keeping their last value: "off" always means "the pilot says
  Standby". Unavailable means the remote cannot see the pilot, and nothing else:
  the pilot may be steering as before, or it may have lost power, in which case
  nobody is steering. Go to the helm.
- **When the switch is unavailable, use the Standby button.** Home Assistant
  drops an action on an unavailable entity without an error, so the greyed-out
  switch cannot be turned off. The **Standby button** (Signal K backend) is
  available whenever the integration is loaded and always sends the command, as
  does the `disengage` service.

### Before you rely on it

- **On a real pilot the Signal K backend has run at the dock only, on one
  boat.** [Field status](#field-status) lists what was seen there. Everything
  this documentation says about what has not been tried (how the boat answers
  a nudge under way, `set_heading` and the dial, Wind vane and Track, how it
  tacks, disengaging under way) is an expectation from the plugin's source and
  Raymarine's p70 manual, not an observation. And that boat is not yours: prove
  it on your boat with the [commissioning checklist](#commissioning-checklist)
  before you rely on it.
- **First trials:** dockside first, then open water, daylight, sea room; a ±1°
  nudge before a ±10°. Use the [checklist](#commissioning-checklist).

## Quick start

Seven steps: two on the Signal K server, four in Home Assistant, and the last
one at the dock and then under way. Before you start you need the pilot and its
p70 working on their own, a Signal K server on the boat (on a Cerbo GX: Venus OS
Large with Signal K enabled) and a Home Assistant, 2024.6 or newer, that can
reach it. Steps 1, 2 and 4 have a longer version, with the reasons, in
[Setup in detail][setup].

**Coming from v1, which only knew the DataHub?** Read
[Upgrading from v1](#upgrading-from-v1) before you add Signal K. On Signal K,
`disengage` means **STANDBY**, and a v1 example automation calls it when SOG
stays under 0.5 kn for 3 minutes.

### 1. Check that Signal K sees the pilot

The Signal K server must be connected to the NMEA2000 backbone the EV-1 is on.
Open `http://venus.local:3000/signalk/v1/api/sources` (the Cerbo's IP works in
place of `venus.local`) and find the entry whose `n2k.modelVersion` is
`Raymarine EV-1 Course Computer`; its `n2k.src` is the pilot's address
(normally 204): note it for step 2. With the pilot switched on,
`steering.autopilot.state` in the Data Browser updates about once a second.
Signal K shows that path on its own, without the plugin, so seeing it does not
prove the plugin is installed.

- **It is there:** go on, and do not change a connection that passes.
- **It is not:** follow [Setup in detail][setup]. It covers the cable from a
  Cerbo GX to the backbone (**remove the fuse** in the cable's power lead: your
  backbone is already powered), the port profile, Venus OS Large and the NMEA
  2000 connection in Signal K.

The Data Browser, and the Appstore and plugin settings of step 2, are on the
Signal K admin page: `http://venus.local:3000/admin/`.

### 2. Install the signalk-autopilot plugin

In the Signal K Appstore, search for "autopilot" (the package is
`@signalk/signalk-autopilot`, listed as "Signal K autopilot") and install it.
Restart Signal K, then under Server → Plugin Config → "Autopilot Control":

- Enable it, *Autopilot Type*: **Raymarine NMEA2000**.
- *Raymarine NMEA2000 ID*: the pilot's address from step 1, **204** unless yours
  differs. With Signal K server 2.37.0 and plugin 2.6.0 the form says **"No
  EV-1 Found"**: expected, not an error. The plugin always sends to the
  configured ID and never updates it by itself.
- Leave *Act as the Raymarine p70 control head (WARNING: unknown consequences)*
  **unticked**.
- *Enable Autopilot V2 API* may stay on. Either setting works here.
- Save the form.

The plugin's commands go out on **every** NMEA 2000 connection of the server,
so on a Cerbo they are also transmitted on the Victron VE.Can bus. They are
addressed to the pilot's ID and harmless there as long as no device on that
bus holds the same address.

If Signal K security is enabled, you need a **user with Read/Write (or Admin)
permission**. A read-only user can watch but not command, and the setup refuses
it. With security disabled, leave the username empty.

### 3. Install the integration

Needs Home Assistant 2024.6 or newer. In [HACS][hacs]: ⋮ →
Custom repositories → `https://github.com/hoittr/ha-datahub-autopilot`
(Integration) → Download → restart HA.

This button opens the repository in HACS on your own Home Assistant:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=hoittr&repository=ha-datahub-autopilot&category=integration)

On the author's Home Assistant 2026.12 a store panel called Marketplace stands
in place of HACS: it lists this repository with its GitHub description and
releases, and asks you to accept a risk warning once before it installs or
updates anything.

Without HACS: copy `custom_components/datahub_autopilot/` into
`config/custom_components/` and restart, or unzip
`datahub_autopilot-<version>.zip` from the [releases page][releases] into
`config/custom_components/` and restart.

### 4. Add the remote

Settings → Devices & Services → Add Integration → **Marine Autopilot Remote**,
or this button:

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=datahub_autopilot)

1. *Backend*: **Signal K (Cerbo GX / recommended)**.
2. *Signal K host* and *Port*: the form offers `venus.local` and `3000`.
   `venus.local` does not resolve from every HA install: if the setup cannot
   reach the server, try the Cerbo's IP.
3. *Username* and *Password*: only if Signal K security is enabled. With
   security disabled, leave the username empty.
4. *Use SSL/TLS* and *Verify the SSL certificate*: leave them as they are
   unless your server uses SSL ([Setup in detail][setup]).
5. *Name*: keep **Autopilot remote**. The entity ids are built from the name,
   and the example dashboard and automations use the ids this name gives.

Before it finishes, the flow checks that the server is a Signal K server, that
a secured server was given a login, that the login works, that the user is not
read-only, and that the signalk-autopilot plugin is installed and enabled (when
the server can tell; an older server that cannot is let through). These checks
only read: nothing is sent to the pilot during setup. If the setup stops with
an error, look the message up in [Troubleshooting][troubleshooting].

### 5. Un-expose the Steering switch

Do this as soon as the entities exist. Home Assistant exposes switches to Assist
by default, and "turn off all switches" reaches this one like any other: off is
Standby under way, on is Auto while somebody is steering by hand. Un-expose
`switch.autopilot_remote_steering` (Settings → Voice assistants → Expose), and
keep the switch, the Standby button and the Target heading number out of
groups, scenes and "all" actions. [Safety](#safety) has the full rule.

### 6. Add the dashboard

Open [`examples/dashboard-remote.yaml`][dashboard-yaml]
([as plain text][dashboard-yaml-raw]), copy all of it and paste it into a
manual card: Dashboard → Edit → Add card → Manual. It uses core cards only, and
its entity ids assume the name "Autopilot remote".

- One tap on a nudge card is one real course change, with no confirmation.
- A tap on a greyed-out nudge card does nothing and shows no error, and neither
  does the switch while it is unavailable.
- The STANDBY card is never greyed out: one tap sends Standby (attend the helm),
  and an error after it means the pilot did not confirm.

The dashboard's labels are not always the names this page uses. Its top row,
*Pilot (Auto / Standby)*, is the Steering switch. *LOCKED* and *Boat* are the
Locked heading and the Boat heading, *Dial a course* is the Target heading
number, and *Link* (the entity Home Assistant names Data link) reads
*Connected* when it is on.

With the pilot in Standby the dashboard should show Link on, Pilot state
*Standby*, the Steering switch off and the nudge buttons greyed out: that is
where step 1 of the checklist starts. [Dashboard and automations][dashboard]
goes through the cards one by one.

### 7. Run the checklist

The remote is installed, not commissioned. Before you use it for anything else,
run the [commissioning checklist](#commissioning-checklist), the next section:
steps 1 to 6 at the dock, with a hand near the p70, then steps 7 to 12 under
way, with sea room, in daylight. You may have no internet connection out there:
save or print the checklist before you leave.

<a name="dockside-first-run-checklist"></a>

## Commissioning checklist

The dockside steps below were run on the author's boat on 2026-12-18, with
v2.1.0, and behaved as written ([Field status](#field-status)). Your pilot, bus
and network are not that boat's, so on your boat the first use is still a
commissioning trial.

> [!CAUTION]
> Keep a hand near the p70, and stop at the first step that does not behave as
> described: press STANDBY on the p70 and steer by hand.

Some steps call a service such as `adjust_heading`. Do that in Home Assistant
under Developer tools → Actions (called Services before Home Assistant 2024.8):
choose the action, for example `datahub_autopilot.adjust_heading`, fill in its
field and press Perform action.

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

Steps 7 to 12 have not been run on a real pilot yet: what they describe is what
is expected, not what has been seen.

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

If a step does not behave as described, [open an issue][issues]: give the
versions of the pilot, Signal K server, plugin and Home Assistant, the step
number and what the p70 showed, and attach the diagnostics download (see
[If something looks wrong](#if-something-looks-wrong)). A report from a boat on
which the steps passed is as welcome.

## If something looks wrong

When in doubt, go to the helm: press STANDBY on the p70 and steer by hand.

| What you see | What it means, and what to do |
|---|---|
| Everything except the Standby button unavailable, Link **off** | HA has no connection to Signal K; it retries by itself. If the pilot was steering it simply keeps steering its locked heading: walk back to the p70. The Standby button and `disengage` still try to send Standby, but without a connection it may not go out: an error after it means the pilot did not confirm Standby. |
| Switch, Pilot state and Locked heading unavailable, Link **on** | Signal K is up but has heard nothing from the pilot for 10 s. The pilot may still be steering, or may have lost power: go to the helm. The Standby button and `disengage` still send Standby. |
| *"Standby was sent but is NOT confirmed: … check the p70"* | Standby went out and the pilot did not report Standby afterwards, or Signal K itself did not answer and nobody knows whether the plugin took the command. Look at the p70 and steer by hand if in doubt. |
| *"Standby could NOT be sent: Signal K gave no connection within 10 s (timed out), check the p70"* | The pilot has not been told anything: go to the helm. |
| An error that says *"what had already left it may still be carried out, even late"* | Signal K did not answer an engage or a course change in time (usually a stalled Wi-Fi link), and the request was withdrawn. A request that had already left Home Assistant (held by a network hop on the way, or by a Signal K server that hangs) cannot be recalled: it is carried out when that recovers, which was measured at 20 s after the error. So watch the pilot state, and do not take the failure to mean that nothing will happen. An engage or a course change that was still on its way to Signal K when `disengage` (or the switch, or the Standby button) was used is withdrawn in the same way: look at the pilot state after the Standby. |
| An error that ends *"…the command may or may not have reached the pilot"*, or reads *"stopped by a disengage command: the request could not be withdrawn from its connection and may still reach the pilot"* | The connection could not be reset (the HA log says *"Late delivery protection is unavailable with this aiohttp version"*), and the request can also arrive late from Home Assistant's own side. Watch the pilot state, and look at it again after the Standby. |
| *"Signal K did not acknowledge the keypress within 5 s (timed out); it may or may not have been sent"* | Signal K did not answer a keypress: usually a stalled Wi-Fi link. The integration resets the connection at once, so nothing still queued on the Home Assistant side is delivered when the link recovers. A key that Signal K had already received can still be carried out. Link goes off and comes back by itself. Read the locked heading before pressing again. A key that is still unacknowledged half a second after a `disengage` is ended the same way, without waiting out the 5 s; its call then fails with *"the Signal K stream closed before the keypress was acknowledged; it may or may not have been sent"*. |
| *"applied 3 of 12 keypresses (-30 of -120 deg): …"* | A nudge run stopped part-way, for the reason after the colon. Read the locked heading before sending anything else. |
| *"a Standby command is in progress; nothing was sent"* | The command came while a `disengage` (or the switch going off, or the Standby button) had not returned yet. Nothing but another Standby is sent in that time. Wait for the Standby to finish, look at the pilot state, then decide again. |
| *"another course command is in progress; nothing was sent"* | A nudge, tack or course change found another one still running after 2 s (usually a `set_heading` waiting for the pilot to confirm) and was dropped. Nothing was sent: read the locked heading, then send it again if you still want it. |
| Nudges or tack report OK but the pilot doesn't react | OK only means the key was sent. Read the locked heading before pressing again. After a tack, do not call it again: tack from the p70. |
| Buttons greyed out | The pilot isn't in Auto/Wind, or its data is stale. A tap sends nothing and shows no error. Engage first (switch, or Auto on the p70). |
| Locked heading differs from the p70 by a constant amount | This integration shows **magnetic**. The p70 shows magnetic or true depending on its own setting; the difference is your local variation. |

The messages are quoted word for word, but on the screen they do not come
first: Home Assistant can put words of its own in front, and an error from a
service starts with the remote's name and backend
(*Autopilot remote (Signal K): …*).

Settings → Devices & Services → the remote → ⋮ → **Download diagnostics** shows
what the integration currently sees (link, pilot state, the age of each value,
whether it is logged in and may write, and `late_delivery_protection`: whether a
command that gets no answer can be withdrawn). Credentials are redacted and no
position is included. Attach it when you [report a problem][issues].

[Troubleshooting][troubleshooting] has more symptoms and error messages, each
with its cause and what to do. That page is on GitHub: read it at the dock,
because under way you may have no internet connection.

## Alerts, automations and voice

[`examples/automations.yaml`][automations-yaml] has three phone alerts (pilot
disengaged, pilot engaged, and the remote going blind while the pilot is
steering) and voice scripts for the nudges, a tack and a course.
[Dashboard and automations][dashboard] describes them and says how to load
the file, and [Reference][reference] has every service and event.

- **A pilot that loses power fires no disengaged event.** It stops talking, so
  all the remote sees is the Steering switch going from `on` to `unavailable`:
  the same as a dropped link. The third example automation alerts on exactly
  that, and its message says what is known: the remote cannot see the pilot,
  which may or may not still be steering.
- **In automations, scripts and voice commands call the services, not the
  entities.** Home Assistant **silently skips** an action on an unavailable
  entity: `button.press` on a greyed-out nudge and `switch.turn_off` on an
  unavailable switch report success and send nothing. The services say why
  nothing was sent, and `datahub_autopilot.disengage` sends Standby even when
  the remote is blind.
- **Do not expose the Steering switch or the Standby button to a voice
  assistant**, and think twice before exposing a `tack` or `set_heading`
  script: a misheard voice command is a large turn.

## Documentation

| Page | What is in it |
|---|---|
| [Setup in detail][setup] | Cabling a Cerbo GX to the backbone, Venus OS Large, the plugin's settings, installing, the setup form, Reconfigure |
| [Dashboard and automations][dashboard] | The example dashboard card by card, the phone alerts and the voice scripts |
| [Reference][reference] | How it works, every entity, what "unavailable" means, the six services, the two events |
| [Troubleshooting][troubleshooting] | Symptoms and error messages, quoted word for word, each with its cause and what to do |
| [Changelog][changelog] | What changed in each version |
| [Development][development] | Running the tests, how the documentation is tested, releasing |

The examples: [`examples/dashboard-remote.yaml`][dashboard-yaml] and
[`examples/automations.yaml`][automations-yaml].

## Upgrading from v1

v1 only knew the DataHub. v2 kept the service names and entity ids, but on a
Signal K remote they now command the real pilot. Before you add Signal K:

1. **Search your automations and scripts for `datahub_autopilot.` calls.** The
   v1 examples shipped a "disengage when stationary" automation that calls
   `datahub_autopilot.disengage` when SOG stays under 0.5 kn for 3 minutes. On
   Signal K, `disengage` means **STANDBY**: stemming a tide or becalmed in Auto,
   that automation would hand you the helm unasked. Delete it. The v1 "watchdog
   disengaged" alert (`event_data: auto: true`) never fires on Signal K, and the
   v1 "engaged" message tells you to select TRACK. Start again from the current
   `examples/automations.yaml`.
2. **Delete the DataHub entry before you add Signal K** (or give the new remote
   another name). Both default to "Autopilot remote", and entity ids come from
   the name: the ids in this documentation, the dashboard and the examples
   belong to whichever entry had the name first. The setup now refuses a second
   remote with a name already in use. If you added Signal K next to the DataHub
   entry under v2.0.0, your Signal K entities carry `_2` ids
   (`switch.autopilot_remote_steering_2`, …) and the documented ids still drive
   the DataHub entry: delete both entries and add Signal K again.
3. **With more than one remote, say which one you mean.** Every service except
   `disengage` now refuses to act until you pass `config_entry_id`; `disengage`
   goes to all of them (see [Services][services]).

A DataHub entry upgraded from v1 keeps its entity ids, including
`binary_sensor.autopilot_remote_datahub_link`. There is no way back: v1.0.0
cannot load an entry that v2 has migrated (from reading the code; not tried).

What changed in 2.1.0 and 2.1.1 is in the [Changelog][changelog].

## Legacy: the DataHub Track-mode backend

The original backend streams an OpenCPN-style synthetic route (XTE/RMB/APB/BOD
at 1 Hz, ramped ≤3°/s) to a PredictWind DataHub (UDP 11101), which converts it
to N2K navigation PGNs for a pilot in **Track** mode. It requires the DataHub
Autopilot feature (Services → NMEA → Advanced), manual Track engagement on the
p70, and a continuous stream (max-runtime and stale-GPS watchdogs auto-disengage
loudly).

On this backend the Steering switch only starts and stops the stream, headings
are degrees true, the Target heading dial has the same 30° limit, and `tack` and
`advance_waypoint` are refused.

The two backends side by side:

| | Signal K *(recommended)* | DataHub Track-mode *(legacy)* |
|---|---|---|
| Path | HA → Signal K (e.g. Cerbo GX) → Raymarine key/mode commands on NMEA2000 | HA → PredictWind DataHub → synthetic route → pilot in Track |
| Pilot mode | Plain **Auto** — no route, no nav data | Track (engage manually on the p70) |
| Confirmation prompts | **None seen at the dock** for Auto, Standby and ±1/±10, on one boat (see [Field status](#field-status)); not yet tried under way | One per Track engage *minimum*; see Known issues |
| Extras | Tack, remote Auto/Standby, pilot-state sensor, no GPS fix needed | Max-runtime & stale-GPS watchdogs |

### Known issues (field-tested 2026-08, reported to PredictWind)

- **Raymarine requires a head-unit confirmation** on every Track engagement and
  every perceived waypoint change — there is no threshold and no setting to
  disable it. Prompt-free Track operation therefore depends entirely on the
  DataHub keeping its N2K waypoint identity stable.
- Measured on-water: the DataHub's conversion **dropped route data in 3–10 s
  bursts** (up to 80% absent), **latched arrival flags on** (injected `V,V` came
  back `A,A`), and **churned waypoint identity** — each independently
  re-triggers the p70's confirm prompt. The feature was designed for apps
  sending one static waypoint per leg, not a continuously moving one.

Until PredictWind addresses those, treat this backend as experimental. It
remains useful for bench testing and as a data source — and it's why the
Signal K backend exists.

## License

MIT — see [LICENSE][license]. No warranty: you are sending steering commands to
a boat. Read the safety section again.

[badge-validate]: https://github.com/hoittr/ha-datahub-autopilot/actions/workflows/validate.yaml/badge.svg
[validate]: https://github.com/hoittr/ha-datahub-autopilot/actions/workflows/validate.yaml
[badge-status]: https://img.shields.io/badge/field%20status-dockside%20only-orange.svg
[badge-release]: https://img.shields.io/github/v/release/hoittr/ha-datahub-autopilot
[releases]: https://github.com/hoittr/ha-datahub-autopilot/releases
[badge-hacs]: https://img.shields.io/badge/HACS-Custom-41BDF5.svg
[hacs]: https://hacs.xyz/
[badge-ha]: https://img.shields.io/badge/Home%20Assistant-2024.6%2B-blue.svg
[home-assistant]: https://www.home-assistant.io/
[badge-license]: https://img.shields.io/badge/License-MIT-green.svg
[license]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/LICENSE
[issues]: https://github.com/hoittr/ha-datahub-autopilot/issues
[plugin]: https://github.com/SignalK/signalk-autopilot
[setup]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/setup.md
[dashboard]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/dashboard.md
[reference]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/reference.md
[services]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/reference.md#services
[troubleshooting]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/troubleshooting.md
[changelog]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/changelog.md
[development]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/development.md
[dashboard-yaml]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/examples/dashboard-remote.yaml
[dashboard-yaml-raw]: https://raw.githubusercontent.com/hoittr/ha-datahub-autopilot/master/examples/dashboard-remote.yaml
[automations-yaml]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/examples/automations.yaml
