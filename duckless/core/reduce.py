"""Reduce: one more job, once every partition of a fan-out job has succeeded, reading what they wrote.

Each partition writes its intermediate output under ${PARTITION_OUTPUT}, a directory of the run
(runs/<id>/output/<partition>/, deleted with the run's other files); the reduce reads them all
under ${PARTITIONS_OUTPUT}. Its sources are uploaded with the fan-out job's and its submission is
saved in job.json: `duckless reduce <id>` needs no local file, and the partitions a retry runs
again write where the first run's did.
"""

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from duckless.core.job import JobKind, JobRequest, JobSpec, job_name, job_stages, plan_job

REDUCE_SUFFIX = "-reduce"
OUTPUTS_KEY = "outputs"  # in job.json: the root of the partitions' outputs
REDUCE_KEY = "reduce"  # in job.json: the reduce's submission


def reduce_request(request: JobRequest) -> JobRequest | None:
    """The reduce of a fan-out request: its sources, on the partitions' machine unless another is
    given, with the same code, image, Spot and variables. None without --reduce."""
    if not request.reduce:
        return None
    return JobRequest(
        machine=request.reduce_machine or request.machine,
        sources=request.reduce,
        code=request.code,
        image=request.image,
        spot=request.spot,
        local_ssd_count=None if request.reduce_machine else request.local_ssd_count,
        env=request.env,
        max_run_seconds=request.max_run_seconds,
        name=f"{job_name(request)}{REDUCE_SUFFIX}",
        placement=request.placement,
    )


def plan_reduce(
    request: JobRequest, *, default_image: str, now: datetime, nonce: str, is_file: Callable[[str], bool]
) -> JobSpec:
    """Validated like any job, always as stages: its files are uploaded next to the fan-out job's."""
    spec = plan_job(request, default_image=default_image, now=now, nonce=nonce, is_file=is_file)
    stages = job_stages(request, is_file)
    return replace(spec, kind=JobKind.STAGES, source_uri=None, stages=tuple(s.runner_arg() for s in stages))


def reduce_env(submitted: Mapping[str, Any], job_id: str) -> dict[str, str]:
    """The reduce's variables: the user's, where the partitions wrote, and the fan-out job it follows."""
    return {
        **(submitted[REDUCE_KEY].get("env") or {}),
        "PARTITIONS_OUTPUT": submitted[OUTPUTS_KEY],
        "MAP_JOB_ID": job_id,
    }
