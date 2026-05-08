# Codex_PolyWeatherAGA

Codex_PolyWeatherAGA is a paper-only asynchronous Python daemon for researching asymmetric grid
arbitrage on Polymarket weather temperature markets. It ingests public weather and
market data, fits a conservative EMOS Gaussian distribution, identifies deep
out-of-the-money Yes buckets priced at or below 1.5 cents, and records paper orders
with hard 2% per-event exposure limits.

The first version intentionally has no live order submission, no private key handling,
and no authenticated Polymarket trading calls.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

`scipy` is declared as a dependency and will be used when installed. The Gaussian
helpers include a math fallback so the paper engine and tests remain usable in lean
local Python environments.

## Commands

```powershell
python -m codex_polyweather_aga discover --config config/events.example.toml
python -m codex_polyweather_aga poll-once --config config/events.example.toml
python -m codex_polyweather_aga daemon --config config/events.example.toml --interval-seconds 300
python -m codex_polyweather_aga report --db data/codex_polyweather_aga.sqlite
```

`config/events.example.toml` runs in offline fixture mode so smoke tests do not need
network access. Copy it to `config/events.toml`, set `offline_fixture = false`, and
replace the reviewed market/token fields before polling public APIs.

## Safety Model

- Paper-only execution.
- No WebSocket integration.
- No credential loading.
- No live order endpoint calls.
- Event-level paper exposure is capped at 2% of configured bankroll.
- Kelly sizing uses a fixed 0.25 fractional multiplier.

## Whale-Style Research Upgrade

The default paper strategy is now `whale_full_distribution`, which scores every
configured bucket instead of only asks below 1.5 cents. Each bucket gets:

- EMOS/nowcast probability.
- Ask/bid, edge, expected value, implied odds edge.
- Confidence and confidence-adjusted edge.
- Diagnostic labels such as central bucket buy, adjacent hedge, cheap tail overlay,
  stale bucket candidate, nowcast repricing candidate, full-basket arb candidate,
  and forecast-disagreement candidate.

Sizing is still paper-only. The allocator caps event/city-day exposure, per-bucket
exposure, and role budgets for central, adjacent, tail, and opportunistic trades.
Central expensive buckets require stronger confidence and use a smaller Kelly
fraction than cheap tails.
