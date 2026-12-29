import asyncio
import socket
from typing import Any

import pytest

from hookline.sender import Sender, UnsafeUrl, check_url

from .conftest import Receiver


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/",
        "ftp://example.com/",
        "https:///path",
        "https://user:pass@example.com/",
        "https://example.com:22/",
        "https://example.com:99999/",
        "https://127.0.0.1/",
        "https://10.1.2.3/",
        "https://169.254.169.254/latest/meta-data/",
        "https://100.64.0.1/",
        "https://0.0.0.0/",
        "https://224.0.0.1/",
        "https://[::1]/",
        "https://[fd00::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://[64:ff9b::a9fe:a9fe]/",
        "https://[2002:7f00:1::]/",
    ],
)
def test_refuses_unsafe_urls(url: str) -> None:
    with pytest.raises(UnsafeUrl):
        check_url(url, allow_private=False)


@pytest.mark.parametrize("url", ["https://example.com/hook?x=1", "https://93.184.215.14/", "https://example.com:8443/"])
def test_accepts_public_urls(url: str) -> None:
    check_url(url, allow_private=False)


async def test_a_public_name_that_points_inside_is_stopped_at_connect_time(monkeypatch: pytest.MonkeyPatch) -> None:
    async def lookup(host: str, port: int, **_: Any) -> list[Any]:
        # One good address and one bad: any bad one is enough to refuse.
        return [(socket.AF_INET, 1, 6, "", ("93.184.215.14", port)), (socket.AF_INET, 1, 6, "", ("10.0.0.5", port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    sender = Sender(timeout=1)
    result = await sender.post("https://innocent.example/", {}, b"{}")
    await sender.close()
    assert (result.ok, result.status) == (False, None)
    assert "private address" in (result.error or "")


async def test_reports_what_went_wrong(receiver: Receiver) -> None:
    sender = Sender(timeout=0.3, allow_private=True)
    receiver.answer(500)
    assert (await sender.post(receiver.url, {}, b"{}")).error == "answered 500"
    receiver.replies = [b"nonsense\r\n\r\n"]
    assert "the connection broke" in ((await sender.post(receiver.url, {}, b"{}")).error or "")
    receiver.delay = 1
    assert (await sender.post(receiver.url, {}, b"{}")).error == "no answer within 0.3 seconds"
    assert "could not connect" in ((await sender.post("http://127.0.0.1:1/", {}, b"{}")).error or "")
    await sender.close()


async def test_a_redirect_is_a_failure_and_is_not_followed(receiver: Receiver) -> None:
    sender = Sender(timeout=1, allow_private=True)
    receiver.answer(302, headers=f"Location: {receiver.url}\r\n")
    assert not (await sender.post(receiver.url, {}, b"{}")).ok
    assert len(receiver.requests) == 1
    await sender.close()


async def test_stops_reading_a_huge_reply(receiver: Receiver) -> None:
    sender = Sender(timeout=2, allow_private=True)
    receiver.replies = [b"HTTP/1.1 200 OK\r\nContent-Length: 50000000\r\n\r\n" + b"x" * 100_000]
    assert (await sender.post(receiver.url, {}, b"{}")).ok
    await sender.close()


@pytest.mark.parametrize(
    ("value", "low", "high"),
    [("120", 120, 120), ("Wed, 21 Oct 2015 07:28:00 GMT", 0, 0), ("soon", None, None)],
)
async def test_reads_retry_after(receiver: Receiver, value: str, low: float | None, high: float | None) -> None:
    sender = Sender(timeout=1, allow_private=True)
    receiver.answer(503, headers=f"Retry-After: {value}\r\n")
    result = await sender.post(receiver.url, {}, b"{}")
    await sender.close()
    assert result.retry_after == low == high
