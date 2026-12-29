"""Retry of a fan-out job: a new job that runs again only the partitions that failed or left no
metrics, with the same code, image, machine and variables.

What it needs is saved at submit time next to the partitions (runs/<id>/job.json): the sources
uploaded for the first run stay in its run directory, so a retry uploads nothing but the list of
partitions to run again.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from duckless.core.errors import InvalidJobError
from duckless.core.fanout import Partition
from duckless.core.job import JobKind, JobSpec
from duckless.core.machine import MachineType
from duckless.core.routing import ExecutorKind

SUBMISSION_DOCUMENT = "job.json"
PARTITIONS_DOCUMENT = "partitions.json"


def submission_document(
    spec: JobSpec, *, name: str, user_env: Mapping[str, str], partitions_per_task: int | None
) -> dict[str, Any]:
    """What a retry needs to submit the same job again, once its sources are uploaded."""
    return {
        "name": name,
        "image": spec.image,
        "machine": spec.machine.name,
        "spot": spec.spot,
        "local_ssd_count": spec.local_ssd_count,
        "max_run_seconds": spec.max_run_seconds,
        "executor": spec.executor.value,
        "stages": list(spec.stages),
        "code_uri": spec.code_uri,
        "env": dict(user_env),
        "workers": spec.parallelism,
        "partitions_per_task": partitions_per_task,
    }


def failed_partitions(document: Mapping[str, Any], metrics: Sequence[Mapping[str, Any]]) -> tuple[int, ...]:
    """Indices of the partitions that failed or left no metrics (cancelled, killed, never started)."""
    succeeded = {m.get("partition") for m in metrics if m.get("status") == "succeeded"}
    return tuple(i for i, entry in enumerate(document["partitions"]) if entry["name"] not in succeeded)


def retry_partitions(document: Mapping[str, Any], indices: Sequence[int]) -> tuple[Partition, ...]:
    entries = document["partitions"]
    return tuple(Partition(entries[i]["uri"], entries[i]["name"], entries[i].get("size_bytes")) for i in indices)


def retry_partitions_document(
    document: Mapping[str, Any], indices: Sequence[int], groups: Sequence[Sequence[int]], retry_of: str
) -> dict[str, Any]:
    """The partitions to run again, each with the variables of the first run (PARTITION_INDEX included)."""
    return {
        "partitions": [document["partitions"][i] for i in indices],
        "tasks": [list(group) for group in groups],
        "retry_of": retry_of,
    }


def submitted_spec(
    submitted: Mapping[str, Any],
    *,
    job_id: str,
    task_count: int = 1,
    parallelism: int = 1,
    partitions_uri: str | None = None,
) -> JobSpec:
    """A job submitted again from what job.json recorded (a retry, a reduce); its env is filled after."""
    try:
        return JobSpec(
            job_id=job_id,
            kind=JobKind.STAGES,
            image=submitted["image"],
            machine=MachineType.parse(submitted["machine"]),
            spot=submitted["spot"],
            local_ssd_count=submitted["local_ssd_count"],
            max_run_seconds=submitted["max_run_seconds"],
            executor=ExecutorKind(submitted["executor"]),
            stages=tuple(submitted["stages"]),
            code_uri=submitted.get("code_uri"),
            task_count=task_count,
            parallelism=parallelism,
            partitions_uri=partitions_uri,
        )
    except (KeyError, ValueError, TypeError) as e:
        raise InvalidJobError(f"cannot read how the job was submitted (job.json): {e}") from e
