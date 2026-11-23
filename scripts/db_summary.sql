-- Overview of the history database (make db-summary / make vps-db-summary).
\pset footer off

\echo '== Applied schema migrations'
SELECT version, name, applied_at FROM schema_migrations ORDER BY version;

\echo '== Opportunities per asset and pair of exchanges (opportunity_summary)'
SELECT asset, buy_exchange, sell_exchange, opportunities,
       round(median_duration_ms::numeric) AS median_ms,
       round(max_duration_ms) AS max_ms,
       round(median_max_net_bps::numeric, 2) AS median_max_bps,
       round(max_max_net_bps, 2) AS max_bps,
       last_started_at
FROM opportunity_summary
ORDER BY opportunities DESC
LIMIT 20;

\echo '== Latest opportunities'
SELECT id, symbol, buy_exchange, sell_exchange,
       '[' || round(threshold_bps, 2) || ' : ' || round(max_net_bps, 2) || ']' AS range_bps,
       round(duration_ms) AS duration_ms, started_at, close_reason
FROM opportunities
ORDER BY id DESC
LIMIT 10;

\echo '== Net spread samples over the last hour: best pairs (bps)'
SELECT symbol, buy_exchange, sell_exchange,
       count(*) AS samples,
       count(net_bps) AS evaluable,
       round(avg(net_bps), 2) AS avg_bps,
       max(net_bps) AS max_bps,
       round(100.0 * count(*) FILTER (WHERE net_bps >= 0) / count(*), 2) AS pct_positive
FROM spread_samples_view
WHERE sampled_at > now() - interval '1 hour'
GROUP BY symbol, buy_exchange, sell_exchange
ORDER BY max(net_bps) DESC NULLS LAST
LIMIT 10;

\echo '== Connector events over the last 24 hours'
SELECT exchange, kind, count(*) AS events, max(occurred_at) AS last_at
FROM connector_events
WHERE occurred_at > now() - interval '24 hours'
GROUP BY exchange, kind
ORDER BY exchange, kind;

\echo '== Disk usage'
SELECT 'spread_samples (all partitions)' AS relation,
       pg_size_pretty(sum(pg_total_relation_size(i.inhrelid))) AS size,
       count(*) AS partitions
FROM pg_inherits i
JOIN pg_class p ON p.oid = i.inhparent
WHERE p.relname = 'spread_samples'
UNION ALL
SELECT 'opportunities', pg_size_pretty(pg_total_relation_size('opportunities')), NULL
UNION ALL
SELECT 'connector_events', pg_size_pretty(pg_total_relation_size('connector_events')), NULL
UNION ALL
SELECT 'database', pg_size_pretty(pg_database_size(current_database())), NULL;
