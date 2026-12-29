---
title: Examples
description: "DuckDB pipelines on Google Cloud you can run as they are: daily marts, DuckLake corrections, data validation, Soda checks, BigQuery to Python, a Python project, a job per partition."
---

The [`examples/`](https://github.com/tosun-si/duckless/tree/main/examples) folder of the
repository holds pipelines you can run as they are. The first one generates TPC-H data on the
runner, so nothing needs downloading.

| Example | What it shows | Command |
| --- | --- | --- |
| [Seed](https://github.com/tosun-si/duckless/tree/main/examples/00-seed) | TPC-H generated on the runner, written to the work bucket | `duckless run examples/00-seed/seed.sql -m n2-standard-4 -e SCALE=1` |
| [Daily marts](https://github.com/tosun-si/duckless/tree/main/examples/01-daily-marts) | joins, a partitioned write and a parallel write, in plain SQL | `duckless run examples/01-daily-marts/marts.sql -m n2-standard-8` |
| [Late corrections with DuckLake](https://github.com/tosun-si/duckless/tree/main/examples/02-ducklake-incremental) | CSV drops into a table, JSON corrections applied with `UPDATE` and `DELETE`, snapshots, time travel | `duckless run examples/02-ducklake-incremental/load_day.sql -m n2-standard-4 -e LOAD_DATE=1998-07-01` |
| [Raw data validation](https://github.com/tosun-si/duckless/tree/main/examples/03-raw-validation) | YAML rules checked by Pydantic, data checked by DuckDB (100 million lines in about a minute), errors reported to GCS, job failing above a threshold | `duckless run examples/03-raw-validation/validate.py -m n2-standard-8 -e RULES=gs://…/rules.yaml` |
| [Soda data contracts](https://github.com/tosun-si/duckless/tree/main/examples/04-soda-contracts) | a Soda v4 contract verified through DuckDB on DuckLess: 100 million lines, checks in 2 s after loading | `duckless exec --image <soda image> -m n2-standard-8 -e SOURCE=… -e CONTRACT=… -- python /usr/local/src/app/verify.py` |
| [BigQuery to Python](https://github.com/tosun-si/duckless/tree/main/examples/05-bigquery-to-python) | read a BigQuery table in SQL and Python, vectorized NumPy logic, result to GCS | `duckless run examples/05-bigquery-to-python/score_orders.py -m n2-highmem-16 --on batch -e BQ_DATASET=…` |
| [Python project](https://github.com/tosun-si/duckless/tree/main/examples/06-python-project) | a Python package (rules, jobs, unit tests) run in three stages on one VM: SQL, a module of the package, SQL | `cd examples/06-python-project && duckless run prepare.sql shop.jobs.segment_customers publish.sql --code src -m n2-standard-4` |
| [A job per partition, then a reduce](https://github.com/tosun-si/duckless/tree/main/examples/07-partitions) | sales split by month, the same SQL run once per month on 8 machines at a time, then one reduce over every month; failed months run again with `duckless retry` | `duckless run examples/07-partitions/monthly.sql --partitions "gs://$DUCKLESS_BUCKET/examples/raw/sales/year=*/month=*" --workers 8 -m n2-standard-2 --reduce examples/07-partitions/summary.sql` |

Run them from the repository root, in an installation made with `duckless init` (`--ducklake`
for the third). Everything they write goes under `gs://$DUCKLESS_BUCKET/examples/`.

## Patterns worth copying

- **Re-runnable jobs.** `COPY … (OVERWRITE)` for files, delete-then-insert in one transaction
  for DuckLake tables: a scheduler can retry a day without duplicating it.
- **Parameters through the environment.** `${LOAD_DATE}` in the SQL, `-e LOAD_DATE=…` on the
  command line.
- **A check at the end.** The last `SELECT` is what `duckless result` shows: make it a small
  summary of what the job just wrote.
