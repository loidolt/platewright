-- Platewright schema, version 2: the request portal. Requesters are people without a Bambuddy
-- account who ask for parts; an admin accepts a request, which then becomes a demand.

CREATE TABLE requesters (
    id             INTEGER PRIMARY KEY,
    email          TEXT NOT NULL UNIQUE,  -- lower case
    name           TEXT NOT NULL,
    org            TEXT NOT NULL DEFAULT '',
    active         INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL,
    created_by     TEXT NOT NULL DEFAULT '',
    last_signin_at TEXT
);

-- One-time sign-in links. Only the sha256 of the token is kept.
CREATE TABLE signin_tokens (
    token_hash   TEXT PRIMARY KEY,
    requester_id INTEGER NOT NULL REFERENCES requesters (id) ON DELETE CASCADE,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    used_at      TEXT
);
CREATE INDEX signin_tokens_requester ON signin_tokens (requester_id, created_at);

CREATE TABLE requests (
    id           INTEGER PRIMARY KEY,
    requester_id INTEGER NOT NULL REFERENCES requesters (id),
    status       TEXT NOT NULL DEFAULT 'requested'
                 CHECK (status IN ('requested', 'accepted', 'declined', 'cancelled')),
    due          TEXT NOT NULL,
    notes        TEXT NOT NULL DEFAULT '',  -- from the requester
    reply        TEXT NOT NULL DEFAULT '',  -- from the operator
    demand_id    INTEGER REFERENCES demands (id) ON DELETE SET NULL,
    created_at   TEXT NOT NULL,
    decided_at   TEXT,
    decided_by   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX requests_status ON requests (status);

CREATE TABLE request_items (
    request_id INTEGER NOT NULL REFERENCES requests (id) ON DELETE CASCADE,
    model_id   INTEGER NOT NULL REFERENCES models (id),
    qty        INTEGER NOT NULL CHECK (qty > 0),
    PRIMARY KEY (request_id, model_id)
);
