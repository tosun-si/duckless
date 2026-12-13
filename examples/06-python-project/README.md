# 06 · A Python project, in stages

Business logic in a Python package, not one file: rules in modules, unit tests next to them, jobs
that import them. The job runs three stages on one VM, in one DuckDB session: SQL prepares a table,
a module of the package segments it, SQL publishes the result. Tables stay in the session between
stages, without a round trip through GCS.

```
06-python-project/
├── prepare.sql                      stage 1: spend per customer  -> table customer_spend
├── src/shop/
│   ├── segments.py                  the rule, plain Python (and the same rule as SQL)
│   └── jobs/segment_customers.py    stage 2: customer_spend -> table customer_segment
├── publish.sql                      stage 3: customer_segment -> GCS, and a summary
└── test_segments.py                 unit tests of the rule, no GCS
```

Needs the orders of [`00-seed`](../00-seed/).

## Run

```bash
cd examples/06-python-project
duckless run prepare.sql shop.jobs.segment_customers publish.sql --code src -m n2-standard-4
duckless result <job-id>
duckless status <job-id>     # each stage, its duration, then its statements
```

`--code src` ships the `src` directory with the job and puts it on the Python path, like
`PYTHONPATH=src`: `shop.jobs.segment_customers` runs as `python -m shop.jobs.segment_customers`
would, and imports `shop.segments`.

## In production: the project in an image

```dockerfile
FROM ghcr.io/tosun-si/duckless-runner:0.10.0
COPY --chown=app:app src/ ./src/
ENV PYTHONPATH=/usr/local/src/app/src
```

```bash
duckless run prepare.sql shop.jobs.segment_customers publish.sql --image <your image>
```

A project with its own dependencies installs them in that image (`uv pip install` in the
Dockerfile): job VMs have no internet access, so `--code` cannot bring them.

## Test the rule

```bash
cd runtime && uv run --with pytest pytest ../examples/06-python-project
```
