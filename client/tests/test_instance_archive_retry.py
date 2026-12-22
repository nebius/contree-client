"""Exercise archive replay and final errors through a loopback HTTP endpoint."""

from __future__ import annotations

import asyncio
import gzip
import ssl
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import aiohttp
import httpx
import pytest
import requests
import urllib3
from urllib3.util.ssl_match_hostname import CertificateError, match_hostname

from contree_client import APIConnectionError, APIStatusError, RetryPolicy
from contree_client.aiohttp import ContreeAsyncClient
from contree_client.httpx import ContreeAsyncClient as HTTPXAsyncClient
from tests.conftest import BACKENDS, TOKEN, client_class, make_invoke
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


@pytest.mark.parametrize("pin_mismatch", (False, True))
def test_instance_archive_aiohttp_connector_failure(
    archive_server: ArchiveServer,
    pin_mismatch: bool,
) -> None:
    archive_server.failures = 0
    mismatch = aiohttp.ServerFingerprintMismatch(
        bytes(32), b"\x01" * 32, "127.0.0.1", 443
    )

    class FailingConnector(aiohttp.TCPConnector):
        attempts = 0

        async def connect(self, req: Any, traces: Any, timeout: Any) -> Any:
            self.attempts += 1
            if pin_mismatch:
                raise mismatch
            if self.attempts == 1:
                raise aiohttp.ClientConnectorError(
                    req.connection_key, ConnectionAbortedError("TLS handshake aborted")
                )
            return await super().connect(req, traces, timeout)

    async def consume() -> None:
        connector = FailingConnector()
        async with (
            aiohttp.ClientSession(connector=connector) as session,
            ContreeAsyncClient(
                TOKEN,
                base_url=archive_server.base_url,
                retry=RetryPolicy(delays=(0,), max_attempts=2),
                aiohttp_session=session,
            ) as client,
        ):
            source = client.inspect_instance_archive(OPERATION_UUID, "/etc")
            if pin_mismatch:
                with pytest.raises(APIConnectionError) as caught:
                    await anext(source)
                assert caught.value.__cause__ is mismatch
                assert connector.attempts == 1
            else:
                assert (
                    b"".join([chunk async for chunk in source])
                    == archive_server.archive
                )
                assert connector.attempts == 2

    asyncio.run(consume())
    assert archive_server.requests == (
        [] if pin_mismatch else [("GET", REQUEST_PATH, None)]
    )


@pytest.mark.parametrize("backend", ("urllib3", "requests"))
@pytest.mark.parametrize(
    ("failure", "expected_attempts"),
    (
        ("pin-mismatch", 1),
        ("pin-length", 1),
        ("hostname", 1),
        ("proxy-pin", 1),
        ("proxy-tls-eof", 3),
    ),
)
def test_instance_archive_tls_failure_attempts(
    backend: str, failure: str, expected_attempts: int
) -> None:
    if failure == "hostname":
        with pytest.raises(CertificateError) as hostname:
            match_hostname(
                {"subjectAltName": (("DNS", "peer.example"),)}, "wrong.example"
            )
        tls_error = urllib3.exceptions.SSLError(hostname.value)
    elif failure == "proxy-tls-eof":
        tls_error = urllib3.exceptions.SSLError(ssl.SSLEOFError("TLS peer closed"))
    else:
        pin = "00" if failure == "pin-length" else "00" * 32
        with pytest.raises(urllib3.exceptions.SSLError) as pin_error:
            urllib3.util.assert_fingerprint(b"peer certificate", pin)
        tls_error = pin_error.value

    transport_error: Exception = tls_error
    requests_error = requests.exceptions.SSLError
    if failure.startswith("proxy-"):
        transport_error = urllib3.exceptions.ProxyError("Connect failed", tls_error)
        requests_error = requests.exceptions.ProxyError
    wrapped = requests_error(
        urllib3.exceptions.MaxRetryError(None, REQUEST_PATH, transport_error)
    )
    attempts = 0

    class Pool(urllib3.PoolManager):
        def request(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            raise transport_error

    class FailingAdapter(requests.adapters.HTTPAdapter):
        def send(self, *args: Any, **kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            raise wrapped

    with requests.Session() as session, Pool() as pool:
        session.mount("https://", FailingAdapter())
        backend_options = (
            {"requests_session": session}
            if backend == "requests"
            else {"urllib3_pool_manager": pool}
        )
        with (
            client_class(backend)(
                TOKEN,
                base_url="https://example.test",
                retry=RetryPolicy(delays=(0,), max_attempts=3),
                **backend_options,
            ) as client,
            pytest.raises(APIConnectionError) as caught,
        ):
            next(client.inspect_instance_archive(OPERATION_UUID, "/etc"))

    assert attempts == expected_attempts
    assert caught.value.__cause__ is (
        wrapped if backend == "requests" else transport_error
    )


def test_instance_archive_httpx_deadline_cancels_pending_response_open() -> None:
    async def consume() -> None:
        attempts = 0
        cancelled = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            try:
                return await asyncio.Future[httpx.Response]()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport,
            HTTPXAsyncClient(
                TOKEN,
                base_url="http://example.test",
                retry=RetryPolicy(delays=(0,), max_attempts=3),
                httpx_client=transport,
            ) as client,
        ):
            source = client.inspect_instance_archive(
                OPERATION_UUID, "/etc", deadline=time.monotonic() + 0.25
            )
            with pytest.raises(TimeoutError, match="request deadline exceeded"):
                await anext(source)

        assert attempts == 1
        assert cancelled.is_set()

    asyncio.run(asyncio.wait_for(consume(), timeout=5))


@pytest.mark.parametrize("cancel_at", ("headers", "body"))
def test_instance_archive_httpx_preserves_cancellation_on_completion(
    cancel_at: str,
) -> None:
    async def scenario() -> None:
        attempts = 0
        closed = asyncio.Event()

        async def consume() -> bytes:
            caller = asyncio.current_task()
            assert caller is not None

            class ResponseStream(httpx.AsyncByteStream):
                async def __aiter__(self) -> AsyncIterator[bytes]:
                    if cancel_at == "body":
                        caller.cancel()
                    yield b"body"

                async def aclose(self) -> None:
                    closed.set()

            async def handler(request: httpx.Request) -> httpx.Response:
                nonlocal attempts
                attempts += 1
                if cancel_at == "headers":
                    caller.cancel()
                return httpx.Response(200, stream=ResponseStream())

            async with (
                httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport,
                HTTPXAsyncClient(TOKEN, httpx_client=transport) as client,
                aclosing(
                    client.inspect_instance_archive(
                        OPERATION_UUID, "/etc", deadline=time.monotonic() + 5
                    )
                ) as source,
            ):
                return await anext(source)

        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(consume())
        assert closed.is_set()
        assert attempts == 1

    asyncio.run(scenario())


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
