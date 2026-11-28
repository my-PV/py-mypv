"""Copyright 2026 my-PV GmbH, Austria.

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.

Tests for local HTTP/HTTPS connection retry behavior.
"""

import asyncio
import json
from typing import Any, Self
from unittest.mock import MagicMock

from aiohttp.client_exceptions import ClientConnectorError
import pytest

from my_pv import MyPVLocalDevice, connection
from my_pv.exceptions import MyPVConnectionError, MyPVTooManyRequestsError


class _MockResponse:
    """Minimal aiohttp response object supporting both await and async with."""

    def __init__(
        self,
        body: str,
        *,
        status: int = 200,
        reason: str = "OK",
        content_type: str = "application/json",
    ) -> None:
        self._body = body
        self.status = status
        self.reason = reason
        self.content_type = content_type

    def __await__(self):
        async def _coro() -> Self:
            return self

        return _coro().__await__()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def text(self) -> str:
        return self._body


def _refused_error() -> ClientConnectorError:
    """Create an aiohttp ClientConnectorError wrapping ConnectionRefusedError."""
    return ClientConnectorError(
        MagicMock(), ConnectionRefusedError(111, "Connection refused")
    )


class _ACThorFirmware230Session:
    """Simulates AC•THOR firmware a0023006 refusing connections after rapid requests."""

    closed = False

    def __init__(self) -> None:
        self.calls: list[str] = []
        self._consecutive_accepted = 0

    def get(self, url: str, **kwargs: Any) -> _MockResponse:
        self.calls.append(url)
        # Firmware a0023006 accepts two rapid requests and refuses the next one
        # until the client backs off and retries.
        if self._consecutive_accepted >= 2:
            self._consecutive_accepted = 0
            raise _refused_error()

        self._consecutive_accepted += 1
        if url.endswith("/mypv_dev.jsn"):
            return _MockResponse(
                json.dumps(
                    {
                        "device": "AC•THOR 9s",
                        "sn": "2003000000000000",
                        "fwversion": "a0023006",
                    }
                )
            )
        if url.endswith("/auth.jsn"):
            return _MockResponse(
                "Not Found", status=404, reason="Not Found", content_type="text/plain"
            )
        if url.endswith("/setup.jsn"):
            return _MockResponse(
                json.dumps({"mainmode": 1, "devmode": 1, "ww1target": 550})
            )
        if url.endswith("/data.jsn"):
            return _MockResponse(json.dumps({"temp1": 480, "power_ac9": 1500}))
        return _MockResponse("{}")


@pytest.fixture(autouse=True)
def fast_rate_limit_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Eliminate retry sleep delay in unit tests."""
    monkeypatch.setattr(connection, "_RATE_LIMIT_DELAY", 0)


async def test_local_device_connect_and_poll_with_refused_connections() -> None:
    """MyPVLocalDevice connects and polls cleanly when rapid requests are refused."""
    session = _ACThorFirmware230Session()
    device = MyPVLocalDevice("192.0.2.10", session=session)  # type: ignore[arg-type]

    assert await device.connect()
    assert device.model == "AC•THOR 9s"
    assert device.is_on is True
    assert device.current_temperature == 48.0
    assert device.target_temperature == 55.0
    assert await device.fetch_data()
    assert device.is_on is True


async def test_open_retries_refused_mypv_dev_and_auth() -> None:
    """open() retries transient ConnectionRefusedError on both mypv_dev.jsn and auth.jsn."""
    attempts: dict[str, int] = {"dev": 0, "auth": 0}

    class _Session:
        closed = False

        def get(self, url: str, **kwargs: Any) -> _MockResponse:
            if url.endswith("/mypv_dev.jsn"):
                attempts["dev"] += 1
                if attempts["dev"] == 1:
                    raise _refused_error()
                return _MockResponse('{"sn": "2001000000000000"}')
            attempts["auth"] += 1
            if attempts["auth"] == 1:
                raise _refused_error()
            return _MockResponse("", status=404, content_type="text/plain")

    conn = connection.MyPVHTTPConnection("192.0.2.10", session=_Session())  # type: ignore[arg-type]
    assert await conn.open()
    assert attempts == {"dev": 2, "auth": 2}


async def test_https_auth_retries_refused_connection() -> None:
    """HTTPS _auth retries transient ConnectionRefusedError on POST /auth.jsn."""
    post_calls = 0

    class _HTTPSSession:
        closed = False

        def get(self, url: str, **kwargs: Any) -> _MockResponse:
            return _MockResponse('{"sn": "1601510000000000"}')

        def post(self, url: str, **kwargs: Any) -> _MockResponse:
            nonlocal post_calls
            post_calls += 1
            if post_calls == 1:
                raise _refused_error()
            return _MockResponse('{"auth": 1}')

    conn = connection.MyPVHTTPSConnection(
        "192.0.2.10",
        "secret",
        session=_HTTPSSession(),  # type: ignore[arg-type]
    )
    assert await conn.open()
    assert post_calls == 2


async def test_fetch_setup_yields_to_waiting_write_during_retry() -> None:
    """A read retry aborts immediately if a write request starts waiting."""

    class _RefusingSession:
        closed = False

        def get(self, url: str, **kwargs: Any) -> _MockResponse:
            conn._waiting_write_requests = 1
            raise _refused_error()

    conn = connection.MyPVHTTPConnection("192.0.2.10", session=_RefusingSession())  # type: ignore[arg-type]
    conn._connected = True
    conn._setup_url = "http://192.0.2.10/setup.jsn"

    with pytest.raises(MyPVTooManyRequestsError):
        await conn.fetch_setup()


async def test_non_refused_connection_error_is_not_retried() -> None:
    """Unrelated network errors fail immediately without retry."""
    calls = 0

    class _UnreachableSession:
        closed = False

        def get(self, url: str, **kwargs: Any) -> _MockResponse:
            nonlocal calls
            calls += 1
            raise ClientConnectorError(MagicMock(), OSError(113, "No route to host"))

    conn = connection.MyPVHTTPConnection("192.0.2.10", session=_UnreachableSession())  # type: ignore[arg-type]
    conn._connected = True
    conn._data_url = "http://192.0.2.10/data.jsn"

    with pytest.raises(MyPVConnectionError):
        await conn.fetch_data()
    assert calls == 1


async def test_persistent_refusal_raises_after_max_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persistent ConnectionRefusedError raises MyPVTooManyRequestsError after max retries."""
    monkeypatch.setattr(connection, "_RATE_LIMIT_RETRIES", 3)
    calls = 0

    class _AlwaysRefusedSession:
        closed = False

        def get(self, url: str, **kwargs: Any) -> _MockResponse:
            nonlocal calls
            calls += 1
            raise _refused_error()

    conn = connection.MyPVHTTPConnection("192.0.2.10", session=_AlwaysRefusedSession())  # type: ignore[arg-type]
    conn._connected = True
    conn._data_url = "http://192.0.2.10/data.jsn"

    with pytest.raises(MyPVTooManyRequestsError):
        await conn.fetch_data()
    assert calls == 3
    await asyncio.sleep(0)
