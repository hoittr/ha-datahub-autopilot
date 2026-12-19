# Safety

The safety rules in full: who is steering, what the controls do, what the
remote tells you and what it cannot, and the first use.

Part of the documentation of [Marine Autopilot Remote](../README.md), which has
the [short version](../README.md#safety) of these rules. When in doubt, press
STANDBY on the p70 and steer by hand.

This integration commands a machine that physically moves your rudder.

## Who is steering

- **Someone must be able to reach STANDBY on the p70 at all times.** This remote
  is a convenience layer, not a substitute for a watch.
- **The pilot — not Home Assistant — does the steering.** If HA, WiFi, or
  Signal K die, the pilot simply keeps steering its locked heading and you walk
  back to the p70. With the Signal K backend nothing is sent to the pilot when
  HA stops, restarts or reloads the integration. It follows that **a dead remote
  cannot stop the pilot either.**

## What the controls do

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
  Nothing here checks the wind, and how far the pilot turns is up to the pilot:
  know what yours does before you call `tack`.
- **Keep the Steering switch away from voice assistants and bulk actions.** Home
  Assistant exposes switches to Assist by default, and "turn off all switches",
  an area-wide or `entity_id: all` action, or a scene reaches this one like any
  other: off is Standby under way, on is Auto while somebody is steering by
  hand. Un-expose it (Settings → Voice assistants → Expose) and keep it, and the
  Target heading number, out of groups, scenes and "all" actions. The same goes
  for the **Standby button**: a press is Standby under way, and a `button.press`
  aimed at an area or at `all` presses it together with the nudges.

## What the remote tells you, and what it cannot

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

## First use

- **First trials:** dockside first, then open water, daylight, sea room; a ±1°
  nudge before a ±10°. Use the [first-use checklist](checklist.md).
- **Your boat is not the next one.** Your pilot, bus and network are your own:
  go through the checklist on your boat before you rely on the remote.
