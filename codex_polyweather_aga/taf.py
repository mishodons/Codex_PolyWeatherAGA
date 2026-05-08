from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import EventConfig
from .models import TafMarker, TafSignal


def _event_timezone(event: EventConfig):
    try:
        return ZoneInfo(event.timezone)
    except ZoneInfoNotFoundError:
        return UTC


def default_peak_window(event: EventConfig) -> tuple[datetime, datetime]:
    timezone = _event_timezone(event)
    if event.target_metric == "temperature_min":
        start_hour, end_hour = 0, 8
    elif event.target_metric == "temperature_mean":
        start_hour, end_hour = 0, 23
    else:
        start_hour, end_hour = 11, 18
    start = datetime.combine(event.settlement_date, time(start_hour, 0), tzinfo=timezone)
    end = datetime.combine(event.settlement_date, time(end_hour, 0), tzinfo=timezone)
    return start, end


def build_taf_signal(
    *,
    raw_taf: str,
    event: EventConfig,
    issue_time: str | None = None,
    valid_time_from: str | None = None,
    valid_time_to: str | None = None,
) -> TafSignal | None:
    normalized = re.sub(r"\s+", " ", str(raw_taf or "").upper().strip())
    if not normalized:
        return None

    issue_dt = _parse_issue_time(issue_time)
    valid_match = re.search(r"\b(\d{2})(\d{2})/(\d{2})(\d{2})\b", normalized)
    if not valid_match:
        return None
    valid_start_utc, valid_end_utc = _parse_period(valid_match.group(0), issue_dt)
    if valid_start_utc is None or valid_end_utc is None:
        return None

    tokens = normalized.split()
    segments = _split_segments(tokens, valid_match.group(0), valid_start_utc, valid_end_utc, issue_dt)
    if not segments:
        return None

    local_tz = _event_timezone(event)
    peak_start, peak_end = default_peak_window(event)
    peak_window = f"{peak_start.strftime('%H:%M')}-{peak_end.strftime('%H:%M')}"
    precip_rank = {"low": 0, "medium": 1, "high": 2}
    suppression_level = "low"
    disruption_level = "low"
    low_ceiling_ft: int | None = None
    ceiling_cover: str | None = None
    wind_regimes: list[str] = []
    markers: list[TafMarker] = []

    for segment in segments:
        start_local = segment["start_utc"].astimezone(local_tz)
        end_local = segment["end_utc"].astimezone(local_tz)
        overlap_start = max(start_local, peak_start)
        overlap_end = min(end_local, peak_end)
        if overlap_end <= overlap_start:
            continue

        tokens_block = list(segment["tokens"])
        level = _segment_precip_level(tokens_block)
        if precip_rank[level] > precip_rank[suppression_level]:
            suppression_level = level

        segment_low_ceiling = None
        segment_ceiling_cover = None
        for cover, base in re.findall(r"\b(FEW|SCT|BKN|OVC)(\d{3})\b", " ".join(tokens_block)):
            if cover not in {"BKN", "OVC"}:
                continue
            base_ft = int(base) * 100
            segment_low_ceiling = (
                base_ft
                if segment_low_ceiling is None
                else min(segment_low_ceiling, base_ft)
            )
            segment_ceiling_cover = cover
        if segment_low_ceiling is not None:
            if low_ceiling_ft is None or segment_low_ceiling < low_ceiling_ft:
                low_ceiling_ft = segment_low_ceiling
                ceiling_cover = segment_ceiling_cover
            if segment_low_ceiling <= 4000 and suppression_level == "low":
                suppression_level = "medium"
                level = "medium"

        segment_regimes = _wind_regimes(tokens_block)
        for regime in segment_regimes:
            if regime not in wind_regimes:
                wind_regimes.append(regime)

        segment_type = str(segment["type"])
        if segment_type in {"TEMPO", "BECMG", "PROB30", "PROB40", "PROB30 TEMPO", "PROB40 TEMPO"}:
            disruption_level = "medium" if disruption_level == "low" else disruption_level
        if segment_type in {"PROB30 TEMPO", "PROB40 TEMPO"} or level == "high":
            disruption_level = "high"

        markers.append(
            TafMarker(
                marker_type=segment_type,
                start_local=overlap_start.strftime("%H:%M"),
                end_local=overlap_end.strftime("%H:%M"),
                suppression_level=level,
                summary=(
                    f"{segment_type} {overlap_start.strftime('%H:%M')}-"
                    f"{overlap_end.strftime('%H:%M')} {level}"
                ),
            )
        )

    wind_shift = len(wind_regimes) >= 2 or "variable" in wind_regimes
    return TafSignal(
        available=True,
        source="aviationweather-taf",
        raw_taf=normalized,
        issue_time=issue_time,
        valid_time_from=valid_time_from,
        valid_time_to=valid_time_to,
        peak_window=peak_window,
        suppression_level=suppression_level,
        disruption_level=disruption_level,
        wind_shift=wind_shift,
        wind_regimes=tuple(wind_regimes),
        low_ceiling_ft=low_ceiling_ft,
        ceiling_cover=ceiling_cover,
        markers=tuple(markers),
    )


def _parse_issue_time(value: str | None) -> datetime:
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _infer_utc(base: datetime, day: int, hour: int, minute: int = 0) -> datetime:
    year = base.year
    month = base.month
    day_offset = 0
    normalized_hour = hour
    if normalized_hour >= 24:
        day_offset += normalized_hour // 24
        normalized_hour %= 24
    candidate = datetime(year, month, day, normalized_hour, minute, tzinfo=UTC)
    if day_offset:
        candidate += timedelta(days=day_offset)
    if candidate < base - timedelta(days=20):
        if month == 12:
            candidate = datetime(year + 1, 1, day, normalized_hour, minute, tzinfo=UTC)
        else:
            candidate = datetime(year, month + 1, day, normalized_hour, minute, tzinfo=UTC)
        candidate += timedelta(days=day_offset)
    elif candidate > base + timedelta(days=20):
        if month == 1:
            candidate = datetime(year - 1, 12, day, normalized_hour, minute, tzinfo=UTC)
        else:
            candidate = datetime(year, month - 1, day, normalized_hour, minute, tzinfo=UTC)
        candidate += timedelta(days=day_offset)
    return candidate


def _parse_period(token: str, issue_dt: datetime) -> tuple[datetime | None, datetime | None]:
    match = re.match(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$", token)
    if not match:
        return None, None
    start = _infer_utc(issue_dt, int(match.group(1)), int(match.group(2)))
    end = _infer_utc(issue_dt, int(match.group(3)), int(match.group(4)))
    if end <= start:
        end += timedelta(days=1)
    return start, end


def _split_segments(
    tokens: list[str],
    valid_period: str,
    valid_start_utc: datetime,
    valid_end_utc: datetime,
    issue_dt: datetime,
) -> list[dict[str, object]]:
    segment_indexes: list[int] = []
    for idx, token in enumerate(tokens):
        previous = tokens[idx - 1] if idx > 0 else ""
        if re.match(r"^FM\d{6}$", token):
            segment_indexes.append(idx)
        elif token in {"TEMPO", "BECMG"} and previous not in {"PROB30", "PROB40"}:
            segment_indexes.append(idx)
        elif token in {"PROB30", "PROB40"}:
            segment_indexes.append(idx)

    base_start_idx = 0
    for idx, token in enumerate(tokens):
        if token == valid_period:
            base_start_idx = idx + 1
            break

    segments: list[dict[str, object]] = []
    first_segment_idx = segment_indexes[0] if segment_indexes else len(tokens)
    if base_start_idx < first_segment_idx:
        segments.append(
            {
                "type": "BASE",
                "start_utc": valid_start_utc,
                "end_utc": valid_end_utc,
                "tokens": tokens[base_start_idx:first_segment_idx],
            }
        )

    for pos, start_idx in enumerate(segment_indexes):
        end_idx = segment_indexes[pos + 1] if pos + 1 < len(segment_indexes) else len(tokens)
        token = tokens[start_idx]
        segment_type = token
        segment_start = valid_start_utc
        segment_end = valid_end_utc
        payload_start = start_idx + 1

        if match := re.match(r"^FM(\d{2})(\d{2})(\d{2})$", token):
            segment_type = "FM"
            segment_start = _infer_utc(
                issue_dt,
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3)),
            )
            segment_end = valid_end_utc
            if pos + 1 < len(segment_indexes):
                next_token = tokens[segment_indexes[pos + 1]]
                if next_match := re.match(r"^FM(\d{2})(\d{2})(\d{2})$", next_token):
                    segment_end = _infer_utc(
                        issue_dt,
                        int(next_match.group(1)),
                        int(next_match.group(2)),
                        int(next_match.group(3)),
                    )
        elif token in {"TEMPO", "BECMG"}:
            if payload_start < len(tokens):
                segment_start, segment_end = _parse_period(tokens[payload_start], issue_dt)
                payload_start += 1
        elif token in {"PROB30", "PROB40"}:
            if payload_start < len(tokens) and tokens[payload_start] == "TEMPO":
                segment_type = f"{token} TEMPO"
                payload_start += 1
            if payload_start < len(tokens):
                segment_start, segment_end = _parse_period(tokens[payload_start], issue_dt)
                payload_start += 1

        if segment_start is None or segment_end is None:
            continue
        if segment_end <= segment_start:
            segment_end = segment_start + timedelta(hours=1)
        segments.append(
            {
                "type": segment_type,
                "start_utc": segment_start,
                "end_utc": segment_end,
                "tokens": tokens[payload_start:end_idx],
            }
        )
    return segments


def _segment_precip_level(tokens_block: list[str]) -> str:
    joined = " ".join(tokens_block)
    if re.search(r"\b(?:-|\+)?(?:TSRA|TS|VCTS|SHRA|SHSN|SHGS)\b", joined):
        return "high"
    if re.search(r"\b(?:-|\+)?(?:RA|DZ|SN)\b", joined):
        return "medium"
    return "low"


def _wind_regimes(tokens_block: list[str]) -> list[str]:
    regimes: list[str] = []
    for direction, _speed in re.findall(r"\b(\d{3}|VRB)(\d{2,3})(?:G\d{2,3})?KT\b", " ".join(tokens_block)):
        if direction == "VRB":
            regimes.append("variable")
            continue
        degrees = int(direction)
        if 135 <= degrees <= 225:
            regimes.append("southerly")
        elif degrees >= 315 or degrees <= 45:
            regimes.append("northerly")
        else:
            regimes.append("cross")
    return regimes
