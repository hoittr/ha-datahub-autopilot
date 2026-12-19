"""Diagnostics download + redaction, translations, service descriptions, manifest."""

from __future__ import annotations

import ast
import json
import re
from types import SimpleNamespace

import voluptuous as vol
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, translation
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component

from helpers import (
    BOAT_HEADING, DOC_FILES, DOCS, DOMAIN, LINK, LOCKED, NUMBER, PILOT_STATE, PORT_1, PORT_10,
    REPO, RUDDER, SK_PREFIX, SOG, STANDBY, STBD_1, STBD_10, SWITCH, doc_text, in_auto, setup_sk,
    wait_for,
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
    """Text a user reads before the first use says what the integration does, no more.

    The setup dialog says what the backend does and nothing about prompts; the
    advance-waypoint service names the command it sends and when it is
    accepted, not an effect on the p70; the plugin is described the way the
    Signal K Appstore and the plugin configuration really list it; and the
    module docstring names the two backends and what each sends, with no
    account of trials.
    """
    strings = json.loads((COMPONENT / "strings.json").read_text())
    readme = doc_text(REPO / "README.md")
    setup = doc_text(DOCS / "setup.md")
    intro = strings["config"]["step"]["user"]["description"]
    assert "prompt" not in intro.lower()
    assert "sends Raymarine key commands to the pilot over NMEA 2000" in intro
    assert "signalk-autopilot plugin" in intro
    # it names the other backend and sends the reader nowhere for it: the README
    # has no section on it any more, and no "Known issues"
    assert intro.endswith(" The DataHub Track-mode backend is legacy.")
    assert "known issues" not in intro.lower() and "readme" not in intro.lower()
    # (no text shown in Home Assistant points at a section of the README by name)
    shown = (COMPONENT / "strings.json").read_text() + (COMPONENT / "services.yaml").read_text()
    assert "known issues" not in shown.lower() and "README's" not in shown
    # where the plugin is really found: by searching the Appstore for "autopilot",
    # under its package name and its listed name, and under "Autopilot Control"
    # in the plugin configuration. The setup page (step 2) says it the same way,
    # and the README (Install, step 2) in short.
    missing = strings["config"]["error"]["plugin_missing"]
    for text in (missing, setup):
        assert 'search for "autopilot"' in text, text[:200]
        assert 'listed as "Signal K autopilot"' in text, text[:200]
        assert 'Server → Plugin Config → "Autopilot Control"' in text, text[:200]
    assert "the package is @signalk/signalk-autopilot" in missing
    assert "the package is `@signalk/signalk-autopilot`" in setup
    assert 'search for "autopilot" and install `@signalk/signalk-autopilot`' in readme
    assert "Appstore: @signalk" not in missing and "Appstore: @signalk" not in readme
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    for text in (services["advance_waypoint"]["description"],
                 strings["services"]["advance_waypoint"]["description"]):
        assert 'Sends the Raymarine "advance waypoint" command' in text, text
        assert "only while the pilot is live in Track mode" in text, text
        assert "TRACK again" not in text and "onfirm" not in text, text
        assert "plugin's" not in text, text
    # the module docstring names the two backends and what the Signal K one sends.
    # It promises nothing about prompts and gives no account of trials, and it
    # does not point at a README section that is gone. Neither does the docstring
    # of any other module.
    for module in sorted(COMPONENT.glob("*.py")):
        about = ast.get_docstring(ast.parse(module.read_text())) or ""
        assert about, module.name
        for gone in ("known issues", "readme's", "field-tested", "proven", "on the boat"):
            assert gone not in " ".join(about.lower().split()), (module.name, gone)
    docstring = " ".join((COMPONENT / "__init__.py").read_text().split('"""')[1].split())
    assert "**Signal K** (recommended)" in docstring
    assert "**DataHub Track-mode** (legacy)" in docstring
    assert ("the real Raymarine keypad/mode messages on NMEA2000: the ±1/±10 keys in Auto "
            "mode, Auto and Standby.") in docstring
    for gone in ("prompt", "at the dock", "on one boat", "not yet", "real pilot", "known issues"):
        assert gone not in docstring.lower(), gone


def _source_texts() -> tuple[list[str], list[list[str | None]]]:
    """Every string of the integration's source, docstrings apart: the plain ones
    whole, and each f-string as its literal pieces in order, None for a value."""
    plain: list[str] = []
    formatted: list[list[str | None]] = []
    for module in sorted(COMPONENT.glob("*.py")):
        tree = ast.parse(module.read_text())
        skip = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                first = node.body[0] if node.body else None
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                    skip.add(id(first.value))
            if isinstance(node, ast.JoinedStr):
                skip.update(id(value) for value in node.values)
                formatted.append([value.value if isinstance(value, ast.Constant) else None
                                  for value in node.values])
        plain += [node.value for node in ast.walk(tree)
                  if isinstance(node, ast.Constant) and isinstance(node.value, str)
                  and id(node) not in skip]
    return plain, formatted


def _fits(pieces: list[str | None], quote: str, longest: int = 40) -> bool:
    """Whether ``quote`` is part of what an f-string can produce: it starts and
    ends in the f-string's literal text, matches that text letter for letter,
    and each value in between stands for 1 to ``longest`` characters."""

    def rest(at: int, index: int) -> bool:
        if at == len(quote):
            return True
        if index == len(pieces):
            return False
        piece = pieces[index]
        if piece is None:
            return any(rest(to, index + 1)
                       for to in range(at + 1, min(at + longest, len(quote) - 1) + 1))
        size = min(len(piece), len(quote) - at)
        return quote[at:at + size] == piece[:size] and (
            at + size == len(quote) or rest(at + size, index + 1))

    for index, piece in enumerate(pieces):
        for offset in range(len(piece or "")):
            size = min(len(piece) - offset, len(quote))
            if quote[:size] == piece[offset:offset + size] and (
                    size == len(quote) or rest(size, index + 1)):
                return True
    return False


def test_docs_quote_the_errors_as_the_code_words_them() -> None:
    """The troubleshooting page is searched for the text on the screen: it must match.

    The documentation is README.md plus docs/*.md. The error texts are pinned
    to the page a reader searches, docs/troubleshooting.md. The README quotes
    none; the first-use checklist and the safety rules quote some, and those
    are held to the same texts of the code. And whatever any page quotes,
    *"…"*, is a text of the code: see the end of this test.
    """
    import custom_components.datahub_autopilot as integration
    from custom_components.datahub_autopilot import const, signalk

    troubleshooting = doc_text(DOCS / "troubleshooting.md")
    checklist = doc_text(DOCS / "checklist.md")
    safety = doc_text(DOCS / "safety.md")
    reference = doc_text(DOCS / "reference.md")

    def given_up(reason: str, *, standby: bool = False, reset: bool = True,
                 unsent: bool = False) -> str:
        put = signalk._PutCall(standby=standby)
        put.withdrawn, put.reset, put.unsent = reason, reset, unsent
        return signalk.SignalKEngine._withdrawn_message(put)

    plain_strings, f_strings = _source_texts()
    assert len(plain_strings) > 300 and len(f_strings) > 80, (len(plain_strings), len(f_strings))

    def refused(state: str, allowed: tuple[str, ...], need: str) -> str:
        """The engine's refusal of a command for the pilot's state, in its own words."""
        assert need in plain_strings, need
        try:
            signalk.SignalKEngine._require_state(SimpleNamespace(pilot_state=state), allowed, need)
        except HomeAssistantError as err:
            return str(err)
        raise AssertionError(f"{state} is allowed")

    assert signalk.HTTP_TIMEOUT == 10.0 and signalk.KEYPRESS_TIMEOUT == 5.0
    lagging = signalk.PLUGIN_STATE_REFUSALS[signalk.PATH_ADJUST]
    # The answer to a Standby that went out to a silent pilot.
    silent = signalk.SignalKEngine._standby_unconfirmed(None, blind=True)
    worded = (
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
        refused("auto", ("route",), "advancing a waypoint needs Track mode"),
        "already steering in wind; mode not changed",
        "already steering in route; mode not changed",
        silent,
    )
    assert worded[-4] == "Pilot is in 'auto' — advancing a waypoint needs Track mode"
    for text in worded:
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
    # Step 6 of the first-use checklist expects that answer whole, and the
    # reference gives it for `disengage`.
    for where in (checklist, reference):
        assert f'*"{silent}"*' in where, silent
    # Every error the checklist and the safety rules quote is a text of the code:
    # whole, or, around an ellipsis, each part of it.
    quote = re.compile(r'(?<!\*)\*"([^"]+)"\*(?!\*)')
    quoted = {"checklist.md": quote.findall(checklist), "safety.md": quote.findall(safety)}
    assert len(quoted["checklist.md"]) == 7 and len(quoted["safety.md"]) == 1, quoted
    for page, quotes in quoted.items():
        for text in quotes:
            parts = [part.strip() for part in text.split("…") if part.strip()]
            assert parts, (page, text)
            for part in parts:
                assert any(part in message for message in worded), (page, part)
    # Whatever a page quotes, *"…"*, is a text of the code: one of the messages
    # above, or a string of the source or of strings.json, or an f-string of the
    # source with its values filled in. Around an ellipsis, each part of it.
    # A message that the code puts together from several of its texts is put
    # together here the same way:
    label = integration._label(SimpleNamespace(name=const.DEFAULT_NAME, backend="signalk"))
    assert SK_PREFIX == f"{label}: " == "Autopilot remote (Signal K): "
    known = [
        *worded,
        # how a service error starts: the remote's name and backend
        SK_PREFIX,
        SK_PREFIX + refused("standby", signalk.NUDGE_STATES,
                            "nudges need Auto or Wind mode (engage first)"),
        # the plugin's own verdict (its words after the constant), passed on
        str(signalk._command_failed(
            signalk.PATH_STATE, 400, f"{signalk.PLUGIN_NO_CONFIRMATION} standby != auto")),
    ]

    def texts(node) -> list[str]:
        if isinstance(node, dict):
            return [text for value in node.values() for text in texts(value)]
        return [node]

    shown = texts(json.loads((COMPONENT / "strings.json").read_text()))
    # (the dashboard page quotes the alert of the third example automation)
    elsewhere = {"dashboard.md": doc_text(REPO / "examples" / "automations.yaml")}
    counted = {}
    for page in DOC_FILES:
        quotes = quote.findall(doc_text(page))
        counted[page.name] = len(quotes)
        for text in quotes:
            parts = [part.strip() for part in text.split("…") if part.strip()]
            assert parts, (page.name, text)
            for part in parts:
                assert (
                    any(part in message for message in (*known, *shown, *plain_strings))
                    or any(_fits(pieces, part) for pieces in f_strings)
                    or part in elsewhere.get(page.name, "")
                ), (page.name, part)
            # a value in such a text is one the code can put there: a pilot state
            # between quotes, and a mode the pilot can be steering in besides Auto
            assert set(re.findall(r"'(\w+)'", text)) <= set(signalk.PILOT_STATES), text
            assert set(re.findall(r"steering in (\w+)", text)) <= (
                set(signalk.ENGAGED_STATES) - {"auto"}), text
    # the pattern still finds them, page by page
    assert counted == {
        "README.md": 0, "changelog.md": 1, "checklist.md": 7, "dashboard.md": 1,
        "development.md": 0, "reference.md": 10, "safety.md": 1, "setup.md": 0,
        "troubleshooting.md": 44, "upgrading.md": 0,
    }, counted
    # (_fits holds an f-string to its letters, and lets a value be a value)
    dial = ["Refusing a ", None, "° change from the Target heading dial (limit ", None,
            "° per entry): use the set_heading service for a larger course change"]
    assert dial in f_strings
    assert _fits(dial, "Refusing a 143° change from the Target heading dial (limit 30° per entry)")
    assert not _fits(dial, "Refusing a 143° turn from the Target heading dial (limit 30° per entry)")
    assert not _fits(dial, "Refusing a 143° change from the Target heading dial (limit 30")
    assert not _fits(dial, "143° change from the Target heading dial")
    # a reset connection discards what Home Assistant had not delivered yet, no more.
    # Measured on a real server: an Auto and a Standby that had left Home Assistant
    # were carried out 20 s after both had been reported as failed. So neither the
    # documentation nor an error text may say that a command given up on cannot arrive.
    said = [*(doc_text(page) for page in DOC_FILES),
            given_up("timeout"), given_up("timeout", standby=True), given_up("disengage"),
            (COMPONENT / "strings.json").read_text(), (COMPONENT / "services.yaml").read_text()]
    assert len(DOC_FILES) == 10, DOC_FILES     # README.md and the nine pages of docs/
    for claim in ("cannot arrive later", "cannot arrive after", "will not be delivered late",
                  "not left to arrive", "will not arrive late", "cannot be delivered late"):
        for text in said:
            assert claim not in text, claim
    assert "nothing still queued on the Home Assistant side is delivered" in troubleshooting
    assert "cannot be recalled" in troubleshooting
    assert "cannot be recalled" in safety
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
    assert manifest["version"] == "2.1.1"
    assert manifest["requirements"] == []
    assert manifest["dependencies"] == ["persistent_notification"]
    hacs = json.loads((REPO / "hacs.json").read_text())
    assert hacs["homeassistant"] == "2024.6.0"


async def test_manifest(hass: HomeAssistant) -> None:
    integration = await async_get_integration(hass, DOMAIN)
    assert integration.version is not None and str(integration.version) == "2.1.1"
    assert integration.config_flow is True
    assert integration.iot_class == "local_push"
    assert integration.requirements == []
    assert integration.is_built_in is False
    assert set(integration.platforms_exists(
        ["binary_sensor", "button", "number", "sensor", "switch", "diagnostics"]
    )) == {"binary_sensor", "button", "number", "sensor", "switch", "diagnostics"}
