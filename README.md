# Marine Autopilot Remote for Home Assistant

Steer a **Raymarine Evolution autopilot** from your phone: ±1° and ±10° course
buttons, Auto and Standby, and the pilot's locked heading, on a Home Assistant
dashboard, through a Signal K server such as a Victron Cerbo GX. Your phone
becomes one more keypad for the pilot you already have.

[![Validate][badge-validate]][validate]
[![Release][badge-release]][releases]
[![HACS: custom repository][badge-hacs]][hacs]
[![Home Assistant 2024.6 or newer][badge-ha]][home-assistant]
[![License: MIT][badge-license]][license]

<p align="center">
  <img src="https://raw.githubusercontent.com/hoittr/ha-datahub-autopilot/master/docs/images/dashboard-auto-light.png" width="31%" align="top" alt="The example dashboard at phone width with the pilot in Auto: the Steering switch on, Pilot state Auto, Link connected, the STANDBY card, locked heading 235°, the four nudge buttons, the course dial and a one-hour history graph">
  <img src="https://raw.githubusercontent.com/hoittr/ha-datahub-autopilot/master/docs/images/dashboard-standby-light.png" width="31%" align="top" alt="The same dashboard with the pilot in Standby: the Steering switch off, Pilot state Standby, a Pilot in Standby notice, locked heading unknown, and the four nudge buttons and the course dial greyed out">
  <img src="https://raw.githubusercontent.com/hoittr/ha-datahub-autopilot/master/docs/images/dashboard-auto-dark.png" width="31%" align="top" alt="The same dashboard in Home Assistant's dark theme with the pilot in Auto: the same cards, locked heading 235°">
</p>

*The example dashboard at phone width: in Auto, in Standby and in the dark theme.*

## What you get

- **One tap, one keypress.** Port 10, Port 1, Starboard 1 and Starboard 10 send
  Raymarine's own course keys, with no confirmation prompt on the p70.
- **Auto and Standby from your phone,** also without a prompt. The Standby
  button stays available even when the remote cannot see the pilot.
- **The pilot's own state, live.** Standby, Auto, Wind vane or Track, locked
  heading, boat heading, SOG, and rudder angle if you have a rudder reference.
- **It follows the p70.** Press a key on the p70 itself and the dashboard
  follows. Data more than 10 s old is never shown as current: the pilot's state
  and locked heading go unavailable.
- **Automations, phone alerts and voice.** Six services (`adjust_heading`,
  `set_heading`, `engage`, `disengage`, `tack`, `advance_waypoint`) and two events.
- **Local, on the hardware you have.** No cloud. If a Signal K server, for most
  people a Cerbo GX, is already on your NMEA 2000 backbone, there is no gateway
  to add.
- **No route needed.** The pilot runs in its normal Auto mode: no route, no
  navigation data, no GPS fix.

## How it works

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

The pilot does the steering. Home Assistant has the plugin send it Raymarine's
own keypad and mode messages, and shows what the pilot itself reports.

## What you need

- A **Raymarine Evolution autopilot** (EV-1 course computer) and its p70 or
  p70s control head.
- A **[Signal K server][signalk]** on the same NMEA 2000 backbone. For most
  people that is a Victron Cerbo GX running Venus OS Large.
- The **[signalk-autopilot][plugin] plugin** on that server.
- **Home Assistant 2024.6 or newer** on the boat network.

In use on the author's boat, at the dock and under way: Raymarine EV-1, ACU-400
and p70s, through a Victron Cerbo GX MK2 (Venus OS Large, Signal K server
2.37.0, signalk-autopilot 2.6.0).

## Safety

The remote sends real commands to the pilot that steers your boat. Treat it as
you treat the p70:

- **Someone must be able to reach STANDBY on the p70 at all times.** The remote
  is one more keypad, not a replacement for the watch.
- **The pilot does the steering.** If Home Assistant, the Wi-Fi or Signal K
  stops, it keeps steering its locked heading: a dead remote cannot stop it.
- **Steering switch off puts the pilot in STANDBY:** the boat is hand-steering
  at once. On puts it in Auto, on the heading the boat has at that moment.
- **A tap on a course button is one real course change, with no confirmation.**
- **Unavailable means the remote cannot see the pilot.** Go to the helm.
- **Keep the Steering switch and the Standby button away from voice
  assistants,** scenes and "turn off all" actions.
- **First use at the dock, then in open water, in daylight, with sea room,**
  following the [first-use checklist][checklist].

The rules in full, with `set_heading`, `tack` and what an error does and does
not tell you: [Safety][safety].

## Install

Seven steps. [Setup in detail][setup] has the long version of each. Coming
from v1? Read [Upgrading from v1][upgrading] first.

1. **Check that Signal K sees the pilot:** the EV-1 is among the server's
   sources, and `steering.autopilot.state` updates in the Data Browser.
2. **Install the plugin.** In the Signal K Appstore, search for "autopilot" and
   install `@signalk/signalk-autopilot`. Restart Signal K and enable the plugin.
   Set type **Raymarine NMEA2000** and the pilot's address (normally 204), and
   leave *Act as the Raymarine p70 control head* unticked.
3. **Install the integration** through [HACS][hacs] as a custom repository, or
   unzip the zip from the [releases page][releases] into
   `config/custom_components/`. Restart Home Assistant.

   [![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=hoittr&repository=ha-datahub-autopilot&category=integration)

4. **Add the integration.** Backend **Signal K**, host `venus.local` or the
   Cerbo's IP, port `3000`. Keep the name **Autopilot remote**: the examples
   use its entity ids.

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=datahub_autopilot)

5. **Un-expose the Steering switch** in Settings → Voice assistants → Expose.
6. **Add the dashboard.** Paste [`examples/dashboard-remote.yaml`][dashboard-yaml]
   ([as plain text][dashboard-yaml-raw]) into a manual card.
7. **Try it at the dock** with the [first-use checklist][checklist].

## If something looks wrong

When in doubt, go to the helm: press STANDBY on the p70 and steer by hand.

[Troubleshooting][troubleshooting] has the symptoms and error messages, each
with its cause and what to do. **Download diagnostics**, in the remote's ⋮ menu,
shows what the integration sees: attach it when you [open an issue][issues].

## Documentation

| Page | What is in it |
|---|---|
| [Setup in detail][setup] | The seven install steps in full, from cabling a Cerbo GX to the dashboard |
| [First-use checklist][checklist] | Twelve steps: six at the dock, six under way |
| [Safety][safety] | The safety rules in full |
| [Dashboard and automations][dashboard] | The example dashboard card by card, and the [example alerts and voice scripts][automations-yaml] |
| [Reference][reference] | Every entity, what "unavailable" means, the six services, the two events |
| [Troubleshooting][troubleshooting] | Symptoms and error messages, each with its cause and what to do |
| [Upgrading from v1][upgrading] | What to change before you add Signal K to a v1 install |
| [Changelog][changelog] | What changed in each version |
| [Development][development] | Running the tests and releasing |

## License

MIT, provided without warranty: see [LICENSE][license].

[badge-validate]: https://github.com/hoittr/ha-datahub-autopilot/actions/workflows/validate.yaml/badge.svg
[validate]: https://github.com/hoittr/ha-datahub-autopilot/actions/workflows/validate.yaml
[badge-release]: https://img.shields.io/github/v/release/hoittr/ha-datahub-autopilot
[releases]: https://github.com/hoittr/ha-datahub-autopilot/releases
[badge-hacs]: https://img.shields.io/badge/HACS-Custom-41BDF5.svg
[hacs]: https://hacs.xyz/
[badge-ha]: https://img.shields.io/badge/Home%20Assistant-2024.6%2B-blue.svg
[home-assistant]: https://www.home-assistant.io/
[badge-license]: https://img.shields.io/badge/License-MIT-green.svg
[license]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/LICENSE
[issues]: https://github.com/hoittr/ha-datahub-autopilot/issues
[signalk]: https://signalk.org/
[plugin]: https://github.com/SignalK/signalk-autopilot
[setup]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/setup.md
[checklist]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/checklist.md
[safety]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/safety.md
[dashboard]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/dashboard.md
[reference]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/reference.md
[troubleshooting]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/troubleshooting.md
[upgrading]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/upgrading.md
[changelog]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/changelog.md
[development]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/docs/development.md
[dashboard-yaml]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/examples/dashboard-remote.yaml
[dashboard-yaml-raw]: https://raw.githubusercontent.com/hoittr/ha-datahub-autopilot/master/examples/dashboard-remote.yaml
[automations-yaml]: https://github.com/hoittr/ha-datahub-autopilot/blob/master/examples/automations.yaml
