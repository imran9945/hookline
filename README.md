# Hookline

Sends webhooks that arrive: signed, retried, and safe to replay.

[![CI](https://github.com/imran9945/hookline/actions/workflows/ci.yml/badge.svg)](https://github.com/imran9945/hookline/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-141414)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-141414)](LICENSE)

![The console: seven deliveries that arrived, some after a retry, and one that was given up on after four tries](docs/screenshots/console.png)

A service that sits between your application and your customers' servers. You make one API call, and it takes care of getting the event there. Built with FastAPI, PostgreSQL and nothing else: no Redis, no message broker.

## The problem

Sending a webhook looks like one line of code. Then a customer's server is down for an hour, or answers after 40 seconds, or your process restarts halfway through a send. Orders go missing, and nobody finds out until the customer calls.

| What goes wrong | What Hookline does |
|---|---|
| The receiver is down | Tries again after 5 seconds, 30 seconds, 2 minutes and so on, for about 37 hours |
| It stays down | Marks the delivery dead and keeps it, ready to send again with one click |
| Your worker crashes halfway | Another worker notices and takes over |
| Your own call to Hookline times out, so you repeat it | The same `Idempotency-Key` never makes a second event |
| Everything retries at the same second and knocks the receiver over again | Spreads retries by 20% either way, and respects `Retry-After` |
| A customer enters `http://169.254.169.254/` as their URL | Refuses to connect to private addresses, even when DNS changes later |

## Try it

You need Docker.

```
git clone https://github.com/imran9945/hookline.git
cd hookline
make up                 # database, API and worker
KEY=$(make -s tenant)   # an API key
```

Add an endpoint. The reply contains its signing secret, which is shown only once.

```
curl localhost:8000/v1/endpoints -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"url": "http://host.docker.internal:9000/", "event_types": ["order.paid"]}'
```

In another terminal, start a receiver that checks signatures and fails 30% of the time:

```
uv run python examples/receiver.py --secret whsec_... --fail 0.3
```

Send an event, then open http://localhost:8000 to watch it arrive:

```
curl localhost:8000/v1/events -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: order-1042-paid' \
  -d '{"type": "order.paid", "data": {"order": 1042, "total": "49.99"}}'
```

## API

Interactive documentation is at `/docs`, and the OpenAPI file at `/openapi.json`.

| Call | What it does |
|---|---|
| `POST /v1/endpoints` | Add a URL, and choose which event types it gets |
| `GET`, `PATCH`, `DELETE /v1/endpoints` | List, change, turn on or off, delete |
| `POST /v1/events` | Send an event. Answers 202 as soon as it is saved |
| `GET /v1/deliveries` | List deliveries. Filter by state, endpoint or event |
| `GET /v1/deliveries/{id}` | One delivery, with every attempt |
| `POST /v1/deliveries/{id}/replay` | Send a finished delivery again |
| `GET /v1/stats` | Queue size, and how late the oldest delivery is |

## Receiving a webhook

Requests follow the [Standard Webhooks](https://www.standardwebhooks.com/) specification, so receivers can check them with its libraries for most languages. In Python, `hookline.signing.verify` does it:

```python
verify(secret, headers, body)   # raises SignatureError if forged, changed or older than five minutes
```

Delivery is **at least once**, and order is not guaranteed. A receiver should remember each `webhook-id` and ignore one it has seen. [`examples/receiver.py`](examples/receiver.py) shows how.

## How it works

```mermaid
sequenceDiagram
  participant A as Your app
  participant H as Hookline API
  participant P as PostgreSQL
  participant W as Worker
  participant C as Customer
  A->>H: POST /v1/events
  H->>P: save event and deliveries in one transaction
  H-->>A: 202
  P-)W: NOTIFY
  W->>P: claim due rows, SKIP LOCKED, with a deadline
  W->>C: signed POST
  alt answered 2xx
    W->>P: delivered
  else anything else
    W->>P: due again later, or dead
  end
```

**PostgreSQL is the queue.** Workers claim rows with `FOR UPDATE SKIP LOCKED`, so any number of them can run without waiting for each other or sending the same thing twice. The event and its queue entries are saved in one transaction, which a separate broker can't offer.

**A claim is a lease, not a lock.** It carries a deadline. If the worker dies, the row becomes due again. If the worker was only slow, its late result is ignored, because the row now belongs to someone else.

**The body is stored as text.** `jsonb` would reorder keys, and a signature covers exact bytes.

| Path | What it holds |
|---|---|
| `src/hookline/api.py` | HTTP API |
| `src/hookline/worker.py` | Claiming, retrying, recording, turning bad endpoints off |
| `src/hookline/sender.py` | The HTTP request, and the private-network guard |
| `src/hookline/signing.py` | Signing and verifying |
| `src/hookline/migrations/` | Database schema |

## Settings

Environment variables, or a `.env` file. [`.env.example`](.env.example) lists all of them. Only two are required:

| Variable | Meaning |
|---|---|
| `HOOKLINE_DATABASE_URL` | PostgreSQL 14 or newer |
| `HOOKLINE_ENCRYPTION_KEY` | Encrypts signing secrets. Make one with `hookline new-key`, and back it up: without it, the secrets can't be read |

## Run it without Docker

```
uv sync
uv run hookline migrate
uv run hookline add-tenant "My company"
uv run hookline api        # one terminal
uv run hookline worker     # another, as many as you like
```

In production, put the API behind a reverse proxy with TLS, and run `hookline prune --days 30` once a day. Stopping a worker with SIGTERM lets it finish what it is sending. There is no hosted demo, because a public one would let anyone send requests from my server.

## Tests

```
make check
```

The tests use a real PostgreSQL and a real HTTP server, not mocks. Some of what they prove:

- Four workers send 100 deliveries, each exactly once
- Twenty identical calls at the same moment make one event
- A slow worker that lost its lease can't overwrite the newer result
- Signatures match a published Standard Webhooks example
- A public host name that resolves to a private address is stopped at connect time

CI also builds the containers and sends one event through them.

## Next

- Rotating a signing secret without downtime. The signature format already allows two at once
- Metrics for Prometheus

## Contributing and licence

See [CONTRIBUTING.md](CONTRIBUTING.md). [SECURITY.md](SECURITY.md) lists what is protected, what isn't, and how to report a problem. [MIT licence](LICENSE).

A personal project by [Muhammad Imran](https://github.com/imran9945).
