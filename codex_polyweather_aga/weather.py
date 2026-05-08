from __future__ import annotations

from datetime import UTC, datetime
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np

from .config import EventConfig
from .http import JsonFetcher
from .models import ForecastSnapshot, MetarObservation, TafReport, TemperatureUnit, XWeatherDailyForecast
from .taf import build_taf_signal

OPEN_METEO_ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
XWEATHER_FORECAST_URL = "https://data.api.xweather.com/forecasts"
AVIATION_WEATHER_METAR_URL = "https://aviationweather.gov/api/data/metar"


def c_to_f(value: float) -> float:
    return value * 9.0 / 5.0 + 32.0


def convert_temperature(value_c: float, unit: TemperatureUnit) -> float:
    return c_to_f(value_c) if unit == "fahrenheit" else value_c


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_datetime(value: str) -> datetime:
    if value.isdigit():
        return datetime.fromtimestamp(float(value), tz=UTC)
    normalized = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _parse_dt(value: str) -> datetime:
    return _parse_datetime(value).astimezone(UTC)


def _event_local_date(value: str, event: EventConfig) -> str:
    dt = _parse_datetime(value)
    try:
        dt = dt.astimezone(ZoneInfo(event.timezone))
    except ZoneInfoNotFoundError:
        pass
    return dt.date().isoformat()


def _metric(values: list[float], target_metric: str) -> float:
    if target_metric == "temperature_max":
        return max(values)
    if target_metric == "temperature_min":
        return min(values)
    return mean(values)


class OpenMeteoClient:
    source_name = "open_meteo"

    def __init__(self, fetcher: JsonFetcher) -> None:
        self.fetcher = fetcher

    async def fetch_forecast(self, event: EventConfig) -> ForecastSnapshot:
        payload = await self.fetcher.fetch_json(
            "GET",
            OPEN_METEO_ENSEMBLE_URL,
            params={
                "latitude": event.latitude,
                "longitude": event.longitude,
                "hourly": "temperature_2m",
                "temperature_unit": "celsius",
                "timezone": "UTC",
                "forecast_days": 7,
            },
            timeout_s=20.0,
        )
        values = parse_open_meteo_ensemble(payload, event)
        return ForecastSnapshot(
            event_id=event.event_id,
            as_of=datetime.now(UTC),
            target_date=event.settlement_date.isoformat(),
            ensemble_values=tuple(values),
            ensemble_mean=float(np.mean(values)),
            ensemble_variance=float(np.var(values)),
        )


def parse_open_meteo_ensemble(payload: object | None, event: EventConfig) -> list[float]:
    if not isinstance(payload, dict):
        raise ValueError("Open-Meteo payload must be an object")
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        raise ValueError("Open-Meteo payload missing hourly data")
    times = hourly.get("time")
    if not isinstance(times, list) or not times:
        raise ValueError("Open-Meteo hourly data missing time axis")

    target_date = event.settlement_date.isoformat()
    target_indexes = [idx for idx, item in enumerate(times) if str(item).startswith(target_date)]
    if not target_indexes:
        raise ValueError(f"Open-Meteo payload has no rows for {target_date}")

    member_values: list[float] = []
    for key, raw_series in hourly.items():
        if key == "time" or not key.startswith("temperature_2m"):
            continue
        if not isinstance(raw_series, list):
            continue
        daily_values: list[float] = []
        for idx in target_indexes:
            if idx >= len(raw_series):
                continue
            value = raw_series[idx]
            if isinstance(value, int | float):
                daily_values.append(convert_temperature(float(value), event.unit))
        if daily_values:
            member_values.append(_metric(daily_values, event.target_metric))

    if not member_values:
        raise ValueError("Open-Meteo payload had no numeric temperature ensemble members")
    return member_values


class XWeatherClient:
    source_name = "xweather"

    def __init__(
        self,
        fetcher: JsonFetcher,
        *,
        client_id: str,
        client_secret: str,
    ) -> None:
        self.fetcher = fetcher
        self.client_id = client_id
        self.client_secret = client_secret

    async def fetch_forecast(self, event: EventConfig) -> ForecastSnapshot:
        payload = await self.fetcher.fetch_json(
            "GET",
            f"{XWEATHER_FORECAST_URL}/{event.latitude:.5f},{event.longitude:.5f}",
            params={
                "format": "json",
                "filter": "1hr",
                "limit": _xweather_period_limit(event),
                "fields": (
                    "loc,profile.tz,periods.dateTimeISO,periods.tempF,periods.tempC,"
                    "periods.maxTempF,periods.maxTempC,periods.minTempF,periods.minTempC,"
                    "periods.avgTempF,periods.avgTempC,periods.dewpointC,periods.humidity,"
                    "periods.weatherPrimary"
                ),
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            timeout_s=20.0,
        )
        values = parse_xweather_forecast(payload, event)
        return ForecastSnapshot(
            event_id=event.event_id,
            as_of=datetime.now(UTC),
            target_date=event.settlement_date.isoformat(),
            ensemble_values=tuple(values),
            ensemble_mean=float(np.mean(values)),
            ensemble_variance=float(np.var(values)),
        )

    async def fetch_daily_forecast(self, event: EventConfig) -> XWeatherDailyForecast | None:
        payload = await self.fetcher.fetch_json(
            "GET",
            f"{XWEATHER_FORECAST_URL}/{event.latitude:.5f},{event.longitude:.5f}",
            params={
                "format": "json",
                "filter": "day",
                "limit": _xweather_day_limit(event),
                "fields": (
                    "loc,profile.tz,periods.dateTimeISO,periods.maxTempF,periods.maxTempC,"
                    "periods.minTempF,periods.minTempC,periods.avgTempF,periods.avgTempC,"
                    "periods.humidity,periods.maxHumidity,periods.pop,periods.precipIN,"
                    "periods.precipMM,periods.windDir,periods.windDirDEG,periods.windSpeedMPH,"
                    "periods.windSpeedKPH,periods.sky,periods.clouds,periods.weatherPrimary"
                ),
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            timeout_s=20.0,
        )
        return parse_xweather_daily_forecast(payload, event)


def _xweather_period_limit(event: EventConfig) -> int:
    days_ahead = (event.settlement_date - datetime.now(UTC).date()).days
    days_to_fetch = max(days_ahead + 2, 2)
    return min(days_to_fetch * 24, 15 * 24)


def _xweather_day_limit(event: EventConfig) -> int:
    days_ahead = (event.settlement_date - datetime.now(UTC).date()).days
    return min(max(days_ahead + 2, 2), 15)


def parse_xweather_forecast(payload: object | None, event: EventConfig) -> list[float]:
    if not isinstance(payload, dict):
        raise ValueError("Xweather payload must be an object")
    if payload.get("success") is False:
        error = payload.get("error")
        raise ValueError(f"Xweather forecast error: {error}")
    raw_response = payload.get("response")
    if not isinstance(raw_response, list) or not raw_response:
        raise ValueError("Xweather payload missing forecast response")
    first_response = raw_response[0]
    if not isinstance(first_response, dict):
        raise ValueError("Xweather forecast response must contain objects")
    periods = first_response.get("periods")
    if not isinstance(periods, list) or not periods:
        raise ValueError("Xweather payload missing forecast periods")

    target_date = event.settlement_date.isoformat()
    hourly_values: list[float] = []
    for period in periods:
        if not isinstance(period, dict):
            continue
        raw_time = period.get("dateTimeISO")
        if raw_time is not None and _event_local_date(str(raw_time), event) != target_date:
            continue
        value = _xweather_period_temperature(period, event)
        if value is not None:
            hourly_values.append(value)

    if not hourly_values:
        raise ValueError(f"Xweather payload has no numeric temperature rows for {target_date}")

    target = _metric(hourly_values, event.target_metric)
    spread = _synthetic_forecast_spread(event)
    return [target - spread, target, target + spread]


def parse_xweather_daily_forecast(
    payload: object | None,
    event: EventConfig,
) -> XWeatherDailyForecast | None:
    if not isinstance(payload, dict):
        raise ValueError("Xweather daily payload must be an object")
    if payload.get("success") is False:
        raise ValueError(f"Xweather daily forecast error: {payload.get('error')}")
    raw_response = payload.get("response")
    if not isinstance(raw_response, list) or not raw_response:
        raise ValueError("Xweather daily payload missing forecast response")
    first_response = raw_response[0]
    if not isinstance(first_response, dict):
        raise ValueError("Xweather daily response must contain objects")
    periods = first_response.get("periods")
    if not isinstance(periods, list) or not periods:
        raise ValueError("Xweather daily payload missing periods")

    target_date = event.settlement_date.isoformat()
    for period in periods:
        if not isinstance(period, dict):
            continue
        raw_time = period.get("dateTimeISO")
        if raw_time is not None and _event_local_date(str(raw_time), event) != target_date:
            continue
        high = _daily_value(period, event, "maxTemp")
        low = _daily_value(period, event, "minTemp")
        avg = _daily_value(period, event, "avgTemp")
        target_value = _daily_target_value(event, high=high, low=low, avg=avg)
        if target_value is None:
            continue
        return XWeatherDailyForecast(
            event_id=event.event_id,
            as_of=datetime.now(UTC),
            target_date=target_date,
            target_value=target_value,
            high=high,
            low=low,
            mean=avg,
            humidity=_as_float(period.get("humidity") or period.get("maxHumidity")),
            precipitation_probability=_as_float(period.get("pop")),
            wind_direction=str(period.get("windDir")) if period.get("windDir") is not None else None,
            wind_direction_degrees=_as_float(period.get("windDirDEG")),
            wind_speed=_as_float(
                period.get("windSpeedMPH") if event.unit == "fahrenheit" else period.get("windSpeedKPH")
            ),
            cloud_cover=_as_float(period.get("sky") or period.get("clouds")),
            raw_payload=dict(period),
        )
    return None


def _daily_value(period: dict[str, Any], event: EventConfig, prefix: str) -> float | None:
    suffix = "F" if event.unit == "fahrenheit" else "C"
    value = period.get(f"{prefix}{suffix}")
    return float(value) if isinstance(value, int | float) else None


def _daily_target_value(
    event: EventConfig,
    *,
    high: float | None,
    low: float | None,
    avg: float | None,
) -> float | None:
    if event.target_metric == "temperature_max":
        return high
    if event.target_metric == "temperature_min":
        return low
    return avg if avg is not None else ((high + low) / 2.0 if high is not None and low is not None else None)


def _xweather_period_temperature(period: dict[str, Any], event: EventConfig) -> float | None:
    if event.unit == "fahrenheit":
        keys_by_metric = {
            "temperature_max": ("tempF", "maxTempF", "avgTempF"),
            "temperature_min": ("tempF", "minTempF", "avgTempF"),
            "temperature_mean": ("tempF", "avgTempF", "maxTempF", "minTempF"),
        }
    else:
        keys_by_metric = {
            "temperature_max": ("tempC", "maxTempC", "avgTempC"),
            "temperature_min": ("tempC", "minTempC", "avgTempC"),
            "temperature_mean": ("tempC", "avgTempC", "maxTempC", "minTempC"),
        }
    for key in keys_by_metric[event.target_metric]:
        value = period.get(key)
        if isinstance(value, int | float):
            return float(value)
    return None


def _synthetic_forecast_spread(event: EventConfig) -> float:
    floor = 4.0 if event.unit == "fahrenheit" else 2.0
    return max(2.0 * event.bucket_size, floor)


class AviationWeatherClient:
    def __init__(self, fetcher: JsonFetcher) -> None:
        self.fetcher = fetcher

    async def fetch_latest_metar(self, event: EventConfig) -> MetarObservation | None:
        observations = await self.fetch_recent_metars(event)
        return observations[0] if observations else None

    async def fetch_recent_metars(self, event: EventConfig) -> list[MetarObservation]:
        payload = await self.fetcher.fetch_json(
            "GET",
            AVIATION_WEATHER_METAR_URL,
            params={"ids": event.station_icao, "format": "json", "hours": 24},
            timeout_s=15.0,
        )
        return parse_aviation_weather_metars(payload, event)

    async def fetch_taf(self, event: EventConfig) -> TafReport | None:
        payload = await self.fetcher.fetch_json(
            "GET",
            "https://aviationweather.gov/api/data/taf",
            params={"ids": event.station_icao, "format": "json", "hours": 24},
            timeout_s=15.0,
        )
        return parse_aviation_weather_taf(payload, event)


def parse_aviation_weather_metar(payload: object | None, event: EventConfig) -> MetarObservation | None:
    observations = parse_aviation_weather_metars(payload, event)
    return observations[0] if observations else None


def parse_aviation_weather_metars(payload: object | None, event: EventConfig) -> list[MetarObservation]:
    if payload is None:
        return []
    rows: list[Any]
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = [payload]
    else:
        raise ValueError("AviationWeather METAR payload must be an object or list")
    if not rows:
        return []

    observations: list[MetarObservation] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("METAR row must be an object")
        raw_temp = row.get("temp") if row.get("temp") is not None else row.get("tempC")
        if raw_temp is None:
            continue
        observed_at_raw = row.get("obsTime") or row.get("reportTime") or row.get("receiptTime")
        observed_at = _parse_dt(str(observed_at_raw)) if observed_at_raw else datetime.now(UTC)
        raw_text = str(row.get("rawOb") or row.get("raw_text") or "")
        temperature = convert_temperature(float(raw_temp), event.unit)
        observations.append(
            MetarObservation(
                station_icao=event.station_icao,
                observed_at=observed_at,
                temperature=temperature,
                raw_text=raw_text,
            )
        )
    return sorted(
        observations,
        key=lambda observation: observation.observed_at,
        reverse=True,
    )


def parse_aviation_weather_taf(payload: object | None, event: EventConfig) -> TafReport | None:
    rows: list[Any]
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = [payload]
    else:
        return None
    if not rows or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    raw_taf = str(row.get("rawTAF") or row.get("rawTaf") or row.get("raw_text") or "")
    issue_time = _as_str(row.get("issueTime"))
    valid_from = _as_str(row.get("validTimeFrom"))
    valid_to = _as_str(row.get("validTimeTo"))
    signal = build_taf_signal(
        raw_taf=raw_taf,
        event=event,
        issue_time=issue_time,
        valid_time_from=valid_from,
        valid_time_to=valid_to,
    )
    return TafReport(
        event_id=event.event_id,
        station_icao=event.station_icao,
        fetched_at=datetime.now(UTC),
        issue_time=issue_time,
        valid_time_from=valid_from,
        valid_time_to=valid_to,
        raw_taf=raw_taf,
        signal=signal,
    )


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
