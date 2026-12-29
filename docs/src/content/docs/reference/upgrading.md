---
title: Upgrading
description: "What changes for your jobs between DuckLess versions: a reduce after the partitions in 0.12, jobs per partition in 0.11, stages and Python modules in 0.10, DuckDB 2.0 in 0.9, the Python client changes, DuckLake catalog versions, and how to stay on DuckDB 1.5."
---

DuckLess follows semantic versioning; until 1.0, a minor version (0.8 → 0.9) can break jobs.
Each break is listed here with what to change. The upgrade itself is the same every time:
[Infrastructure → Upgrading](/duckless/guides/infrastructure/#upgrading).

## 0.12: a reduce after the partitions

Nothing to change in existing jobs. What is new:
[reducing the partitions' outputs](/duckless/guides/fan-out/#reducing-the-partitions-outputs):
each partition gets `${PARTITION_OUTPUT}`, and `--reduce summary.sql` runs once every partition
has succeeded, reading them under `${PARTITIONS_OUTPUT}`; `duckless reduce <job-id>` runs it later.

- **The 0.11 runner image runs it**: the reduce is a job like the others, and `PARTITION_OUTPUT`
  a variable.
- **`airflow-provider-duckless` 0.12 needs `duckless` 0.12** for `reduce=`.
- **Jobs submitted by 0.11 have no `PARTITION_OUTPUT`**: a retry by 0.12 of such a job keeps the
  first run's variables, so its partitions do not get one either.

## 0.11: a job per partition

Nothing to change in existing jobs. What is new:
[running a job per partition](/duckless/guides/fan-out/): `duckless run --partitions
'gs://…/date=*'` (or `--partition-values`) with `--workers`, and `duckless retry` for the
partitions that failed.

- **Partitions need a 0.11 runner image.** A 0.11 CLI still runs every other job on a 0.10 image.
- **`--workers` and `--partitions-per-task` go with partitions only**: given alone, they are
  refused.
- **`airflow-provider-duckless` 0.11 needs `duckless` 0.11**, for `partitions=` and `workers=`.
- **The job submitter lists the partitions** with their own credentials: they need
  `storage.objects.list` on the data bucket (`roles/storage.objectViewer`).

## 0.10: Python modules and stages

Nothing to change in existing jobs. What is new:
[Python projects and several stages](/duckless/guides/writing-jobs/#python-projects-and-several-stages):
`duckless run` takes modules of a Python project (`--code` or `--image`) and several sources run
in one DuckDB session.

- **Stages, modules and `--code` need a 0.10 runner image.** A 0.10 CLI still runs a single
  `.sql` / `.py` file on an older image (the [0.8.1 image](#stay-on-duckdb-15) included); a job of
  several stages fails there at once, with the runner's usage message.
- **`sys.exit()` in a Python job** now ends it with its code: `sys.exit(0)` is a success with its
  metrics. Before, any `sys.exit()` ended the runner before it wrote the metrics.
- **`duckless_runtime.connect()` inside a job** returns a cursor on the job's DuckDB session
  instead of a new in-memory database: same settings, extensions and attached DuckLake catalog,
  without attaching it again. Closing it leaves the session open. `connect("file.duckdb")` still
  opens that file.
- **`airflow-provider-duckless` 0.10 needs `duckless` 0.10**, for `code=` and lists of sources.

## 0.9: DuckDB 2.0

The runner image moves from DuckDB 1.5.6 to **DuckDB 2.0.1**, the long-term support release
(supported until October 2027; 1.5 until March 2027). The CLI, the Python API, the Airflow
provider and the Terraform module do not change.

What you get: [faster reads on GCS](/duckless/benchmarks/#duckdb-20-against-15) (two times faster
jobs on our benchmark), DuckLake 1.1. What may break: Python jobs, a few SQL syntaxes, and who can
read what the jobs write.

### Python jobs

The DuckDB 2.0 Python client changed three things that DuckDB's announcement does not list.

**A result of `execute()` must be read before the connection runs anything else.** In 1.5, the
next query closed it silently; in 2.0 it raises `ResourceInUseException: connection has an
unfinished result from execute()`.

`fetchone()` counts as unread: it leaves the end of the result open, even for a single row.

```python
# 1.5: worked, 2.0: the con.sql() line raises
count = con.execute("SELECT count(*) FROM t").fetchone()[0]
con.sql("CREATE TABLE u AS SELECT 1")

# 2.0: read the result to the end, or drop the rest
count = con.execute("SELECT count(*) FROM t").fetchall()[0][0]
preview = con.execute("SELECT * FROM t").fetchmany(20)
con.abort()  # drops the rest of the result
```

A new `con.execute()` still replaces an unfinished result; `con.sql()`, `con.table()` and the
other relation calls refuse it.

**Relations have no `fetchone()` or `fetchmany()` any more.** A relation is what `con.sql(...)`
and `con.table(...)` return.

```python
# 1.5
count = con.sql("SELECT count(*) FROM t").fetchone()[0]

# 2.0
count = con.sql("SELECT count(*) FROM t").fetchall()[0][0]
```

**`fetch_record_batch()` is deprecated** in favour of `to_arrow_reader()`, same arguments, same
`pyarrow.RecordBatchReader`. It still works in 2.0.

```python
reader = con.sql("SELECT * FROM t").to_arrow_reader(batch_size=100_000)
```

The runner, `duckless_runtime`, the examples and these docs are already updated. Run your jobs
locally with `duckdb==2.0.1` before you upgrade: these errors show up on the first run.

### SQL

- **Arrow lambdas are refused**: `list_transform(l, x -> x + 1)` raises
  `Deprecated lambda arrow (->) detected`. Write `list_transform(l, lambda x: x + 1)`, or add
  `SET lambda_syntax = 'ENABLE_SINGLE_ARROW';` at the top of the job while you migrate.
- **New parser.** DuckDB 2.0 parses SQL with a new (PEG) parser. It accepts what 1.5 accepted in
  every job and example we ran; if one of yours fails to parse, report it to DuckDB with the
  statement.

### Files and catalogs other tools read

Jobs on 2.0 write what older DuckDB versions read, with two exceptions:

| Written by a 0.9 job | Read by DuckDB 1.5 (a laptop, a 0.8 job, another tool) |
| --- | --- |
| Parquet, CSV, JSON on GCS | yes |
| A `.duckdb` database file | **no**: 1.x cannot open files written by 2.0 |
| Rows in an existing DuckLake catalog | yes: the catalog stays version 1.0 |
| A DuckLake catalog **created** by 2.0 | **no**: new catalogs are version 1.1 |

Details in [DuckLake → Catalog versions](/duckless/guides/ducklake/#catalog-versions).

### Stay on DuckDB 1.5

The runner image is a setting, not a part of the CLI: a 0.9 CLI runs a 0.8.1 image. Keep
`DUCKLESS_IMAGE` on the `0.8.1` tag while you migrate the jobs:

```bash
export DUCKLESS_IMAGE=europe-west1-docker.pkg.dev/my-project/duckless-runner/tosun-si/duckless-runner:0.8.1
```

`duckless init --runner-tag 0.8.1` (or `runner_image_tag = "0.8.1"` in
[your Terraform](/duckless/guides/infrastructure/#your-terraform)) does the same for the whole
installation. Images you build `FROM` the runner pick their DuckDB from the tag they extend.
