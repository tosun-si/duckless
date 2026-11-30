"""What a job cost at list prices: vCPU, memory and attached local SSD, for the time it was billed.

An estimate, not an invoice: list prices (no negotiated discount, no committed use discount),
Spot prices as of the table's date, and neither the boot disk nor the network. The table is
generated from the Cloud Billing Catalog API before each release (scripts/update_prices.py).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from duckless.core.errors import InvalidMachineTypeError
from duckless.core.job import JobStatus
from duckless.core.machine import MachineType, memory_gb
from duckless.core.routing import ExecutorKind


@dataclass(frozen=True, slots=True)
class Rates:
    """USD per hour of one vCPU and of one GiB of memory."""

    vcpu: float
    gib: float


@dataclass(frozen=True, slots=True)
class RegionPrices:
    machines: Mapping[str, Rates]  # by family, on-demand
    spot_machines: Mapping[str, Rates]
    local_ssd_gib: float | None = None  # USD per GiB-hour
    spot_local_ssd_gib: float | None = None
    cloud_run: Rates | None = None


@dataclass(frozen=True, slots=True)
class PriceTable:
    as_of: str
    regions: Mapping[str, RegionPrices]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PriceTable":
        """From the prices.json layout written by scripts/update_prices.py."""
        return cls(
            as_of=data["as_of"],
            regions={region: _region_prices(prices) for region, prices in data["regions"].items()},
        )


@dataclass(frozen=True, slots=True)
class CostEstimate:
    usd: float
    billed_seconds: float
    prices_as_of: str


def _rates(prices: Mapping[str, float], prefix: str = "") -> Rates | None:
    vcpu, gib = prices.get(f"{prefix}vcpu"), prices.get(f"{prefix}gib")
    return Rates(vcpu, gib) if vcpu is not None and gib is not None else None


def _region_prices(prices: Mapping[str, Any]) -> RegionPrices:
    vms = prices.get("vm", {})
    pairs = {family: (_rates(p), _rates(p, "spot_")) for family, p in vms.items()}
    return RegionPrices(
        machines={family: on_demand for family, (on_demand, _) in pairs.items() if on_demand},
        spot_machines={family: spot for family, (_, spot) in pairs.items() if spot},
        local_ssd_gib=prices.get("local_ssd_gib"),
        spot_local_ssd_gib=prices.get("spot_local_ssd_gib"),
        cloud_run=_rates(prices.get("cloud_run", {})),
    )


def hourly_usd(status: JobStatus, prices: RegionPrices) -> float | None:
    """What the job's machine costs per hour; None when a price or a size is unknown."""
    if status.executor is ExecutorKind.CLOUD_RUN:
        shape, rates = status.cloud_run_shape, prices.cloud_run
        if shape is None or rates is None:
            return None
        return shape.cpu * rates.vcpu + shape.memory_gib * rates.gib
    try:
        machine = MachineType.parse(status.machine)
    except InvalidMachineTypeError:
        return None
    memory = memory_gb(machine)
    rates = (prices.spot_machines if status.spot else prices.machines).get(machine.family)
    ssd = prices.spot_local_ssd_gib if status.spot else prices.local_ssd_gib
    if memory is None or rates is None or (status.local_ssd_gb and ssd is None):
        return None
    return machine.vcpus * rates.vcpu + memory * rates.gib + status.local_ssd_gb * (ssd or 0.0)


def job_cost(status: JobStatus, region: str, prices: PriceTable) -> CostEstimate | None:
    """Cost of an ended job at list prices; None when its billed time or a price is unknown."""
    region_prices = prices.regions.get(region)
    if status.billed_seconds is None or region_prices is None:
        return None
    hourly = hourly_usd(status, region_prices)
    if hourly is None:
        return None
    return CostEstimate(round(hourly * status.billed_seconds / 3600, 4), status.billed_seconds, prices.as_of)
