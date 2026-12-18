"""A TCP relay in front of the fake server that can stall like a dead Wi-Fi link.

What a boat's network does and a loopback socket never will: bytes the
client has "sent" are still on their way, for as long as the link is down.
While ``hold_uplink()`` is in force the relay keeps what a client sends
instead of passing it on. When the link "recovers" (``release_uplink()``),
the bytes of every connection that is still open are delivered, late. The
bytes of a connection the client has reset in the meantime are gone, as they
are on a real network: a reset tells the kernel to throw away what it has not
delivered.

How each client connection ended is recorded: "eof" for an orderly close
(FIN), "reset" for an abortive one (RST).

That is a stall in the client's own send path, which a reset can still empty.
With ``store_and_forward=True`` the relay plays the other kind, measured on a
real server: the bytes have left the client's host and are held further on (a
hop that terminates TCP, or the kernel of a server whose process hangs). A
reset from the client does not reach back to them: they are delivered when
the link recovers, reset or not.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field


@dataclass
class ProxiedConnection:
    """One client connection through the relay."""

    # bytes received from the client while the uplink was held
    held: bytearray = field(default_factory=bytearray)
    # bytes passed on to the server
    forwarded: int = 0
    # None while open; then "eof" (FIN) or "reset" (RST)
    ending: str | None = None
    # the relay's end of the client connection
    writer: asyncio.StreamWriter | None = field(default=None, repr=False, compare=False)


class TcpProxy:
    """Relay 127.0.0.1:<port> to a target, with a switch that stalls the uplink."""

    def __init__(self, target_host: str, target_port: int, *,
                 store_and_forward: bool = False) -> None:
        self.target_host = target_host
        self.target_port = target_port
        self.store_and_forward = store_and_forward
        self.host = "127.0.0.1"
        self.port = 0
        self.connections: list[ProxiedConnection] = []
        self._server: asyncio.AbstractServer | None = None
        self._open = asyncio.Event()
        self._open.set()
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            # Stop accepting, let every connection already accepted reach its
            # handler (which is what puts it in _tasks), and only then close:
            # see FakeSignalK._stop_accepting for what a close in between does.
            loop = asyncio.get_running_loop()
            for sock in self._server.sockets:
                loop.remove_reader(sock.fileno())
            for _ in range(3):
                await asyncio.sleep(0)
            self._server.close()
            self._server = None
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()

    def hold_uplink(self) -> None:
        """The link stalls: nothing a client sends reaches the server."""
        self._open.clear()

    def release_uplink(self) -> None:
        """The link recovers: what open connections sent meanwhile is delivered."""
        self._open.set()

    @staticmethod
    def server_closes(conn: ProxiedConnection) -> None:
        """The far end hangs up on this connection (the downlink is never stalled).

        What a server does with a keep-alive connection it believes idle: the
        client is told (FIN) while what it sent is still on its way.
        """
        assert conn.writer is not None
        conn.writer.write_eof()

    @property
    def endings(self) -> list[str | None]:
        return [c.ending for c in self.connections]

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        conn = ProxiedConnection(writer=writer)
        self.connections.append(conn)
        upstream_writer: asyncio.StreamWriter | None = None
        down: asyncio.Task | None = None
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(
                self.target_host, self.target_port
            )
            down = asyncio.ensure_future(self._downlink(upstream_reader, writer))
            await self._uplink(conn, reader, upstream_writer)
        except asyncio.CancelledError:
            pass
        finally:
            if down is not None:
                down.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await down
            for w in (upstream_writer, writer):
                if w is not None:
                    w.close()
                    with contextlib.suppress(Exception):
                        await w.wait_closed()
            self._tasks.discard(task)

    @staticmethod
    async def _downlink(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Server to client: never stalled (a reply must not fake a dead server)."""
        with contextlib.suppress(ConnectionError):
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        # the server closed: pass the close on
        with contextlib.suppress(Exception):
            writer.close()

    async def _uplink(self, conn: ProxiedConnection, reader: asyncio.StreamReader,
                      upstream: asyncio.StreamWriter) -> None:
        """Client to server, through the gate."""
        pending = bytearray()
        read = asyncio.ensure_future(reader.read(65536))
        try:
            while True:
                if pending and self._open.is_set():
                    upstream.write(bytes(pending))
                    conn.forwarded += len(pending)
                    pending.clear()
                    with contextlib.suppress(ConnectionError):
                        await upstream.drain()
                waiting: set[asyncio.Future] = {read}
                gate: asyncio.Future | None = None
                if pending:
                    gate = asyncio.ensure_future(self._open.wait())
                    waiting.add(gate)
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if gate is not None and not gate.done():
                    gate.cancel()
                if read.done():
                    try:
                        data = read.result()
                    except ConnectionError:
                        # RST: whatever was still on its way is discarded ...
                        conn.ending = "reset"
                        if self.store_and_forward and pending:
                            # ... but not what had already left the client's host
                            await self._open.wait()
                            upstream.write(bytes(pending))
                            conn.forwarded += len(pending)
                            with contextlib.suppress(ConnectionError):
                                await upstream.drain()
                        return
                    if not data:
                        # FIN: an orderly close. What was sent before it still
                        # arrives, however late.
                        conn.ending = "eof"
                        if pending:
                            await self._open.wait()
                            upstream.write(bytes(pending))
                            conn.forwarded += len(pending)
                            with contextlib.suppress(ConnectionError):
                                await upstream.drain()
                        return
                    pending += data
                    if not self._open.is_set():
                        conn.held += data
                    read = asyncio.ensure_future(reader.read(65536))
        finally:
            if not read.done():
                read.cancel()
            else:
                with contextlib.suppress(Exception):
                    read.exception()
