# Changelog

What changed in each version.

Part of the documentation of [Marine Autopilot Remote](../README.md). The safety
rules are in the README: [read them first](../README.md#safety). When in doubt,
press STANDBY on the p70 and steer by hand.

## 2.1.1

- **Entities publish one consistent reading per update.** Before, in a window
  of a few microseconds at the moment the pilot's data went stale, the Steering
  switch could read off (or unknown) for up to a second instead of unavailable.
  Locked heading, Pilot state and Target heading could read unknown in the
  same moment. All entities of one update now show the same instant.
- **An action goes by what the dashboard shows.** In the second, at most,
  between the pilot's data running out and the entities going unavailable,
  v2.1.0 silently skipped an action on them. Now turning the Steering switch
  off in that second sends Standby, and the other controls fail with *"pilot
  state unknown (no live data from the pilot)"* and send nothing.
- **Data that ran out and came back within a second is shown again at once.**
  In v2.1.0 an entity could stay unavailable beside a live pilot until
  something else changed.
- Rudder angle no longer reads "-0.0".
- What is sent to the pilot, and when a command is refused, did not change.
- The documentation was reorganised: the README is the path from nothing to a
  commissioned remote, and the reference moved to `docs/`. The field status
  records the dockside steps run on 2026-12-18 with v2.1.0.

## 2.1.0

If you ran 2.0.0:

- the setup refuses a second remote with a name already in use;
- with more than one remote, every service except `disengage` refuses to act
  until you pass `config_entry_id` (for these two, see points 2 and 3 of
  [Upgrading from v1](../README.md#upgrading-from-v1));
- entities go *unavailable* instead of showing old data (a test for the switch
  being `off` now matches only a live Standby);
- `engage` never takes the pilot out of Wind or Track;
- the dial is limited to 30° per entry;
- the engaged event's `heading` can be `null`;
- a Signal K entry can be edited with **Reconfigure**;
- there is a **Standby button** that works while the switch is unavailable;
- `disengage` fails unless the pilot itself confirms Standby;
- a course command that would have to wait more than 2 s for another one is
  dropped instead of being sent late;
- an engage or course change that Signal K does not answer is withdrawn (its
  connection is reset, so that nothing is left queued on the Home Assistant
  side);
- nothing else is sent while a Standby is in progress;
- and `advance_waypoint` needs the pilot live in Track.

## 2.0.0

Added the Signal K backend. See
[Upgrading from v1](../README.md#upgrading-from-v1).

## 1.0.0

The DataHub Track-mode backend.
