"""
Shared client and parser for SWALIM's per-station chart endpoint (`/rivers/graph`).

This module owns the three things every caller of the endpoint must get the same way
(DATA-004, decision 3):

1. the POST, addressed by an explicit `station_id`, with TLS verification and a timeout;
2. the identity check: the returned `otherDetails.stationName` must match the station
   that was requested, or nothing from the response may be used;
3. the JSON -> `Dict[date, Optional[float]]` parse, including the previous-year
   enrichment, leap days and current-year precedence.

It deliberately owns **no write policy**. The daily command stores a bounded window
through `insert_river_data()`; the backfill script wants full history with its own
insert-only semantics; the export command wants a CSV frame. Each is a thin wrapper.

Response shape (abridged; captured fixtures live in `src/tests/fixtures/swalim/`):

    {
      "gaugeReadingList": [{"dateOfReadingStr": "07-12-2026", "readingValue": "2.10",
                            "longtermMean": "3.3190", ...}, ...],      # current year, a list
      "indicator": {"moderateRiskLevelVal": "5.00", "highRiskLevelVal": "5.25",
                    "bankFullVal": "5.50", ...},
      "otherDetails": {"riverName": "Shabelle River", "stationName": "Jowhar"},
      "previous_year": {"gaugeReadingList": {"01-01-2025": {...}, ...}}  # keyed by date
    }

The current-year list is the iteration source. The previous year is optional enrichment:
its completeness differs per station (Bardheere 291 entries, Bualle 329), so it must never
decide which current-year readings are emitted.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, Iterable, Optional

import requests

from flood_forecaster.utils.logging_config import get_logger

logger = get_logger(__name__)

DEFAULT_GRAPH_API_URL = "https://frrims.faoswalim.org/rivers/graph"
DEFAULT_LEVELS_PAGE_URL = "https://frrims.faoswalim.org/rivers/levels"
# Connect and read timeout, seconds. Seven serial POSTs run inside a cron job; without a
# timeout one stalled connection hangs the whole pipeline.
REQUEST_TIMEOUT_SECONDS = 30

_DATE_FORMAT = "%d-%m-%Y"


class ChartApiError(RuntimeError):
    """The chart endpoint could not be used for a station: network, HTTP or timeout failure."""


class MalformedChartResponse(ChartApiError):
    """The endpoint answered, but not with the structure this parser understands."""


class StationNameMismatch(ChartApiError):
    """The response identifies a different station from the one requested; nothing may be stored."""


@dataclass(frozen=True)
class ChartThresholds:
    moderate: Optional[float]
    high: Optional[float]
    bankfull: Optional[float]


@dataclass
class ChartReadings:
    """Parsed response for one station. `None` values mean "upstream reported no reading"."""

    station_id: int
    station_name: str
    current_year: Dict[date, Optional[float]] = field(default_factory=dict)
    previous_year: Dict[date, Optional[float]] = field(default_factory=dict)
    long_term_mean: Dict[date, Optional[float]] = field(default_factory=dict)
    thresholds: ChartThresholds = ChartThresholds(None, None, None)
    skipped_entries: int = 0

    def merged(self) -> Dict[date, Optional[float]]:
        """
        Every reading by its real calendar date, current year taking precedence.

        Previous-year entries carry their own dates (e.g. 29-02-2024 is a valid date), so no
        year shift is needed here and leap days cannot fail. The two years only overlap when
        upstream repeats a date; then the current-year list wins.
        """
        combined = dict(self.previous_year)
        combined.update(self.current_year)
        return combined


def _parse_reading_date(value: Any) -> date:
    if not isinstance(value, str):
        raise ValueError(f"dateOfReadingStr is not a string: {value!r}")
    return datetime.strptime(value.strip(), _DATE_FORMAT).date()


def _parse_value(value: Any) -> Optional[float]:
    """Null, empty and the page's `---` placeholder all mean "no reading"; anything else must be numeric."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text in ("", "---", "null"):
        return None
    return float(text)


def _iter_entries(entries: Any) -> Iterable[dict]:
    # The current year arrives as a list; the previous year as an object keyed by date
    # (PHP serialises an empty one as `[]`). Accept either for both.
    if isinstance(entries, dict):
        return entries.values()
    if isinstance(entries, list):
        return entries
    raise MalformedChartResponse(f"gaugeReadingList is neither a list nor an object: {type(entries).__name__}")


def _names_match(requested: str, returned: str) -> bool:
    return requested.strip().casefold() == returned.strip().casefold()


def _check_identity(data: Any, station_id: int, expected_station_name: str) -> None:
    if not isinstance(data, dict):
        raise MalformedChartResponse(f"expected a JSON object, got {type(data).__name__}")
    other = data.get("otherDetails")
    returned_name = other.get("stationName") if isinstance(other, dict) else None
    if not isinstance(returned_name, str) or not returned_name.strip():
        raise MalformedChartResponse("otherDetails.stationName is missing, so the response cannot be attributed")
    if not _names_match(expected_station_name, returned_name):
        raise StationNameMismatch(
            f"requested station_id={station_id} for '{expected_station_name}' but the response is for "
            f"'{returned_name}'. Check the station id in data/static/station-metadata.csv."
        )


def _parse_thresholds(indicator: Any) -> ChartThresholds:
    indicator = indicator if isinstance(indicator, dict) else {}

    def threshold(key: str) -> Optional[float]:
        try:
            return _parse_value(indicator.get(key))
        except ValueError:
            return None

    return ChartThresholds(
        moderate=threshold("moderateRiskLevelVal"),
        high=threshold("highRiskLevelVal"),
        bankfull=threshold("bankFullVal"),
    )


def parse_chart_response(data: Any, station_id: int, expected_station_name: str) -> ChartReadings:
    """
    Validate and parse one `/rivers/graph` response.

    :raises StationNameMismatch: `otherDetails.stationName` is not the requested station.
    :raises MalformedChartResponse: the identity or the current-year list is missing or unusable.
    """
    _check_identity(data, station_id, expected_station_name)

    if "gaugeReadingList" not in data:
        raise MalformedChartResponse("gaugeReadingList (current year) is missing")

    result = ChartReadings(station_id=station_id, station_name=expected_station_name)

    for entry in _iter_entries(data["gaugeReadingList"]):
        try:
            day = _parse_reading_date(entry.get("dateOfReadingStr"))
            value = _parse_value(entry.get("readingValue"))
            # Upstream repeats some dates (e.g. 28-02, its stand-in for 29-02). Later entries win,
            # except that a null never displaces a reading: the same rule insert_river_data() applies.
            if value is not None or result.current_year.get(day) is None:
                result.current_year[day] = value
            result.long_term_mean[day] = _parse_value(entry.get("longtermMean"))
        except (AttributeError, TypeError, ValueError) as err:
            result.skipped_entries += 1
            logger.warning(f"{expected_station_name}: skipped an unparsable current-year entry ({err})")

    previous = data.get("previous_year")
    previous_entries = previous.get("gaugeReadingList") if isinstance(previous, dict) else None
    if previous_entries is None:
        logger.info(f"{expected_station_name}: response has no previous_year readings; using the current year only")
    else:
        for entry in _iter_entries(previous_entries):
            try:
                result.previous_year[_parse_reading_date(entry.get("dateOfReadingStr"))] = _parse_value(entry.get("readingValue"))
            except (AttributeError, TypeError, ValueError) as err:
                result.skipped_entries += 1
                logger.warning(f"{expected_station_name}: skipped an unparsable previous-year entry ({err})")

    result.thresholds = _parse_thresholds(data.get("indicator"))
    return result


def fetch_chart_json(url: str, station_id: int, timeout: float = REQUEST_TIMEOUT_SECONDS) -> Any:
    """POST to the chart endpoint for one station. TLS verification stays on."""
    try:
        response = requests.post(
            url,
            data={"station_id": station_id, "start_timestamp": 0, "end_timestamp": 0},
            headers={
                "Accept": "*/*",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Referer": DEFAULT_LEVELS_PAGE_URL,
            },
            timeout=timeout,
        )
        response.raise_for_status()
    except requests.exceptions.Timeout as err:
        raise ChartApiError(f"timed out after {timeout}s calling {url} for station_id={station_id}") from err
    except requests.exceptions.RequestException as err:
        raise ChartApiError(f"request to {url} for station_id={station_id} failed: {err}") from err

    try:
        return response.json()
    except ValueError as err:
        raise MalformedChartResponse(f"response for station_id={station_id} is not valid JSON: {err}") from err


def fetch_station_readings(url: str, station_id: int, station_name: str,
                           timeout: float = REQUEST_TIMEOUT_SECONDS) -> ChartReadings:
    """Fetch and verify one station. Raises a `ChartApiError` subclass on any failure."""
    return parse_chart_response(fetch_chart_json(url, station_id, timeout), station_id, station_name)
