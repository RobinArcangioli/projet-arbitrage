-- Events of the execution link (docs/PHASE2_ROADMAP.md milestone 2.3, docs/DECISIONS.md
-- D39): start, kill switch and resume, pauses, balance gaps, blocked directions, daily
-- reports. The last 'stop' or 'resume' gives the state after a restart: a kill switch
-- survives it.
CREATE TABLE exec_events (
    id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at      timestamptz NOT NULL,
    kind    text        NOT NULL,
    detail  text        NOT NULL DEFAULT '',
    CONSTRAINT exec_events_kind CHECK (kind IN (
        'start', 'stop', 'resume', 'pause', 'balance_gap', 'blocked', 'daily_report'))
);
CREATE INDEX exec_events_kind_at_idx ON exec_events (kind, at);
