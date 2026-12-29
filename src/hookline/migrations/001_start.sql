CREATE TABLE tenants (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name       text NOT NULL,
    -- Only a hash is kept. A leaked database does not leak keys.
    key_hash   bytea NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE rate_limits (
    tenant_id uuid PRIMARY KEY REFERENCES tenants ON DELETE CASCADE,
    minute    timestamptz NOT NULL,
    used      integer NOT NULL
);

CREATE TABLE endpoints (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants ON DELETE CASCADE,
    url             text NOT NULL,
    -- Event types to send. Empty means all of them.
    event_types     text[] NOT NULL DEFAULT '{}',
    secret          bytea NOT NULL,
    active          boolean NOT NULL DEFAULT true,
    disabled_reason text,
    failing_since   timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX endpoints_by_tenant ON endpoints (tenant_id);

CREATE TABLE events (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       uuid NOT NULL REFERENCES tenants ON DELETE CASCADE,
    type            text NOT NULL,
    -- The exact text that gets signed and sent. jsonb would reorder keys and break the signature.
    body            text NOT NULL,
    idempotency_key text,
    request_hash    bytea NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, idempotency_key)
);
CREATE INDEX events_by_tenant ON events (tenant_id, created_at DESC);

CREATE TYPE delivery_state AS ENUM ('waiting', 'sending', 'delivered', 'dead');

CREATE TABLE deliveries (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id    uuid NOT NULL REFERENCES events ON DELETE CASCADE,
    endpoint_id uuid NOT NULL REFERENCES endpoints ON DELETE CASCADE,
    state       delivery_state NOT NULL DEFAULT 'waiting',
    attempts    integer NOT NULL DEFAULT 0,
    -- When it may next be picked up. While it is being sent, this is when its worker is presumed dead.
    due_at      timestamptz NOT NULL DEFAULT now(),
    created_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);
-- Finished deliveries pile up. This index only holds the few that still have work to do.
CREATE INDEX deliveries_due ON deliveries (due_at) WHERE state IN ('waiting', 'sending');
CREATE INDEX deliveries_by_event ON deliveries (event_id);
CREATE INDEX deliveries_by_endpoint ON deliveries (endpoint_id, created_at DESC);

CREATE TABLE attempts (
    delivery_id uuid NOT NULL REFERENCES deliveries ON DELETE CASCADE,
    number      integer NOT NULL,
    at          timestamptz NOT NULL DEFAULT now(),
    ms          integer NOT NULL,
    status      integer,
    -- Why it failed, in words. Null when it worked.
    error       text,
    PRIMARY KEY (delivery_id, number)
);
