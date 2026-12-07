from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

import pandas as pd
import pandera.pandas as pa
import requests
from bs4 import BeautifulSoup
from sqlalchemy import text
from sqlalchemy.orm import Session

from flood_forecaster import DatabaseConnection
from flood_forecaster.data_ingestion.swalim.chart_api import (
    DEFAULT_GRAPH_API_URL,
    DEFAULT_LEVELS_PAGE_URL,
    REQUEST_TIMEOUT_SECONDS,
    ChartApiError,
    ChartReadings,
    fetch_station_readings,
)
from flood_forecaster.data_model.river_level import HistoricalRiverLevel, StationDataFrameSchema
from flood_forecaster.data_model.river_station import RiverStation, get_river_station_metadata, get_river_stations_static
from flood_forecaster.utils.configuration import Config
from flood_forecaster.utils.logging_config import get_logger

logger = get_logger(__name__)

# Days stored per daily run, ending on the expected date. A bounded window lets a missed
# day self-heal on the next run without turning the daily command into a backfill.
DAILY_WINDOW_DAYS = 7

# Exit statuses of `flood-cli data-ingestion fetch-river-data` (DATA-004, decision 2).
EXIT_COMPLETE = 0   # every prediction station stored a reading for the expected date
EXIT_NOTHING = 1    # nothing could be fetched at all; the orchestrator retries this
EXIT_PARTIAL = 2    # something stored, a prediction station missing; reported, not retried

STATUS_STORED = "stored"            # a reading for the expected date
STATUS_NO_READING = "no_reading"    # upstream answered with a null reading for the expected date
STATUS_MISSING = "missing"          # upstream answered, but has no entry for the expected date
STATUS_FAILED = "failed"            # fetch failed, malformed response, or station-name mismatch


def get_swalim_graph_api_url(config: Config) -> str:
    """Optional `[river_data] swalim_graph_api_url`; an older deployed config without it keeps working."""
    return config.load_river_data_config().get("swalim_graph_api_url") or DEFAULT_GRAPH_API_URL


def get_swalim_levels_page_url(config: Config) -> str:
    return config.load_river_data_config().get("swalim_api_url") or DEFAULT_LEVELS_PAGE_URL


def get_prediction_station_names(config: Config) -> List[str]:
    """The stations that drive warnings and the exit status: those with a configured model mapping."""
    return list(config.load_station_mapping().keys())


def fetch_station_chart(config: Config, station_name: str, timeout: float = REQUEST_TIMEOUT_SECONDS) -> ChartReadings:
    """Fetch one station from the chart endpoint, resolving its id from the static station metadata."""
    station = get_river_station_metadata(config, station_name)
    logger.debug(f"Fetching chart data for station: {station_name} (ID: {station.id})")
    return fetch_station_readings(get_swalim_graph_api_url(config), station.id, station.name, timeout)


@dataclass
class StationOutcome:
    station_name: str
    station_id: Optional[int]
    prediction_station: bool
    status: str
    detail: str = ""
    null_readings: int = 0


@dataclass
class RiverFetchResult:
    expected_date: date
    levels: List[HistoricalRiverLevel] = field(default_factory=list)
    outcomes: List[StationOutcome] = field(default_factory=list)

    def exit_code(self) -> int:
        if all(o.status == STATUS_FAILED for o in self.outcomes):  # also true for no outcomes
            return EXIT_NOTHING
        prediction = [o for o in self.outcomes if o.prediction_station]
        if all(o.status == STATUS_STORED for o in prediction):
            return EXIT_COMPLETE
        return EXIT_PARTIAL

    def count(self, status: str, prediction_only: bool = False) -> int:
        return sum(1 for o in self.outcomes if o.status == status and (o.prediction_station or not prediction_only))

    def summary(self) -> str:
        nulls = sum(o.null_readings for o in self.outcomes)
        missing = [o.station_name for o in self.outcomes if o.prediction_station and o.status != STATUS_STORED]
        return (
            f"River levels for {self.expected_date}: {self.count(STATUS_STORED)} station(s) with a reading, "
            f"{self.count(STATUS_NO_READING)} upstream reported no reading, {self.count(STATUS_MISSING)} absent upstream, "
            f"{self.count(STATUS_FAILED)} fetch failed; {nulls} null reading(s) in the window "
            f"(upstream has no reading, not a fetch failure). "
            f"Prediction stations without a reading: {', '.join(missing) if missing else 'none'}."
        )


def _outcome_for(readings: ChartReadings, expected_date: date) -> StationOutcome:
    if expected_date not in readings.current_year and expected_date not in readings.previous_year:
        status, detail = STATUS_MISSING, f"no entry for {expected_date} in the upstream response"
    elif readings.merged()[expected_date] is None:
        status, detail = STATUS_NO_READING, f"upstream reports no reading for {expected_date}"
    else:
        status, detail = STATUS_STORED, f"{readings.merged()[expected_date]} m on {expected_date}"
    return StationOutcome(readings.station_name, readings.station_id, False, status, detail)


def report_threshold_divergence(station: RiverStation, readings: ChartReadings) -> List[str]:
    """Compare the chart's `indicator` thresholds with the static metadata; return one message per divergence."""
    pairs = [
        ("moderate", station.moderate_threshold, readings.thresholds.moderate),
        ("high", station.high_threshold, readings.thresholds.high),
        ("bankfull", station.full_threshold, readings.thresholds.bankfull),
    ]
    messages = [
        f"{station.name}: {label} threshold is {stored} in station-metadata.csv but {live} upstream"
        for label, stored, live in pairs
        if live is not None and abs(float(stored) - live) > 1e-6
    ]
    for message in messages:
        logger.warning(message + " (see DATA-006)")
    return messages


def fetch_latest_river_data(config: Config, expected_date: Optional[date] = None,
                            timeout: float = REQUEST_TIMEOUT_SECONDS) -> RiverFetchResult:
    """
    Fetch recent river levels for every inventory station from the SWALIM chart endpoint.

    Each station is addressed by its explicit `station_id` and its response is accepted only
    when `otherDetails.stationName` matches (DATA-004). All inventory stations are fetched and
    stored so history stays complete, but only the prediction stations (those in the station
    mapping) produce warnings and decide the exit status. Null readings are kept as NULL
    `level_m` and counted separately from fetch failures (decision 5).

    Nothing here reads the HTML levels page; see `check_station_inventory()`.

    :param expected_date: the day each prediction station should have a reading for; defaults to today.
    :return: the rows to store and a per-station outcome; `exit_code()` gives the command status.
    """
    expected_date = expected_date or date.today()
    window_start = expected_date - timedelta(days=DAILY_WINDOW_DAYS - 1)
    prediction_names = set(get_prediction_station_names(config))
    stations = get_river_stations_static(config)
    result = RiverFetchResult(expected_date=expected_date)

    for name in sorted(prediction_names - {s.name for s in stations}):
        logger.error(
            f"Prediction station '{name}' is in the station mapping but not in station-metadata.csv, "
            f"so it has no SWALIM station id and cannot be fetched."
        )
        result.outcomes.append(StationOutcome(name, None, True, STATUS_FAILED, "no station id configured"))

    url = get_swalim_graph_api_url(config)
    for station in stations:
        is_prediction = station.name in prediction_names
        try:
            readings = fetch_station_readings(url, station.id, station.name, timeout)
        except ChartApiError as err:
            outcome = StationOutcome(station.name, station.id, is_prediction, STATUS_FAILED, f"{type(err).__name__}: {err}")
        else:
            report_threshold_divergence(station, readings)
            window = {d: v for d, v in readings.merged().items() if window_start <= d <= expected_date}
            result.levels.extend(
                HistoricalRiverLevel(location_name=station.name, date=d, level_m=v) for d, v in sorted(window.items())
            )
            outcome = _outcome_for(readings, expected_date)
            outcome.prediction_station = is_prediction
            outcome.null_readings = sum(1 for v in window.values() if v is None)
        result.outcomes.append(outcome)

        message = f"{station.name} (station_id={station.id}): {outcome.status} - {outcome.detail}"
        if outcome.status == STATUS_STORED:
            logger.info(message)
        elif is_prediction:
            logger.warning(
                f"{message}. This prediction station has no fresh reading; its forecasts will age. "
                f"Check https://frrims.faoswalim.org/rivers/levels and the station id in station-metadata.csv."
            )
        else:
            logger.info(message + " (non-prediction station; does not affect the run status)")

    logger.info(result.summary())
    return result


@dataclass
class InventoryReport:
    new: Dict[int, str] = field(default_factory=dict)
    renamed: Dict[int, tuple] = field(default_factory=dict)
    vanished: Dict[int, str] = field(default_factory=dict)

    @property
    def clean(self) -> bool:
        return not (self.new or self.renamed or self.vanished)


def parse_levels_page_inventory(html: str) -> Dict[int, str]:
    """
    Station id -> name from the levels page's `maps-data-grid` table.

    Only rows carrying a station link (`data-station_id`) count, so the free-text footnote
    row at the bottom of the table is rejected rather than reported as a station. Row order
    is ignored: it is exactly what failed on 2026-05-12.
    """
    table = BeautifulSoup(html, "html.parser").find("table", id="maps-data-grid")
    if table is None:
        raise ValueError("maps-data-grid table not found on the levels page")
    inventory: Dict[int, str] = {}
    for link in table.find_all("a", attrs={"data-station_id": True}):
        try:
            station_id = int(link["data-station_id"])
        except ValueError:
            continue
        name = link.get_text(strip=True)
        if name:
            inventory[station_id] = name
    return inventory


def diff_station_inventory(configured: Dict[int, str], upstream: Dict[int, str]) -> InventoryReport:
    report = InventoryReport()
    for station_id, name in upstream.items():
        if station_id not in configured:
            report.new[station_id] = name
        elif configured[station_id].strip().casefold() != name.strip().casefold():
            report.renamed[station_id] = (configured[station_id], name)
    for station_id, name in configured.items():
        if station_id not in upstream:
            report.vanished[station_id] = name
    return report


def check_station_inventory(config: Config, timeout: float = REQUEST_TIMEOUT_SECONDS) -> Optional[InventoryReport]:
    """
    Inventory discovery against the HTML levels page. Reports, never stores.

    New, renamed or no-longer-listed stations are logged as warnings. A failure to read the
    page is logged and returns None; it does not affect the command's exit status, because
    no reading depends on this page any more.
    """
    url = get_swalim_levels_page_url(config)
    try:
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        upstream = parse_levels_page_inventory(response.text)
    except (requests.exceptions.RequestException, ValueError) as err:
        logger.warning(f"Station inventory check skipped: could not read {url}: {err}")
        return None

    configured = {s.id: s.name for s in get_river_stations_static(config)}
    report = diff_station_inventory(configured, upstream)
    for station_id, name in report.new.items():
        logger.warning(f"SWALIM lists a station not in station-metadata.csv: '{name}' (station_id={station_id}). "
                       f"Readings are not ingested for it until it is added.")
    for station_id, (old, new) in report.renamed.items():
        logger.warning(f"SWALIM station_id={station_id} is named '{new}' upstream but '{old}' in station-metadata.csv; "
                       f"its chart response will be rejected until the names agree.")
    for station_id, name in report.vanished.items():
        logger.warning(f"Configured station '{name}' (station_id={station_id}) is no longer listed on {url}.")
    if report.clean:
        logger.info(f"Station inventory matches {url} ({len(upstream)} stations).")
    return report


def diff_station_ids(csv_ids: Dict[str, int], db_ids: Dict[str, int]) -> List[str]:
    """Divergence between station-metadata.csv ids and `river_station_metadata.swalim_internal_id`."""
    messages = []
    for name in sorted(set(csv_ids) | set(db_ids)):
        if name not in db_ids:
            messages.append(f"{name}: id {csv_ids[name]} in station-metadata.csv but no swalim_internal_id in the database")
        elif name not in csv_ids:
            messages.append(f"{name}: swalim_internal_id {db_ids[name]} in the database but not in station-metadata.csv")
        elif csv_ids[name] != db_ids[name]:
            messages.append(f"{name}: id {csv_ids[name]} in station-metadata.csv but {db_ids[name]} in the database")
    return messages


def reconcile_station_ids_with_database(config: Config) -> Optional[List[str]]:
    """
    Read-only check that the CSV station ids agree with `river_station_metadata.swalim_internal_id`.

    The CSV stays the resolver (DATA-004, decision 6); choosing a single owner is DATA-006.
    Returns None when the database cannot be read.
    """
    try:
        with DatabaseConnection(config).engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT station_name, swalim_internal_id FROM flood_forecaster.river_station_metadata "
                "WHERE swalim_internal_id IS NOT NULL"
            )).fetchall()
    except Exception as err:  # noqa: BLE001 - a reporting check must not fail ingestion
        logger.warning(f"Station id reconciliation skipped: could not read river_station_metadata: {err}")
        return None
    messages = diff_station_ids({s.name: s.id for s in get_river_stations_static(config)}, {r[0]: r[1] for r in rows})
    for message in messages:
        logger.warning(message + " (see DATA-006)")
    return messages


def _normalize_reading_date(value) -> Optional[date]:
    """
    Reduce any supported date representation to a calendar date.

    Callers supply a mix of `datetime.date`, `datetime.datetime` and
    `pandas.Timestamp`. Those never compare or hash equal to each other, so
    without normalization two representations of the same day look like two
    different days and slip past in-batch deduplication, only to collide in the
    database. `historical_river_level.date` is a DATE column, so the calendar day
    is the real key.
    """
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    # Strings and numpy datetimes: let pandas do the parsing.
    parsed = pd.to_datetime(value, errors="coerce")
    return None if pd.isna(parsed) else parsed.date()


def _collapse_duplicate_levels(river_levels: List[HistoricalRiverLevel]) -> List[dict]:
    """
    Reduce a batch to at most one row per (location_name, date).

    `ON CONFLICT DO UPDATE` raises "cannot affect row a second time" if a single
    statement carries two rows with the same conflict key, so the batch has to be
    collapsed before it reaches the database.

    The rule is **the latest available measurement wins**: among the rows for one
    station-day, the last one carrying a reading is kept, and a NULL never displaces
    a reading that arrived earlier in the same batch.

        [4.70, NULL]        -> 4.70
        [4.70, 4.80, NULL]  -> 4.80
        [NULL, 4.70]        -> 4.70
        [4.80, 4.70, NULL]  -> 4.70   (latest reading, not the largest)
        [NULL, NULL]        -> NULL   (nothing was ever reported)

    Plain "last wins" would discard 4.70 in the first case. NULL means the reading
    was unavailable; it is not a measurement and it is not a retraction, so it must
    not outrank one. Expressing a genuine upstream retraction needs the
    representation DATA-010 will introduce; until then nothing in a batch can mean
    "delete the value I sent you a moment ago".

    This is the same preference applied at the other two layers, so all three now
    agree: `_river_level_upsert()` skips the UPDATE when the incoming level is NULL,
    and `remove_duplicates_historical_river_level_from_db()` ranks by
    `(level_m IS NOT NULL) DESC, id DESC`. Note it is recency among readings, not
    magnitude: the fourth example keeps 4.70 because it arrived after 4.80.

    Rows with no location or no usable date are dropped: they cannot be addressed by
    the uniqueness key.
    """
    collapsed: "OrderedDict[tuple, dict]" = OrderedDict()
    skipped = 0
    null_ignored = 0

    for level in river_levels:
        reading_date = _normalize_reading_date(level.date)
        if level.location_name is None or reading_date is None:
            skipped += 1
            continue

        key = (level.location_name, reading_date)
        level_m = None if pd.isna(level.level_m) else float(level.level_m)

        existing = collapsed.get(key)
        if existing is not None and level_m is None and existing["level_m"] is not None:
            # Keep the reading already seen for this station-day. Retains its
            # original position in the batch, since the entry is left untouched.
            null_ignored += 1
            continue

        collapsed[key] = {
            "location_name": level.location_name,
            "date": reading_date,
            "level_m": level_m,
        }

    if skipped:
        logger.warning(f"Skipped {skipped} river level(s) with no location name or no parsable date.")

    if null_ignored:
        logger.warning(
            f"Ignored {null_ignored} NULL river level(s) that would have displaced a reading "
            f"for the same station and date."
        )

    duplicates = len(river_levels) - skipped - len(collapsed)
    if duplicates > 0:
        logger.info(
            f"Collapsed {duplicates} duplicate (station, date) river level(s) within the batch; "
            f"latest available measurement wins."
        )

    return list(collapsed.values())


def _river_level_upsert(dialect_name: str, rows: List[dict]):
    """
    Build an INSERT ... ON CONFLICT (location_name, date) DO UPDATE for river levels.

    PostgreSQL is the production target; SQLite is supported so that the write
    path can be tested without a live server, the same way the RISK-006 alert
    regression tests do.

    A later reading replaces an earlier one for the same station and day. That is
    not an arbitrary choice: all nine conflicting (station, date) pairs in the
    2026-09-22 production snapshot were arbitrated against `public.station_river_data`
    and in every case the more recently ingested value was the correct one, three of
    them correcting a whole-metre transcription error. So a differing upstream value
    is treated as a correction, not as something to reject (DATA-005).

    The update is skipped when the incoming level is NULL, so a station that
    reports no reading cannot erase a reading already stored. NULL means "no usable
    reading" throughout the gap logic, and overwriting a real value with it would
    manufacture a gap (see DATA-010).
    """
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:
        from sqlalchemy.dialects.postgresql import insert as dialect_insert

    statement = dialect_insert(HistoricalRiverLevel).values(rows)
    return statement.on_conflict_do_update(
        index_elements=["location_name", "date"],
        set_={"level_m": statement.excluded.level_m},
        where=statement.excluded.level_m.isnot(None),
    )


# Insert river data into database
def insert_river_data(river_levels: List[HistoricalRiverLevel], config: Config, avoid_duplicates: bool = True) -> int:
    """
    Upsert river levels, keyed on (location_name, date).

    Repeated runs over the same window are idempotent: an unchanged reading is a
    no-op and a changed reading updates in place. Before DATA-005 this function
    issued one SELECT per candidate row and then `add_all()`, which left a
    read-modify-write race and could not update a corrected value. The database
    now enforces uniqueness, so the guard is a single statement.

    :param river_levels: rows to store.
    :param config: configuration object.
    :param avoid_duplicates: deprecated and ignored. Duplicate suppression is no
        longer optional: `(location_name, date)` is enforced by the database.
    :return: number of rows written, counting inserts and updates.
    """
    if not avoid_duplicates:
        logger.warning(
            "insert_river_data(avoid_duplicates=False) is ignored: (location_name, date) "
            "uniqueness is enforced by the database. Duplicate rows can no longer be inserted."
        )

    rows = _collapse_duplicate_levels(river_levels)
    if not rows:
        logger.warning("No storable river levels in the batch; nothing to insert.")
        return 0

    database_connection = DatabaseConnection(config)

    with database_connection.engine.connect() as conn:
        with Session(bind=conn) as session:
            logger.debug(f"Upserting {len(rows)} river levels into the database...")
            result = session.execute(
                _river_level_upsert(session.bind.dialect.name, rows)
            )
            session.commit()

    written = result.rowcount if result.rowcount and result.rowcount > 0 else 0
    logger.info(
        f"Upserted {written} river level(s) into the database "
        f"({len(rows)} submitted after deduplication)."
    )
    return written


def remove_duplicates_historical_river_level_from_db(config: Config, dry_run: bool = True) -> int:
    """
    Collapse duplicate (location_name, date) rows in historical_river_level.

    Run this before applying `sql/add_historical_river_level_unique_constraint.sql`;
    the migration refuses to add the constraint while duplicates remain.

    Retention rule, in order: keep a row with a non-NULL `level_m` over a NULL one,
    then keep the highest `id`, i.e. the most recently ingested. The highest id was
    verified correct against `public.station_river_data` for all nine value-conflicting
    pairs in the 2026-09-22 snapshot. The non-NULL preference is a safety belt; no
    mixed NULL/real pair existed in that snapshot, but the rule must not be able to
    discard a real reading in favour of an empty one.

    :param config: configuration object.
    :param dry_run: when True, report what would be deleted and change nothing.
    :return: number of excess rows deleted, or that would be deleted in a dry run.
    """
    database_connection = DatabaseConnection(config)

    # Rank rows within each (location_name, date) group and keep rank 1.
    ranked = """
        SELECT id,
               location_name,
               date,
               level_m,
               ROW_NUMBER() OVER (
                   PARTITION BY location_name, date
                   ORDER BY (level_m IS NOT NULL) DESC, id DESC
               ) AS rn
        FROM flood_forecaster.historical_river_level
    """

    with database_connection.engine.connect() as conn:
        summary = conn.execute(text(f"""
            WITH ranked AS ({ranked})
            SELECT COUNT(*) AS excess_rows,
                   COUNT(DISTINCT (location_name, date)) AS affected_pairs
            FROM ranked WHERE rn > 1
        """)).fetchone()

        excess_rows, affected_pairs = (summary[0] or 0), (summary[1] or 0)

        if not excess_rows:
            logger.info("No duplicate (station, date) river levels found.")
            return 0

        logger.warning(
            f"Found {excess_rows} excess row(s) across {affected_pairs} duplicate (station, date) pair(s)."
        )

        # Report the pairs where the retained value actually differs from a discarded
        # one. These are the only cases where the retention rule changes a reading.
        conflicts = conn.execute(text(f"""
            WITH ranked AS ({ranked})
            SELECT location_name, date,
                   MAX(CASE WHEN rn = 1 THEN level_m END) AS kept,
                   MIN(level_m) AS lowest,
                   MAX(level_m) AS highest
            FROM ranked
            GROUP BY location_name, date
            HAVING COUNT(*) > 1 AND COUNT(DISTINCT level_m) > 1
            ORDER BY location_name, date
        """)).fetchall()

        if conflicts:
            logger.warning(
                f"{len(conflicts)} pair(s) hold conflicting values; keeping the most recently ingested:"
            )
            for row in conflicts:
                logger.warning(
                    f" - {row.location_name} {row.date}: keeping {row.kept} "
                    f"(range {row.lowest}..{row.highest})"
                )
        else:
            logger.info("All duplicate pairs agree on level_m; no reading changes value.")

        if dry_run:
            logger.info(f"Dry run: {excess_rows} row(s) would be deleted.")
            return excess_rows

        result = conn.execute(text(f"""
            DELETE FROM flood_forecaster.historical_river_level
            WHERE id IN (
                SELECT id FROM ({ranked}) ranked WHERE rn > 1
            )
        """))
        conn.commit()

        deleted = result.rowcount if result.rowcount and result.rowcount > 0 else 0
        logger.info(f"Deleted {deleted} duplicate river level row(s).")
        return deleted


def __load_snrfa_river_data(file_path: str, location_name: str) -> pa.typing.DataFrame[StationDataFrameSchema]:
    """
    Load river data from SNRFA CSV file into a pandas DataFrame.
    :param file_path: Path to the SNRFA CSV file.
    :param location_name: Name of the river location.
    :return: DataFrame containing the river data.
    """
    # header: id,date,station_number,level(m)
    df = pd.read_csv(file_path, parse_dates=["date"], date_format="%Y-%m-%d")
    df = df.rename(columns={"level(m)": "level__m"})

    df["location"] = location_name
    df = df[["date", "location", "level__m"]]
    df["level__m"] = df["level__m"].apply(pd.to_numeric, errors="coerce", downcast="float")
    df = df.dropna(subset=["level__m", "date"])

    return StationDataFrameSchema.validate(df)


def __load_swalim_river_data(file_path: str, location_name: str) -> pa.typing.DataFrame[StationDataFrameSchema]:
    """
    Load river data from SWALIM CSV file into a pandas DataFrame.
    :param file_path: Path to the SWALIM CSV file.
    :param location_name: Name of the river location (label).
    :return: DataFrame containing the river data.
    """
    # header: "date","bankfull","highfloodrisk","moderatefloodrisk","longtermmean","previousreadingvalue","readingvalue"
    # Where:
    # - date: Date of the observation in format "yyyy-mm-dd"
    # - bankfull: Bankfull level in meters
    # - highfloodrisk: High flood risk level in meters
    # - moderatefloodrisk: Moderate flood risk level in meters
    # - longtermmean: Long-term mean level in meters
    # - previousreadingvalue: River level in meters at the same date the previous year
    # - readingvalue: Observed river level in meters
    df = pd.read_csv(file_path, parse_dates=["date"], date_format="%Y-%m-%d")
    df = df.rename(columns={"readingvalue": "level__m"})
    df = df.rename(columns={"previousreadingvalue": "previous_year_level_m"})

    river_level_current_year = df[["date", "level__m"]].copy()
    river_level_current_year["location"] = location_name

    river_level_previous_year = df[["date", "previous_year_level_m"]].copy().rename(
        columns={"previous_year_level_m": "level__m"}
    )
    river_level_previous_year["location"] = location_name
    river_level_previous_year["date"] = river_level_previous_year["date"].apply(lambda d: d - pd.DateOffset(years=1))

    df = pd.concat([river_level_current_year, river_level_previous_year], ignore_index=True)
    df["level__m"] = df["level__m"].apply(pd.to_numeric, errors="coerce", downcast="float")
    df = df.dropna(subset=["level__m", "date"])

    df = df[["date", "location", "level__m"]]

    return StationDataFrameSchema.validate(df)


CHART_CSV_COLUMNS = [
    "date",
    "bankfull",
    "highfloodrisk",
    "moderatefloodrisk",
    "longtermmean",
    "previousreadingvalue",
    "readingvalue",
]


def fetch_river_data_from_chart_api(config: Config, station_name: str) -> pd.DataFrame:
    """
    Fetch one station from the SWALIM chart endpoint as the CSV export frame.

    Thin wrapper over `chart_api` (equivalent to the export button on the SWALIM website): one
    row per current-year day, with `previousreadingvalue` holding the same day-month one year
    earlier. Previous-year days that have no current-year row yet (later in the year) get a row
    with an empty `readingvalue`, so `__load_swalim_river_data()` still recovers them. A
    previous-year 29 February has no counterpart in a non-leap year and cannot be represented in
    this layout; it is logged and skipped here (the backfill path reads it by its real date).

    :raises ChartApiError: on fetch failure, malformed response or station-name mismatch.
    """
    readings = fetch_station_chart(config, station_name)
    if not readings.current_year and not readings.previous_year:
        logger.warning(f"No data found for station: {station_name}")
        return pd.DataFrame(columns=CHART_CSV_COLUMNS)

    if readings.current_year:
        current_year = max(readings.current_year).year
    else:
        current_year = max(readings.previous_year).year + 1

    aligned_previous: Dict[date, Optional[float]] = {}
    for day, value in readings.previous_year.items():
        try:
            aligned_previous[day.replace(year=day.year + 1)] = value
        except ValueError:
            logger.info(f"{station_name}: previous-year reading for {day} has no counterpart in {day.year + 1}; skipped in CSV export")

    thresholds = readings.thresholds
    rows = []
    for day in sorted(set(readings.current_year) | {d for d in aligned_previous if d.year == current_year}):
        rows.append((
            pd.Timestamp(day),
            thresholds.bankfull,
            thresholds.high,
            thresholds.moderate,
            readings.long_term_mean.get(day),
            aligned_previous.get(day),
            readings.current_year.get(day),
        ))
    return pd.DataFrame(rows, columns=CHART_CSV_COLUMNS)


# Load data from CSV file
# data can be downloaded from the SWALIM website and saved to a CSV file
# See https://frrims.faoswalim.org/rivers/levels
# NOTE: POST requests to this URL with payload:
# {
#     'station_id': station_id,
#     'start_timestamp': 0,
#     'end_timestamp': 0
# }
#
# OTHERWISE, data can be downloaded programmatically via fetch_river_data_from_api
def load_river_data_from_csvs(config: Config, location_name: str, snrfa_file_path: Optional[str], swalim_file_path: Optional[str]):
    """
    Load river data from a CSV file into the database.
    :param location_name: Name of the river location to fetch data for (label).
    :param snrfa_file_path: Path to the SNRFA CSV file. Will have priority over SWALIM file if both are provided.
    :param swalim_file_path: Path to the SWALIM CSV file.
    :param config: Configuration object containing settings.
    """
    if not snrfa_file_path and not swalim_file_path:
        logger.error("Must provide either snrfa_file_path or swalim_file_path")
        raise ValueError("Either snrfa_file_path or swalim_file_path must be provided.")
    
    snrfa_df = __load_snrfa_river_data(snrfa_file_path, location_name) if snrfa_file_path else StationDataFrameSchema.empty()
    swalim_df = __load_swalim_river_data(swalim_file_path, location_name) if swalim_file_path else StationDataFrameSchema.empty()

    logger.debug(f"Loaded SNRFA data for {location_name}: {len(snrfa_df)} records")
    logger.debug(f"Loaded SWALIM data for {location_name}: {len(swalim_df)} records")
    
    # Check if both DataFrames are empty
    if snrfa_df.empty and swalim_df.empty:
        logger.error(f"No data found for location: {location_name}")
        raise ValueError(f"No valid data found for location: {location_name}")
    
    # Data reconciliation: Combine the two DataFrames
    # Use snrfa_df data if available, otherwise use swalim_df data
    # Do reconciliation based on date and location
    # NOTE: using also location to be more generic, only one value is expected
    df = pd.concat([snrfa_df, swalim_df], ignore_index=True)
    df = df.drop_duplicates(subset=["date", "location"], keep="last")  # Keep the last entry for each date and location
    df = df.sort_values(by=["date", "location"]).reset_index(drop=True)

    # Give metrics before and after reconciliation
    logger.debug(f"Total records after reconciliation for {location_name}: {len(df)}")
    logger.debug(f"Total dates in SNRFA data: {snrfa_df['date'].nunique()}")
    logger.debug(f"Total dates in SWALIM data: {swalim_df['date'].nunique()}")
    logger.debug(f"Missing dates in SNRFA data: {snrfa_df['date'].nunique() - df['date'].nunique()}")
    logger.debug(f"Missing dates in SWALIM data: {swalim_df['date'].nunique() - df['date'].nunique()}")
    logger.debug(f"Date range in SNRFA data: {snrfa_df['date'].dt.date.min()} to {snrfa_df['date'].dt.date.max()}")
    logger.debug(f"Date range in SWALIM data: {swalim_df['date'].dt.date.min()} to {swalim_df['date'].dt.date.max()}")
    logger.debug(f"Date range after reconciliation: {df['date'].dt.date.min()} to {df['date'].dt.date.max()}")
    # Data availability in current year, past year, year before that
    current_year = pd.Timestamp.now().year
    df["year"] = df["date"].dt.year
    current_year_data = df[df["year"] == current_year]
    past_year_data = df[df["year"] == current_year - 1]
    year_before_data = df[df["year"] == current_year - 2]
    logger.info(f"Data available for {current_year}: {len(current_year_data)} records")
    logger.info(f"Data available for {current_year - 1}: {len(past_year_data)} records")
    logger.info(f"Data available for {current_year - 2}: {len(year_before_data)} records")
    
    # Check if there are any new river levels to insert
    if df.empty:
        logger.warning(f"No new river levels found for {location_name}.")
        return

    # Convert DataFrame to list of HistoricalRiverLevel objects
    def convert_row_to_river_level(row):
        return HistoricalRiverLevel(
            location_name=row["location"],
            date=row["date"],
            level_m=row["level__m"]
        )

    river_levels = [convert_row_to_river_level(row) for row in df.to_dict(orient="records")]

    # Insert into database
    insert_river_data(river_levels, config)


def get_latest_swalim_river_csv(config: Config, location_name: str) -> str:
    """
    Get the location of the latest SWALIM river levels CSV file for a specific location.
    :param config: Configuration object containing settings.
    :param location_name: Name of the river location to fetch data for.
    :return: file path of the latest SWALIM river levels CSV file.
    """
    river_data_config = config.load_data_csv_config()
    swalim_raw_data_dir = river_data_config["swalim_raw_data_dir"]
    if not swalim_raw_data_dir.endswith('/'):
        swalim_raw_data_dir += '/'
    
    # find the latest CSV file in the SWALIM raw data directory
    import os
    import glob
    latest_file = None
    for file in glob.glob(swalim_raw_data_dir + f"{location_name.lower().replace(' ', '_')}_river_levels_as_at_*.csv"):
        if os.path.isfile(file) and (latest_file is None or os.path.getmtime(file) > os.path.getmtime(latest_file)):
            latest_file = file

    if latest_file is None:
        raise FileNotFoundError(f"No SWALIM river levels CSV file found for {location_name} in {swalim_raw_data_dir}")

    return latest_file


def get_latest_snrfa_river_csv(config: Config, location_name: str) -> str:
    """
    Get the location of the latest SNRFA river levels CSV file for a specific location.
    :param config: Configuration object containing settings.
    :param location_name: Name of the river location to fetch data for.
    :return: file path of the latest SNRFA river levels CSV file.
    """
    river_data_config = config.load_data_csv_config()
    snrfa_raw_data_dir = river_data_config["snrfa_raw_data_dir"]
    if not snrfa_raw_data_dir.endswith('/'):
        snrfa_raw_data_dir += '/'
    
    # find the latest CSV file in the SNRFA raw data directory
    import os
    import glob
    latest_file = None
    for file in glob.glob(snrfa_raw_data_dir + f"snrfa_level_data-{location_name.lower().replace(' ', '_')}-*.csv"):
        if os.path.isfile(file) and (latest_file is None or os.path.getmtime(file) > os.path.getmtime(latest_file)):
            latest_file = file

    if latest_file is None:
        raise FileNotFoundError(f"No SNRFA river levels CSV file found for {location_name} in {snrfa_raw_data_dir}")

    return latest_file
