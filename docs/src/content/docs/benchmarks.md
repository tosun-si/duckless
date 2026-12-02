---
title: "Benchmarks: DuckDB vs BigQuery"
description: "TPC-H on 100 GB of Parquet: DuckDB on Google Cloud against BigQuery on-demand, in query time, startup and cost per run; Cloud Run against Cloud Batch; spill and GCS writes."
---

All numbers come from single runs in `europe-west1`, between 30 September and 5 October
2026 (December 2026 for DuckDB 2.0), with Parquet files written by DuckDB itself. Treat them as orders of magnitude, not
as a lab benchmark. The jobs to reproduce them are in
[`spike/`](https://github.com/tosun-si/duckless/tree/main/spike).

## TPC-H SF100 against BigQuery

35.6 GB of Parquet on GCS (600 million rows in `lineitem`), read in place. The workload: a
full scan of `lineitem`, TPC-H queries 1, 9, 18 and 21, and an aggregate written back to
GCS.

| Engine | Query time | Startup | Cost per run |
| --- | --- | --- | --- |
| DuckLess, `n2-highmem-32` Spot | 47 s | 58 s | ≈ 0.02 to 0.08 $ (estimate) |
| BigQuery on-demand, external tables | 59 s | none | 1.78 $ |
| BigQuery on-demand, native tables | 39 s | none | 1.53 $ (+ storage) |

The full scan of `lineitem` reads at about 1.3 GB/s on 32 vCPUs. BigQuery bills around
105 GB of logical bytes for that same scan, three to four times the size of the Parquet
files.

What this means in practice: for one-off queries that must answer fast, BigQuery wins on
latency. For transformations that run every day and take minutes, DuckLess costs a small
fraction of the price for the same compute time.

## Spill

The same SF100 queries with less memory given to DuckDB:

| Memory limit | Query time | Spilled to local SSD |
| --- | --- | --- |
| 205 GB (default on `n2-highmem-32`) | 47 s | none |
| 25 GB | 66 s | none |
| 7 GB | 133 s | 0.9 GB |

Nothing fails; it gets slower.

## A Python job: Cloud Run against DuckLess

A job written the way many teams write Cloud Run jobs: join `lineitem` with `orders`
(600 million × 150 million rows), aggregate per customer, apply a business rule in Python
to about 10 million customers, write the result to GCS.

| Where | Run | Total with startup | Peak memory |
| --- | --- | --- | --- |
| DuckLess, `n2-highmem-16` Spot | 44 s | about 1 min 50 | 25 GB |
| Cloud Run job, 8 vCPU / 32 GiB | 247 s | about 7 min | 24.6 GB, at the limit |

The Cloud Run job finishes, but it is five times slower and a bigger input would not fit.

The first version of this job used a row-by-row Python UDF: more than 20 minutes on both
platforms. See [keeping Python vectorized](/duckless/guides/writing-jobs/#keep-python-logic-vectorized).

## Writing to GCS

`lineitem` at SF100 (22.8 GB of Parquet) written from memory on `n2-highmem-32`:

| Write | HTTP | gRPC |
| --- | --- | --- |
| One writer, `FILE_SIZE_BYTES '256MB'` | 110 MB/s | 168 MB/s |
| `PER_THREAD_OUTPUT` | 797 MB/s | 880 MB/s |
| `PER_THREAD_OUTPUT` + `FILE_SIZE_BYTES '256MB'` | 793 MB/s | 900 MB/s |
| `PARTITION_BY` year (7 partitions) | 346 MB/s | 335 MB/s |
| To local SSD, `PER_THREAD_OUTPUT` (reference) | 1,051 MB/s | |

The limit was the single sequential writer, not GCS. The runner uses gRPC by default.

## DuckDB 2.0 against 1.5

The runner moved to DuckDB 2.0.1 in DuckLess 0.9. `lineitem` at SF30 (6.7 GB of Parquet in 35
files, 180 million rows) read from `gcss://` on `n2-highmem-16`, two jobs per version, each query
run twice in the job. Seconds per query, one value per job:

| Query | 1.5.6, first read | 2.0.1, first read | 1.5.6, read again | 2.0.1, read again |
| --- | --- | --- | --- | --- |
| Scan, 2 columns | 6.61 / 2.95 | **0.98 / 0.83** | **0.23** | 0.78 / 0.70 |
| TPC-H Q1, 7 columns | 9.48 / 8.40 | **1.72 / 1.43** | **1.36** | 1.65 / 1.61 |
| `l_comment`, the widest column | 4.07 / 4.25 | **1.76 / 1.73** | **1.66** | 1.70 / 1.77 |
| Whole job, in the runner | 24.7 / 20.1 | **11.9 / 11.5** | | |

- **First reads are 2.4 to 7 times faster**, the whole job twice as fast: DuckDB 2.0 reads
  object storage asynchronously, and the `gcs` extension benefits from it. Most jobs read each
  file once, so this is the number that counts.
- **Reading the same files again was slower on 2.0.1 in 0.9.0.** DuckDB 2.0 keeps in its file
  cache only the files a filesystem marks remote, and the `gcs` extension does not mark
  `gcss://` files so: the second read downloaded everything again. The runner sets
  `cache_local_files = true` since 0.9.1, and second reads come from memory again (0.03 s
  instead of 9.6 s on 640 MB read from a laptop).
- **The cost per run barely moves** (about $0.03): on jobs this short, the minute of VM startup
  costs more than the queries.
