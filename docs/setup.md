# Setup in detail

The long form of steps 1, 2 and 4 of the README's Quick start: connecting the
Signal K server to the pilot's bus, the signalk-autopilot plugin and the setup
form. Step 3, installing the integration, is here in short. Where this page
says "this stack" it means Signal K server 2.37.0 with signalk-autopilot 2.6.0,
the versions on the author's boat.

Part of the documentation of [Marine Autopilot Remote](../README.md). The safety
rules are in the README: [read them first](../README.md#safety). When in doubt,
press STANDBY on the p70 and steer by hand.

## Prerequisites (Signal K backend)

The Data Browser, the Appstore and the plugin settings named below are on the
Signal K admin page: `http://venus.local:3000/admin/` (the Cerbo's IP works in
place of `venus.local`).

1. A **Signal K server connected to the NMEA2000 backbone the EV-1 is on**. The
   tested path is a Victron **Cerbo GX**:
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
   - **Check, and do not change a connection that passes:** open
     `http://venus.local:3000/signalk/v1/api/sources` and find the entry whose
     `n2k.modelVersion` is `Raymarine EV-1 Course Computer`; its `n2k.src` is
     the pilot's address (normally 204). With the pilot switched on,
     `steering.autopilot.state` in the Data Browser updates about once a second.
     Signal K shows that path on its own, without the plugin, so seeing it does
     not prove the plugin is installed.
2. The **`signalk-autopilot` plugin**. In the Signal K Appstore, search for
   "autopilot" (the package is `@signalk/signalk-autopilot`, listed as "Signal K
   autopilot") and install it. Restart Signal K, then under Server → Plugin
   Config → "Autopilot Control":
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
   - The plugin's commands go out on **every** NMEA 2000 connection of the
     server, so on a Cerbo they are also transmitted on the Victron VE.Can bus.
     They are addressed to the pilot's ID and harmless there as long as no
     device on that bus holds the same address (none does on the author's boat).
3. If Signal K security is enabled, a **user with Read/Write (or Admin)
   permission**. A read-only user can watch but not command, and the setup
   refuses it. With security disabled, leave the username empty.

## Installation

**HACS:** ⋮ → Custom repositories →
`https://github.com/hoittr/ha-datahub-autopilot` (Integration) → Download →
restart HA.

**Manual:** copy `custom_components/datahub_autopilot/` into
`config/custom_components/` and restart. **Release zip:** unzip
`datahub_autopilot-<version>.zip` into `config/custom_components/`.

Needs Home Assistant 2024.6 or newer. The test suite runs on 2024.6
(Python 3.12), 2025.4 (Python 3.13), 2026.10 and 2026.12 (both Python 3.14).

## Configuration

Settings → Devices & Services → Add Integration → **Marine Autopilot Remote**:

1. **Pick the backend** — Signal K (recommended) or DataHub Track-mode (legacy).
2. Signal K: host (`venus.local` or the Cerbo's IP), port (`3000`), optional
   username/password, *Use SSL/TLS*, *Verify the SSL certificate* (only used
   with SSL; turn it off for Signal K's own self-signed certificate) and a name.
   Before it finishes, the flow checks that the server is a Signal K server,
   that a secured server was given a login, that the login works, that the user
   is not read-only, and that the signalk-autopilot plugin is installed and
   enabled (when the server can tell; an older server that cannot is let
   through). These checks only read: nothing is sent to the pilot during setup.
3. DataHub: the DataHub's IP (see
   [the legacy section](../README.md#legacy-the-datahub-track-mode-backend) of
   the README).

The name must differ from every other autopilot remote, because the entity ids
are built from it.

To change the host, port, SSL settings or credentials of a Signal K remote later
(for example after enabling Signal K security), open the entry's ⋮ menu →
**Reconfigure**. It runs the same checks and keeps entity ids and history.
*Configure* only holds the DataHub streaming options.

After the setup form the remote is installed, not commissioned. Go on with steps
5 to 7 of the [Quick start](../README.md#quick-start): un-expose the Steering
switch, add the dashboard, and run the
[commissioning checklist](../README.md#commissioning-checklist).
