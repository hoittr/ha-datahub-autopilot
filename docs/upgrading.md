# Upgrading from v1

What to do before you add a Signal K remote to a Home Assistant that ran v1.

Part of the documentation of [Marine Autopilot Remote](../README.md). Read the
[safety rules](safety.md) first. When in doubt, press STANDBY on the p70 and
steer by hand.

v1 only knew the DataHub. v2 kept the service names and entity ids, but on a
Signal K remote they now command the real pilot. Before you add Signal K:

1. **Search your automations and scripts for `datahub_autopilot.` calls.** The
   v1 examples shipped a "disengage when stationary" automation that calls
   `datahub_autopilot.disengage` when SOG stays under 0.5 kn for 3 minutes. On
   Signal K, `disengage` means **STANDBY**: stemming a tide or becalmed in Auto,
   that automation would hand you the helm unasked. Delete it. The v1 "watchdog
   disengaged" alert (`event_data: auto: true`) never fires on Signal K, and the
   v1 "engaged" message tells you to select TRACK. Start again from the current
   [`examples/automations.yaml`](../examples/automations.yaml).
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
   goes to all of them (see [Services](reference.md#services)).

A DataHub entry upgraded from v1 keeps its entity ids, including
`binary_sensor.autopilot_remote_datahub_link`. There is no supported way back:
v1.0.0 cannot be expected to load an entry that v2 has migrated.

What changed in 2.1.0 and 2.1.1 is in the [Changelog](changelog.md).
