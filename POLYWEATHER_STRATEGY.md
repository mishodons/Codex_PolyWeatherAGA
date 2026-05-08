# Codex PolyWeather AGA Strategy

This document explains the strategy, data flow, and runtime mechanics of
`Codex_PolyWeatherAGA` in engineer-friendly terms. The system is a paper-only
parallel weather-market engine. It keeps the original AGA market plumbing and
allocator, then adds a PolyWeather-inspired forecast overlay so we can compare
the current Codex strategy against a richer meteorological model without touching
the running `Codex_AGA`, `Claude_AGA`, or `Gemini_AGA` systems.

## Safety Boundary

`Codex_PolyWeatherAGA` is research and paper trading only.

It does not:

- submit live Polymarket orders;
- load private keys;
- call authenticated trading endpoints;
- write into `Codex_AGA`;
- import live code from `Codex_AGA` at runtime.

It does:

- read public weather and public market data;
- compute model probabilities for each market bucket;
- record simulated paper orders in its own SQLite database;
- record baseline-vs-hybrid benchmark rows so we can measure whether the hybrid
  improves the existing strategy.

## Project Layout

| Purpose | Path |
|---|---|
| Project root | `C:\Users\Misho\Desktop\Claude Projects\Antigravity Projects\AGA\Codex_PolyWeatherAGA` |
| Python package | `codex_polyweather_aga` |
| Active config | `config/events.toml` |
| Runtime SQLite | `data/codex_polyweather_aga_allcities_v6.sqlite` |
| Metrics JSONL | `logs/allcities_v6_metrics.jsonl` |
| Hybrid strategy doc | `POLYWEATHER_STRATEGY.md` |
| Benchmark CLI | `python -m codex_polyweather_aga.cli benchmark-once --config config/events.toml` |
| Daemon CLI | `python -m codex_polyweather_aga.cli daemon --config config/events.toml` |

The copied package name is `codex_polyweather_aga`. This is intentional. It keeps
the runtime import graph isolated from `codex_aga`.

## High-Level Strategy

The system answers one question for each configured Polymarket weather ladder:

```text
What probability should each temperature bucket have, and which paper orders are
worth taking after forecast uncertainty, current observations, order-book prices,
and exposure limits are considered?
```

It does this twice from the same snapshot:

1. `codex_aga_snapshot`: the copied baseline forecast/scoring path.
2. `polyweather_aga`: the hybrid forecast path with XWeather daily and TAF/METAR
   feature adjustments.

The hybrid output is the active paper strategy in this project when
`hybrid_enabled = true`. The baseline is still computed and stored on every cycle
so the two engines can be compared fairly.

## Runtime Loop

The daemon uses this loop:

1. Load reviewed events from `config/events.toml`.
2. Build weather clients and public Polymarket market clients.
3. For each event that has not passed:
   - fetch METAR observations;
   - fetch the forecast snapshot;
   - fetch XWeather daily data if enabled and available;
   - fetch AviationWeather TAF if enabled and available;
   - build the baseline Gaussian forecast;
   - build the PolyWeather hybrid Gaussian forecast;
   - fetch order books for the event's Yes tokens;
   - score every bucket under baseline and hybrid;
   - build baseline and hybrid paper-order ladders;
   - write the active paper orders;
   - write side-by-side benchmark rows;
   - write metrics and shared forecast outputs.
4. Sleep or wait for market websocket activity.
5. Repeat.

The loop is intentionally event-cycle based. The websocket can update market
data continuously, but forecasts, probabilities, and paper orders are recomputed
on poll cycles.

## Data Sources

### Open-Meteo Ensemble Anchor

Open-Meteo is used as the fallback ensemble forecast provider when XWeather
credentials are not available. It returns hourly temperature members. The engine
collects the rows for the event's settlement date and converts them into a target
metric:

- maximum temperature market: daily max;
- minimum temperature market: daily min;
- mean temperature market: daily mean.

The result becomes a pseudo-ensemble with a mean and variance.

### XWeather Hourly Forecast

When `XWEATHER_CLIENT_ID` and `XWEATHER_CLIENT_SECRET` are present, XWeather is the
primary forecast provider.

The hourly call uses the same endpoint family as the original copied strategy:

```text
https://data.api.xweather.com/forecasts/{latitude},{longitude}
filter=1hr
```

The hourly parser selects only rows matching the event's local settlement date.
It then computes the target value from hourly temperatures:

- high market: max hourly temperature;
- low market: min hourly temperature;
- mean market: mean hourly temperature.

Because XWeather hourly is not a true ensemble, the code builds a conservative
three-point pseudo-ensemble:

```text
[target - spread, target, target + spread]
```

where `spread` is based on the event bucket size with a minimum floor.

### XWeather Daily Forecast

The PolyWeather addition fetches the daily mode separately:

```text
https://data.api.xweather.com/forecasts/{latitude},{longitude}
filter=day
```

The parser records daily fields when present:

- `maxTempF` / `maxTempC`;
- `minTempF` / `minTempC`;
- `avgTempF` / `avgTempC`;
- humidity;
- precipitation probability;
- wind direction;
- wind speed;
- cloud cover.

The daily value is not allowed to replace the hourly forecast blindly. It is used
as a separate anchor. The hybrid engine measures:

```text
xweather_daily_delta = xweather_daily_target - baseline_mu
```

Then it moves the forecast mean only partway toward that daily anchor and caps the
adjustment. This protects the strategy from overreacting to a stale or coarse
daily feed.

### AviationWeather METAR

METAR is the current observed weather stream. It is used for nowcasting, not as a
standalone future forecast.

The engine records recent station observations and computes:

- current observed high for `temperature_max` markets;
- current observed low for `temperature_min` markets.

For same-day events, this is powerful:

- if today's observed high is already above a bucket, lower high buckets are
  impossible;
- if today's observed low is already below a bucket, higher low buckets are
  impossible;
- the bucket containing the current observation may become a required nowcast
  candidate.

### AviationWeather TAF

The TAF endpoint is:

```text
https://aviationweather.gov/api/data/taf
```

TAF reports are aviation forecasts, written as compact text. The hybrid parser
extracts change windows and disruption markers that often matter before broad
consumer forecasts fully update.

Supported markers:

- `FM`: from this time onward;
- `TEMPO`: temporary conditions during a validity window;
- `BECMG`: becoming conditions during a transition window;
- `PROB30`: 30 percent probability condition;
- `PROB40`: 40 percent probability condition;
- `PROB30 TEMPO` and `PROB40 TEMPO`: probabilistic temporary disruptions.

The parser resolves validity periods across month boundaries. For example, a TAF
issued on April 30 with a `0100/0206` validity period is understood as May 1 to
May 2, not April 1 to April 2.

The parser only scores TAF segments that overlap the event's predicted peak
window:

- high temperature: roughly local 11:00 to 18:00;
- low temperature: roughly local 00:00 to 08:00;
- mean temperature: full local day.

For overlapping segments, it emits:

- `suppression_level`: low, medium, or high;
- `disruption_level`: low, medium, or high;
- `wind_shift`: true when wind regimes change materially;
- `low_ceiling_ft`: lowest broken/overcast cloud base found;
- `ceiling_cover`: BKN or OVC when relevant;
- marker summaries with local overlap times.

The hybrid uses TAF mostly as a same-day peak-window suppressor. Thunderstorms,
rain, low ceilings, and disruptive probabilistic markers can reduce a high-temperature
mean or widen sigma. Low-temperature markets are mostly protected from TAF
suppression because precipitation/cloud impacts are not symmetric for daily lows.

## Baseline Forecast Model

The baseline engine fits a Gaussian settlement distribution from the copied AGA
forecast snapshot.

The EMOS-style form is:

```text
mu = a + b * ensemble_mean + residual_bias + configured_offsets
sigma = sqrt(c + d * ensemble_variance + residual_variance)
```

In plain language:

- `mu` is the expected settlement temperature;
- `sigma` is uncertainty;
- the raw forecast provides mean and spread;
- calibration terms nudge the model based on prior forecast error;
- configured station and settlement offsets correct known quirks.

Bucket probabilities are Gaussian interval masses:

```text
P(bucket) = CDF(bucket_upper) - CDF(bucket_lower)
```

Open-ended buckets use infinite lower or upper bounds.

When the realized observation is known, the model records CRPS:

```text
CRPS = distribution-level forecast error
```

Lower CRPS is better. It rewards the model for placing probability near the true
temperature and penalizes overconfidence.

## Hybrid Forecast Model

The hybrid starts with the copied baseline Gaussian, then applies bounded
PolyWeather-style feature adjustments.

Inputs:

- baseline Gaussian mean and sigma;
- raw ensemble mean and variance;
- XWeather daily target and daily-vs-hourly delta;
- METAR current high/low gap;
- local peak-window phase;
- TAF suppression level;
- TAF disruption level;
- TAF wind-shift flag.

The adjustment is deliberately conservative:

```text
adjusted_mu = baseline_mu + capped_mean_adjustment
adjusted_sigma = max(MIN_SIGMA, baseline_sigma * capped_sigma_multiplier)
```

Mean adjustment sources:

- move partway toward XWeather daily if daily disagrees with hourly;
- floor high-market means at current observed high;
- cap low-market means at current observed low;
- after the peak window, pull toward observed path if the old forecast is no
  longer physically plausible;
- reduce high-market mean when TAF peak-window suppression is medium or high.

Sigma adjustment sources:

- widen when XWeather daily strongly disagrees with hourly;
- widen when TAF says the peak window is disrupted;
- widen when winds shift materially;
- widen when probabilistic TAF markers introduce uncertainty.

Bounds:

- mean movement is capped by event unit and bucket size;
- sigma multiplier is capped between conservative lower and upper bounds;
- sigma can never fall below the global minimum sigma.

This design treats PolyWeather as a calibration overlay, not as a replacement for
the existing AGA strategy. The copied scorer and portfolio allocator still make
the final decision.

## Bucket Scoring

Every bucket is scored under both engines.

For each bucket the scorer computes:

- raw Gaussian probability;
- nowcast-adjusted probability;
- best ask and best bid;
- edge, defined as `model_probability - ask_price`;
- implied odds edge;
- confidence score;
- confidence-adjusted edge;
- z-score;
- diagnostic labels;
- rejection reason.

Diagnostic labels include:

- central bucket buy;
- core interval ladder;
- required nowcast core;
- no-hole ladder filler;
- adjacent hedge;
- cheap tail overlay;
- stale bucket candidate;
- nowcast repricing candidate;
- full-basket arb candidate;
- forecast-disagreement candidate;
- impossible bucket.

The important point: the strategy does not only chase cheap tails. It builds a
paper basket around likely settlement ranges, then adds overlays when edge and
risk controls allow.

## Paper Order Allocation

After scoring, the allocator builds target-payout paper orders.

It respects:

- event exposure cap;
- city/day exposure cap;
- per-bucket exposure cap;
- role budgets for central, adjacent, tail, and opportunistic orders;
- local trading window scale;
- block on METAR-only fallback for future markets.

The active project records hybrid paper orders when the hybrid is enabled. It
also records baseline paper orders in benchmark tables for comparison, but those
baseline rows are not inserted as active `paper_orders`.

## Benchmark Tables

The benchmark exists to answer:

```text
Did the hybrid improve forecast quality and paper trading behavior compared with
the copied Codex baseline?
```

Additional SQLite tables:

| Table | Purpose |
|---|---|
| `forecast_component_snapshots` | Baseline, hybrid, XWeather daily, and error component payloads |
| `taf_reports` | Raw TAF text and parsed peak-window signal |
| `benchmark_bucket_probabilities` | Baseline-vs-hybrid probabilities and edges by bucket |
| `benchmark_paper_orders` | Side-by-side paper order ladders by engine |
| `settled_outcome_metrics` | CRPS, Brier, bucket hit, PnL, and XWeather daily verdicts |

Metrics reported:

- CRPS;
- Brier score;
- bucket hit rate;
- selected order count;
- average selected edge;
- simulated PnL;
- max drawdown-ready PnL fields;
- hybrid-vs-baseline deltas;
- XWeather daily verdict: helpful, neutral, or harmful.

## Runtime Configuration

Important toggles in `config/events.toml`:

```toml
hybrid_enabled = true
xweather_daily_enabled = true
taf_enabled = true
benchmark_mode = "shadow_live_plus_replay"
baseline_engine = "codex_aga_snapshot"
hybrid_engine = "polyweather_aga"
```

The default shared forecast outputs are prefixed by the package config:

```text
../shared_weather/polyweather_aga_latest_forecasts.json
../shared_weather/polyweather_aga_forecast_updates.jsonl
../shared_weather/polyweather_aga_weather_forecasts.sqlite
```

This avoids colliding with the existing shared weather files used by the current
running system.

## How To Run

From the project root:

```powershell
python -m codex_polyweather_aga.cli daemon --config config/events.toml
```

One-shot benchmark:

```powershell
python -m codex_polyweather_aga.cli benchmark-once --config config/events.toml
```

Benchmark report:

```powershell
python -m codex_polyweather_aga.cli benchmark-report --db data/codex_polyweather_aga_allcities_v6.sqlite
```

General paper-order report:

```powershell
python -m codex_polyweather_aga.cli report --db data/codex_polyweather_aga_allcities_v6.sqlite
```

## Engineering Invariants

Keep these invariants intact:

- Do not import `codex_aga` from this project.
- Do not write into `Codex_AGA/data`.
- Do not share SQLite runtime files with `Codex_AGA`.
- Use Python stdlib `sqlite3`; do not require native `sqlite3` binaries.
- Use NPM-managed GitNexus commands such as `npx gitnexus analyze`; do not rely on
  native external MCP/server binaries.
- Keep live trading disabled unless a separate explicit live-execution project is
  approved.

## What To Inspect When Debugging

Start with:

```powershell
python -m codex_polyweather_aga.cli benchmark-report --db data/codex_polyweather_aga_allcities_v6.sqlite
python -m codex_polyweather_aga.cli report --db data/codex_polyweather_aga_allcities_v6.sqlite
```

Then inspect these tables:

- `metric_events` for per-cycle summaries;
- `forecast_component_snapshots` for baseline/hybrid/XWeather daily inputs;
- `taf_reports` for raw and parsed aviation signals;
- `benchmark_bucket_probabilities` for probability deltas;
- `benchmark_paper_orders` for order selectivity;
- `settled_outcome_metrics` for accuracy and paper PnL once outcomes exist.

## Mental Model

Think of the system as three layers:

1. Weather truth layer:
   forecasts, daily anchors, METAR observations, and TAF disruption signals.
2. Probability layer:
   baseline EMOS Gaussian plus bounded PolyWeather feature adjustments.
3. Market layer:
   bucket scoring, order-book edge, paper allocation, exposure caps, and benchmark
   reporting.

The strategy wins only if all three layers cooperate. A better weather forecast is
not enough by itself. It must also move the correct Polymarket buckets, avoid
overconfidence, and choose orders with enough price edge to survive misses.
