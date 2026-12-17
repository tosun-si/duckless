# 07 · A job per partition

Sales split into a directory per month, and the same SQL run once per month, eight machines at a
time: a backfill of 80 months in under two minutes. Needs the seed data of [`00-seed`](../00-seed/).

```bash
# 1. Write the sales partitioned by month: examples/raw/sales/year=1992/month=1/…
duckless run examples/07-partitions/partition.sql -m n2-standard-4

# 2. See the partitions, then run monthly.sql once per month
P="gs://$DUCKLESS_BUCKET/examples/raw/sales/year=*/month=*"
duckless run examples/07-partitions/monthly.sql --partitions "$P" --workers 8 --plan-only
duckless run examples/07-partitions/monthly.sql --partitions "$P" --workers 8 -m n2-standard-2

# 3. Once every month succeeded, read all the monthly marts back
duckless run examples/07-partitions/summary.sql -m n2-standard-2
duckless result <job-id>
```

Each month sees its directory in `${PARTITION}` and its keys in `${PARTITION_YEAR}` and
`${PARTITION_MONTH}`, and writes `examples/marts/monthly_sales/year=…/month=…/part.parquet`. One
file per month at a fixed path: running a month again replaces it, so a retry never duplicates
rows.

With `SCALE=1` seed data, the 80 months go into 32 tasks (4 per worker): small months are grouped
so that machines do not wait between them. Measured on `n2-standard-2`: about 100 seconds of run
time and $0.06.

If a month fails, the others still run and the job fails with that month's error. Run only the
failed months again, once fixed:

```bash
duckless retry <job-id>
```

The same from Airflow:

```python
DuckLessRunOperator(
    task_id="monthly_sales",
    source="examples/07-partitions/monthly.sql",
    partitions="gs://{{ var.value.duckless_bucket }}/examples/raw/sales/year=*/month=*",
    workers=8,
    machine="n2-standard-2",
)
```

More in [Running a job per partition](https://tosun-si.github.io/duckless/guides/fan-out/).
