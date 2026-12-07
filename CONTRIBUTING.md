## Contributing to saadaal-flood-forecaster

Thank you for contributing to Saadaal Flood Forecaster, the flood and drought early-warning system for Somalia built
with Shaqodoon. Communities act on its alerts, so we value small, tested, well-explained changes.

Using an AI coding assistant? Point it at [AGENTS.md](AGENTS.md) first; the same rules apply to you and to it.

### Production rules (non-negotiable)

| Rule | Why |
|------|-----|
| There is only one VM and it is production | No staging server exists; mistakes reach real alerts. |
| Never edit on the server by hand | Every change goes through a pull request and review. |
| Test locally first | Use the local PostgreSQL (`docker compose up -d`) and the unit tests. |
| Read-only DB access by default | Only `SELECT` on any shared database; never run `sql/`, `scripts/maintenance/` or `scripts/backfill/` against production. |
| Every DB change needs the owner's manual approval | Put the exact SQL/command and a rollback plan in the PR. |
| Every release needs the owner's manual approval | Deployment (`.github/workflows/deploy-caprover.yml`) is run only by the owner. |
| Never commit secrets | `.env` stays local; add new variable names (no values) to `.env.example`. CI scans with `detect-secrets`. |
| TLS verification must stay on | Never add `verify=False`; removing the existing bypasses is backlog item `SEC-001`. |
| `flood-cli alert` sends real email | Do not run it with real Mailjet keys. |

### 1. Set up

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), Git, Docker (for the local database).

```bash
git clone https://github.com/<your-fork>/saadaal-flood-forecaster.git   # fork first on GitHub
cd saadaal-flood-forecaster
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e ".[dev]"
cp .env.example .env          # DB_HOST=localhost, a local POSTGRES_PASSWORD, no real API keys
flood-cli --help
```

Alternative: `bash install.sh` (see [README.md](README.md#-install-the-cli)). Local database:
`docker compose up -d` starts PostgreSQL 15 and loads `sql/database_bootstrap.sql`.

### 2. Pick a backlog item

1. Open [docs/improvement-backlog.md](docs/improvement-backlog.md) and choose one `Open` item, highest priority first
   (P0 > P1 > P2 > P3), that fits your skills.
2. Check its **Evidence** is still current in the code.
3. Tell the team which item you take (one item per pair), and open an issue or draft PR that names its stable ID
   (e.g. `DATA-004`).

Bugs and ideas not in the backlog: [open an issue](https://github.com/saadaal-dev/saadaal-flood-forecaster/issues).
The [GitHub project board](https://github.com/orgs/saadaal-dev/projects/1) is also used for tracking.

### 3. Branch, commit, pull request

- Branch from `main`: `feature/<short-name>`, `bugfix/<short-name>` or `doc/<short-name>`.
- Commit messages: `[fix|doc|refactor] <BACKLOG-ID>: <what changed>`, mentioning the main module affected,
  e.g. `[fix] DATA-005: enforce historical river-level uniqueness`.
- Keep one backlog item per PR; update the matching `docs/components/*.md` in the same PR.
- Open a [Pull Request](https://github.com/saadaal-dev/saadaal-flood-forecaster/compare) to `main` and fill in the
  template (`.github/pull_request_template.md`): what the feature/issue is, description of changes, how you tested it,
  relevant logs or outputs, other dependencies.
- `@saadaal-dev/1a-team` is requested for review automatically (`.github/CODEOWNERS`). Only maintainers merge.

### 4. Tests and CI checks

Run before every push:

```bash
uv run pytest                            # unit tests (integration marks excluded by default)
tox -p -e linting,yaml,detect-secrets    # flake8, yamllint on workflows, secrets scan
tox -e test-unit                         # unit tests exactly as CI runs them
```

Optional, when your change touches the DB or external APIs:

```bash
docker compose up -d && export POSTGRES_PASSWORD=testpassword
uv run pytest -m integration_db          # local PostgreSQL
uv run pytest -m integration             # Open-Meteo / SWALIM network + local PostgreSQL
```

CI (`.github/workflows/pr-basic-testing.yml`) runs the lint job, then the unit tests, on PRs that touch `src/`,
`config/`, `requirements.txt`, `pyproject.toml` or `.github/workflows/`. Docs-only PRs do not trigger CI.

New behaviour needs a unit test in `src/tests/unit/`. Network tests use `@pytest.mark.integration`, DB tests
`@pytest.mark.integration_db`.

### 5. Definition of done

A backlog item is done only when:

- [ ] Every **Done when** checkbox of the item is met, with evidence in the PR (test names, command output, logs,
      screenshots).
- [ ] Unit tests and CI checks pass.
- [ ] Affected documentation is updated in the same PR.
- [ ] Any DB change or release step is written out and approved by the owner.
- [ ] The backlog item's status and Issue/PR link are updated; IDs are never deleted.

### 6. For non-developer contributors (functional pair)

You do not need to write code to help. Useful contributions:

- **Check requirements**: read a backlog item and its **Done when** list; is it clear, testable and what users need?
  Propose rewordings in a PR to `docs/improvement-backlog.md` or as an issue.
- **Review alerts and reports**: look at `src/flood_forecaster/alert_module/alert_template.html` and the risk levels in
  [docs/components/risk-and-alerts.md](docs/components/risk-and-alerts.md); is the message understandable to the people
  who receive it?
- **Verify evidence**: on a PR, confirm each "Done when" point has proof, and leave a review comment if not.
- **Improve documentation**: fix unclear steps in `README.md` or `docs/`. You can edit Markdown directly in the GitHub
  web editor, which opens a PR for you.

Never ask for or share production passwords, keys or database access; a developer or the owner can run read-only checks
for you.

### Documentation filenames and links

- Use lowercase kebab-case for Markdown filenames, for example `improvement-backlog.md`.
- Keep conventional repository-level names such as `README.md`, `CONTRIBUTING.md`, `AGENTS.md` and `LICENSE` unchanged.
- Rename a document and update every incoming link in the same pull request.
- Preserve exact filename casing in links so they work on case-sensitive filesystems.
- For case-only renames on case-insensitive systems, rename through a temporary filename so Git records the change.

### Style guides

Code guidelines are in the [README.md](README.md#-code-guidelines--validation): PEP 8, flake8 (`.flake8`), `logging`
instead of `print()`, settings via `config/config.ini`. More in [AGENTS.md](AGENTS.md#coding-conventions).

## Useful links

- [Documentation index](docs/README.md)
- [Improvement backlog](docs/improvement-backlog.md)
- [Wiki](https://github.com/saadaal-dev/saadaal-flood-forecaster/wiki) (unverified: may be outdated)
