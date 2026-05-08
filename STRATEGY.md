# AGA Strategy Reference

This file is the durable operating reference for the Codex_PolyWeatherAGA weather ladder bot. It documents the current strategy, the variables that control it, the data paths future instances should use, and the major changes made as the strategy evolved.

## Safety Boundary

- The bot is paper-only.
- It does not submit live Polymarket orders.
- It does not hold or load private keys.
- Any live execution change must be a separate gated change with geoblock checks, explicit user approval, credentials isolation, a kill switch, and compliance review.
- Paper orders are simulated fills against observed CLOB prices and should be treated as research data, not executed positions.

## Project Paths

| Purpose | Path |
|---|---|
| Bot root | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\Codex_PolyWeatherAGA` |
| Active config | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\Codex_PolyWeatherAGA\config\events.toml` |
| Active SQLite DB | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\Codex_PolyWeatherAGA\data\codex_polyweather_aga_allcities_v6.sqlite` |
| Metrics JSONL | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\Codex_PolyWeatherAGA\logs\allcities_v6_metrics.jsonl` |
| Dashboard | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\Codex_PolyWeatherAGA\dashboard.py` |
| Shared weather JSON | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\shared_weather\latest_forecasts.json` |
| Shared weather JSONL | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\shared_weather\forecast_updates.jsonl` |
| Shared weather SQLite | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\shared_weather\weather_forecasts.sqlite` |

## Current Operating Mode

The current strategy mode is:

```text
mode = whale_full_distribution
sizing_mode = target_payout_ladder
market_data_mode = websocket
forecast_source = Xweather primary, Open-Meteo fallback, METAR fallback only where allowed
execution_mode = paper
```

The strategy is no longer a tail-only 1c bucket sniping bot. It is a full-distribution weather nowcast ladder that tries to build a payout-shaped basket around the most likely settlement range, then adds smaller cheap-tail or stale-price overlays when justified.

## Active Event Universe

The current config tracks 44 active city/day markets across the focused city set below. Chicago and Hong Kong are intentionally ignored for now.

| City | Settlement station | Notes |
|---|---:|---|
| London | EGLC | Focus city, high and low markets |
| Singapore | WSSS | Focus city |
| New York City | KLGA | Focus city, high and low markets |
| Shanghai | ZSPD | Focus city, high and low markets |
| Seattle | KSEA | Focus city |
| Milan | LIMC | Focus city |
| Taipei | RCSS | Focus city |
| Wellington | NZWN | Focus city |
| Amsterdam | EHAM | Focus city |
| Chongqing | ZUCK | Focus city |
| Atlanta | KATL | Focus city |
| Miami | KMIA | Focus city, high and low markets |
| Beijing | ZBAA | Focus city |
| Tokyo | RJTT | Focus city, high and low markets |
| Los Angeles | KLAX | Focus city |
| Cape Town | FACT | Focus city |
| Madrid | LEMD | Focus city |

Each event entry must be reviewed and contain:

- Polymarket slug and condition id.
- Settlement station ICAO.
- Settlement latitude and longitude.
- Timezone.
- Unit, either `fahrenheit` or `celsius`.
- Target metric, either `temperature_max` or `temperature_min`.
- Settlement date.
- Bucket size.
- Bankroll.
- Yes token ids with lower and upper bucket bounds.

Only reviewed config entries can produce paper orders.

## Data Sources

### Forecasts

Xweather is the primary forecast provider. The bot uses Xweather forecast periods at the event latitude and longitude. API credentials are loaded from environment variables:

```text
XWEATHER_CLIENT_ID
XWEATHER_CLIENT_SECRET
```

Do not paste secrets into code, config, docs, or prompts.

The active forecast refresh interval is:

```text
forecast_refresh_seconds = 3900
```

That is 65 minutes. This is intentional because the current Xweather plan allows 1000 calls per day. With 44 active city/day events, a 65 minute cache keeps daily Xweather calls under the limit while still refreshing forecasts often enough for this research version.

Open-Meteo remains a fallback path. If real forecasts are unavailable, METAR-only fallback is blocked for non-active same-day markets because it is not a real forecast. METAR fallback is only useful for active nowcast contexts.

### Observations

METAR observations come from NOAA AviationWeather.

```text
metar_refresh_seconds = 60
```

The bot records recent METAR observations and computes the current observed high or low for same-day markets. This is fundamental near settlement because some buckets become impossible once the current high or low has already crossed them.

### Market Data

Polymarket order book updates use the public CLOB market websocket:

```text
clob_websocket_url = wss://ws-subscriptions-clob.polymarket.com/ws/market
clob_websocket_warmup_seconds = 10
clob_websocket_ping_seconds = 10
clob_websocket_reconnect_seconds = 5
market_update_debounce_seconds = 2
```

The websocket subscription should include all configured Yes token ids so the bot sees order book changes as they arrive. REST is a fallback mode, not the desired live paper-trading mode.

### Poll Loop

The daemon loop is still event-cycle based:

```text
poll_interval_seconds = 300
```

This does not mean order books are only seen every 5 minutes. The websocket client receives order book updates continuously. The 5 minute loop is when the strategy recomputes forecasts, nowcast state, bucket scores, paper orders, and metrics.

## Storage And Logs

SQLite tables used by the strategy:

| Table | Purpose |
|---|---|
| `forecast_snapshots` | Forecast mean, spread, source, and timing per event |
| `metar_observations` | Reported station observations used for current high/low |
| `calibration_state` | Rolling EMOS calibration and residual state |
| `market_snapshots` | Best bid/ask and market prices captured from CLOB data |
| `bucket_scores` | Per-bucket probability, edge, label, role, and rejection reason |
| `paper_orders` | Simulated buys and rare paper sells/prunes |
| `metric_events` | Per-event run summaries and diagnostic payloads |

The JSONL metrics log mirrors the most important runtime payloads for fast inspection and external agents.

The shared weather feed writes the same forecast update to JSON, JSONL, and SQLite so sibling agents in `Gemini_AGA` and `Claude_AGA` can consume the forecast data without making duplicate Xweather calls.

## Forecast Model

The core weather model converts deterministic or multi-period forecast data into a Gaussian settlement distribution.

The EMOS form is:

```text
mu = a + b * ensemble_mean + station_bias_offset + settlement_bias_offset + public_forecast_offset
sigma = sqrt(c + d * ensemble_variance)
```

Where:

- `ensemble_mean` is the forecast consensus for the event's target day and metric.
- `ensemble_variance` is the spread of forecast values.
- `a`, `b`, `c`, and `d` come from conservative priors plus rolling forecast-vs-METAR residuals.
- `station_bias_offset` is a manually configured station-specific correction.
- `settlement_bias_offset` corrects known Polymarket settlement quirks.
- `public_forecast_offset` represents known disagreement between our feed and public forecast consensus.
- `alternate_model_offsets` can encode additional model disagreement inputs.

Bucket probability is the Gaussian mass inside the bucket:

```text
P(bucket) = CDF(upper) - CDF(lower)
```

Open-ended buckets use one infinite side.

The bot also tracks CRPS, the continuous ranked probability score, when a realized observation is available.

## Nowcast Adjustment

For same-day markets, the model blends forecast probability with observation-conditioned probability.

Current high/low logic:

- For `temperature_max`, any bucket below the observed current high can become impossible.
- For `temperature_min`, any bucket above the observed current low can become impossible.
- The bucket containing the current observed high/low is treated as a required nowcast candidate when probability and confidence are high enough.
- Nearby buckets just beyond the current observation may become nowcast repricing candidates.

Important nowcast variables:

| Variable | Current value | Meaning |
|---|---:|---|
| `nowcast_blend_weight` | 0.75 | Weight given to observation-conditioned probability when nowcast is active |
| `nowcast_min_edge` | 0.0025 | Minimum edge for normal nowcast repricing candidates |
| `nowcast_current_bucket_enabled` | true | Allows the current observed bucket to be selected as a core bucket |
| `nowcast_current_bucket_min_probability` | 0.45 | Required model probability for the current observed bucket |
| `nowcast_current_bucket_min_confidence` | 0.35 | Required confidence for the current observed bucket |
| `nowcast_current_bucket_max_ask` | 0.99 | Max ask allowed for current observed bucket |
| `nowcast_current_bucket_time_decay_hours` | 18.0 | As local day runs out, probability of no further break increases |

The most important fix from the Los Angeles miss was adding this current-observed-bucket path. Previously, the model could reject an expensive but likely current bucket because standalone edge looked negative. That was too strict compared with the whale-style basket behavior.

## Bucket Scoring

Every configured bucket is scored on every cycle. The bot computes:

```text
raw_probability
model_probability
nowcast_probability
ask_price
bid_price
edge = model_probability - ask_price
expected_value = edge
implied_odds_edge = model_probability / ask_price - 1
confidence_score
confidence_adjusted_edge = edge * confidence_score
z_score
role
diagnostic_labels
rejected_reason
```

Confidence is a compact score based on:

- Calibration sample count.
- Forecast spread relative to bucket size.
- Whether nowcast is active.
- Penalty for large forecast-vs-consensus bias gap.

## Bucket Roles And Labels

The strategy assigns human-readable roles so every trade can be audited.

| Role or label | Meaning |
|---|---|
| `core interval ladder` | Member of the model-defined likely interval |
| `required nowcast core` | Bucket containing the current observed high/low and still live |
| `no-hole ladder filler` | Bucket added to keep adjacent ladder continuity |
| `core bucket` | High-probability bucket in the main payout range |
| `central bucket buy` | Highest model-probability bucket |
| `adjacent hedge` | Neighboring bucket around the central bucket |
| `cheap tail overlay` | Low-price outlier convexity bucket |
| `stale bucket candidate` | Cheap bucket with unusually strong edge |
| `nowcast repricing candidate` | Bucket likely to reprice after current observations |
| `forecast-disagreement candidate` | Bucket selected while EMOS and raw forecast disagree materially |
| `full-basket arb candidate` | Entire Yes basket appears under $1, used as a diagnostic only |
| `impossible bucket` | Nowcast says bucket cannot settle |
| `pruned tail` | Paper sell/trim of tail exposure after probability collapse |

Role priority for selection is:

```text
required nowcast core
core interval ladder
central bucket buy
adjacent hedge
nowcast repricing candidate
cheap tail overlay
stale bucket candidate
core bucket
```

## Core Interval Ladder

The core interval ladder is the main whale-style addition.

Mechanics:

1. Compute nowcast-adjusted probabilities for every bucket.
2. Find the central bucket with the highest model probability.
3. Include the current observed bucket if nowcast says it should be required.
4. Expand left and right into adjacent buckets until the interval captures enough probability or reaches the max bucket count.
5. If `no_hole_ladder_enabled` is true, fill all gaps between the lowest and highest selected indexes.
6. Reject the interval only if its total edge is too poor or individual buckets are beyond configured tolerance.

Core interval variables:

| Variable | Current value | Meaning |
|---|---:|---|
| `core_interval_enabled` | true | Enables interval ladder construction |
| `core_interval_min_probability` | 0.60 | Target probability mass for the interval |
| `core_interval_max_bucket_count` | 5 | Max buckets before no-hole filling |
| `core_interval_max_ask` | 0.98 | Max ask for interval buckets |
| `core_interval_min_total_edge` | -0.30 | Basket-level tolerance for pseudo-arb interval |
| `core_interval_max_individual_negative_edge` | 0.75 | Per-bucket negative edge tolerance |
| `core_interval_min_bucket_probability` | 0.03 | Minimum probability for a core interval bucket |
| `no_hole_ladder_enabled` | true | Prevents missing an in-between likely bucket |

The strategy intentionally permits some negative standalone edge inside the core interval. This matches the observed whale behavior: he appears to shape the payout vector over a plausible interval rather than only buying individually positive-edge tickets.

## Selection Rules

General rules:

- Missing ask means reject.
- Invalid ask <= 0 or >= 1 means reject.
- Ordinary buys still require positive edge and confidence-adjusted edge.
- Core interval and required nowcast buckets have special basket-aware rules.
- Cheap tails still need tail-specific edge and price constraints.
- Full-basket arbitrage is logged, but not the core strategy.

Key filter variables:

| Variable | Current value | Meaning |
|---|---:|---|
| `min_edge` | 0.0025 | Minimum normal model probability minus ask |
| `min_confidence_adjusted_edge` | 0.001 | Minimum edge after confidence adjustment |
| `central_min_edge` | 0.004 | Normal central bucket edge requirement |
| `central_min_confidence` | 0.55 | Normal central/core confidence requirement |
| `central_max_price` | 0.95 | Max ask for ordinary central buys |
| `adjacent_width` | 1 | Neighbor distance for adjacent hedges |
| `adjacent_min_edge` | 0.0025 | Adjacent hedge edge requirement |
| `adjacent_max_price` | 0.55 | Adjacent hedge max ask outside core interval |
| `cheap_tail_max_price` | 0.015 | Cheap tail overlay max ask |
| `tail_min_abs_z` | 1.5 | Tail threshold by z-score |
| `tail_min_edge` | 0.0025 | Tail overlay edge requirement |
| `stale_edge_threshold` | 0.02 | Strong edge threshold for stale candidates |
| `forecast_disagreement_threshold` | 1.0 | Difference threshold for disagreement label |
| `full_basket_edge_threshold` | 0.001 | Diagnostic full-basket arb threshold |

## Sizing Model

The active sizing mode is target-payout laddering.

The target-payout idea:

```text
target_shares = target_payout_usdc * max(target_payout_confidence_floor, confidence_score)
```

Current values:

```text
target_payout_usdc = 125
target_payout_confidence_floor = 0.35
tail_target_payout_pct = 1.0
```

For a core interval, the bot tries to buy roughly equal share counts across all selected core buckets. This is designed to produce a smoother payoff if any bucket in the plausible range wins.

Example concept:

```text
Bucket A ask = 0.80, buy about 100 shares, cost about $80
Bucket B ask = 0.15, buy about 100 shares, cost about $15
Bucket C ask = 0.01, buy about 100 shares, cost about $1
```

That is not equal-dollar sizing. It is equal-payout sizing.

Kelly sizing remains as a fallback/hybrid mechanism:

```text
kelly_edge = max(0, (model_probability - ask) / (1 - ask))
kelly_notional = bankroll * kelly_fraction * kelly_edge * confidence * variance_penalty
```

Current Kelly fractions:

| Role | Fraction |
|---|---:|
| Central/core | 0.08 |
| Adjacent hedge | 0.12 |
| Cheap tail | 0.25 |
| Opportunistic/stale/nowcast | 0.16 |

## Exposure Caps

The user raised the old $20 daily/event cap to $1000.

Current caps:

| Variable | Current value | Meaning |
|---|---:|---|
| `bankroll_usdc` | 1000 | Per-event config bankroll baseline |
| `max_event_exposure_pct` | 1.0 | Up to 100 percent of bankroll per event |
| `max_city_day_exposure_pct` | 1.0 | Up to 100 percent per city/day |
| `max_cost_per_basket_usdc` | 1000 | Hard basket cap |
| `max_bucket_exposure_pct` | 0.10 | Max $100 per bucket on a $1000 bankroll |
| `min_trade_notional_usdc` | 0.01 | Ignore tiny paper orders below 1c |

Role budget splits:

| Budget | Current value |
|---|---:|
| `central_budget_pct` | 0.50 |
| `adjacent_budget_pct` | 0.30 |
| `tail_budget_pct` | 0.20 |
| `opportunistic_budget_pct` | 0.25 |

When a core interval exists:

```text
stale_budget_scale_when_core_interval = 0.40
tail_budget_scale_when_core_interval = 0.35
```

This prevents stale and tail overlays from crowding out the main interval basket.

Local time trading window:

```text
trade_window_start_hour = 9
trade_window_end_hour = 18
off_window_new_position_scale = 0.25
```

New buys outside the city-local 9:00 to 18:00 window are scaled down to 25 percent. This follows the whale clue that weather positions are often built during local late-morning and afternoon when daily highs/lows become more knowable.

## Tail Pruning

The whale is overwhelmingly buy-dominant, but rare sells appear to be small tail pruning. The bot only paper-sells tails under strict conditions.

Current tail prune variables:

| Variable | Current value | Meaning |
|---|---:|---|
| `tail_prune_probability` | 0.001 | Probability collapse threshold |
| `tail_prune_fraction` | 0.25 | Trim 25 percent of eligible tail position |
| `tail_prune_min_profit` | 0.0005 | Minimum bid improvement over average entry |

The current pruning rule requires:

```text
is_tail
and model_probability <= tail_prune_probability
and (bucket is impossible or bid >= avg_entry + tail_prune_min_profit)
```

This avoids pruning tails simply because they can be sold for a tiny profit. The probability must collapse first.

## Payoff Vector, PnL, And ROI

The bot reports positions as a basket.

For each bucket:

```text
net_cash_cost = sum(net costs across owned buckets)
pnl_if_bucket_wins = net_shares_in_bucket - net_cash_cost
roi_if_bucket_wins = pnl_if_bucket_wins / net_cash_cost
```

If the final settlement lands outside all owned buckets:

```text
pnl = -net_cash_cost
roi = -100 percent
```

This is why target-payout laddering is useful: it makes the PnL curve over the most plausible interval smoother, even if the bot is not buying the entire basket.

## Shared Weather For Other Agents

Other strategy agents should not call Xweather directly unless explicitly assigned. They should read the shared feed:

```text
C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\shared_weather\latest_forecasts.json
C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\shared_weather\forecast_updates.jsonl
C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\shared_weather\weather_forecasts.sqlite
```

Important rule for sibling agents:

- Treat the forecast feed as updating about every 65 minutes.
- Treat METAR and CLOB data as separate, faster-moving inputs.
- Do not assume a missing fresh forecast means the strategy is offline.
- Never duplicate Xweather calls unless the user explicitly asks.

## Dashboard Expectations

The dashboard should display:

- Today positions.
- Prior-day resolved or near-resolved baskets.
- Per city/event net cash cost.
- Per bucket shares, average buy price, total cost, if-wins PnL, and ROI.
- Morning forecast used by the strategy.
- Current forecast source.
- Current observed high/low.
- Bucket roles and diagnostic labels.

The dashboard should read from the active SQLite DB and metrics log, not scrape terminal output.

## Strategy Evolution

### v0: Tail-only EMOS bot

Original design:

- Build Gaussian PDF from forecast data.
- Identify extreme OTM buckets.
- Buy only very cheap asks, usually <= 0.015.
- Size with fractional Kelly.
- Limit total exposure to roughly 2 percent of bankroll.

Problem:

- Too lumpy.
- Missed the whale's actual notional concentration in higher-probability buckets.
- Could ignore buckets that were expensive but likely to win.

### v1: Paper daemon and public data

Added:

- Async daemon.
- SQLite storage.
- JSONL metrics.
- Forecast snapshots.
- METAR observations.
- Public Polymarket market/order book polling.
- Paper-only order recording.

Principle:

- Research and paper-trading first.
- No live execution.

### v2: Real CLOB websocket, Xweather, METAR, shared feed

Added:

- Polymarket CLOB websocket.
- Xweather primary forecasts.
- AviationWeather METAR observation feed.
- Shared weather files for sibling strategy agents.
- API-cap-aware forecast caching.

Reason:

- The user rejected stale/rest-only market behavior.
- The system needed real order book changes, real forecasts, and real observations.

### v3: Whale full-distribution strategy

Added:

- Full bucket scoring.
- Central bucket buys.
- Adjacent hedges.
- Cheap tail overlays.
- Stale-price candidates.
- Nowcast repricing candidates.
- Forecast-disagreement labels.
- Target-payout ladder sizing.
- Payoff vector reporting.

Reason:

- Whale-tracking showed most notional was not in sub-2c tails.
- The whale often bought similar share counts across adjacent plausible buckets.
- Complete basket arbitrage did not explain the behavior.

### v4: Focus-city and API-cap pruning

Added:

- Focus list of high-priority cities.
- Pruned unrelated cities and old pre-Xweather data.
- 65 minute forecast refresh to stay under 1000 Xweather calls/day.

Reason:

- Current Xweather subscription has a 1000 calls/day limit.
- The strategy should conserve paid forecast calls.

### v5: $1000 basket cap

Changed:

- Raised event/day cap from the earlier small research cap to $1000.
- Set per-bucket cap to 10 percent of bankroll, or about $100.

Reason:

- User wanted the system to simulate larger whale-style baskets.

### v6: Required nowcast core and no-hole interval ladder

Added:

- Required current-observed bucket path.
- No-hole ladder filler buckets.
- More tolerant core interval rules.
- Gentler tail pruning.
- Core interval budget protections.

Reason:

- Los Angeles May 6 analysis showed the bot saw the likely winning bucket but rejected it because it looked too expensive on standalone edge.
- Whale behavior suggests buying the plausible winning interval is more important than requiring every bucket to have clean standalone positive edge.

## How This Differs From Tail-Only AGA

Old AGA:

- Looks mostly for asks <= 0.015.
- Loves outliers.
- Sizes by edge and Kelly.
- Accepts lumpy returns.
- Avoids expensive likely buckets.

Current AGA:

- Scores every bucket.
- Builds a core interval around the predicted and observed settlement region.
- Allows expensive central/current buckets when the basket logic supports them.
- Buys adjacent hedges to smooth outcomes.
- Adds cheap tails as overlays, not as the whole strategy.
- Tracks payoff vector and ROI by bucket.
- Uses real CLOB websocket data and real weather feeds.

## How It Matches The Observed Whale Better

Observed whale clues:

- Mostly buy-only.
- Most capital is in 50c+ and 75c+ buckets, not just tails.
- Similar share counts across adjacent buckets.
- Rare sells look like tail pruning.
- Full-basket arbitrage rarely exists.
- Trades cluster during city-local windows where nowcasting matters.

Current AGA response:

- Buy-dominant paper construction.
- Target-payout laddering across plausible buckets.
- Central/core bucket participation.
- Adjacent no-hole hedges.
- Cheap-tail overlays for convexity.
- Rare paper tail pruning only after probability collapse.
- Full-basket arb only logged as a diagnostic.
- Local trading window scaling.
- Nowcast current bucket protection.

## Known Limitations

- Forecast quality is only as good as the configured settlement coordinates, station mapping, and Xweather period parsing.
- The strategy still uses a Gaussian settlement distribution. Weather anomalies can be skewed, bounded, or multi-modal.
- Official settlement resolution is not yet a fully independent, robust resolver across every market.
- The bot simulates fills at observed prices. Real fill probability, queue priority, and slippage are not modeled perfectly.
- The 65 minute forecast cadence is an API-cap compromise.
- CLOB data is real-time, but strategy recomputation still occurs on the daemon cycle.
- No live execution exists by design.

## Quick Future-Agent Checklist

Before changing strategy code:

1. Read this file.
2. Read `config/events.toml`.
3. Inspect the latest rows in `metric_events`, `bucket_scores`, and `paper_orders`.
4. Use GitNexus impact analysis before editing functions/classes.
5. Keep execution paper-only unless the user explicitly asks for live execution.
6. Run tests after changes:

```text
python -m pytest
python -m ruff check .
python -m mypy codex_polyweather_aga
```

7. Re-run GitNexus analysis after code changes:

```text
npx gitnexus analyze --force
```

