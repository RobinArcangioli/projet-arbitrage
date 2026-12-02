# Phase 2 roadmap

Validated by the project owner on 2026-12-02, at the end of the phase 2 preparation
meeting. Decision record: [DECISIONS.md](DECISIONS.md) D27. Nothing in this file is
implemented yet.

Phase 2 is the real, automated execution of arbitrage at small scale on one link, with
automated transfers between the two exchanges. It runs in December 2026, on the
Singapore server (`sg`, D26).

## Goal

- **Validate real execution end to end and measure what the monitor cannot see**: the
  fill rate of both legs, the gap between the detected and the realised spread, the
  latency from order to fill, the real fees, and the real cost and delay of transfers.
- Profit is a secondary goal, not a success condition. The overall result is expected to
  be negative: at this size, transfer fees are far above the trading gains (see
  [Figures](#figures-behind-the-choices)). That is the price of the measurement.

## Scope

- **One link: `TAO/USDT` between MEXC and KuCoin, in both directions.** MEXC → KuCoin
  carried 43 of the 50 opportunities of the reference run; KuCoin → MEXC is rare but
  rebalances the inventory without a transfer.
- **Generic engine.** The link, the exchanges, the sizes, the networks and the addresses
  are configuration. Nothing in the engine is specific to MEXC, so that it can serve
  another link after 2026-12-31.
- **Real orders from the start.** There is no `paper` mode and no intermediate stage:
  the modes are `alert_only` and `live`.
- **The whole cycle is automated**: detection, positions, transfers, resumption.
- **The project owner alone activates real orders and transfers.** The code never enables
  them by default.

## Capital and positions

- **Capital: 200 USDT per exchange**, i.e. 100 USDT and about 100 USDT of TAO on MEXC, and
  the same on KuCoin. The engine never uses more than this allocation, whatever the real
  balance of the account.
- **Position size: 50 USDT.** Both legs carry the same quantity of TAO. MEXC's quantity
  step for `TAOUSDT` is 0.01 TAO (`baseSizePrecision` in exchangeInfo, to confirm in 2.2),
  so a position is about 0.27 TAO, i.e. about 49.7 USDT at 184 USDT per TAO.
- **Several positions per opportunity**, one after the other, as long as the order book
  and the capital allow: before each new position, the opportunity is evaluated again on
  the updated books. With this capital, a direction holds at most two positions before
  it is blocked.
- **Execution threshold**: net spread of at least 10 bps at the position size, trading
  fees included. The real cost of transfers is excluded, otherwise no trade would ever
  pass; it is measured and capped separately.

## Execution model

- **Market orders by quantity on both legs, sent at the same time.** At 50 USDT the top
  of the book covers the position; the main risk is a leg that does not fill, which a
  market order removes. MEXC lists only `LIMIT`, `MARKET` and `LIMIT_MAKER` for
  `TAOUSDT` (no IOC).
- **A leg left alone** (one leg filled, the other not): the missing leg is completed at
  once at market. If that fails, the filled leg is undone. Then the link pauses and an
  alert is sent. Two such events in 24 hours trigger the kill switch.
- **Balances are reconciled** with the exchanges before each position and after each
  transfer.

## Transfers

- **Trigger**: a direction is blocked, i.e. the USDT or the TAO of one exchange is below
  one position (50 USDT).
- **Action**: two withdrawals restore 100 USDT and about 100 USDT of TAO on each
  exchange: TAO one way, USDT the other.
- **Tracking**: each transfer is followed from the withdrawal to the credit on the other
  exchange. Trading in the blocked direction resumes automatically once the funds are
  credited. A transfer not credited within a maximum delay raises an alert and pauses
  the link.
- **USDT network**: the cheapest network that both exchanges support for USDT. It is
  chosen in 2.1.
- **Withdrawal rights** (D27): dedicated API keys with trading and withdrawal rights,
  restricted to the Singapore server's IP; on each exchange, withdrawals are limited by
  its address whitelist to the deposit addresses of the other exchange; amounts are
  capped by the engine.
- **First automated transfer**: no test endpoint for withdrawals is known (to verify), so
  the first automated transfer is real and runs while the owner watches.

## Guardrails

| Guardrail | Rule |
|---|---|
| Allocation | At most 200 USDT per exchange, whatever the real balance |
| Position | 50 USDT, same TAO quantity on both legs |
| Execution threshold | Net ≥ 10 bps at the position size, trading fees included, transfer cost excluded |
| Freshness | Valid books only (D11, D18), with a stricter freshness for execution, set from the latencies measured in Singapore |
| Price coherence | The prices of both legs stay close to the median of the other monitored exchanges |
| Daily loss | 5 USDT of realised loss per day, excluding transfer fees and the revaluation of TAO |
| Transfers | Whitelisted addresses only; a fee budget and a maximum number of cycles per day, set after the manual transfers of 2.1; alert and pause when a transfer is late |
| Leg left alone | Complete at market, otherwise undo; pause and alert; kill switch after two in 24 hours |
| Kill switch | `/stop` on Telegram, accepted from the owner's chat only; automatic on a balance gap, an unresolved leg, a burst of API errors or a late transfer; restart by the owner only |
| MEXC deadline | No trade on MEXC after 2026-12-29 |
| Activation | Real orders and transfers are switched on by the owner only |

## Success criteria

- At least **20 complete real positions** (both legs filled) and at least **5 automated
  transfer cycles** from withdrawal to credit.
- **No leg left open** and **no unexplained balance gap**.
- Published measurements:
  - the gap between the detected and the realised spread;
  - the latency from order to fill, per exchange;
  - the duration and the real fees of transfers;
  - the profit and loss in three parts: arbitrage, transfer fees, and the revaluation of
    TAO. The TAO stock of about 200 USDT stays constant through the trades, so a 5 % move
    of TAO weighs about 10 USDT, far more than the arbitrage gains.

## Milestones

| Milestone | Dates | Content | Who |
|---|---|---|---|
| **2.0 Framing** | 12-02 → 12-03 | This roadmap, D27, the specification updated | Claude, owner's approval |
| **2.1 Accounts** | 12-03 → 12-06 | Initial capital on both exchanges (KuCoin held 189.55 USDT and 0.11 TAO on 12-02, so about 80 USDT of TAO to buy). New dedicated keys (trading and withdrawal, IP restriction, address whitelist); old keys deleted. One manual transfer each way to measure fees and delays and to check that no manual step blocks an API withdrawal from KuCoin to MEXC (EU transfer-of-funds information, e-mail confirmation). Choice of the USDT network. | owner |
| **2.2 Foundations** | 12-03 → 12-07, in parallel | Repository guardrails rewritten (order and withdrawal code allowed, but only behind the `live` mode). Phase 2 configuration and its validation. Private read access: balances, real account fees, market rules (quantity steps, minimums), deposit and withdrawal status. Database ledger of orders, fills, positions, transfers and balances. Unit tests and the exchanges' test-order endpoints. Each exchange's conditions for the withdrawal right checked in its official documentation. | Claude |
| **2.3 Real positions** | 12-07 → 12-11 | Position loop (50 USDT, both directions, while book and capital allow). Both legs at once, handling of a leg left alone, balance reconciliation, risk manager, kill switch, Telegram commands. **The owner switches real orders on around 12-11.** | Claude, then owner |
| **2.4 Automated transfers** | 12-11 → 12-15 | Trigger on a blocked direction, back to 100/100 on each exchange, tracking until credit, maximum delay, fee budget, automatic resumption. **The owner switches transfers on around 12-15.** | Claude, then owner |
| **2.5 Full run** | 12-15 → 12-28 | The whole cycle without intervention, daily Telegram report, review of the measurements around 12-21 | automatic |
| **2.6 MEXC exit** | 12-29 → 12-31 | No trade on MEXC after 12-29; MEXC funds brought back to KuCoin by the transfer mechanism; final phase 2 report | automatic, then Claude |

Real orders start in two steps, trades first and transfers four days later, to get real
measurements earlier; this is not a paper stage.

## Figures behind the choices

**Reference run** (OVH France, 2026-11-26 21:37 → 11-30 06:08 UTC, 3.4 days; threshold
10 bps net, reference size 5,000 USDT; values at the peak of each opportunity, so an upper
bound):

| TAO/USDT | MEXC → KuCoin | KuCoin → MEXC |
|---|---|---|
| Opportunities | 43 (none on 11-28) | 7, all on 11-29 |
| Duration p10 / median / p90 | 0.5 / 2.1 / 20 s | 0.4 / 0.7 / 12 s |
| Total time | 6.5 min | 0.5 min |
| Net at the peak, median / max | 13.7 / 45 bps | 15 / 74 bps |
| Maximum profitable size, median | 6,500 USDT | 10,100 USDT |

- Average gross spread 31–37 bps; trading fees 15 bps (MEXC taker 0.05 %, KuCoin taker
  0.1 %).
- Opportunities last about 2 seconds, so execution must be automatic.
- A 50 USDT position at the median 13.7 bps earns about 0.07 USDT.

**Transfer and order rules** read on 2026-12-02 from the public endpoints (KuCoin
`GET /api/v3/currencies/{currency}` and `GET /api/v2/symbols/{symbol}`; MEXC
[exchangeInfo](https://www.mexc.com/api-docs/spot-v3/market-data-endpoints/exchange-information)):

- KuCoin withdrawal fees: TAO 0.0027 TAO (Bittensor network, 10 confirmations), about
  0.50 USDT; USDT 0.02 on Plasma, 0.5 on Aptos, TON, NEAR or KCC, 0.8 on Polygon,
  1.99 on TRC20, 5.5 on ERC20. MEXC's withdrawal fees can only be read with the account's
  key; they are measured in 2.1.
- KuCoin `TAO-USDT`: quantity step 0.0001 TAO, minimum order 0.1 USDT. MEXC `TAOUSDT`:
  quantity step 0.01 TAO, taker 0.05 %.
- A rebalancing cycle (two withdrawals) therefore costs roughly 0.5 to 2.5 USDT, against
  about 0.14 USDT earned by the two positions that empty a direction. Without a cap,
  several cycles a day for two weeks could cost tens to hundreds of USDT: hence the fee
  budget and the maximum number of cycles per day.

## To measure or settle during the phase

- MEXC's withdrawal fees and the USDT network common to both exchanges (2.1).
- The fee budget and the maximum number of transfer cycles per day (after 2.1).
- The execution freshness thresholds, from the latencies measured in Singapore (2.2).
- Each exchange's conditions for API withdrawals and whether a withdrawal test endpoint
  exists (2.2).
