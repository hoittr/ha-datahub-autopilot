# Setup in detail

The long form of the README's seven Install steps: two on the Signal K server,
four in Home Assistant, and the last one at the dock. Where this page says
"this stack" it means Signal K server 2.37.0 with signalk-autopilot 2.6.0, the
versions on the author's boat.

Part of the documentation of [Marine Autopilot Remote](../README.md). Read the
[safety rules](safety.md) first. When in doubt, press STANDBY on the p70 and
steer by hand.

Before you start you need the pilot and its p70 working on their own, a Signal K
server on the boat (on a Cerbo GX: Venus OS Large with Signal K enabled) and a
Home Assistant, 2024.6 or newer, that can reach it.

**Coming from v1, which only knew the DataHub?** Read
[Upgrading from v1](upgrading.md) before you add Signal K. On Signal K,
`disengage` means **STANDBY**, and a v1 example automation calls it when SOG
stays under 0.5 kn for 3 minutes.

## 1. Check that Signal K sees the pilot

The Signal K server must be connected to the NMEA2000 backbone the EV-1 is on.
Open `http://venus.local:3000/signalk/v1/api/sources` (the Cerbo's IP works in
place of `venus.local`) and find the entry whose `n2k.modelVersion` is
`Raymarine EV-1 Course Computer`; its `n2k.src` is the pilot's address
(normally 204): note it for step 2. With the pilot switched on,
`steering.autopilot.state` in the Data Browser updates about once a second.
Signal K shows that path on its own, without the plugin, so seeing it does not
prove the plugin is installed.

- **It is there:** go on, and do not change a connection that passes.
- **It is not:** connect the server to the backbone, as described below.

The Data Browser, and the Appstore and plugin settings of step 2, are on the
Signal K admin page: `http://venus.local:3000/admin/`.

### Connecting a Cerbo GX to the backbone

For most people the Signal K server is a Victron **Cerbo GX**:

- Cable a VE.Can port to a spare N2K tee (Victron cable `ASS030520200`; no
  terminator in that port's second RJ45; **remove the fuse** in the cable's
  power lead — your backbone is already powered).
- Set that port's profile to *VE.Can & NMEA2000 (250 kbit/s)*.
- Switch to **Venus OS Large** (Settings → General → Firmware → Online
  updates → Image type: Large; on older Venus versions Settings → Firmware →
  Online updates) and enable Signal K.
- Signal K needs an NMEA 2000 connection on the CAN interface that port uses:
  `can0` on the original Cerbo GX; on the Cerbo GX **MK2** and Ekrano,
  VE.Can 1 is `vecan0` (Signal K's preconfigured connection) and VE.Can 2 is
  `vecan1`. If the Raymarine backbone is on a port without a connection, add
  one (Server → Data Connections). The author's MK2 has the Victron bus on
  `vecan0` and the Raymarine backbone on `vecan1`, through a second
  connection.

Then run the check at the top of this step again.

## 2. Install the signalk-autopilot plugin

In the Signal K Appstore, search for "autopilot" (the package is
`@signalk/signalk-autopilot`, listed as "Signal K autopilot") and install it.
Restart Signal K, then under Server → Plugin Config → "Autopilot Control":

- Enable it, *Autopilot Type*: **Raymarine NMEA2000**.
- *Raymarine NMEA2000 ID*: the pilot's address from step 1, **204** unless
  yours differs. The form says **"No EV-1 Found"** on this stack: expected,
  not an error (its discovery looks for a field this Signal K version does
  not publish). The plugin always sends to the configured ID and never
  updates it by itself.
- Leave *Act as the Raymarine p70 control head (WARNING: unknown
  consequences)* **unticked**.
- *Enable Autopilot V2 API* may stay on: with it the plugin re-publishes the
  pilot state under its own name, and the integration ignores that copy once
  it has seen the pilot's own NMEA 2000 data. (The plugin's README says KIP's
  autopilot widget needs it off. Either setting works here.)
- Save the form.

The plugin's commands go out on **every** NMEA 2000 connection of the server,
so on a Cerbo they are also transmitted on the Victron VE.Can bus. They are
addressed to the pilot's ID and harmless there as long as no device on that
bus holds the same address.

The settings on the author's boat: pilot address 204, *Act as the Raymarine p70
control head* unticked, *Enable Autopilot V2 API* on, Signal K security off.

If Signal K security is enabled, you need a **user with Read/Write (or Admin)
permission**. A read-only user can watch but not command, and the setup refuses
it. With security disabled, leave the username empty.

## 3. Install the integration

Needs Home Assistant 2024.6 or newer. The test suite runs on 2024.6
(Python 3.12), 2025.4 (Python 3.13), 2026.10 and 2026.12 (both Python 3.14).

**HACS:** ⋮ → Custom repositories →
`https://github.com/hoittr/ha-datahub-autopilot` (Integration) → Download →
restart HA. This button opens the repository in HACS on your own Home
Assistant:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=hoittr&repository=ha-datahub-autopilot&category=integration)

On the author's Home Assistant 2026.12 a store panel called Marketplace stands
in place of HACS: it lists this repository with its GitHub description and
releases, and asks you to accept a risk warning once before it installs or
updates anything.

**Manual:** copy `custom_components/datahub_autopilot/` into
`config/custom_components/` and restart. **Release zip:** unzip
`datahub_autopilot-<version>.zip` from the
[releases page](https://github.com/hoittr/ha-datahub-autopilot/releases) into
`config/custom_components/` and restart.

## 4. Add the remote

Settings → Devices & Services → Add Integration → **Marine Autopilot Remote**,
or this button:

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=datahub_autopilot)

1. *Backend*: **Signal K (Cerbo GX / recommended)**. The other choice,
   *PredictWind DataHub Track-mode (legacy)*, asks for the DataHub's IP instead.
2. *Signal K host* and *Port*: the form offers `venus.local` and `3000`.
   `venus.local` does not resolve from every HA install: if the setup cannot
   reach the server, try the Cerbo's IP.
3. *Username* and *Password*: only if Signal K security is enabled. With
   security disabled, leave the username empty.
4. *Use SSL/TLS* and *Verify the SSL certificate*: leave them as they are
   unless your server uses SSL. *Verify the SSL certificate* is only used with
   SSL; turn it off for Signal K's own self-signed certificate.
5. *Name*: keep **Autopilot remote**. The entity ids are built from the name,
   and the example dashboard and automations use the ids this name gives. The
   name must differ from every other autopilot remote.

Before it finishes, the flow checks that the server is a Signal K server, that
a secured server was given a login, that the login works, that the user is not
read-only, and that the signalk-autopilot plugin is installed and enabled (when
the server can tell; an older server that cannot is let through). These checks
only read: nothing is sent to the pilot during setup. If the setup stops with
an error, look the message up in [Troubleshooting](troubleshooting.md#setup).

To change the host, port, SSL settings or credentials of a Signal K remote later
(for example after enabling Signal K security), open the entry's ⋮ menu →
**Reconfigure**. It runs the same checks and keeps entity ids and history.
*Configure* only holds the DataHub streaming options.

## 5. Un-expose the Steering switch

Do this as soon as the entities exist. Home Assistant exposes switches to Assist
by default, and "turn off all switches" reaches this one like any other: off is
Standby under way, on is Auto while somebody is steering by hand. Un-expose
`switch.autopilot_remote_steering` (Settings → Voice assistants → Expose), and
keep the switch, the Standby button and the Target heading number out of
groups, scenes and "all" actions. [Safety](safety.md#what-the-controls-do) has
the full rule.

## 6. Add the dashboard

Open [`examples/dashboard-remote.yaml`](../examples/dashboard-remote.yaml), copy
all of it and paste it into a manual card: Dashboard → Edit → Add card → Manual.
It uses core cards only, and its entity ids assume the name "Autopilot remote".

- One tap on a nudge card is one real course change, with no confirmation.
- A tap on a greyed-out nudge card does nothing and shows no error, and neither
  does the switch while it is unavailable.
- The STANDBY card is never greyed out: one tap sends Standby (attend the helm),
  and an error after it means the pilot did not confirm.

The dashboard's labels are not always the names the documentation uses. Its top
row, *Pilot (Auto / Standby)*, is the Steering switch. *LOCKED* and *Boat* are
the Locked heading and the Boat heading, *Dial a course* is the Target heading
number, and *Link* (the entity Home Assistant names Data link) reads
*Connected* when it is on.

With the pilot in Standby the dashboard should show Link on, Pilot state
*Standby*, the Steering switch off and the nudge buttons greyed out: that is
where step 1 of the checklist starts. [Dashboard and automations](dashboard.md)
goes through the cards one by one.

## 7. Try it at the dock

The remote is installed. Before you use it for anything else, go through the
[first-use checklist](checklist.md): steps 1 to 6 at the dock, with a hand near
the p70, then steps 7 to 12 under way, with sea room, in daylight. You may have
no internet connection out there: save or print the checklist and
[Troubleshooting](troubleshooting.md) before you leave.
