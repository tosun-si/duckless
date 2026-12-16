"""Executor on Cloud Run Jobs: one Cloud Run job per DuckLess job, sized like the requested machine.

Cloud Run cannot change CPU or memory per execution, so each DuckLess job gets its own Cloud Run
job (named after the job id) and a single execution. It starts in seconds but has no local disk:
DuckDB spills to an in-memory /tmp, so it is meant for jobs that fit in memory.
"""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime

from google.api_core.exceptions import NotFound
from google.cloud import run_v2

from duckless.core.errors import JobNotFoundError
from duckless.core.job import JobEvent, JobKind, JobSpec, JobState, JobStatus, TaskCounts
from duckless.core.routing import CLOUD_RUN_MEMORY_FRACTION, CloudRunShape, ExecutorKind, cloud_run_shape
from duckless.settings import Settings

# No local disk: leave room for the in-memory /tmp and Python next to DuckDB.
MEMORY_FRACTION = str(CLOUD_RUN_MEMORY_FRACTION)
# Measured on Cloud Run: the first GCS call over gRPC waits ~37 s before falling back (51.7 s vs
# 14.5 s for the same job), so Cloud Run jobs default to HTTP.
GCS_GRPC = "false"


# ---------- pure ----------


def container_invocation(spec: JobSpec) -> tuple[list[str], list[str]]:
    """(command, args), same contract as Batch: a command job replaces the image entrypoint."""
    if spec.kind is JobKind.COMMAND:
        return [spec.command[0]], list(spec.command[1:])
    return [], list(spec.runner_args)


def vpc_access(settings: Settings) -> run_v2.VpcAccess | None:
    """Direct VPC egress to reach the DuckLake catalog's private IP; Google APIs keep their usual path."""
    if settings.lake is None:
        return None
    return run_v2.VpcAccess(
        network_interfaces=[
            run_v2.VpcAccess.NetworkInterface(network=settings.network, subnetwork=settings.subnetwork)
        ],
        egress=run_v2.VpcAccess.VpcEgress.PRIVATE_RANGES_ONLY,
    )


def build_job(spec: JobSpec, settings: Settings) -> run_v2.Job:
    shape = cloud_run_shape(spec.machine)
    if shape is None:
        raise ValueError(f"{spec.machine.name} does not fit Cloud Run Jobs")
    command, args = container_invocation(spec)
    defaults = {
        "DUCKLESS_MEMORY_FRACTION": MEMORY_FRACTION,
        "DUCKLESS_GCS_GRPC": GCS_GRPC,
        # The container sees the host's CPUs; DuckDB must use the vCPUs the job pays for.
        "DUCKLESS_THREADS": str(shape.cpu),
    }
    env = {**defaults, **dict(spec.env), "GOOGLE_CLOUD_PROJECT": settings.project}
    container = run_v2.Container(
        image=spec.image,
        command=command,
        args=args,
        env=[run_v2.EnvVar(name=k, value=v) for k, v in env.items()],
        resources=run_v2.ResourceRequirements(limits=shape.limits),
    )
    return run_v2.Job(
        labels={"app": "duckless", "duckless-kind": spec.kind.value},
        template=run_v2.ExecutionTemplate(
            task_count=spec.task_count,
            **({"parallelism": spec.parallelism} if spec.task_count > 1 else {}),
            template=run_v2.TaskTemplate(
                containers=[container],
                max_retries=0,  # no Spot preemption here; a failed job is a real failure
                timeout=f"{spec.max_run_seconds}s",
                service_account=settings.service_account,
                execution_environment=run_v2.ExecutionEnvironment.EXECUTION_ENVIRONMENT_GEN2,
                vpc_access=vpc_access(settings),
            ),
        ),
    )


def execution_path(job: run_v2.Job) -> str | None:
    """Full resource name of the job's latest execution (the job only keeps its short name)."""
    name = job.latest_created_execution.name
    if not name:
        return None
    return name if name.startswith("projects/") else f"{job.name}/executions/{name}"


def execution_state(execution: run_v2.Execution | None) -> JobState:
    """Ended once it has a completion time or every task ended; until then RUNNING from its first
    task on, even between two tasks (running_count drops to 0 while the next one starts)."""
    if execution is None:
        return JobState.QUEUED
    total = max(execution.task_count, 1)
    done = execution.succeeded_count, execution.failed_count, execution.cancelled_count
    if execution.completion_time is None and sum(done) < total:
        started = execution.running_count or execution.succeeded_count or execution.failed_count
        return JobState.RUNNING if started else JobState.SCHEDULED
    if execution.succeeded_count >= total:
        return JobState.SUCCEEDED
    return JobState.CANCELLED if execution.cancelled_count else JobState.FAILED


def shape_from_limits(limits: Mapping[str, str]) -> CloudRunShape | None:
    """The size DuckLess gave the job (`{"cpu": "4", "memory": "16Gi"}`); None for any other format."""
    cpu, memory = limits.get("cpu", ""), limits.get("memory", "")
    if not cpu.isdigit() or not memory.endswith("Gi") or not memory[:-2].isdigit():
        return None
    return CloudRunShape(int(cpu), int(memory[:-2]))


def status_from(
    job: run_v2.Job, execution: run_v2.Execution | None, machine: str, shape: CloudRunShape | None = None
) -> JobStatus:
    start, end = (execution.start_time, execution.completion_time) if execution else (None, None)
    run_seconds = (end - start).total_seconds() if start and end and end.year > 1970 else None
    events = tuple(
        JobEvent(
            at=c.last_transition_time,
            description=f"{c.type_}: {c.state.name.removeprefix('CONDITION_')} {c.message}".strip(),
        )
        for c in (execution.conditions if execution else ())
        if c.last_transition_time and c.last_transition_time.year > 1970
    )
    total = execution.task_count if execution else 1
    return JobStatus(
        tasks=TaskCounts(total, execution.succeeded_count, execution.failed_count, execution.running_count)
        if execution and total > 1
        else None,
        job_id=job.name.rsplit("/", 1)[-1],
        uid=execution.name.rsplit("/", 1)[-1] if execution else "",
        state=execution_state(execution),
        machine=machine,
        spot=False,
        created_at=job.create_time or datetime.now(UTC),
        run_seconds=run_seconds,
        events=events,
        executor=ExecutorKind.CLOUD_RUN,
        # Billed per instance second, from start to completion; no Spot, no local disk.
        billed_seconds=run_seconds,
        cloud_run_shape=shape,
    )


def task_seconds(tasks: Iterable[run_v2.Task]) -> float:
    """Billed per instance second: a fan-out job pays each task from start to completion, not the
    execution's span (tasks run side by side)."""
    return sum(
        (t.completion_time - t.start_time).total_seconds()
        for t in tasks
        if t.start_time and t.completion_time and t.completion_time.year > 1970
    )


def job_status(job: run_v2.Job, execution: run_v2.Execution | None) -> JobStatus:
    limits = job.template.template.containers[0].resources.limits
    machine = f"cloudrun {limits.get('cpu')} vCPU / {limits.get('memory')}"
    return status_from(job, execution, machine, shape_from_limits(limits))


def is_duckless(job: run_v2.Job) -> bool:
    return job.labels.get("app") == "duckless"


def job_id_of_execution(execution: run_v2.Execution) -> str:
    """projects/p/locations/r/jobs/<job id>/executions/<execution>"""
    return execution.name.split("/jobs/", 1)[-1].split("/", 1)[0]


def latest_by_job(executions: Iterable[run_v2.Execution]) -> dict[str, run_v2.Execution]:
    """Each job's most recent execution (DuckLess runs one per job)."""
    ordered = sorted(executions, key=lambda execution: execution.create_time)
    return {job_id_of_execution(execution): execution for execution in ordered}


# ---------- adapter ----------


class CloudRunExecutor:
    def __init__(
        self,
        jobs: run_v2.JobsClient,
        executions: run_v2.ExecutionsClient,
        settings: Settings,
        tasks: run_v2.TasksClient | None = None,
    ) -> None:
        self._jobs = jobs
        self._executions = executions
        self._settings = settings
        self._tasks = tasks

    def _status(self, job: run_v2.Job, execution: run_v2.Execution | None) -> JobStatus:
        """A fan-out job that ended is billed from its tasks (one list call)."""
        status = job_status(job, execution)
        if status.tasks is None or not status.state.is_terminal or execution is None or self._tasks is None:
            return status
        billed = task_seconds(self._tasks.list_tasks(parent=execution.name))
        return replace(status, billed_seconds=billed or status.billed_seconds)

    def _parent(self) -> str:
        return f"projects/{self._settings.project}/locations/{self._settings.region}"

    def _job(self, job_id: str) -> run_v2.Job:
        try:
            return self._jobs.get_job(name=f"{self._parent()}/jobs/{job_id}")
        except NotFound as e:
            raise JobNotFoundError(job_id) from e

    def _latest_execution(self, job: run_v2.Job) -> run_v2.Execution | None:
        name = execution_path(job)
        return self._executions.get_execution(name=name) if name else None

    def submit(self, spec: JobSpec) -> JobStatus:
        self._jobs.create_job(parent=self._parent(), job_id=spec.job_id, job=build_job(spec, self._settings)).result()
        self._jobs.run_job(name=f"{self._parent()}/jobs/{spec.job_id}")  # returns once the execution exists
        return self.get(spec.job_id)

    def get(self, job_id: str) -> JobStatus:
        job = self._job(job_id)
        return self._status(job, self._latest_execution(job))

    def recent(self, limit: int) -> tuple[JobStatus, ...]:
        """Two list calls whatever the number of jobs: the jobs, then the executions of every job."""
        jobs = sorted(
            filter(is_duckless, self._jobs.list_jobs(parent=self._parent())),
            key=lambda job: job.create_time,
            reverse=True,
        )[:limit]
        if not jobs:
            return ()
        executions = latest_by_job(self._executions.list_executions(parent=f"{self._parent()}/jobs/-"))
        return tuple(self._status(job, executions.get(job.name.rsplit("/", 1)[-1])) for job in jobs)

    def cancel(self, job_id: str) -> None:
        execution = self._latest_execution(self._job(job_id))
        if execution is not None:
            self._executions.cancel_execution(name=execution.name)
