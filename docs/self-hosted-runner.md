# Scheduled ingest on a self-hosted runner

`.github/workflows/scheduled-ingest.yml` needs three things that cannot be
created from this repository. Until all three exist, the workflow file is inert
— which is deliberate: its `schedule:` trigger also ships commented out, so
pushing this repo cannot silently start writing production on a timer.

Why self-hosted at all: GitHub-hosted runners live on the public internet and
cannot reach `hydcrpmysqlprd23`. Everything else the fetcher talks to (the
GitHub API, `lava.infra.foundries.io`) is public, so only the database write
needs to be inside the network. Nothing about this requires exposing the
database publicly.

## 1. Push the repository

The repo currently has no git remote, so no workflow of any kind can run.

```bash
git remote add origin git@github.com:<org>/<repo>.git
git push -u origin master
```

`.env`, `data/*.sqlite3`, `output/`, and `queries/` are git-ignored. Confirm
with `git status --short` before the first push that no credential file is
staged.

## 2. Register a runner with the labels the workflow asks for

The job targets `runs-on: [self-hosted, linux, apt]`. All three labels must be
present on a runner on a host that can reach the database.

Requirements on that host:

| Need | Why |
|---|---|
| Python 3.8 or newer, with `venv` | The fetcher is developed against 3.8; the workflow builds its own venv per run |
| Outbound 443 to `github.com`, `api.github.com`, `objects.githubusercontent.com` | Runner registration, job polling, workflow-run metadata and Actions artifact download |
| Outbound 443 to `pypi.org` and `files.pythonhosted.org` | `pip install -r requirements.txt`; pre-seed a wheelhouse instead if PyPI is blocked |
| Outbound 443 to `lava.infra.foundries.io` | LAVA XML-RPC metadata and Qt log download |
| Outbound to `DB_HOST:DB_PORT` | The only reason this runner must be internal |
| ~2 GB free disk | A run directory with `report.html` plus the venv |

### Option A — a VM or bare host

```bash
mkdir -p ~/actions-runner && cd ~/actions-runner
curl -o runner.tar.gz -L https://github.com/actions/runner/releases/latest/download/actions-runner-linux-x64.tar.gz
tar xzf runner.tar.gz
./config.sh --url https://github.com/<org>/<repo> --token <registration-token> \
            --labels self-hosted,linux,apt --name qli-ingest-runner --unattended
sudo ./svc.sh install && sudo ./svc.sh start
```

The registration token comes from **Settings → Actions → Runners → New
self-hosted runner** and expires in an hour.

A self-hosted runner executes whatever a workflow in this repository says, so
restrict who can push to the default branch, and prefer a dedicated host over
one that holds anything else sensitive.

### Option B — actions-runner-controller in the existing `apt` namespace

The dashboard already runs in the `apt` namespace, and its secret
`qli-dashboard-secrets` already holds `DB_HOST`, `DB_USER`, and `DB_PASSWORD`.
A runner pod there can take the database configuration straight from it, so
those three values never need to be copied into repository secrets:

```yaml
spec:
  template:
    spec:
      labels: [self-hosted, linux, apt]
      envFrom:
        - secretRef:
            name: qli-dashboard-secrets
```

The workflow's env block reads `secrets.DB_*` and would overwrite those with
empty strings if the repository secrets are unset. If you go this route, delete
the five `DB_*` lines from the job's `env:` block so the pod's own environment
is what the fetcher sees, and drop `DB_HOST`/`DB_USER`/`DB_PASSWORD` from the
credential-check step's list.

## 3. Set the repository secrets

**Settings → Secrets and variables → Actions → New repository secret.** Values
are the ones already in local `.env`; read them from there rather than retyping
from memory, and do not echo them into a terminal that logs.

| Secret | Source in `.env` | Notes |
|---|---|---|
| `QLI_GITHUB_TOKEN` | `GITHUB_TOKEN` | **Not** the automatic job token. See below |
| `LAVA_USERNAME` | `LAVA_USERNAME` | |
| `LAVA_TOKEN` | `LAVA_TOKEN` | |
| `DB_HOST` | `DB_HOST` | Skip under option B |
| `DB_PORT` | `DB_PORT` | Skip under option B |
| `DB_USER` | `DB_USER` | Skip under option B |
| `DB_PASSWORD` | `DB_PASSWORD` | Skip under option B |
| `DB_NAME` | `DB_NAME` | Skip under option B |

Why a PAT and not `secrets.GITHUB_TOKEN`: the automatic job token is scoped to
the repository running the workflow. The fetcher downloads Actions artifacts
from `qualcomm-linux/meta-qcom`, which is a different repository, and artifact
download requires authentication with Actions read access *there* even though
the repository is public. A classic PAT with `repo`, or a fine-grained token
granted `Actions: read` on `qualcomm-linux/meta-qcom`, is what works.
`GITHUB_AUTH_MODE=gh` is not usable on a runner: it depends on an interactive
`gh auth login` session.

## Using it

- **Backfill a range:** Actions → *QLI scheduled ingest* → **Run workflow**,
  fill `start_date` and `end_date`. Leave `sync_tracking` at `scheduled` for a
  genuine catch-up; set it to `manual` for an exploratory re-run, which writes
  `sync_progress` instead and leaves `sync_log` alone.
- **Blank dates** mean yesterday through today in Asia/Kolkata — a workflow that
  starts late on one IST day only finishes inside the next day's window.
- **Every run uploads `output/`** as an artifact: `execution.log`,
  `manifest.json`, `report.html`, and `failed_corrupted_workflows.jsonl` when
  there was anything to report. Kept 30 days.
- **The schedule is off.** Uncomment the `schedule:` block as its own commit
  once the local MySQL runs look right. Cron in Actions is UTC; the comment
  beside it carries the IST arithmetic.
- **Runs are serialised** by `concurrency: qli-ingest` and never cancelled
  mid-flight. Keep it that way: two concurrent writers duplicate API spend and
  interleave `sync_log` rows, which is what the dashboard scheduler's own
  singleton deployment exists to prevent.

## If a run fails

| Symptom | Likely cause |
|---|---|
| `Missing repository secrets: ...` | Step 3 incomplete, or option B still has the `DB_*` env lines |
| `Could not connect to MySQL` within ~10 s | Runner is outside the network, or `DB_HOST`/`DB_PORT` wrong. The connect timeout is 10 s by design, so this fails fast instead of hanging |
| `Required MySQL tables missing: ...` | Pointed at the wrong database; check `DB_NAME` |
| `N0` reports `known_issue_url: absent - column skipped` | Expected, not an error. Production has no such column and the workflow does not pass `--allow-schema-migration` |
| `run tracking disabled (sync_log)` warning, ingest otherwise clean | Tracking could not write. Observability only — the ingested data is unaffected |
| HTTP 404/403 downloading a summary artifact | `QLI_GITHUB_TOKEN` lacks Actions read on `qualcomm-linux/meta-qcom`, or has expired |
| Job queued forever | No runner carries all three of `self-hosted`, `linux`, `apt` |
