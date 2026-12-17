---
title: Running a job per partition
description: Run the same job once per GCS partition (date, month, country) or per value, several machines at a time, then run again only the partitions that failed.
---

A daily job that rebuilds a month, a backfill over two years, the same transformation for each
country: the work splits by partition, and each partition fits on one machine. `--partitions`
runs your job once per partition, several machines at a time:

```bash
duckless run monthly.sql --partitions 'gs://raw/orders/year=*/month=*' --workers 8
```

Each partition runs in a DuckDB session of its own, with its path in `${PARTITION}`. A partition
that fails does not stop the others, and `duckless retry` runs again only the ones that failed.

## Partitions

### From a GCS path

`--partitions` takes a `gs://` path where the partition levels are globs. Each "directory" they
match that holds at least one object is a partition:

| Pattern | Partitions |
| --- | --- |
| `gs://raw/events/date=*` | `date=2026-12-01`, `date=2026-12-02`, … |
| `gs://raw/events/date=2026-12-*` | the days of December 2026 |
| `gs://raw/orders/year=*/month=*` | `year=1992/month=1`, …, `year=1998/month=8` |
| `gs://raw/sales/country=*` | `country=DE`, `country=FR`, … |

Quote the pattern so that your shell leaves the `*` alone. The CLI lists the bucket once, with your
credentials (`storage.objects.list` on that bucket, in `roles/storage.objectViewer`), and keeps
each partition's size. Partitions come in natural order: `month=2` before `month=10`.

A job runs at most 1,000 partitions: past that, pick a coarser level (`month=*` rather than
`date=*`) or a narrower pattern.

### From a list of values

When the partitions are not directories, give the values:

```bash
duckless run country_report.sql --partition-values FR,DE,IT,ES
```

### See them before running

`--plan-only` lists the partitions, their size and the task each one goes to, and submits
nothing:

```console
$ duckless run monthly.sql --partitions 'gs://raw/orders/year=*/month=*' --workers 8 --plan-only
80 partition(s), 0.05 GB in 32 task(s), 8 at a time
  year=1992/month=1         0.7 MB  task 28
  year=1992/month=2         0.6 MB  task 9
  …
```

## What a partition sees

Each partition gets these variables, as `${NAME}` in SQL and in `os.environ` in Python:

| Variable | Value |
| --- | --- |
| `PARTITION` | the partition's path, `gs://raw/orders/year=1995/month=6`, or the value |
| `PARTITION_NAME` | `year=1995/month=6`, or the value |
| `PARTITION_<KEY>` | each `key=value` level: `PARTITION_YEAR=1995`, `PARTITION_MONTH=6` (the key in capitals, other characters as `_`: `event-date` gives `PARTITION_EVENT_DATE`) |
| `PARTITION_INDEX` | its position in the list, from 0 |
| `PARTITIONS` | how many partitions the job has |

```sql
-- monthly.sql
COPY (
  SELECT o_orderpriority, count(*) AS orders, sum(o_totalprice) AS total
  FROM read_parquet('${PARTITION}/*.parquet')
  GROUP BY ALL
) TO 'gs://marts/orders_by_priority/${PARTITION_NAME}/part.parquet' (FORMAT parquet);
```

```python
# monthly.py
import os

import duckless_runtime

con = duckless_runtime.connect()
year, month = int(os.environ["PARTITION_YEAR"]), int(os.environ["PARTITION_MONTH"])
```

Several sources run in order for each partition, like any job of
[several stages](/duckless/guides/writing-jobs/#python-projects-and-several-stages), and `--code`
ships your project once for all of them.

**Write each partition's output to a path of its own, and overwrite it.** A retry runs a
partition again, and so does a Spot preemption: a partition that replaces its output can run
twice without harm; one that appends would write its rows twice.

## Workers and tasks

`--workers` (8 by default) is the number of machines running at once; `--machine` is the size of
each one. Give each worker the machine one partition needs: `--machine auto` sizes it from the
partition that used the most memory in the job's previous runs.

Partitions are spread over **tasks**, and a worker runs one task at a time. A machine takes its
next task only about every 20 seconds (measured on Cloud Batch), so one task per partition would
spend most of a job of small partitions waiting. DuckLess therefore groups them:

- up to 4 tasks per worker, each partition is a task of its own;
- past that, the job gets `workers × 4` tasks, filled with the largest partitions first so that
  they take about the same time, and the heaviest task starts first.

A task runs its partitions one after the other, each in a new DuckDB session: tables, settings
and `ATTACH` of a partition are gone when the next one starts. `--partitions-per-task` sets the
group size instead; `--partitions-per-task 1` gives every partition a task of its own, which
suits partitions of several minutes.

Measured on 80 monthly partitions of TPC-H `orders`, 8 workers `n2-standard-2`:

| | Run time | Billed | Cost |
| --- | --- | --- | --- |
| One task per partition (80 tasks) | 233 s | 2,117 s | $0.087 |
| Grouped (32 tasks) | 100 s | 1,344 s | $0.055 |

### Cloud Batch or Cloud Run Jobs

With `--on auto`, a job goes to Cloud Run Jobs only when its tasks all start at once (no more
tasks than workers) and the machine fits Cloud Run; otherwise to Cloud Batch, whose machines take
the next task as soon as they are free and are deleted once no task is left for them. `--on
cloudrun` and `--on batch` force the choice.

### Quotas

Eight workers need eight times the vCPUs (and local SSD) of one. Check before a large run:

```bash
duckless preflight --machine n2-highmem-16 --workers 8
```

## Following a job

`duckless run` follows the tasks while they run:

```text
01:02:37  RUNNING  6/32 succeeded
01:03:58  RUNNING  27/32 succeeded
01:04:14  FAILED
```

Once the job is over, the report has one line per partition, the failed ones first, with their
error:

```text
dl-monthly-20261217-000035-7abb  FAILED
  batch · n2-standard-2  run 99.7s
  tasks: 31/32 succeeded, 1 failed
  cost ≈ $0.0552  (1344s billed, list prices of 2026-12-13)
  runner failed  0.72s  peak rss 0.19 GB  spill 0.0 GB
  error: partition year=1995/month=6: stage 1 (monthly.sql): InvalidInputException: …
  run the failed partitions again: duckless retry dl-monthly-20261217-000035-7abb
  year=1995/month=6  failed  0.283s  rss 0.16 GB  stage 1 (monthly.sql): …
  year=1992/month=1  succeeded  0.56s  rss 0.17 GB
  …
```

The job fails when any partition fails. Its peak memory and duration are those of the partition
that needed the most; its cost counts every machine, from its request to the end of its last
task, boot included.

## Running the failed partitions again

```bash
duckless retry dl-monthly-20261217-000035-7abb
```

`retry` submits a new job with the same sources, `--code`, image, machine and variables, for the
partitions that failed or left no metrics (cancelled, or stopped before the end). The partitions
that succeeded do not run again, and nothing is uploaded again: the retry reads the first run's
files in the work bucket, kept for 30 days (`runs_retention_days`). `--workers` changes the
number of machines; a retry can itself be retried.

The job must have ended (`duckless cancel` it first if needed). A task stopped by a Spot
preemption is retried by Cloud Batch on its own, and skips the partitions it had finished.

## From Python and Airflow

```python
import duckless

client = duckless.Client.from_env()
status = client.run("monthly.sql", partitions="gs://raw/orders/year=*/month=*", workers=8)
report = client.wait(status.job_id)
if report.status.state == "FAILED":
    client.retry(status.job_id)
```

```python
from duckless_airflow import DuckLessRunOperator

DuckLessRunOperator(
    task_id="monthly_marts",
    source="sql/monthly.sql",
    partitions="gs://raw/orders/year={{ logical_date.year }}/month=*",
    workers=8,
)
```

`partition_values` also takes a templated string: `partition_values="{{ var.value.countries }}"`
with the variable set to `FR,DE,IT`.

## What it is not

Each partition runs alone: nothing combines their results for you. When a final step needs all of
them, run it as a job of its own once the fan-out has succeeded, reading every partition's output
with a glob (`read_parquet('gs://marts/orders_by_priority/*/*/*.parquet')`); in Airflow, a second
task downstream of the first.
