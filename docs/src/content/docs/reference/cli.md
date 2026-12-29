---
title: CLI
description: Every duckless command and option.
---

Every command accepts `--project` and `--region`, before or after its name. They default to
`DUCKLESS_PROJECT` and `DUCKLESS_REGION` (then `europe-west1`).

## Project setup

### `duckless init`

Deploys or upgrades DuckLess in a project with Infrastructure Manager and prints the
`.envrc` lines.

| Option | Default | |
| --- | --- | --- |
| `--data-bucket` | none | bucket jobs may read and write, repeatable |
| `--runner-tag` | the CLI version | runner image tag (`edge` for dev builds) |
| `--name` | `duckless` | prefix of the created resources |
| `--ducklake` / `--no-ducklake` | the deployment's (off for a new one) | DuckLake catalog on Cloud SQL, see [DuckLake tables](/duckless/guides/ducklake/) |
| `--network` | the deployment's (`default` for a new one) | VPC network of the jobs and of the catalog's private IP |
| `--bigquery-dataset` | the deployment's (none for a new one) | BigQuery dataset of the project jobs may read, repeatable, see [Reading BigQuery](/duckless/guides/bigquery/) |
| `--bigquery-jobs` / `--no-bigquery-jobs` | the deployment's (off for a new one) | let jobs run BigQuery queries (`bigquery_query`, `ATTACH`) |

### `duckless destroy`

Deletes what `init` created.

| Option | Default | |
| --- | --- | --- |
| `--name` | `duckless` | prefix given to `init` |
| `--force` | off | also delete a work bucket that still holds objects, and the DuckLake catalog |
| `--yes` | off | do not ask for confirmation (not enough when the installation has a DuckLake catalog) |
| `--confirm-name` | none | the installation name, to delete a DuckLake catalog without the typed prompt (scripts) |

`destroy` checks first and stops before deleting anything when the work bucket holds objects or a
DuckLake catalog exists, unless `--force`. It lists what it deletes; with a catalog, it asks you to
type the installation's name. Your data buckets and BigQuery datasets are never deleted. Teams that
apply the [Terraform module](/duckless/guides/infrastructure/#your-terraform) themselves remove it
with their own Terraform instead.

## Jobs

### `duckless run <source…>`

Runs `.sql` / `.py` files and Python modules (`my_project.jobs.daily`) on the runner image;
several run one after the other in one DuckDB session
([how](/duckless/guides/writing-jobs/#python-projects-and-several-stages)). Also takes:

| Option | Default | |
| --- | --- | --- |
| `--code` | none | local directory put on the job's Python path, like `PYTHONPATH` |
| `--image` | `$DUCKLESS_IMAGE` | runner image, e.g. one built `FROM` it with your project installed |

Once per partition ([how](/duckless/guides/fan-out/)):

| Option | Default | |
| --- | --- | --- |
| `--partitions` | none | `gs://bucket/path/key=*`: run once per matching directory, with its path in `${PARTITION}` |
| `--partition-values` | none | `FR,DE,IT`: run once per value instead |
| `--workers` | `8` | machines running partitions at a time, at most one per partition |
| `--partitions-per-task` | grouped: 4 tasks per worker when there are more partitions | partitions a task runs one after the other; `1` for long partitions |
| `--plan-only` | off | list the partitions and their tasks, submit nothing |
| `--reduce` | none | a source run once every partition has succeeded, reading their `${PARTITION_OUTPUT}` under `${PARTITIONS_OUTPUT}` ([how](/duckless/guides/fan-out/#reducing-the-partitions-outputs)); repeat it for several stages |
| `--reduce-machine` | the partitions' machine | the reduce's machine, or `auto` |

### `duckless exec --image <image> -- <command…>`

Runs a command in an image; the command replaces the image entrypoint.

Both take:

| Option | Default | |
| --- | --- | --- |
| `--machine`, `-m` | `n2-highmem-16` | Compute Engine machine type, or `auto`: sized from the job's previous runs ([how](/duckless/guides/machines/#let-the-previous-runs-decide---machine-auto)) |
| `--spot` | off | run on a Spot VM |
| `--local-ssd` | smallest count the machine accepts | number of 375 GB local SSDs for spill |
| `--env`, `-e` | none | `KEY=VALUE` passed to the job, repeatable |
| `--max-run-seconds` | `10800` | hard limit on the job duration |
| `--wait` / `--no-wait` | wait | follow the job until it ends |
| `--on` | `auto` | `auto`, `batch` or `cloudrun`: see [Cloud Batch or Cloud Run Jobs](/duckless/guides/machines/#cloud-batch-or-cloud-run-jobs) |
| `--name` | the first source's name, or the command | start of the job id (`dl-<name>-…`), and what `--machine auto` groups runs by |

### `duckless status <job-id>`

State, timeline, and once the job is over, the runner's metrics: duration of each
statement (grouped by stage for a job of several), peak memory, peak spill, and what ran: the image,
the DuckDB version, the sha256 of the job's SQL, scripts and `--code`, and each `to_bigquery` write (table, mode, rows, bytes billed).

Once the job is over, it also shows what it cost:

```text
  cost ≈ $0.0010  (71s billed, list prices of 2026-11-30)
```

An estimate at list prices, never a bill: vCPU, memory and attached local SSD of the region, Spot
prices when the job ran on Spot, for the time the machine was billed (on Cloud Batch, from the VM
request to the end of the job, boot and retries included). It leaves out negotiated and committed
use discounts, the boot disk, the network and the GCS or BigQuery the job used. The prices ship
with each CLI release, from the Cloud Billing Catalog API: no API call, no IAM role. The line is
missing when a price is unknown (a machine family DuckLess cannot size, a region without the price).

The metrics are kept in the work bucket as `runs/<job-id>/metrics.json`, with the versions of the
CLI, the runner and every DuckDB extension the job loaded. They follow the bucket's `runs/`
lifecycle rule (30 days by default, `runs_retention_days` in the module): raise it to keep a
longer history of what ran.

### `duckless list`

Recent jobs of the region, on Cloud Batch and Cloud Run Jobs, newest first, with what each ended job
cost (same estimate as `status`) and the total:

```text
JOB                                STATE      ON     MACHINE             CREATED (UTC)     RUN  COST
dl-costcheck-20261130-224802-e2b9  SUCCEEDED  batch  n2-standard-2 spot  2026-11-30 22:48  5s   $0.0010
total ≈ $0.0010 for 1 job(s), list prices of 2026-11-30
```

| Option | Default | What |
| --- | --- | --- |
| `--limit`, `-n` | `20` | how many jobs |

Cloud Batch keeps its jobs (60 days); `duckless destroy` deletes the Cloud Run jobs, so they leave the
list.

### `duckless logs <job-id>`

Runner logs from Cloud Logging. `--follow` (`-f`) keeps printing until the job ends.

### `duckless result <job-id>`

Rows of the job's last `SELECT` (up to 20).

### `duckless cancel <job-id>`

Cancels a queued or running job.

### `duckless retry <job-id>`

Runs again, as a new job, the partitions of an ended fan-out job that failed or left no metrics,
with the same sources, code, image, machine and variables
([how](/duckless/guides/fan-out/#running-the-failed-partitions-again)). `--workers` changes the
number of machines (default: the first run's); `--wait` / `--no-wait` as for `run`. For a job
submitted with `--reduce`, the reduce runs once the retry has succeeded.

### `duckless reduce <job-id>`

Runs the reduce of an ended fan-out job submitted with `--reduce` (or of its retry), once every
partition has succeeded: after `--no-wait`, or when the terminal closed before the end. Needs no
local file: the reduce was uploaded with the job. `--wait` / `--no-wait` as for `run`.

## Checks

### `duckless preflight`

Checks a machine choice against Compute Engine rules and the region's quotas. Takes
`--machine`, `--spot` and `--local-ssd`, like `run`, and `--workers` for a job running on several
machines at once. Exits with 1 when something blocks.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | success |
| 1 | the job (or the deployment) failed, or `preflight` is blocked |
| 2 | invalid input or missing settings |

## Skills

### `duckless skills install`

Copies the Agent Skills of this CLI version, named `duckless-<skill>`, see
[Agent Skills](/duckless/guides/agent-skills/).

| Option | Default | |
| --- | --- | --- |
| `--user` | off | install in your home directory instead of the current project |
| `--target` | `all` | `claude` (`.claude/skills`), `agents` (`.agents/skills`) or `all` |
