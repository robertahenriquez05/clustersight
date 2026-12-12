-- Current state of each node. "version" increases on every change and is used for
-- optimistic locking: a transition must say which version it expects, so two operators
-- acting on stale screens can't both "win".
CREATE TABLE IF NOT EXISTS nodes (
    id          TEXT PRIMARY KEY,
    rack        TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'healthy'
                CHECK (state IN ('healthy', 'degraded', 'draining', 'in_repair', 'returned')),
    version     INTEGER NOT NULL DEFAULT 1,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Append-only audit log: every state change, who made it, and why.
CREATE TABLE IF NOT EXISTS node_events (
    id          BIGSERIAL PRIMARY KEY,
    node_id     TEXT NOT NULL REFERENCES nodes(id),
    from_state  TEXT,
    to_state    TEXT NOT NULL,
    actor       TEXT NOT NULL,
    reason      TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS node_events_node_idx ON node_events (node_id, created_at DESC);

-- Latest status of every alert Alertmanager has told us about (keyed by its fingerprint).
CREATE TABLE IF NOT EXISTS alerts (
    fingerprint TEXT PRIMARY KEY,
    alertname   TEXT NOT NULL,
    status      TEXT NOT NULL,          -- firing | resolved
    severity    TEXT,
    node_id     TEXT,
    rack        TEXT,
    summary     TEXT,
    starts_at   TIMESTAMPTZ,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
