"""Exercise archive replay and final errors through a loopback HTTP endpoint."""

from __future__ import annotations

import asyncio
import gzip
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import aiohttp
import pytest
from conftest import BACKENDS, TOKEN, client_class, make_invoke

from contree_client import APIConnectionError, APIStatusError, RetryPolicy
from contree_client.aiohttp import ContreeAsyncClient
from tests.stub_server import ARCHIVE_CONTENT, OPERATION_UUID

REQUEST_PATH = f"/v1/operations/{OPERATION_UUID}/inspect/archive?path=/etc"


class ArchiveServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), ArchiveHandler)
        self.base_url = f"http://127.0.0.1:{self.server_port}"
        self.requests: list[tuple[str, str, str | None]] = []
        self.archive = ARCHIVE_CONTENT
        self.payload = gzip.compress(self.archive)
        self.failures = 1
        self.failure_status = 200


class ArchiveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ArchiveServer

    def do_GET(self) -> None:
        self.server.requests.append(
            (self.command, self.path, self.headers.get("Range"))
        )
        incomplete = len(self.server.requests) <= self.server.failures
        self.send_response(self.server.failure_status if incomplete else 200)
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(self.server.payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if not incomplete:
            self.wfile.write(self.server.payload)

    def log_request(self, *args: object, **kwargs: object) -> None:
        pass


@pytest.fixture
def archive_server() -> Iterator[ArchiveServer]:
    with ArchiveServer() as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("compressed", (False, True))
def test_instance_archive_retries_before_body(
    archive_server: ArchiveServer, backend: str, compressed: bool
) -> None:
    policy = RetryPolicy(delays=(0,), max_attempts=2)
    invoke = make_invoke(
        backend,
        lambda: client_class(backend)(
            TOKEN, base_url=archive_server.base_url, retry=policy
        ),
    )

    chunks = invoke(
        "inspect_instance_archive",
        OPERATION_UUID,
        "/etc",
        compressed=compressed,
        collect=True,
    )

    assert b"".join(chunks) == (
        archive_server.payload if compressed else archive_server.archive
    )
    assert archive_server.requests == [("GET", REQUEST_PATH, None)] * 2


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(("max_attempts", "requests"), ((None, 1), (1, 1), (3, 3)))
def test_instance_archive_stops_at_attempt_limit(
    archive_server: ArchiveServer, backend: str, max_attempts: int | None, requests: int
) -> None:
    archive_server.failures = 3
    policy = (
        None
        if max_attempts is None
        else RetryPolicy(delays=(0,), max_attempts=max_attempts)
    )
    invoke = make_invoke(
        backend,
        lambda: client_class(backend)(
            TOKEN, base_url=archive_server.base_url, retry=policy
        ),
    )

    with pytest.raises(APIConnectionError):
        invoke("inspect_instance_archive", OPERATION_UUID, "/etc", collect=True)

    assert archive_server.requests == [("GET", REQUEST_PATH, None)] * requests


@pytest.mark.parametrize("backend", BACKENDS)
def test_instance_archive_status_is_terminal(
    archive_server: ArchiveServer, backend: str
) -> None:
    archive_server.failure_status = 503
    policy = RetryPolicy(delays=(0,), max_attempts=2)
    invoke = make_invoke(
        backend,
        lambda: client_class(backend)(
            TOKEN, base_url=archive_server.base_url, retry=policy
        ),
    )

    with pytest.raises(APIStatusError) as caught:
        invoke("inspect_instance_archive", OPERATION_UUID, "/etc", collect=True)

    assert caught.value.status == 503
    assert archive_server.requests == [("GET", REQUEST_PATH, None)]


def test_instance_archive_retries_aiohttp_connector_abort(
    archive_server: ArchiveServer,
) -> None:
    archive_server.failures = 0

    class AbortingConnector(aiohttp.TCPConnector):
        attempts = 0

        async def connect(self, req: Any, traces: Any, timeout: Any) -> Any:
            self.attempts += 1
            if self.attempts == 1:
                raise aiohttp.ClientConnectorError(
                    req.connection_key, ConnectionAbortedError("TLS handshake aborted")
                )
            return await super().connect(req, traces, timeout)

    async def consume() -> None:
        connector = AbortingConnector()
        async with (
            aiohttp.ClientSession(connector=connector) as session,
            ContreeAsyncClient(
                TOKEN,
                base_url=archive_server.base_url,
                retry=RetryPolicy(delays=(0,), max_attempts=2),
                aiohttp_session=session,
            ) as client,
        ):
            chunks = [
                chunk
                async for chunk in client.inspect_instance_archive(
                    OPERATION_UUID, "/etc"
                )
            ]
        assert connector.attempts == 2
        assert b"".join(chunks) == archive_server.archive

    asyncio.run(consume())
    assert archive_server.requests == [("GET", REQUEST_PATH, None)]


@pytest.mark.parametrize("backend", ("http", "aiohttp"))
def test_instance_archive_expired_deadline_makes_no_request(
    archive_server: ArchiveServer,
    backend: str,
) -> None:
    invoke = make_invoke(
        backend,
        lambda: client_class(backend)(TOKEN, base_url=archive_server.base_url),
    )

    with pytest.raises(TimeoutError):
        invoke(
            "inspect_instance_archive", OPERATION_UUID, "/etc", deadline=0, collect=True
        )

    assert archive_server.requests == []
