"""Diagnostics download + redaction, translations, service descriptions, manifest."""

from __future__ import annotations

import json

import voluptuous as vol
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, translation
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component

from helpers import (
    BOAT_HEADING, DOC_FILES, DOCS, DOMAIN, LINK, LOCKED, NUMBER, PILOT_STATE, PORT_1, PORT_10,
    REPO, RUDDER, SOG, STANDBY, STBD_1, STBD_10, SWITCH, doc_text, in_auto, setup_sk, wait_for,
)

USERS = {"ha": {"password": "s3cret-pw", "type": "readwrite"}}
COMPONENT = REPO / "custom_components" / DOMAIN


async def test_diagnostics_download_over_http_is_redacted(hass: HomeAssistant, boat,
                                                         hass_client) -> None:
    """The real 'Download diagnostics' endpoint, with credentials configured."""
    boat.sk.enable_security(users=USERS)
    in_auto(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret-pw")
    token = boat.sk.login_log[0]["token"]
    assert await async_setup_component(hass, "diagnostics", {})
    await hass.async_block_till_done()

    client = await hass_client()
    resp = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert resp.status == 200
    text = await resp.text()
    payload = json.loads(text)["data"]

    assert "s3cret-pw" not in text
    assert token not in text
    assert payload["entry"]["data"]["password"] == "**REDACTED**"
    assert payload["entry"]["data"]["username"] == "**REDACTED**"
    assert payload["entry"]["data"]["host"] == boat.sk.host
    assert payload["entry"]["data"]["backend"] == "signalk"
    engine = payload["engine"]
    assert engine["backend"] == "signalk"
    assert engine["connected"] is True and engine["authenticated"] is True
    assert engine["pilot_live"] is True
    assert engine["auth_error"] is None and engine["write_access"] is True
    # no command has been answered yet, or the last one could be withdrawn
    assert engine["late_delivery_protection"] in (None, True)
    assert engine["server_clock_known"] is True
    assert engine["pilot_state"] == "auto" and engine["engaged"] is True
    assert round(engine["target"]) == 100 and round(engine["boat_heading"]) == 100
    # how old each mirrored value is: what a support request needs first
    assert set(engine["age_s"]) == {"pilot_state", "target", "boat_heading", "sog", "rudder"}
    # (this pilot has no rudder reference: nothing was ever received for it)
    assert engine["age_s"].pop("rudder") is None and engine["rudder"] is None
    assert all(0 <= age < 5 for age in engine["age_s"].values()), engine["age_s"]
    # position never appears in the integration's part of the dump
    assert not {"lat", "lon", "latitude", "longitude"} & set(engine)
    assert set(payload) == {"entry", "engine"}


async def test_diagnostics_before_any_data(hass: HomeAssistant, bare_server, hass_client) -> None:
    entry = await setup_sk(hass, bare_server)
    assert await async_setup_component(hass, "diagnostics", {})
    client = await hass_client()
    resp = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert resp.status == 200
    engine = (await resp.json())["data"]["engine"]
    assert engine == {
        "backend": "signalk", "connected": True, "pilot_live": False, "pilot_state": None,
        "engaged": False, "target": None, "boat_heading": None, "sog_kn": None, "rudder": None,
        "authenticated": False, "auth_error": None, "write_access": True,
        "late_delivery_protection": None, "server_clock_known": True,
        "age_s": {"pilot_state": None, "target": None, "boat_heading": None, "sog": None,
                  "rudder": None},
    }


async def test_diagnostics_show_why_the_link_is_down(hass: HomeAssistant, boat,
                                                     hass_client) -> None:
    boat.sk.enable_security(users=USERS)
    entry = await setup_sk(hass, boat, username="ha", password="wrong", wait_connected=False)
    # The sign-in runs in the engine's own background task: until Signal K has
    # answered it, there is no refusal for the diagnostics to show.
    await wait_for(lambda: entry.runtime_data.auth_error is not None,
                   what="the refused sign-in recorded")
    assert await async_setup_component(hass, "diagnostics", {})
    client = await hass_client()
    resp = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert resp.status == 200
    text = await resp.text()
    engine = json.loads(text)["data"]["engine"]
    assert engine["connected"] is False and engine["pilot_live"] is False
    assert engine["auth_error"] == "Signal K rejected the username/password"
    assert "wrong" not in text.replace("Signal K rejected the username/password", "")


async def test_translations_cover_everything_the_code_uses(hass: HomeAssistant, boat) -> None:
    await setup_sk(hass, boat)
    tr = {}
    for category in ("config", "options", "selector", "entity", "services"):
        tr.update(await translation.async_get_translations(hass, "en", category, [DOMAIN]))
    base = f"component.{DOMAIN}"

    # config flow: every step, error and abort the code can produce
    for step in ("user", "signalk", "datahub", "reconfigure"):
        assert f"{base}.config.step.{step}.title" in tr, step
    for field in ("host", "port", "username", "password", "ssl", "verify_ssl", "name"):
        assert f"{base}.config.step.signalk.data.{field}" in tr, field
    for field in ("host", "port", "username", "password", "ssl", "verify_ssl"):
        assert f"{base}.config.step.reconfigure.data.{field}" in tr, field
    for field in ("host", "name"):
        assert f"{base}.config.step.datahub.data.{field}" in tr, field
    for error in ("cannot_connect", "not_signalk", "invalid_auth", "auth_required",
                  "read_only_user", "plugin_missing", "name_in_use"):
        assert f"{base}.config.error.{error}" in tr, error
    for abort in ("already_configured", "reconfigure_successful", "reconfigure_signalk_only",
                  "reconfigure_failed"):
        assert f"{base}.config.abort.{abort}" in tr, abort
    assert "Reconfigure" in tr[f"{base}.options.abort.no_options_signalk"]
    for option in ("signalk", "datahub"):
        assert f"{base}.selector.backend.options.{option}" in tr

    # every entity has a translated name, and the enum sensor every state
    registry = er.async_get(hass)
    for ent in registry.entities.values():
        if ent.platform != DOMAIN:
            continue
        key = f"{base}.entity.{ent.domain}.{ent.translation_key}.name"
        assert key in tr, key
    for state in ("standby", "auto", "wind", "route"):
        assert f"{base}.entity.sensor.pilot_state.state.{state}" in tr

    # every registered service is described, down to each field
    schemas = hass.services.async_services()[DOMAIN]
    for service in schemas:
        assert f"{base}.services.{service}.name" in tr, service
        assert f"{base}.services.{service}.description" in tr, service
        for field in schemas[service].schema.schema:
            assert f"{base}.services.{service}.fields.{field}.name" in tr, (service, field)
            assert f"{base}.services.{service}.fields.{field}.description" in tr, (service, field)


def _keys(node, prefix="") -> set[str]:
    if not isinstance(node, dict):
        return {prefix}
    return set().union(*(_keys(v, f"{prefix}.{k}") for k, v in node.items())) if node else set()


def test_strings_and_english_translation_are_the_same_file() -> None:
    """A custom integration ships translations/en.json; strings.json is its source."""
    strings = json.loads((COMPONENT / "strings.json").read_text())
    english = json.loads((COMPONENT / "translations" / "en.json").read_text())
    assert _keys(strings) == _keys(english)
    assert strings == english


def test_wording_claims_only_what_is_known() -> None:
    """Text a user reads before the first trial must not promise what nobody has seen.

    On a real pilot only the dockside steps of the checklist have been run
    (README, Field status). The setup dialog says what the backend does and
    nothing about prompts; the advance-waypoint service names the command it
    sends and when it is accepted, not an effect on the p70 that is
    unverified; the plugin is described the way the Signal K Appstore and the
    plugin configuration really list it; and the module docstring states the
    field status as it is.
    """
    strings = json.loads((COMPONENT / "strings.json").read_text())
    readme = doc_text(REPO / "README.md")
    setup = doc_text(DOCS / "setup.md")
    intro = strings["config"]["step"]["user"]["description"]
    assert "prompt" not in intro.lower()
    assert "sends Raymarine key commands to the pilot over NMEA 2000" in intro
    assert "signalk-autopilot plugin" in intro
    # where the plugin is really found: by searching the Appstore for "autopilot",
    # under its package name and its listed name, and under "Autopilot Control"
    # in the plugin configuration. The README (Quick start, step 2) and the
    # setup page say it the same way.
    missing = strings["config"]["error"]["plugin_missing"]
    for text in (missing, readme, setup):
        assert 'search for "autopilot"' in text, text[:200]
        assert 'listed as "Signal K autopilot"' in text, text[:200]
        assert 'Server → Plugin Config → "Autopilot Control"' in text, text[:200]
    assert "the package is @signalk/signalk-autopilot" in missing
    assert "the package is `@signalk/signalk-autopilot`" in readme
    assert "the package is `@signalk/signalk-autopilot`" in setup
    assert "Appstore: @signalk" not in missing
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    for text in (services["advance_waypoint"]["description"],
                 strings["services"]["advance_waypoint"]["description"]):
        assert 'Sends the Raymarine "advance waypoint" command' in text, text
        assert "only while the pilot is live in Track mode" in text, text
        assert "TRACK again" not in text and "onfirm" not in text, text
        assert "plugin's" not in text, text
    # the module docstring states the field status as it is: no prompt was seen
    # at the dock, on one boat; nothing has been tried under way
    docstring = " ".join((COMPONENT / "__init__.py").read_text().split('"""')[1].split())
    assert "Prompt-free" not in docstring
    assert "not yet confirmed on a real pilot" not in docstring
    assert "At the dock, on one boat with v2.1.0" in docstring
    assert "not yet tried under way" in docstring


def test_readme_quotes_the_errors_as_the_code_words_them() -> None:
    """The troubleshooting page is searched for the text on the screen: it must match.

    The documentation is README.md plus docs/*.md. The error texts are pinned
    to the page a reader searches, docs/troubleshooting.md.
    """
    from custom_components.datahub_autopilot import signalk

    readme = doc_text(REPO / "README.md")
    troubleshooting = doc_text(DOCS / "troubleshooting.md")

    def given_up(reason: str, *, standby: bool = False, reset: bool = True,
                 unsent: bool = False) -> str:
        put = signalk._PutCall(standby=standby)
        put.withdrawn, put.reset, put.unsent = reason, reset, unsent
        return signalk.SignalKEngine._withdrawn_message(put)

    assert signalk.HTTP_TIMEOUT == 10.0 and signalk.KEYPRESS_TIMEOUT == 5.0
    lagging = signalk.PLUGIN_STATE_REFUSALS[signalk.PATH_ADJUST]
    for text in (
        signalk.MSG_STATE_UNKNOWN,
        signalk.MSG_NO_HANDLER,
        signalk.MSG_BUSY,
        signalk.MSG_ABORTED,
        signalk.MSG_STANDBY_IN_PROGRESS,
        given_up("timeout"),
        given_up("timeout", standby=True),
        given_up("disengage"),
        # given up while still waiting for a connection: nothing was written
        given_up("timeout", reset=False, unsent=True),
        given_up("timeout", standby=True, reset=False, unsent=True),
        # stopped by a disengage where the connection cannot be reset
        given_up("disengage", reset=False),
        # a key ended by a disengage
        signalk.MSG_STREAM_CLOSED,
        # (worded by the engine exactly so: test_13_refusals.py)
        f"Autopilot command failed: {lagging} (refused twice; pilot state reads 'auto')",
        "Pilot is in 'auto' — advancing a waypoint needs Track mode",
    ):
        assert f'*"{text}"*' in troubleshooting, text
    # the other three refusals, and a timeout whose connection could not be reset,
    # are quoted by their distinguishing part
    for refusal in signalk.PLUGIN_STATE_REFUSALS.values():
        assert refusal.removeprefix("Autopilot ") in troubleshooting, refusal
    ending = "the command may or may not have reached the pilot"
    assert given_up("timeout", reset=False).endswith(ending)
    assert f'*"…{ending}"*' in troubleshooting
    assert given_up("disengage", reset=False, unsent=True) == signalk.MSG_ABORTED
    # "Standby was sent but is NOT confirmed: … check the p70" matches two different
    # failures. The row that explains the pilot's silence must send the reader on
    # when the part in between says that Signal K itself did not answer.
    standby_row = next(line for line in (DOCS / "troubleshooting.md").read_text().splitlines()
                       if line.startswith('| *"Standby was sent but is NOT confirmed: … check'))
    assert '*"Signal K gave no answer within 10 s (timed out); …"*' in standby_row
    assert given_up("timeout", standby=True).startswith(
        "Standby was sent but is NOT confirmed: Signal K gave no answer within 10 s (timed out); "
    )
    # The answer to a Standby that went out to a silent pilot. The README quotes
    # it twice, as what was seen on a real pilot (Field status) and as what
    # step 6 of the checklist expects; the reference gives it for `disengage`.
    silent = signalk.SignalKEngine._standby_unconfirmed(None, blind=True)
    status = readme.split("## Field status")[1].split('<a name="safety">')[0]
    checklist = readme.split("## Commissioning checklist")[1].split(
        "## If something looks wrong")[0]
    for where in (status, checklist, doc_text(DOCS / "reference.md")):
        assert f'*"{silent}"*' in where, silent
    # a reset connection discards what Home Assistant had not delivered yet, no more.
    # Measured on a real server: an Auto and a Standby that had left Home Assistant
    # were carried out 20 s after both had been reported as failed. So neither the
    # documentation nor an error text may say that a command given up on cannot arrive.
    said = [*(doc_text(page) for page in DOC_FILES),
            given_up("timeout"), given_up("timeout", standby=True), given_up("disengage"),
            (COMPONENT / "strings.json").read_text(), (COMPONENT / "services.yaml").read_text()]
    assert len(DOC_FILES) >= 7, DOC_FILES      # README.md and the six pages of docs/
    for claim in ("cannot arrive later", "cannot arrive after", "will not be delivered late",
                  "not left to arrive", "will not arrive late", "cannot be delivered late"):
        for text in said:
            assert claim not in text, claim
    assert "nothing still queued on the Home Assistant side is delivered" in troubleshooting
    assert "cannot be recalled" in troubleshooting
    assert "cannot be recalled" in readme
    for text in (given_up("timeout"), given_up("timeout", standby=True), given_up("disengage")):
        assert "nothing still queued on the Home Assistant side will be delivered" in text
        assert "what had already left it may still be carried out, even late" in text


def test_config_flow_strings_match_the_code() -> None:
    """Every error / abort key the flow can return has a string, and none is left over."""
    import re

    source = (COMPONENT / "config_flow.py").read_text()
    strings = json.loads((COMPONENT / "strings.json").read_text())
    used_aborts = set(re.findall(r'async_abort\(\s*reason="([a-z_]+)"', source))
    assert used_aborts and used_aborts <= (
        set(strings["config"]["abort"]) | set(strings["options"]["abort"])
    ), used_aborts
    used_errors = set(re.findall(r'"(cannot_connect|not_signalk|invalid_auth|auth_required|'
                                 r'read_only_user|plugin_missing|name_in_use)"', source))
    assert used_errors == set(strings["config"]["error"]), used_errors


async def test_friendly_names(hass: HomeAssistant, boat) -> None:
    in_auto(boat)
    await setup_sk(hass, boat)
    names = {eid: hass.states.get(eid).attributes["friendly_name"] for eid in (
        SWITCH, PORT_10, PORT_1, STBD_1, STBD_10, STANDBY, LOCKED, PILOT_STATE, BOAT_HEADING,
        SOG, RUDDER, LINK, NUMBER)}
    assert names == {
        SWITCH: "Autopilot remote Steering",
        STANDBY: "Autopilot remote Standby",
        PORT_10: "Autopilot remote Port 10",
        PORT_1: "Autopilot remote Port 1",
        STBD_1: "Autopilot remote Starboard 1",
        STBD_10: "Autopilot remote Starboard 10",
        LOCKED: "Autopilot remote Locked heading",
        PILOT_STATE: "Autopilot remote Pilot state",
        BOAT_HEADING: "Autopilot remote Boat heading",
        SOG: "Autopilot remote Speed over ground",
        RUDDER: "Autopilot remote Rudder angle",
        LINK: "Autopilot remote Data link",
        NUMBER: "Autopilot remote Target heading",
    }, names


async def test_service_descriptions_load(hass: HomeAssistant, boat) -> None:
    """services.yaml parses and describes exactly the registered services."""
    await setup_sk(hass, boat)
    descriptions = (await async_get_all_descriptions(hass))[DOMAIN]
    assert set(descriptions) == {
        "engage", "disengage", "set_heading", "adjust_heading", "tack", "advance_waypoint",
    }
    assert set(descriptions["engage"]["fields"]) == {"config_entry_id"}
    assert set(descriptions["disengage"]["fields"]) == {"config_entry_id"}
    assert set(descriptions["advance_waypoint"]["fields"]) == {"config_entry_id"}
    assert set(descriptions["set_heading"]["fields"]) == {"heading", "config_entry_id"}
    assert set(descriptions["adjust_heading"]["fields"]) == {"degrees", "config_entry_id"}
    assert set(descriptions["tack"]["fields"]) == {"direction", "config_entry_id"}
    assert descriptions["tack"]["fields"]["direction"]["selector"]["select"]["options"] == [
        "port", "starboard",
    ]
    for name, desc in descriptions.items():
        assert desc.get("name") and desc.get("description"), name
        picker = desc["fields"]["config_entry_id"]
        assert picker["selector"]["config_entry"]["integration"] == DOMAIN, name
        assert not picker.get("required"), name


async def test_services_yaml_matches_the_registered_schemas(hass: HomeAssistant, boat) -> None:
    """What hassfest checks, plus what it cannot: services.yaml, the voluptuous schemas
    and the service strings describe the same fields, with the same required flags
    and the same numeric limits."""
    await setup_sk(hass, boat)
    described = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    strings = json.loads((COMPONENT / "strings.json").read_text())["services"]
    registered = hass.services.async_services()[DOMAIN]
    assert set(described) == set(registered) == set(strings)
    for name, service in registered.items():
        schema = service.schema.schema
        fields = described[name].get("fields", {})
        assert {str(key) for key in schema} == set(fields) == set(strings[name]["fields"]), name
        for key in schema:
            required = isinstance(key, vol.Required)
            assert bool(fields[str(key)].get("required")) is required, (name, str(key))
    limits = {"set_heading": ("heading", 0, 360), "adjust_heading": ("degrees", -180, 180)}
    for name, (field, low, high) in limits.items():
        selector = described[name]["fields"][field]["selector"]["number"]
        assert (selector["min"], selector["max"]) == (low, high)
        schema = registered[name].schema
        schema({field: low})
        schema({field: high})
        for outside in (low - 1, high + 1):
            try:
                schema({field: outside})
            except vol.Invalid:
                continue
            raise AssertionError(f"{name} accepts {outside}")


def test_manifest_file_is_what_hassfest_and_hacs_expect() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    assert set(manifest) == {
        "domain", "name", "codeowners", "config_flow", "dependencies", "documentation",
        "integration_type", "iot_class", "issue_tracker", "requirements", "version",
    }
    # hassfest: domain, name, then the rest in alphabetical order
    keys = list(manifest)
    assert keys[:2] == ["domain", "name"] and keys[2:] == sorted(keys[2:])
    assert manifest["domain"] == DOMAIN == COMPONENT.name
    assert manifest["version"] == "2.1.0"
    assert manifest["requirements"] == []
    assert manifest["dependencies"] == ["persistent_notification"]
    hacs = json.loads((REPO / "hacs.json").read_text())
    assert hacs["homeassistant"] == "2024.6.0"


async def test_manifest(hass: HomeAssistant) -> None:
    integration = await async_get_integration(hass, DOMAIN)
    assert integration.version is not None and str(integration.version) == "2.1.0"
    assert integration.config_flow is True
    assert integration.iot_class == "local_push"
    assert integration.requirements == []
    assert integration.is_built_in is False
    assert set(integration.platforms_exists(
        ["binary_sensor", "button", "number", "sensor", "switch", "diagnostics"]
    )) == {"binary_sensor", "button", "number", "sensor", "switch", "diagnostics"}
