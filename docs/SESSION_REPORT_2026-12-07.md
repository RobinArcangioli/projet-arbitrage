# Session report, 2026-12-04 → 2026-12-07: Strasbourg monitor and phase 2 link

What was decided and measured in this session, where the project stands, and how to
resume phase 2 on its new link. The decisions themselves are in
[DECISIONS.md](DECISIONS.md) (D28 to D35); this report points to them.

## 1. Where things stand on 2026-12-07

| Area | State |
|---|---|
| Monitor, Strasbourg (`ovh`) | Alert only. OKX, Bullish, Gate EU and Bybit EU, 12 assets against USDC (no TRX, D34): 41 books, 104 ordered pairs. Run started 2026-12-07 12:39:54 UTC, no end date. Alerts at ≥ 10 bps net and ≥ 0.50 USDC on 500 USDC (D33). |
| Monitor, Singapore (`sg`) | Stack **stopped** since 2026-12-05 at the owner's request (its Telegram alerts cluttered the channel). Binance, MEXC and Bybit stay tagged `sg`. Phase 2 keys and scripts on that server are untouched. |
| Phase 2 | Suspended since 2026-12-04 (KuCoin compliance hold on a test transfer). **New link chosen on 2026-12-07: `SOL/USDC` between Bullish and Gate EU, both directions (D35).** [PHASE2_ROADMAP.md](PHASE2_ROADMAP.md) still describes the old link (`TAO/USDT`, MEXC and KuCoin). |
| Git | `main` = `0bce959` on `origin` (D28 to D33; history rewritten on 2026-12-05 without attribution trailers). The commit holding D34, D35 and this report is local until the owner asks for a push. `docs/PHASE2_ROADMAP.md` has uncommitted edits since 2026-12-02 and is left out of commits on purpose. |

## 2. Decisions of this session

| Decision | Content |
|---|---|
| D28 | USDC is the single reference currency; USDT markets are gone. |
| D29 | Each exchange is tagged with the server that monitors it. |
| D30 | Strasbourg keeps the MiCA-authorised exchanges; Kraken and Coinbase excluded (fees), WhiteBIT (instability); Binance and MEXC monitored from Singapore only. |
| D31 | Bullish and Gate EU added at Strasbourg; `exchanges.<id>.skip_assets` for listed but empty or inactive markets. |
| D32 | Bitstamp excluded (fees), Bybit EU added, 2-day run. |
| D33 | Alert amounts divided by 10: 0.5 USDC on a 500 USDC reference size. |
| D34 | TRX dropped on every exchange; storage measured at 52 bytes a sample. |
| D35 | Phase 2 link: `SOL/USDC` between Bullish and Gate EU. |

## 3. The 2-day run (2026-12-05 14:16:39 → 2026-12-07 12:39:51 UTC)

| Exchange | Connected | Reconnects | Lag p50 / p99 | Books valid |
|---|---|---|---|---|
| OKX | 100 % | 0 | 131 / 223 ms | 99.99 % |
| Bybit EU | 99.97 % | 6 | 112 / 176 ms | 99.95 % |
| Bullish | 99.99 % | 3 | 183 / 349 ms | 99.88 % |
| Gate EU | 99.07 % | 592 | 112 / 352 ms | 97.7 to 98.9 % |

- 580 of Gate EU's reconnections came from its quiet `TRX/USDC` book (90 s without an
  update restarts the session, D11), hence D34.
- 259 opportunities recorded, 159 alerted; about 1 to 3.5 USDC each at 500 USDC. Gate EU is
  in 8 of the 10 links with the most opportunities: its thin USDC books are requoted late
  in fast markets. One was checked against Gate EU's public trades and was real.
- Engine: 176 book updates a second, 364 µs each on average, 42 % of a core, 237 MiB.
- Storage: 518 MB a day of samples with 116 pairs; about 470 MB with 104 (D34).

## 4. The phase 2 link (D35)

`SOL/USDC` between Bullish and Gate EU, both directions:

- 37 opportunities in 46 hours (19 one way, 18 the other), in 20 distinct hours: the most
  regular link, and the least dependent on the two fast markets of the run.
- 30 peaked at 15 bps net or more and 21 at 20 bps or more: the largest margin over the
  10 bps threshold.
- About 24.80 USDC captured at 500 USDC over the run (net at the first 1 Hz sample inside
  each opportunity), about 18 bps on average: about 0.09 USDC per 50 USDC position.
- Fees: Bullish 0.5 bps taker, Gate EU 0.10 % (to confirm for the account); about 22 bps
  gross for 10 bps net.
- Opportunities are short: 0.8 s median.

The comparison with BTC and ETH on the same exchanges and with XRP OKX → Bybit EU is in
D35.

## 5. Resuming phase 2

In order; "owner" steps are the owner's alone (accounts, keys, funds, real orders and
transfers).

1. **Old link's capital** (owner): the D27 capital is still on MEXC and KuCoin, the owner's
   MEXC trading ends on 2026-12-31, and the KuCoin deposit held for verification since
   2026-12-02 must be settled with KuCoin.
2. **Accounts and keys** (owner): Bullish and Gate EU accounts ready for API trading;
   dedicated keys with trading and withdrawal rights, restricted to the server's IP;
   withdrawal whitelists limited to the other exchange's deposit addresses (D27). Keys
   stay on the server, never in the chat or the repository.
3. **Execution server**: both exchanges are monitored from Strasbourg; the D27 keys were
   restricted to Singapore. Check that each exchange accepts API orders from the chosen
   server (KuCoin refused OVH France with 600004, while web trading worked).
4. **Read with the keys** (Claude): Gate EU's real fee (`GET /wallet/fee`; at 0.2 %
   instead of 0.1 %, only about 21 of the 37 opportunities would have stayed above
   10 bps), Bullish's fee tier, `SOL/USDC` order rules on both exchanges (minimum size,
   quantity step, order types), balances.
5. **Transfers**: SOL and USDC networks offered by both exchanges, withdrawal fees and
   delays; one API test transfer each way (script by Claude, run by the owner), watching
   for compliance holds.
6. **Roadmap** (Claude, validated by the owner): rewrite
   [PHASE2_ROADMAP.md](PHASE2_ROADMAP.md) for the new link: USDC instead of USDT, capital
   split per exchange (USDC and SOL), position size, threshold (higher if Gate EU's fee is
   0.2 %), transfer budget and limits (the D27 values were set for TAO and BEP20),
   milestone dates (the MEXC exit milestone no longer applies).
7. **Milestones 2.2 to 2.5** as the roadmap describes them: foundations, real positions,
   automated transfers, full run. The owner alone switches real orders and transfers on.

## 6. Open technical items (outside phase 2)

- Exchange sessions sometimes fail to close in time (`exchange_close_failed`, ccxt's
  "release all resources" warning: Gate EU 2, Bybit EU 2 in the run).
- For a few seconds after a start, samples are written for pairs whose market turns out
  not to be listed (the run report counted 120 pairs instead of 116).
- A Grafana panel description still says "About 400 MB a day" (`monitoring/dashboards.py`).
- Gate EU's stability without TRX is to be confirmed with the next run report.
- Bullish's book is read on 20 levels (the deeper-book fix was not applied, D32).

## 7. Commands

```bash
make vps-run-report VPS=ovh START=2026-12-07T12:39:54Z   # report of the current run
make vps-health VPS=ovh                                   # books and connections now
make vps-deploy VPS=ovh                                   # after a configuration change
```

Singapore stays stopped until the owner asks; it restarts with `docker compose start`
in `~/arbitrage` on the `sg` server, with `ARB_SERVER=sg` and
`COMPOSE_PROFILES=monitoring`.

The spread samples of 2026-12-05 are dropped after 2026-12-08 00:00 UTC (2-day
retention, D24); the exports used for D35 are kept with the session notes, outside the
repository.
