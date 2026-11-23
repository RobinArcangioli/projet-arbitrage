-- Phase 1 history (specification section 6.6; docs/DECISIONS.md D1 and D13).
-- Every amount is in USDT; every timestamp is UTC (timestamptz).

-- One row per finished opportunity, built around its range and duration:
--   range    = [threshold_bps : max_net_bps]   (net of fees, at the reference size)
--   duration = ended_at - started_at           (duration_ms)
CREATE TABLE opportunities (
    id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset                    text        NOT NULL,
    symbol                   text        NOT NULL,  -- identical on both legs (D1)
    buy_exchange             text        NOT NULL,
    sell_exchange            text        NOT NULL,
    threshold_bps            numeric     NOT NULL,  -- lower bound: threshold in force
    max_net_bps              numeric     NOT NULL,  -- upper bound: max net spread observed
    net_bps_range            numrange    GENERATED ALWAYS AS
                                 (numrange(threshold_bps, max_net_bps, '[]')) STORED,
    started_at               timestamptz NOT NULL,
    ended_at                 timestamptz NOT NULL,
    duration_ms              numeric     NOT NULL,
    close_reason             text        NOT NULL,  -- below_threshold or shutdown
    min_net_profit_usdt      numeric     NOT NULL,  -- second threshold in force
    reference_size_usdt      numeric     NOT NULL,
    -- Context of the peak (the evaluation with max_net_bps), at the reference size.
    max_at                   timestamptz NOT NULL,
    gross_bps_at_max         numeric     NOT NULL,
    fees_bps_at_max          numeric     NOT NULL,
    rebalancing_bps_at_max   numeric     NOT NULL,
    net_profit_usdt_at_max   numeric     NOT NULL,
    amount_at_max            numeric     NOT NULL,  -- reference amount, in asset units
    buy_vwap_at_max          numeric     NOT NULL,
    sell_vwap_at_max         numeric     NOT NULL,
    buy_fee_rate             numeric     NOT NULL,  -- taker fees used
    sell_fee_rate            numeric     NOT NULL,
    buy_book_age_ms_at_max   numeric     NOT NULL,
    sell_book_age_ms_at_max  numeric     NOT NULL,
    -- Maximum profitable size at the peak (NULL when not even one valid amount was).
    max_profitable_size      numeric,               -- in asset units
    max_profit_usdt          numeric,               -- net profit at that size
    max_size_limited_by      text,                  -- profitability, max_trade_size, book_depth
    recorded_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT opportunities_time_order CHECK (started_at <= ended_at),
    CONSTRAINT opportunities_range_order CHECK (threshold_bps <= max_net_bps)
);
CREATE INDEX opportunities_started_at_idx ON opportunities (started_at);
CREATE INDEX opportunities_pair_idx
    ON opportunities (symbol, buy_exchange, sell_exchange, started_at);

-- Ordered pairs of exchanges per symbol, referenced by spread_samples (2 bytes per row
-- instead of three text columns: about 7.8 million samples a day with six exchanges).
CREATE TABLE spread_pairs (
    id             smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    symbol         text NOT NULL,
    buy_exchange   text NOT NULL,
    sell_exchange  text NOT NULL,
    CONSTRAINT spread_pairs_key UNIQUE (symbol, buy_exchange, sell_exchange)
);

-- Net spread at the reference size of every pair, sampled at storage.spread_sample_hz,
-- including below the threshold. One partition per UTC day, created ahead by the engine;
-- retention drops whole partitions (storage.spread_samples_retention_days).
CREATE TABLE spread_samples (
    sampled_at  timestamptz    NOT NULL,
    pair_id     smallint       NOT NULL REFERENCES spread_pairs (id),
    net_bps     numeric(10, 2)           -- NULL: the pair could not be evaluated
) PARTITION BY RANGE (sampled_at);
CREATE INDEX spread_samples_sampled_at_idx ON spread_samples USING brin (sampled_at);

CREATE VIEW spread_samples_view AS
SELECT s.sampled_at,
       split_part(p.symbol, '/', 1) AS asset,
       p.symbol,
       p.buy_exchange,
       p.sell_exchange,
       s.net_bps
FROM spread_samples s
JOIN spread_pairs p ON p.id = s.pair_id;

-- Connections, disconnections and resynchronisations of the connectors.
CREATE TABLE connector_events (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at  timestamptz NOT NULL,
    exchange     text        NOT NULL,
    symbol       text,
    kind         text        NOT NULL,  -- connected, disconnected, resync, symbol_unavailable
    reason       text,
    detail       text
);
CREATE INDEX connector_events_occurred_at_idx ON connector_events (occurred_at);

-- Summary per asset and pair of exchanges (section 6.6).
CREATE VIEW opportunity_summary AS
SELECT asset,
       buy_exchange,
       sell_exchange,
       count(*)                                                     AS opportunities,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)     AS median_duration_ms,
       max(duration_ms)                                             AS max_duration_ms,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY max_net_bps)     AS median_max_net_bps,
       percentile_cont(0.9) WITHIN GROUP (ORDER BY max_net_bps)     AS p90_max_net_bps,
       max(max_net_bps)                                             AS max_max_net_bps,
       min(started_at)                                              AS first_started_at,
       max(started_at)                                              AS last_started_at
FROM opportunities
GROUP BY asset, buy_exchange, sell_exchange;

-- Same, per asset only.
CREATE VIEW opportunity_summary_by_asset AS
SELECT asset,
       count(*)                                                     AS opportunities,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)     AS median_duration_ms,
       max(duration_ms)                                             AS max_duration_ms,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY max_net_bps)     AS median_max_net_bps,
       percentile_cont(0.9) WITHIN GROUP (ORDER BY max_net_bps)     AS p90_max_net_bps,
       max(max_net_bps)                                             AS max_max_net_bps
FROM opportunities
GROUP BY asset;

-- Distribution of max_net_bps per asset, in 5 bps buckets ([from : from + 5)).
CREATE VIEW opportunity_max_net_bps_distribution AS
SELECT asset,
       floor(max_net_bps / 5) * 5  AS bucket_from_bps,
       count(*)                    AS opportunities
FROM opportunities
GROUP BY asset, floor(max_net_bps / 5) * 5;
