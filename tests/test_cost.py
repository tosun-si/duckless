import json
from importlib import resources

import pytest

from duckless.adapters.cloud_run import shape_from_limits
from duckless.cli import cost_lines
from duckless.core.cost import CostEstimate, PriceTable, job_cost
from duckless.core.job import JobState, JobStatus
from duckless.core.routing import CloudRunShape, ExecutorKind
from tests.conftest import NOW

PRICES = PriceTable.from_dict(
    {
        "as_of": "2026-11-30",
        "regions": {
            "europe-west1": {
                "vm": {
                    "n2": {"vcpu": 0.03, "gib": 0.004, "spot_vcpu": 0.01, "spot_gib": 0.001},
                    "c3": {"vcpu": 0.04},  # incomplete: no price for this family
                },
                "local_ssd_gib": 0.0001,
                "spot_local_ssd_gib": 0.00005,
                "cloud_run": {"vcpu": 0.0648, "gib": 0.0072},
            },
            "asia-southeast4": {"cloud_run": {"vcpu": 0.08, "gib": 0.009}},
        },
    }
)


def status(
    machine: str = "n2-highmem-32",
    spot: bool = False,
    billed_seconds: float | None = 3600.0,
    local_ssd_gb: int = 0,
    executor: ExecutorKind = ExecutorKind.BATCH,
    shape: CloudRunShape | None = None,
) -> JobStatus:
    return JobStatus(
        job_id="dl-job-1",
        uid="uid",
        state=JobState.SUCCEEDED,
        machine=machine,
        spot=spot,
        created_at=NOW,
        executor=executor,
        billed_seconds=billed_seconds,
        local_ssd_gb=local_ssd_gb,
        cloud_run_shape=shape,
    )


class TestJobCost:
    def test_given_on_demand_vm_with_local_ssd_when_pricing_then_vcpu_memory_and_ssd_are_counted(self) -> None:
        # when
        cost = job_cost(status(local_ssd_gb=1500), "europe-west1", PRICES)

        # then: 32 vCPU, 256 GiB, 1500 GiB of SSD for one hour
        assert cost == CostEstimate(round(32 * 0.03 + 256 * 0.004 + 1500 * 0.0001, 4), 3600.0, "2026-11-30")

    def test_given_spot_vm_when_pricing_then_spot_rates_apply_to_machine_and_ssd(self) -> None:
        # when
        cost = job_cost(status(spot=True, local_ssd_gb=375, billed_seconds=1800.0), "europe-west1", PRICES)

        # then
        assert cost is not None
        assert cost.usd == round((32 * 0.01 + 256 * 0.001 + 375 * 0.00005) / 2, 4)

    def test_given_cloud_run_job_when_pricing_then_its_cpu_and_memory_limits_are_counted(self) -> None:
        # given
        job = status(machine="cloudrun 4 vCPU / 16Gi", executor=ExecutorKind.CLOUD_RUN, shape=CloudRunShape(4, 16))

        # when
        cost = job_cost(job, "europe-west1", PRICES)

        # then
        assert cost is not None
        assert cost.usd == round(4 * 0.0648 + 16 * 0.0072, 4)

    @pytest.mark.parametrize(
        ("job", "region"),
        [
            (status(), "us-central1"),  # region not in the table
            (status(machine="c3-standard-8"), "europe-west1"),  # family without full prices
            (status(machine="m3-megamem-64"), "europe-west1"),  # family DuckLess cannot size
            (status(billed_seconds=None), "europe-west1"),  # job not over
            (status(local_ssd_gb=375), "asia-southeast4"),  # no local SSD price there
            (status(executor=ExecutorKind.CLOUD_RUN, shape=None), "europe-west1"),  # size unknown
        ],
    )
    def test_given_a_missing_price_size_or_duration_when_pricing_then_no_estimate(
        self, job: JobStatus, region: str
    ) -> None:
        # when / then: never a wrong number, no number at all
        assert job_cost(job, region, PRICES) is None


class TestShippedPrices:
    def test_given_the_packaged_table_when_loading_then_common_regions_and_families_have_prices(self) -> None:
        # when
        table = PriceTable.from_dict(json.loads((resources.files("duckless") / "prices.json").read_text()))

        # then
        for region in ("europe-west1", "europe-west9", "us-central1"):
            prices = table.regions[region]
            assert {"n2", "n2d", "e2", "c3"} <= prices.machines.keys() & prices.spot_machines.keys()
            assert prices.local_ssd_gib and prices.spot_local_ssd_gib and prices.cloud_run


class TestCloudRunShape:
    @pytest.mark.parametrize(
        ("limits", "expected"),
        [
            ({"cpu": "4", "memory": "16Gi"}, CloudRunShape(4, 16)),
            ({"cpu": "1000m", "memory": "512Mi"}, None),  # not a size DuckLess sets
            ({}, None),
        ],
    )
    def test_given_container_limits_when_reading_shape_then_only_duckless_sizes_parse(
        self, limits: dict[str, str], expected: CloudRunShape | None
    ) -> None:
        # when / then
        assert shape_from_limits(limits) == expected


class TestCostLines:
    def test_given_a_cost_when_rendering_then_one_line_says_it_is_a_list_price_estimate(self) -> None:
        # when
        lines = cost_lines(CostEstimate(0.0912, 252.0, "2026-11-30"))

        # then
        assert lines == [
            "  cost ≈ $0.0912  (252s billed, list prices of 2026-11-30)",
        ]

    def test_given_no_cost_when_rendering_then_nothing(self) -> None:
        # when / then
        assert cost_lines(None) == []
