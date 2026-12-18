"""Signal K security enabled: login, token use, expiry, and the failure modes."""

from __future__ import annotations

import asyncio
import logging
import re
import time

import pytest
from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from fake_signalk import PATH_STATE, PATH_TARGET
from helpers import (
    DOMAIN, LINK, LOCKED, PILOT_STATE, SK_PREFIX, STBD_1, SWITCH, in_auto, integration_log,
    live, rest_puts, setup_sk, settle, st, wait_for, ws_puts,
)

USERS = {
    "ha": {"password": "s3cret", "type": "readwrite"},
    "viewer": {"password": "look", "type": "readonly"},
}
# the server's own refusal of something that was sent ...
NO_WRITE = (
    "Signal K refused the command: this connection has no write permission. "
    "Give the integration a Signal K user with read/write access (Reconfigure)"
)
# ... and the integration's, before anything goes on the wire
NO_WRITE_LOCAL = (
    "Nothing was sent: Signal K reports that this connection has no write permission. "
    "Give the integration a Signal K user with read/write access (Reconfigure)"
)
AUTH_WORDS = r"auth|credential|401|permission|token|log ?in|password"


async def call_err(hass: HomeAssistant, domain: str, service: str, data: dict | None = None) -> str:
    with pytest.raises(HomeAssistantError) as info:
        await hass.services.async_call(domain, service, data or {}, blocking=True)
    return str(info.value)


async def test_login_token_is_used_for_stream_and_commands(hass: HomeAssistant, boat) -> None:
    boat.plugin.verify_interval = 0.2
    boat.sk.enable_security(users=USERS)
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret")
    snapshot = entry.runtime_data.state_snapshot()
    assert snapshot["authenticated"] is True
    assert snapshot["auth_error"] is None and snapshot["write_access"] is True
    assert len(boat.sk.login_log) == 1 and boat.sk.login_log[0]["ok"]
    token = boat.sk.login_log[0]["token"]
    assert boat.sk.ws_connect_log[-1]["auth"] == f"JWT {token}"
    assert st(hass, SWITCH) == "on"
    # a keypress rides the authenticated stream socket
    await hass.services.async_call("button", "press", {"entity_id": STBD_1}, blocking=True)
    assert boat.pilot.keys() == ["+1"]
    assert ws_puts(boat) == [1]
    # a mode / course command carries the token over REST
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 120}, blocking=True)
    assert boat.sk.put_log[-1]["via"] == "rest"
    assert boat.sk.put_log[-1]["auth"] == f"JWT {token}"
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert boat.sk.put_log[-1]["auth"] == f"JWT {token}"
    assert boat.pilot.state == "standby"
    assert len(boat.sk.login_log) == 1, "one login is enough"


async def test_no_cookie_is_ever_sent(hass: HomeAssistant, boat) -> None:
    """Signal K sets a JAUTHENTICATION cookie at login and prefers it to the header.

    With a cookie jar (Home Assistant's shared session has one) a stale cookie,
    or another integration's, would decide who this integration is.
    """
    boat.plugin.verify_interval = 0.2
    boat.sk.enable_security(users=USERS)
    in_auto(boat)
    live(boat)
    await setup_sk(hass, boat, username="ha", password="s3cret")
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 120}, blocking=True)
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert len(boat.sk.http_log) >= 5
    assert [e["path"] for e in boat.sk.http_log if e["cookie"]] == []
    assert [r for r in boat.sk.ws_connect_log if r["cookie"]] == []
    # ... and Home Assistant's shared session did not pick one up either
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    assert len(async_get_clientsession(hass).cookie_jar) == 0


async def test_readonly_server_without_credentials_mirrors_but_cannot_command(
    hass: HomeAssistant, boat
) -> None:
    """Security ON + 'Allow Readonly Access' + no credentials in the entry.

    The mirror works. Commands are refused at once, with the reason, without
    being sent: except Standby, which is always attempted.
    """
    boat.sk.enable_security(users=USERS, allow_readonly=True)
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "on" and st(hass, PILOT_STATE) == "auto"
    assert entry.runtime_data.write_access is False
    assert entry.runtime_data.auth_error is None
    assert await call_err(hass, "button", "press", {"entity_id": STBD_1}) == NO_WRITE_LOCAL
    for service, data in (("adjust_heading", {"degrees": 10}), ("set_heading", {"heading": 120}),
                          ("tack", {"direction": "port"}), ("advance_waypoint", {})):
        assert await call_err(hass, DOMAIN, service, data) == SK_PREFIX + NO_WRITE_LOCAL
    assert boat.sk.put_log == [], "a refused command was sent anyway"
    assert boat.sk.login_log == [], "asking again must not cost a login attempt"
    # Standby IS sent, so here the refusal is the server's own
    assert await call_err(hass, DOMAIN, "disengage") == SK_PREFIX + NO_WRITE
    assert rest_puts(boat, PATH_STATE) == [], "the server lets no PUT through"
    assert [e["status"] for e in boat.sk.http_log if e["method"] == "PUT"] == [401]
    assert boat.pilot.keys() == [] and boat.pilot.state == "auto"


async def test_readonly_user_cannot_command(hass: HomeAssistant, boat) -> None:
    boat.sk.enable_security(users=USERS)
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat, username="viewer", password="look")
    assert st(hass, SWITCH) == "on"
    assert entry.runtime_data.write_access is False
    assert await call_err(hass, DOMAIN, "disengage") == SK_PREFIX + NO_WRITE
    assert boat.pilot.state == "auto"
    logins = len(boat.sk.login_log)           # (the refused Standby logged in once more)
    assert await call_err(hass, "button", "press", {"entity_id": STBD_1}) == NO_WRITE_LOCAL
    assert await call_err(hass, DOMAIN, "set_heading", {"heading": 120}) == (
        SK_PREFIX + NO_WRITE_LOCAL
    )
    assert ws_puts(boat) == [] and rest_puts(boat, PATH_TARGET) == []
    assert boat.pilot.commands == []
    assert len(boat.sk.login_log) == logins, "asking again must not cost a login attempt"


async def test_write_permission_granted_later_is_noticed_without_a_reconnect(
    hass: HomeAssistant, boat
) -> None:
    """The user is upgraded to read/write in Signal K while the stream stays up.

    Signal K applies that to the token and the socket it has already handed
    out. The integration used to go on refusing, until the next reconnect, on
    the strength of what it had read when the stream was opened.
    """
    boat.plugin.verify_interval = 0.2
    boat.sk.enable_security(users={name: dict(user) for name, user in USERS.items()})
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat, username="viewer", password="look")
    engine = entry.runtime_data
    assert engine.write_access is False
    assert await call_err(hass, DOMAIN, "set_heading", {"heading": 120}) == (
        SK_PREFIX + NO_WRITE_LOCAL
    )
    streams = len(boat.sk.ws_connect_log)

    boat.sk.users["viewer"]["type"] = "readwrite"
    # REST is authorised per request: a course command works at once
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 120}, blocking=True)
    assert rest_puts(boat, PATH_TARGET) == [120.0]
    assert engine.write_access is True
    assert engine.state_snapshot()["write_access"] is True
    # The open socket still has the old permission until the server looks at it
    # again (at most 60 s on a real server): until then a keypress is sent, and
    # it is the server that refuses it.
    assert await call_err(hass, "button", "press", {"entity_id": STBD_1}) == NO_WRITE
    assert ws_puts(boat) == [1] and boat.pilot.keys() == []
    boat.sk.ws_verify_interval = 0.05         # ... which it now does
    await asyncio.sleep(0.4)
    await hass.services.async_call("button", "press", {"entity_id": STBD_1}, blocking=True)
    assert boat.pilot.keys() == ["+1"]
    assert len(boat.sk.ws_connect_log) == streams, "it took a reconnect"
    assert len(boat.sk.login_log) == 1


async def test_write_permission_taken_away_is_reported_by_the_server(
    hass: HomeAssistant, boat
) -> None:
    """The other way round nothing is assumed: the server's refusal is relayed."""
    boat.sk.enable_security(users={name: dict(user) for name, user in USERS.items()})
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret")
    assert entry.runtime_data.write_access is True
    boat.sk.users["ha"]["type"] = "readonly"
    assert await call_err(hass, DOMAIN, "set_heading", {"heading": 120}) == SK_PREFIX + NO_WRITE
    assert boat.pilot.commands == []


async def test_write_refusal_is_reported_when_the_login_status_cannot_be_read(
    hass: HomeAssistant, boat
) -> None:
    """/skServer/loginStatus is best effort. Without it the server's refusal is relayed."""
    async def hook(request: web.Request):
        if request.path == "/skServer/loginStatus":
            return web.Response(status=500, text="boom")
        return None

    boat.sk.http_hook = hook
    boat.sk.enable_security(users=USERS, allow_readonly=True)
    in_auto(boat)
    live(boat)
    entry = await setup_sk(hass, boat)
    assert st(hass, SWITCH) == "on", "an unreadable login status must not block the mirror"
    assert entry.runtime_data.write_access is True     # not known to be missing
    # over the stream socket: the put is answered with statusCode 403
    assert await call_err(hass, "button", "press", {"entity_id": STBD_1}) == NO_WRITE
    assert ws_puts(boat) == [1] and boat.pilot.keys() == []
    # over REST: HTTP 401
    assert await call_err(hass, DOMAIN, "set_heading", {"heading": 120}) == SK_PREFIX + NO_WRITE
    assert boat.pilot.commands == []


async def test_secured_server_without_credentials_is_not_shown_as_connected_and_live(
    hass: HomeAssistant, boat, fast_reconnect, fast_auth_retry, caplog
) -> None:
    """The owner enables Signal K security later; the entry has no credentials.

    Signal K still ACCEPTS the websocket ('Missing access token' is not a
    token error: ws.js:637-647) and sends the hello, but filterReadDelta
    drops every delta for a connection without a principal
    (tokensecurity.js:954-956). About 60 s later verifyWS ends the socket
    (tokensecurity.js:961-974, ws.js:857-867). Left alone that reads
    'connected' with no data for 60 s out of every 65 s, and nothing ever
    mentions authentication. Instead: not connected, and the reason is said.
    """
    boat.sk.enable_security(users=USERS)          # allow_readonly False
    boat.sk.ws_verify_interval = 0.6              # 60 s in production
    in_auto(boat)
    boat.pilot.start_broadcast(0.2)
    entry = await setup_sk(hass, boat, wait_connected=False)
    engine = entry.runtime_data
    seen: list[tuple[str, str]] = []
    for _ in range(15):
        await settle(hass, 0.1)
        seen.append((st(hass, LINK), st(hass, SWITCH)))
    # (three attempts fit into those 1.5 s on an idle machine only)
    await wait_for(lambda: len(boat.sk.ws_connect_log) >= 3, what="a third attempt")
    assert engine.pilot_state is None             # nothing was ever delivered
    assert set(seen) == {("off", "unavailable")}, set(seen)
    assert engine.connected is False
    assert engine.auth_error == "Signal K requires a login"
    assert engine.state_snapshot()["auth_error"] == "Signal K requires a login"
    assert len(boat.sk.ws_connect_log) >= 3, "it keeps trying (every 60 s in production)"
    log = integration_log(caplog, logging.WARNING)
    assert len(log) == 1, f"one warning for one problem, not one per attempt: {log}"
    assert re.search(AUTH_WORDS, log[0], re.I), log
    assert "requires a login" in log[0]
    assert boat.sk.put_log == [] and boat.sk.login_log == []

    # the owner allows read-only access: the mirror comes up by itself, commands do not
    boat.sk.allow_readonly = True
    await wait_for(lambda: engine.connected, timeout=3, what="connected read-only")
    # (`connected` flips before the engine has subscribed: the pilot's data follows)
    await wait_for(lambda: st(hass, SWITCH) == "on", what="pilot state on the read-only stream")
    await settle(hass, 0.3)
    assert (st(hass, LINK), st(hass, SWITCH)) == ("on", "on")
    assert engine.auth_error is None and engine.write_access is False
    assert any("reconnected" in m for m in integration_log(caplog, logging.INFO))


async def test_auth_failure_is_retried_slowly(hass: HomeAssistant, boat, fast_reconnect) -> None:
    """Missing credentials: the next attempt is a minute away, not 5 s."""
    boat.sk.enable_security(users=USERS)
    in_auto(boat)
    entry = await setup_sk(hass, boat, wait_connected=False)
    await wait_for(lambda: entry.runtime_data.auth_error, what="auth error")
    await settle(hass, 2.0)                       # ten fast-reconnect delays
    assert len(boat.sk.ws_connect_log) == 1
    assert st(hass, LINK) == "off"


async def test_enabling_security_later_does_not_freeze_the_last_state(
    hass: HomeAssistant, boat, fast_reconnect, caplog
) -> None:
    """Same thing as a sequence: works, then security is switched on (server restart)."""
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    assert st(hass, SWITCH) == "on"
    boat.sk.enable_security(users=USERS)
    await boat.sk.restart()
    await wait_for(lambda: len(boat.sk.ws_connect_log) >= 2 and engine.auth_error,
                   what="reconnect refused for lack of a login")
    boat.pilot.p70_set_mode("standby")            # crew takes the helm
    await settle(hass, 1.5)
    assert st(hass, LINK) == "off", "a link that delivers nothing is not a link"
    assert st(hass, SWITCH) == "unavailable", "HA still shows the pilot steering; it is in Standby"
    assert st(hass, PILOT_STATE) == "unavailable" and st(hass, LOCKED) == "unavailable"
    assert engine.auth_error == "Signal K requires a login"
    warnings = integration_log(caplog, logging.WARNING)
    assert any("requires a login" in m for m in warnings), warnings


async def test_wrong_password_does_not_flood_the_log_or_the_login_endpoint(
    hass: HomeAssistant, boat, fast_reconnect, caplog
) -> None:
    """Password changed on the server.

    Retrying every 5 s would write 720 warnings an hour and use up Signal K's
    login limiter (100 attempts / 10 min / IP, tokensecurity.js:390-417) in
    about 8 minutes, which then also locks out a correct login from the HA
    host. One warning, and the next attempt a minute later.
    """
    boat.sk.enable_security(users=USERS)
    entry = await setup_sk(hass, boat, username="ha", password="old-password",
                           wait_connected=False)
    await asyncio.sleep(fast_reconnect * 12)       # time for ~12 ordinary retry cycles
    attempts = len(boat.sk.login_log)
    warnings = integration_log(caplog, logging.WARNING)
    assert attempts == 1, f"{attempts} logins in {fast_reconnect * 12:.1f} s"
    assert len(warnings) == 1, warnings
    assert "Signal K rejected the username/password" in warnings[0]
    assert entry.runtime_data.auth_error == "Signal K rejected the username/password"
    assert entry.runtime_data.connected is False
    assert boat.sk.ws_connect_log == [], "no stream is opened without a login"
    assert st(hass, LINK) == "off" and st(hass, SWITCH) == "unavailable"


async def test_wrong_password_recovers_when_it_is_corrected(
    hass: HomeAssistant, boat, fast_reconnect, fast_auth_retry, caplog
) -> None:
    boat.sk.enable_security(users={"ha": {"password": "new-password", "type": "readwrite"}})
    in_auto(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret", wait_connected=False)
    engine = entry.runtime_data
    await wait_for(lambda: len(boat.sk.login_log) >= 4, timeout=5, what="four attempts")
    assert engine.auth_error == "Signal K rejected the username/password"
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1, f"one warning per outage, not per attempt: {warnings}"
    boat.sk.users["ha"]["password"] = "s3cret"     # the owner sets it back on the server
    await wait_for(lambda: engine.connected, timeout=3, what="connected")
    await wait_for(lambda: st(hass, SWITCH) == "on",
                   what="pilot state replayed on the new connection")
    await settle(hass, 0.2)
    assert engine.auth_error is None
    assert st(hass, SWITCH) == "on"
    assert any("reconnected" in m for m in integration_log(caplog, logging.INFO))
    assert len(integration_log(caplog, logging.WARNING)) == 1


async def test_login_rate_limit_is_honoured(hass: HomeAssistant, boat, fast_reconnect,
                                            caplog) -> None:
    """429 from the login limiter: say so, and wait as long as the server asks."""
    boat.sk.enable_security(users=USERS)
    boat.sk.login_max = 0                          # the limiter has already tripped
    entry = await setup_sk(hass, boat, username="ha", password="s3cret", wait_connected=False)
    await wait_for(lambda: any(r["status"] == 429 for r in boat.sk.login_log), what="429")
    await settle(hass, 1.5)                        # seven fast-reconnect delays
    assert len(boat.sk.login_log) == 1, "kept hammering the limiter"
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "HTTP 429" in warnings[0] and "next attempt in 600 s" in warnings[0], warnings
    assert entry.runtime_data.connected is False


async def test_login_rate_limit_wait_is_capped_at_fifteen_minutes(
    hass: HomeAssistant, boat, caplog
) -> None:
    boat.sk.enable_security(users=USERS)
    boat.sk.login_max = 0
    boat.sk.login_retry_after = "86400"
    await setup_sk(hass, boat, username="ha", password="s3cret", wait_connected=False)
    await wait_for(lambda: integration_log(caplog, logging.WARNING), what="warning")
    assert "next attempt in 900 s" in integration_log(caplog, logging.WARNING)[0]


async def test_first_command_after_token_expiry_is_retried_transparently(
    hass: HomeAssistant, boat
) -> None:
    """Token lifetime configured on the server (Signal K default is NEVER; '1h'/'1d' are
    the choices offered). After expiry the next command must not fail with
    'check credentials': the stored credentials are fine, and a re-login works.
    """
    boat.plugin.verify_interval = 0.2
    boat.sk.enable_security(users=USERS, token_ttl=3600)
    in_auto(boat)
    live(boat)
    await setup_sk(hass, boat, username="ha", password="s3cret")
    # expire the token; keep the stream up (the server only re-verifies a socket
    # when a delta is sent, at most once a minute: tokensecurity.js:961-974)
    boat.sk.expire_all_tokens()
    # a keypress rides the socket, whose principal was fixed at the handshake
    await hass.services.async_call("button", "press", {"entity_id": STBD_1}, blocking=True)
    assert boat.pilot.keys() == ["+1"]
    assert len(boat.sk.login_log) == 1
    # a REST command gets a 401, logs in again and is sent once more
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 120}, blocking=True)
    assert rest_puts(boat, PATH_TARGET) == [120.0], "the retry must not send it twice"
    assert [e["status"] for e in boat.sk.http_log if e["method"] == "PUT"] == [401, 202]
    assert [r["ok"] for r in boat.sk.login_log] == [True, True]


async def test_second_command_after_token_expiry_uses_the_new_token(hass: HomeAssistant,
                                                                 boat) -> None:
    boat.plugin.verify_interval = 0.2
    boat.sk.enable_security(users=USERS, token_ttl=3600)
    in_auto(boat)
    live(boat)
    await setup_sk(hass, boat, username="ha", password="s3cret")
    boat.sk.expire_all_tokens()
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 120}, blocking=True)
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert boat.pilot.state == "standby"
    assert [r["ok"] for r in boat.sk.login_log] == [True, True], "one re-login, not one per command"
    assert boat.sk.put_log[-1]["auth"] == f"JWT {boat.sk.login_log[-1]['token']}"


async def test_command_after_token_expiry_when_the_password_was_changed(hass: HomeAssistant,
                                                                      boat) -> None:
    """The re-login is refused: say that, once, instead of a second 'no write permission'."""
    boat.sk.enable_security(users={"ha": {"password": "s3cret", "type": "readwrite"}},
                            token_ttl=3600)
    in_auto(boat)
    live(boat)
    await setup_sk(hass, boat, username="ha", password="s3cret")
    boat.sk.expire_all_tokens()
    boat.sk.users["ha"]["password"] = "changed"
    msg = await call_err(hass, DOMAIN, "disengage")
    assert msg == SK_PREFIX + "Signal K rejected the username/password"
    assert [r["ok"] for r in boat.sk.login_log] == [True, False]
    assert boat.pilot.state == "auto"


async def test_stream_recovers_after_token_expiry(hass: HomeAssistant, boat, fast_reconnect) -> None:
    """Server ends the socket on expiry; the integration must come back by itself.

    Sequence: reconnect with the stale token -> 401 -> token dropped -> login
    -> connected, all in ONE reconnect cycle.
    """
    boat.sk.enable_security(users=USERS, token_ttl=3600)
    boat.sk.ws_verify_interval = 0.3
    in_auto(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret")
    boat.pilot.publish_state()                    # first verifyWS just records the time
    boat.sk.expire_all_tokens()
    await asyncio.sleep(0.4)
    boat.pilot.publish_state()                    # next verify -> token expired -> socket ended
    await wait_for(lambda: not entry.runtime_data.connected, what="socket ended by server")
    await wait_for(lambda: entry.runtime_data.connected, timeout=5, what="re-login + reconnect")
    await wait_for(lambda: st(hass, SWITCH) == "on",
                   what="pilot state replayed on the new connection")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "on"
    statuses = [(r["accepted"], r.get("status")) for r in boat.sk.ws_connect_log]
    assert statuses == [(True, None), (False, 401), (True, None)], statuses
    assert [r["ok"] for r in boat.sk.login_log] == [True, True]
    # the refused handshake and the accepted one are part of the same attempt
    times = [r["t"] for r in boat.sk.ws_connect_log]
    assert times[2] - times[1] < fast_reconnect, "a whole reconnect delay was spent on the 401"
    assert entry.runtime_data.auth_error is None


async def test_token_expiry_does_not_cost_an_outage(hass: HomeAssistant, boat, monkeypatch,
                                                   caplog) -> None:
    """The server ends the stream when its token has expired.

    With a token lifetime of 1 h that is 24 times a day. The credentials are
    still good, so a session that had been up for a while (30 s; shortened
    here) is reopened at once: no reconnect delay with the remote blind, no
    WARNING. The reconnect delay itself is the real 5 s in this test.
    """
    from custom_components.datahub_autopilot import signalk

    monkeypatch.setattr(signalk, "QUICK_RECONNECT_UPTIME", 0.5)
    boat.sk.enable_security(users=USERS, token_ttl=3600)
    boat.sk.ws_verify_interval = 0.3
    in_auto(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret")
    engine = entry.runtime_data
    boat.pilot.publish_state()                    # first verifyWS just records the time
    await asyncio.sleep(0.6)                      # up "for a while"
    boat.sk.expire_all_tokens()
    # (the plugin's echo of the publish above passes through verifyWS too: had
    # it come late, the interval would be counted from it and the publish
    # below would not be checked at all)
    boat.sk.ws_verify_due()
    t0 = time.monotonic()
    boat.pilot.publish_state()                    # next verify -> token expired -> socket ended
    # (the gap is too short to be caught by polling `connected`)
    await wait_for(
        lambda: len([r for r in boat.sk.ws_connect_log if r["accepted"]]) == 2
        and engine.connected,
        timeout=1.5, what="re-login + reconnect at once",
    )
    assert time.monotonic() - t0 < 1.5
    await wait_for(lambda: st(hass, SWITCH) == "on",
                   what="pilot state replayed on the new connection")
    await settle(hass, 0.2)
    assert st(hass, SWITCH) == "on"
    assert [r["ok"] for r in boat.sk.login_log] == [True, True]
    assert integration_log(caplog, logging.WARNING) == []

    # Once only. The session that follows is young: if that one is closed too,
    # it is an outage like any other, with the delay and the warning.
    monkeypatch.setattr(signalk, "QUICK_RECONNECT_UPTIME", 30.0)
    await boat.sk.drop_ws()
    await wait_for(lambda: not engine.connected, what="second close noticed")
    await asyncio.sleep(1.0)
    assert not engine.connected, "a young session was reopened without the delay"
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and "reconnecting in 5 s" in warnings[0], warnings


async def test_stream_closed_without_a_token_takes_the_normal_backoff(
    hass: HomeAssistant, boat, monkeypatch, caplog
) -> None:
    """No login, no token expiry: a close by the server is an outage, however old the session."""
    from custom_components.datahub_autopilot import signalk

    monkeypatch.setattr(signalk, "QUICK_RECONNECT_UPTIME", 0.3)
    in_auto(boat)
    entry = await setup_sk(hass, boat)
    engine = entry.runtime_data
    await asyncio.sleep(0.5)
    await boat.sk.drop_ws()
    await wait_for(lambda: not engine.connected, what="close noticed")
    await asyncio.sleep(1.0)
    assert not engine.connected
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and "reconnecting in 5 s" in warnings[0], warnings


async def test_credentials_configured_but_security_disabled_still_connects(
    hass: HomeAssistant, boat, fast_reconnect, caplog
) -> None:
    """Security switched OFF on the server while the entry still holds a username.

    With security off there is no login route (dummysecurity.js): POST
    /signalk/v1/auth/login is a 404. That is not a failed login: the server
    needs no authentication, so carry on without a token.
    """
    in_auto(boat)
    entry = await setup_sk(hass, boat, username="ha", password="s3cret", wait_connected=False)
    await asyncio.sleep(fast_reconnect * 6)
    assert entry.runtime_data.connected, (
        "never connected; log: " + " | ".join(integration_log(caplog, logging.WARNING)[:2])
    )
    assert st(hass, SWITCH) == "on"
    snapshot = entry.runtime_data.state_snapshot()
    assert snapshot["authenticated"] is False and snapshot["auth_error"] is None
    assert snapshot["write_access"] is True
    assert integration_log(caplog, logging.WARNING) == []
    notes = [m for m in integration_log(caplog, logging.INFO) if "security disabled" in m]
    assert len(notes) == 1
    # commands work, and do not ask for a login again before each one
    boat.plugin.verify_interval = 0.2
    logins = len([e for e in boat.sk.http_log if e["path"].endswith("/auth/login")])
    assert logins == 1
    await hass.services.async_call("button", "press", {"entity_id": STBD_1}, blocking=True)
    assert boat.pilot.keys() == ["+1"]
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert boat.pilot.state == "standby"
    assert len([e for e in boat.sk.http_log if e["path"].endswith("/auth/login")]) == logins
