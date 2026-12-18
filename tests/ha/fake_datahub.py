"""Minimal fake PredictWind DataHub: NMEA0183 over TCP out, UDP sentences in."""

from __future__ import annotations

import asyncio
import contextlib
from functools import reduce
from operator import xor


def nmea(body: str) -> str:
    return f"${body}*{reduce(xor, map(ord, body), 0):02X}\r\n"


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, sink: list[str]) -> None:
        self.sink = sink

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        self.sink.append(data.decode("ascii", "replace").strip())


class FakeDataHub:
    def __init__(self) -> None:
        self.host = "127.0.0.1"
        self.tcp_port = 0
        self.udp_port = 0
        self.heading_true = 90.0
        self.sog = "5.2"
        self.cog = 91.0
        self.send_fix = True
        # When set, sent verbatim INSTEAD of the heading sentence (a corrupted
        # line, one without a checksum, ...)
        self.raw_heading_line: str | None = None
        self.udp_received: list[str] = []
        self.tcp_received: list[str] = []
        self._server: asyncio.AbstractServer | None = None
        self._udp_transport: asyncio.DatagramTransport | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task] = set()
        self.connections = 0

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._server = await asyncio.start_server(self._client, self.host, 0)
        self.tcp_port = self._server.sockets[0].getsockname()[1]
        self._udp_transport, _ = await loop.create_datagram_endpoint(
            lambda: _Udp(self.udp_received), local_addr=(self.host, 0)
        )
        self.udp_port = self._udp_transport.get_extra_info("sockname")[1]

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.add(writer)
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)

        async def read() -> None:
            with contextlib.suppress(Exception):
                while line := await reader.readline():
                    self.tcp_received.append(line.decode("ascii", "replace").strip())

        read_task = asyncio.get_running_loop().create_task(read())
        try:
            while True:
                if self.send_fix:
                    writer.write(
                        nmea(
                            f"GPRMC,120000.00,A,4124.000,N,07118.000,W,{self.sog},"
                            f"{self.cog:.1f},171226,,,A"
                        ).encode()
                    )
                if self.raw_heading_line is not None:
                    writer.write(self.raw_heading_line.encode())
                else:
                    writer.write(nmea(f"HEHDT,{self.heading_true:.1f},T").encode())
                writer.write(nmea("IIRSA,-2.5,A,,V").encode())
                await writer.drain()
                await asyncio.sleep(0.1)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await read_task
            self._writers.discard(writer)
            self._tasks.discard(task)
            writer.close()

    async def stop(self) -> None:
        if self._server is not None:
            # Stop accepting, let every connection already accepted reach its
            # handler (which is what puts it in _tasks, to be cancelled
            # below), and only then close: see FakeSignalK._stop_accepting
            # for what a close in between does.
            loop = asyncio.get_running_loop()
            for sock in self._server.sockets:
                loop.remove_reader(sock.fileno())
            for _ in range(3):
                await asyncio.sleep(0)
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 1)
            self._server = None
        if self._udp_transport is not None:
            self._udp_transport.close()
            self._udp_transport = None
