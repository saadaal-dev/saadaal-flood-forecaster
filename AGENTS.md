# AGENTS.md — instructions for AI coding assistants

SAADAAL Flood Forecaster is the flood (and, in `drought-prediction/`, drought) early-warning backend for Somalia,
built for Shaqodoon. A daily pipeline ingests weather and river-level data, predicts river levels per station with
ML models, classifies flood risk against thresholds and emails alerts. People act on these alerts: correctness and
safety matter more than speed.

Read this file, then [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/README.md](docs/README.md) before changing code.

## ⚠️ Production safety (read first)

| Rule | What it means for you |
|------|-----------------------|
| One VM, and it is production | There is no staging server. Anything run against the server or its database affects real alerts. |
| Never edit on the server by hand | No manual edits, hotfixes, `pip install` or cron changes on the VM. All changes go through a pull request. |
| Test locally first | Use the local PostgreSQL from `docker-compose.yml` and unit tests. Never point a local run at the production DB to "try something". |
| Read-only DB access by default | Only `SELECT`. Do not run `INSERT`/`UPDATE`/`DELETE`/DDL, `sql/*.sql` scripts, `scripts/maintenance/*` or `scripts/backfill/*` against production. |
| DB changes need the owner's approval | Every schema change, migration, cleanup or backfill on production needs the owner's explicit manual approval, with the exact SQL/command and a rollback plan in the PR. |
| Releases need the owner's approval | Deployment is manual (`.github/workflows/deploy-caprover.yml`, `workflow_dispatch` + `production` environment). Never trigger it, and never merge to `main` on the owner's behalf. |
| Never commit secrets | `.env` is local only; use `.env.example` for new variable names (no values). CI runs `detect-secrets` against `.secrets.baseline`. Do not print or paste secret values. |
| TLS verification stays on | Never add `verify=False` or disable certificate checks. Existing bypasses in `data_ingestion/openmeteo/common.py` and `data_ingestion/swalim/river_level_api.py` are tracked as backlog item `SEC-001` (P0) to be removed, not copied. |
| Alerts send real email | `flood-cli alert` can email real recipients when full-risk rows exist. Do not run it with real Mailjet keys. |

When a task seems to require any of the above, stop and ask the human instead.

## Repository layout

| Path | Contents |
|------|----------|
| `src/flood_forecaster/data_ingestion/` | `openmeteo/` (weather), `swalim/` (river levels: SWALIM API, CSV exports), `load.py` |
| `src/flood_forecaster/data_model/` | SQLAlchemy ORM + Pandera models (river level, stations, weather, sensor readings) |
| `src/flood_forecaster/ml_model/` | Preprocessing, registry, training, evaluation, inference; model types `Prophet001`, `RandomForestRegressor001`, `XGBoost001`; design in `DESIGN.md` |
| `src/flood_forecaster/risk_assessment/` | Threshold-based risk levels for predictions |
| `src/flood_forecaster/alert_module/` | Selects full-risk predictions, sends Mailjet email (`alert_template.html`) |
| `src/flood_forecaster/utils/` | `configuration.py`, `database_helper.py`, `geo.py`, `logging_config.py` (logging + Sentry) |
| `src/flood_forecaster_cli/` | Click CLI `flood-cli` (`main.py`, `commands/`) |
| `src/tests/` | `unit/`, `integration/`, `conftest.py`, `mock_config.ini` |
| `config/config.ini` | Runtime configuration (data paths, DB name/user/port, stations, model lags, thresholds, Mailjet) |
| `sql/` | PostgreSQL bootstrap, indexes, views, migrations, dedup scripts |
| `scripts/` | Daily orchestrator `amadeus_saadaal_flood_forecaster_resilient.sh` + `ops/`, `backfill/`, `diagnostics/`, `maintenance/`, `legacy/` ([scripts/README.md](scripts/README.md)) |
| `models/` | Trained model artifacts (one per station and horizon) |
| `data/` | `static/` station metadata, `interim/` training data, `raw/` samples |
| `drought-prediction/` | Separate package (own `pyproject.toml`): drought CDI analysis and notebooks |
| `docs/` | Architecture, component guides, backlog, studies — index in [docs/README.md](docs/README.md) |
| `Dockerfile`, `docker-entrypoint.sh`, `captain-definition`, `amadeus_saadaal_flood_forecaster_cron` | Container image, CapRover deployment, production cron schedule |
| `legacy/`, `_archive/` | Obsolete code; do not extend |

## Pipeline and data sources

Daily (cron → `scripts/amadeus_saadaal_flood_forecaster_resilient.sh`), production runs **inference only**:

1. `flood-cli data-ingestion fetch-river-data` — river levels from FAO SWALIM.
2. `flood-cli data-ingestion fetch-openmeteo historical` and `... forecast` — weather from Open-Meteo.
3. `flood-cli ml infer -f 7 -m Prophet_001 -o database <STATION>` per station.
4. `flood-cli risk-assessment` — threshold classification.
5. `flood-cli alert` — Mailjet email for full-risk predictions.

Optional field-sensor rainfall comes from `public.sensor_readings`, owned by the Shaqodoon application and **read-only**
for this project. Details: [docs/components/data-ingestion.md](docs/components/data-ingestion.md),
[docs/components/ml-pipeline.md](docs/components/ml-pipeline.md), [docs/high-level-design.md](docs/high-level-design.md).
All CLI commands: [docs/components/configuration-and-cli.md](docs/components/configuration-and-cli.md).

## Set up, run, test

Python 3.12, [uv](https://docs.astral.sh/uv/). From the repo root:

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e ".[dev]"        # package + dev tools (pytest, flake8, tox, detect-secrets, ...)
cp .env.example .env              # fill DB_HOST=localhost and a local POSTGRES_PASSWORD; no real keys
flood-cli --help
```

Tests (`pyproject.toml` excludes `integration` and `integration_db` marks by default):

```bash
uv run pytest                                  # unit tests (src/)
uv run pytest src/tests/unit/test_geo.py       # one file
docker compose up -d                           # local PostgreSQL 15 with sql/database_bootstrap.sql
export POSTGRES_PASSWORD=testpassword          # matches docker-compose.yml default
uv run pytest -m integration_db                # needs local DB
uv run pytest -m integration                   # needs network (Open-Meteo, SWALIM) + local DB
```

The same checks CI runs (`.github/workflows/pr-basic-testing.yml`):

```bash
tox -p -e linting,yaml,detect-secrets   # flake8 (syntax/undefined-name errors), yamllint on workflows, secrets scan
tox -e test-unit                        # pytest src/tests/unit -v
```

Note: CI's `test-unit` runs `src/tests/unit` only; plain `pytest` also collects `src/flood_forecaster/ml_model/test_*.py`.

## Coding conventions

- PEP 8; flake8 config in `.flake8` (max line length 150, complexity 14). Keep changes small and in the existing style.
- Use `logging` (configured in `utils/logging_config.py`, forwarded to Sentry), never `print()` in `src/`.
- Read settings through `utils/configuration.py` / `config/config.ini`; secrets and `DB_HOST` only from the environment.
- Use SQLAlchemy / parameterized queries; never build SQL from untrusted strings.
- New behaviour gets a unit test in `src/tests/unit/`; mark network tests `@pytest.mark.integration` and DB tests
  `@pytest.mark.integration_db`.
- Schema changes ship as a new file in `sql/` plus updated `docs/components/database.md`.
- Update the relevant `docs/components/*.md` in the same PR. Markdown filenames are lowercase kebab-case.
- Commit messages: `[fix|doc|refactor] <BACKLOG-ID>: <what changed>`, e.g. `[fix] DATA-005: enforce historical river-level uniqueness`.

## Backlog

The canonical task list is [docs/improvement-backlog.md](docs/improvement-backlog.md): stable IDs (`SEC-001`,
`DATA-004`, `RISK-002`, ...), priority P0–P3, status, evidence and a **Done when** checklist per item. Work on one item
at a time; an item is done only when every "Done when" box is verified with evidence (tests, logs, screenshots) in the
PR. Evidence from research sessions lives in `docs/studies/`.
