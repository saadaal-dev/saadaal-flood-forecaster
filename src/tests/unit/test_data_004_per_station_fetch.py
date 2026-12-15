"""
DATA-004: per-station SWALIM fetch replaces positional scraping of the levels page.

Every request is mocked with `unittest.mock.patch` (no new test dependency); response bodies
come from fixtures captured live on 2026-12-07 in `src/tests/fixtures/swalim/`:

- `graph_jowhar_2026-12-07.json`    /rivers/graph for station_id=6, complete previous year
- `graph_bardheere_2026-12-07.json` /rivers/graph for station_id=17, short previous year (291 days)
- `levels_page_2026-12-07.html`     the `maps-data-grid` table: eight stations with `Deefow`
                                    above `Jowhar`, plus the free-text footnote row
"""

import copy
import json
from datetime import date
from pathlib import Path
from unittest import mock

import pytest
import requests
from click.testing import CliRunner

from flood_forecaster.data_ingestion.swalim import chart_api
from flood_forecaster.data_ingestion.swalim import river_level_api as api
from flood_forecaster.data_ingestion.swalim.chart_api import (
    ChartApiError,
    MalformedChartResponse,
    StationNameMismatch,
    parse_chart_response,
)
from flood_forecaster.utils.configuration import Config

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "swalim"
MOCK_CONFIG = "src/tests/mock_config.ini"
CAPTURE_DATE = date(2026, 12, 7)
PREDICTION_STATIONS = {"Belet Weyne", "Bulo Burti", "Jowhar", "Dollow", "Luuq"}
INVENTORY = {17: "Bardheere", 4: "Belet Weyne", 3: "Bualle", 5: "Bulo Burti", 2: "Dollow", 6: "Jowhar", 1: "Luuq"}


def _load(name):
    return json.loads((FIXTURES / name).read_text())


JOWHAR = _load("graph_jowhar_2026-12-07.json")
BARDHEERE = _load("graph_bardheere_2026-12-07.json")
LEVELS_HTML = (FIXTURES / "levels_page_2026-12-07.html").read_text()


def unique_days(data: dict) -> int:
    """Upstream repeats some dates in the current-year list (both captures repeat 28-02-2026)."""
    return len({e["dateOfReadingStr"] for e in data["gaugeReadingList"]})


def graph_for(station_id: int) -> dict:
    """A plausible response for any inventory station, derived from the Jowhar capture."""
    data = copy.deepcopy(JOWHAR)
    data["otherDetails"]["stationName"] = INVENTORY[station_id]
    return data


def _response(payload=None, status=200, text=None):
    resp = mock.Mock(spec=requests.Response)
    resp.status_code = status
    resp.text = text if text is not None else json.dumps(payload)
    if status >= 400:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(f"{status} error")
    else:
        resp.raise_for_status.return_value = None
    if payload is None:
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")
    else:
        resp.json.return_value = payload
    return resp


@pytest.fixture
def config():
    return Config(MOCK_CONFIG)


@pytest.fixture
def post(request):
    """Patch the chart POST. Tests set `post.by_id[station_id]` to a payload, a response or an exception."""
    with mock.patch.object(chart_api.requests, "post") as patched:
        patched.by_id = {sid: graph_for(sid) for sid in INVENTORY}

        def side_effect(url, data, headers, timeout, **kwargs):
            assert "verify" not in kwargs, "TLS verification must stay on"
            assert timeout, "every request needs an explicit timeout"
            outcome = patched.by_id[data["station_id"]]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome if isinstance(outcome, mock.Mock) else _response(outcome)

        patched.side_effect = side_effect
        yield patched


def _outcomes(result):
    return {o.station_name: o for o in result.outcomes}


# --------------------------------------------------------------------------- #
# Every station fetched by id; Jowhar no longer depends on HTML row order
# --------------------------------------------------------------------------- #
class TestFetchByStationId:
    def test_all_inventory_stations_fetched_by_explicit_id(self, config, post):
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)

        requested = {c.kwargs["data"]["station_id"] for c in post.call_args_list}
        assert requested == set(INVENTORY)
        assert all(c.args[0] == "https://frrims.faoswalim.org/rivers/graph" for c in post.call_args_list)
        assert {o.station_name for o in result.outcomes} == set(INVENTORY.values())
        assert result.exit_code() == api.EXIT_COMPLETE

    def test_jowhar_is_stored_although_it_is_row_eight_on_the_levels_page(self, config, post):
        # The HTML page puts Jowhar on row 8, where head(7) dropped it. It plays no part now.
        with mock.patch.object(api.requests, "get") as get:
            result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)
            get.assert_not_called()

        jowhar = _outcomes(result)["Jowhar"]
        assert jowhar.status == api.STATUS_STORED and jowhar.prediction_station
        stored = {(lvl.location_name, lvl.date): lvl.level_m for lvl in result.levels}
        assert stored[("Jowhar", CAPTURE_DATE)] == pytest.approx(2.10)

    def test_window_is_bounded_and_ends_on_the_expected_date(self, config, post):
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)
        jowhar_days = sorted(lvl.date for lvl in result.levels if lvl.location_name == "Jowhar")
        assert len(jowhar_days) == api.DAILY_WINDOW_DAYS
        assert jowhar_days[-1] == CAPTURE_DATE

    def test_prediction_stations_come_from_the_station_mapping(self, config):
        assert set(api.get_prediction_station_names(config)) == PREDICTION_STATIONS

    def test_graph_url_is_configuration_with_a_code_default(self, config):
        assert api.get_swalim_graph_api_url(config) == "https://frrims.faoswalim.org/rivers/graph"
        with mock.patch.object(config, "load_river_data_config", return_value={"swalim_api_url": "x"}):
            assert api.get_swalim_graph_api_url(config) == chart_api.DEFAULT_GRAPH_API_URL

    def test_cli_exit_status_follows_the_result(self, config, post):
        from flood_forecaster_cli.commands.data_ingestion import fetch_river_data

        post.by_id[6] = requests.exceptions.ConnectionError("down")
        # The CLI asks for today's reading; pin it to the capture date, or the test stops passing
        # DAILY_WINDOW_DAYS after the fixtures were captured (it broke on 2026-12-14).
        real_fetch = api.fetch_latest_river_data
        with mock.patch.object(api, "fetch_latest_river_data",
                               side_effect=lambda cfg, **kw: real_fetch(cfg, expected_date=CAPTURE_DATE, **kw)), \
                mock.patch.object(api, "insert_river_data", return_value=1) as insert, \
                mock.patch.object(api, "check_station_inventory"), \
                mock.patch.object(api, "reconcile_station_ids_with_database"):
            outcome = CliRunner().invoke(fetch_river_data, ["-c", MOCK_CONFIG])
        assert outcome.exit_code == api.EXIT_PARTIAL, outcome.output
        assert "Jowhar" in outcome.output
        insert.assert_called_once()


# --------------------------------------------------------------------------- #
# Identity check
# --------------------------------------------------------------------------- #
class TestStationNameVerification:
    def test_mismatched_station_name_is_rejected(self):
        with pytest.raises(StationNameMismatch, match="Bulo Burti"):
            parse_chart_response(JOWHAR, station_id=5, expected_station_name="Bulo Burti")

    def test_name_match_ignores_case_and_padding(self):
        assert parse_chart_response(JOWHAR, 6, " jowhar ").station_name == " jowhar "

    def test_mismatch_stores_nothing_for_that_station(self, config, post):
        post.by_id[6] = graph_for(5)  # id 6 answers as Bulo Burti
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)

        assert _outcomes(result)["Jowhar"].status == api.STATUS_FAILED
        assert "StationNameMismatch" in _outcomes(result)["Jowhar"].detail
        assert not [lvl for lvl in result.levels if lvl.location_name == "Jowhar"]
        assert result.exit_code() == api.EXIT_PARTIAL

    def test_missing_station_name_is_malformed(self):
        data = copy.deepcopy(JOWHAR)
        del data["otherDetails"]
        with pytest.raises(MalformedChartResponse):
            parse_chart_response(data, 6, "Jowhar")


# --------------------------------------------------------------------------- #
# Null readings: stored as NULL, counted as "no reading upstream", not as failure
# --------------------------------------------------------------------------- #
class TestNullReadings:
    def test_null_reading_on_expected_date(self, config, post):
        data = graph_for(6)
        for entry in data["gaugeReadingList"]:
            if entry["dateOfReadingStr"] in ("07-12-2026", "05-12-2026"):
                entry["readingValue"] = None
        post.by_id[6] = data

        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)
        jowhar = _outcomes(result)["Jowhar"]

        assert jowhar.status == api.STATUS_NO_READING
        assert jowhar.null_readings == 2
        stored = {lvl.date: lvl.level_m for lvl in result.levels if lvl.location_name == "Jowhar"}
        assert stored[CAPTURE_DATE] is None and stored[date(2026, 12, 5)] is None
        assert result.count(api.STATUS_FAILED) == 0
        assert result.exit_code() == api.EXIT_PARTIAL
        assert "1 upstream reported no reading" in result.summary()

    def test_placeholder_values_parse_as_null(self):
        data = copy.deepcopy(JOWHAR)
        data["gaugeReadingList"][-1]["readingValue"] = "---"
        data["gaugeReadingList"][-2]["readingValue"] = ""
        readings = parse_chart_response(data, 6, "Jowhar")
        assert readings.current_year[CAPTURE_DATE] is None
        assert readings.current_year[date(2026, 12, 6)] is None

    def test_null_on_a_non_prediction_station_does_not_fail_the_run(self, config, post):
        data = graph_for(17)
        data["gaugeReadingList"][-1]["readingValue"] = None
        post.by_id[17] = data
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)
        assert _outcomes(result)["Bardheere"].status == api.STATUS_NO_READING
        assert result.exit_code() == api.EXIT_COMPLETE


# --------------------------------------------------------------------------- #
# Failures and exit status
# --------------------------------------------------------------------------- #
class TestStationFailures:
    def test_one_prediction_station_failing_is_partial(self, config, post):
        post.by_id[6] = requests.exceptions.Timeout("read timed out")
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)

        assert _outcomes(result)["Jowhar"].status == api.STATUS_FAILED
        assert "timed out" in _outcomes(result)["Jowhar"].detail
        assert {lvl.location_name for lvl in result.levels} == set(INVENTORY.values()) - {"Jowhar"}
        assert result.exit_code() == api.EXIT_PARTIAL

    def test_non_prediction_station_failing_keeps_the_run_complete(self, config, post):
        post.by_id[3] = _response(status=500)  # Bualle
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)
        assert _outcomes(result)["Bualle"].status == api.STATUS_FAILED
        assert result.exit_code() == api.EXIT_COMPLETE

    def test_everything_failing_is_exit_one(self, config, post):
        for sid in INVENTORY:
            post.by_id[sid] = requests.exceptions.ConnectionError("no route")
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)
        assert result.levels == []
        assert result.exit_code() == api.EXIT_NOTHING

    def test_station_absent_from_upstream_response_is_missing(self, config, post):
        data = graph_for(4)
        data["gaugeReadingList"] = [e for e in data["gaugeReadingList"] if e["dateOfReadingStr"] != "07-12-2026"]
        post.by_id[4] = data
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)
        assert _outcomes(result)["Belet Weyne"].status == api.STATUS_MISSING
        assert result.exit_code() == api.EXIT_PARTIAL

    def test_malformed_json_is_a_failure(self, config, post):
        post.by_id[2] = _response(payload=None, text="<html>maintenance</html>")
        result = api.fetch_latest_river_data(config, expected_date=CAPTURE_DATE)
        assert "MalformedChartResponse" in _outcomes(result)["Dollow"].detail
        assert result.exit_code() == api.EXIT_PARTIAL

    def test_request_timeout_is_a_chart_api_error(self):
        with mock.patch.object(chart_api.requests, "post", side_effect=requests.exceptions.Timeout()):
            with pytest.raises(ChartApiError, match="timed out"):
                chart_api.fetch_station_readings("https://example.invalid/graph", 6, "Jowhar", timeout=1)


# --------------------------------------------------------------------------- #
# Parser structure: empty lists, missing/short previous year, leap day
# --------------------------------------------------------------------------- #
class TestChartParser:
    def test_empty_gauge_reading_list(self):
        data = copy.deepcopy(JOWHAR)
        data["gaugeReadingList"] = []
        readings = parse_chart_response(data, 6, "Jowhar")
        assert readings.current_year == {}
        assert readings.previous_year  # still usable

    def test_missing_current_year_list_is_malformed(self):
        data = copy.deepcopy(JOWHAR)
        del data["gaugeReadingList"]
        with pytest.raises(MalformedChartResponse):
            parse_chart_response(data, 6, "Jowhar")

    def test_missing_previous_year_is_optional(self):
        data = copy.deepcopy(JOWHAR)
        del data["previous_year"]
        readings = parse_chart_response(data, 6, "Jowhar")
        assert readings.previous_year == {}
        assert len(readings.current_year) == unique_days(JOWHAR)

    def test_short_previous_year_hides_no_current_year_reading(self):
        readings = parse_chart_response(BARDHEERE, 17, "Bardheere")
        assert len(readings.previous_year) < 365
        assert len(readings.current_year) == unique_days(BARDHEERE)

    def test_csv_frame_keeps_every_current_year_day_with_a_short_previous_year(self, config):
        with mock.patch.object(chart_api.requests, "post", return_value=_response(BARDHEERE)):
            frame = api.fetch_river_data_from_chart_api(config, "Bardheere")
        current = frame.dropna(subset=["readingvalue"])
        assert len(current) == unique_days(BARDHEERE)
        assert list(frame.columns) == api.CHART_CSV_COLUMNS

    def test_leap_day_is_kept_by_its_real_date(self):
        data = copy.deepcopy(JOWHAR)
        data["gaugeReadingList"] = [dict(JOWHAR["gaugeReadingList"][0], dateOfReadingStr="01-03-2025", readingValue="3.00")]
        data["previous_year"]["gaugeReadingList"] = {
            "29-02-2024": dict(JOWHAR["gaugeReadingList"][0], dateOfReadingStr="29-02-2024", readingValue="2.50"),
        }
        readings = parse_chart_response(data, 6, "Jowhar")
        assert readings.merged()[date(2024, 2, 29)] == pytest.approx(2.50)

    def test_current_year_takes_precedence_on_a_repeated_date(self):
        data = copy.deepcopy(JOWHAR)
        day = data["gaugeReadingList"][-1]["dateOfReadingStr"]
        data["previous_year"]["gaugeReadingList"][day] = dict(data["gaugeReadingList"][-1], readingValue="9.99")
        assert parse_chart_response(data, 6, "Jowhar").merged()[CAPTURE_DATE] == pytest.approx(2.10)

    def test_repeated_current_year_date_keeps_the_latest_reading_and_ignores_a_later_null(self):
        data = copy.deepcopy(JOWHAR)
        last = data["gaugeReadingList"][-1]
        data["gaugeReadingList"] += [dict(last, readingValue="2.40"), dict(last, readingValue=None)]
        assert parse_chart_response(data, 6, "Jowhar").current_year[CAPTURE_DATE] == pytest.approx(2.40)

    def test_unparsable_entry_is_skipped_not_fatal(self):
        data = copy.deepcopy(JOWHAR)
        data["gaugeReadingList"][0]["dateOfReadingStr"] = "not-a-date"
        readings = parse_chart_response(data, 6, "Jowhar")
        assert readings.skipped_entries == 1

    def test_backfill_wrapper_uses_the_shared_parser(self, config):
        import importlib.util

        path = Path(__file__).resolve().parents[3] / "scripts" / "backfill" / "fill_river_data_gaps.py"
        spec = importlib.util.spec_from_file_location("fill_river_data_gaps", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        data = copy.deepcopy(JOWHAR)
        data["gaugeReadingList"][-1]["readingValue"] = None
        with mock.patch.object(chart_api.requests, "post", return_value=_response(data)):
            readings = module.fetch_from_chart_api(config, "Jowhar", date(2026, 12, 1), CAPTURE_DATE)
        assert CAPTURE_DATE not in readings  # nulls are not insertable
        assert readings[date(2026, 12, 6)] == pytest.approx(2.18)


# --------------------------------------------------------------------------- #
# Reconciliation against static metadata and the database
# --------------------------------------------------------------------------- #
class TestReconciliation:
    def test_live_thresholds_match_station_metadata(self, config):
        station = next(s for s in api.get_river_stations_static(config) if s.name == "Jowhar")
        assert api.report_threshold_divergence(station, parse_chart_response(JOWHAR, 6, "Jowhar")) == []

    def test_threshold_divergence_is_reported(self, config):
        data = copy.deepcopy(JOWHAR)
        data["indicator"]["highRiskLevelVal"] = "5.75"
        station = next(s for s in api.get_river_stations_static(config) if s.name == "Jowhar")
        messages = api.report_threshold_divergence(station, parse_chart_response(data, 6, "Jowhar"))
        assert len(messages) == 1 and "high" in messages[0]

    def test_station_id_divergence_with_database(self):
        csv_ids = {"Jowhar": 6, "Luuq": 1, "Dollow": 2}
        assert api.diff_station_ids(csv_ids, dict(csv_ids)) == []
        messages = api.diff_station_ids(csv_ids, {"Jowhar": 7, "Luuq": 1})
        assert len(messages) == 2
        assert any("Jowhar" in m and "7" in m for m in messages)
        assert any("Dollow" in m for m in messages)


# --------------------------------------------------------------------------- #
# HTML levels page: inventory discovery only
# --------------------------------------------------------------------------- #
class TestInventoryDiscovery:
    def test_nine_row_table_parses_eight_stations_and_rejects_the_footnote(self):
        upstream = api.parse_levels_page_inventory(LEVELS_HTML)
        assert len(upstream) == 8
        assert upstream[79] == "Deefow"
        assert upstream[6] == "Jowhar"
        assert not any("Bridge" in name for name in upstream.values())

    def test_new_station_inserted_above_jowhar_is_reported(self, config):
        with mock.patch.object(api.requests, "get", return_value=_response(text=LEVELS_HTML, payload={})) as get:
            report = api.check_station_inventory(config)
        assert get.call_args.kwargs["timeout"]
        assert "verify" not in get.call_args.kwargs
        assert report.new == {79: "Deefow"}
        assert report.renamed == {} and report.vanished == {}

    def test_renamed_and_vanished_stations_are_reported(self):
        upstream = api.parse_levels_page_inventory(LEVELS_HTML)
        upstream[6] = "Jowhar Town"
        del upstream[3]
        report = api.diff_station_inventory(dict(INVENTORY), upstream)
        assert report.renamed == {6: ("Jowhar", "Jowhar Town")}
        assert report.vanished == {3: "Bualle"}
        assert report.new == {79: "Deefow"}

    def test_unreadable_page_is_reported_and_does_not_raise(self, config):
        with mock.patch.object(api.requests, "get", side_effect=requests.exceptions.ConnectionError("down")):
            assert api.check_station_inventory(config) is None

    def test_page_never_feeds_stored_readings(self):
        # Regression guard for the positional scrape: the module no longer truncates or matches rows.
        source = Path(api.__file__).read_text()
        assert "head(7)" not in source
        assert "_get_new_river_levels" not in source
        assert "verify=False" not in source
