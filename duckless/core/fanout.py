"""Fan-out: one job run once per partition, the partitions spread over tasks, `workers` at a time.

A partition is a GCS "directory" matched by a pattern (`gs://raw/events/date=*`) or a plain value
(`--partition-values FR,DE`). The job's sources see it through PARTITION_* variables.

A task runs a group of partitions one after the other: a Batch VM takes its next task only every
~20 s (measured), so one task per small partition would spend most of the job waiting.
"""

import fnmatch
import heapq
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from duckless.core.errors import InvalidJobError

MAX_PARTITIONS = 1000
DEFAULT_WORKERS = 8
# Tasks per worker when partitions are grouped: enough for the VMs to even out, few enough that
# the ~20 s between two tasks stays small next to the work.
TASKS_PER_WORKER = 4
_WILDCARD = re.compile(r"[*?\[]")
_ENV_KEY = re.compile(r"[^A-Z0-9]+")
_DIGITS = re.compile(r"(\d+)")


@dataclass(frozen=True, slots=True)
class Partition:
    uri: str  # gs://bucket/events/date=2026-12-01, or the value itself
    name: str  # date=2026-12-01 (relative to the pattern's fixed part), or the value
    size_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class PartitionPattern:
    bucket: str
    prefix: str  # fixed part of the path, "" or ending with "/"
    globs: tuple[str, ...]  # one per path level of a partition


def parse_pattern(pattern: str) -> PartitionPattern:
    """gs://bucket/fixed/path/key=*/... : the levels from the first wildcard on name a partition."""
    if not pattern.startswith("gs://"):
        raise InvalidJobError(f"--partitions {pattern}: expected gs://bucket/path/with/wildcards, e.g. date=*")
    bucket, _, path = pattern.removeprefix("gs://").strip("/").partition("/")
    levels = [level for level in path.split("/") if level]
    first = next((i for i, level in enumerate(levels) if _WILDCARD.search(level)), None)
    if not bucket or first is None:
        raise InvalidJobError(f"--partitions {pattern}: no wildcard; give the partition level as a glob, e.g. date=*")
    prefix = "".join(f"{level}/" for level in levels[:first])
    return PartitionPattern(bucket, prefix, tuple(levels[first:]))


def match_partitions(pattern: PartitionPattern, objects: Iterable[tuple[str, int]]) -> tuple[Partition, ...]:
    """Groups the objects listed under the fixed prefix into the partitions the globs match, with
    their total size; a partition is a directory, so an object must sit below it."""
    depth = len(pattern.globs)

    def matches(levels: list[str]) -> bool:
        return len(levels) > depth and all(map(fnmatch.fnmatchcase, levels[:depth], pattern.globs))

    sizes: dict[str, int] = {}
    for name, size in objects:
        levels = name.removeprefix(pattern.prefix).split("/")
        if matches(levels):
            key = "/".join(levels[:depth])
            sizes[key] = sizes.get(key, 0) + size
    return tuple(
        Partition(f"gs://{pattern.bucket}/{pattern.prefix}{name}", name, sizes[name])
        for name in sorted(sizes, key=natural_key)
    )


def natural_key(name: str) -> tuple:
    """month=2 before month=10: digit runs compare as numbers."""
    return tuple(int(part) if part.isdigit() else part for part in _DIGITS.split(name))


def value_partitions(values: Sequence[str]) -> tuple[Partition, ...]:
    cleaned = tuple(dict.fromkeys(v.strip() for v in values if v.strip()))  # in order, without duplicates
    return tuple(Partition(value, value) for value in cleaned)


def check_partitions(partitions: Sequence[Partition], source: str) -> None:
    if not partitions:
        raise InvalidJobError(f"{source}: no partition found")
    if len(partitions) > MAX_PARTITIONS:
        raise InvalidJobError(
            f"{source}: {len(partitions)} partitions, more than {MAX_PARTITIONS}; pick a coarser level "
            "(month=* rather than day=*) or a narrower pattern"
        )


def workers_for(requested: int | None, partition_count: int) -> int:
    """At most one worker per partition; DEFAULT_WORKERS when not given."""
    if requested is not None and requested < 1:
        raise InvalidJobError("--workers must be at least 1")
    return min(requested or DEFAULT_WORKERS, partition_count)


def check_partitions_per_task(per_task: int | None) -> None:
    if per_task is not None and per_task < 1:
        raise InvalidJobError("--partitions-per-task must be at least 1")


def task_groups(
    partitions: Sequence[Partition], workers: int, per_task: int | None = None
) -> tuple[tuple[int, ...], ...]:
    """The partitions (indices) each task runs. One partition per task while that makes at most
    TASKS_PER_WORKER tasks per worker; past that, workers x TASKS_PER_WORKER groups (or one group
    per `per_task` partitions), filled largest partition first into the lightest group. The
    heaviest group comes first: tasks start in order, so the longest ones start early."""
    check_partitions_per_task(per_task)
    count = len(partitions)
    groups = math.ceil(count / per_task) if per_task else min(count, workers * TASKS_PER_WORKER)
    if groups >= count:
        return tuple((i,) for i in range(count))
    sizes = [p.size_bytes or 0 for p in partitions]
    members: list[list[int]] = [[] for _ in range(groups)]
    lightest = [(0, 0, g) for g in range(groups)]  # (bytes, partitions, group)
    for i in sorted(range(count), key=lambda i: (-sizes[i], i)):
        load, n, g = heapq.heappop(lightest)
        members[g].append(i)
        heapq.heappush(lightest, (load + sizes[i], n + 1, g))
    by_load = sorted(members, key=lambda m: (-sum(sizes[i] for i in m), min(m)))
    return tuple(tuple(sorted(m)) for m in by_load)


def hive_keys(name: str) -> tuple[tuple[str, str], ...]:
    """`country=FR/date=2026-12-01` -> (("COUNTRY", "FR"), ("DATE", "2026-12-01")); other levels skipped."""
    pairs = (level.partition("=") for level in name.split("/"))
    return tuple((_ENV_KEY.sub("_", key.upper()).strip("_"), value) for key, sep, value in pairs if sep and key)


def partition_env(partition: Partition, index: int, total: int, outputs: str | None = None) -> dict[str, str]:
    """PARTITION_OUTPUT: the partition's own directory under `outputs`, for what a reduce reads."""
    return {
        "PARTITION": partition.uri,
        "PARTITION_NAME": partition.name,
        "PARTITION_INDEX": str(index),
        "PARTITIONS": str(total),
        **({"PARTITION_OUTPUT": f"{outputs.rstrip('/')}/{partition.name}"} if outputs else {}),
        **{f"PARTITION_{key}": value for key, value in hive_keys(partition.name)},
    }


def partitions_document(
    partitions: Sequence[Partition], groups: Sequence[Sequence[int]], outputs: str | None = None
) -> dict[str, Any]:
    """What the runner reads: task i runs the partitions listed in tasks[i], each with its variables."""
    return {
        "partitions": [
            {
                "name": p.name,
                "uri": p.uri,
                "size_bytes": p.size_bytes,
                "env": partition_env(p, i, len(partitions), outputs),
            }
            for i, p in enumerate(partitions)
        ],
        "tasks": [list(group) for group in groups],
    }


def combine_partition_metrics(partitions: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """One view of a fan-out job from its partitions' metrics: failed if any partition failed or left
    no metrics, the largest peak (what one worker needs), the longest partition."""
    if not partitions:
        return None
    ordered = sorted(partitions, key=lambda t: t.get("partition_index", 0))
    partition_count = max(int(t.get("partition_count") or 0) for t in ordered) or len(ordered)
    failed = [t for t in ordered if t.get("status") != "succeeded"]
    missing = partition_count - len(ordered)
    errors = [f"partition {t.get('partition')}: {t.get('error')}" for t in failed]
    if missing > 0:
        errors.append(f"{missing} partition(s) left no metrics (cancelled, or killed before the end)")
    first = ordered[0]
    return {
        "job_id": first.get("job_id"),
        "status": "failed" if failed or missing > 0 else "succeeded",
        **({"error": errors[0] + (f" (+{len(errors) - 1} more)" if len(errors) > 1 else "")} if errors else {}),
        "seconds": max(float(t.get("seconds") or 0) for t in ordered),
        "peak_rss_gb": max(float(t.get("peak_rss_gb") or 0) for t in ordered),
        "peak_spill_gb": max(float(t.get("peak_spill_gb") or 0) for t in ordered),
        "settings": first.get("settings"),
        "image": first.get("image"),
        "versions": first.get("versions"),
        "source_sha256": first.get("source_sha256"),
        "bigquery_writes": [w for t in ordered for w in t.get("bigquery_writes") or ()],
        "partitions": [
            {
                "index": t.get("partition_index"),
                "task": t.get("task_index"),
                "partition": t.get("partition"),
                "status": t.get("status"),
                "seconds": t.get("seconds"),
                "peak_rss_gb": t.get("peak_rss_gb"),
                **({"error": t["error"]} if t.get("error") else {}),
            }
            for t in ordered
        ],
        "partition_count": partition_count,
    }
