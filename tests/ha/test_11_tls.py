"""https / wss: the engine against a TLS server with a self-signed certificate."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import ipaddress
import logging
from pathlib import Path
import ssl
import time

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from fake_signalk import PATH_STATE, PATH_TARGET, Boat
from helpers import (
    DOMAIN, LINK, LOCKED, STBD_1, STBD_10, SWITCH, in_auto, integration_log, live, rest_puts,
    setup_sk, settle, st, wait_for, ws_puts,
)


def self_signed_context(directory: Path) -> ssl.SSLContext:
    """A server context with a certificate for 127.0.0.1 that no CA has signed."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "signalk.test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_file = directory / "cert.pem"
    key_file = directory / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_file), str(key_file))
    return context


def tls_in_flight(loop: asyncio.AbstractEventLoop) -> list:
    """What asyncio still has under way for TLS connections on this loop.

    Two things, both of which end by themselves once the other end's bytes
    have been read, and neither of which anything else waits for:

    - a handshake of the server's that has not ended: asyncio's task for an
      accepted connection (``_accept_connection2``) lives until then;
    - a TLS close that the other end has not answered yet: a timer of
      asyncio's guards it until then (``SSLProtocol._check_shutdown_timeout``;
      up to Python 3.12 a lambda inside ``SSLProtocol._start_shutdown``).
    """
    handshakes = [
        task for task in asyncio.all_tasks(loop)
        if getattr(task.get_coro(), "__name__", "") == "_accept_connection2"
    ]
    closes = []
    for handle in getattr(loop, "_scheduled", ()):
        name = getattr(getattr(handle, "_callback", None), "__qualname__", "")
        if not handle.cancelled() and name.startswith("SSLProtocol.") and "shutdown" in name:
            closes.append(handle)
    return handshakes + closes


@pytest.fixture
async def tls_boat(hass, socket_enabled, tmp_path):
    """The fake boat behind https / wss (Signal K's own 'SSL' setting)."""
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
        # A client that rejects the certificate hangs up in the middle of the
        # SERVER's TLS handshake. In debug mode asyncio reports that through
        # the loop's exception handler ("Error on transport creation for
        # incoming connection"), which Home Assistant's test harness turns
        # into a failure of the test. It is the fake server's side of a
        # refusal the test asks for, so only that one report is dropped.
        if isinstance(context.get("exception"), OSError) and (
            "incoming connection" in context.get("message", "")
        ):
            return
        if previous is not None:
            previous(loop, context)
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(handler)
    b = Boat()
    await b.start(ssl_context=self_signed_context(tmp_path))
    yield b
    try:
        await b.stop()
        # Over TLS a connection is not gone when the server has closed it. A
        # handshake the client walked out of ends when the server has READ
        # the hang-up, and reports it then: while the filter above is still
        # in place, or to Home Assistant's own handler, which fails the test.
        # A close is finished when the client has answered it. Both take as
        # long as the network does, so give them that (bounded). Nothing is
        # forgiven by it: whatever is still under way afterwards is found by
        # Home Assistant's checks exactly as before.
        deadline = time.monotonic() + 3.0
        while tls_in_flight(loop) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
    finally:
        loop.set_exception_handler(previous)


async def test_wss_with_the_certificate_check_off(hass: HomeAssistant, tls_boat) -> None:
    """The mirror, a keypress on the stream and the REST commands, all over TLS."""
    boat = tls_boat
    boat.plugin.verify_interval = 0.2
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat, ssl=True, verify_ssl=False)
    assert st(hass, LINK) == "on" and st(hass, SWITCH) == "on" and st(hass, LOCKED) == "100"
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    assert device.configuration_url == f"https://{boat.sk.host}:{boat.sk.port}"
    # a keypress rides the wss stream
    await hass.services.async_call("button", "press", {"entity_id": STBD_10}, blocking=True)
    assert boat.pilot.keys() == ["+10"] and ws_puts(boat) == [10]
    # course and mode go over https
    await hass.services.async_call(DOMAIN, "set_heading", {"heading": 235}, blocking=True)
    assert rest_puts(boat, PATH_TARGET) == [235.0]
    await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert rest_puts(boat, PATH_STATE) == ["standby"] and boat.pilot.state == "standby"
    assert st(hass, SWITCH) == "off"


async def test_wss_with_the_certificate_check_on_refuses_a_self_signed_server(
    hass: HomeAssistant, tls_boat, caplog
) -> None:
    """Verification is on by default: an unknown certificate means no connection at all."""
    boat = tls_boat
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat, ssl=True, verify_ssl=True, wait_connected=False)
    # (the refusal takes a TCP connection and half a TLS handshake to happen)
    await wait_for(lambda: integration_log(caplog, logging.WARNING), what="the refusal logged")
    await settle(hass, 0.5)
    engine = entry.runtime_data
    assert engine.connected is False
    assert st(hass, LINK) == "off" and st(hass, SWITCH) == "unavailable"
    warnings = integration_log(caplog, logging.WARNING)
    assert len(warnings) == 1 and "Cannot reach Signal K" in warnings[0], warnings
    assert "certificate" in warnings[0].lower(), "the log does not say why"
    # nothing gets through, a command included, and it says so
    with pytest.raises(HomeAssistantError, match="Signal K request failed"):
        await hass.services.async_call(DOMAIN, "disengage", {}, blocking=True)
    assert boat.sk.http_log == [] and boat.sk.put_log == []


async def test_unacknowledged_keypress_resets_a_wss_stream_too(
    hass: HomeAssistant, tls_boat, fast_reconnect
) -> None:
    """The stream reset after a keypress timeout works through the TLS layer."""
    boat = tls_boat
    in_auto(boat, 100.0)
    live(boat)
    entry = await setup_sk(hass, boat, ssl=True, verify_ssl=False)
    engine = entry.runtime_data
    boat.sk.ws_put_hook = lambda message: True    # swallowed: never answered
    with pytest.raises(HomeAssistantError, match="did not acknowledge the keypress"):
        await hass.services.async_call("button", "press", {"entity_id": STBD_1}, blocking=True)
    assert engine.connected is False
    await wait_for(lambda: not boat.sk.ws_clients, timeout=1.0, what="server sees the socket go")
    boat.sk.ws_put_hook = None
    await wait_for(lambda: engine.connected, timeout=5.0, what="reconnect")
    await settle(hass, 0.3)
    await hass.services.async_call("button", "press", {"entity_id": STBD_1}, blocking=True)
    assert boat.pilot.keys() == ["+1"]


async def test_rest_command_that_timed_out_is_withdrawn_from_an_https_connection_too(
    hass: HomeAssistant, tls_boat, monkeypatch
) -> None:
    """Withdrawing a REST command (see test_12_withdrawn_put.py) works through the TLS layer.

    The socket to reset is found underneath aiohttp's TLS transport, and the
    reset must not wait for a TLS goodbye that the stalled link cannot carry.
    """
    from custom_components.datahub_autopilot import signalk
    from tcp_proxy import TcpProxy

    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 2.0)
    boat = tls_boat
    live(boat)
    proxy = TcpProxy(boat.sk.host, boat.sk.port)
    await proxy.start()
    try:
        await setup_sk(hass, boat, ssl=True, verify_ssl=False, port=proxy.port)
        assert st(hass, SWITCH) == "off"
        proxy.hold_uplink()
        with pytest.raises(HomeAssistantError) as info:
            await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH},
                                           blocking=True)
        assert str(info.value) == (
            "Signal K request failed: no answer within 2 s (timed out); the request was "
            "withdrawn: nothing still queued on the Home Assistant side will be delivered, "
            "but what had already left it may still be carried out, even late"
        )
        # the one connection with data stuck on the link: the PUT, encrypted
        stuck = [c for c in proxy.connections if c.held]
        assert len(stuck) == 1
        await wait_for(lambda: stuck[0].ending is not None, timeout=1.0, what="socket ended")
        assert stuck[0].ending == "reset", "closed normally: the PUT is still delivered"
        proxy.release_uplink()
        await settle(hass, 0.6)
        assert rest_puts(boat) == [] and boat.pilot.commands == [], "the engage arrived late"
        assert boat.pilot.state == "standby"
    finally:
        await proxy.stop()


async def test_a_cancelled_rest_command_is_withdrawn_from_an_https_connection_too(
    hass: HomeAssistant, tls_boat, monkeypatch
) -> None:
    """The caller is cancelled with its PUT stuck on a TLS connection.

    Left to aiohttp, the cancellation closes the connection in the ordinary
    way, which over TLS first waits for the far end's goodbye: the socket
    stays open, and the request is delivered when the link recovers.
    """
    from custom_components.datahub_autopilot import signalk
    from tcp_proxy import TcpProxy

    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 5.0)
    boat = tls_boat
    live(boat)
    proxy = TcpProxy(boat.sk.host, boat.sk.port)
    await proxy.start()
    try:
        entry = await setup_sk(hass, boat, ssl=True, verify_ssl=False, port=proxy.port)
        assert st(hass, SWITCH) == "off"
        proxy.hold_uplink()
        engage = hass.async_create_task(
            hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
        )
        await wait_for(lambda: [c for c in proxy.connections if c.held],
                       what="the engage on the link")
        stuck = [c for c in proxy.connections if c.held]
        assert len(stuck) == 1
        engage.cancel()
        with pytest.raises(asyncio.CancelledError):
            await engage
        await wait_for(lambda: stuck[0].ending is not None, timeout=1.0, what="socket ended")
        assert stuck[0].ending == "reset", "closed normally: the PUT is still delivered"
        assert entry.runtime_data._puts == set()
        proxy.release_uplink()
        await settle(hass, 0.6)
        assert rest_puts(boat) == [] and boat.pilot.commands == [], "the engage arrived late"
        assert boat.pilot.state == "standby"
    finally:
        await proxy.stop()


async def test_ha_stop_withdraws_a_rest_command_from_an_https_connection_too(
    hass: HomeAssistant, tls_boat, monkeypatch
) -> None:
    """Home Assistant stops with a PUT stuck on a TLS connection.

    It closes its connector BEFORE it cancels the calls that are still
    running (an automation's or a script's: a tracked task, as here). Over
    TLS that close is not the end of the socket: asyncio waits up to 30 s for
    the far end's TLS goodbye with the request still queued, and aiohttp has
    let go of the connection by then. The engine still resets it when the
    call is cancelled; otherwise the pilot would engage after Home Assistant
    has gone.
    """
    from custom_components.datahub_autopilot import signalk
    from tcp_proxy import TcpProxy

    monkeypatch.setattr(signalk, "HTTP_TIMEOUT", 10.0)   # the real one: not what ends the call
    boat = tls_boat
    live(boat)
    proxy = TcpProxy(boat.sk.host, boat.sk.port)
    await proxy.start()
    try:
        entry = await setup_sk(hass, boat, ssl=True, verify_ssl=False, port=proxy.port)
        engine = entry.runtime_data
        assert st(hass, SWITCH) == "off"
        proxy.hold_uplink()
        engage = hass.async_create_task(
            hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
        )
        await wait_for(lambda: [c for c in proxy.connections if c.held],
                       what="the engage on the link")
        stuck = [c for c in proxy.connections if c.held]
        assert len(stuck) == 1
        await hass.async_stop()
        assert engage.done()
        engage.cancelled() or engage.exception()
        await wait_for(lambda: stuck[0].ending is not None, timeout=1.0, what="socket ended")
        assert stuck[0].ending == "reset", "closed normally: the PUT is still delivered"
        assert engine._puts == set() and engine._session.closed
        proxy.release_uplink()
        await asyncio.sleep(0.6)
        assert rest_puts(boat) == [] and boat.pilot.commands == [], "the engage arrived late"
        assert boat.pilot.state == "standby"
    finally:
        await proxy.stop()
