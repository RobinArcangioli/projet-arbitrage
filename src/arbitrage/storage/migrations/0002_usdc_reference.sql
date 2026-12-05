-- USDC replaces USDT as the single reference currency (docs/DECISIONS.md D28).
-- The amount columns follow it. Rows recorded before this migration hold USDT amounts:
-- their `symbol` (e.g. BTC/USDT) names the quote currency the amounts are expressed in.
ALTER TABLE opportunities RENAME COLUMN min_net_profit_usdt TO min_net_profit_usdc;
ALTER TABLE opportunities RENAME COLUMN reference_size_usdt TO reference_size_usdc;
ALTER TABLE opportunities RENAME COLUMN net_profit_usdt_at_max TO net_profit_usdc_at_max;
ALTER TABLE opportunities RENAME COLUMN max_profit_usdt TO max_profit_usdc;
COMMENT ON TABLE opportunities IS
    'Amounts are in the quote currency of symbol: USDC since D28, USDT before.';
