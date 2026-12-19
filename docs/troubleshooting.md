# Troubleshooting (Signal K backend)

Symptoms and error messages of the Signal K backend, quoted word for word, each
with its cause and what to do.

Part of the documentation of [Marine Autopilot Remote](../README.md). Read the
[safety rules](safety.md) first. When in doubt, press STANDBY on the p70 and
steer by hand.

Save or print this page before you leave the dock: there may be no internet
connection at sea.

Search this page for a few words from the middle of the message. For an error
in use, the words quoted here do not come first on the screen: Home Assistant
can put words of its own in front, and an error from a service starts with the
remote's name and
backend (*"Autopilot remote (Signal K): …"*), which the tables leave out. Not
every message is listed: if yours is not, see
[Reporting a problem](#reporting-a-problem).

## Setup

| Symptom | Cause / fix |
|---|---|
| *"Could not reach the server…"* | Wrong host/port, or HA can't reach the Cerbo. `venus.local` does not resolve from every HA install: try the Cerbo's IP. From the HA host: `curl http://venus.local:3000/signalk`. |
| *"This Signal K server has security enabled…"* | Security is on and no username was given. Enter a user with Read/Write permission (Signal K admin UI → Security → Users). |
| *"Signal K rejected the username/password."* | Wrong user name or password. (With security off any username is accepted and kept for the day security is switched on.) |
| *"This Signal K user is read-only…"* | Give the user Read/Write, or use another user. |
| *"The signalk-autopilot plugin is not installed or not enabled…"* | Install and enable it, restart Signal K ([Setup, step 2](setup.md#2-install-the-signalk-autopilot-plugin)). |
| *"Another autopilot remote already uses this name…"* | See [Upgrading from v1](upgrading.md). |

## In use

| Symptom | Cause / fix |
|---|---|
| Everything except the Standby button unavailable, Link **off** | HA has no connection to Signal K; it retries by itself (after 5 s, then more slowly, up to 60 s). The HA log says why, once per outage. If it says *"Signal K requires a login"* or *"Signal K rejected the username/password"*, security was switched on or the credentials changed: use **Reconfigure**. If the pilot was steering it simply keeps steering its locked heading: walk back to the p70. The Standby button and `disengage` still try to send Standby, but without a connection it may not go out: an error after it means the pilot did not confirm Standby. |
| Switch, Pilot state and Locked heading unavailable, Link **on** | Signal K is up but has heard nothing from the pilot for 10 s: pilot or instruments off, or Signal K's connection to the Raymarine bus is down. The pilot may still be steering, or may have lost power: go to the helm. The Standby button and `disengage` still send Standby. |
| Buttons greyed out | The pilot isn't in Auto/Wind, or its data is stale. A tap sends nothing and shows no error. Engage first (switch, or Auto on the p70). |
| Rudder angle stays unknown | Signal K has no `steering.rudderAngle`: the pilot only sends it when a rudder reference transducer is fitted. |
| *"pilot state unknown (no live data from the pilot)"* | The command was refused because the remote cannot see the pilot (row two). `disengage` and the Standby button are still sent. |
| *"Standby was sent but is NOT confirmed: … check the p70"* | Standby went out, the plugin took it, and the pilot did not report Standby afterwards: it is silent (*"Signal K has no live data from the pilot"*, *"the pilot has not reported since the command"*) or still reports another mode (*"the pilot still reports 'auto'"*). With the pilot switched off the whole message reads *"Standby was sent but is NOT confirmed: Signal K has no live data from the pilot, check the p70"*. Look at the p70 and steer by hand if in doubt; then see row two. If the part in between is *"Signal K gave no answer within 10 s (timed out); …"*, Signal K itself did not answer and nobody knows whether the plugin took the command: see the two timeout rows below. |
| *"Signal K has no handler for this command: is the signalk-autopilot plugin installed and enabled?"* | Signal K answered `PUT not supported for steering.autopilot…`: the plugin is missing, disabled, or Signal K was not restarted after installing it. Pilot state still displays without the plugin. |
| *"Autopilot command failed: Did not receive change confirmation standby != auto"* on engage/disengage | The plugin sent the mode command, and for 7 s the pilot did not report the new mode: the command is not reaching the pilot, or the pilot did not accept it. Check the plugin's *Raymarine NMEA2000 ID* against the pilot's address ([Setup, step 1](setup.md#1-check-that-signal-k-sees-the-pilot)), and what the p70 shows. |
| *"…the pilot did not confirm the new course (locked heading reads …)"* | Same cause, for `set_heading` and the dial. (The plugin's own "Did not receive change confirmation" verdict on a course change is ignored: it compares rounded numbers for exact equality and fails even when the pilot obeyed.) |
| Nudges or tack report OK but the pilot doesn't react | OK only means the key was sent. Read the locked heading before pressing again. After a tack, do not call it again: tack from the p70. Then the same checks as the two rows above. |
| *"Autopilot command failed: Autopilot not in auto or wind mode (refused twice; pilot state reads 'auto')"* (nudge); the same with *"…not in wind or auto mode…"* (tack), *"…not in auto mode…"* (`set_heading`, dial), *"…not in track mode…"* (`advance_waypoint`) | The plugin refused the command, twice and 1 s apart, although the pilot itself reports a mode that allows it: the plugin's view of the pilot lags by more than the second it can take after a mode change. Nothing was sent to the pilot. Look at `steering.autopilot.state` in Signal K's Data Browser, then try again. Without the part in brackets the command was not offered again: the pilot had left the mode by then, or the one retry of a nudge run was already used. |
| *"Pilot is in 'auto' — advancing a waypoint needs Track mode"* | `advance_waypoint` is sent only while the pilot is live in Track. |
| *"already steering in wind; mode not changed"* | `engage` was called while the pilot steers in Wind vane (or, with *"already steering in route; mode not changed"*, in Track). Engage puts the pilot in Auto from Standby only and never takes it out of those modes: nothing was sent. |
| *"a Standby command is in progress; nothing was sent"* | The command came while a `disengage` (or the switch going off, or the Standby button) had not returned yet. Nothing but another Standby is sent in that time. Wait for the Standby to finish, look at the pilot state, then decide again. |
| *"applied 3 of 12 keypresses (-30 of -120 deg): …"* | A nudge run stopped part-way, for the reason after the colon. Read the locked heading before sending anything else. |
| *"Not connected to Signal K at … — nothing was sent"* | The link dropped just as a nudge, tack or waypoint advance was about to go out: they need the live link (row one). |
| *"another course command is in progress; nothing was sent"* | A nudge, tack or course change found another one still running after 2 s (usually a `set_heading` waiting for the pilot to confirm) and was dropped. Nothing was sent: read the locked heading, then send it again if you still want it. |
| *"stopped by a disengage command; nothing was sent"* | The command was waiting for its turn when `disengage` (or the switch, or the Standby button) was used. It was dropped, also if the Standby itself failed. |
| *"Signal K did not acknowledge the keypress within 5 s (timed out); it may or may not have been sent"* | Signal K did not answer a keypress: usually a stalled Wi-Fi link. The integration resets the connection at once, so nothing still queued on the Home Assistant side is delivered when the link recovers. A key that Signal K had already received can still be carried out. Link goes off and comes back by itself. Read the locked heading before pressing again. A key that is still unacknowledged half a second after a `disengage` is ended the same way, without waiting out the 5 s; its call then fails with *"the Signal K stream closed before the keypress was acknowledged; it may or may not have been sent"*. |
| *"Signal K request failed: no answer within 10 s (timed out); the request was withdrawn: nothing still queued on the Home Assistant side will be delivered, but what had already left it may still be carried out, even late"* | Signal K did not answer an engage or a course change in time: usually a stalled Wi-Fi link. The integration reset that connection before closing it, so what was still queued on the Home Assistant side is not delivered when the link recovers. A request that had already left Home Assistant (held by a network hop on the way, or by a Signal K server that hangs) cannot be recalled: it is carried out when that recovers, which can be 20 s or more after the error. So watch the pilot state, and do not take the failure to mean that nothing will happen. For Standby the same reads *"Standby was sent but is NOT confirmed: Signal K gave no answer within 10 s (timed out); the request was withdrawn: nothing still queued on the Home Assistant side will be delivered, but what had already left it may still be carried out, even late, check the p70"*. If it ends *"…the command may or may not have reached the pilot"* instead, the connection could not be reset (the HA log says *"Late delivery protection is unavailable with this aiohttp version"*) and the request can also arrive late from Home Assistant's own side. |
| *"Signal K request failed: no connection within 10 s (timed out); nothing was sent"* | The same stalled link, with no connection to Signal K open for the command: none came about in time, so nothing was written and nothing can arrive later. For Standby it reads *"Standby could NOT be sent: Signal K gave no connection within 10 s (timed out), check the p70"*: the pilot has not been told anything, go to the helm. |
| *"stopped by a disengage command: the request was withdrawn: nothing still queued on the Home Assistant side will be delivered, but what had already left it may still be carried out, even late"* | An engage or a course change was still on its way to Signal K when `disengage` (or the switch, or the Standby button) was used. It was withdrawn in the same way before the Standby went out. If it reads *"stopped by a disengage command: the request could not be withdrawn from its connection and may still reach the pilot"*, the connection could not be reset (see the log line above): look at the pilot state after the Standby. |
| *"Nothing was sent: Signal K reports that this connection has no write permission…"* | The Signal K user is read-only, or the server lets you read without a login but not command. **Reconfigure** with a Read/Write user, or give the user Read/Write in Signal K: the integration asks again at the next command, without a reconnect (a nudge can still be refused for up to a minute after the change). |
| *"Signal K refused the command: this connection has no write permission…"* | The same, found out by Signal K itself after the command was sent to it. |
| *"Refusing a 143° change from the Target heading dial (limit 30° per entry)…"* | The dial's limit. For a big course change call `set_heading`. |
| Everything dead after a Venus firmware update | Root password resets (SSH keys survive). Signal K config and plugins live on `/data` and survive. Check that the EV-1 is still listed under Signal K's sources ([Setup, step 1](setup.md#1-check-that-signal-k-sees-the-pilot)). |
| Locked heading differs from the p70 by a constant amount | This integration shows **magnetic**. The p70 shows magnetic or true depending on its own setting; the difference is your local variation. |

## Download diagnostics

Settings → Devices & Services → the remote → ⋮ → **Download diagnostics** shows
what the integration currently sees (link, pilot state, the age of each value,
whether it is logged in and may write, and `late_delivery_protection`: whether a
command that gets no answer can be withdrawn). Credentials are redacted and no
position is included. Attach it when you report a problem.

## Reporting a problem

Open an issue at <https://github.com/hoittr/ha-datahub-autopilot/issues>. Attach
the diagnostics download, and give the versions of the pilot, the Signal K
server, the signalk-autopilot plugin, Home Assistant and this integration, and
what the p70 showed.
