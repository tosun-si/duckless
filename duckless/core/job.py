"""A DuckLess job: what is asked, what is submitted, where it stands."""

import keyword
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from duckless.core.errors import InvalidJobError
from duckless.core.fanout import check_partitions_per_task, workers_for
from duckless.core.machine import MachineType, resolve_machine, validate_local_ssd_count
from duckless.core.routing import CloudRunShape, ExecutorKind, Placement, choose_executor, cloud_run_shape

if TYPE_CHECKING:  # duckless.core.cost prices a JobStatus
    from duckless.core.cost import CostEstimate

MAX_JOB_ID_LENGTH = 63


class JobKind(StrEnum):
    SQL = "sql"  # a .sql file run by the default runner
    PYTHON = "py"  # a .py file run by the default runner, duckless_runtime.connect() available
    STAGES = "stages"  # several sources, or a Python module, run one after the other in one DuckDB session
    COMMAND = "command"  # any image + command (dbt build, …)


class StageKind(StrEnum):
    SQL = "sql"
    PYTHON = "py"
    MODULE = "mod"  # a Python module, run like `python -m package.module`


FILE_STAGES = {".sql": StageKind.SQL, ".py": StageKind.PYTHON}


@dataclass(frozen=True, slots=True)
class Stage:
    """One source of a job: a local .sql / .py file, or the dotted name of a Python module."""

    kind: StageKind
    ref: str

    @property
    def is_file(self) -> bool:
        return self.kind is not StageKind.MODULE

    @property
    def name(self) -> str:
        return Path(self.ref).stem if self.is_file else self.ref.rsplit(".", 1)[-1]

    def runner_arg(self, uri: str | None = None) -> str:
        """`kind:where`, where = the uploaded file's URI or the module name."""
        return f"{self.kind.value}:{uri or self.ref}"


class JobState(StrEnum):
    QUEUED = "QUEUED"
    SCHEDULED = "SCHEDULED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"

    @property
    def is_terminal(self) -> bool:
        return self in {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}


@dataclass(frozen=True, slots=True)
class JobRequest:
    """What the user asks: sources for the default runner (`source`, or several in `sources`), or an
    image + command. A source is a .sql / .py file or a Python module name; `code` is a local
    directory put on the job's Python path, like PYTHONPATH."""

    machine: str
    source: Path | str | None = None
    sources: tuple[Path | str, ...] = ()
    code: Path | None = None
    image: str | None = None
    # Fan-out: run once per partition, `workers` at a time; small partitions are grouped into tasks.
    partitions: str | None = None  # gs://bucket/path/key=*
    partition_values: tuple[str, ...] = ()
    workers: int | None = None
    partitions_per_task: int | None = None  # None = grouped automatically (fanout.task_groups)
    # Run once every partition has succeeded, reading their outputs (duckless.core.reduce).
    reduce: tuple[Path | str, ...] = ()
    reduce_machine: str | None = None  # None = the partitions' machine
    command: tuple[str, ...] = ()
    spot: bool = False
    local_ssd_count: int | None = None  # None = smallest count the machine accepts
    env: Mapping[str, str] = field(default_factory=dict)
    max_run_seconds: int = 3 * 3600
    name: str | None = None
    placement: Placement = Placement.AUTO


@dataclass(frozen=True, slots=True)
class JobSpec:
    """What is submitted: fully resolved and validated."""

    job_id: str
    kind: JobKind
    image: str
    machine: MachineType
    spot: bool
    local_ssd_count: int
    max_run_seconds: int
    source_uri: str | None = None
    command: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    executor: ExecutorKind = ExecutorKind.BATCH
    stages: tuple[str, ...] = ()  # runner args of a STAGES job, `kind:where`
    code_uri: str | None = None
    task_count: int = 1  # a fan-out job: one task per group of partitions
    parallelism: int = 1
    partitions_uri: str | None = None

    def __post_init__(self) -> None:
        if not job_id_is_valid(self.job_id):
            raise InvalidJobError(f"invalid job id '{self.job_id}'")
        if self.kind is JobKind.COMMAND and not self.command:
            raise InvalidJobError("a command job needs a command")
        if self.kind is JobKind.STAGES and not self.stages:
            raise InvalidJobError("a stages job needs at least one stage")
        if self.kind in (JobKind.SQL, JobKind.PYTHON) and not self.source_uri:
            raise InvalidJobError(f"a {self.kind} job needs a source file")
        if self.max_run_seconds <= 0:
            raise InvalidJobError("max_run_seconds must be positive")
        if self.task_count < 1 or not 1 <= self.parallelism <= self.task_count:
            raise InvalidJobError("a job needs 1 <= parallelism <= task_count")
        if self.task_count > 1 and (self.kind is not JobKind.STAGES or not self.partitions_uri):
            raise InvalidJobError("only a fan-out job (stages and partitions) runs several tasks")
        if self.executor is ExecutorKind.CLOUD_RUN:
            if self.local_ssd_count or self.spot or cloud_run_shape(self.machine) is None:
                raise InvalidJobError(f"{self.machine.name} with Spot or local SSD cannot run on Cloud Run Jobs")
        else:
            validate_local_ssd_count(self.machine, self.local_ssd_count)

    @property
    def runner_args(self) -> tuple[str, ...]:
        """Container args: the runner's `sql|py <uri>`, `stages [--code <uri>] <kind:where>…`, or the
        user's own command. One file keeps the `sql|py` form, which runner images before 0.10 read."""
        if self.kind is JobKind.COMMAND:
            return self.command
        if self.kind is JobKind.STAGES:
            options = (
                *(("--code", self.code_uri) if self.code_uri else ()),
                *(("--partitions", self.partitions_uri) if self.partitions_uri else ()),
            )
            return ("stages", *options, *self.stages)
        return (self.kind.value, self.source_uri or "")


@dataclass(frozen=True, slots=True)
class JobEvent:
    at: datetime
    description: str


@dataclass(frozen=True, slots=True)
class TaskCounts:
    """Tasks of a fan-out job (each a group of partitions) by state."""

    total: int
    succeeded: int = 0
    failed: int = 0
    running: int = 0

    @property
    def pending(self) -> int:
        return max(self.total - self.succeeded - self.failed - self.running, 0)


@dataclass(frozen=True, slots=True)
class JobStatus:
    job_id: str
    uid: str
    state: JobState
    machine: str
    spot: bool
    created_at: datetime
    run_seconds: float | None = None
    events: tuple[JobEvent, ...] = ()
    executor: ExecutorKind = ExecutorKind.BATCH
    # What the bill is made of, once the job has ended: machine time (boot and retries included,
    # unlike run_seconds), attached local SSD, the Cloud Run size.
    billed_seconds: float | None = None
    local_ssd_gb: int = 0
    cloud_run_shape: CloudRunShape | None = None
    tasks: TaskCounts | None = None  # a fan-out job's tasks; None for a job of one task


@dataclass(frozen=True, slots=True)
class JobReport:
    """Status, plus the runner's metrics and the estimated cost once the job is over."""

    status: JobStatus
    metrics: Mapping[str, Any] | None = None
    cost: "CostEstimate | None" = None


@dataclass(frozen=True, slots=True)
class LogLine:
    at: datetime
    severity: str
    message: str
    fields: Mapping[str, Any] = field(default_factory=dict)


# ---------- rules ----------


def job_id_is_valid(job_id: str) -> bool:
    """Batch job ids: ^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$"""
    return (
        0 < len(job_id) <= MAX_JOB_ID_LENGTH
        and job_id[0].isalpha()
        and job_id[-1].isalnum()
        and all(c.islower() or c.isdigit() or c == "-" for c in job_id)
    )


# -<yyyymmdd-hhmmss>-<nonce4> after the head of every job id.
_JOB_ID_SUFFIX_LENGTH = 21
_JOB_ID_SUFFIX = re.compile(r"^-\d{8}-\d{6}-[0-9a-z]{4}$")


def job_id_head(name: str) -> str:
    """dl-<name>, cut so that the whole id stays a valid Batch id: what every run of a job shares."""
    slug = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
    return f"dl-{slug}"[: MAX_JOB_ID_LENGTH - _JOB_ID_SUFFIX_LENGTH].rstrip("-")


def new_job_id(name: str, now: datetime, nonce: str) -> str:
    """dl-<name>-<yyyymmdd-hhmmss>-<nonce4>, always a valid Batch id."""
    return f"{job_id_head(name)}-{now:%Y%m%d-%H%M%S}-{nonce[:4].lower()}"


def runs_of(head: str, job_ids: Iterable[str]) -> tuple[str, ...]:
    """Ids of the runs of the job with this head, newest first (the id holds the submit time).
    `dl-daily` does not match `dl-daily-revenue-…`."""
    runs = (i for i in job_ids if i.startswith(head) and _JOB_ID_SUFFIX.match(i[len(head) :]))
    return tuple(sorted(runs, key=lambda i: i[len(head) :], reverse=True))


def is_module_name(text: str) -> bool:
    return all(part.isidentifier() and not keyword.iskeyword(part) for part in text.split("."))


def parse_stage(source: Path | str, is_file: Callable[[str], bool]) -> Stage:
    """A .sql / .py path is a file (it must exist); a dotted name that is not a file is a module."""
    text = str(source)
    kind = FILE_STAGES.get(Path(text).suffix.lower())
    if kind is not None:
        if not is_file(text):
            raise InvalidJobError(f"{text}: no such file")
        return Stage(kind, text)
    if is_file(text) or not is_module_name(text):
        raise InvalidJobError(
            f"unsupported source '{text}': expected a .sql or .py file, or a Python module (package.module)"
        )
    return Stage(StageKind.MODULE, text)


def request_sources(request: JobRequest) -> tuple[Path | str, ...]:
    if request.source is not None and request.sources:
        raise InvalidJobError("give `source` or `sources`, not both")
    return (request.source,) if request.source is not None else tuple(request.sources)


def job_stages(request: JobRequest, is_file: Callable[[str], bool]) -> tuple[Stage, ...]:
    return tuple(parse_stage(source, is_file) for source in request_sources(request))


def is_fan_out(request: JobRequest) -> bool:
    return bool(request.partitions or request.partition_values)


def job_kind(request: JobRequest, stages: tuple[Stage, ...]) -> JobKind:
    if request.command and stages:
        raise InvalidJobError("give either sources or a command, not both")
    if request.partitions and request.partition_values:
        raise InvalidJobError("give --partitions or --partition-values, not both")
    if (request.workers or request.partitions_per_task) and not is_fan_out(request):
        raise InvalidJobError("--workers and --partitions-per-task go with --partitions or --partition-values")
    check_partitions_per_task(request.partitions_per_task)
    if request.reduce_machine and not request.reduce:
        raise InvalidJobError("--reduce-machine goes with --reduce")
    if request.reduce and not is_fan_out(request):
        raise InvalidJobError("--reduce goes with --partitions or --partition-values: it reads what they wrote")
    if request.command:
        if request.code:
            raise InvalidJobError("--code goes with sources; a command job brings its code in its image")
        if is_fan_out(request):
            raise InvalidJobError("partitions go with sources (`duckless run`), not with a command")
        return JobKind.COMMAND
    if not stages:
        raise InvalidJobError("nothing to run: give .sql / .py files, a Python module or a command")
    if any(not s.is_file for s in stages) and not (request.code or request.image):
        modules = ", ".join(s.ref for s in stages if not s.is_file)
        raise InvalidJobError(
            f"{modules}: not a .sql / .py file, so a Python module; ship its code with --code <directory> "
            "(like PYTHONPATH) or run it from --image <an image with the project installed>"
        )
    if len(stages) == 1 and stages[0].is_file and not request.code and not is_fan_out(request):
        return JobKind(stages[0].kind.value)  # the form runner images before 0.10 read
    return JobKind.STAGES


def job_name(request: JobRequest) -> str:
    """The name given, else the first source's (file stem, last part of a module), else the command's."""
    if request.name:
        return request.name
    sources = (request.source,) if request.source is not None else request.sources
    if sources:
        text = str(sources[0])
        return Path(text).stem if Path(text).suffix.lower() in FILE_STAGES else text.rsplit(".", 1)[-1]
    return request.command[0].rsplit("/", 1)[-1] if request.command else "job"


def merged_env(user_env: Mapping[str, str], runner_env: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """Runner keys win: user code must not redirect metrics or the work bucket by accident."""
    return tuple(sorted({**user_env, **runner_env}.items()))


def plan_job(
    request: JobRequest,
    *,
    default_image: str,
    now: datetime,
    nonce: str,
    is_file: Callable[[str], bool],
    task_count: int = 0,
) -> JobSpec:
    """Validated spec, before the sources are uploaded (their URIs are placeholders until then).
    A fan-out job runs `task_count` tasks (groups of partitions), `workers` at a time."""
    stages = job_stages(request, is_file)
    kind = job_kind(request, stages)
    task_count = task_count if is_fan_out(request) else 1
    if is_fan_out(request) and task_count < 1:
        raise InvalidJobError("a fan-out job needs at least one partition")
    parallelism = workers_for(request.workers, task_count) if is_fan_out(request) else 1
    executor = choose_executor(
        request.placement,
        MachineType.parse(request.machine),
        request.spot,
        request.local_ssd_count,
        tasks=task_count,
        parallelism=parallelism,
    )
    if executor is ExecutorKind.CLOUD_RUN:
        machine, local_ssd_count = MachineType.parse(request.machine), 0
    else:
        machine, local_ssd_count = resolve_machine(request.machine, request.local_ssd_count)
    return JobSpec(
        job_id=new_job_id(job_name(request), now, nonce),
        kind=kind,
        image=request.image or default_image,
        machine=machine,
        spot=request.spot,
        local_ssd_count=local_ssd_count,
        max_run_seconds=request.max_run_seconds,
        source_uri="pending-upload" if kind in (JobKind.SQL, JobKind.PYTHON) else None,
        command=request.command,
        executor=executor,
        stages=tuple(stage.runner_arg() for stage in stages) if kind is JobKind.STAGES else (),
        code_uri="pending-upload" if request.code else None,
        task_count=task_count,
        parallelism=parallelism,
        partitions_uri="pending-upload" if is_fan_out(request) else None,
    )
