---
name: writing-jobs
description: Write DuckLess jobs (SQL files, Python scripts and modules of a Python project with duckless_runtime, several stages in one session, a job run once per partition, or custom images with `duckless exec`) that read and write Parquet on GCS fast. Use when creating, reviewing or porting a data job for DuckLess, or when a job is slow on GCS writes or Python UDFs.
---

# Writing DuckLess jobs

Pick the simplest that fits:

| Job | When | Command |
| --- | --- | --- |
| `.sql` file | transformations expressible in SQL (most) | `duckless run job.sql -m <machine>` |
| `.py` file | logic around queries, Python libraries, Arrow/NumPy UDFs | `duckless run job.py -m <machine>` |
| module of a Python project | logic split in a package, with unit tests | `duckless run pkg.jobs.daily --code src -m <machine>` |
| several of the above | SQL and Python steps sharing tables | `duckless run prepare.sql pkg.jobs.score publish.sql --code src` |
| any of the above, once per partition | work that splits by date, month or country, each part fitting one machine | `duckless run daily.sql --partitions 'gs://raw/events/date=*' --workers 8` |
| image + command | an existing tool (dbt-duckdb, a CLI) | `duckless exec --image <img> -m <machine> -- <cmd>` |

## Python projects and stages

- A source that is not a `.sql` / `.py` file is a module name, run like `python -m`.
- Its code: `--code <dir>` (zipped, put on the Python path like `PYTHONPATH`; no new dependencies,
  job VMs have no internet) or `--image <img>` built `FROM` the runner with the project installed.
- Several sources run in order in one DuckDB session: a table created by a stage is there for the
  next ones, without writing to GCS in between; not `TEMP` tables (each Python stage has its own
  cursor). The first failure stops the job; `duckless status` lists the stages.
- Prefer `duckless run --image … pkg.module` over `duckless exec … python -m pkg.module`: same
  code, but with the runner's metrics, `--machine auto` and stage listing.

## A job per partition

- `--partitions 'gs://bucket/path/key=*'` (quoted; several levels: `year=*/month=*`) or
  `--partition-values FR,DE`; `--plan-only` lists them and submits nothing. At most 1,000.
- Each partition sees `${PARTITION}` (its path or value), `${PARTITION_NAME}`,
  `${PARTITION_<KEY>}` per `key=value` level, `${PARTITION_INDEX}`, `${PARTITIONS}`; in Python,
  `os.environ`. Each runs in a new DuckDB session.
- Write each partition's output to a path of its own and overwrite it: retries and Spot
  preemptions run a partition again.
- `--workers` machines at a time, `--machine` per worker (size it for the largest partition).
  Small partitions are grouped into tasks (a machine takes a task only every ~20 s);
  `--partitions-per-task 1` for partitions of several minutes.
- A failed partition does not stop the others; the job fails. `duckless retry <job-id>` runs only
  the failed ones as a new job, with the same sources.
- A step over every partition: write each partition's intermediate output to
  `${PARTITION_OUTPUT}/part.parquet` and pass `--reduce summary.sql`; it runs once every partition
  has succeeded, reading `read_parquet('${PARTITIONS_OUTPUT}/**/*.parquet')` (`**`: a partition of
  several levels is that many directories deep). It gets `${MAP_JOB_ID}`, the same code, image and
  variables, `--reduce-machine` for another machine. Those outputs are deleted after 30 days: the
  reduce writes the result to keep. `duckless reduce <job-id>` runs it later; after a failure,
  `duckless retry` runs the failed partitions then the reduce.

## SQL jobs

- Statements run top to bottom. `${VAR}` is replaced from the job env: `${DUCKLESS_BUCKET}`
  (work bucket), `${DUCKLESS_JOB_ID}`, and anything passed with `-e KEY=VALUE`.
- The last `SELECT` (20 rows) is shown by `duckless result <job-id>`: end with a small check
  query (counts, min/max) rather than a big result.
- Write results with `COPY … TO 'gs://…' (FORMAT parquet, PER_THREAD_OUTPUT, FILE_SIZE_BYTES '256MB')`.

## Python jobs

```python
from duckless_runtime import connect, copy_to_parquet, log

con = connect()  # GCS auth, memory, threads, spill dir, DuckLake `lake` when configured
copy_to_parquet(con, "SELECT …", "gs://bucket/out/")
log("done", rows=123)  # structured log line, visible in `duckless logs`
```

## Rules that matter (measured, not taste)

- **Never install or load `httpfs`.** The runner serves `gs://` with the `gcs` extension and
  the job's service account. httpfs would take `gs://` over and fail on credentials.
- **One big file (CSV, JSON) read in full: `stage_locally('gs://…')` first.** GCS gives ~100 MB/s per
  stream; the runner fetches 32 ranges at once, and copying to the local SSD with 64 then reading
  locally loaded a 12 GB CSV in 15 s instead of 130 s. Not for Cloud Run (no disk) nor Parquet.
- **Parallel writes.** A single Parquet writer caps around 110 MB/s to GCS; `PER_THREAD_OUTPUT`
  reached about 900 MB/s on 32 vCPU. `copy_to_parquet()` does it for Python.
- **No row-by-row Python UDFs.** They run around 8k rows/s. Use vectorized ones
  (`con.create_function(..., type="arrow")`) or rewrite in SQL.
- **No secrets in code or in DSNs.** Credentials come from the service account (ADC). DuckDB
  prints full connection strings in its errors, so a password in a DSN ends up in the logs.
- **Paths:** `gs://` for files; `gcss://` only for a DuckLake `DATA_PATH`.
- **Formats:** Parquet, CSV (`read_csv`) and JSON (`read_json`) are built in; Excel
  (`LOAD excel`, `read_xlsx`), Avro and Iceberg are in the runner image. Text formats are parsed
  in full on every read: convert CSV/JSON to Parquet or a DuckLake table once, then query that.
  Prefer newline-delimited JSON and many medium files over one big `.gz` (not split across threads).
  Other extensions (`delta`, `spatial`) need an image built `FROM` the runner.
- **BigQuery:** `bigquery_scan('project.dataset.table', filter = '…')` in SQL, `read_bigquery(con, table,
  columns, where)` in Python (a DuckDB relation: SQL, Arrow batches, pandas, Polars). Select the columns
  and filter: only those leave BigQuery. Needs `init --bigquery-dataset <dataset>`; large tables
  read much faster on Cloud Batch (`--on batch`) than on Cloud Run.
- **Running jobs from code** (Airflow / Cloud Composer, scripts): `duckless.Client.from_env()`, then
  `run(...)`, `wait(job_id, check=True)` (raises `JobFailedError`), `cancel`, `logs`. In an Airflow
  task, cancel the job in an `except BaseException` so a killed task doesn't leave it running.
- **Writing to BigQuery:** `to_bigquery(con, query, "project.dataset.table", mode=...)` (Parquet on the
  work bucket, then a free load job). Pick the mode for cost, never a plain MERGE by habit:
  - `replace_partitions` when each batch holds the **complete** content of every partition it touches
    (a close rewrites its month, a daily load its day): bills 10 MB + the new rows, never the table.
    Wrong on a table partitioned by load date, or by month with a batch of a few days: it deletes
    whole partitions. Ask the user when unsure; it is their data's contract.
  - `merge` with `key=[...]` for partial batches (corrections). Put the partition column in the key,
    or `prune=True` if a row never changes partition: the MERGE then reads only the touched
    partitions. A `bigquery_merge_not_pruned` log means it read the whole table.
  - `append` / `replace` (whole table) need no existing table (`partition_by`, `cluster_by` create it).
    On Spot, avoid `append`: a retried job loads its rows twice.
  - `max_bytes_billed=` caps the SQL step. Needs `init --bigquery-write-dataset <dataset>`.
- **Custom images** start `FROM ghcr.io/tosun-si/duckless-runner:<version>` to keep
  `duckless_runtime` and the extensions; the runner service account needs
  `roles/artifactregistry.reader` on the image's repository.
- Reading many small files is slower than few large ones: compact upstream when you can.

Docs: https://tosun-si.github.io/duckless/guides/writing-jobs/
