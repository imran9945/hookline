from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from hookline.db import Pool
from hookline.settings import Settings
from hookline.signing import verify
from hookline.worker import Worker, retry_delay

from .conftest import Receiver


async def add_endpoint(api: httpx.AsyncClient, url: str, **extra: Any) -> dict[str, Any]:
    reply = await api.post("/v1/endpoints", json={"url": url, **extra})
    assert reply.status_code == 201, reply.text
    made: dict[str, Any] = reply.json()
    return made


async def send(api: httpx.AsyncClient, type: str = "order.paid", **data: Any) -> dict[str, Any]:
    reply = await api.post("/v1/events", json={"type": type, "data": data})
    assert reply.status_code == 202, reply.text
    made: dict[str, Any] = reply.json()
    return made


async def only_delivery(api: httpx.AsyncClient) -> dict[str, Any]:
    (listed,) = (await api.get("/v1/deliveries")).json()["deliveries"]
    full: dict[str, Any] = (await api.get(f"/v1/deliveries/{listed['id']}")).json()
    return full


async def skip_wait(pool: Pool) -> None:
    async with pool.connection() as conn:
        await conn.execute("UPDATE deliveries SET due_at = now() WHERE state IN ('waiting', 'sending')")


async def test_delivers_a_signed_event_the_receiver_can_verify(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    endpoint = await add_endpoint(api, receiver.url)
    event = await send(api, order=1042, name='Zoë "Z" \U0001f389')
    assert await Worker(settings, pool).drain() == 1

    ((headers, body),) = receiver.requests
    verify(endpoint["secret"], headers, body)
    assert headers["webhook-id"] == event["id"]
    sent = json.loads(body)
    assert (sent["id"], sent["type"]) == (event["id"], "order.paid")
    assert sent["data"] == {"order": 1042, "name": 'Zoë "Z" \U0001f389'}
    delivery = await only_delivery(api)
    assert (delivery["state"], delivery["attempts"]) == ("delivered", 1)
    assert delivery["history"][0]["status"] == 204


async def test_tries_again_until_it_works(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    await add_endpoint(api, receiver.url)
    await send(api)
    receiver.answer(500, 200)
    worker = Worker(settings, pool)
    await worker.drain()
    waiting = await only_delivery(api)
    assert (waiting["state"], waiting["next_attempt_at"] is not None) == ("waiting", True)
    assert await worker.drain() == 0, "it must wait before trying again"
    await skip_wait(pool)
    await worker.drain()
    done = await only_delivery(api)
    assert done["state"] == "delivered"
    assert [(a["number"], a["status"]) for a in done["history"]] == [(1, 500), (2, 200)]
    # Both attempts carry the same id, so the receiver can ignore a repeat.
    assert len({h["webhook-id"] for h, _ in receiver.requests}) == 1


async def test_gives_up_after_the_last_try_and_can_be_replayed(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    await add_endpoint(api, receiver.url)
    await send(api)
    receiver.answer(500)
    worker = Worker(settings, pool)
    for _ in range(3):
        await worker.drain()
        await skip_wait(pool)
    dead = await only_delivery(api)
    assert (dead["state"], dead["attempts"]) == ("dead", 3)

    receiver.answer(200)
    replayed = await api.post(f"/v1/deliveries/{dead['id']}/replay")
    assert replayed.status_code == 202
    await worker.drain()
    assert (await api.get(f"/v1/deliveries/{replayed.json()['id']}")).json()["state"] == "delivered"


async def test_410_turns_the_endpoint_off(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    await add_endpoint(api, receiver.url)
    await send(api)
    receiver.answer(410)
    await Worker(settings, pool).drain()
    (endpoint,) = (await api.get("/v1/endpoints")).json()
    assert (endpoint["active"], endpoint["disabled_reason"]) == (False, "The receiver answered 410 Gone")
    delivery = await only_delivery(api)
    assert (delivery["state"], delivery["attempts"]) == ("dead", 1)
    assert (await api.post(f"/v1/deliveries/{delivery['id']}/replay")).status_code == 409
    assert (await send(api))["deliveries"] == 0


async def test_an_endpoint_that_fails_for_days_is_turned_off_and_success_resets_the_clock(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    endpoint = await add_endpoint(api, receiver.url)
    worker = Worker(settings, pool)

    async def state() -> tuple[bool, bool]:
        (e,) = (await api.get("/v1/endpoints")).json()
        return e["active"], e["failing_since"] is not None

    receiver.answer(500)
    await send(api)
    await worker.drain()
    assert await state() == (True, True)
    receiver.answer(200)
    await send(api)
    await worker.drain()
    assert await state() == (True, False)

    receiver.answer(500)
    async with pool.connection() as conn:
        await conn.execute("UPDATE endpoints SET failing_since = now() - interval '6 days'")
    await send(api)
    await worker.drain()
    assert await state() == (False, True)
    await api.patch(f"/v1/endpoints/{endpoint['id']}", json={"active": True})
    assert await state() == (True, False)


async def test_many_workers_send_every_delivery_exactly_once(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    await add_endpoint(api, receiver.url)
    await asyncio.gather(*(send(api, n=n) for n in range(100)))
    workers = [Worker(settings.model_copy(update={"concurrency": 7}), pool) for _ in range(4)]
    assert sum(await asyncio.gather(*(w.drain() for w in workers))) == 100
    assert sorted(json.loads(body)["data"]["n"] for _, body in receiver.requests) == list(range(100))


async def test_another_worker_takes_over_when_one_dies(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    await add_endpoint(api, receiver.url)
    await send(api)
    # What the database looks like when a worker is killed halfway through a request.
    async with pool.connection() as conn:
        await conn.execute("UPDATE deliveries SET state = 'sending', attempts = 1, due_at = now() + interval '40s'")
    worker = Worker(settings, pool)
    assert await worker.drain() == 0, "the first worker still has time"
    await skip_wait(pool)
    assert await worker.drain() == 1
    delivery = await only_delivery(api)
    assert (delivery["state"], [a["number"] for a in delivery["history"]]) == ("delivered", [2])


async def test_a_worker_that_lost_its_turn_cannot_overwrite_the_result(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    await add_endpoint(api, receiver.url)
    await send(api)
    receiver.answer(500, 200)
    receiver.delay = 0.3
    slow = asyncio.create_task(Worker(settings, pool).drain())
    await asyncio.sleep(0.15)
    await skip_wait(pool)
    receiver.delay = 0
    await Worker(settings, pool).drain()
    await slow
    assert (await only_delivery(api))["attempts"] == 2
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT number FROM attempts")).fetchall()
    assert [r["number"] for r in rows] == [2]


async def test_runs_until_stopped_reacts_quickly_and_finishes_its_work(
    api: httpx.AsyncClient, settings: Settings, pool: Pool, receiver: Receiver
) -> None:
    await add_endpoint(api, receiver.url)
    worker = Worker(settings, pool)
    running = asyncio.create_task(worker.run())
    await asyncio.sleep(0.3)
    receiver.delay = 0.3
    await send(api)
    async with asyncio.timeout(0.5):
        while not receiver.requests:
            await asyncio.sleep(0.01)
    worker.stop()
    await asyncio.wait_for(running, 3)
    assert (await only_delivery(api))["state"] == "delivered"


@pytest.mark.parametrize(
    ("attempt", "asked", "jitter", "expected"),
    [
        (1, None, 0.5, 10),
        (1, None, 0, 8),
        (1, None, 1, 12),
        (2, None, 0.5, 60),
        (3, None, 0.5, None),
        (1, 300.0, 0.5, 300),
        (1, 1.0, 0.5, 10),
        (1, 1e9, 0.5, 86_400),
    ],
)
def test_retry_delay(attempt: int, asked: float | None, jitter: float, expected: float | None) -> None:
    delay = retry_delay(attempt, [10, 60], asked, lambda: jitter)
    assert delay == (None if expected is None else pytest.approx(expected))
