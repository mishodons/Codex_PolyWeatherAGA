from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp

from .benchmark import run_benchmark_once
from .config import load_config
from .gamma import write_default_real_config
from .http import AioHttpJsonFetcher
from .metrics import json_default
from .service import discover, poll_once, run_daemon
from .storage import Storage


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, default=json_default, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codex-polyweather-aga")
    subparsers = parser.add_subparsers(dest="command", required=True)

    discover_parser = subparsers.add_parser("discover", help="Search public Polymarket metadata.")
    discover_parser.add_argument("--config", required=True)

    poll_parser = subparsers.add_parser("poll-once", help="Run one paper trading cycle.")
    poll_parser.add_argument("--config", required=True)

    daemon_parser = subparsers.add_parser("daemon", help="Run the polling daemon.")
    daemon_parser.add_argument("--config", required=True)
    daemon_parser.add_argument("--interval-seconds", type=int, default=None)

    report_parser = subparsers.add_parser("report", help="Print SQLite metrics and paper order summary.")
    report_parser.add_argument("--db", required=True)

    benchmark_parser = subparsers.add_parser(
        "benchmark-once",
        help="Run one shadow benchmark cycle with baseline and PolyWeather hybrid outputs.",
    )
    benchmark_parser.add_argument("--config", required=True)

    benchmark_report_parser = subparsers.add_parser(
        "benchmark-report",
        help="Print side-by-side benchmark tables from SQLite.",
    )
    benchmark_report_parser.add_argument("--db", required=True)

    real_config_parser = subparsers.add_parser(
        "build-real-config",
        help="Fetch reviewed Gamma weather markets and write a live websocket paper config.",
    )
    real_config_parser.add_argument("--output", default="config/events.toml")
    real_config_parser.add_argument(
        "--default-only",
        action="store_true",
        help="Use the small built-in NYC/Miami/Chicago set instead of discovering all active weather markets.",
    )
    real_config_parser.add_argument("--max-events", type=int, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "discover":
        config = load_config(args.config)
        _print_json(asyncio.run(discover(config)))
        return 0
    if args.command == "poll-once":
        config = load_config(args.config)
        _print_json(asyncio.run(poll_once(config)))
        return 0
    if args.command == "daemon":
        config = load_config(args.config)
        asyncio.run(run_daemon(config, interval_seconds=args.interval_seconds))
        return 0
    if args.command == "report":
        storage = Storage(Path(args.db))
        try:
            _print_json(storage.report())
        finally:
            storage.close()
        return 0
    if args.command == "benchmark-once":
        config = load_config(args.config)
        _print_json(asyncio.run(run_benchmark_once(config)))
        return 0
    if args.command == "benchmark-report":
        storage = Storage(Path(args.db))
        try:
            _print_json(storage.benchmark_report())
        finally:
            storage.close()
        return 0
    if args.command == "build-real-config":
        _print_json(
            asyncio.run(
                _build_real_config(
                    Path(args.output),
                    discover_all=not args.default_only,
                    max_events=args.max_events,
                )
            )
        )
        return 0
    raise ValueError(f"unknown command {args.command}")


async def _build_real_config(
    output_path: Path,
    *,
    discover_all: bool,
    max_events: int | None,
) -> dict[str, object]:
    async with aiohttp.ClientSession() as session:
        fetcher = AioHttpJsonFetcher(session)
        events = await write_default_real_config(
            fetcher,
            output_path,
            discover_all=discover_all,
            max_events=max_events,
        )
    return {
        "output_path": str(output_path),
        "events": [
            {
                "event_id": event.event_id,
                "polymarket_slug": event.polymarket_slug,
                "station_icao": event.station_icao,
                "bucket_count": len(event.yes_tokens),
            }
            for event in events
        ],
    }


if __name__ == "__main__":
    raise SystemExit(main())
