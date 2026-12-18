"""Config flow (backend choice, Signal K step, DataHub step, reconfigure) and options flow."""

from __future__ import annotations

import json

import pytest
from aiohttp import web
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from ha_plugin import MockConfigEntry

from fake_signalk import Boat
from helpers import DOMAIN, REPO, setup_sk, sk_entry, wait_for, settle

SECURED = {"ha": {"password": "s3cret", "type": "readwrite"}}


def sk_input(boat, **over):
    data = {
        "host": boat.sk.host,
        # the frontend NumberSelector hands back a float
        "port": float(boat.sk.port),
        "username": "",
        "password": "",
        "ssl": False,
        "name": "Autopilot remote",
    }
    data.update(over)
    return data


async def choose(hass: HomeAssistant, backend: str):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert list(result["data_schema"].schema) == ["backend"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"backend": backend}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == backend
    assert not result.get("errors")
    return result


async def connected(result) -> None:
    """Let the entry a flow has just created finish connecting.

    The engine connects in a background task of its own, which
    ``async_block_till_done`` does not wait for. A test that ends without this
    hands the teardown a client in the middle of its handshakes, with the fake
    server shutting down under it.
    """
    await wait_for(lambda: result["result"].runtime_data.connected, what="connected")


async def test_user_step_defaults_to_signalk(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    key = next(iter(result["data_schema"].schema))
    assert key.default() == "signalk"
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_signalk_step_success_creates_and_loads_entry(hass: HomeAssistant, boat) -> None:
    result = await choose(hass, "signalk")
    schema_keys = [str(k) for k in result["data_schema"].schema]
    assert schema_keys == ["host", "port", "username", "password", "ssl", "verify_ssl", "name"]
    # verify_ssl is an optional checkbox that defaults to on
    verify_key = next(k for k in result["data_schema"].schema if str(k) == "verify_ssl")
    assert verify_key.default() is True
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, host=f"  {boat.sk.host} ")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Autopilot remote"
    assert result["data"] == {
        "backend": "signalk",
        "host": boat.sk.host,
        "port": boat.sk.port,
        "ssl": False,
        "verify_ssl": True,
        "username": "",
        "password": "",
    }
    assert isinstance(result["data"]["port"], int)
    entry = result["result"]
    assert entry.unique_id == f"signalk-{boat.sk.host}:{boat.sk.port}"
    assert entry.version == 2
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    await wait_for(lambda: entry.runtime_data.connected, what="connected")
    # The flow only reads: nothing is ever PUT during setup
    assert boat.sk.put_log == []
    assert [e["path"] for e in boat.sk.http_log][0] == "/signalk"
    assert {e["method"] for e in boat.sk.http_log} == {"GET"}
    # checks in order: discovery, login status, plugin presence
    assert [e["path"] for e in boat.sk.http_log][:3] == [
        "/signalk", "/skServer/loginStatus", "/signalk/v2/features",
    ]


async def test_signalk_step_cannot_connect(hass: HomeAssistant, boat) -> None:
    result = await choose(hass, "signalk")
    data = sk_input(boat)
    await boat.sk.stop()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "signalk"
    assert result["errors"] == {"base": "cannot_connect"}
    # the form can be resubmitted once the server is back
    await boat.sk.start(port=data["port"].__int__())
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await connected(result)


async def test_signalk_step_http_error_is_cannot_connect(hass: HomeAssistant, boat) -> None:
    async def hook(request: web.Request):
        if request.path == "/signalk":
            return web.Response(status=503, text="starting")
        return None

    boat.sk.http_hook = hook
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sk_input(boat))
    assert result["errors"] == {"base": "cannot_connect"}
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_signalk_step_not_signalk(hass: HomeAssistant, boat) -> None:
    async def hook(request: web.Request):
        if request.path == "/signalk":
            return web.json_response({"hello": "world"})
        return None

    boat.sk.http_hook = hook
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sk_input(boat))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "not_signalk"}
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_signalk_step_html_server_is_rejected(hass: HomeAssistant, boat) -> None:
    """A web server that answers 200 with HTML (router/NAS admin page) is rejected.

    Observation, not asserted as a defect: the error shown is 'cannot_connect'
    rather than the dedicated 'not_signalk', because resp.json() raises
    ContentTypeError (an aiohttp.ClientError) for text/html.
    """
    async def hook(request: web.Request):
        if request.path == "/signalk":
            return web.Response(text="<html><body>router admin</body></html>",
                                content_type="text/html")
        return None

    boat.sk.http_hook = hook
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sk_input(boat))
    assert result["errors"] == {"base": "cannot_connect"}, result["errors"]
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_signalk_step_invalid_auth_then_success(hass: HomeAssistant, boat) -> None:
    boat.sk.enable_security(users={"ha": {"password": "s3cret", "type": "readwrite"}})
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, username="ha", password="wrong")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, username=" ha ", password="s3cret")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["username"] == "ha"
    assert result["data"]["password"] == "s3cret"
    await hass.async_block_till_done()
    entry = result["result"]
    await wait_for(lambda: entry.runtime_data.connected, what="connected")
    assert [r["ok"] for r in boat.sk.login_log][:2] == [False, True]


async def test_signalk_step_duplicate_aborts(hass: HomeAssistant, boat) -> None:
    await setup_sk(hass, boat)
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sk_input(boat))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_signalk_step_username_given_but_security_disabled(hass: HomeAssistant, boat) -> None:
    """Security off: the server has no login route (404). Accept, keep the credentials.

    They are used from the day security is switched on.
    """
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, username="ha", password="x")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["username"] == "ha"
    assert result["data"]["password"] == "x"
    logins = [e["status"] for e in boat.sk.http_log if e["path"].endswith("/auth/login")]
    assert logins[0] == 404
    await hass.async_block_till_done()
    entry = result["result"]
    await wait_for(lambda: entry.runtime_data.connected, what="connected")
    assert entry.runtime_data.auth_error is None
    assert entry.runtime_data.state_snapshot()["authenticated"] is False


async def test_signalk_step_secured_server_without_credentials_is_rejected(
    hass: HomeAssistant, boat
) -> None:
    """Security ON, no read-only access, user leaves the username empty.

    Such an entry can never work: the stream delivers nothing and every
    command is refused (see test_06). The flow says so instead of creating it.
    """
    boat.sk.enable_security(users=SECURED)
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sk_input(boat))
    assert result["type"] is FlowResultType.FORM, "entry was created without credentials"
    assert result["errors"] == {"base": "auth_required"}
    assert boat.sk.login_log == [], "no login is attempted without a username"
    # ... and with the credentials the same form goes through
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, username="ha", password="s3cret")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await connected(result)


async def test_signalk_step_secured_readonly_server_without_credentials_is_rejected(
    hass: HomeAssistant, boat
) -> None:
    """Security ON with "Allow Readonly Access": still needs a login to command."""
    boat.sk.enable_security(allow_readonly=True, users=SECURED)
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sk_input(boat))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "auth_required"}
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_signalk_step_read_only_user_is_rejected(hass: HomeAssistant, boat) -> None:
    """A user that can log in but may not write could never command the pilot."""
    boat.sk.enable_security(users={
        "viewer": {"password": "v", "type": "readonly"},
        "ha": {"password": "s3cret", "type": "readwrite"},
        "boss": {"password": "b", "type": "admin"},
    })
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, username="viewer", password="v")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "read_only_user"}
    # the level was read with the token in the Authorization header
    status_calls = [e for e in boat.sk.http_log if e["path"] == "/skServer/loginStatus"]
    assert status_calls[-1]["auth"].startswith("JWT fake-jwt.")
    # readwrite and admin users are accepted
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, username="boss", password="b")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await connected(result)


async def test_signalk_step_sends_no_cookies(hass: HomeAssistant, boat) -> None:
    """The flow's session keeps no cookies.

    Signal K sets a JAUTHENTICATION cookie at login and prefers it over the
    Authorization header: a kept cookie would decide who later requests are.
    """
    boat.sk.enable_security(users={
        "viewer": {"password": "v", "type": "readonly"},
        "ha": {"password": "s3cret", "type": "readwrite"},
    })
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, username="viewer", password="v")
    )
    assert result["errors"] == {"base": "read_only_user"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, username="ha", password="s3cret")
    )
    # with a kept cookie the second attempt would still be "viewer"
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    await wait_for(lambda: entry.runtime_data.connected, what="connected")
    assert [e["cookie"] for e in boat.sk.http_log if e["cookie"]] == []


async def test_signalk_step_plugin_missing(hass: HomeAssistant, bare_server) -> None:
    """A Signal K server without signalk-autopilot cannot steer anything."""
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(bare_server)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "plugin_missing"}
    # installed but disabled is as good as missing
    bare_server.sk.plugins["autopilot"] = {
        "name": "Autopilot Control", "version": "2.6.0", "enabled": False,
    }
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(bare_server)
    )
    assert result["errors"] == {"base": "plugin_missing"}
    # another plugin does not count
    bare_server.sk.plugins["sk-to-nmea0183"] = {
        "name": "Convert Signal K to NMEA0183", "version": "1.11.0", "enabled": True,
    }
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(bare_server)
    )
    assert result["errors"] == {"base": "plugin_missing"}
    # enabled: the same form goes through
    bare_server.sk.plugins["autopilot"]["enabled"] = True
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(bare_server)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await connected(result)


async def test_signalk_step_plugin_check_only_rejects_a_definitive_no(
    hass: HomeAssistant, bare_server
) -> None:
    """If the server cannot say which plugins it runs, the flow does not guess."""
    # an older server without /signalk/v2/features: 404
    bare_server.sk.features_supported = False
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(bare_server)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    # ... or one that answers without a plugin list, or with an error
    bare_server.sk.features_supported = True
    for answer in (
        web.json_response({"apis": ["autopilot"]}),
        web.json_response({"apis": [], "plugins": "none"}),
        web.json_response(["autopilot"]),
        web.Response(status=500, text="boom"),
        web.Response(text="<html>", content_type="text/html"),
    ):
        async def hook(request: web.Request, answer=answer):
            if request.path == "/signalk/v2/features":
                return answer
            return None

        bare_server.sk.http_hook = hook
        result = await choose(hass, "signalk")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], sk_input(bare_server)
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY, answer
        await hass.async_block_till_done()
        assert await hass.config_entries.async_remove(result["result"].entry_id)
        await hass.async_block_till_done()


async def test_signalk_step_verify_ssl_is_stored(hass: HomeAssistant, boat) -> None:
    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, verify_ssl=False)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["verify_ssl"] is False
    await hass.async_block_till_done()
    assert result["result"].runtime_data.verify_ssl is False
    await connected(result)


async def test_signalk_step_name_in_use(hass: HomeAssistant, boat, datahub) -> None:
    """A second entry with the same name would silently get `_2` entity ids.

    The documented ids (README, dashboard, example automations) would then keep
    pointing at the first entry: for an upgrader, the legacy DataHub one.
    """
    legacy = MockConfigEntry(domain=DOMAIN, version=2, title="Autopilot remote",
                             unique_id="datahub-127.0.0.1",
                             data={"backend": "datahub", "host": "127.0.0.1"})
    legacy.add_to_hass(hass)
    assert await hass.config_entries.async_setup(legacy.entry_id)
    await hass.async_block_till_done()

    result = await choose(hass, "signalk")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sk_input(boat))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "name_in_use"}
    assert boat.sk.http_log == [], "the name is checked before the server is contacted"
    # names that produce the same entity ids count as the same name
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, name=" autopilot  REMOTE ")
    )
    assert result["errors"] == {"base": "name_in_use"}
    # another name is fine, and gets the ids its name says
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], sk_input(boat, name="Pilot")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Pilot"
    await hass.async_block_till_done()
    assert hass.states.get("switch.pilot_steering") is not None
    assert hass.states.get("switch.autopilot_remote_steering_2") is None
    await connected(result)


async def test_datahub_step_name_in_use(hass: HomeAssistant, boat, datahub) -> None:
    await setup_sk(hass, boat)
    result = await choose(hass, "datahub")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "name": "Autopilot remote"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "name_in_use"}
    assert datahub.connections == 0, "the name is checked before the DataHub is contacted"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "name": "Legacy remote"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    await wait_for(lambda: entry.runtime_data.connected, what="datahub connected")
    assert hass.states.get("switch.legacy_remote_steering") is not None


# --------------------------------------------------------------------------- reconfigure


async def start_reconfigure(hass: HomeAssistant, entry):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )


def reconfigure_input(boat, **over):
    data = {
        "host": boat.sk.host,
        "port": float(boat.sk.port),
        "username": "",
        "password": "",
        "ssl": False,
        "verify_ssl": True,
    }
    data.update(over)
    return data


async def test_reconfigure_adds_credentials_and_reloads(hass: HomeAssistant, boat) -> None:
    """The owner switches Signal K security on: add the login without re-adding the entry."""
    entry = await setup_sk(hass, boat)
    engine_before = entry.runtime_data
    entity_ids_before = sorted(s.entity_id for s in hass.states.async_all())
    boat.sk.enable_security(users=SECURED)

    result = await start_reconfigure(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    keys = [str(k) for k in result["data_schema"].schema]
    assert keys == ["host", "port", "username", "password", "ssl", "verify_ssl"]
    # the form is pre-filled with the entry's current settings
    suggested = {str(k): (k.description or {}).get("suggested_value")
                 for k in result["data_schema"].schema}
    assert suggested["host"] == boat.sk.host
    assert suggested["port"] == boat.sk.port
    assert suggested["verify_ssl"] is True

    # the same checks as the first setup run before anything is saved
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(boat)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "auth_required"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(boat, username="ha", password="wrong")
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["username"] == "", "a failed check must not change the entry"
    assert entry.runtime_data is engine_before, "a failed check must not reload the entry"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(boat, username=" ha ", password="s3cret")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    await settle(hass, 0.2)
    assert entry.data["username"] == "ha"
    assert entry.data["password"] == "s3cret"
    assert entry.data["backend"] == "signalk"
    assert entry.title == "Autopilot remote"
    assert entry.state is ConfigEntryState.LOADED
    engine = entry.runtime_data
    assert engine is not engine_before, "reconfigure must reload the entry"
    await wait_for(lambda: engine.connected, what="reconnected with the login")
    assert engine.state_snapshot()["authenticated"] is True
    assert engine.auth_error is None
    # same entity ids as before: nothing was re-created under another name
    assert sorted(s.entity_id for s in hass.states.async_all()) == entity_ids_before
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert boat.sk.put_log == []


async def test_reconfigure_moves_the_entry_to_another_address(hass: HomeAssistant, boat) -> None:
    """New address: the entry follows it, with its unique id."""
    entry = await setup_sk(hass, boat)
    other = Boat()
    await other.start()
    try:
        result = await start_reconfigure(hass, entry)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], reconfigure_input(other, verify_ssl=False)
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        await settle(hass, 0.2)
        assert entry.data["port"] == other.sk.port
        assert isinstance(entry.data["port"], int)
        assert entry.data["verify_ssl"] is False
        assert entry.unique_id == f"signalk-{other.sk.host}:{other.sk.port}"
        assert entry.state is ConfigEntryState.LOADED
        engine = entry.runtime_data
        await wait_for(lambda: engine.connected, what="connected to the new address")
        await wait_for(lambda: len(other.sk.ws_clients) == 1, what="socket on the new server")
        await wait_for(lambda: len(boat.sk.ws_clients) == 0, what="old socket closed")
        assert engine.port == other.sk.port
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        await other.stop()


async def test_reconfigure_unreachable_server_changes_nothing(hass: HomeAssistant, boat) -> None:
    entry = await setup_sk(hass, boat)
    engine_before = entry.runtime_data
    data_before = dict(entry.data)
    result = await start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(boat, port=1.0)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "cannot_connect"}
    assert dict(entry.data) == data_before
    assert entry.runtime_data is engine_before
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_reconfigure_to_an_address_another_entry_has_aborts(hass: HomeAssistant, boat) -> None:
    entry = await setup_sk(hass, boat)
    other = Boat()
    await other.start()
    try:
        second = sk_entry(other, title="Second remote")
        second.add_to_hass(hass)
        assert await hass.config_entries.async_setup(second.entry_id)
        await hass.async_block_till_done()
        result = await start_reconfigure(hass, second)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], reconfigure_input(boat)
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"
        assert second.data["port"] == other.sk.port
        assert entry.data["port"] == boat.sk.port
    finally:
        assert await hass.config_entries.async_unload(second.entry_id)
        await hass.async_block_till_done()
        await other.stop()


@pytest.mark.parametrize("unchanged", [True, False])
async def test_reconfigure_reloads_exactly_once(hass: HomeAssistant, boat, unchanged: bool) -> None:
    """Saving reloads the entry once: whether or not anything changed.

    unchanged=False: an entry made by v2.0.0 has no verify_ssl key yet, so
    saving the same form changes its data and the update listener reloads it.
    unchanged=True: nothing changes, no listener runs, the flow reloads it
    (the owner pressed Submit to re-try the connection).
    """
    entry = await setup_sk(hass, boat, **({"verify_ssl": True} if unchanged else {}))
    engine_before = entry.runtime_data
    data_before = dict(entry.data)
    connects_before = len(boat.sk.ws_connect_log)
    result = await start_reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], reconfigure_input(boat)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    await settle(hass, 0.3)
    assert entry.state is ConfigEntryState.LOADED
    engine = entry.runtime_data
    assert engine is not engine_before
    await wait_for(lambda: engine.connected, what="reconnected")
    await settle(hass, 0.3)
    assert len(boat.sk.ws_connect_log) == connects_before + 1, "reloaded exactly once"
    assert (dict(entry.data) == data_before) is unchanged
    assert entry.data["verify_ssl"] is True


async def test_reconfigure_is_for_signalk_entries_only(hass: HomeAssistant, datahub) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Autopilot remote",
                            unique_id="datahub-127.0.0.1",
                            data={"backend": "datahub", "host": "127.0.0.1"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await start_reconfigure(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_signalk_only"


async def test_datahub_step_success(hass: HomeAssistant, datahub) -> None:
    result = await choose(hass, "datahub")
    assert [str(k) for k in result["data_schema"].schema] == ["host", "name"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": " 127.0.0.1 ", "name": "Legacy remote"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Legacy remote"
    assert result["data"] == {"backend": "datahub", "host": "127.0.0.1"}
    entry = result["result"]
    assert entry.unique_id == "datahub-127.0.0.1"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    await wait_for(lambda: entry.runtime_data.connected, what="datahub connected")


async def test_datahub_step_cannot_connect_and_duplicate(hass: HomeAssistant, datahub) -> None:
    port = datahub.tcp_port
    await datahub.stop()
    result = await choose(hass, "datahub")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "name": "Autopilot remote"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    hass.config_entries.flow.async_abort(result["flow_id"])

    existing = MockConfigEntry(domain=DOMAIN, version=2, unique_id="datahub-127.0.0.1",
                               data={"backend": "datahub", "host": "127.0.0.1"})
    existing.add_to_hass(hass)
    result = await choose(hass, "datahub")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "name": "Autopilot remote"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert port


async def test_options_flow_signalk_aborts_with_translated_reason(hass: HomeAssistant, boat) -> None:
    entry = await setup_sk(hass, boat)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_options_signalk"
    # the text tells the owner where the connection settings are changed
    strings = json.loads(
        (REPO / "custom_components" / DOMAIN / "strings.json").read_text(encoding="utf-8")
    )
    assert "Reconfigure" in strings["options"]["abort"]["no_options_signalk"]


async def test_options_flow_datahub_saves_and_reloads(hass: HomeAssistant, datahub) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=2, title="Autopilot remote",
                            unique_id="datahub-127.0.0.1",
                            data={"backend": "datahub", "host": "127.0.0.1"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    engine_before = entry.runtime_data
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    keys = [str(k) for k in result["data_schema"].schema]
    assert keys == [
        "ramp_rate", "max_runtime", "gps_stale_timeout", "waypoint_distance",
        "magnetic_variation", "cog_fallback", "cog_min_sog", "udp_port", "tcp_port",
    ]
    user_input = {
        "ramp_rate": 2.0, "max_runtime": 30.0, "gps_stale_timeout": 15.0,
        "waypoint_distance": 2.5, "magnetic_variation": -13.5, "cog_fallback": False,
        "cog_min_sog": 1.5, "udp_port": float(datahub.udp_port),
        "tcp_port": float(datahub.tcp_port),
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await settle(hass, 0.2)
    assert entry.options == user_input
    assert entry.state is ConfigEntryState.LOADED
    engine = entry.runtime_data
    assert engine is not engine_before, "options change must reload the entry"
    assert engine.ramp_rate == 2.0
    assert engine.max_runtime == 30 * 60
    assert engine.udp_port == datahub.udp_port and isinstance(engine.udp_port, int)
