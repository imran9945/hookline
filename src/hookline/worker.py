"""Takes due deliveries from the database, sends them, and records what happened.

PostgreSQL is the queue. `FOR UPDATE SKIP LOCKED` lets any number of workers take different rows without
waiting for each other. Taking a row also sets a deadline: if a worker dies halfway, the row becomes due
again and another worker sends it. That makes delivery at-least-once, never at-most-once.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from typing import Any
from uuid import UUID

import psycopg

from hookline import signing
from hookline.db import Pool, Row
from hookline.sender import Result, Sender
from hookline.settings import Settings
from hookline.vault import Vault

log = logging.getLogger("hookline.worker")

CHANNEL = "hookline_due"
#: How often to look for work when no notification arrives. Retries become due without one.
POLL_SECONDS = 1.0
#: The longest a receiver can ask us to wait.
MAX_RETRY_AFTER = 86_400

CLAIM = """
WITH due AS (
    SELECT id FROM deliveries
    WHERE state IN ('waiting', 'sending') AND due_at <= now()
    ORDER BY due_at
    LIMIT %(limit)s
    FOR UPDATE SKIP LOCKED
)
UPDATE deliveries d
SET state = 'sending', attempts = d.attempts + 1, due_at = now() + make_interval(secs => %(lease)s)
FROM due, events e, endpoints p
WHERE d.id = due.id AND e.id = d.event_id AND p.id = d.endpoint_id
RETURNING d.id, d.attempts, d.endpoint_id, e.id AS event_id, e.body, p.url, p.secret, p.active
"""


def retry_delay(
    attempt: int, delays: list[float], asked: float | None, jitter: Callable[[], float] = random.random
) -> float | None:
    """Seconds until the next try after `attempt` failed, or None when there are no tries left."""
    if attempt > len(delays):
        return None
    # Spread by a fifth either way, so that a receiver coming back up isn't hit by everything at once.
    delay = delays[attempt - 1] * (0.8 + 0.4 * jitter())
    return max(delay, min(asked or 0.0, MAX_RETRY_AFTER))


class Worker:
    def __init__(self, settings: Settings, pool: Pool, sender: Sender | None = None) -> None:
        self._settings = settings
        self._pool = pool
        self._vault = Vault(settings)
        self._sender = sender or Sender(settings.timeout, settings.allow_private_urls)
        self._stopping = asyncio.Event()
        self._wake = asyncio.Event()
        self._running: set[asyncio.Task[None]] = set()

    def stop(self) -> None:
        """Finish what is being sent, take nothing new."""
        self._stopping.set()
        self._wake.set()

    async def run(self) -> None:
        listener = asyncio.create_task(self._listen())
        try:
            while not self._stopping.is_set():
                self._wake.clear()
                try:
                    taken = await self._fill()
                except psycopg.OperationalError:
                    log.exception("Lost the database, trying again")
                    taken = 0
                # A full batch usually means more is waiting, so only pause when there was room left over.
                if taken == 0 or len(self._running) >= self._settings.concurrency:
                    await self._pause()
        finally:
            listener.cancel()
            await asyncio.gather(listener, *self._running, return_exceptions=True)
            await self._sender.close()

    async def drain(self) -> int:
        """Send everything that is due now, then return how many were sent."""
        total = 0
        while taken := await self._fill():
            total += taken
            await asyncio.gather(*self._running)
        return total

    async def _pause(self) -> None:
        waits = {asyncio.create_task(self._wake.wait()), *self._running}
        done, _ = await asyncio.wait(waits, timeout=POLL_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        for task in waits - done - self._running:
            task.cancel()

    async def _fill(self) -> int:
        room = self._settings.concurrency - len(self._running)
        if room <= 0:
            return 0
        # Twice the timeout leaves time to record the result before anyone assumes this worker died.
        lease = self._settings.timeout * 2 + 10
        async with self._pool.connection() as conn:
            rows = await (await conn.execute(CLAIM, {"limit": room, "lease": lease})).fetchall()
        for row in rows:
            task = asyncio.create_task(self._deliver(row))
            self._running.add(task)
            task.add_done_callback(self._running.discard)
        return len(rows)

    async def _listen(self) -> None:
        url = self._settings.database_url.get_secret_value()
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    async for _ in conn.notifies():
                        self._wake.set()
            except psycopg.OperationalError:
                # Only the fast path is lost. Polling still finds the work.
                await asyncio.sleep(5)

    async def _deliver(self, row: Row) -> None:
        try:
            if row["active"]:
                body = row["body"].encode()
                signed = signing.headers(self._vault.open(row["secret"]), str(row["event_id"]), body)
                result = await self._sender.post(row["url"], signed, body)
            else:
                result = Result(False, 0, error="the endpoint is turned off")
            await self._record(row, result)
        except Exception:
            # Leave the row alone. It becomes due again when its lease runs out.
            log.exception("Delivery %s was not finished", row["id"])

    async def _record(self, row: Row, result: Result) -> None:
        attempt: int = row["attempts"]
        delay = retry_delay(attempt, list(self._settings.retry_delays), result.retry_after)
        final = result.ok or result.gone or not row["active"] or delay is None
        state = "delivered" if result.ok else "dead" if final else "waiting"
        async with self._pool.connection() as conn:
            # If the lease ran out, another worker owns the row now and its result is the one that counts.
            cursor = await conn.execute(
                """UPDATE deliveries
                   SET state = %s, due_at = now() + make_interval(secs => %s),
                       finished_at = CASE WHEN %s THEN now() END
                   WHERE id = %s AND state = 'sending' AND attempts = %s""",
                [state, delay or 0, final, row["id"], attempt],
            )
            if cursor.rowcount == 0:
                return
            await conn.execute(
                "INSERT INTO attempts (delivery_id, number, ms, status, error) VALUES (%s, %s, %s, %s, %s)",
                [row["id"], attempt, result.ms, result.status, result.error],
            )
            if row["active"]:
                await self._update_health(conn, row["endpoint_id"], result)
        log.info(
            "delivery=%s attempt=%s state=%s status=%s ms=%s",
            row["id"],
            attempt,
            state,
            result.status,
            result.ms,
        )

    async def _update_health(self, conn: psycopg.AsyncConnection[Any], endpoint: UUID, result: Result) -> None:
        if result.ok:
            # The condition avoids writing the same row again on every success.
            await conn.execute(
                "UPDATE endpoints SET failing_since = NULL WHERE id = %s AND failing_since IS NOT NULL",
                [endpoint],
            )
            return
        await conn.execute(
            """WITH now_failing AS (
                   SELECT id, coalesce(failing_since, now()) AS since,
                          coalesce(failing_since < now() - make_interval(secs => %(limit)s), false) AS too_long
                   FROM endpoints WHERE id = %(id)s FOR UPDATE)
               UPDATE endpoints p
               SET failing_since = f.since,
                   active = NOT (%(gone)s OR f.too_long),
                   disabled_reason = CASE
                       WHEN %(gone)s THEN 'The receiver answered 410 Gone'
                       WHEN f.too_long
                       THEN 'Failed since ' || to_char(f.since AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') || ' UTC'
                   END
               FROM now_failing f WHERE p.id = f.id AND p.active""",
            {"gone": result.gone, "limit": self._settings.disable_after, "id": endpoint},
        )
