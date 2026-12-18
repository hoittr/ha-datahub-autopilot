"""Fixtures: a real Home Assistant core + the real integration + a fake boat.

These tests need Home Assistant (``pip install -r requirements-test.txt``).
Where it is not installed this directory collects nothing, so the pure unit
tests in ``tests/`` still run with nothing but pytest.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import types

import pytest

HERE = Path(__file__).parent
REPO = HERE.parent.parent
DOMAIN = "datahub_autopilot"

try:
    # Home Assistant first: from 2026.12 it must be imported before anything
    # imports httpx.
    import homeassistant  # noqa: F401
    import ha_plugin  # noqa: F401  (the test plugin, under either of its names)
except ImportError:  # pragma: no cover - the pure-test environment
    HAVE_HA = False
    collect_ignore_glob = ["test_*.py"]
else:
    HAVE_HA = True

if HAVE_HA:
    # The repository has no custom_components/__init__.py, so a plain
    # ``import custom_components`` would resolve to the regular package the
    # test plugin ships in its testing_config (a regular package beats a
    # namespace portion). Register the repository's directory explicitly
    # instead.
    _pkg = types.ModuleType("custom_components")
    _pkg.__path__ = [str(REPO / "custom_components")]  # type: ignore[attr-defined]
    sys.modules["custom_components"] = _pkg

    from fake_signalk import Boat  # noqa: E402

    def pytest_report_header(config: pytest.Config) -> list[str]:
        import aiohttp
        import homeassistant.const as ha_const

        return [
            f"homeassistant {ha_const.__version__}, aiohttp {aiohttp.__version__}, "
            f"python {sys.version.split()[0]}",
            f"integration under test: {REPO / 'custom_components' / DOMAIN}",
        ]

    @pytest.fixture(scope="session", autouse=True)
    def pycares_shutdown_thread() -> None:
        """Start pycares' own background thread before the first test.

        pycares (4.9 and later) parks one daemon thread for the life of the
        process the first time a DNS channel is created; Home Assistant's
        HTTP sessions create one. The test harness of Home Assistant 2024.6
        does not know that thread and fails the first test that happens to
        start it for "leaving a thread behind" (later harness versions let it
        pass). Started here, it is there before any test begins and is
        nobody's leftover.
        """
        try:
            import pycares
        except ImportError:  # not every Home Assistant version brings it
            return
        try:
            pycares.Channel()
        except Exception:  # noqa: BLE001 - best effort; the tests do not need it
            pass

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations(
        closed_websocket_heartbeat_timers, enable_custom_integrations
    ):
        """Let Home Assistant load custom_components/datahub_autopilot.

        ``closed_websocket_heartbeat_timers`` is named first on purpose. This
        fixture is what brings ``hass`` into every test, and pytest sets up a
        fixture's arguments in the order they are written: the sweep has to
        exist before Home Assistant does in order to be torn down after it.
        """
        yield

    @pytest.fixture(autouse=True)
    async def closed_websocket_heartbeat_timers(verify_cleanup):
        """Cancel the heartbeat timer aiohttp leaves on a CLOSED WebSocket.

        aiohttp 3.14 re-arms the heartbeat timer of a client WebSocket after
        ``close()``: the server's closing frame counts as "data received",
        which schedules a heartbeat reset on a socket that is already closed
        (3.11 does not). The timer fires once, finds the socket closed and
        does nothing, but Home Assistant's ``verify_cleanup`` fails a test for
        ANY timer left on the loop.

        Only that one case is forgiven: a heartbeat timer of a socket that is
        still open (a leaked connection), and every other timer, still fail.
        Depends on ``verify_cleanup`` so that it is torn down just before it,
        and is requested by ``auto_enable_custom_integrations`` ahead of
        ``hass`` so that it is torn down after Home Assistant has stopped:
        the engine closes its last socket while stopping, and a sweep before
        that would miss the timer that close leaves behind.
        """
        import aiohttp

        yield
        for _ in range(3):
            await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        for handle in list(getattr(loop, "_scheduled", ())):
            callback = getattr(handle, "_callback", None)
            owner = getattr(callback, "__self__", None)
            if (
                not handle.cancelled()
                and isinstance(owner, aiohttp.ClientWebSocketResponse)
                and owner.closed
                and getattr(callback, "__name__", "")
                in ("_send_heartbeat", "_pong_not_received")
            ):
                handle.cancel()

    @pytest.fixture
    async def boat(hass, socket_enabled):
        """A fake Signal K server with signalk-autopilot and an EV-1 in Standby."""
        b = Boat()
        await b.start()
        yield b
        await b.stop()

    @pytest.fixture
    async def bare_server(hass, socket_enabled):
        """A fake Signal K server with NO autopilot plugin and no pilot data."""
        b = Boat()
        await b.start(plugin=False, publish=False)
        yield b
        await b.stop()

    @pytest.fixture
    def fast_reconnect(monkeypatch: pytest.MonkeyPatch) -> float:
        """Shrink the 5 s first reconnect delay so reconnect tests are quick.

        The doubling stays: 0.2, 0.4, 0.8 ... s.
        """
        from custom_components.datahub_autopilot import signalk

        monkeypatch.setattr(signalk, "RECONNECT_DELAY", 0.2)
        return 0.2

    @pytest.fixture
    def fast_auth_retry(monkeypatch: pytest.MonkeyPatch) -> float:
        """Shrink the 60 s retry after an authentication failure."""
        from custom_components.datahub_autopilot import signalk

        monkeypatch.setattr(signalk, "AUTH_RETRY_DELAY", 0.3)
        return 0.3

    @pytest.fixture
    def key_sends(hass, monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, float]]:
        """One ``(stamped, sent)`` pair of ``time.monotonic()`` values per keypress.

        ``stamped`` is the moment the integration paces the next key from (its
        ``_last_keypress``), ``sent`` the moment it handed the key to its
        socket. Check them with ``helpers.assert_keys_paced``.

        Why not the times the fake server received the keys: an arrival is the
        send plus that key's transit, and on a loaded machine two transits
        differ by more than the few milliseconds a spacing check can allow.
        Even stamp-to-send, a handful of lines with no await in between, is
        stretched by milliseconds now and then (a garbage collection, the
        process losing its core). The stamps are the only clock the pacing is
        exact on.
        """
        import time

        import aiohttp

        pairs: list[tuple[float, float]] = []
        real = aiohttp.ClientWebSocketResponse.send_json

        async def send_json(self, data, *args, **kwargs):
            if isinstance(data, dict) and "put" in data:
                (entry,) = hass.config_entries.async_entries("datahub_autopilot")
                pairs.append((entry.runtime_data._last_keypress, time.monotonic()))
            return await real(self, data, *args, **kwargs)

        monkeypatch.setattr(aiohttp.ClientWebSocketResponse, "send_json", send_json)
        return pairs

    @pytest.fixture
    def short_stale(monkeypatch: pytest.MonkeyPatch) -> float:
        """Shrink the 10 s freshness window so staleness tests are quick."""
        from custom_components.datahub_autopilot import signalk

        monkeypatch.setattr(signalk, "STALE_AFTER", 1.5)
        return 1.5

    @pytest.fixture
    async def datahub(hass, socket_enabled, monkeypatch: pytest.MonkeyPatch):
        """A fake PredictWind DataHub; the integration's default ports point at it."""
        from custom_components.datahub_autopilot import config_flow, const

        from fake_datahub import FakeDataHub

        hub = FakeDataHub()
        await hub.start()
        # The config flow probes DEFAULT_TCP_PORT (11102) and the engine reads its
        # ports from DEFAULT_OPTIONS; point both at the fake's ephemeral ports.
        monkeypatch.setattr(config_flow, "DEFAULT_TCP_PORT", hub.tcp_port)
        monkeypatch.setitem(const.DEFAULT_OPTIONS, const.CONF_TCP_PORT, hub.tcp_port)
        monkeypatch.setitem(const.DEFAULT_OPTIONS, const.CONF_UDP_PORT, hub.udp_port)
        yield hub
        await hub.stop()
