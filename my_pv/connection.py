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

This file defines the different connection methods the my-PV library supports.
"""

from abc import ABC, abstractmethod
import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
import functools
import json
import logging
import time
import typing
from typing import Any, Final, cast
from urllib.parse import urlencode, urlunsplit

from aiohttp import ClientSession, ClientTimeout
from aiohttp.client_exceptions import (
    ClientConnectorCertificateError,
    ClientConnectorError,
    ClientError,
)

from my_pv.exceptions import (
    MyPVAuthenticationError,
    MyPVConnectionError,
    MyPVTooManyRequestsError,
)

logger = logging.getLogger(__name__)

HTTP_PORT: Final = 80
HTTPS_PORT: Final = 443

CLOUD_HOST = "api.my-pv.com"

DONT_ENCODE = "-_.!~*'()"

_RATE_LIMIT_RETRIES: Final = 10
_RATE_LIMIT_DELAY: Final = 0.25


class _MyPVRequestCancelledError(Exception):
    """my-PV request cancelled because a newer request replaces it."""


def _retry_rate_limiting[T](
    func: Callable[..., Coroutine[Any, Any, T]],
) -> Callable[..., Coroutine[Any, Any, T]]:
    """Retries a request while the device is rate limiting or briefly refusing connections."""

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> T:
        fails = 0
        while True:
            try:
                return await func(*args, **kwargs)
            except MyPVTooManyRequestsError:
                logger.debug("Device is rate limiting, retrying")
                fails += 1
                if fails >= _RATE_LIMIT_RETRIES:
                    raise
                await asyncio.sleep(_RATE_LIMIT_DELAY)

    return wrapper


class MyPVConnection(ABC):
    """my-PV Connection base class for connecting to my-PV devices."""

    @abstractmethod
    async def open(self) -> bool:
        """Opens the connection to the device."""
        raise NotImplementedError

    @abstractmethod
    def is_open(self) -> bool:
        """True if the connection is open else False."""
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> bool:
        """Closes the connection to the device."""
        raise NotImplementedError

    @abstractmethod
    async def fetch_setup(self) -> dict[str, Any] | None:
        """Retrieves the device setup."""
        raise NotImplementedError

    @abstractmethod
    async def fetch_data(self) -> dict[str, Any] | None:
        """Retrieves the device data."""
        raise NotImplementedError

    @abstractmethod
    async def set_setup_value(
        self, key: str, value: Any, *, cancel: asyncio.Event | None = None
    ) -> dict[str, Any] | None:
        """Sets the setup value for the given key."""
        raise NotImplementedError

    @abstractmethod
    async def send_command(self, key: str, value: Any) -> bool:
        """Sends a command to the device."""
        raise NotImplementedError

    @property
    def uri(self) -> str | None:
        """Returns the URI the connection is connected to."""
        return None

    def __str__(self) -> str:
        """Returns a string representation of the object."""
        return str(self.uri)


def _handle_rate_limiting[T](
    func: Callable[..., Coroutine[Any, Any, T]],
) -> Callable[..., Coroutine[Any, Any, T]]:
    """Sends the request when it's its turn and retries while the device is rate limiting."""

    @functools.wraps(func)
    async def wrapper(
        self: MyPVHTTPConnection,
        *args: Any,
        cancel: asyncio.Event | None = None,
        **kwargs: Any,
    ) -> T:
        async with self._write_request_lock():
            fails = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise _MyPVRequestCancelledError
                try:
                    return await func(self, *args, **kwargs)
                except MyPVTooManyRequestsError:
                    logger.debug("Device is rate limiting, retrying")
                    fails += 1
                    if fails >= _RATE_LIMIT_RETRIES:
                        raise
                    await asyncio.sleep(_RATE_LIMIT_DELAY)

    return wrapper


def _handle_reauthentication[T](
    func: Callable[..., Coroutine[Any, Any, T]],
) -> Callable[..., Coroutine[Any, Any, T]]:
    """Re-authenticate once when the device lost the authentication."""

    @functools.wraps(func)
    async def wrapper(self: MyPVHTTPConnection, *args: Any, **kwargs: Any) -> T:
        try:
            return await func(self, *args, **kwargs)
        except MyPVAuthenticationError:
            if not self._session:
                raise
            await self._auth(self._session)
        return await func(self, *args, **kwargs)

    return wrapper


class MyPVHTTPConnection(MyPVConnection):
    """my-PV connection using HTTP on port 80."""

    _PROTOCOL = "http"
    _SSL_CHECK = True
    _TIMEOUT: ClientTimeout | None = ClientTimeout(total=5, sock_connect=2)

    _host: str
    _session: ClientSession | None = None
    _owns_session: bool = True
    _connected: bool = False
    _headers: dict[str, str] | None = None
    _setup_url: str | None = None
    _data_url: str | None = None

    _mypv_dev = None

    _lock: asyncio.Lock
    _waiting_requests: int = 0
    _waiting_write_requests: int = 0

    @asynccontextmanager
    async def _read_request_lock(self) -> AsyncIterator[None]:
        """Lock for reads, raises MyPVTooManyRequestsError when too many requests are waiting."""
        if self._waiting_requests >= 1:
            raise MyPVTooManyRequestsError("Request in progress")

        self._waiting_requests += 1
        try:
            await self._lock.acquire()
        finally:
            self._waiting_requests -= 1

        try:
            if self._waiting_write_requests:
                raise MyPVTooManyRequestsError("Write waiting")
            yield
        finally:
            self._lock.release()

    @asynccontextmanager
    async def _write_request_lock(self) -> AsyncIterator[None]:
        """Lock for writes, which must arrive: they always wait for their turn."""
        self._waiting_requests += 1
        self._waiting_write_requests += 1
        try:
            await self._lock.acquire()
        finally:
            self._waiting_requests -= 1
            self._waiting_write_requests -= 1

        try:
            yield
        finally:
            self._lock.release()

    def __init__(self, host: str, *, session: ClientSession | None = None) -> None:
        """Initializes a my-PV HTTP connect.

        When a session is given it is used for all requests and never closed by
        the connection, otherwise the connection creates and owns its own session.
        """
        self._host = host
        self._session = session
        self._owns_session = session is None

        self._lock = asyncio.Lock()

    def _get_session(self) -> ClientSession:
        """Returns the session to use, creating an owned session if needed."""
        if self._session is None or (self._owns_session and self._session.closed):
            self._session = ClientSession()
            self._owns_session = True
        return self._session

    def _request_kwargs(self) -> dict[str, Any]:
        """Returns the keyword arguments to pass with every request."""
        kwargs: dict[str, Any] = {"ssl": self._SSL_CHECK}
        if self._TIMEOUT is not None:
            kwargs["timeout"] = self._TIMEOUT
        if self._headers:
            kwargs["headers"] = self._headers
        return kwargs

    @_retry_rate_limiting
    async def _auth(self, session: ClientSession) -> bool:
        """The older HTTP only firmware doesn't yet support authentication."""
        auth_url = urlunsplit([self._PROTOCOL, self._host, "/auth.jsn", None, None])

        logger.debug("GET %s", auth_url)

        # Check certificates, so a redirect to HTTPS (password set) raises an error
        kwargs = self._request_kwargs()
        kwargs["ssl"] = True

        try:
            async with session.get(auth_url, **kwargs) as response:
                if response.status == 429:
                    logger.error(response.reason)
                    raise MyPVTooManyRequestsError(response.reason)
        except ClientConnectorCertificateError as exc:
            # Connection is redirected to SSL, authentication is needed.
            raise MyPVAuthenticationError from exc
        except ClientConnectorError as exc:
            if isinstance(exc.os_error, ConnectionRefusedError):
                raise MyPVTooManyRequestsError from exc
            raise MyPVConnectionError from exc
        except (ClientError, TimeoutError) as exc:
            logger.debug(exc)
            await self.close()
            raise MyPVConnectionError from exc

        return True

    @_retry_rate_limiting
    async def _fetch_mypv_dev(
        self, session: ClientSession, url: str
    ) -> dict[str, Any] | None:
        """Fetches the device identification JSON."""
        logger.debug("GET %s", url)

        try:
            async with session.get(url, **self._request_kwargs()) as response:
                response_body = await response.text()

                if response.status == 429:
                    logger.error(response.reason)
                    raise MyPVTooManyRequestsError(response.reason)

                response_json: dict[str, Any] = {}
                if response.content_type == "application/json":
                    response_json = json.loads(response_body)

                if response.status != 200:
                    logger.error(
                        "Unexpected response %i %s: %s",
                        response.status,
                        response.reason,
                        response_body,
                    )
                    return None

                return response_json
        except json.JSONDecodeError:
            logger.exception(
                "Invalid JSON for response status %i: %s",
                response.status,
                response_body,
            )
        except ClientConnectorError as exc:
            if isinstance(exc.os_error, ConnectionRefusedError):
                raise MyPVTooManyRequestsError from exc
            logger.debug(exc)
        except (ClientError, TimeoutError) as exc:
            logger.debug(exc)

        return None

    async def open(self) -> bool:
        """Opens the connection to the device."""
        # Close the existing connection if still open
        await self.close()

        mypv_dev_url = urlunsplit(
            [self._PROTOCOL, self._host, "/mypv_dev.jsn", None, None]
        )

        success = False
        try:
            session = self._get_session()
            response_json = await self._fetch_mypv_dev(session, mypv_dev_url)
            if response_json is not None:
                self._mypv_dev = response_json

                if await self._auth(session):
                    self._setup_url = urlunsplit(
                        [self._PROTOCOL, self._host, "/setup.jsn", None, None]
                    )
                    self._data_url = urlunsplit(
                        [self._PROTOCOL, self._host, "/data.jsn", None, None]
                    )

                    success = True
        finally:
            if success:
                self._connected = True
            else:
                # Close the connection if we failed to connect.
                await self.close()

        return success

    def is_open(self) -> bool:
        """True if the connection is open else False."""
        if not self._connected or self._session is None:
            return False

        return not self._session.closed

    async def close(self) -> bool:
        """Closes the connection to the device.

        An injected session is left open, only an owned session is closed.
        """
        self._connected = False

        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

        return True

    async def _get(
        self, url: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if (not self.is_open() and not await self.open()) or self._session is None:
            raise MyPVConnectionError

        if data:
            query = urlencode(data, safe=DONT_ENCODE)
            url = f"{url}?{query}"

        logger.debug("GET %s", url)

        try:
            response = await self._session.get(url, **self._request_kwargs())
            response_body = await response.text()

            if response.status == 429:
                logger.error(response.reason)
                raise MyPVTooManyRequestsError(response.reason)

            response_json: dict[str, Any] = {}
            if response.content_type == "application/json":
                response_json = cast(dict[str, Any], json.loads(response_body))

                if response.status == 200:
                    return response_json

            if response.status == 401:
                raise MyPVAuthenticationError(response_json.get("msg"))

            logger.error(
                "Unexpected response %i %s: %s",
                response.status,
                response.reason,
                response_body,
            )
        except json.JSONDecodeError as exc:
            logger.exception(
                "Invalid JSON for response status %i: %s",
                response.status,
                response_body,
            )
            raise MyPVConnectionError from exc
        except ClientConnectorError as exc:
            if isinstance(exc.os_error, ConnectionRefusedError):
                raise MyPVTooManyRequestsError from exc
            raise MyPVConnectionError from exc
        except (ClientError, TimeoutError) as exc:
            logger.debug(exc)
            await self.close()
            raise MyPVConnectionError from exc

        return {}

    @property
    def mypv_dev(self) -> dict[str, Any] | None:
        """Returns the mypv_dev details."""
        return self._mypv_dev

    async def _read_get(self, url: str) -> dict[str, Any]:
        """Performs a locked read GET and retries brief rate limiting unless a write is waiting."""
        async with self._read_request_lock():
            fails = 0
            while True:
                try:
                    return await self._get(url)
                except MyPVTooManyRequestsError:
                    logger.debug("Device is rate limiting, retrying")
                    fails += 1
                    if fails >= _RATE_LIMIT_RETRIES or self._waiting_write_requests:
                        raise
                    await asyncio.sleep(_RATE_LIMIT_DELAY)
                    if self._waiting_write_requests:
                        raise MyPVTooManyRequestsError("Write waiting") from None

    async def fetch_setup(self) -> dict[str, Any] | None:
        """Retrieves the device setup."""
        if not self._setup_url:
            return None

        return await self._read_get(self._setup_url)

    async def fetch_data(self) -> dict[str, Any] | None:
        """Retrieves the device data."""
        if not self._data_url:
            return None

        data = await self._read_get(self._data_url)
        return {key.lower(): value for key, value in data.items()}

    @_handle_rate_limiting
    async def set_setup_value(self, key: str, value: Any) -> dict[str, Any] | None:
        """Sets the setup value for the given key."""
        if not self._setup_url:
            return None

        return await self._get(self._setup_url, {key: value})

    @_handle_rate_limiting
    async def send_command(self, key: str, value: Any) -> bool:
        """Sends a command to the device."""
        if not self._setup_url:
            return False

        data = {key: value}

        await self._get(self._setup_url, data)

        return True

    @property
    def uri(self) -> str:
        """Returns the URI the connection is connected to."""
        return urlunsplit([self._PROTOCOL, self._host, "/", None, None])


class MyPVHTTPSConnection(MyPVHTTPConnection):
    """my-PV connection using HTTPS on port 443."""

    _PROTOCOL = "https"
    _SSL_CHECK = False

    _password: str

    def __init__(
        self, host: str, password: str, *, session: ClientSession | None = None
    ) -> None:
        """Initializes a my-PV HTTPS connect."""
        super().__init__(host, session=session)

        self._password = password

    @_retry_rate_limiting
    async def _auth(self, session: ClientSession) -> bool:
        auth_url = urlunsplit([self._PROTOCOL, self._host, "/auth.jsn", None, None])

        data = urlencode({"pw": self._password}, safe=DONT_ENCODE)

        logger.debug("POST %s %s", auth_url, urlencode({"pw": "***"}, safe=DONT_ENCODE))

        try:
            response = await session.post(auth_url, data=data, **self._request_kwargs())
            response_body = await response.text()

            if response.status == 429:
                logger.error(response.reason)
                raise MyPVTooManyRequestsError(response.reason)

            if response.status == 200 and response.content_type == "application/json":
                response_json = json.loads(response_body)

                if response_json.get("auth", 0) == 1:
                    return True
            else:
                logger.error(
                    "Unexpected response %i %s: %s",
                    response.status,
                    response.reason,
                    response_body,
                )
        except json.JSONDecodeError as exc:
            logger.exception(
                "Invalid JSON for response status %i: %s",
                response.status,
                response_body,
            )
            raise MyPVConnectionError from exc
        except ClientConnectorError as exc:
            if isinstance(exc.os_error, ConnectionRefusedError):
                raise MyPVTooManyRequestsError from exc
            raise MyPVConnectionError from exc
        except (ClientError, TimeoutError) as exc:
            logger.debug(exc)
            await self.close()
            raise MyPVConnectionError from exc

        # Authentication failed.
        raise MyPVAuthenticationError

    @_handle_reauthentication
    async def _get(
        self, url: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return await super()._get(url, data)

    @_handle_reauthentication
    async def _post(self, url: str, data: dict[str, Any]) -> dict[str, Any]:
        if (not self.is_open() and not await self.open()) or self._session is None:
            raise MyPVConnectionError

        encoded_data = urlencode(data, safe=DONT_ENCODE)

        logger.debug("POST %s %s", url, encoded_data)

        try:
            response = await self._session.post(
                url, data=encoded_data, **self._request_kwargs()
            )
            response_body = await response.text()

            if response.status == 429:
                logger.error(response.reason)
                raise MyPVTooManyRequestsError(response.reason)

            response_json: dict[str, Any] = {}
            if response.content_type == "application/json":
                response_json = cast(dict[str, Any], json.loads(response_body))

                if response.status == 200:
                    return response_json

            if response.status == 401:
                raise MyPVAuthenticationError(response_json.get("msg"))

            logger.error(
                "Unexpected response %i %s: %s",
                response.status,
                response.reason,
                response_body,
            )
        except json.JSONDecodeError as exc:
            logger.exception(
                "Invalid JSON for response status %i: %s",
                response.status,
                response_body,
            )
            raise MyPVConnectionError from exc
        except ClientConnectorError as exc:
            if isinstance(exc.os_error, ConnectionRefusedError):
                raise MyPVTooManyRequestsError from exc
            raise MyPVConnectionError from exc
        except (ClientError, TimeoutError) as exc:
            logger.debug(exc)
            await self.close()
            raise MyPVConnectionError from exc

        return {}

    @_handle_rate_limiting
    async def set_setup_value(self, key: str, value: Any) -> dict[str, Any] | None:
        """Sets the setup value for the given key."""
        if not self._setup_url:
            return None

        return await self._post(self._setup_url, {key: value})

    @_handle_rate_limiting
    async def send_command(self, key: str, value: Any) -> bool:
        """Sends a command to the device."""
        if not self._setup_url:
            return False

        data = {key: value}

        await self._post(self._setup_url, data)

        return True


class MyPVCloudConnection(MyPVHTTPConnection):
    """my-PV cloud connection."""

    _PROTOCOL = "https"
    _TIMEOUT = None

    _api_token: str

    _soc_url: str | None = None
    _logdata_url: str | None = None

    _serial_number: str

    def __init__(
        self,
        serial_number: str,
        api_token: str,
        *,
        host: str | None = None,
        session: ClientSession | None = None,
    ) -> None:
        """Initializes a my-PV Cloud connect."""
        assert serial_number is not None
        assert api_token is not None

        if not host:
            host = CLOUD_HOST

        super().__init__(host, session=session)

        self._serial_number = serial_number
        self._api_token = api_token
        self._headers = {
            "Authorization": f"Bearer {self._api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def open(self) -> bool:
        """Opens the connection to the device."""
        # Close the existing connection if still open
        await self.close()

        is_online_url = urlunsplit(
            [
                self._PROTOCOL,
                self._host,
                f"/api/v1/device/{self._serial_number}/isOnline",
                None,
                None,
            ]
        )
        success = False
        try:
            session = self._get_session()

            response = await session.get(is_online_url, **self._request_kwargs())
            response_body = await response.text()
            response_json = {}
            if response.content_type == "application/json":
                response_json = json.loads(response_body)

            if response.status == 401:
                raise MyPVAuthenticationError(response_json.get("msg"))

            if response.status != 200:
                logger.error(
                    "Unexpected response %i %s: %s",
                    response.status,
                    response.reason,
                    response_body,
                )
            elif response_json.get("isOnline"):
                self._setup_url = urlunsplit(
                    [
                        self._PROTOCOL,
                        self._host,
                        f"/api/v1/device/{self._serial_number}/setup",
                        None,
                        None,
                    ]
                )
                self._data_url = urlunsplit(
                    [
                        self._PROTOCOL,
                        self._host,
                        f"/api/v1/device/{self._serial_number}/data",
                        None,
                        None,
                    ]
                )
                self._soc_url = urlunsplit(
                    [
                        self._PROTOCOL,
                        self._host,
                        f"/api/v1/device/{self._serial_number}/data/soc",
                        None,
                        None,
                    ]
                )
                query = urlencode(
                    {
                        "beginDate": "2020-01-01",
                        "endDate": "2026-03-23",
                        "timezone": time.tzname[1],
                        "interval": "1h",
                    }
                )
                # ?beginDate=2024-10-27&endDate=2024-10-29&timezone=Europe%2FVienna&interval=1h
                self._logdata_url = urlunsplit(
                    [
                        self._PROTOCOL,
                        self._host,
                        f"/api/v1/device/{self._serial_number}/logdata",
                        query,
                        None,
                    ]
                )

                success = True
        except json.JSONDecodeError:
            logger.exception(
                "Invalid JSON for response status %i: %s",
                response.status,
                response_body,
            )
        except (ClientError, TimeoutError) as exc:
            logger.debug(exc)
        finally:
            if success:
                self._connected = True
            else:
                # Close the connection if we failed to connect.
                await self.close()

        return success

    async def _put(self, url: str, data: str) -> bool:
        if (not self.is_open() and not await self.open()) or self._session is None:
            raise MyPVConnectionError

        logger.debug("PUT %s %s", url, data)

        try:
            response = await self._session.put(url, data=data, **self._request_kwargs())
            if response.status == 429:
                logger.error(response.reason)
                raise MyPVTooManyRequestsError(response.reason)

            response_body = await response.text()
            response_json = {}
            if response.content_type == "application/json":
                response_json = json.loads(response_body)

                if response.status == 200 and response_json == "ok":
                    return True

            if response.status == 401:
                raise MyPVAuthenticationError(response_json.get("msg"))

            logger.error(
                "Unexpected response %i %s: %s",
                response.status,
                response.reason,
                response_body,
            )
        except json.JSONDecodeError as exc:
            logger.exception(
                "Invalid JSON for response status %i: %s",
                response.status,
                response_body,
            )
            raise MyPVConnectionError from exc
        except (ClientError, TimeoutError) as exc:
            logger.debug(exc)
            await self.close()
            raise MyPVConnectionError from exc

        return False

    @property
    def mypv_dev(self) -> dict[str, Any] | None:
        """Returns the mypv_dev details."""
        raise NotImplementedError

    async def fetch_setup(self) -> dict[str, Any] | None:
        """Retrieves the device setup."""
        setup = await super().fetch_setup()
        return (
            typing.cast(dict[str, Any], setup.get("setup"))
            if setup and "setup" in setup
            else None
        )

    async def fetch_data(self) -> dict[str, Any] | None:
        """Retrieves the device data."""
        data = await super().fetch_data()
        if not data:
            return None
        if self._soc_url:
            soc = await self._get(self._soc_url)
            if soc and len(soc) == 2:
                data["soc"] = soc["percentage"]

        return data

    async def set_setup_value(
        self, key: str, value: Any, *, cancel: asyncio.Event | None = None
    ) -> dict[str, Any] | None:
        """Sets the setup value for the given key."""
        if not self._setup_url:
            return None

        data = json.dumps({key: value})

        return {key: value} if await self._put(self._setup_url, data) else None

    async def send_command(self, key: str, value: Any) -> bool:
        """Sends a command to the device."""
        if not self._setup_url:
            return False

        data = json.dumps({key: value})

        return await self._put(self._setup_url, data)
