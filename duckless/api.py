"""Python API: run DuckLess jobs from code (orchestrators, scripts, notebooks).

    import duckless

    client = duckless.Client.from_env()       # the DUCKLESS_* settings, as the CLI reads them
    job = client.run("checks.py", machine="n2-highmem-8", spot=True, env={"DAY": "2026-10-20"})
    job = client.run(["prepare.sql", "my_project.jobs.score"], code="src")   # stages, a module
    report = client.wait(job.job_id, check=True)
    print(report.status.state, report.metrics["seconds"])

The same services as the CLI, without the terminal: nothing is printed, results are immutable.
"""

import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from duckless.core.errors import DucklessError
from duckless.core.job import JobReport, JobRequest, JobState, JobStatus, LogLine
from duckless.core.reduce import reduce_request
from duckless.core.routing import Placement
from duckless.core.sizing import AUTO
from duckless.settings import Settings
from duckless.wiring import Services, gcp_services

POLL_SECONDS = 10
# Batch fills the run duration and the last events a few seconds after the final state.
SETTLE_SECONDS = 5
SETTLE_ATTEMPTS = 6


class JobFailedError(DucklessError):
    """`wait(check=True)` on a job that did not succeed."""

    def __init__(self, report: JobReport) -> None:
        error = (report.metrics or {}).get("error")
        super().__init__(f"job {report.status.job_id} {report.status.state}" + (f": {error}" if error else ""))
        self.report = report


class JobTimeoutError(DucklessError):
    """`wait(timeout_seconds=...)` ran out before the job ended. The job keeps running: cancel it if needed."""

    def __init__(self, job_id: str, state: JobState, timeout_seconds: float) -> None:
        super().__init__(f"job {job_id} still {state} after {timeout_seconds:g} s")
        self.job_id = job_id


def wait_for_job(
    get_job: Callable[[str], JobReport],
    job_id: str,
    *,
    poll_seconds: float = POLL_SECONDS,
    timeout_seconds: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> JobReport:
    """Polls until the job ends, then until its run duration is filled in; never cancels it."""
    deadline = None if timeout_seconds is None else clock() + timeout_seconds
    report = get_job(job_id)
    while not report.status.state.is_terminal:
        if deadline is not None and clock() >= deadline:
            raise JobTimeoutError(job_id, report.status.state, timeout_seconds)
        sleep(poll_seconds)
        report = get_job(job_id)
    for _ in range(SETTLE_ATTEMPTS):
        if report.status.run_seconds is not None:
            break
        sleep(SETTLE_SECONDS)
        report = get_job(job_id)
    return report


@dataclass(frozen=True, slots=True)
class Client:
    services: Services

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **overrides: str | None) -> "Client":
        """Settings from DUCKLESS_* (the process environment by default); keyword overrides win:
        project, region, bucket, service_account, image, network, subnetwork."""
        return cls(gcp_services(Settings.from_env(os.environ if env is None else env, **overrides)))

    def run(
        self,
        source: str | Path | Sequence[str | Path] | None = None,
        *,
        code: str | Path | None = None,
        machine: str = "n2-highmem-16",
        spot: bool = False,
        local_ssd_count: int | None = None,
        env: Mapping[str, str] | None = None,
        on: str = "auto",
        image: str | None = None,
        command: tuple[str, ...] | list[str] = (),
        max_run_seconds: int = 3 * 3600,
        name: str | None = None,
        partitions: str | None = None,
        partition_values: Sequence[str] = (),
        workers: int | None = None,
        partitions_per_task: int | None = None,
        reduce: str | Path | Sequence[str | Path] = (),
        reduce_machine: str | None = None,
    ) -> JobStatus:
        """Submits a job and returns at once: sources for the runner, or an image and a command.

        A source is a .sql / .py file or a Python module name (`my_project.jobs.score`); a list of
        them runs in order in one DuckDB session. `code` is a local directory put on the job's
        Python path (like PYTHONPATH); `image` a runner image with your project installed.
        `partitions="gs://raw/events/date=*"` (or `partition_values=["FR", "DE"]`) runs them once per
        partition, `workers` machines at a time (8 by default); small partitions are grouped into
        tasks, `partitions_per_task=1` keeps one partition per task. `reduce="summary.sql"` is saved
        with the job and run by `reduce(job_id)` once every partition has succeeded: it reads what the
        partitions wrote to ${PARTITION_OUTPUT}, under ${PARTITIONS_OUTPUT}.
        `machine="auto"` sizes it from the memory its previous runs used (same name)."""
        single = source is None or isinstance(source, str | Path)
        request = JobRequest(
            machine=machine,
            source=source if single else None,
            sources=() if single else tuple(source),
            code=Path(code) if code is not None else None,
            partitions=partitions,
            partition_values=tuple(partition_values),
            workers=workers,
            partitions_per_task=partitions_per_task,
            reduce=(reduce,) if isinstance(reduce, str | Path) else tuple(reduce),
            reduce_machine=reduce_machine,
            image=image,
            command=tuple(command),
            spot=spot,
            local_ssd_count=local_ssd_count,
            env=dict(env or {}),
            max_run_seconds=max_run_seconds,
            name=name,
            placement=Placement(on),
        )
        if request.machine == AUTO:
            request = replace(request, machine=self.services.size_job(request).machine)
        reduce_step = reduce_request(request)
        if reduce_step and reduce_step.machine == AUTO:
            request = replace(request, reduce_machine=self.services.size_job(reduce_step).machine)
        return self.services.run_job(request)

    def status(self, job_id: str) -> JobReport:
        """State and timeline; the runner's metrics once the job is over."""
        return self.services.get_job(job_id)

    def wait(
        self,
        job_id: str,
        *,
        poll_seconds: float = POLL_SECONDS,
        timeout_seconds: float | None = None,
        check: bool = False,
    ) -> JobReport:
        """Blocks until the job ends. `check=True` raises JobFailedError unless it succeeded."""
        report = wait_for_job(self.services.get_job, job_id, poll_seconds=poll_seconds, timeout_seconds=timeout_seconds)
        if check and report.status.state is not JobState.SUCCEEDED:
            raise JobFailedError(report)
        return report

    def list(self, limit: int = 20) -> tuple[JobReport, ...]:
        """Recent jobs of the region, newest first, with the cost of the ended ones (no metrics)."""
        return self.services.list_jobs(limit)

    def retry(self, job_id: str, workers: int | None = None) -> JobStatus:
        """Runs again, as a new job, the partitions of an ended fan-out job that failed or left no
        metrics; the ones that succeeded are not run again."""
        return self.services.retry_job(job_id, workers)

    def reduce(self, job_id: str) -> JobStatus:
        """Runs, as a new job, the reduce given at submit time, once every partition of the fan-out job
        (or of its retry) has succeeded; it reads their outputs under ${PARTITIONS_OUTPUT}."""
        return self.services.reduce_job(job_id)

    def cancel(self, job_id: str) -> None:
        self.services.cancel_job(job_id)

    def logs(self, job_id: str, since: datetime | None = None) -> tuple[LogLine, ...]:
        """The runner's log lines (Cloud Logging), oldest first."""
        return self.services.job_logs(job_id, since)
