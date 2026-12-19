"""v1 (DataHub-only) -> v2 migration, and adding Signal K next to a migrated entry."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from ha_plugin import MockConfigEntry

from helpers import DOMAIN, README_ENTITY_IDS, SWITCH, setup_sk, sk_entry, st, wait_for

V1_KEYS = {
    ("switch", "steering"): "switch.autopilot_remote_steering",
    ("button", "port_10"): "button.autopilot_remote_port_10",
    ("button", "port_1"): "button.autopilot_remote_port_1",
    ("button", "starboard_1"): "button.autopilot_remote_starboard_1",
    ("button", "starboard_10"): "button.autopilot_remote_starboard_10",
    ("number", "target_heading"): "number.autopilot_remote_target_heading",
    ("sensor", "locked_heading"): "sensor.autopilot_remote_locked_heading",
    ("sensor", "boat_heading"): "sensor.autopilot_remote_boat_heading",
    ("sensor", "speed_over_ground"): "sensor.autopilot_remote_speed_over_ground",
    ("sensor", "rudder_angle"): "sensor.autopilot_remote_rudder_angle",
    ("sensor", "streamed_heading"): "sensor.autopilot_remote_streamed_heading",
    # v1.0.0 named the connectivity sensor "DataHub link"
    ("binary_sensor", "datahub_link"): "binary_sensor.autopilot_remote_datahub_link",
}


def v1_entry(datahub) -> MockConfigEntry:
    """Exactly what v1.0.0's config flow stored: data={host}, unique_id=host, VERSION 1."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=1,
        title="Autopilot remote",
        data={"host": datahub.host},
        options={},
        unique_id=datahub.host,
    )


def seed_v1_registry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    for (platform_domain, key), entity_id in V1_KEYS.items():
        registry.async_get_or_create(
            platform_domain,
            DOMAIN,
            f"{entry.entry_id}_{key}",
            config_entry=entry,
            suggested_object_id=entity_id.split(".", 1)[1],
        )


async def test_v1_entry_migrates_and_loads(hass: HomeAssistant, datahub) -> None:
    entry = v1_entry(datahub)
    entry.add_to_hass(hass)
    seed_v1_registry(hass, entry)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 2
    assert entry.data == {"host": datahub.host, "backend": "datahub"}
    assert entry.unique_id == f"datahub-{datahub.host}"
    assert entry.runtime_data.backend == "datahub"
    await wait_for(lambda: entry.runtime_data.connected, what="datahub feed")

    registry = er.async_get(hass)
    ids = {e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    # every v1 entity id survives, including the old ..._datahub_link (docs/upgrading.md)
    assert ids == set(V1_KEYS.values()), ids ^ set(V1_KEYS.values())
    assert st(hass, "binary_sensor.autopilot_remote_datahub_link") == "on"
    assert st(hass, SWITCH) == "off"


async def test_migrated_entry_blocks_a_duplicate_datahub_entry(hass: HomeAssistant, datahub) -> None:
    from homeassistant.config_entries import SOURCE_USER
    from homeassistant.data_entry_flow import FlowResultType

    entry = v1_entry(datahub)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"backend": "datahub"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": datahub.host, "name": "Autopilot remote"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_future_version_entry_is_refused(hass: HomeAssistant, datahub) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=3, title="x", data={"host": datahub.host},
                            unique_id="x")
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_signalk_added_next_to_a_migrated_v1_entry_gets_suffixed_ids(
    hass: HomeAssistant, datahub, boat
) -> None:
    """Observation: the upgrade path 'keep the v1 entry, add Signal K with the default name'.

    The v1 entry keeps the documented ids; the new Signal K entry gets *_2 ids
    (except the data link and pilot state ids, which v1 never used). The
    README/example dashboards therefore keep driving the legacy DataHub entry
    until it is removed or the Signal K entry is renamed.
    """
    legacy = v1_entry(datahub)
    legacy.add_to_hass(hass)
    seed_v1_registry(hass, legacy)
    assert await hass.config_entries.async_setup(legacy.entry_id)
    await hass.async_block_till_done()

    entry = await setup_sk(hass, boat)
    registry = er.async_get(hass)
    sk_ids = {e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    legacy_ids = {e.entity_id for e in er.async_entries_for_config_entry(registry, legacy.entry_id)}

    assert "switch.autopilot_remote_steering" in legacy_ids
    assert "switch.autopilot_remote_steering_2" in sk_ids
    assert "button.autopilot_remote_starboard_10_2" in sk_ids
    assert "number.autopilot_remote_target_heading_2" in sk_ids
    # 10 of the 13 documented ids belong to the legacy entry in this layout; only
    # the three ids v1 never had land on the Signal K entry unsuffixed.
    assert len(README_ENTITY_IDS & legacy_ids) == 10
    assert README_ENTITY_IDS & sk_ids == {
        "binary_sensor.autopilot_remote_data_link",
        "sensor.autopilot_remote_pilot_state",
        "button.autopilot_remote_standby",
    }
