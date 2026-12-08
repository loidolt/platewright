-- Platewright schema, version 3: requesters suggest models that aren't in the catalog yet.

CREATE TABLE suggestions (
    id           INTEGER PRIMARY KEY,
    requester_id INTEGER NOT NULL REFERENCES requesters (id),
    url          TEXT NOT NULL,
    title        TEXT NOT NULL DEFAULT '',  -- what the requester called it
    description  TEXT NOT NULL DEFAULT '',
    qty          INTEGER NOT NULL DEFAULT 0 CHECK (qty >= 0),  -- 0 = only suggesting
    due          TEXT,
    status       TEXT NOT NULL DEFAULT 'suggested'
                 CHECK (status IN ('suggested', 'added', 'available', 'requested', 'declined', 'cancelled')),
    model_id     INTEGER REFERENCES models (id) ON DELETE SET NULL,
    request_id   INTEGER REFERENCES requests (id) ON DELETE SET NULL,
    reply        TEXT NOT NULL DEFAULT '',
    mw_title     TEXT NOT NULL DEFAULT '',  -- what MakerWorld said, when the link is a MakerWorld page
    mw_designer  TEXT NOT NULL DEFAULT '',
    mw_license   TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    decided_at   TEXT,
    decided_by   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX suggestions_status ON suggestions (status);
