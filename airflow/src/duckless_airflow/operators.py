"""DuckLessRunOperator: submits a DuckLess job and waits for it, deferred by default."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from airflow.exceptions import AirflowException

try:  # Airflow 3
    from airflow.sdk import BaseOperator
except ImportError:  # Airflow 2
    from airflow.models import BaseOperator

import duckless
from duckless_airflow.triggers import DuckLessJobTrigger

# Once a job has ended, its run duration and metrics land within seconds.
SETTLE_TIMEOUT_SECONDS = 120


FILE_SUFFIXES = (".sql", ".py")


def resolve_path(path: str | None, dag_file: str | None) -> str | None:
    """A relative path is relative to the DAG file's folder (gs:// and absolute paths stay as they are)."""
    if path is None or path.startswith("gs://") or Path(path).is_absolute() or not dag_file:
        return path
    return str(Path(dag_file).parent / path)


def resolve_source(source: str | None, dag_file: str | None) -> str | None:
    """A .sql / .py file is found from the DAG folder; a Python module name stays as it is."""
    return resolve_path(source, dag_file) if source is not None and source.endswith(FILE_SUFFIXES) else source


def resolve_sources(source: str | Sequence[str] | None, dag_file: str | None) -> str | list[str] | None:
    if source is None or isinstance(source, str):
        return resolve_source(source, dag_file)
    return [resolve_source(s, dag_file) for s in source]


def job_summary(report: duckless.JobReport) -> dict[str, Any]:
    """What the task pushes to XCom: small, JSON-safe, enough for the tasks downstream."""
    metrics = report.metrics or {}
    cost = getattr(report, "cost", None)  # duckless >= 0.7
    return {
        "job_id": report.status.job_id,
        "state": report.status.state.value,
        "executor": report.status.executor.value,
        "machine": report.status.machine,
        "seconds": metrics.get("seconds"),
        "peak_rss_gb": metrics.get("peak_rss_gb"),
        "bigquery_writes": list(metrics.get("bigquery_writes") or ()),
        "cost_usd": cost.usd if cost else None,  # list prices, see duckless.core.cost
    }


def fan_out_arguments(
    partitions: str | None,
    partition_values: str | Sequence[str],
    workers: int | None,
    partitions_per_task: int | None,
    reduce: str | Sequence[str] | None = None,
    reduce_machine: str | None = None,
) -> dict[str, Any]:
    """Only the fan-out arguments given: duckless < 0.11 has none of them, < 0.12 no reduce. Values
    may come as one templated string, "FR,DE"."""
    values = partition_values.split(",") if isinstance(partition_values, str) else list(partition_values)
    given = {
        "partitions": partitions or None,
        "partition_values": [v.strip() for v in values if v.strip()] or None,
        "workers": workers,
        "partitions_per_task": partitions_per_task,
        "reduce": reduce or None,
        "reduce_machine": reduce_machine,
    }
    return {key: value for key, value in given.items() if value is not None}


class DuckLessRunOperator(BaseOperator):
    """Runs a DuckLess job: sources for the runner, or an image and a command.

    `source` is a `.sql` / `.py` file or a Python module (`my_project.jobs.score`), or a list of
    them run in order in one DuckDB session. Files and `code` (a directory put on the job's
    Python path) are relative to the DAG folder.

    `partitions="gs://raw/events/date=*"` (or `partition_values=["FR", "DE"]`, or "FR,DE") runs the
    sources once per partition, `workers` machines at a time; small partitions are grouped into
    tasks (`partitions_per_task` sets the size). The task fails if any partition failed.
    `reduce="summary.sql"` then runs once every partition has succeeded, as one more job reading
    what they wrote to ${PARTITION_OUTPUT} (under ${PARTITIONS_OUTPUT}); the task waits for it too
    and pushes its summary under "reduce".

    Deferred by default: once the job is submitted, the task waits in the triggerer and frees its
    worker slot. The task fails when the job fails, with the runner's error. `duckless_settings`
    overrides the DUCKLESS_* settings of the environment (project, region, bucket,
    service_account, image).
    """

    template_fields: Sequence[str] = (
        "source",
        "code",
        "env",
        "machine",
        "image",
        "command",
        "name",
        "partitions",
        "partition_values",
        "reduce",
        "reduce_machine",
    )
    ui_color = "#2f7bff"

    def __init__(
        self,
        *,
        source: str | Sequence[str] | None = None,
        code: str | None = None,
        machine: str = "n2-highmem-16",
        spot: bool = False,
        local_ssd_count: int | None = None,
        env: Mapping[str, str] | None = None,
        on: str = "auto",
        image: str | None = None,
        command: Sequence[str] = (),
        name: str | None = None,
        max_run_seconds: int = 3 * 3600,
        partitions: str | None = None,
        partition_values: str | Sequence[str] = (),
        workers: int | None = None,
        partitions_per_task: int | None = None,
        reduce: str | Sequence[str] | None = None,
        reduce_machine: str | None = None,
        duckless_settings: Mapping[str, str] | None = None,
        deferrable: bool = True,
        poll_seconds: float = 30,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.source = source if source is None or isinstance(source, str) else list(source)
        self.code = code
        self.machine = machine
        self.spot = spot
        self.local_ssd_count = local_ssd_count
        self.env = dict(env or {})
        self.on = on
        self.image = image
        self.command = list(command)
        self.name = name
        self.max_run_seconds = max_run_seconds
        self.partitions = partitions
        self.partition_values = partition_values if isinstance(partition_values, str) else list(partition_values)
        self.workers = workers
        self.partitions_per_task = partitions_per_task
        self.reduce = reduce if reduce is None or isinstance(reduce, str) else list(reduce)
        self.reduce_machine = reduce_machine
        self.duckless_settings = dict(duckless_settings or {})
        self.deferrable = deferrable
        self.poll_seconds = poll_seconds
        self.job_id: str | None = None

    def _client(self) -> duckless.Client:
        return duckless.Client.from_env(**self.duckless_settings)

    def execute(self, context: Any) -> dict[str, Any] | None:
        client = self._client()
        # Airflow 3 raises on `self.dag` for a task outside a DAG (tests, a bare operator).
        dag_file = self.dag.fileloc if self.has_dag() else None
        code = resolve_path(self.code, dag_file)
        status = client.run(
            resolve_sources(self.source, dag_file),
            **({"code": code} if code else {}),  # duckless < 0.10 has no `code`
            **fan_out_arguments(
                self.partitions,
                self.partition_values,
                self.workers,
                self.partitions_per_task,
                resolve_sources(self.reduce, dag_file),
                self.reduce_machine,
            ),
            machine=self.machine,
            spot=self.spot,
            local_ssd_count=self.local_ssd_count,
            env={k: str(v) for k, v in self.env.items()},
            on=self.on,
            image=self.image,
            command=tuple(self.command),
            name=self.name or self.task_id,
            max_run_seconds=self.max_run_seconds,
        )
        self.job_id = status.job_id
        self.log.info("DuckLess job %s submitted on %s (%s)", status.job_id, status.executor.value, status.machine)
        if self.deferrable:
            self.defer(
                trigger=DuckLessJobTrigger(status.job_id, self.duckless_settings, self.poll_seconds),
                method_name="execute_complete",
            )
        summary = self._finish(client, status.job_id, timeout_seconds=None)
        return self._then_reduce(client, summary)

    def execute_complete(self, context: Any, event: dict[str, Any]) -> dict[str, Any]:
        client = self._followed(event)
        summary = self._finish(client, event["job_id"], timeout_seconds=SETTLE_TIMEOUT_SECONDS)
        return self._then_reduce(client, summary)

    def execute_reduce_complete(
        self, context: Any, event: dict[str, Any], partitions: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        client = self._followed(event)
        reduce = self._finish(client, event["job_id"], timeout_seconds=SETTLE_TIMEOUT_SECONDS)
        return {**(partitions or {}), "reduce": reduce}

    def _followed(self, event: dict[str, Any]) -> duckless.Client:
        self.job_id = event["job_id"]
        if event["state"] == "ERROR":
            raise AirflowException(f"could not follow DuckLess job {event['job_id']}: {event.get('error')}")
        return self._client()

    def _then_reduce(self, client: duckless.Client, summary: dict[str, Any]) -> dict[str, Any]:
        """The partitions all succeeded (_finish raised otherwise): run the reduce and wait for it."""
        if not self.reduce:
            return summary
        status = client.reduce(summary["job_id"])
        self.job_id = status.job_id
        self.log.info("DuckLess reduce %s submitted on %s (%s)", status.job_id, status.executor.value, status.machine)
        if self.deferrable:
            self.defer(
                trigger=DuckLessJobTrigger(status.job_id, self.duckless_settings, self.poll_seconds),
                method_name="execute_reduce_complete",
                kwargs={"partitions": summary},
            )
        return {**summary, "reduce": self._finish(client, status.job_id, timeout_seconds=None)}

    def _finish(self, client: duckless.Client, job_id: str, timeout_seconds: float | None) -> dict[str, Any]:
        try:
            report = client.wait(job_id, poll_seconds=self.poll_seconds, timeout_seconds=timeout_seconds, check=True)
        except duckless.JobFailedError as failed:
            raise AirflowException(str(failed)) from failed
        summary = job_summary(report)
        self.log.info("DuckLess job %s %s in %s s", job_id, summary["state"], summary["seconds"])
        return summary

    def on_kill(self) -> None:
        """Synchronous mode: a killed task cancels its job, so no VM keeps running for nothing."""
        if self.job_id:
            self.log.info("Cancelling DuckLess job %s", self.job_id)
            self._client().cancel(self.job_id)
