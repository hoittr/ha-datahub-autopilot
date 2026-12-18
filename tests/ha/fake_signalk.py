"""Fake Signal K server + signalk-autopilot plugin + Raymarine EV-1, for the HA tests.

Everything here is modelled on the ground-truth sources (signalk-server 2.37.0,
@signalk/signalk-autopilot 2.6.0, @signalk/n2k-signalk 4.7.0), read but never
executed, and on behaviour measured on the real server and plugin:

  signalk-server 2.37.0
    dist/interfaces/rest.js:139-251      GET /signalk, GET /signalk/v1/api/...
    dist/put.js:88-112, 365-486          PUT /signalk/v1/api/... -> putPath
    dist/requestResponse.js:21-106       request registry / reply shape
    dist/serverroutes.js:579-591         GET /signalk/v1/requests/:id
    dist/interfaces/ws.js:262-415        connection, hello, subscribe
    dist/interfaces/ws.js:455-468        put over the stream socket, replies
                                         {requestId, state, statusCode, ...}
    dist/index.js:188-193                GET /signalk/v2/features (plugin list)
    dist/tokensecurity.js:648-676        GET /skServer/loginStatus
    dist/interfaces/ws.js:597-650        primus authorize (token handling)
    dist/subscriptionmanager.js:244-391  subscribe rows, cache bootstrap (one
                                         delta per SOURCE, original timestamp),
                                         period -> bufferWithTime, flushed one
                                         value per source, newest source first
    dist/tokensecurity.js:318-333        writeAuthenticationMiddleware (401)
    dist/tokensecurity.js:431-461        POST /signalk/v1/auth/login
    dist/tokensecurity.js:923-960        filterReadDelta (no principal -> null)
    dist/tokensecurity.js:961-974        verifyWS: at most once per 60 s the
                                         socket's token is checked again and
                                         its principal refreshed (a changed
                                         permission reaches an open socket)
    dist/tokensecurity.js:993-1056       authorizeWS
    dist/tokensecurity.js:1154-1233      http_authorize
    dist/dummysecurity.js                security disabled: no login route
  @signalk/server-api fullsignalk.js     addValue/setMessage: the REST leaf is
                                         {value, $source, timestamp, pgn?} of
                                         the last writer; with a second source
                                         it also has values: {<$source>:
                                         {value, timestamp, pgn?}}. A write
                                         without a pgn (a plugin's) leaves the
                                         top-level pgn of an earlier bus write
                                         in place.
  @signalk/signalk-autopilot 2.6.0
    src/index.ts:160-182                 the six PUT handlers
    src/raymarinen2k.ts:285-492          handler logic, exact messages
    src/raymarinen2k.ts:687-718          verifyChange (1 s poll, strict ===)
    "Enable Autopilot V2 API" (default)  the plugin re-emits the pilot state on
                                         the same path as $source raymarineN2K,
                                         WITHOUT a source object, up to 500 ms late
  @signalk/n2k-signalk 4.7.0
    raymarine/65379.js                   pilot mode -> steering.autopilot.state
    raymarine/65360.js                   locked heading (truthy filter)
  @canboat/ts-pgns canboat.json          PGN 65360 field 6 resolution 0.0001 rad

Data shapes (hello, delta, source object, 404 bodies) were additionally
observed read-only on the real Cerbo (GET + WebSocket subscribe only).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Awaitable, Callable

from aiohttp import WSMsgType, web

SELF_ID = "urn:mrn:signalk:uuid:0f1e2d3c-0000-4000-8000-4b5a69788796"
SELF_CONTEXT = f"vessels.{SELF_ID}"

EV1_REF = "N2K.c1a2b3c4d5e6f708"
GPS_REF = "N2K.c0f0826de762e8ca"
# $source of the plugin's own re-emission of the pilot state (V2 API echo).
ECHO_REF = "raymarineN2K"

PATH_STATE = "steering.autopilot.state"
PATH_TARGET = "steering.autopilot.target.headingMagnetic"
PATH_TARGET_WIND = "steering.autopilot.target.windAngleApparent"
PATH_HEADING = "navigation.headingMagnetic"
PATH_SOG = "navigation.speedOverGround"
PATH_RUDDER = "steering.rudderAngle"

_UNDEFINED = object()

PERMISSION_DENIED = (
    "You do not have permission to view this resource, "
    "<a href='/admin/#/login'>Please Login</a>"
)
LOGIN_FAILED_MESSAGE = "Invalid username/password"
LOGIN_RATE_LIMIT_MESSAGE = (
    "Too many login attempts from this IP, please try again later"
)


def iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"


def now_iso() -> str:
    return iso(datetime.now(UTC))


def iso_ago(seconds: float) -> str:
    """Timestamp ``seconds`` in the past (negative: in the future)."""
    return iso(datetime.now(UTC) - timedelta(seconds=seconds))


def iso_shift(timestamp: str, seconds: float) -> str:
    """An ISO 'Z' timestamp moved by ``seconds``."""
    when = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    return iso(when + timedelta(seconds=seconds))


def js_str(value: Any) -> str:
    """Format a value the way a JS template literal would."""
    if value is _UNDEFINED:
        return "undefined"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def js_strict_equal(a: Any, b: Any) -> bool:
    """JavaScript === for the scalar types that reach verifyChange."""
    if a is _UNDEFINED or b is _UNDEFINED:
        return False
    num = (int, float)
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, num) and isinstance(b, num):
        return float(a) == float(b)
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    return a is b


def wildcard_match(pattern: str, path: str) -> bool:
    if pattern == path or pattern == "*":
        return True
    if pattern.endswith(".*"):
        return path.startswith(pattern[:-1])
    return False


class _WsClient:
    def __init__(self, ws: web.WebSocketResponse, principal: dict | None, token: str | None,
                 stream_all: bool, remote: str | None) -> None:
        self.ws = ws
        self.principal = principal
        self.token = token
        self.stream_all = stream_all
        self.remote = remote
        self.rows: list[dict[str, Any]] = []
        self.buffers: dict[tuple[int, str], list[dict]] = {}
        self.timers: dict[tuple[int, str], asyncio.TimerHandle] = {}
        self.sent: list[dict] = []
        self.received: list[Any] = []
        self.last_verify: float | None = None


class FakeSignalK:
    """A Signal K server good enough to be mistaken for 2.37.0 by this integration."""

    def __init__(self) -> None:
        self.version = "2.37.0"
        self.name = "signalk-server"
        self.server_start_id = str(uuid.uuid4())
        self.host = "127.0.0.1"
        self.port = 0
        # set by start(ssl_context=...): the server then speaks https / wss
        self.ssl_context: Any = None
        self._runner: web.AppRunner | None = None
        # every request handler that is still running (see stop())
        self._handler_tasks: set[asyncio.Task] = set()

        # full data model for vessels.self: path -> leaf last written (what
        # app.getSelfPath and the REST API serve)
        self.values: dict[str, dict[str, Any]] = {}
        # delta cache: path -> {$source: leaf}. One cached value per source,
        # each replayed on subscribe with its original timestamp.
        self.sources: dict[str, dict[str, dict[str, Any]]] = {}
        # called for every ingested value (how a plugin watches a path)
        self.listeners: list[Callable[[str, dict[str, Any]], None]] = []
        # seconds the server's clock is ahead of the real one (negative:
        # behind). A Cerbo without a GPS fix or network time can be off by
        # days; every timestamp it produces is then off by the same amount.
        self.clock_offset = 0.0
        # the hello carries the server clock; False drops it (old servers)
        self.hello_timestamp = True
        # seconds added to the clock in the hello of the NEXT connections, one
        # entry per connection (simulates the server clock being stepped back
        # right after a client connected: its data then looks that much older)
        self.hello_skew: list[float] = []
        # GET /signalk/v2/features exists (False: 404, like older servers)
        self.features_supported = True
        # plugins as GET /signalk/v2/features lists them
        self.plugins: dict[str, dict[str, Any]] = {}
        # PUT handlers: path -> {source: handler(context, path, value, cb)}
        self.put_handlers: dict[str, dict[str, Callable]] = {}
        self.requests: dict[str, dict[str, Any]] = {}
        self.ws_clients: set[_WsClient] = set()
        self.max_concurrent_ws = 0

        # --- security (tokensecurity.js) ---
        self.security_enabled = False
        self.allow_readonly = False
        self.users: dict[str, dict[str, str]] = {}
        self.tokens: dict[str, dict[str, Any]] = {}
        self.token_ttl: float | None = None  # seconds; None == expiration NEVER
        self.login_window_s = 600.0
        self.login_max = 100
        # Retry-After of the 429 once the limiter has tripped (seconds)
        self.login_retry_after = "600"
        # verifyWS re-authorizes a socket at most once per 60 s, and only when
        # some delta passes through the server (tokensecurity.js:961-974)
        self.ws_verify_interval = 60.0
        self._login_times: list[float] = []

        # --- subscription period handling ---
        # 0 -> deliver immediately (deterministic tests); 1.0 -> real
        # bufferWithTime(period) latency (subscriptionmanager.js:308-325).
        self.period_scale = 0.0

        # --- fault injection ---
        # awaited before every HTTP request; may return a response or raise
        self.http_hook: Callable[[web.Request], Awaitable[web.StreamResponse | None]] | None = None
        # called with every put received on a stream socket; returning True
        # swallows it (logged, never handled, never answered)
        self.ws_put_hook: Callable[[dict[str, Any]], bool] | None = None
        self.ws_autoping = True

        # --- logs for assertions ---
        self.http_log: list[dict[str, Any]] = []
        self.put_log: list[dict[str, Any]] = []
        self.login_log: list[dict[str, Any]] = []
        self.ws_connect_log: list[dict[str, Any]] = []
        self.ws_message_log: list[Any] = []
        self.console: list[str] = []

    # ------------------------------------------------------------------ lifecycle

    async def start(self, port: int = 0, ssl_context: Any = None) -> None:
        """Listen on 127.0.0.1. With ``ssl_context`` the server speaks https/wss."""
        if ssl_context is not None:
            self.ssl_context = ssl_context
        app = web.Application(middlewares=[self._middleware])
        app.router.add_get("/signalk", self._get_discovery)
        app.router.add_get("/signalk/v1/stream", self._ws_handler)
        app.router.add_get("/signalk/v1/api/{tail:.*}", self._get_api)
        app.router.add_put("/signalk/v1/api/{tail:.*}", self._put_api)
        app.router.add_get("/signalk/v1/requests/{rid}", self._get_request)
        app.router.add_post("/signalk/v1/auth/login", self._post_login)
        app.router.add_get("/skServer/loginStatus", self._get_login_status)
        app.router.add_get("/signalk/v2/features", self._get_features)
        app.router.add_route("*", "/{tail:.*}", self._not_found)
        self._runner = web.AppRunner(app, shutdown_timeout=0.2)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, port, ssl_context=self.ssl_context)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        await self.drop_ws()
        if self._runner is not None:
            await self._stop_accepting()
            await self._runner.cleanup()
            self._runner = None
        # A handler whose connection was aborted under it (a fault-injection
        # hook does that) is no longer the runner's to wait for: aiohttp 3.9
        # forgets the connection and leaves the handler running. End it here,
        # so that no test leaves a task behind.
        current = asyncio.current_task()
        orphans = [t for t in self._handler_tasks if not t.done() and t is not current]
        for task in orphans:
            task.cancel()
        if orphans:
            await asyncio.gather(*orphans, return_exceptions=True)
            # (one more turn of the loop for aiohttp's own wrapper task)
            await asyncio.sleep(0)

    async def _stop_accepting(self) -> None:
        """Take the listening sockets off the loop before the server closes.

        asyncio accepts a connection in one loop turn and gives it its
        transport, and its place in the Server, in a task that runs in the
        next. A ``Server.close()`` between the two makes that task fail an
        assertion inside asyncio ("Error on transport creation for incoming
        connection"), and Home Assistant's test harness fails the test that
        is being torn down for it. Home Assistant is still running when a
        fake server stops, and may be connecting at that very moment.

        So: no further accept from here on, and three turns for the
        connections already accepted (transport, ``connection_made``, the
        handler's first step). No I/O is involved in those, so the count is
        exact, not a guess. What the kernel has queued and nobody accepted is
        reset when the socket closes: to the client, a server that went away.
        """
        assert self._runner is not None
        loop = asyncio.get_running_loop()
        for site in self._runner.sites:
            # (aiohttp keeps a site's asyncio Server in a private attribute)
            server = site._server  # noqa: SLF001
            for sock in server.sockets if server is not None else ():
                loop.remove_reader(sock.fileno())
        for _ in range(3):
            await asyncio.sleep(0)

    async def restart(self) -> None:
        """Stop and start again on the same port (state is kept)."""
        port = self.port
        await self.stop()
        self.server_start_id = str(uuid.uuid4())
        await self.start(port)

    async def drop_ws(self) -> None:
        """Close every WebSocket from the server side."""
        for client in list(self.ws_clients):
            for timer in client.timers.values():
                timer.cancel()
            client.timers.clear()
            with contextlib.suppress(Exception):
                await client.ws.close()
        self.ws_clients.clear()

    def kill_ws(self) -> None:
        """Abort every WebSocket transport without a close frame (link loss)."""
        for client in list(self.ws_clients):
            for timer in client.timers.values():
                timer.cancel()
            client.timers.clear()
            transport = client.ws._req.transport if client.ws._req is not None else None
            if transport is not None:
                transport.abort()

    def now_iso(self, ahead: float = 0.0) -> str:
        """The server's clock (``ahead`` seconds from now) as it stamps values."""
        return iso_ago(-(self.clock_offset + ahead))

    @property
    def base_url(self) -> str:
        scheme = "https" if self.ssl_context is not None else "http"
        return f"{scheme}://{self.host}:{self.port}"

    # ------------------------------------------------------------------ data model

    def set_value(self, path: str, value: Any, *, ref: str = EV1_REF, src: str = "204",
                  pgn: int | None = None, timestamp: str | None = None,
                  emit: bool = True, n2k: bool = True) -> None:
        """Ingest one value like app.handleMessage would, and fan it out.

        ``n2k=False`` ingests it the way a plugin's app.handleMessage does:
        under ``$source`` ref with NO ``source`` object.
        ``emit=False`` changes the server's model silently (no delta, no
        listeners): the way to make the server disagree with what was streamed.
        """
        leaf: dict[str, Any] = {
            "value": value,
            "$source": ref,
            "timestamp": timestamp or self.now_iso(),
        }
        if n2k:
            leaf["source"] = {
                "label": "N2K",
                "type": "NMEA2000",
                "pgn": pgn,
                "src": src,
                "canName": ref.split(".", 1)[-1],
                "deviceInstance": 53,
            }
            if pgn is not None:
                leaf["pgn"] = pgn
        self.values[path] = leaf
        self.sources.setdefault(path, {})[ref] = leaf
        if emit:
            for client in list(self.ws_clients):
                self._route(client, path, leaf)
            for listener in list(self.listeners):
                listener(path, leaf)

    def remove_value(self, path: str) -> None:
        self.values.pop(path, None)
        self.sources.pop(path, None)

    def get_self_path(self, dotted: str) -> Any:
        """app.getSelfPath('a.b.value') -> value or undefined."""
        if dotted.endswith(".value"):
            leaf = self.values.get(dotted[: -len(".value")])
            return _UNDEFINED if leaf is None else leaf["value"]
        if dotted == "notifications.autopilot":
            out = {
                p.rsplit(".", 1)[-1]: leaf
                for p, leaf in self.values.items()
                if p.startswith("notifications.autopilot.")
            }
            return out or _UNDEFINED
        leaf = self.values.get(dotted)
        return _UNDEFINED if leaf is None else leaf

    def _delta(self, path: str, leaf: dict[str, Any]) -> dict[str, Any]:
        update: dict[str, Any] = {
            "$source": leaf["$source"],
            "timestamp": leaf["timestamp"],
            "values": [{"path": path, "value": leaf["value"]}],
        }
        if "source" in leaf:
            update["source"] = leaf["source"]
        return {"context": SELF_CONTEXT, "updates": [update]}

    # ------------------------------------------------------------------ ws fan-out

    def _verify_ws(self, client: _WsClient) -> bool:
        """onChange -> securityStrategy.verifyWS(spark.request); False == socket ended."""
        if not self.security_enabled:
            return True
        now = time.monotonic()
        if client.last_verify is None:
            client.last_verify = now
            return True
        if now - client.last_verify <= self.ws_verify_interval:
            return True
        client.last_verify = now
        reason = None
        if client.token is not None:
            if not self._token_valid(client.token):
                reason = "jwt expired"
        elif not self.allow_readonly:
            reason = "Missing access token"
        if reason is None:
            # authorizeWS(req) again: req.skPrincipal is rebuilt from the user
            # as configured NOW, so a changed permission takes effect here.
            if client.token is not None:
                client.principal = self._principal_for(client.token)
            else:
                client.principal = {"identifier": "AUTO", "permissions": "readonly"}
            return True
        # handleVerifyWSError -> spark.end('{message: ...}', {reconnect: true})
        self.console.append(f"WebSocket security error for {client.remote}: {reason}")
        asyncio.get_running_loop().create_task(self._end_client(client))
        return False

    def _route(self, client: _WsClient, path: str, leaf: dict[str, Any]) -> None:
        if not self._verify_ws(client):
            return
        if client.stream_all:
            self._send(client, self._delta(path, leaf))
            return
        for index, row in enumerate(client.rows):
            if not wildcard_match(row.get("path", "*"), path):
                continue
            period = row.get("period")
            if not period or self.period_scale <= 0:
                self._send(client, self._delta(path, leaf))
                continue
            # bufferWithTime(period): the timer starts with the first value in
            # an empty buffer; on flush one value per $source is sent, taken
            # from the reversed buffer: newest source FIRST, stalest LAST.
            key = (index, path)
            buf = client.buffers.setdefault(key, [])
            buf.append(leaf)
            if key not in client.timers:
                delay = float(period) / 1000.0 * self.period_scale
                client.timers[key] = asyncio.get_running_loop().call_later(
                    delay, self._flush, client, key, path
                )

    def _flush(self, client: _WsClient, key: tuple[int, str], path: str) -> None:
        client.timers.pop(key, None)
        buf = client.buffers.pop(key, [])
        seen: set[str] = set()
        for leaf in reversed(buf):
            if leaf["$source"] in seen:
                continue
            seen.add(leaf["$source"])
            self._send(client, self._delta(path, leaf))

    def _send(self, client: _WsClient, message: dict[str, Any]) -> None:
        if client.ws.closed:
            return
        if self.security_enabled and client.principal is None:
            # filterReadDelta: no principal -> null -> nothing is sent
            return
        client.sent.append(message)
        task = asyncio.get_running_loop().create_task(self._safe_send(client, message))
        task.add_done_callback(lambda _t: None)

    async def _safe_send(self, client: _WsClient, message: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            await client.ws.send_str(json.dumps(message))

    async def _end_client(self, client: _WsClient) -> None:
        with contextlib.suppress(Exception):
            await client.ws.send_str(
                '{message: "Connection disconnected by security constraint"}'
            )
            await client.ws.close()

    # ------------------------------------------------------------------ security

    def enable_security(self, *, allow_readonly: bool = False,
                        users: dict[str, dict[str, str]] | None = None,
                        token_ttl: float | None = None) -> None:
        self.security_enabled = True
        self.allow_readonly = allow_readonly
        self.token_ttl = token_ttl
        if users is not None:
            self.users = users

    def _token_valid(self, token: str) -> bool:
        info = self.tokens.get(token)
        if info is None:
            return False
        return info["expires"] is None or time.monotonic() < info["expires"]

    def expire_all_tokens(self) -> None:
        for info in self.tokens.values():
            info["expires"] = time.monotonic() - 1

    def ws_verify_due(self) -> None:
        """The next delta re-checks every open stream, whenever each was last checked.

        "A minute has passed since verifyWS last looked", said outright: the
        real interval starts with whichever delta the server happened to check
        a socket on last (the plugin's late echo of a value is one too), so a
        test that only waits it out depends on when that delta came through.
        """
        for client in self.ws_clients:
            client.last_verify = time.monotonic() - self.ws_verify_interval - 1.0

    @staticmethod
    def _token_from_headers(request: web.Request) -> str | None:
        header = request.headers.get("Authorization") or request.headers.get(
            "X-Authorization"
        )
        if header and header.startswith("Bearer "):
            return header[len("Bearer "):]
        if header and header.startswith("JWT "):
            return header[len("JWT "):]
        return None

    def _principal_for(self, token: str) -> dict[str, str] | None:
        info = self.tokens.get(token)
        if info is None or not self._token_valid(token):
            return None
        user = self.users.get(info["user"])
        if user is None:
            return None
        return {"identifier": info["user"], "permissions": user["type"]}

    def _http_authorize(self, request: web.Request) -> tuple[dict | None, web.Response | None]:
        """tokensecurity.js http_authorize(false): cookie first, then header."""
        if not self.security_enabled:
            return None, None
        token = request.cookies.get("JAUTHENTICATION") or self._token_from_headers(request)
        if token:
            principal = self._principal_for(token)
            if principal is not None:
                return principal, None
            resp = web.Response(status=401, text="bad auth token")
            resp.del_cookie("JAUTHENTICATION")
            resp.del_cookie("skLoginInfo")
            return None, resp
        if self.allow_readonly:
            return {"identifier": "AUTO", "permissions": "readonly"}, None
        return None, web.Response(status=401, text="Unauthorized")

    # ------------------------------------------------------------------ http

    @web.middleware
    async def _middleware(self, request: web.Request, handler):
        task = asyncio.current_task()
        if task is not None:
            self._handler_tasks.add(task)
            task.add_done_callback(self._handler_tasks.discard)
        entry = {"method": request.method, "path": request.path, "status": None,
                 "auth": request.headers.get("Authorization"),
                 "cookie": request.headers.get("Cookie")}
        self.http_log.append(entry)
        if self.http_hook is not None:
            resp = await self.http_hook(request)
            if resp is not None:
                entry["status"] = resp.status
                return resp
        resp = await handler(request)
        entry["status"] = resp.status
        return resp

    async def _not_found(self, request: web.Request) -> web.Response:
        return self._cannot(request)

    @staticmethod
    def _cannot(request: web.Request) -> web.Response:
        body = (
            '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            "<title>Error</title>\n</head>\n<body>\n"
            f"<pre>Cannot {request.method} {request.path}</pre>\n</body>\n</html>\n"
        )
        return web.Response(status=404, text=body, content_type="text/html")

    async def _get_discovery(self, request: web.Request) -> web.Response:
        host = request.headers.get("Host", f"{self.host}:{self.port}")
        return web.json_response(
            {
                "endpoints": {
                    "v1": {
                        "version": self.version,
                        "signalk-http": f"http://{host}/signalk/v1/api/",
                        "signalk-ws": f"ws://{host}/signalk/v1/stream",
                        "signalk-tcp": f"tcp://{host.split(':')[0]}:8375",
                    }
                },
                "server": {"id": "signalk-server-node", "version": self.version},
            }
        )

    async def _get_login_status(self, request: web.Request) -> web.Response:
        """GET /skServer/loginStatus: answered without credentials too."""
        if not self.security_enabled:
            # dummysecurity.js getLoginStatus
            return web.json_response(
                {
                    "status": "notLoggedIn",
                    "readOnlyAccess": False,
                    "authenticationRequired": False,
                }
            )
        # tokensecurity.js getLoginStatus
        result: dict[str, Any] = {
            "status": "notLoggedIn",
            "readOnlyAccess": self.allow_readonly,
            "authenticationRequired": True,
            "allowNewUserRegistration": False,
            "allowDeviceAccessRequests": True,
        }
        token = request.cookies.get("JAUTHENTICATION") or self._token_from_headers(request)
        if token:
            principal = self._principal_for(token)
            if principal is None:
                return web.Response(status=401, text="bad auth token")
            result.update(
                status="loggedIn",
                userLevel=principal["permissions"],
                username=principal["identifier"],
            )
        if not self.users:
            result["noUsers"] = True
        return web.json_response(result)

    async def _get_features(self, request: web.Request) -> web.Response:
        """GET /signalk/v2/features -> {apis, plugins: [{id, name, version, enabled}]}."""
        if not self.features_supported:
            return self._cannot(request)
        _principal, denied = self._http_authorize(request)
        if denied is not None:
            return denied
        wanted = request.query.get("enabled")
        enabled = True if wanted in ("true", "1") else False if wanted in ("false", "0") else None
        plugins = [
            {"id": pid, "name": info["name"], "version": info["version"],
             "enabled": bool(info.get("enabled"))}
            for pid, info in self.plugins.items()
        ]
        if enabled is not None:
            plugins = [p for p in plugins if p["enabled"] is enabled]
        apis = ["resources", "course", "weather", "autopilot", "radar", "ble", "history",
                "tracks", "notifications"]
        return web.json_response({"apis": [] if enabled is False else apis, "plugins": plugins})

    def _tree(self) -> dict[str, Any]:
        """The full model as REST serves it (fullsignalk.js addValue/setMessage)."""
        root: dict[str, Any] = {}
        for path, leaf in self.values.items():
            node = root
            for part in path.split("."):
                node = node.setdefault(part, {})
            node.update(
                {k: v for k, v in leaf.items() if k in ("value", "$source", "timestamp", "pgn")}
            )
            by_source = self.sources.get(path) or {}
            if len(by_source) > 1:
                # A second source: every source keeps its own entry under
                # `values`; the top level is the last writer's. A write
                # without a pgn does not clear the pgn an earlier bus write
                # left at the top level.
                node["values"] = {
                    ref: {k: v for k, v in other.items() if k in ("value", "timestamp", "pgn")}
                    for ref, other in by_source.items()
                }
                if "pgn" not in leaf:
                    lingering = [o["pgn"] for o in by_source.values() if "pgn" in o]
                    if lingering:
                        node["pgn"] = lingering[-1]
        return root

    async def _get_api(self, request: web.Request) -> web.Response:
        _principal, denied = self._http_authorize(request)
        if denied is not None:
            return denied
        tail = request.match_info["tail"].rstrip("/")
        parts = [p for p in tail.split("/") if p]
        if parts == ["self"]:
            return web.json_response(SELF_CONTEXT)
        node: Any = {"vessels": {SELF_ID: self._tree()}}
        parts = [SELF_ID if p == "self" else p for p in parts]
        for part in parts:
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return self._cannot(request)
        return web.json_response(node)

    async def _post_login(self, request: web.Request) -> web.Response:
        if not self.security_enabled:
            # dummysecurity.js registers no login route at all
            return self._cannot(request)
        now = time.monotonic()
        self._login_times = [t for t in self._login_times if now - t < self.login_window_s]
        self._login_times.append(now)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        name, password = body.get("username"), body.get("password")
        record = {"username": name, "ok": False, "status": None}
        self.login_log.append(record)
        if len(self._login_times) > self.login_max:
            record["status"] = 429
            return web.json_response(
                {"message": LOGIN_RATE_LIMIT_MESSAGE}, status=429,
                headers={"Retry-After": self.login_retry_after},
            )
        user = self.users.get(name.strip()) if isinstance(name, str) else None
        if user is None or not isinstance(password, str) or user["password"] != password:
            record["status"] = 401
            return web.json_response(
                {"statusCode": 401, "message": LOGIN_FAILED_MESSAGE}, status=401
            )
        token = "fake-jwt." + secrets.token_hex(16)
        self.tokens[token] = {
            "user": name.strip(),
            "expires": None if self.token_ttl is None else now + self.token_ttl,
        }
        record.update(ok=True, status=200, token=token)
        resp = web.json_response(
            {"timeToLive": None if self.token_ttl is None else int(self.token_ttl),
             "token": token}
        )
        resp.set_cookie("JAUTHENTICATION", token, httponly=True, samesite="Strict")
        resp.set_cookie(
            "skLoginInfo", json.dumps({"status": "loggedIn", "user": name.strip()}),
            samesite="Strict",
        )
        return resp

    # --- request registry (requestResponse.js) ---

    def _create_request(self, context: str, path: str, value: Any, user: str | None,
                        rid: str | None = None,
                        update_cb: Callable[[dict], None] | None = None) -> dict:
        rid = rid or str(uuid.uuid4())
        req = {
            "requestId": rid,
            "type": "put",
            "state": "PENDING",
            "statusCode": 202,
            "message": None,
            "user": user,
            "clientRequest": {"context": context, "put": {"path": path, "value": value}},
            # requestResponse.js: called with the reply on EVERY update of the
            # request (this is how a put over the stream socket is answered)
            "updateCb": update_cb,
        }
        self.requests[rid] = req
        return req

    @staticmethod
    def _reply(req: dict) -> dict:
        reply = {
            "state": req["state"],
            "requestId": req["requestId"],
            "statusCode": req["statusCode"],
            "href": f"/signalk/v1/requests/{req['requestId']}",
        }
        # JSON.stringify drops undefined members
        if req.get("message"):
            reply["message"] = req["message"]
        if req.get("user"):
            reply["user"] = req["user"]
        return reply

    def _update_request(self, rid: str, state: str | None, result: dict) -> dict:
        req = self.requests[rid]
        if state:
            req["state"] = state
        if result.get("statusCode") is not None:
            req["statusCode"] = result["statusCode"]
        if result.get("message"):
            req["message"] = result["message"]
        reply = self._reply(req)
        if req.get("updateCb") is not None:
            req["updateCb"](dict(reply))
        return reply

    def _put_path(self, req: dict, context: str, path: str, value: Any,
                  source: str | None, allowed: bool) -> dict:
        """put.js putPath after createRequest: returns the first reply.

        Later replies of a PENDING request go through the request's updateCb
        (stream socket) or are fetched from /signalk/v1/requests/<id> (REST).
        """
        rid = req["requestId"]
        if not allowed:
            # securityStrategy.shouldAllowPut(...) === false
            return self._update_request(rid, "COMPLETED", {"statusCode": 403})
        handlers = self.put_handlers.get(path) or {}
        handler = None
        if handlers:
            if source:
                handler = handlers.get(source)
            elif len(handlers) == 1:
                handler = next(iter(handlers.values()))
            else:
                return self._update_request(rid, "COMPLETED", {
                    "statusCode": 400,
                    "message": "there are multiple sources for the given path, but no "
                               "source was specified in the request"})
        if handler is None:
            return self._update_request(
                rid, "COMPLETED",
                {"statusCode": 405, "message": f"PUT not supported for {path}"},
            )

        def callback(result: dict) -> None:
            self._fix_reply(result)
            self._update_request(rid, result.get("state"), result)

        try:
            result = handler(context, path, value, callback)
        except Exception as err:  # noqa: BLE001 - Promise .catch in putPath
            return self._update_request(
                rid, "COMPLETED", {"statusCode": 500, "message": str(err)})
        self._fix_reply(result)
        reply = self._update_request(rid, result.get("state"), result)
        if reply["state"] == "PENDING":
            reply["action"] = {"href": reply["href"]}
        return reply

    def _process_ws_put(self, client: _WsClient, msg: dict[str, Any]) -> None:
        """ws.js processPutRequest: a put on the stream socket.

        Every update of the request is written back to the same socket as
        {requestId, state, statusCode, href, message?}. The socket's
        principal (fixed at the handshake) decides whether it may write.
        """
        put = msg["put"]
        path, value = put.get("path"), put.get("value")
        context = msg.get("context") or "vessels.self"
        self.put_log.append(
            {"context": context, "path": path, "value": value, "via": "ws",
             "auth": None, "t": time.monotonic(), "requestId": msg.get("requestId")}
        )
        allowed = (not self.security_enabled) or (
            client.principal is not None
            and client.principal["permissions"] in ("admin", "readwrite")
        )

        def write(reply: dict) -> None:
            # spark.write(reply): not subject to the read filter of deltas
            if not client.ws.closed:
                client.sent.append(reply)
                task = asyncio.get_running_loop().create_task(
                    self._safe_send(client, reply))
                task.add_done_callback(lambda _t: None)

        req = self._create_request(
            context, path, value,
            client.principal["identifier"] if client.principal else None,
            rid=msg.get("requestId"), update_cb=write,
        )
        if self.ws_put_hook is not None and self.ws_put_hook(msg):
            return  # fault injection: the request is swallowed, never answered
        self._put_path(req, context, path, value, put.get("source"), allowed)

    async def _put_api(self, request: web.Request) -> web.Response:
        principal, denied = self._http_authorize(request)
        if denied is not None:
            return denied
        if self.security_enabled and (
            principal is None or principal["permissions"] not in ("admin", "readwrite")
        ):
            # writeAuthenticationMiddleware -> handlePermissionDenied
            return web.Response(status=401, text=PERMISSION_DENIED)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict) or "value" not in body:
            return web.Response(status=400, text="input is missing a value")
        parts = [p for p in request.match_info["tail"].rstrip("/").split("/") if p]
        if len(parts) < 3:
            return web.Response(status=400, text="invalid path")
        context = f"{parts[0]}.{parts[1]}"
        path = ".".join(parts[2:])
        value = body["value"]
        self.put_log.append(
            {"context": context, "path": path, "value": value, "via": "rest",
             "auth": request.headers.get("Authorization"), "t": time.monotonic()}
        )
        req = self._create_request(context, path, value,
                                   principal["identifier"] if principal else None)
        reply = self._put_path(req, context, path, value, body.get("source"), True)
        return web.json_response(reply, status=reply["statusCode"])

    @staticmethod
    def _fix_reply(reply: dict) -> None:
        if reply.get("state") == "FAILURE":
            reply["state"] = "COMPLETED"
            reply["statusCode"] = 502
        elif reply.get("state") == "SUCCESS":
            reply["state"] = "COMPLETED"
            reply["statusCode"] = 200

    async def _get_request(self, request: web.Request) -> web.Response:
        req = self.requests.get(request.match_info["rid"])
        if req is None:
            return web.Response(status=500, text="Unable to check request: not found")
        return web.json_response(self._reply(req))

    # ------------------------------------------------------------------ websocket

    async def _ws_handler(self, request: web.Request) -> web.StreamResponse:
        record: dict[str, Any] = {
            "query": dict(request.query),
            "auth": request.headers.get("Authorization"),
            "cookie": request.headers.get("Cookie"),
            "accepted": False,
            "t": time.monotonic(),
        }
        self.ws_connect_log.append(record)
        principal: dict | None = None
        token: str | None = None
        if self.security_enabled:
            token = (
                request.query.get("token")
                or self._token_from_headers(request)
                or request.cookies.get("JAUTHENTICATION")
            )
            if token:
                principal = self._principal_for(token)
                if principal is None:
                    # InvalidTokenError / TokenExpiredError -> authorized(error)
                    record["status"] = 401
                    return web.Response(status=401, text="Invalid access token")
            elif self.allow_readonly:
                principal = {"identifier": "AUTO", "permissions": "readonly"}
            # else: 'Missing access token' is a plain Error -> connection is
            # still allowed (ws.js:643-647) but there is no principal.
        ws = web.WebSocketResponse(autoping=self.ws_autoping)
        await ws.prepare(request)
        record["accepted"] = True
        subscribe = request.query.get("subscribe")
        client = _WsClient(ws, principal, token,
                           stream_all=subscribe in (None, "self", "all"),
                           remote=request.remote)
        self.ws_clients.add(client)
        self.max_concurrent_ws = max(self.max_concurrent_ws, len(self.ws_clients))
        hello = {
            "name": self.name,
            "version": self.version,
            "self": SELF_CONTEXT,
            "roles": ["master", "main"],
            # the server's clock, now
            "timestamp": self.now_iso(self.hello_skew.pop(0) if self.hello_skew else 0.0),
            "serverStartId": self.server_start_id,
        }
        if not self.hello_timestamp:
            del hello["timestamp"]
        await ws.send_str(json.dumps(hello))
        if client.stream_all and request.query.get("sendCachedValues") != "false":
            for path, by_source in self.sources.items():
                for leaf in by_source.values():
                    self._send(client, self._delta(path, leaf))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    parsed = json.loads(msg.data)
                except ValueError:
                    continue
                client.received.append(parsed)
                self.ws_message_log.append(parsed)
                if isinstance(parsed, dict) and parsed.get("subscribe"):
                    self._process_subscribe(client, parsed)
                if isinstance(parsed, dict) and isinstance(parsed.get("put"), dict):
                    self._process_ws_put(client, parsed)
        finally:
            for timer in client.timers.values():
                timer.cancel()
            client.timers.clear()
            self.ws_clients.discard(client)
        return ws

    def _process_subscribe(self, client: _WsClient, msg: dict[str, Any]) -> None:
        context = msg.get("context")
        if context not in (None, "vessels.self", "self", SELF_CONTEXT, "*", "vessels.*"):
            return
        rows = [r for r in msg["subscribe"] if isinstance(r, dict) and "path" in r]
        for row in rows:
            client.rows.append(row)
            # bootstrapFromCache: the last cached value of every matching path
            # is replayed immediately, one delta per SOURCE, each with its
            # ORIGINAL timestamp (which can be days old).
            for path, by_source in self.sources.items():
                if wildcard_match(row["path"], path):
                    for leaf in by_source.values():
                        self._send(client, self._delta(path, leaf))

    # ------------------------------------------------------------------ plugin api

    def register_put_handler(self, path: str, source: str, handler: Callable) -> None:
        self.put_handlers.setdefault(path, {})[source] = handler

    def deregister_put_handlers(self, source: str) -> None:
        for path in list(self.put_handlers):
            self.put_handlers[path].pop(source, None)
            if not self.put_handlers[path]:
                del self.put_handlers[path]


class FakeEV1:
    """Raymarine EV-1 at N2K address 204 as Signal K sees it.

    Modelled assumptions (flagged, since no real pilot was available):
      * mode commands are obeyed after `latency` seconds when `powered` and
        `obeys_mode` are true;
      * entering Auto locks the current heading;
      * the locked heading is reported with PGN 65360's 0.0001 rad resolution
        (canboat.json), unless `echo_exact_target` is set;
      * in Standby no locked heading is reported, so Signal K keeps serving
        the last one (n2k-signalk raymarine/65360.js filters falsy values and
        the server never expires a path).
    """

    def __init__(self, server: FakeSignalK) -> None:
        self.server = server
        self.powered = True
        self.obeys_mode = True
        self.obeys_heading = True
        self.latency = 0.02
        self.echo_exact_target = False
        self.state = "standby"
        self.heading = math.radians(100.0)  # boat heading, magnetic
        self.locked: float | None = None
        self.sog = 3.1  # m/s
        self.rudder: float | None = None
        self.commands: list[tuple[str, Any]] = []
        self._broadcast_task: asyncio.Task | None = None
        self._timers: set[asyncio.TimerHandle] = set()

    @staticmethod
    def quantize(rad: float) -> float:
        return round(round(rad / 0.0001) * 0.0001, 4)

    # --- what the pilot puts on the bus (as n2k-signalk maps it) ---

    def publish_state(self) -> None:
        self.server.set_value(PATH_STATE, self.state, pgn=65379)

    def publish_target(self) -> None:
        if self.state != "standby" and self.locked:
            self.server.set_value(PATH_TARGET, self.locked, pgn=65360)

    def publish_heading(self) -> None:
        self.server.set_value(PATH_HEADING, self.quantize(self.heading), pgn=65359)

    def publish_sog(self) -> None:
        self.server.set_value(PATH_SOG, self.sog, ref=GPS_REF, src="2", pgn=129026)

    def publish_rudder(self) -> None:
        if self.rudder is not None:
            self.server.set_value(PATH_RUDDER, self.rudder, pgn=127245)

    def publish_all(self) -> None:
        if not self.powered:
            return
        self.publish_state()
        self.publish_target()
        self.publish_heading()
        self.publish_sog()
        self.publish_rudder()

    def start_broadcast(self, period: float = 1.0) -> None:
        async def loop() -> None:
            while True:
                self.publish_all()
                await asyncio.sleep(period)

        self._broadcast_task = asyncio.get_running_loop().create_task(loop())

    async def stop_broadcast(self) -> None:
        if self._broadcast_task is not None:
            self._broadcast_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._broadcast_task
            self._broadcast_task = None

    # --- local operation on the p70 ---

    def p70_set_mode(self, state: str) -> None:
        self._apply_mode(state)

    def _apply_mode(self, state: str) -> None:
        prev = self.state
        self.state = state
        if state == "auto" and prev == "standby":
            self.locked = self.quantize(self.heading)
        self.publish_state()
        self.publish_target()

    # --- N2K commands arriving from signalk-autopilot ---

    def _later(self, func: Callable[[], None]) -> None:
        handle: asyncio.TimerHandle | None = None

        def run() -> None:
            self._timers.discard(handle)  # type: ignore[arg-type]
            func()

        handle = asyncio.get_running_loop().call_later(self.latency, run)
        self._timers.add(handle)

    def cancel_timers(self) -> None:
        for handle in list(self._timers):
            handle.cancel()
        self._timers.clear()

    def cmd_mode(self, state: str) -> None:
        self.commands.append(("mode", state))
        if self.powered and self.obeys_mode:
            self._later(lambda: self._apply_mode(state))

    def cmd_locked_heading(self, rad: float) -> None:
        self.commands.append(("locked_heading", rad))
        if self.powered and self.obeys_heading and self.state == "auto":
            def apply() -> None:
                self.locked = rad if self.echo_exact_target else self.quantize(rad)
                self.heading = rad
                self.publish_target()
            self._later(apply)

    def cmd_key(self, key: str) -> None:
        self.commands.append(("key", key))
        if not self.powered:
            return
        if key in ("+1", "-1", "+10", "-10") and self.state == "auto" and self.locked is not None:
            def apply() -> None:
                self.locked = self.quantize(
                    (self.locked + math.radians(int(key))) % (2 * math.pi)
                )
                self.publish_target()
            self._later(apply)

    def cmd_advance_waypoint(self) -> None:
        self.commands.append(("advance_waypoint", None))

    def keys(self) -> list[str]:
        return [v for k, v in self.commands if k == "key"]

    @property
    def locked_deg(self) -> float | None:
        return None if self.locked is None else math.degrees(self.locked) % 360


SUCCESS_RES = {"state": "COMPLETED", "statusCode": 200}
FAILURE_RES = {"state": "COMPLETED", "statusCode": 400}
PENDING_RES = {"state": "PENDING", "statusCode": 202}


class FakeAutopilotPlugin:
    """@signalk/signalk-autopilot 2.6.0 configured as 'Raymarine NMEA2000'."""

    SOURCE = "autopilot"
    STATE_MODES = ("auto", "wind", "route", "standby")

    def __init__(self, server: FakeSignalK, pilot: FakeEV1, verify_interval: float = 1.0) -> None:
        self.server = server
        self.pilot = pilot
        self.verify_interval = verify_interval
        self._tasks: set[asyncio.Task] = set()
        self.verify_results: list[dict] = []
        # "Enable Autopilot V2 API" (the plugin's default): the pilot state is
        # re-emitted on the same path under $source raymarineN2K, without a
        # source object, this long after the bus value (up to 500 ms for real).
        self.enable_v2_api = True
        self.echo_delay = 0.05
        self.echoes = 0
        self._echo_timers: set[asyncio.TimerHandle] = set()
        self._started = False

    def _on_value(self, path: str, leaf: dict[str, Any]) -> None:
        if (not self.enable_v2_api or path != PATH_STATE
                or leaf.get("source", {}).get("type") != "NMEA2000"):
            return
        value = leaf["value"]
        # stamped when re-emitted: echo_delay after the bus value it repeats
        stamp = iso_shift(leaf["timestamp"], self.echo_delay)
        handle: asyncio.TimerHandle | None = None

        def emit() -> None:
            self._echo_timers.discard(handle)  # type: ignore[arg-type]
            self.echoes += 1
            self.server.set_value(PATH_STATE, value, ref=ECHO_REF, n2k=False, timestamp=stamp)

        handle = asyncio.get_running_loop().call_later(self.echo_delay, emit)
        self._echo_timers.add(handle)

    def start(self) -> None:
        self._started = True
        self.server.plugins[self.SOURCE] = {
            "name": "Autopilot Control", "version": "2.6.0", "enabled": True,
        }
        self.server.listeners.append(self._on_value)
        reg = self.server.register_put_handler
        reg(PATH_STATE, self.SOURCE, self.put_state)
        reg(PATH_TARGET, self.SOURCE, self.put_target_heading)
        reg(PATH_TARGET_WIND, self.SOURCE, self.put_target_wind)
        reg("steering.autopilot.actions.adjustHeading", self.SOURCE, self.put_adjust_heading)
        reg("steering.autopilot.actions.tack", self.SOURCE, self.put_tack)
        reg("steering.autopilot.actions.advanceWaypoint", self.SOURCE, self.put_advance_waypoint)

    async def stop(self) -> None:
        """Plugin disabled/uninstalled: no handlers, no echo, not listed as enabled."""
        self.server.deregister_put_handlers(self.SOURCE)
        self.server.plugins.pop(self.SOURCE, None)
        if self._on_value in self.server.listeners:
            self.server.listeners.remove(self._on_value)
        for handle in list(self._echo_timers):
            handle.cancel()
        self._echo_timers.clear()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()

    def _state(self) -> Any:
        return self.server.get_self_path("steering.autopilot.state.value")

    # raymarinen2k.ts:346-367
    def put_state(self, context, path, value, cb) -> dict:
        if not isinstance(value, str) or value not in self.STATE_MODES:
            return {"message": f"Invalid state: {js_str(value)}", **FAILURE_RES}
        self.pilot.cmd_mode(value)
        self._verify_change("steering.autopilot.state.value", value, cb)
        return dict(PENDING_RES)

    # raymarinen2k.ts:305-324
    def put_target_heading(self, context, path, value, cb) -> dict:
        if self._state() != "auto":
            return {"message": "Autopilot not in auto mode", **FAILURE_RES}
        new_value = value * (math.pi / 180.0)
        self.pilot.cmd_locked_heading(new_value)
        self._verify_change("steering.autopilot.target.headingMagnetic.value", new_value, cb)
        return dict(PENDING_RES)

    # raymarinen2k.ts:389-410
    def put_target_wind(self, context, path, value, cb) -> dict:
        if self._state() != "wind":
            return {"message": "Autopilot not in wind vane mode", **FAILURE_RES}
        self._verify_change(
            "steering.autopilot.target.windAngleApparent.value",
            value * (math.pi / 180.0), cb,
        )
        return dict(PENDING_RES)

    # raymarinen2k.ts:428-454
    def put_adjust_heading(self, context, path, value, cb) -> dict:
        state = self._state()
        if state != "auto" and state != "wind":
            return {"message": "Autopilot not in auto or wind mode", **FAILURE_RES}
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value not in (10, -10, 1, -1):
            return {"message": f"Invalid adjustment: {js_str(value)}", **FAILURE_RES}
        self.pilot.cmd_key(f"{int(value):+d}")
        return dict(SUCCESS_RES)

    # raymarinen2k.ts:467-476 + tackTo 602-625
    def put_tack(self, context, path, value, cb) -> dict:
        state = self._state()
        if state != "wind" and state != "auto":
            return {"message": "Autopilot not in wind or auto mode", **FAILURE_RES}
        if value == "port":
            self.pilot.cmd_key("-1-10")
        elif value == "starboard":
            self.pilot.cmd_key("+1+10")
        return dict(SUCCESS_RES)

    # raymarinen2k.ts:478-492
    def put_advance_waypoint(self, context, path, value, cb) -> dict:
        if self._state() != "route":
            return {"message": "Autopilot not in track mode", **FAILURE_RES}
        self.pilot.cmd_advance_waypoint()
        return dict(SUCCESS_RES)

    def _pilot_error(self) -> str | None:
        """getPilotError (raymarinen2k.ts:674-685), taken literally.

        It reads `info.state` / `info.message` on each child of
        notifications.autopilot. Those children are full-model leaves
        ({value: {state, message}, $source, timestamp}), so on a real server
        `info.state` is undefined and `info.message` is undefined too: the
        function effectively never yields a message. A test can still put
        `state` / `message` directly on a leaf to exercise the fast-fail path.
        """
        message = None
        notifs = self.server.get_self_path("notifications.autopilot")
        if notifs is not _UNDEFINED:
            for leaf in notifs.values():
                if leaf.get("state") != "normal":
                    message = leaf.get("message")
        return message

    # raymarinen2k.ts:687-718
    def _verify_change(self, path: str, expected: Any, cb: Callable[[dict], None]) -> None:
        async def run() -> None:
            retry_count = 0
            while True:
                await asyncio.sleep(self.verify_interval)
                val = self.server.get_self_path(path)
                if val is not _UNDEFINED and js_strict_equal(val, expected):
                    res = dict(SUCCESS_RES)
                    self.verify_results.append({"path": path, **res})
                    cb(res)
                    return
                message = self._pilot_error()
                retry_count += 1
                if message or retry_count - 1 > 5:
                    res = {
                        "message": message
                        or f"Did not receive change confirmation {js_str(val)} != {js_str(expected)}",
                        **FAILURE_RES,
                    }
                    self.verify_results.append({"path": path, **res})
                    cb(res)
                    return

        task = asyncio.get_running_loop().create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


class Boat:
    """Server + plugin + pilot bundle used by the test fixtures."""

    def __init__(self) -> None:
        self.sk = FakeSignalK()
        self.pilot = FakeEV1(self.sk)
        self.plugin = FakeAutopilotPlugin(self.sk, self.pilot)

    async def start(self, *, plugin: bool = True, publish: bool = True,
                    ssl_context: Any = None) -> None:
        await self.sk.start(ssl_context=ssl_context)
        if plugin:
            self.plugin.start()
        if publish:
            self.pilot.publish_all()

    async def stop(self) -> None:
        await self.pilot.stop_broadcast()
        self.pilot.cancel_timers()
        await self.plugin.stop()
        await self.sk.stop()
