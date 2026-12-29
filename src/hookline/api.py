"""The HTTP API your own services call."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from importlib import resources
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from hookline import signing
from hookline.db import Pool, Row, make_pool
from hookline.sender import UnsafeUrl, check_url
from hookline.settings import Settings
from hookline.vault import Vault
from hookline.worker import CHANNEL

EventType = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)*$", max_length=100)]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewEndpoint(Body):
    url: Annotated[str, Field(max_length=2_000, examples=["https://example.com/webhooks"])]
    event_types: Annotated[list[EventType], Field(max_length=50, examples=[["order.paid"]])] = []


class EndpointChange(Body):
    url: Annotated[str, Field(max_length=2_000)] | None = None
    event_types: Annotated[list[EventType], Field(max_length=50)] | None = None
    active: bool | None = None


class Endpoint(BaseModel):
    id: UUID
    url: str
    event_types: list[str]
    active: bool
    disabled_reason: str | None
    failing_since: datetime | None
    created_at: datetime


class CreatedEndpoint(Endpoint):
    #: Shown once, when the endpoint is made.
    secret: str


class NewEvent(Body):
    type: Annotated[EventType, Field(examples=["order.paid"])]
    data: Annotated[dict[str, Any], Field(examples=[{"order": 1042, "total": "49.99"}])]


class Event(BaseModel):
    id: UUID
    type: str
    created_at: datetime
    deliveries: int


class Attempt(BaseModel):
    number: int
    at: datetime
    ms: int
    status: int | None
    error: str | None


State = Literal["waiting", "sending", "delivered", "dead"]


class Delivery(BaseModel):
    id: UUID
    event_id: UUID
    event_type: str
    endpoint_id: UUID
    url: str
    state: State
    attempts: int
    next_attempt_at: datetime | None
    created_at: datetime
    finished_at: datetime | None


class DeliveryDetail(Delivery):
    history: list[Attempt]


class Page(BaseModel):
    deliveries: list[Delivery]
    #: Pass as `before` to get the next page. Null on the last one.
    next: UUID | None


class Stats(BaseModel):
    waiting: int
    dead: int
    delivered: int
    #: How late the oldest due delivery is. If this grows, add a worker.
    oldest_due_seconds: float


router = APIRouter(prefix="/v1")
bearer = HTTPBearer(auto_error=False)


def hash_key(key: str) -> bytes:
    # Keys are 256 random bits, so a fast hash is enough. Slow hashes protect guessable passwords.
    return hashlib.sha256(key.encode()).digest()


async def tenant(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> UUID:
    if credentials is None:
        raise HTTPException(401, "Send your API key as: Authorization: Bearer <key>", {"WWW-Authenticate": "Bearer"})
    pool: Pool = request.app.state.pool
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                """WITH who AS (SELECT id FROM tenants WHERE key_hash = %s)
                   INSERT INTO rate_limits AS r (tenant_id, minute, used)
                   SELECT id, date_trunc('minute', now()), 1 FROM who
                   ON CONFLICT (tenant_id) DO UPDATE SET
                       used = CASE WHEN r.minute = excluded.minute THEN r.used + 1 ELSE 1 END,
                       minute = excluded.minute
                   RETURNING tenant_id, used, extract(epoch FROM minute + interval '1 minute' - now()) AS wait""",
                [hash_key(credentials.credentials)],
            )
        ).fetchone()
    if row is None:
        raise HTTPException(401, "This API key is not valid", {"WWW-Authenticate": "Bearer"})
    if row["used"] > request.app.state.settings.requests_per_minute:
        raise HTTPException(429, "Too many requests", {"Retry-After": str(int(row["wait"]) + 1)})
    found: UUID = row["tenant_id"]
    return found


Tenant = Annotated[UUID, Depends(tenant)]
ENDPOINT = "id, url, event_types, active, disabled_reason, failing_since, created_at"
DELIVERY = """
    SELECT d.id, d.event_id, e.type AS event_type, d.endpoint_id, p.url, d.state, d.attempts,
           CASE WHEN d.state = 'waiting' THEN d.due_at END AS next_attempt_at, d.created_at, d.finished_at
    FROM deliveries d JOIN events e ON e.id = d.event_id JOIN endpoints p ON p.id = d.endpoint_id
    WHERE e.tenant_id = %(tenant)s
"""


def _check(url: str, request: Request) -> None:
    try:
        check_url(url, request.app.state.settings.allow_private_urls)
    except UnsafeUrl as error:
        raise HTTPException(422, f"url: {error}") from error


async def _one(pool: Pool, sql: str, values: dict[str, Any], missing: str) -> Row:
    async with pool.connection() as conn:
        row = await (await conn.execute(sql.encode(), values)).fetchone()
    # The same answer for "not yours" and "does not exist", so ids can't be probed.
    if row is None:
        raise HTTPException(404, missing)
    return row


@router.post("/endpoints", status_code=201, tags=["Endpoints"], summary="Add an endpoint")
async def create_endpoint(new: NewEndpoint, request: Request, tenant: Tenant) -> CreatedEndpoint:
    _check(new.url, request)
    secret = signing.new_secret()
    row = await _one(
        request.app.state.pool,
        f"""INSERT INTO endpoints (tenant_id, url, event_types, secret)
            VALUES (%(tenant)s, %(url)s, %(types)s, %(secret)s) RETURNING {ENDPOINT}""",
        {
            "tenant": tenant,
            "url": new.url,
            "types": new.event_types,
            "secret": request.app.state.vault.seal(secret),
        },
        "",
    )
    return CreatedEndpoint(**row, secret=secret)


@router.get("/endpoints", tags=["Endpoints"], summary="List endpoints")
async def list_endpoints(request: Request, tenant: Tenant) -> list[Endpoint]:
    async with request.app.state.pool.connection() as conn:
        rows = await conn.execute(
            f"SELECT {ENDPOINT} FROM endpoints WHERE tenant_id = %s ORDER BY created_at",
            [tenant],
        )
        return [Endpoint(**row) for row in await rows.fetchall()]


@router.patch("/endpoints/{id}", tags=["Endpoints"], summary="Change an endpoint, or turn it on or off")
async def change_endpoint(id: UUID, change: EndpointChange, request: Request, tenant: Tenant) -> Endpoint:
    if change.url is not None:
        _check(change.url, request)
    row = await _one(
        request.app.state.pool,
        f"""UPDATE endpoints SET
                url = coalesce(%(url)s, url),
                event_types = coalesce(%(types)s::text[], event_types),
                active = coalesce(%(active)s, active),
                disabled_reason = CASE WHEN %(active)s THEN NULL
                                       WHEN NOT %(active)s THEN 'Turned off by hand' ELSE disabled_reason END,
                failing_since = CASE WHEN %(active)s THEN NULL ELSE failing_since END
            WHERE id = %(id)s AND tenant_id = %(tenant)s RETURNING {ENDPOINT}""",
        {
            "id": id,
            "tenant": tenant,
            "url": change.url,
            "types": change.event_types,
            "active": change.active,
        },
        "No such endpoint",
    )
    return Endpoint(**row)


@router.delete("/endpoints/{id}", status_code=204, tags=["Endpoints"], summary="Delete an endpoint and its log")
async def delete_endpoint(id: UUID, request: Request, tenant: Tenant) -> None:
    await _one(
        request.app.state.pool,
        "DELETE FROM endpoints WHERE id = %(id)s AND tenant_id = %(tenant)s RETURNING id",
        {"id": id, "tenant": tenant},
        "No such endpoint",
    )


@router.post("/events", status_code=202, tags=["Events"], summary="Send an event to every endpoint that wants it")
async def create_event(
    new: NewEvent,
    request: Request,
    response: Response,
    tenant: Tenant,
    idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
) -> Event:
    """Answers as soon as the event is saved. Workers send it.

    Send an `Idempotency-Key` if you might retry this call. A second call with the same key and the same
    body returns the first event with status 200, and sends nothing twice.
    """
    data = json.dumps(new.data, ensure_ascii=False, separators=(",", ":"))
    if len(data.encode()) > request.app.state.settings.max_payload_bytes:
        raise HTTPException(413, f"data is over {request.app.state.settings.max_payload_bytes:,} bytes")
    request_hash = hashlib.sha256(f"{new.type}\n{data}".encode()).digest()
    event_id = uuid4()
    async with request.app.state.pool.connection() as conn:
        # The event and its deliveries are saved together or not at all.
        row = await (
            await conn.execute(
                """WITH clock AS (SELECT now() AS at)
                   INSERT INTO events (id, tenant_id, type, body, idempotency_key, request_hash, created_at)
                   SELECT %(id)s, %(tenant)s, %(type)s,
                          '{"id":"' || %(id)s::text || '","type":' || to_json(%(type)s::text)::text ||
                          ',"timestamp":"' || to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') ||
                          '","data":' || %(data)s || '}',
                          %(key)s, %(hash)s, at
                   FROM clock
                   ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                   RETURNING id, type, created_at""",
                {
                    "id": event_id,
                    "tenant": tenant,
                    "type": new.type,
                    "data": data,
                    "key": idempotency_key,
                    "hash": request_hash,
                },
            )
        ).fetchone()
        if row is not None:
            made = await conn.execute(
                """INSERT INTO deliveries (event_id, endpoint_id)
                   SELECT %s, id FROM endpoints
                   WHERE tenant_id = %s AND active AND (event_types = '{}' OR %s = ANY(event_types))""",
                [event_id, tenant, new.type],
            )
            await conn.execute(f"NOTIFY {CHANNEL}")
            return Event(**row, deliveries=made.rowcount)
        first = await (
            await conn.execute(
                """SELECT id, type, created_at, request_hash,
                          (SELECT count(*) FROM deliveries WHERE event_id = e.id) AS deliveries
                   FROM events e WHERE tenant_id = %s AND idempotency_key = %s""",
                [tenant, idempotency_key],
            )
        ).fetchone()
    if bytes(first["request_hash"]) != request_hash:
        raise HTTPException(409, "This Idempotency-Key was already used for a different event")
    response.status_code = 200
    return Event(**{k: first[k] for k in ("id", "type", "created_at", "deliveries")})


@router.get("/deliveries", tags=["Deliveries"], summary="List deliveries, newest first")
async def list_deliveries(
    request: Request,
    tenant: Tenant,
    state: State | None = None,
    endpoint: UUID | None = None,
    event: UUID | None = None,
    before: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Page:
    async with request.app.state.pool.connection() as conn:
        cursor = await conn.execute(
            DELIVERY
            + """ AND (%(state)s::text IS NULL OR d.state::text = %(state)s)
                  AND (%(endpoint)s::uuid IS NULL OR d.endpoint_id = %(endpoint)s)
                  AND (%(event)s::uuid IS NULL OR d.event_id = %(event)s)
                  AND (%(before)s::uuid IS NULL OR (d.created_at, d.id) <
                       (SELECT created_at, id FROM deliveries WHERE id = %(before)s))
                  ORDER BY d.created_at DESC, d.id DESC LIMIT %(limit)s""",
            {
                "tenant": tenant,
                "state": state,
                "endpoint": endpoint,
                "event": event,
                "before": before,
                "limit": limit,
            },
        )
        rows = [Delivery(**row) for row in await cursor.fetchall()]
    return Page(deliveries=rows, next=rows[-1].id if len(rows) == limit else None)


@router.get("/deliveries/{id}", tags=["Deliveries"], summary="One delivery, with every attempt")
async def get_delivery(id: UUID, request: Request, tenant: Tenant) -> DeliveryDetail:
    row = await _one(
        request.app.state.pool,
        DELIVERY + " AND d.id = %(id)s",
        {"tenant": tenant, "id": id},
        "No such delivery",
    )
    async with request.app.state.pool.connection() as conn:
        history = await conn.execute(
            "SELECT number, at, ms, status, error FROM attempts WHERE delivery_id = %s ORDER BY number", [id]
        )
        return DeliveryDetail(**row, history=[Attempt(**a) for a in await history.fetchall()])


@router.post("/deliveries/{id}/replay", status_code=202, tags=["Deliveries"], summary="Send a finished one again")
async def replay(id: UUID, request: Request, tenant: Tenant) -> Delivery:
    """Makes a new delivery of the same event. The receiver sees the same `webhook-id`, so it can tell."""
    old = await _one(
        request.app.state.pool,
        DELIVERY + " AND d.id = %(id)s",
        {"tenant": tenant, "id": id},
        "No such delivery",
    )
    if old["state"] not in ("delivered", "dead"):
        raise HTTPException(409, "This delivery is still being tried")
    async with request.app.state.pool.connection() as conn:
        new = await (
            await conn.execute(
                """INSERT INTO deliveries (event_id, endpoint_id)
                   SELECT %s, id FROM endpoints WHERE id = %s AND active RETURNING id""",
                [old["event_id"], old["endpoint_id"]],
            )
        ).fetchone()
        if new is None:
            raise HTTPException(409, "The endpoint is turned off. Turn it on first")
        await conn.execute(f"NOTIFY {CHANNEL}")
    row = await _one(request.app.state.pool, DELIVERY + " AND d.id = %(id)s", {"tenant": tenant, "id": new["id"]}, "")
    return Delivery(**row)


@router.get("/stats", tags=["Deliveries"], summary="Queue size and delay")
async def stats(request: Request, tenant: Tenant) -> Stats:
    row = await _one(
        request.app.state.pool,
        """SELECT count(*) FILTER (WHERE d.state IN ('waiting', 'sending')) AS waiting,
                  count(*) FILTER (WHERE d.state = 'dead') AS dead,
                  count(*) FILTER (WHERE d.state = 'delivered') AS delivered,
                  greatest(0, coalesce(extract(epoch FROM now() - min(d.due_at)
                      FILTER (WHERE d.state = 'waiting')), 0)) AS oldest_due_seconds
           FROM deliveries d JOIN events e ON e.id = d.event_id WHERE e.tenant_id = %(tenant)s""",
        {"tenant": tenant},
        "",
    )
    return Stats(**row)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()  # type: ignore[call-arg]  # filled from the environment

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.pool = make_pool(settings)
        await app.state.pool.open(wait=True, timeout=30)
        yield
        await app.state.pool.close()

    app = FastAPI(title="Hookline", version="1.0.0", description="Send webhooks that arrive.", lifespan=lifespan)
    app.state.settings = settings
    app.state.vault = Vault(settings)
    app.include_router(router)

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        async with app.state.pool.connection(timeout=2) as conn:
            await conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    async def console() -> HTMLResponse:
        page = resources.files("hookline").joinpath("console.html").read_text(encoding="utf-8")
        policy = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'"
        return HTMLResponse(page, headers={"Content-Security-Policy": policy, "X-Frame-Options": "DENY"})

    return app
