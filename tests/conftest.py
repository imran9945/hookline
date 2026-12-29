from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

import httpx
import psycopg
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from hookline.api import create_app, hash_key
from hookline.db import Pool, make_pool, migrate
from hookline.settings import Settings

DATABASE = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/hookline_test")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=SecretStr(DATABASE),
        encryption_key=SecretStr(Fernet.generate_key().decode()),
        retry_delays=[5, 30],
        timeout=1,
        allow_private_urls=True,
    )


@pytest.fixture
async def pool(settings: Settings) -> AsyncIterator[Pool]:
    async with await psycopg.AsyncConnection.connect(DATABASE, autocommit=True) as conn:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    async with make_pool(settings) as pool:
        await migrate(pool)
        yield pool


async def add_tenant(pool: Pool, key: str) -> None:
    async with pool.connection() as conn:
        await conn.execute("INSERT INTO tenants (name, key_hash) VALUES ('t', %s)", [hash_key(key)])


Client = Callable[[str], httpx.AsyncClient]


@pytest.fixture
async def client(settings: Settings, pool: Pool) -> AsyncIterator[Client]:
    app = create_app(settings)
    clients: list[httpx.AsyncClient] = []

    def make(key: str) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app)
        made = httpx.AsyncClient(
            transport=transport, base_url="http://api", headers={"Authorization": f"Bearer {key}"} if key else {}
        )
        clients.append(made)
        return made

    async with app.router.lifespan_context(app):
        yield make
        for made in clients:
            await made.aclose()


@pytest.fixture
async def api(client: Client, pool: Pool) -> httpx.AsyncClient:
    await add_tenant(pool, "key-a")
    return client("key-a")


@dataclass
class Receiver:
    """A real HTTP server that answers with whatever the test queued up."""

    url: str = ""
    requests: list[tuple[dict[str, str], bytes]] = field(default_factory=list)
    #: Raw replies, used in order. The last one repeats.
    replies: list[bytes] = field(default_factory=lambda: [b"HTTP/1.1 204 No Content\r\n\r\n"])
    delay: float = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            headers = {
                k.lower(): v.strip() for k, _, v in (line.partition(":") for line in head.split("\r\n")[1:] if line)
            }
            body = await reader.readexactly(int(headers["content-length"]))
            self.requests.append((headers, body))
            await asyncio.sleep(self.delay)
            writer.write(self.replies.pop(0) if len(self.replies) > 1 else self.replies[0])
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def answer(self, *statuses: int, headers: str = "") -> None:
        self.replies = [f"HTTP/1.1 {s} X\r\nContent-Length: 0\r\n{headers}\r\n".encode() for s in statuses]


@pytest.fixture
async def receiver() -> AsyncIterator[Receiver]:
    made = Receiver()
    server = await asyncio.start_server(made.handle, "127.0.0.1", 0)
    made.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/hook"
    yield made
    server.close()
