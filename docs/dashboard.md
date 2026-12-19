# Dashboard and automations

The example dashboard card by card, and the phone alerts and voice scripts of
the example automations.

Part of the documentation of [Marine Autopilot Remote](../README.md). Read the
[safety rules](safety.md) first. When in doubt, press STANDBY on the p70 and
steer by hand.

## The example dashboard

[`examples/dashboard-remote.yaml`](../examples/dashboard-remote.yaml) is ready
to paste into a manual card (Dashboard → Edit → Add card → Manual), core cards
only. Its entity ids assume the name "Autopilot remote". The nudge cards need
the explicit `tap_action`: without it a tap on a button entity only opens its
more-info dialog. With it, one tap is one real course change, with no
confirmation.

<p align="center">
  <img src="images/dashboard-auto-light.png" width="260" align="top" alt="The example dashboard at phone width with the pilot in Auto: the Steering switch on, Pilot state Auto, Link connected, the STANDBY card, locked heading 235°, the four nudge buttons, the course dial and a one-hour history graph">
  <img src="images/dashboard-standby-light.png" width="260" align="top" alt="The same dashboard with the pilot in Standby: the Steering switch off, Pilot state Standby, a Pilot in Standby notice, locked heading unknown, and the four nudge buttons and the course dial greyed out">
</p>

<p align="center">
  <img src="images/dashboard-auto-dark.png" width="260" alt="The same dashboard in Home Assistant's dark theme with the pilot in Auto: the same cards, locked heading 235°">
</p>

*The example dashboard as Home Assistant shows it at phone width: with the pilot
in Auto, in Standby, and in Auto again in the dark theme. Screenshots from a
simulated pilot.*

The cards, from top to bottom:

1. An entities card with three rows: **Pilot (Auto / Standby)** (the Steering
   switch), **Pilot state** and **Link** (the entity Home Assistant names Data
   link).
2. The **STANDBY** button card.
3. The **Pilot in Standby** notice, shown while the switch is off.
4. A glance card: **LOCKED** (the Locked heading), **Boat** (the Boat heading)
   and **SOG**.
5. The four nudge buttons: −10°, −1°, +1° and +10°.
6. **Dial a course (max 30° per entry)**: the Target heading number. A larger
   course change goes through the `datahub_autopilot.set_heading` service.
7. A one-hour history graph of Locked and Boat heading.

A long press on a nudge card or on the STANDBY card does nothing. The cards
spell their action `action: call-service`, the way Home Assistant 2024.6
understands; newer versions accept it too.
`sensor.autopilot_remote_pilot_state` and `button.autopilot_remote_standby`
exist on the Signal K backend only: on a DataHub remote delete the Pilot state
row and the STANDBY card.

A tap on a greyed-out nudge card does nothing and shows no error (see
[Entities](reference.md#entities)), and neither does the switch while it is
unavailable. The STANDBY card is never greyed out: one tap sends Standby (attend
the helm), and an error after it means the pilot did not confirm.

## Phone alerts

[`examples/automations.yaml`](../examples/automations.yaml) holds three
automations and seven scripts. Replace `notify.mobile_app_YOUR_PHONE` with your
own notify service, and adjust the entity ids if you named the integration
something other than "Autopilot remote".

The file is Home Assistant YAML configuration, with an `automation:` block and
a `script:` block: it cannot be pasted whole into the automation editor. To
load it whole, use it as a package. Put the file in a folder named `packages`
next to `configuration.yaml`, add the two lines below to `configuration.yaml`
(if it already has a `homeassistant:` key, put the `packages:` line under that
one), and restart Home Assistant. Home Assistant 2026.12's configuration check
accepts the file this way, next to the `automation: !include automations.yaml`
and `script: !include scripts.yaml` lines of a default configuration.

```yaml
homeassistant:
  packages: !include_dir_named packages
```

Upgrading from v1: delete the v1 example automations first, above all
"disengage when stationary". On the Signal K backend
`datahub_autopilot.disengage` puts the pilot in STANDBY
([Upgrading from v1](upgrading.md)).

With more than one autopilot remote set up (for example a leftover DataHub
entry next to Signal K), every `datahub_autopilot.*` call in the file refuses
to guess. Add the remote's entry id to the data of each call; a template finds
it from one of the remote's entities:

```yaml
config_entry_id: "{{ config_entry_id('switch.autopilot_remote_steering') }}"
```

The three automations:

1. **Autopilot remote: pilot disengaged.** A phone alert whenever the pilot
   drops to Standby or streaming stops: whether from HA, the p70's own Standby
   button, or (DataHub backend) a watchdog. On the water, an unexpected
   disengage means take the helm. The last heading is left out when the pilot
   never reported one.
2. **Autopilot remote: pilot engaged.** A confirmation ping when the pilot
   engages (from HA or the p70). The heading is missing when the pilot has not
   reported its lock within 2 s.
3. **Autopilot remote: pilot out of sight while engaged.** A warning when the
   remote goes blind while the pilot is steering (Signal K backend): the
   Steering switch goes from `on` to `unavailable` when the link to Signal K
   drops or the pilot's data is more than 10 s old, and the alert goes out when
   the switch has stayed unavailable for 10 s. (A condition on the switch being
   `on` would never be true here: it is already unavailable.) No event fires
   for this, so the two automations above stay quiet. The remote cannot tell
   the causes apart: a dropped link or a bus fault, with the pilot steering on,
   looks exactly like a pilot that has lost power, with nobody steering. So the
   message claims neither: *"The remote can no longer see the pilot. It may or
   may not still be steering: go to the helm now."* On the DataHub backend the
   switch never goes unavailable: there a lost feed ends in a watchdog
   disengage, which is automation 1.

**A pilot that loses power fires no disengaged event.** It stops talking, so all
the remote sees is the Steering switch going from `on` to `unavailable`: the
same as a dropped link. The third example automation alerts on exactly that, and
its message says what is known: the remote cannot see the pilot, which may or
may not still be steering.

**In automations, scripts and voice commands call the services, not the
entities.** Home Assistant **silently skips** an action on an unavailable
entity: `button.press` on a greyed-out nudge and `switch.turn_off` on an
unavailable switch report success and send nothing. The services say why
nothing was sent, and `datahub_autopilot.disengage` sends Standby even when the
remote is blind. [Reference](reference.md#services) has every service and
event.

## Voice scripts

- **Port ten, Port one, Starboard one and Starboard ten** (`helm_port_ten`,
  `helm_port_one`, `helm_starboard_one`, `helm_starboard_ten`). Voice steering:
  expose these to Assist, Google or Alexa. They call the `adjust_heading`
  service rather than pressing the button entities: a press on an unavailable
  button (pilot in Standby, link down) is skipped without a word, while the
  service reports why nothing was sent. Success means the key was sent: the
  pilot does not acknowledge a keypress.
- **Tack to port and Tack to starboard** (`helm_tack_port`,
  `helm_tack_starboard`). Auto-tack, the p70's two-key tack (Signal K backend
  only; pilot in Auto or Wind). The direction is the way the bow turns: `port`
  sends the -1 and -10 keys together. It is a tack only if the wind is on that
  side; the other side asks the pilot to turn away from the wind. Nothing
  checks the wind, and a misheard voice command is a large turn: think twice
  before exposing these two.
- **Steer course** (`helm_steer_course`, with a `course` field). Dials a
  specific course (Signal K: degrees magnetic, pilot in Auto). `set_heading`
  has no limit on the size of the turn: steering 240, a misheard "steer course
  23" for 235 is a 143 degree turn.

**Do not expose the Steering switch or the Standby button to a voice
assistant**, and think twice before exposing a `tack` or `set_heading` script:
a misheard voice command is a large turn ([Safety](safety.md#what-the-controls-do)).
