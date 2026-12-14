"""Fan-out: one job run once per partition, each partition a task of its own, `workers` at a time.

A partition is a GCS "directory" matched by a pattern (`gs://raw/events/date=*`) or a plain value
(`--partition-values FR,DE`). The job's sources see it through PARTITION_* variables.
"""

import fnmatch
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from duckless.core.errors import InvalidJobError

MAX_PARTITIONS = 1000
DEFAULT_WORKERS = 8
_WILDCARD = re.compile(r"[*?\[]")
_ENV_KEY = re.compile(r"[^A-Z0-9]+")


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
        Partition(f"gs://{pattern.bucket}/{pattern.prefix}{name}", name, size) for name, size in sorted(sizes.items())
    )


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


def hive_keys(name: str) -> tuple[tuple[str, str], ...]:
    """`country=FR/date=2026-12-01` -> (("COUNTRY", "FR"), ("DATE", "2026-12-01")); other levels skipped."""
    pairs = (level.partition("=") for level in name.split("/"))
    return tuple((_ENV_KEY.sub("_", key.upper()).strip("_"), value) for key, sep, value in pairs if sep and key)


def partition_env(partition: Partition, index: int, total: int) -> dict[str, str]:
    return {
        "PARTITION": partition.uri,
        "PARTITION_NAME": partition.name,
        "PARTITION_INDEX": str(index),
        "PARTITIONS": str(total),
        **{f"PARTITION_{key}": value for key, value in hive_keys(partition.name)},
    }


def partitions_document(partitions: Sequence[Partition]) -> list[dict[str, Any]]:
    """What the runner reads: task i runs partition i, with these variables."""
    return [
        {"name": p.name, "uri": p.uri, "env": partition_env(p, i, len(partitions))} for i, p in enumerate(partitions)
    ]


def combine_task_metrics(tasks: Sequence[Mapping[str, Any]], partition_count: int) -> Mapping[str, Any] | None:
    """One view of a fan-out job from its tasks' metrics: failed if any partition failed or left no
    metrics, the largest peak (what one worker needs), the longest partition."""
    if not tasks:
        return None
    ordered = sorted(tasks, key=lambda t: t.get("task_index", 0))
    failed = [t for t in ordered if t.get("status") != "succeeded"]
    missing = partition_count - len(ordered)
    errors = [f"partition {t.get('partition')}: {t.get('error')}" for t in failed]
    if missing > 0:
        errors.append(f"{missing} partition(s) left no metrics (cancelled, or killed before the end)")
    first = ordered[0]
    return {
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
                "index": t.get("task_index"),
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
