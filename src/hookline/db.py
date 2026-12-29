"""Connections and schema migrations."""

from __future__ import annotations

from importlib import resources
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from hookline.settings import Settings

Connection = AsyncConnection[DictRow]
Pool = AsyncConnectionPool[Connection]
Row = dict[str, Any]

#: Any fixed number works. It stops two processes that start together from migrating at once.
MIGRATION_LOCK = 748_213


def make_pool(settings: Settings, size: int = 10) -> Pool:
    return AsyncConnectionPool(
        settings.database_url.get_secret_value(),
        connection_class=AsyncConnection[DictRow],
        kwargs={"row_factory": dict_row},
        min_size=1,
        max_size=size,
        open=False,
    )


async def migrate(pool: Pool) -> list[str]:
    """Apply every migration that has not run yet, all in one transaction. Returns their names."""
    files = sorted(
        (f for f in resources.files("hookline.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    async with pool.connection() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", [MIGRATION_LOCK])
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS migrations (name text PRIMARY KEY, at timestamptz DEFAULT now())"
        )
        done = {row["name"] for row in await (await conn.execute("SELECT name FROM migrations")).fetchall()}
        new = [f for f in files if f.name not in done]
        for file in new:
            await conn.execute(file.read_bytes())
            await conn.execute("INSERT INTO migrations (name) VALUES (%s)", [file.name])
    return [f.name for f in new]
