# First-use checklist

Twelve steps for the first use of the remote on your boat: six at the dock,
then six under way.

Part of the documentation of [Marine Autopilot Remote](../README.md). Read the
[safety rules](safety.md) first. When in doubt, press STANDBY on the p70 and
steer by hand.

Save or print this page and [Troubleshooting](troubleshooting.md) before you
leave the dock: there may be no internet connection at sea.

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

7. Engage from HA and repeat step 5: the boat turns the right way (port buttons
   turn the bow to port) by the right amount, and the switch stays on throughout.
8. Call `set_heading` for a course 10-20° off the present one: the call returns OK
   within a few seconds, with no prompt on the p70 and HA's Locked heading already
   showing the new course, and the boat settles on it. Note which way round the
   pilot turns. Then a small change on the dial; then try one of more than 30°
   on the dial: it must be refused.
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

If a step does not behave as described,
[open an issue](https://github.com/hoittr/ha-datahub-autopilot/issues): give the
versions of the pilot, Signal K server, plugin and Home Assistant, the step
number and what the p70 showed, and attach the diagnostics download (see
[Download diagnostics](troubleshooting.md#download-diagnostics)). A report from
a boat on which the steps passed is as welcome.
