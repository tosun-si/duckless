"""`--machine auto`: the machine a job gets from what its previous runs used.

Memory decides, not CPU: DuckDB fails or spills when memory runs short, while fewer vCPUs only make
a parallel job slower for about the same cost. The rule:

- each recent run tells how much memory the job needed: peak RSS + peak spill when it succeeded,
  at least twice its memory limit when it ran out of memory; other failures tell nothing;
- the job gets the smallest machine of LADDER (n2-standard-2, then n2-highmem) whose memory for
  DuckDB covers the largest need + 25 %;
  small sizes run on Cloud Run Jobs when nothing else asks for Batch (same rule as `--on auto`);
- a job without usable history gets DEFAULT_MACHINE.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from duckless.core.errors import InvalidJobError
from duckless.core.machine import MachineType, memory_gb
from duckless.core.routing import (
    BATCH_MEMORY_FRACTION,
    CLOUD_RUN_MEMORY_FRACTION,
    ExecutorKind,
    Placement,
    choose_executor,
)

AUTO = "auto"
DEFAULT_MACHINE = "n2-highmem-16"
HISTORY_RUNS = 5
HEADROOM = 1.25
# n2-standard-2 first: 8 GB is a 2 vCPU Cloud Run job, where n2-highmem-2 (16 GB) needs 4 vCPU there.
LADDER = ("n2-standard-2", *(f"n2-highmem-{vcpus}" for vcpus in (2, 4, 8, 16, 32, 48, 64, 80, 96, 128)))
_OUT_OF_MEMORY = ("Out of Memory", "MemoryError")


@dataclass(frozen=True, slots=True)
class Sizing:
    machine: str
    reason: str


def needed_gb(metrics: Mapping[str, Any]) -> float | None:
    """Memory one run needed; None when its metrics cannot tell."""
    limit = (metrics.get("settings") or {}).get("memory_limit_gb")
    if metrics.get("status") == "succeeded":
        return float(metrics.get("peak_rss_gb") or 0) + float(metrics.get("peak_spill_gb") or 0) or None
    if limit and any(marker in (metrics.get("error") or "") for marker in _OUT_OF_MEMORY):
        return 2.0 * limit
    return None


def memory_for_duckdb(machine: MachineType, executor: ExecutorKind) -> float:
    fraction = CLOUD_RUN_MEMORY_FRACTION if executor is ExecutorKind.CLOUD_RUN else BATCH_MEMORY_FRACTION
    return (memory_gb(machine) or 0.0) * fraction


def choose_machine(
    history: Iterable[Mapping[str, Any]],
    *,
    placement: Placement = Placement.AUTO,
    spot: bool = False,
    local_ssd_count: int | None = None,
) -> Sizing:
    """History: the metrics of the job's recent runs, newest first."""
    needs = [need for need in map(needed_gb, history) if need]
    if not needs:
        return Sizing(DEFAULT_MACHINE, f"auto: {DEFAULT_MACHINE}, no previous run with metrics")
    target = max(needs) * HEADROOM
    basis = f"{len(needs)} previous run(s) needed up to {max(needs):.1f} GB (peak memory + spill), +25 %"
    for name in LADDER:
        machine = MachineType.parse(name)
        try:
            executor = choose_executor(placement, machine, spot, local_ssd_count)
        except InvalidJobError:  # --on cloudrun and a size Cloud Run Jobs cannot give
            continue
        if memory_for_duckdb(machine, executor) >= target:
            return Sizing(name, f"auto: {name}, {basis}")
    if placement is Placement.CLOUD_RUN:
        raise InvalidJobError(f"{basis}: more than Cloud Run Jobs gives DuckDB; use --on batch")
    return Sizing(LADDER[-1], f"auto: {LADDER[-1]}, the largest: {basis}; the rest spills to local SSD")
