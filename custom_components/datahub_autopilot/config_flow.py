"""Config flow for the autopilot remote: pick a backend, then connect."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from homeassistant.util import slugify

from .const import (
    BACKEND_DATAHUB,
    BACKEND_SIGNALK,
    CONF_BACKEND,
    CONF_COG_FALLBACK,
    CONF_COG_MIN_SOG,
    CONF_GPS_STALE_TIMEOUT,
    CONF_MAGNETIC_VARIATION,
    CONF_MAX_RUNTIME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_RAMP_RATE,
    CONF_SSL,
    CONF_TCP_PORT,
    CONF_UDP_PORT,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    CONF_WAYPOINT_DISTANCE,
    DEFAULT_HOST,
    DEFAULT_NAME,
    DEFAULT_OPTIONS,
    DEFAULT_SK_HOST,
    DEFAULT_SK_PORT,
    DEFAULT_TCP_PORT,
    DOMAIN,
    MAX_RAMP_RATE,
    MIN_RAMP_RATE,
)

_LOGGER = logging.getLogger(__name__)

# Signal K's plugin id for signalk-autopilot (plugin.id in its index.ts).
AUTOPILOT_PLUGIN_ID = "autopilot"

_SIGNALK_CONNECTION_FIELDS: dict[Any, Any] = {
    vol.Required(CONF_HOST, default=DEFAULT_SK_HOST): str,
    vol.Required(CONF_PORT, default=DEFAULT_SK_PORT): NumberSelector(
        NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
    ),
    vol.Optional(CONF_USERNAME, default=""): str,
    vol.Optional(CONF_PASSWORD, default=""): TextSelector(
        TextSelectorConfig(type=TextSelectorType.PASSWORD)
    ),
    vol.Required(CONF_SSL, default=False): BooleanSelector(),
    # Only matters with SSL on. Signal K's own certificate is self-signed, so
    # it has to be possible to switch verification off.
    vol.Optional(CONF_VERIFY_SSL, default=True): BooleanSelector(),
}

SIGNALK_SCHEMA = vol.Schema(
    {
        **_SIGNALK_CONNECTION_FIELDS,
        vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
    }
)

# Reconfigure changes where and as whom we connect, never the name (the
# entity ids are derived from it).
RECONFIGURE_SCHEMA = vol.Schema(_SIGNALK_CONNECTION_FIELDS)

DATAHUB_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
    }
)

_REQUEST_ERRORS = (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError)


async def _async_get_json(
    session: aiohttp.ClientSession, url: str, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    """GET a JSON document; (status, parsed body or None). Raises on I/O errors."""
    async with session.get(
        url, headers=headers or {}, timeout=aiohttp.ClientTimeout(total=8)
    ) as resp:
        if resp.status != 200:
            return resp.status, None
        try:
            return 200, await resp.json(content_type=None)
        except ValueError:
            return 200, None


async def _async_check_signalk(
    hass: HomeAssistant,
    host: str,
    port: int,
    ssl: bool,
    verify_ssl: bool,
    username: str,
    password: str,
) -> str | None:
    """Return an error key, or None if the Signal K server checks out.

    Read-only: the checks GET documents and POST a login, nothing is ever
    PUT to the pilot during setup.
    """
    # Same kind of session as the engine: our own, without cookies (Signal K
    # prefers a JAUTHENTICATION cookie over the Authorization header).
    session = async_create_clientsession(
        hass,
        verify_ssl=verify_ssl,
        auto_cleanup=False,
        cookie_jar=aiohttp.DummyCookieJar(),
    )
    try:
        return await _async_probe_signalk(
            session, f"{'https' if ssl else 'http'}://{host}:{port}", username, password
        )
    finally:
        session.detach()


async def _async_probe_signalk(
    session: aiohttp.ClientSession, base: str, username: str, password: str
) -> str | None:
    """The checks behind _async_check_signalk, in the order a user can fix them."""
    # 1. Is it a Signal K server at all?
    try:
        status, data = await _async_get_json(session, f"{base}/signalk")
    except _REQUEST_ERRORS:
        return "cannot_connect"
    if status != 200 or data is None:
        return "cannot_connect"
    if not isinstance(data, dict) or "endpoints" not in data:
        return "not_signalk"

    # 2. Does it want a login we were not given? Such an entry would connect,
    #    receive nothing and be refused every command.
    try:
        status, login_status = await _async_get_json(
            session, f"{base}/skServer/loginStatus"
        )
    except _REQUEST_ERRORS:
        login_status = None
    if not isinstance(login_status, dict):
        login_status = {}
    if login_status.get("authenticationRequired") and not username:
        return "auth_required"

    # 3. Do the credentials work?
    token: str | None = None
    if username:
        try:
            async with session.post(
                f"{base}/signalk/v1/auth/login",
                json={"username": username, "password": password},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                status = resp.status
                body: Any = None
                if status == 200:
                    with contextlib.suppress(ValueError):
                        body = await resp.json(content_type=None)
        except _REQUEST_ERRORS:
            return "cannot_connect"
        if status == 200:
            token = body.get("token") if isinstance(body, dict) else None
            if not isinstance(token, str) or not token:
                return "invalid_auth"
        elif status in (401, 403):
            return "invalid_auth"
        elif status != 404:
            # 429 (login rate limit) or a server error: not a verdict on the
            # credentials.
            return "cannot_connect"
        # 404: security is disabled (the server has no login route then).
        # Accept, and keep the credentials for the day it is switched on.
    headers = {"Authorization": f"JWT {token}"} if token else {}

    # 4. May this user send commands?
    if token:
        try:
            status, who = await _async_get_json(
                session, f"{base}/skServer/loginStatus", headers
            )
        except _REQUEST_ERRORS:
            who = None
        if isinstance(who, dict) and who.get("userLevel") == "readonly":
            return "read_only_user"

    # 5. Is the signalk-autopilot plugin there? Only a definitive "no" is an
    #    error: older servers have no features endpoint, and then we cannot tell.
    try:
        status, features = await _async_get_json(
            session, f"{base}/signalk/v2/features", headers
        )
    except _REQUEST_ERRORS:
        features = None
    plugins = features.get("plugins") if isinstance(features, dict) else None
    if isinstance(plugins, list) and not any(
        isinstance(plugin, dict)
        and plugin.get("id") == AUTOPILOT_PLUGIN_ID
        and plugin.get("enabled")
        for plugin in plugins
    ):
        return "plugin_missing"
    return None


async def _async_check_datahub(hass: HomeAssistant, host: str, port: int) -> bool:
    """Check that the DataHub NMEA TCP feed is reachable."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=5
        )
    except (OSError, TimeoutError, asyncio.TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


class DataHubAutopilotConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial setup."""

    VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First step: choose the backend."""
        if user_input is not None:
            if user_input[CONF_BACKEND] == BACKEND_SIGNALK:
                return await self.async_step_signalk()
            return await self.async_step_datahub()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BACKEND, default=BACKEND_SIGNALK
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[BACKEND_SIGNALK, BACKEND_DATAHUB],
                            mode=SelectSelectorMode.LIST,
                            translation_key="backend",
                        )
                    )
                }
            ),
        )

    def _name_in_use(self, name: str) -> bool:
        """True if another entry of this integration already has this name.

        Entity ids are built from the name, so a second entry with the same
        one silently gets ``_2`` ids, and the documented ids (README,
        example dashboard, automations) keep pointing at the first entry:
        for an upgrader that is the legacy DataHub entry.
        """
        wanted = slugify(name)
        return any(
            slugify(entry.title) == wanted
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    async def async_step_signalk(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect to a Signal K server (signalk-autopilot on the Cerbo)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            username = user_input.get(CONF_USERNAME, "").strip()
            password = user_input.get(CONF_PASSWORD, "")
            verify_ssl = bool(user_input.get(CONF_VERIFY_SSL, True))
            name = user_input[CONF_NAME].strip() or DEFAULT_NAME
            await self.async_set_unique_id(f"{BACKEND_SIGNALK}-{host}:{port}")
            self._abort_if_unique_id_configured()
            if self._name_in_use(name):
                error: str | None = "name_in_use"
            else:
                error = await _async_check_signalk(
                    self.hass,
                    host,
                    port,
                    user_input[CONF_SSL],
                    verify_ssl,
                    username,
                    password,
                )
            if error is None:
                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_BACKEND: BACKEND_SIGNALK,
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_SSL: user_input[CONF_SSL],
                        CONF_VERIFY_SSL: verify_ssl,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="signalk",
            data_schema=self.add_suggested_values_to_schema(
                SIGNALK_SCHEMA, user_input
            ),
            errors=errors,
        )

    async def async_step_datahub(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect to a PredictWind DataHub (legacy Track-mode backend)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            name = user_input[CONF_NAME].strip() or DEFAULT_NAME
            await self.async_set_unique_id(f"{BACKEND_DATAHUB}-{host}")
            self._abort_if_unique_id_configured()
            if self._name_in_use(name):
                errors["base"] = "name_in_use"
            elif await _async_check_datahub(self.hass, host, DEFAULT_TCP_PORT):
                return self.async_create_entry(
                    title=name,
                    data={CONF_BACKEND: BACKEND_DATAHUB, CONF_HOST: host},
                )
            else:
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="datahub",
            data_schema=self.add_suggested_values_to_schema(
                DATAHUB_SCHEMA, user_input
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address or credentials of a Signal K entry.

        Runs the same checks as the first setup, then updates the entry in
        place (entity ids and history are kept) and reloads it. Written
        against the plain config-entries API so it also works on Home
        Assistant 2024.6, which has neither _get_reconfigure_entry nor the
        reconfigure variant of async_update_reload_and_abort.
        """
        entry = self.hass.config_entries.async_get_entry(
            self.context.get("entry_id", "")
        )
        if entry is None:
            return self.async_abort(reason="reconfigure_failed")
        if entry.data.get(CONF_BACKEND, BACKEND_DATAHUB) != BACKEND_SIGNALK:
            return self.async_abort(reason="reconfigure_signalk_only")
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            username = user_input.get(CONF_USERNAME, "").strip()
            password = user_input.get(CONF_PASSWORD, "")
            verify_ssl = bool(user_input.get(CONF_VERIFY_SSL, True))
            unique_id = f"{BACKEND_SIGNALK}-{host}:{port}"
            if any(
                other.entry_id != entry.entry_id and other.unique_id == unique_id
                for other in self.hass.config_entries.async_entries(DOMAIN)
            ):
                return self.async_abort(reason="already_configured")
            error = await _async_check_signalk(
                self.hass,
                host,
                port,
                user_input[CONF_SSL],
                verify_ssl,
                username,
                password,
            )
            if error is None:
                # Read BEFORE the update: the entry's update listener starts
                # the reload from inside async_update_entry, so afterwards a
                # loaded entry already reads "unload in progress".
                was_loaded = entry.state is ConfigEntryState.LOADED
                changed = self.hass.config_entries.async_update_entry(
                    entry,
                    unique_id=unique_id,
                    data={
                        **entry.data,
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_SSL: user_input[CONF_SSL],
                        CONF_VERIFY_SSL: verify_ssl,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                )
                # A loaded entry reloads itself through its update listener
                # when something changed. Reload here only when that will not
                # happen, so the entry is never reloaded twice.
                if not (changed and was_loaded):
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(entry.entry_id)
                    )
                return self.async_abort(reason="reconfigure_successful")
            errors["base"] = error
        suggested = user_input or {
            CONF_HOST: entry.data.get(CONF_HOST, DEFAULT_SK_HOST),
            CONF_PORT: entry.data.get(CONF_PORT, DEFAULT_SK_PORT),
            CONF_USERNAME: entry.data.get(CONF_USERNAME, ""),
            CONF_PASSWORD: entry.data.get(CONF_PASSWORD, ""),
            CONF_SSL: entry.data.get(CONF_SSL, False),
            CONF_VERIFY_SSL: entry.data.get(CONF_VERIFY_SSL, True),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                RECONFIGURE_SCHEMA, suggested
            ),
            errors=errors,
            description_placeholders={"name": entry.title},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return AutopilotOptionsFlow(config_entry)


class AutopilotOptionsFlow(OptionsFlow):
    """Options: streaming tunables (DataHub backend only).

    A Signal K entry has no options; its address and credentials are changed
    with Reconfigure (async_step_reconfigure above).
    """

    def __init__(self, config_entry: ConfigEntry) -> None:
        # Stored privately: assigning self.config_entry is deprecated in newer
        # Home Assistant and it is not auto-populated in older versions.
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and save the options."""
        if self._entry.data.get(CONF_BACKEND, BACKEND_DATAHUB) == BACKEND_SIGNALK:
            return self.async_abort(reason="no_options_signalk")
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        opts = {**DEFAULT_OPTIONS, **self._entry.options}
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_RAMP_RATE, default=opts[CONF_RAMP_RATE]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_RAMP_RATE,
                        max=MAX_RAMP_RATE,
                        step=0.1,
                        unit_of_measurement="°/s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_MAX_RUNTIME, default=opts[CONF_MAX_RUNTIME]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=1440,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_GPS_STALE_TIMEOUT, default=opts[CONF_GPS_STALE_TIMEOUT]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=5,
                        max=60,
                        step=1,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_WAYPOINT_DISTANCE, default=opts[CONF_WAYPOINT_DISTANCE]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=10,
                        step=0.5,
                        unit_of_measurement="nm",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_MAGNETIC_VARIATION, default=opts[CONF_MAGNETIC_VARIATION]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=-30,
                        max=30,
                        step=0.5,
                        unit_of_measurement="°E",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_COG_FALLBACK, default=opts[CONF_COG_FALLBACK]
                ): BooleanSelector(),
                vol.Required(
                    CONF_COG_MIN_SOG, default=opts[CONF_COG_MIN_SOG]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.5,
                        max=5,
                        step=0.1,
                        unit_of_measurement="kn",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_UDP_PORT, default=opts[CONF_UDP_PORT]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_TCP_PORT, default=opts[CONF_TCP_PORT]
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
