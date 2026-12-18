"""The shipped examples/automations.yaml, loaded unmodified into Home Assistant."""

from __future__ import annotations

import logging
import math
from datetime import timedelta

import pytest
import yaml
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from ha_plugin import async_fire_time_changed

from fake_signalk import PATH_TARGET
from helpers import LINK, REPO, SWITCH, in_auto, live, rest_puts, setup_sk, settle, st, wait_for

EXAMPLES = REPO / "examples" / "automations.yaml"


@pytest.fixture
async def examples(hass: HomeAssistant, boat):
    """Load the example automations + scripts; return the list of phone notifications."""
    config = yaml.safe_load(EXAMPLES.read_text())
    sent: list[dict] = []

    async def notify(call: ServiceCall) -> None:
        sent.append(dict(call.data))

    hass.services.async_register("notify", "mobile_app_YOUR_PHONE", notify)
    yield config, sent
    # Switch the automations off before the fake boat goes away: its
    # disappearance turns the Steering switch "unavailable", which would arm
    # the remote-blind alert's 10 s timer in the middle of the teardown.
    if hass.states.async_entity_ids("automation"):
        await hass.services.async_call("automation", "turn_off", {"entity_id": "all"},
                                       blocking=True)


async def load(hass: HomeAssistant, config: dict) -> None:
    assert await async_setup_component(hass, "automation", {"automation": config["automation"]})
    assert await async_setup_component(hass, "script", {"script": config["script"]})
    await hass.async_block_till_done()


async def trigger_told(hass: HomeAssistant) -> None:
    """Let the automations' triggers hear of the state change the test has just seen.

    Home Assistant 2025.x hands a state change to the listeners tracking that
    entity one loop turn after the state is written. A test that sees the new
    state and moves the clock in the same turn finds the remote-blind alert's
    ``for: 10 s`` timer not armed yet (or, with the link back, not dropped
    yet): the jump then passes the timer by, or fires one that was about to go.
    """
    await hass.async_block_till_done()


async def test_examples_load_without_errors(hass: HomeAssistant, boat, examples, caplog) -> None:
    config, _ = examples
    await setup_sk(hass, boat)
    await load(hass, config)
    assert len(hass.states.async_entity_ids("automation")) == 3
    assert len(hass.states.async_entity_ids("script")) == 7
    problems = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING
                and r.name.startswith(("homeassistant.components.automation",
                                       "homeassistant.components.script",
                                       "homeassistant.helpers.script",
                                       "homeassistant.config"))]
    assert problems == []


async def test_disengaged_alert_fires_from_the_p70(hass: HomeAssistant, boat, examples) -> None:
    config, sent = examples
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    await load(hass, config)
    boat.pilot.p70_set_mode("standby")
    await wait_for(lambda: sent, what="phone alert")
    assert sent[0]["title"] == "⚠️ Pilot disengaged"
    assert sent[0]["message"] == "pilot state -> standby (last heading 100°). Check the helm."


async def test_engaged_ping_names_the_heading_the_pilot_locked(hass: HomeAssistant, boat,
                                                              examples) -> None:
    """examples/automations.yaml #2: 'Pilot engaged — locked {{ heading }}°'."""
    config, sent = examples
    boat.pilot.heading = math.radians(123.0)
    boat.pilot.publish_all()                       # Standby, never engaged since SK started
    await setup_sk(hass, boat)
    await load(hass, config)
    boat.pilot.p70_set_mode("auto")                # locks the current heading, 123°
    await wait_for(lambda: sent, what="engaged ping")
    assert sent[0]["message"] == "Pilot engaged — locked 123° (pilot state -> auto)."


async def test_engaged_ping_without_a_heading(hass: HomeAssistant, boat, examples) -> None:
    """The pilot reports Auto but no lock within 2 s: the event carries heading None,
    and the message must not read 'locked None°'."""
    config, sent = examples
    boat.pilot.obeys_mode = False                  # this test moves the pilot by hand
    await setup_sk(hass, boat)
    await load(hass, config)
    boat.pilot.state = "auto"
    boat.pilot.publish_state()                     # mode only, no locked heading
    await wait_for(lambda: sent, timeout=4, what="engaged ping")
    assert sent[0]["message"] == "Pilot engaged (pilot state -> auto).", sent[0]["message"]


async def test_link_lost_while_engaged_alert_fires(hass: HomeAssistant, boat, examples) -> None:
    """examples/automations.yaml #3 on the Signal K backend.

    When the link drops the Steering switch goes 'unavailable' in the same
    instant, so the alert keys on exactly that: 'on' -> 'unavailable' for
    10 s. (It used to trigger on the data link with a `state: "on"` condition
    on the switch, which could never be true.)
    """
    config, sent = examples
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    await load(hass, config)
    assert st(hass, SWITCH) == "on" and st(hass, LINK) == "on"

    await boat.sk.stop()                           # Cerbo / Wi-Fi gone, pilot still steering
    await wait_for(lambda: st(hass, LINK) == "off", what="link off")
    assert st(hass, SWITCH) == "unavailable"
    await settle(hass, 0.1)
    assert sent == [], "the alert must wait its 10 s"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await settle(hass, 0.1)
    assert entry.runtime_data.connected is False
    assert len(sent) == 1, sent
    assert sent[0]["title"] == "⚠️ Autopilot remote is blind"
    # the remote cannot know whether the pilot still steers: the alert must not say it does
    assert sent[0]["message"] == (
        "The remote can no longer see the pilot. It may or may not still be steering: "
        "go to the helm now."
    )


async def test_link_lost_alert_also_covers_a_silent_pilot(hass: HomeAssistant, boat, examples,
                                                         short_stale) -> None:
    """Signal K stays up but the pilot's data stops (bus fault): the remote is blind too."""
    config, sent = examples
    in_auto(boat)
    await setup_sk(hass, boat)
    await load(hass, config)
    assert st(hass, SWITCH) == "on"
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", timeout=4, what="pilot data stale")
    assert st(hass, LINK) == "on"
    await trigger_told(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await settle(hass, 0.1)
    assert len(sent) == 1 and sent[0]["title"] == "⚠️ Autopilot remote is blind"


async def test_link_lost_alert_stays_quiet_in_standby(hass: HomeAssistant, boat, examples) -> None:
    """Nobody needs waking because the link dropped while the boat was hand-steered."""
    config, sent = examples
    await setup_sk(hass, boat)
    await load(hass, config)
    assert st(hass, SWITCH) == "off"
    await boat.sk.stop()
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", what="switch unavailable")
    await trigger_told(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await settle(hass, 0.1)
    assert sent == []


async def test_link_lost_alert_is_dropped_when_the_link_returns_in_time(
    hass: HomeAssistant, boat, examples, fast_reconnect
) -> None:
    config, sent = examples
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat)
    await load(hass, config)
    await boat.sk.drop_ws()
    await wait_for(lambda: st(hass, SWITCH) == "unavailable", what="switch unavailable")
    await wait_for(lambda: st(hass, SWITCH) == "on", timeout=3, what="back")
    await trigger_told(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await settle(hass, 0.1)
    assert sent == []


async def test_voice_scripts(hass: HomeAssistant, boat, examples) -> None:
    config, _ = examples
    boat.plugin.verify_interval = 0.1
    boat.pilot.echo_exact_target = True            # keep CMD-1 out of this test
    in_auto(boat, 100.0)
    await setup_sk(hass, boat)
    await load(hass, config)

    for script, key in (("helm_port_ten", "-10"), ("helm_port_one", "-1"),
                        ("helm_starboard_one", "+1"), ("helm_starboard_ten", "+10"),
                        ("helm_tack_port", "-1-10"), ("helm_tack_starboard", "+1+10")):
        before = len(boat.pilot.keys())
        await hass.services.async_call("script", script, {}, blocking=True)
        assert boat.pilot.keys()[before:] == [key], script

    await hass.services.async_call("script", "helm_steer_course", {"course": 235}, blocking=True)
    assert rest_puts(boat, PATH_TARGET) == [235.0]


async def test_voice_nudge_in_standby_says_why_nothing_happened(hass: HomeAssistant, boat,
                                                               examples) -> None:
    """'Port ten' while in Standby: nothing is sent, and the script reports the reason
    (a button.press on the unavailable button would be skipped without a word)."""
    config, _ = examples
    await setup_sk(hass, boat)
    await load(hass, config)
    with pytest.raises(HomeAssistantError) as info:
        await hass.services.async_call("script", "helm_port_ten", {}, blocking=True)
    assert "Pilot is in 'standby' — nudges need Auto or Wind mode (engage first)" in str(info.value)
    assert boat.sk.put_log == []


async def test_every_entity_id_used_in_the_examples_exists(hass: HomeAssistant, boat) -> None:
    """examples/dashboard-remote.yaml and automations.yaml vs. a default-named Signal K entry."""
    import re

    await setup_sk(hass, boat)
    root = EXAMPLES.resolve().parent
    text = (root / "dashboard-remote.yaml").read_text() + (root / "automations.yaml").read_text()
    referenced = set(re.findall(
        r"\b(?:switch|button|sensor|number|binary_sensor)\.autopilot_remote_[a-z0-9_]+", text))
    assert len(referenced) >= 10
    missing = {eid for eid in referenced if hass.states.get(eid) is None}
    assert not missing, missing
