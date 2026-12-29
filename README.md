<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/tosun-si/duckless/main/assets/brand/duckless-stacked-dark.svg">
    <img alt="DuckLess" src="https://raw.githubusercontent.com/tosun-si/duckless/main/assets/brand/duckless-stacked-light.svg" width="300">
  </picture>
</p>

<p align="center">
  <a href="https://pypi.org/project/duckless/"><img alt="PyPI" src="https://img.shields.io/pypi/v/duckless?color=F7B32B&labelColor=13233A"></a>
  <a href="https://tosun-si.github.io/duckless/"><img alt="Docs" src="https://img.shields.io/badge/docs-tosun--si.github.io%2Fduckless-F7B32B?labelColor=13233A"></a>
  <a href="https://github.com/tosun-si/duckless/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache--2.0-F7B32B?labelColor=13233A"></a>
</p>

<p align="center">
  <b><a href="https://tosun-si.github.io/duckless/">Documentation</a></b> ·
  <a href="https://tosun-si.github.io/duckless/start/quickstart/">Quickstart</a> ·
  <a href="https://tosun-si.github.io/duckless/examples/">Examples</a> ·
  <a href="https://tosun-si.github.io/duckless/benchmarks/">Benchmarks</a> ·
  <a href="https://github.com/tosun-si/duckless/releases">Releases</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

Serverless DuckDB on GCP. Submit SQL or your own code; DuckLess runs it **in your project**
on a right-sized machine (Cloud Batch VM with local SSD for spill, or Cloud Run Jobs for small
jobs), reads and writes GCS with the job's own credentials (no HMAC keys), then tears it down.
Nothing runs between jobs. Jobs read Parquet, CSV, JSON, Excel and
[BigQuery tables](https://tosun-si.github.io/duckless/guides/bigquery/), and
[write BigQuery tables](https://tosun-si.github.io/duckless/guides/bigquery-writes/); optional
[DuckLake](https://tosun-si.github.io/duckless/guides/ducklake/) tables on a Cloud SQL catalog, and
[Agent Skills](https://tosun-si.github.io/duckless/guides/agent-skills/) for coding agents.
Each ended job shows [what it cost](https://tosun-si.github.io/duckless/reference/cli/#duckless-status-job-id)
at list prices, and `-m auto` [sizes a job](https://tosun-si.github.io/duckless/guides/machines/#let-the-previous-runs-decide---machine-auto)
from the memory its previous runs used.

> Status: v0.11, young and tested on real projects. Changes are listed in the
> [GitHub Releases](https://github.com/tosun-si/duckless/releases); the
> [benchmarks](https://tosun-si.github.io/duckless/benchmarks/) have the measurements behind the design.

## Quick start

```bash
uv tool install duckless                     # or: pip install duckless

duckless init --project my-project --region europe-west1
# prints the lines to put in .envrc (DUCKLESS_PROJECT, DUCKLESS_BUCKET, DUCKLESS_SA, DUCKLESS_IMAGE)

duckless preflight --machine n2-highmem-32 --spot
duckless run job.sql --machine n2-highmem-32 --spot
duckless run job.sql --machine auto          # sized from the job's previous runs
duckless run prepare.sql my_project.jobs.score publish.sql --code src   # stages, a Python module
duckless run daily.sql --partitions 'gs://raw/events/date=*' --workers 8   # once per partition
duckless run monthly.sql --partitions 'gs://raw/orders/month=*' --reduce summary.sql   # then once over all
duckless retry <job-id>                      # run the failed partitions again
duckless exec --image <your-image> --machine n2-highmem-16 -- dbt build
duckless status <job-id>                     # state, metrics, cost
duckless list                                # recent jobs and what they cost
duckless logs <job-id> --follow
duckless result <job-id>
duckless destroy --project my-project       # removes what init created
```

**`duckless init` is optional.** It applies the Terraform module shipped with each release
([`duckless/terraform`](duckless/terraform/)) through Infrastructure Manager: handy to start in five
minutes. Teams that keep their infrastructure as code call the same module from their own Terraform
and CI/CD instead, with their deployment identity, and never run `init`:

```hcl
module "duckless" {
  source           = "git::https://github.com/tosun-si/duckless.git//duckless/terraform?ref=v0.11.0"
  project_id       = "my-project"
  region           = "europe-west1"
  runner_image_tag = "0.11.0"
}
```

The CLI only reads the settings the module outputs (`envrc`), however they were created.

Full guide: [tosun-si.github.io/duckless](https://tosun-si.github.io/duckless/), from the
[quickstart](https://tosun-si.github.io/duckless/start/quickstart/) to the
[CLI reference](https://tosun-si.github.io/duckless/reference/cli/).

## Writing jobs

- **SQL** (`.sql`): `${VAR}` placeholders come from the job env (`DUCKLESS_BUCKET`, `--env K=V`).
- **Python** (`.py`): `from duckless_runtime import connect` gives a DuckDB connection with GCS auth,
  spill on local SSD, memory and threads sized to the VM.
- **Write to GCS in parallel**: `COPY … TO 'gs://…' (FORMAT parquet, PER_THREAD_OUTPUT, FILE_SIZE_BYTES '256MB')`
  is 7-8x faster than the single-writer default (~900 MB/s vs ~110 MB/s on 32 vCPU).
- **Vectorize Python logic**: a row-wise Python UDF runs at ~8k rows/s on one thread; use an
  Arrow UDF over numpy (`type="arrow"`) or SQL.

- **Read BigQuery**: `bigquery_scan('project.dataset.table', filter = '…')` in SQL,
  `read_bigquery(con, table, columns, where)` in Python; only the columns and rows asked for leave
  BigQuery (`duckless init --bigquery-dataset <dataset>` first).
- **Write BigQuery**: `to_bigquery(con, query, "project.dataset.table", mode=...)`: Parquet, a free
  load job, then `replace_partitions` (deletes whole partitions for free, bills only the new rows) or
  a `merge` that reads only the partitions it touches
  ([guide](https://tosun-si.github.io/duckless/guides/bigquery-writes/);
  `duckless init --bigquery-write-dataset <dataset>` first).
- **A job per partition**: `--partitions 'gs://raw/events/date=*'` runs the job once per
  partition, `--workers` machines at a time, each partition with its path in `${PARTITION}`; a
  failed partition does not stop the others, and `duckless retry` runs only the failed ones;
  `--reduce summary.sql` then runs once over every partition's output
  ([guide](https://tosun-si.github.io/duckless/guides/fan-out/)).
- **Python API**: `duckless.Client.from_env().run(...)`, `wait`, `cancel`, `logs`, to run jobs from
  scripts or notebooks ([guide](https://tosun-si.github.io/duckless/guides/python-api/)).
- **Airflow and Cloud Composer**: `pip install airflow-provider-duckless`, then `DuckLessRunOperator`,
  deferrable, on Airflow 2.10 and 3 ([guide](https://tosun-si.github.io/duckless/guides/airflow/)).

More in [Writing jobs](https://tosun-si.github.io/duckless/guides/writing-jobs/) and
[Machines, Spot and spill](https://tosun-si.github.io/duckless/guides/machines/).

## Examples

Runnable pipelines in [`examples/`](examples/), on data generated by the first one:

| Example | What it shows |
| --- | --- |
| [`01-daily-marts`](examples/01-daily-marts/) | raw Parquet to marts in plain SQL |
| [`02-ducklake-incremental`](examples/02-ducklake-incremental/) | CSV loads and late JSON corrections in a DuckLake table, time travel |
| [`03-raw-validation`](examples/03-raw-validation/) | validating a raw CSV against YAML rules: 100 million lines in about a minute |
| [`04-soda-contracts`](examples/04-soda-contracts/) | the same checks as a Soda v4 data contract, verified through DuckDB |
| [`05-bigquery-to-python`](examples/05-bigquery-to-python/) | a BigQuery table, scored by vectorized NumPy logic, written to GCS |

## Agent Skills

DuckLess ships a Claude Code plugin with five skills: `setup`, `writing-jobs`, `sizing`,
`troubleshooting` and `ducklake`. They carry what the docs and the CLI cannot decide for you
(which machine, why a job failed) and the rules measured while building DuckLess.

```bash
duckless skills install          # into this project: .claude/skills + .agents/skills (--user: your home)
```

Or as a Claude Code plugin, kept up to date from this repository:

```
/plugin marketplace add tosun-si/duckless
/plugin install duckless@duckless
```

## Layout

Hexagonal, kept light: a pure core, ports, adapters, and one wiring point.

| Path | What |
| --- | --- |
| `duckless/core/` | Pure rules, no I/O: machine types and local SSD counts, job spec and planning, quotas, preflight |
| `duckless/ports.py` | What the service needs from outside: `Executor`, `ArtifactStore`, `LogReader`, `QuotaReader`, `InfraBootstrap`, `InfraDeployer` (Protocols) |
| `duckless/service.py` | Operations shared by the CLI, the SDK and later the SaaS control plane: functions taking ports as arguments |
| `duckless/adapters/` | GCP implementations: Cloud Batch, Cloud Run Jobs, GCS, Cloud Logging, Compute quotas, Infrastructure Manager |
| `duckless/wiring.py` | Binds the service functions to the adapters (lazily) |
| `duckless/cli.py` | `duckless` command, a driving adapter |
| `runtime/` | Runner image (`duckless_runtime`), published as `ghcr.io/tosun-si/duckless-runner`: DuckDB with the `gcs`, `bigquery`, `ducklake`, `excel`, `avro` and `iceberg` extensions, the Cloud SQL Auth Proxy, tuned for the machine |
| `examples/` | Runnable pipelines, with the unit tests of their logic |
| `duckless/terraform/` | The Terraform module (callable from your own Terraform): APIs, work bucket, least-privilege runner service account, Artifact Registry remote repository proxying the runner image, optional DuckLake catalog and BigQuery access |
| `duckless/plugin/` | Claude Code plugin: the Agent Skills (`duckless/plugin/skills/`), listed by `.claude-plugin/marketplace.json` |
| `spike/` | The spike that validated the approach, kept as a record |

Dependency rule: `core` imports nothing else from DuckLess, `service` only `core` and `ports`,
and only `wiring` imports `adapters`.

## Contributing

Issues and pull requests are welcome: bug reports, real use cases, docs, code. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the setup, the conventions and how changes are tested.

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## License

DuckLess is open source under the [Apache License 2.0](LICENSE). You can use it, modify it and
ship it, commercially or not; keep the license and the notices.
