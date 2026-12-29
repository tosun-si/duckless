---
title: "Python API: run DuckLess jobs from code"
description: Submit, wait for and cancel DuckLess jobs from Python, in an orchestrator such as Airflow or Cloud Composer, a script or a notebook.
---

Everything `duckless run`, `status`, `logs` and `cancel` do is available from Python, without the
terminal. It's how an orchestrator, a script or a notebook runs DuckLess jobs.

```python
import duckless

client = duckless.Client.from_env()  # the DUCKLESS_* settings, as the CLI reads them
job = client.run("checks.py", machine="n2-highmem-8", spot=True, env={"DAY": "2026-10-20"})
report = client.wait(job.job_id, check=True)

print(report.status.state, report.metrics["seconds"])
```

## The client

`duckless.Client.from_env()` reads the same `DUCKLESS_*` settings as the CLI. Keyword arguments
override them, and a mapping replaces the environment:

```python
client = duckless.Client.from_env(project="my-project", region="europe-west1")
client = duckless.Client.from_env(
    {"DUCKLESS_PROJECT": "my-project", "DUCKLESS_BUCKET": "…", "DUCKLESS_SA": "…", "DUCKLESS_IMAGE": "…"}
)
```

Nothing is called on Google Cloud until the first job: building the client is free. It uses the
caller's credentials (Application Default Credentials), which need the
[job submitter roles](/duckless/reference/requirements/#4-job-submitters).

| Method | Returns | |
| --- | --- | --- |
| `run(source, *, code, machine, spot, local_ssd_count, env, on, image, name, max_run_seconds)` | `JobStatus` | submits a `.sql` / `.py` file or a Python module, or a list of them run as [stages](/duckless/guides/writing-jobs/#several-stages), and returns at once; `code` is a directory put on the job's Python path; `on` is `auto`, `batch` or `cloudrun`; `machine="auto"` sizes it from its previous runs |
| `run(source, *, partitions, partition_values, workers, partitions_per_task, …)` | `JobStatus` | runs the sources [once per partition](/duckless/guides/fan-out/): `partitions="gs://raw/events/date=*"` or `partition_values=["FR", "DE"]`, `workers` machines at a time |
| `run(image=…, command=[…], …)` | `JobStatus` | runs any image with a command, like `duckless exec` |
| `status(job_id)` | `JobReport` | state, timeline, and the runner's metrics once the job is over |
| `wait(job_id, *, poll_seconds, timeout_seconds, check)` | `JobReport` | blocks until the job ends |
| `list(limit=20)` | `tuple[JobReport, …]` | recent jobs of the region, newest first, with the cost of the ended ones (no metrics) |
| `cancel(job_id)` | `None` | cancels a queued or running job |
| `retry(job_id, workers=None)` | `JobStatus` | runs again, as a new job, the partitions of an ended fan-out job that failed or left no metrics |
| `reduce(job_id)` | `JobStatus` | runs the reduce given with `run(..., reduce="summary.sql", reduce_machine=None)`, once every partition of the job (or of its retry) has succeeded ([how](/duckless/guides/fan-out/#reducing-the-partitions-outputs)); never launched by `wait()` |
| `logs(job_id, since)` | `tuple[LogLine, …]` | the runner's log lines, oldest first |

## Waiting and failures

`wait` returns the final report, whatever the outcome. With `check=True`, it raises
`duckless.JobFailedError` unless the job succeeded; the message carries the runner's error and the
exception keeps the report:

```python
try:
    client.wait(job.job_id, check=True)
except duckless.JobFailedError as failed:
    print(failed.report.metrics["error"])
```

`timeout_seconds` bounds the wait, not the job: `duckless.JobTimeoutError` is raised and the job
keeps running. Cancel it if that's what you want; the job's own limit is `max_run_seconds` (3 hours
by default).

```python
try:
    client.wait(job.job_id, timeout_seconds=1800)
except duckless.JobTimeoutError:
    client.cancel(job.job_id)
    raise
```

`report.metrics` is the job's `metrics.json`: duration and memory, each SQL statement with its
duration and last rows, and what ran (image, versions, source sha256, BigQuery writes).

`report.cost` is the job's cost at list prices once it is over (`None` before, or when a price is
unknown): `usd`, `billed_seconds`, `prices_as_of`. What it counts is in the
[CLI reference](/duckless/reference/cli/#duckless-status-job-id).

## From Airflow (Cloud Composer)

Use the [DuckLess operator](/duckless/guides/airflow/): it waits for the job in the triggerer instead
of a worker, fails the task with the runner's error and pushes a summary of the job to XCom.
