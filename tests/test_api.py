from __future__ import annotations

import asyncio

import httpx
import pytest

from hookline.cli import main
from hookline.db import Pool, migrate
from hookline.settings import Settings

from .conftest import DATABASE, Client, add_tenant
from .test_worker import add_endpoint, send

EVENT = {"type": "order.paid", "data": {"order": 1}}


async def test_needs_a_valid_key(client: Client, pool: Pool) -> None:
    for key in ("", "wrong"):
        reply = await client(key).get("/v1/endpoints")
        assert (reply.status_code, reply.headers["www-authenticate"]) == (401, "Bearer")


async def test_one_customer_cannot_see_or_touch_another(api: httpx.AsyncClient, client: Client, pool: Pool) -> None:
    await add_tenant(pool, "key-b")
    other = client("key-b")
    endpoint = await add_endpoint(api, "http://receiver.test/")
    event = await send(api)
    (delivery,) = (await api.get("/v1/deliveries")).json()["deliveries"]

    assert (await other.get("/v1/endpoints")).json() == []
    assert (await other.get("/v1/deliveries", params={"event": event["id"]})).json()["deliveries"] == []
    assert (await other.get("/v1/stats")).json()["waiting"] == 0
    for method, path in [
        ("PATCH", f"/v1/endpoints/{endpoint['id']}"),
        ("DELETE", f"/v1/endpoints/{endpoint['id']}"),
        ("GET", f"/v1/deliveries/{delivery['id']}"),
        ("POST", f"/v1/deliveries/{delivery['id']}/replay"),
    ]:
        assert (await other.request(method, path, json={})).status_code == 404, path
    assert (await send(other))["deliveries"] == 0


async def test_only_sends_the_types_an_endpoint_asked_for(api: httpx.AsyncClient) -> None:
    await add_endpoint(api, "http://all.test/")
    await add_endpoint(api, "http://paid.test/", event_types=["order.paid"])
    assert (await send(api, "order.paid"))["deliveries"] == 2
    assert (await send(api, "order.shipped"))["deliveries"] == 1


async def test_the_same_key_sends_once_even_when_calls_race(api: httpx.AsyncClient, pool: Pool) -> None:
    await add_endpoint(api, "http://receiver.test/")
    headers = {"Idempotency-Key": "order-1"}
    replies = await asyncio.gather(*(api.post("/v1/events", json=EVENT, headers=headers) for _ in range(20)))
    assert sorted(r.status_code for r in replies) == [200] * 19 + [202]
    assert len({r.json()["id"] for r in replies}) == 1
    assert len((await api.get("/v1/deliveries")).json()["deliveries"]) == 1
    different = await api.post("/v1/events", json={**EVENT, "data": {"order": 2}}, headers=headers)
    assert different.status_code == 409


async def test_the_secret_is_shown_once_and_stored_encrypted(api: httpx.AsyncClient, pool: Pool) -> None:
    secret = (await add_endpoint(api, "http://receiver.test/"))["secret"]
    assert "secret" not in (await api.get("/v1/endpoints")).json()[0]
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT secret FROM endpoints")).fetchone()
    assert row is not None
    assert secret.encode() not in bytes(row["secret"])


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("/v1/events", {"type": "bad type!", "data": {}}, 422),
        ("/v1/events", {"type": "a.b", "data": []}, 422),
        ("/v1/events", {"type": "a.b", "data": {}, "extra": 1}, 422),
        ("/v1/events", {"type": "a.b", "data": {"x": "y" * 300_000}}, 413),
        ("/v1/endpoints", {"url": "ftp://x.test/"}, 422),
        ("/v1/endpoints", {"url": "https://user:pw@x.test/"}, 422),
    ],
)
async def test_refuses_bad_input(api: httpx.AsyncClient, path: str, body: object, status: int) -> None:
    assert (await api.post(path, json=body)).status_code == status


async def test_pages_through_deliveries_made_in_the_same_instant(api: httpx.AsyncClient) -> None:
    for n in range(5):
        await add_endpoint(api, f"http://r{n}.test/")
    await send(api)
    seen: list[str] = []
    before = None
    while True:
        page = (await api.get("/v1/deliveries", params={"limit": 2} | ({"before": before} if before else {}))).json()
        seen += [d["id"] for d in page["deliveries"]]
        before = page["next"]
        if before is None:
            break
    assert len(seen) == len(set(seen)) == 5
    assert (await api.get("/v1/deliveries", params={"state": "dead"})).json()["deliveries"] == []


async def test_limits_requests_per_minute(settings: Settings, client: Client, pool: Pool) -> None:
    await add_tenant(pool, "key-a")
    settings.requests_per_minute = 3
    api = client("key-a")
    statuses = [(await api.get("/v1/stats")).status_code for _ in range(4)]
    if statuses[-1] == 200:  # the minute turned over halfway
        statuses = [(await api.get("/v1/stats")).status_code for _ in range(4)]
    assert statuses[-1] == 429
    assert 1 <= int((await api.get("/v1/stats")).headers["retry-after"]) <= 61


async def test_delete_and_pages(api: httpx.AsyncClient) -> None:
    endpoint = await add_endpoint(api, "http://receiver.test/")
    assert (await api.delete(f"/v1/endpoints/{endpoint['id']}")).status_code == 204
    assert (await api.get("/health")).json() == {"status": "ok"}
    page = await api.get("/")
    assert "script-src" in page.headers["content-security-policy"]


async def test_migrating_twice_changes_nothing(pool: Pool) -> None:
    assert await migrate(pool) == []


def test_command_line(
    settings: Settings, pool: Pool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir("/")
    assert main(["new-key"]) == 0
    assert len(capsys.readouterr().out.strip()) == 44
    monkeypatch.setenv("HOOKLINE_DATABASE_URL", DATABASE)
    monkeypatch.setenv("HOOKLINE_ENCRYPTION_KEY", "not-a-key-hunter2")
    assert main(["migrate"]) == 2
    errors = capsys.readouterr().err
    assert "HOOKLINE_ENCRYPTION_KEY: Value error, not a valid key" in errors
    assert "hunter2" not in errors


async def test_prune_keeps_what_is_still_being_sent(
    api: httpx.AsyncClient, pool: Pool, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    from hookline.cli import _run

    await add_endpoint(api, "http://receiver.test/", event_types=["keep.me"])
    await send(api, "keep.me")
    await send(api, "drop.me")
    async with pool.connection() as conn:
        await conn.execute("UPDATE events SET created_at = now() - interval '40 days'")
    await _run(argparse.Namespace(command="prune", days=30), settings)
    await _run(argparse.Namespace(command="add-tenant", name="New"), settings)
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT type FROM events")).fetchall()
        tenants = await (await conn.execute("SELECT count(*) AS n FROM tenants")).fetchone()
    assert [r["type"] for r in rows] == ["keep.me"]
    assert tenants == {"n": 2}
