-- Phase 2 ledger (docs/PHASE2_ROADMAP.md milestone 2.2, docs/DECISIONS.md D38): balances,
-- positions, orders and fills of the execution link. Amounts in the units named by the
-- column (asset quantity, USDC); every timestamp is UTC.

-- Balances read from the exchanges: account checks and reconciliations.
CREATE TABLE exec_balances (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    read_at      timestamptz NOT NULL,
    exchange     text        NOT NULL,
    asset        text        NOT NULL,
    free         numeric     NOT NULL,
    locked       numeric     NOT NULL,
    source       text        NOT NULL,  -- check, reconcile
    CONSTRAINT exec_balances_amounts CHECK (free >= 0 AND locked >= 0)
);
CREATE INDEX exec_balances_read_at_idx ON exec_balances (read_at);

-- One row per position: both legs of one execution decision, same asset quantity.
CREATE TABLE exec_positions (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    symbol               text        NOT NULL,
    buy_exchange         text        NOT NULL,
    sell_exchange        text        NOT NULL,
    quantity             numeric     NOT NULL,  -- asset units, both legs
    decided_at           timestamptz NOT NULL,
    -- What the detector saw at the decision, at this quantity.
    detected_net_bps     numeric     NOT NULL,
    detected_buy_vwap    numeric     NOT NULL,
    detected_sell_vwap   numeric     NOT NULL,
    status               text        NOT NULL DEFAULT 'open',
        -- open, complete, completed_late, undone, failed
    closed_at            timestamptz,
    -- Realised: from the fills, fees included (USDC; fees in the asset valued at the
    -- fill price).
    realised_net_bps     numeric,
    realised_pnl_usdc    numeric,
    note                 text,
    CONSTRAINT exec_positions_status CHECK
        (status IN ('open', 'complete', 'completed_late', 'undone', 'failed')),
    CONSTRAINT exec_positions_exchanges CHECK (buy_exchange <> sell_exchange),
    CONSTRAINT exec_positions_quantity CHECK (quantity > 0)
);
CREATE INDEX exec_positions_decided_at_idx ON exec_positions (decided_at);

-- Orders sent for a position: its two legs, and any order that completes or undoes a
-- leg left alone.
CREATE TABLE exec_orders (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    position_id         bigint      NOT NULL REFERENCES exec_positions (id),
    role                text        NOT NULL,  -- leg, complete, undo
    exchange            text        NOT NULL,
    symbol              text        NOT NULL,
    side                text        NOT NULL,  -- buy, sell
    order_type          text        NOT NULL,  -- market
    -- Requested: an asset quantity, or a USDC amount (a Gate EU market buy, D37).
    requested_quantity  numeric,
    requested_quote     numeric,
    client_order_id     text        NOT NULL,
    exchange_order_id   text,
    sent_at             timestamptz NOT NULL,
    acknowledged_at     timestamptz,
    finished_at         timestamptz,
    status              text        NOT NULL DEFAULT 'sent',
        -- sent, open, filled, partially_filled, cancelled, rejected, unknown
    filled_quantity     numeric,
    filled_quote        numeric,
    average_price       numeric,
    fee                 numeric,
    fee_currency        text,
    error               text,
    CONSTRAINT exec_orders_role CHECK (role IN ('leg', 'complete', 'undo')),
    CONSTRAINT exec_orders_side CHECK (side IN ('buy', 'sell')),
    CONSTRAINT exec_orders_status CHECK (status IN
        ('sent', 'open', 'filled', 'partially_filled', 'cancelled', 'rejected', 'unknown')),
    CONSTRAINT exec_orders_request CHECK
        ((requested_quantity IS NULL) <> (requested_quote IS NULL)),
    CONSTRAINT exec_orders_client_id UNIQUE (exchange, client_order_id)
);
CREATE INDEX exec_orders_position_idx ON exec_orders (position_id);

-- Fills (trades) of the orders, as reported by the exchanges.
CREATE TABLE exec_fills (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id           bigint      NOT NULL REFERENCES exec_orders (id),
    exchange_trade_id  text        NOT NULL,
    filled_at          timestamptz NOT NULL,
    price              numeric     NOT NULL,
    quantity           numeric     NOT NULL,
    fee                numeric     NOT NULL,
    fee_currency       text        NOT NULL,
    is_taker           boolean,
    CONSTRAINT exec_fills_trade UNIQUE (order_id, exchange_trade_id),
    CONSTRAINT exec_fills_amounts CHECK (price > 0 AND quantity > 0)
);
