from datetime import timedelta
from pathlib import Path

from google.cloud import batch_v1, run_v2

from duckless import service
from duckless.adapters.batch import DUCKLESS_FILTER, BatchExecutor
from duckless.adapters.cloud_run import job_id_of_execution, latest_by_job
from duckless.cli import job_list_lines
from duckless.core.cost import CostEstimate, PriceTable, Rates, RegionPrices
from duckless.core.job import JobReport, JobRequest, JobState, JobStatus
from duckless.core.routing import ExecutorKind
from duckless.executor_router import RoutingExecutor
from duckless.settings import Settings
from tests.conftest import NOW, FakeArtifactStore, FakeExecutor

SETTINGS = Settings.from_env(
    {"DUCKLESS_PROJECT": "acme", "DUCKLESS_BUCKET": "work", "DUCKLESS_SA": "runner@acme.iam", "DUCKLESS_IMAGE": "img"}
)
PRICES = PriceTable("2026-11-30", {"europe-west1": RegionPrices({"n2": Rates(0.03, 0.004)}, {}, 0.0001)})


def status(job_id: str, minutes_ago: int, state: JobState = JobState.SUCCEEDED) -> JobStatus:
    return JobStatus(job_id, "uid", state, "n2-standard-2", False, NOW - timedelta(minutes=minutes_ago))


class StaticExecutor:
    def __init__(self, *statuses: JobStatus) -> None:
        self.statuses = statuses
        self.limits: list[int] = []

    def recent(self, limit: int) -> tuple[JobStatus, ...]:
        self.limits.append(limit)
        return self.statuses[:limit]


class TestRoutingExecutorRecent:
    def test_given_jobs_on_both_backends_when_listing_then_merged_newest_first_up_to_the_limit(self) -> None:
        # given
        batch = StaticExecutor(status("b-new", 1), status("b-old", 30))
        cloud_run = StaticExecutor(status("r-mid", 10), status("r-old", 60))
        executor = RoutingExecutor({ExecutorKind.BATCH: lambda: batch, ExecutorKind.CLOUD_RUN: lambda: cloud_run})

        # when
        recent = executor.recent(3)

        # then
        assert [s.job_id for s in recent] == ["b-new", "r-mid", "b-old"]
        assert batch.limits == cloud_run.limits == [3]


class TestListJobs:
    def test_given_ended_and_running_jobs_when_listing_then_only_ended_ones_are_priced(
        self, executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # given
        def submit(name: str) -> str:
            return service.run_job(
                JobRequest(machine="n2-highmem-16", source=sql_file, name=name),
                executor=executor,
                artifact_store=artifact_store,
                default_image="img",
                clock=lambda: NOW,
                nonce=lambda: "abcd",
                is_file=lambda path: Path(path).is_file(),
            ).job_id

        ended, running = submit("ended"), submit("running")
        executor.states[ended] = JobState.SUCCEEDED
        executor.states[running] = JobState.RUNNING

        # when
        reports = service.list_jobs(10, executor=executor, prices=lambda: PRICES, region="europe-west1")

        # then: newest first, no metrics read
        assert [r.status.job_id for r in reports] == [running, ended]
        assert reports[0].cost is None
        assert reports[1].cost is not None
        assert all(r.metrics is None for r in reports)

    def test_given_only_running_jobs_when_listing_then_prices_are_not_loaded(self) -> None:
        # given
        def prices() -> PriceTable:
            raise AssertionError("prices loaded without an ended job")

        executor = StaticExecutor(status("dl-a", 1, JobState.RUNNING))

        # when
        reports = service.list_jobs(5, executor=executor, prices=prices)

        # then
        assert [r.cost for r in reports] == [None]


class FakeBatchClient:
    def __init__(self, jobs: list[batch_v1.Job]) -> None:
        self.jobs = jobs
        self.requests: list[batch_v1.ListJobsRequest] = []
        self.pulled = 0

    def list_jobs(self, request: batch_v1.ListJobsRequest):
        self.requests.append(request)
        for job in self.jobs:
            self.pulled += 1
            yield job


class TestBatchRecent:
    def test_given_many_jobs_when_listing_then_asks_duckless_jobs_newest_first_and_stops_at_the_limit(self) -> None:
        # given
        policy = batch_v1.AllocationPolicy.InstancePolicy(machine_type="n2-standard-2")
        jobs = [
            batch_v1.Job(
                name=f"projects/acme/locations/europe-west1/jobs/dl-{i}",
                allocation_policy=batch_v1.AllocationPolicy(
                    instances=[batch_v1.AllocationPolicy.InstancePolicyOrTemplate(policy=policy)]
                ),
            )
            for i in range(5)
        ]
        client = FakeBatchClient(jobs)

        # when
        recent = BatchExecutor(client, SETTINGS).recent(2)

        # then
        assert [s.job_id for s in recent] == ["dl-0", "dl-1"]
        assert client.pulled == 2
        request = client.requests[0]
        assert (request.filter, request.order_by) == (DUCKLESS_FILTER, "create_time desc")


class TestCloudRunExecutions:
    def test_given_executions_of_several_jobs_when_grouping_then_each_job_keeps_its_latest(self) -> None:
        # given
        def execution(job: str, name: str, minutes: int) -> run_v2.Execution:
            return run_v2.Execution(
                name=f"projects/acme/locations/europe-west1/jobs/{job}/executions/{name}",
                create_time=NOW + timedelta(minutes=minutes),
            )

        executions = [execution("dl-a", "a-2", 5), execution("dl-b", "b-1", 1), execution("dl-a", "a-1", 0)]

        # when
        latest = latest_by_job(executions)

        # then
        assert {job: e.name.rsplit("/", 1)[-1] for job, e in latest.items()} == {"dl-a": "a-2", "dl-b": "b-1"}
        assert job_id_of_execution(executions[1]) == "dl-b"


class TestJobListLines:
    def test_given_jobs_when_rendering_then_aligned_rows_and_total_of_known_costs(self) -> None:
        # given
        reports = (
            JobReport(status("dl-running", 1, JobState.RUNNING)),
            JobReport(status("dl-done", 5), cost=CostEstimate(0.001, 71.0, "2026-11-30")),
            JobReport(status("dl-done-2", 9), cost=CostEstimate(0.0025, 120.0, "2026-11-30")),
        )

        # when
        lines = job_list_lines(reports)

        # then
        assert lines[0].split() == ["JOB", "STATE", "ON", "MACHINE", "CREATED", "(UTC)", "RUN", "COST"]
        assert lines[1].split()[:2] == ["dl-running", "RUNNING"]
        assert lines[1].endswith("-")
        assert lines[2].endswith("$0.0010")
        assert len({line.index("STATE" if i == 0 else line.split()[1]) for i, line in enumerate(lines[:4])}) == 1
        assert lines[-1] == "total ≈ $0.0035 for 2 job(s), list prices of 2026-11-30"

    def test_given_no_job_when_rendering_then_says_so(self) -> None:
        # when / then
        assert job_list_lines(()) == ["no DuckLess job in this region"]
