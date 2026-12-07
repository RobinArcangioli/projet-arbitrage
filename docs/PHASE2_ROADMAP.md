# Phase 2 roadmap

Validated by the project owner on 2026-12-02 (D27), then rewritten on 2026-12-07 for the
new link (D35), the Strasbourg server (D36) and a first stage with trades only (D37).
Milestones 2.0 to 2.3 are implemented (D38, D39); real orders are not switched on yet.

Phase 2 is the real, automated execution of arbitrage at small scale on one link. It
starts with trades only: the link has opportunities in both directions, so the trades
themselves rebalance the inventory. Automated transfers between the two exchanges come
in a second stage, after a review of the trading results. Phase 2 runs from December 2026
to January 2027, on the Strasbourg server (`ovh`, D36).

## Goal

- **Validate real execution end to end and measure what the monitor cannot see**: the
  fill rate of both legs, the gap between the detected and the realised spread, the
  latency from order to fill, and the real fees.
- Profit is a secondary goal, not a success condition. At 50 USDC a position, a typical
  opportunity earns about 0.1 USDC; the measurements are the point.

## Scope

- **One link: `SOL/USDC` between Bullish and Gate EU, in both directions** (D35). Over the
  2-day run, 30 of its 37 opportunities peaked at 15 bps net or more, 14 one way and 16
  the other.
- **Trades only in the first stage.** No withdrawal is sent by the engine before the
  transfers milestone (2.6). A direction that runs out of stock waits for the other
  direction (see [Inventory without transfers](#inventory-without-transfers)).
- **Generic engine.** The link, the exchanges, the sizes and the threshold are
  configuration. Nothing in the engine is specific to Bullish or Gate EU.
- **Real orders from the start.** There is no `paper` mode and no intermediate stage:
  the modes are `alert_only` and `live`.
- **The project owner alone activates real orders** (and, later, transfers). The code
  never enables them by default.

## Capital and positions

- **Capital: 200 USDC per exchange**: 100 USDC and about 100 USDC of SOL (about 1.64 SOL
  at 61 USDC) on Bullish, the same on Gate EU. The engine never uses more than this
  allocation, whatever the real balance of the account.
- **Position size: 50 USDC**, i.e. about 0.82 SOL at 61 USDC. Both legs carry the same
  quantity of SOL, rounded down to 0.001 SOL, the quantity step of Gate EU (Bullish:
  0.0000001 SOL). Minimums: 0.1 SOL on Bullish; 0.001 SOL and 1 USDC on Gate EU.
- **Several positions per opportunity**, one after the other, as long as the order book
  and the capital allow: before each new position, the opportunity is evaluated again on
  the updated books. Opportunities last 0.8 s at the median, so this will be rare.
- **Execution threshold: 15 bps net at the position size, trading fees included**, i.e.
  about 25.5 bps gross with the account fees read on 2026-12-07 (Gate EU taker 0.10 %,
  Bullish taker 0.005 %). The monitor keeps alerting from 10 bps (D33).

## Inventory without transfers

- A position in one direction spends USDC on the exchange that buys and SOL on the one
  that sells, and gives back the reverse. Each direction therefore holds at most two
  positions in a row (100 USDC and about 100 USDC of SOL per side), then waits for a
  position in the other direction.
- On the 30 opportunities of the run at 15 bps or more, one 50 USDC position each, this
  allocation would have executed 27 (the longest run in one direction was 5). With
  100 USDC per exchange, 22; with 300, 28; with 400, 29.
- **A blocked direction waits.** After 24 hours blocked, a Telegram alert is sent; any
  manual rebalancing is decided and done by the owner, outside the engine.
- The total SOL held is constant through the trades (both legs carry the same quantity),
  so its revaluation is tracked separately from the arbitrage result.

## Execution model

- **Market orders on both legs, sent at the same time.** At 50 USDC the top of the book
  covers the position.
  - Bullish: a `MKT` order by quantity of SOL, buy or sell.
  - Gate EU: a sell `market` order is given in SOL; a buy `market` order is given in USDC
    ("side: buy refers to quote currency"). Its amount is the USDC equivalent of the
    position's quantity, computed on the Gate EU asks seen at the decision.
  - The SOL actually received on a Gate EU buy can differ slightly from the quantity sold
    on Bullish (price move, fee deduction). The gap is recorded, the balances are
    reconciled, and the next positions follow the real balances.
- **Fill-or-kill:** each leg fills entirely at once, or not at all (D39).
- **A leg left alone** (one leg filled, the other not): the missing leg is completed at
  once at market. If that fails, the filled leg is undone. Then the link pauses for
  30 minutes and an alert is sent. Two such events in 24 hours trigger the kill switch.
- **Balances are reconciled** with the exchanges after each position and every minute
  (D39): a read before each position would delay both orders.

## Guardrails

| Guardrail | Rule |
|---|---|
| Allocation | At most 200 USDC per exchange, whatever the real balance |
| Position | 50 USDC, same SOL quantity on both legs (step 0.001 SOL) |
| Execution threshold | Net ≥ 15 bps at the position size, trading fees included |
| Freshness | Valid books only (D11, D18), and for execution each book's last update received at most 500 ms after its exchange timestamp (D39) |
| Price coherence | The prices of both legs stay within 100 bps of the median mid price of OKX and Bybit EU, monitored in Strasbourg (D39) |
| Daily loss | 5 USDC of realised loss per day, excluding the revaluation of SOL |
| Blocked direction | Wait for the other direction; Telegram alert after 24 hours; rebalancing by the owner only |
| Leg left alone | Complete at market, otherwise undo; pause and alert; kill switch after two in 24 hours |
| Kill switch | `/stop` on Telegram, accepted from the owner's chat only; automatic on a balance gap above 0.5 USDC, an unresolved leg or a burst of API errors (5 in 10 minutes); kept across a restart; restart by the owner only (`/resume`) |
| Withdrawals | None from the engine before milestone 2.6 |
| Activation | Real orders are switched on by the owner only |

## Success criteria

- At least **50 complete real positions** (both legs filled).
- **No leg left open** and **no unexplained balance gap**.
- Published measurements:
  - the fill rate of both legs;
  - the gap between the detected and the realised spread;
  - the latency from order to fill, per exchange;
  - the real trading fees;
  - the profit and loss in two parts: the arbitrage (fees included) and the revaluation
    of the SOL held (about 200 USDC).

## Milestones

| Milestone | Dates | Content | Who |
|---|---|---|---|
| **2.0 Framing** | 12-07 → 12-08 | This roadmap, D37, the specification updated | Claude, owner's approval |
| **2.1 Accounts** | 12-07 → 12-12 | Keys done on 2026-12-07: Gate EU APIv4 key and Bullish HMAC key (trading), restricted to Strasbourg's IP, stored on the server (D36); read access checked. Capital deposited on 2026-12-07: about 100 USDC and 1.7652 SOL on each exchange. Done. | owner |
| **2.2 Foundations** | 12-08 → 12-12 | Repository guardrails rewritten (order code allowed, but only behind the `live` mode). Phase 2 configuration and its validation. Private read access: balances, account fees, market rules. Market order details checked in the official documentation (Bullish `MKT`, Gate EU market buy in USDC, fee deduction, Gate EU's `slippage` field). Database ledger of orders, fills, positions and balances. Unit tests. Done on 2026-12-07 (D38): account check passed from Strasbourg. | Claude |
| **2.3 Real positions** | 12-12 → 12-15 | Position loop (50 USDC, both directions, while book and capital allow). Both legs at once, handling of a leg left alone, balance reconciliation, risk manager, kill switch, Telegram commands and daily report. Code done and values validated on 2026-12-07 (D39), deployed in `alert_only`. **The owner switches real orders on around 12-15.** | Claude, then owner |
| **2.4 Test run** | 12-15 → 01-11 | Four weeks of real trading without intervention: daily Telegram report, weekly review of the measurements. | automatic, weekly review |
| **2.5 Review** | around 01-12 | Phase 2 trading report; decision on transfers. | Claude, owner's decision |
| **2.6 Automated transfers** | after the review | See [Transfers, second stage](#transfers-second-stage). | Claude, then owner |

## Transfers, second stage

Not active before 2.6. What D27 set for transfers stays the frame (trigger on a blocked
direction, tracking until credit, whitelisted addresses only, fee budget, maximum number
of cycles per day, alert and pause on a late transfer); the values are set again for
`SOL/USDC` before 2.6. Prerequisites:

- a Bullish **ECDSA** key: an HMAC key "can only be used for Trading", and withdrawals
  (`POST /trading-api/v1/wallets/withdrawal`) are signed with an ECDSA key; withdrawal
  addresses must first be whitelisted on the Bullish website
  ([authentication](https://docs.exchange.bullish.com/rest/authentication),
  [create withdrawal](https://docs.exchange.bullish.com/rest/api/create-custody-withdrawal));
- the withdrawal right on the Gate EU key, with its address whitelist;
- the SOL and USDC networks offered by both exchanges, their fees and delays, and one
  test transfer each way run by the owner, watching for compliance holds (see
  [History](#history)).

## Figures behind the choices

**Reference run** (Strasbourg, 2026-12-05 14:16 → 12-07 12:39 UTC, 46 hours; reference
size 500 USDC; details in D35): `SOL/USDC` between Bullish and Gate EU.

| Net at the peak | Opportunities | One way / other way | Distinct hours | Executable at 200 USDC per exchange, no transfer |
|---|---|---|---|---|
| ≥ 10 bps | 37 | 19 / 18 | 20 | 31 |
| ≥ 15 bps | 30 | 14 / 16 | 18 | 27 |
| ≥ 20 bps | 21 | 12 / 9 | 14 | 19 |

- Values at the peak are an upper bound: at the first 1 Hz sample inside each
  opportunity (0 to 1 s after it opened), 16 of the 24 sampled opportunities that
  peaked at 15 bps or more were still at 15 bps or more.
- Median duration 0.8 s: execution must be automatic and both legs sent at once.

**Account and market rules read with the keys on 2026-12-07** (from Strasbourg):

- Gate EU personal fee (`GET /wallet/fee`): taker 0.10 %, maker 0.10 %. The 0.2 % of the
  public pair list is a deprecated field, not the account's rate.
- Bullish `SOLUSDC`: fee group 5, taker 0.005 %, maker 0.
- Gate EU `SOL_USDC`: minimum 0.001 SOL and 1 USDC, quantity step 0.001 SOL, price step
  0.01 USDC, market orders limited to 5 % slippage (`slippage` field).
- Bullish `SOLUSDC`: minimum 0.1 SOL, quantity precision 7 decimals, price step
  0.001 USDC, order types `LMT`, `MKT`, `STOP_LIMIT`, `POST_ONLY`.
- Both accounts were empty on 2026-12-07 before the owner's deposits.

## To measure or settle during the phase

- Market order details: read in the documentation at 2.2 (D38); the currency each fee
  is charged in is checked on the first real positions (2.3).
- The execution freshness threshold and the price-coherence band: set at 500 ms and
  100 bps (D39), from the latencies measured in Strasbourg (lag p50 / p99 over the
  reference run: Bullish 183 / 349 ms, Gate EU 112 / 352 ms); reviewed on the first
  real positions.
- The fill rate, the realised spread and the order-to-fill latency (2.4).
- The transfer prerequisites and values (before 2.6).

## History

- **2026-12-02, first version (D27):** link `TAO/USDT` between MEXC and KuCoin, with
  automated transfers from the start; the full text is in the git history.
- **2026-12-02, transfer test of that link:** withdrawal rights and address whitelists
  worked on both exchanges; three of four test withdrawals were credited in 1.5 to
  8.3 minutes; the fourth (USDT MEXC → KuCoin, BEP20) stayed held by KuCoin under a
  compliance review. Phase 2 was suspended on 2026-12-04. Lesson for 2.6: a compliance
  hold on a deposit can stop an automated cycle, so the first transfers run while the
  owner watches.
- **2026-12-07:** new link `SOL/USDC` Bullish–Gate EU (D35); MEXC and KuCoin left,
  execution from Strasbourg (D36); trades first, 15 bps net, market orders, transfers in
  a second stage (D37).
