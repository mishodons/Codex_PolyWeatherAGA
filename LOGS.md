# Codex PolyWeather AGA Logs

## 2026-05-07 - Arithmetic Guard Port From Codex_AGA

Reason:

- `Codex_AGA` received a strategy arithmetic update after `Codex_PolyWeatherAGA`
  was forked.
- Review showed PolyWeather was missing three risk guards.
- The live PolyWeather paper ledger had already produced old-logic baskets where
  every owned bucket had negative estimated if-wins PnL.

Actions:

- Stopped the running old-logic PolyWeather daemon before editing strategy code.
- Ported probability normalization from `Codex_AGA`:
  - after nowcast adjustment, bucket model probabilities are normalized if their
    positive finite sum exceeds 1.0;
  - this prevents nowcast blending from inflating total probability mass.
- Ported the core interval ask-sum guard:
  - added `core_interval_max_ask_sum = 0.98`;
  - core interval ladders are rejected if the combined eligible asks exceed this
    payout-safety threshold.
- Ported the all-negative owned-bucket payoff guard:
  - newly created BUY orders are rejected if the resulting owned-bucket payoff
    vector would leave every owned bucket negative if it wins;
  - existing paper SELL/prune behavior remains available.
- Added regression tests mirroring the `Codex_AGA` arithmetic checks:
  - nowcast probabilities do not sum above one;
  - core intervals reject excessive ask sums;
  - payoff guard rejects all-negative owned baskets.

Cleanup plan:

- Delete old-logic paper trade output from the PolyWeather SQLite runtime tables.
- Keep the project code, config, weather parsers, and benchmark engine intact.
- Restart the daemon with the new guarded arithmetic.

Cleanup completed:

- `paper_orders`: 464 rows deleted.
- `bucket_scores`: 4015 rows deleted.
- `metric_events`: 365 rows deleted.
- `benchmark_bucket_probabilities`: 4015 rows deleted.
- `benchmark_paper_orders`: 948 rows deleted.
- `settled_outcome_metrics`: 365 rows deleted.

Runtime boundary:

- All changes are inside `Codex_PolyWeatherAGA`.
- The system remains paper-only.
- No `Codex_AGA`, `Claude_AGA`, or `Gemini_AGA` runtime files are edited.

Verification:

- `python -m pytest` passed with 54 tests.
- Restarted the PolyWeather daemon after cleanup.
- New daemon PID: 8752.
- Health check: `http://127.0.0.1:8766/health` returned `status = ok`.
- First guarded cycle wrote new strategy rows:
  - `paper_orders`: 44 rows.
  - `bucket_scores`: 99 rows.
  - `metric_events`: 9 rows.
  - `benchmark_paper_orders`: 61 rows.
  - `benchmark_bucket_probabilities`: 99 rows.
- Post-restart all-negative owned-bucket scan returned 0 events.

## 2026-05-07 - New-Date Auto Start

Reason:

- The bot should begin shopping as soon as Polymarket posts a new weather date,
  without waiting for a manual config rebuild or the old local 9 AM full-size
  window.

Actions:

- Added daemon-side Gamma auto-discovery for active high/low temperature events.
- The daemon now refreshes discovered weather events every 60 seconds.
- When the discovered event set or token IDs change, the daemon rebuilds the
  Polymarket WebSocket client so the new market buckets are subscribed before
  the next polling cycle.
- New event configs produced by discovery keep PolyWeather runtime settings,
  including the isolated 8766 metrics port, hybrid engine toggles, XWeather
  daily mode, and TAF mode.
- Changed default and live config sizing so new positions are full-size
  eligible immediately:
  - `off_window_new_position_scale = 1.0`;
  - `trade_window_start_hour = 0`;
  - `trade_window_end_hour = 23`.

Runtime boundary:

- Only `Codex_PolyWeatherAGA` files were changed.
- The bot remains paper-only.

Verification:

- `python -m pytest` passed with 56 tests.
- `npx gitnexus analyze --skip-git` completed for `Codex_PolyWeatherAGA`.
- Restarted the PolyWeather daemon.
- New daemon PID: 1488.
- Health check: `http://127.0.0.1:8766/health` returned `status = ok`.
- First auto-discovery heartbeat found 123 active weather events, including
  May 8 and May 9 markets, and rebuilt runtime subscriptions.
