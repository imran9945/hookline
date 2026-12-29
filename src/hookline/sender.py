"""Makes the HTTP request, and refuses to be used as a way into the private network.

Customers choose the URLs, so without a check someone could register http://169.254.169.254/ and read
cloud credentials from the reply. Checking the name when it is registered is not enough, because DNS can
change afterwards. So the check happens on the address that is about to be connected to.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpcore

#: Enough to show in a log. A receiver can't fill our memory by sending more.
MAX_REPLY = 2_048


class UnsafeUrl(Exception):
    """The URL points somewhere webhooks must not go."""


@dataclass(frozen=True)
class Result:
    ok: bool
    ms: int
    status: int | None = None
    error: str | None = None
    #: Seconds the receiver asked us to wait.
    retry_after: float | None = None

    @property
    def gone(self) -> bool:
        """410 means "stop sending", not "try later"."""
        return self.status == 410


def check_url(url: str, allow_private: bool) -> None:
    """The part that can be checked without DNS. Run when an endpoint is registered."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise UnsafeUrl("this is not a valid URL") from error
    if parts.scheme != "https" and not (allow_private and parts.scheme == "http"):
        raise UnsafeUrl("the URL must start with https://")
    if not parts.hostname:
        raise UnsafeUrl("the URL has no host name")
    if parts.username or parts.password:
        raise UnsafeUrl("the URL must not contain a user name or password")
    if allow_private:
        return
    if port not in (None, 443, 8443):
        raise UnsafeUrl("only ports 443 and 8443 are allowed")
    try:
        address = ipaddress.ip_address(parts.hostname)
    except ValueError:
        return
    _check_address(address)


def _check_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if isinstance(address, ipaddress.IPv6Address):
        inner = address.ipv4_mapped or address.sixtofour or (address.teredo[1] if address.teredo else None)
        if inner is not None:
            _check_address(inner)
        # NAT64 carries an IPv4 address in its last 32 bits.
        if address in ipaddress.ip_network("64:ff9b::/96"):
            _check_address(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    if not address.is_global or address.is_multicast:
        raise UnsafeUrl("the URL points to a private address")


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """Looks a name up once, checks every address, and connects to the one it checked."""

    def __init__(self, allow_private: bool) -> None:
        self._allow_private = allow_private
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - the signature belongs to httpcore
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as error:
            raise httpcore.ConnectError("the host name could not be found") from error
        addresses = [str(info[4][0]) for info in found]
        if not self._allow_private:
            for address in addresses:
                _check_address(ipaddress.ip_address(address.split("%")[0]))
        return await self._inner.connect_tcp(addresses[0], port, timeout, local_address, socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class Sender:
    # httpx would be the usual choice, but it has no public way to control which address is dialled.
    def __init__(self, timeout: float, allow_private: bool = False) -> None:
        self._timeout = timeout
        self._allow_private = allow_private
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=200,
            keepalive_expiry=15,
            network_backend=GuardedBackend(allow_private),
        )

    async def close(self) -> None:
        await self._pool.aclose()

    async def post(self, url: str, headers: Mapping[str, str], body: bytes) -> Result:
        started = time.monotonic()

        every = {
            "host": urlsplit(url).netloc,
            "content-type": "application/json",
            "content-length": str(len(body)),
            "user-agent": "Hookline/1.0",
            **headers,
        }

        def failed(error: str) -> Result:
            return Result(False, round((time.monotonic() - started) * 1000), error=error)

        try:
            check_url(url, self._allow_private)
            # One limit for the whole exchange. Separate read timeouts let a slow drip of bytes last for ever.
            async with (
                asyncio.timeout(self._timeout),
                self._pool.stream(
                    "POST",
                    url,
                    headers=list(every.items()),
                    content=body,
                ) as response,
            ):
                size = 0
                async for chunk in response.aiter_stream():
                    size += len(chunk)
                    if size > MAX_REPLY:
                        break
        except TimeoutError:
            return failed(f"no answer within {self._timeout:g} seconds")
        except UnsafeUrl as error:
            return failed(str(error))
        except httpcore.ConnectError as error:
            return failed(f"could not connect: {error}")
        except (httpcore.NetworkError, httpcore.ProtocolError, httpcore.TimeoutException, OSError) as error:
            return failed(f"the connection broke: {type(error).__name__}")

        ms = round((time.monotonic() - started) * 1000)
        # Redirects are not followed. They would skip the URL the customer registered.
        ok = 200 <= response.status < 300
        wait = next((v for k, v in response.headers if k.lower() == b"retry-after"), None)
        return Result(
            ok,
            ms,
            response.status,
            None if ok else f"answered {response.status}",
            None if ok or wait is None else _retry_after(wait.decode("latin-1")),
        )


def _retry_after(value: str) -> float | None:
    """Either a number of seconds or a date."""
    if value.strip().isdigit():
        return float(value)
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except ValueError:
        return None
