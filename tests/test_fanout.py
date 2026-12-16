"""Fan-out: partitions found, grouped into tasks, `workers` at a time; status, metrics and cost of N tasks."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from google.cloud import batch_v1, run_v2

from duckless import service
from duckless.adapters import batch, cloud_run
from duckless.core.errors import InvalidJobError
from duckless.core.fanout import (
    MAX_PARTITIONS,
    TASKS_PER_WORKER,
    Partition,
    PartitionPattern,
    check_partitions,
    combine_partition_metrics,
    hive_keys,
    match_partitions,
    natural_key,
    parse_pattern,
    partition_env,
    partitions_document,
    task_groups,
    value_partitions,
    workers_for,
)
from duckless.core.job import JobKind, JobRequest, JobSpec, JobState, JobStatus, TaskCounts, plan_job
from duckless.core.machine import MachineType
from duckless.core.quota import required_quotas
from duckless.core.routing import ExecutorKind, Placement, choose_executor
from duckless.settings import Settings
from tests.conftest import NOW, FakeArtifactStore, FakeExecutor

SETTINGS = Settings.from_env(
    {"DUCKLESS_PROJECT": "acme", "DUCKLESS_BUCKET": "work", "DUCKLESS_SA": "runner@acme.iam", "DUCKLESS_IMAGE": "img"}
)
EVENTS = [
    ("raw/events/date=2026-12-01/part-0.parquet", 100),
    ("raw/events/date=2026-12-01/part-1.parquet", 50),
    ("raw/events/date=2026-12-02/part-0.parquet", 70),
    ("raw/events/date=2026-12-02", 0),  # a "directory" placeholder object
    ("raw/events/_SUCCESS", 0),
    ("raw/events/month=2026-12/part-0.parquet", 10),
]


class FakeObjectLister:
    def __init__(self, objects: list[tuple[str, int]]) -> None:
        self._objects = objects
        self.listed: list[tuple[str, str]] = []

    def objects(self, bucket: str, prefix: str) -> list[tuple[str, int]]:
        self.listed.append((bucket, prefix))
        return [(name, size) for name, size in self._objects if name.startswith(prefix)]


class TestPartitions:
    def test_given_a_pattern_when_parsing_then_fixed_prefix_then_one_glob_per_level(self) -> None:
        # when / then
        assert parse_pattern("gs://raw/events/country=*/date=2026-12-*/") == PartitionPattern(
            "raw", "events/", ("country=*", "date=2026-12-*")
        )

    @pytest.mark.parametrize("pattern", ["raw/events/date=*", "gs://raw/events/date=2026-12-01", "gs:///date=*"])
    def test_given_a_pattern_without_bucket_or_wildcard_when_parsing_then_refused(self, pattern: str) -> None:
        # when / then
        with pytest.raises(InvalidJobError):
            parse_pattern(pattern)

    def test_given_objects_when_matching_then_one_partition_per_directory_with_its_size(self) -> None:
        # when
        found = match_partitions(parse_pattern("gs://b/raw/events/date=*"), EVENTS)

        # then: files directly under the prefix and other levels are left out
        assert found == (
            Partition("gs://b/raw/events/date=2026-12-01", "date=2026-12-01", 150),
            Partition("gs://b/raw/events/date=2026-12-02", "date=2026-12-02", 70),
        )

    def test_given_two_levels_when_matching_then_partitions_are_pairs(self) -> None:
        # given
        objects = [("t/country=FR/date=1/a.parquet", 1), ("t/country=DE/date=1/a.parquet", 2), ("t/country=FR/x", 3)]

        # when
        found = match_partitions(parse_pattern("gs://b/t/country=*/date=*"), objects)

        # then
        assert [p.name for p in found] == ["country=DE/date=1", "country=FR/date=1"]

    def test_given_values_when_listing_then_in_order_trimmed_without_duplicates(self) -> None:
        # when / then
        assert [p.name for p in value_partitions(["FR", " DE", "FR", ""])] == ["FR", "DE"]

    def test_given_a_hive_name_when_exporting_then_one_variable_per_key(self) -> None:
        # given
        partition = Partition("gs://b/t/country=FR/event-date=2026-12-01", "country=FR/event-date=2026-12-01")

        # when
        env = partition_env(partition, 3, 40)

        # then
        assert env == {
            "PARTITION": "gs://b/t/country=FR/event-date=2026-12-01",
            "PARTITION_NAME": "country=FR/event-date=2026-12-01",
            "PARTITION_INDEX": "3",
            "PARTITIONS": "40",
            "PARTITION_COUNTRY": "FR",
            "PARTITION_EVENT_DATE": "2026-12-01",
        }
        assert hive_keys("FR") == ()

    @pytest.mark.parametrize(("count", "message"), [(0, "no partition"), (MAX_PARTITIONS + 1, "coarser level")])
    def test_given_too_few_or_too_many_when_checking_then_refused(self, count: int, message: str) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match=message):
            check_partitions([Partition(str(i), str(i)) for i in range(count)], "--partitions gs://b/x=*")

    @pytest.mark.parametrize(("requested", "count", "workers"), [(None, 40, 8), (None, 3, 3), (20, 12, 12), (2, 12, 2)])
    def test_given_workers_when_planning_then_at_most_one_per_partition(self, requested, count, workers) -> None:
        # when / then
        assert workers_for(requested, count) == workers


class TestTaskGroups:
    def sized(self, *sizes: int) -> list[Partition]:
        return [Partition(f"gs://b/d={i}", f"d={i}", size) for i, size in enumerate(sizes)]

    def test_given_few_partitions_when_grouping_then_one_partition_per_task(self) -> None:
        # when / then: 8 workers x 4 tasks is more than 20 partitions
        assert task_groups(self.sized(*[1] * 20), 8) == tuple((i,) for i in range(20))

    def test_given_many_partitions_when_grouping_then_four_tasks_per_worker_balanced_by_size(self) -> None:
        # given: one large partition and 9 small ones, 1 worker
        partitions = self.sized(90, *[10] * 9)

        # when
        groups = task_groups(partitions, 1)

        # then: the large one alone, the heaviest group first, every partition once
        assert len(groups) == TASKS_PER_WORKER and groups[0] == (0,)
        assert sorted(i for g in groups for i in g) == list(range(10))
        loads = [sum(partitions[i].size_bytes for i in g) for g in groups]
        assert loads == sorted(loads, reverse=True) and loads[1:] == [30, 30, 30]

    def test_given_values_without_size_when_grouping_then_spread_evenly(self) -> None:
        # when
        groups = task_groups(value_partitions([str(i) for i in range(10)]), 1)

        # then
        assert sorted(len(g) for g in groups) == [2, 2, 3, 3]

    @pytest.mark.parametrize(("per_task", "tasks"), [(1, 10), (3, 4), (10, 1), (50, 1)])
    def test_given_partitions_per_task_when_grouping_then_that_many_tasks(self, per_task: int, tasks: int) -> None:
        # when / then
        assert len(task_groups(self.sized(*[1] * 10), 8, per_task)) == tasks

    def test_given_zero_partitions_per_task_when_grouping_then_refused(self) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="at least 1"):
            task_groups(self.sized(1, 1), 1, 0)

    def test_given_groups_when_building_the_document_then_partitions_and_the_tasks_running_them(self) -> None:
        # when
        document = partitions_document(self.sized(1, 2, 3), ((2,), (0, 1)))

        # then
        assert [p["name"] for p in document["partitions"]] == ["d=0", "d=1", "d=2"]
        assert document["partitions"][2]["env"]["PARTITION_INDEX"] == "2"
        assert document["tasks"] == [[2], [0, 1]]

    def test_given_numbered_names_when_sorting_then_natural_order(self) -> None:
        # given
        objects = [(f"raw/year=2026/month={m}/part.parquet", 1) for m in (10, 2, 1)]

        # when
        names = [p.name for p in match_partitions(parse_pattern("gs://b/raw/year=*/month=*"), objects)]

        # then
        assert names == ["year=2026/month=1", "year=2026/month=2", "year=2026/month=10"]
        assert natural_key("m=9") < natural_key("m=10")


class TestFanOutOptions:
    @pytest.mark.parametrize("options", [{"workers": 4}, {"partitions_per_task": 2}])
    def test_given_fan_out_options_without_partitions_when_planning_then_refused(self, options: dict) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="go with --partitions"):
            plan_job(JobRequest(machine="n2-highmem-16", source="daily.sql", **options),
                     default_image="img", now=NOW, nonce="abcd", is_file=lambda p: True)  # fmt: skip


class TestPlan:
    def plan(self, request: JobRequest, partitions: int) -> JobSpec:
        return plan_job(
            request, default_image="img", now=NOW, nonce="abcd", is_file=lambda p: True, task_count=partitions
        )

    def test_given_partitions_when_planning_then_a_task_each_and_the_stages_form(self) -> None:
        # when
        planned = self.plan(
            JobRequest(machine="n2-highmem-16", source="daily.sql", partitions="gs://b/d=*", workers=4), 40
        )

        # then
        assert planned.kind is JobKind.STAGES and planned.stages == ("sql:daily.sql",)
        assert (planned.task_count, planned.parallelism) == (40, 4)
        assert planned.executor is ExecutorKind.BATCH  # 10 waves: Batch reuses its VMs

    def test_given_a_command_with_partitions_when_planning_then_refused(self) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="not with a command"):
            self.plan(JobRequest(machine="n2-highmem-16", image="i", command=("dbt",), partition_values=("a",)), 1)

    def test_given_partitions_and_values_when_planning_then_refused(self) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="not both"):
            self.plan(JobRequest(machine="m", source="a.sql", partitions="gs://b/d=*", partition_values=("a",)), 1)

    @pytest.mark.parametrize(
        ("tasks", "parallelism", "expected"),
        [(1, 1, ExecutorKind.CLOUD_RUN), (8, 8, ExecutorKind.CLOUD_RUN), (9, 8, ExecutorKind.BATCH)],
    )
    def test_given_a_small_machine_when_routing_a_fan_out_then_cloud_run_only_in_one_wave(
        self, tasks: int, parallelism: int, expected: ExecutorKind
    ) -> None:
        # when / then
        machine = MachineType.parse("n2-standard-4")
        assert choose_executor(Placement.AUTO, machine, False, None, tasks=tasks, parallelism=parallelism) is expected

    def test_given_several_tasks_on_a_job_that_is_not_a_fan_out_when_building_then_refused(self) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="fan-out"):
            JobSpec(
                job_id="dl-x-1",
                kind=JobKind.SQL,
                image="i",
                machine=MachineType.parse("n2-highmem-16"),
                spot=False,
                local_ssd_count=1,
                max_run_seconds=60,
                source_uri="gs://b/a.sql",
                task_count=4,
                parallelism=2,
            )

    def test_given_workers_when_counting_quotas_then_cpus_and_ssd_times_workers(self) -> None:
        # when
        needed = required_quotas(MachineType.parse("n2-highmem-16"), 1, False, {}, vms=8)

        # then
        assert needed == {"N2_CPUS": 128, "CPUS": 128, "LOCAL_SSD_TOTAL_GB": 3000}


@pytest.fixture
def run(executor: FakeExecutor, artifact_store: FakeArtifactStore) -> Callable[..., JobStatus]:
    def submit(request: JobRequest, lister: FakeObjectLister | None = None) -> JobStatus:
        return service.run_job(
            request,
            executor=executor,
            artifact_store=artifact_store,
            default_image="img",
            clock=lambda: NOW,
            nonce=lambda: "abcd1234",
            is_file=lambda path: Path(path).is_file(),
            object_lister=lister or FakeObjectLister(EVENTS),
        )

    return submit


class TestRunFanOut:
    def test_given_a_pattern_when_running_then_partitions_listed_uploaded_and_one_task_each(
        self, run, executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # given
        lister = FakeObjectLister(EVENTS)

        # when
        status = run(
            JobRequest(machine="n2-highmem-16", source=sql_file, partitions="gs://b/raw/events/date=*"), lister
        )

        # then
        spec = executor.submitted[status.job_id]
        assert lister.listed == [("b", "raw/events/")]
        assert (spec.task_count, spec.parallelism) == (2, 2)
        assert spec.runner_args[:3] == ("stages", "--partitions", f"gs://work/runs/{status.job_id}/partitions.json")
        document = artifact_store.partitions[status.job_id]
        assert [d["name"] for d in document["partitions"]] == ["date=2026-12-01", "date=2026-12-02"]
        assert document["partitions"][1]["env"]["PARTITION_DATE"] == "2026-12-02"
        assert document["tasks"] == [[0], [1]]

    def test_given_more_partitions_than_tasks_per_worker_when_running_then_grouped_into_tasks(
        self, run, executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # given: 80 monthly partitions, 2 workers
        months = [f"m={m}" for m in range(80)]

        # when
        status = run(JobRequest(machine="n2-highmem-16", source=sql_file, partition_values=tuple(months), workers=2))

        # then: 2 workers x 4 tasks, 10 partitions each
        spec = executor.submitted[status.job_id]
        assert (spec.task_count, spec.parallelism) == (2 * TASKS_PER_WORKER, 2)
        tasks = artifact_store.partitions[status.job_id]["tasks"]
        assert sorted(i for task in tasks for i in task) == list(range(80))
        assert {len(task) for task in tasks} == {10}

    def test_given_partitions_per_task_when_running_then_that_many_in_each_task(
        self, run, executor: FakeExecutor, sql_file: Path
    ) -> None:
        # when
        status = run(
            JobRequest(
                machine="n2-highmem-16", source=sql_file, partition_values=("a", "b", "c"), partitions_per_task=1
            )
        )

        # then
        assert executor.submitted[status.job_id].task_count == 3

    def test_given_a_pattern_matching_nothing_when_running_then_refused_before_any_upload(
        self, run, executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="no partition found"):
            run(JobRequest(machine="n2-highmem-16", source=sql_file, partitions="gs://b/raw/events/year=*"))
        assert artifact_store.stage_uploads == [] and executor.submitted == {}

    def test_given_values_when_running_then_no_listing(self, run, executor: FakeExecutor, sql_file: Path) -> None:
        # given
        lister = FakeObjectLister([])

        # when
        status = run(JobRequest(machine="n2-highmem-16", source=sql_file, partition_values=("FR", "DE")), lister)

        # then
        assert lister.listed == [] and executor.submitted[status.job_id].task_count == 2


class TestPartitionMetrics:
    def task(self, index: int, status: str = "succeeded", rss: float = 1.0, **extra) -> dict:
        return {"partition_index": index, "task_index": 0, "partition": f"d={index}", "status": status,
                "seconds": 10 + index,
                "peak_rss_gb": rss, "peak_spill_gb": 0.0, "settings": {"memory_limit_gb": 100}, **extra}  # fmt: skip

    def test_given_tasks_when_combining_then_the_largest_peak_and_the_longest_partition(self) -> None:
        # when
        combined = combine_partition_metrics([self.task(1, rss=3.0), self.task(0, rss=1.0)])

        # then
        assert combined["status"] == "succeeded" and combined["peak_rss_gb"] == 3.0 and combined["seconds"] == 11
        assert [p["index"] for p in combined["partitions"]] == [0, 1]

    def test_given_a_failed_and_a_missing_partition_when_combining_then_failed_naming_them(self) -> None:
        # when
        combined = combine_partition_metrics([self.task(0, partition_count=3), self.task(1, "failed", error="Boom")])

        # then
        assert combined["status"] == "failed"
        assert combined["error"] == "partition d=1: Boom (+1 more)"

    def test_given_a_fan_out_job_when_reading_it_then_its_tasks_metrics_combined(
        self, run, executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # given: an ended job of 2 partitions
        status = run(JobRequest(machine="n2-highmem-16", source=sql_file, partition_values=("a", "b")))
        executor.states[status.job_id] = JobState.SUCCEEDED
        executor.tasks[status.job_id] = TaskCounts(2, succeeded=2)
        artifact_store.partition_metrics[status.job_id] = (self.task(0), self.task(1, rss=2.0))

        # when
        report = service.get_job(status.job_id, executor=executor, artifact_store=artifact_store)

        # then
        assert report.metrics["peak_rss_gb"] == 2.0 and len(report.metrics["partitions"]) == 2


class TestBatchTasks:
    def spec(self, tasks: int = 40, parallelism: int = 8) -> JobSpec:
        return JobSpec(
            job_id="dl-daily-1",
            kind=JobKind.STAGES,
            image="img",
            machine=MachineType.parse("n2-highmem-16"),
            spot=True,
            local_ssd_count=2,
            max_run_seconds=600,
            stages=("sql:gs://w/a.sql",),
            task_count=tasks,
            parallelism=parallelism,
            partitions_uri="gs://w/p.json",
        )

    def test_given_a_fan_out_spec_when_building_then_task_count_and_parallelism(self) -> None:
        # when
        group = batch.build_job(self.spec(), SETTINGS).task_groups[0]

        # then
        assert (group.task_count, group.parallelism) == (40, 8)

    def test_given_task_counts_when_mapping_then_the_progress_of_the_partitions(self) -> None:
        # given
        job = batch.build_job(self.spec(), SETTINGS)
        job.status.task_groups["group0"] = batch_v1.JobStatus.TaskGroupStatus(
            counts={"SUCCEEDED": 30, "FAILED": 1, "RUNNING": 8}
        )

        # when / then
        assert batch.task_counts(job) == TaskCounts(40, succeeded=30, failed=1, running=8)

    def test_given_counts_without_running_when_mapping_then_running_is_what_is_neither_waiting_nor_ended(
        self,
    ) -> None:
        # given: Batch left RUNNING out of the counts
        job = batch.build_job(self.spec(), SETTINGS)
        job.status.task_groups["group0"] = batch_v1.JobStatus.TaskGroupStatus(
            counts={"SUCCEEDED": 30, "FAILED": 1, "PENDING": 1}
        )

        # when / then
        assert batch.task_counts(job) == TaskCounts(40, succeeded=30, failed=1, running=8)

    def test_given_task_events_when_billing_then_each_vm_from_the_request_to_its_last_task(self) -> None:
        # given: VMs requested at 09:00; vm-a ran tasks until 09:05, vm-b until 09:02
        at = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
        ends = [
            ("vm-a", at + timedelta(minutes=3)),
            ("vm-a", at + timedelta(minutes=5)),
            ("vm-b", at + timedelta(minutes=2)),
        ]

        # when / then
        assert batch.vm_seconds(at, ends) == 7 * 60

    def test_given_a_task_status_when_reading_then_its_vm_and_end(self) -> None:
        # given
        at = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
        events = [
            batch_v1.StatusEvent(
                description="Task state is updated from ASSIGNED to RUNNING on zones/europe-west1-b/instances/"
                "dl-daily-1-group0-0-abcd",
                event_time=at,
            ),
            batch_v1.StatusEvent(
                description="Task state is updated from RUNNING to SUCCEEDED", event_time=at + timedelta(seconds=20)
            ),
        ]

        # when / then
        assert batch.task_vm_end(events) == ("dl-daily-1-group0-0-abcd", at + timedelta(seconds=20))


class TestCloudRunTasks:
    def test_given_tasks_when_billing_then_the_sum_of_their_durations(self) -> None:
        # given
        at = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
        tasks = [
            run_v2.Task(start_time=at, completion_time=at + timedelta(seconds=20)),
            run_v2.Task(start_time=at, completion_time=at + timedelta(seconds=30)),
            run_v2.Task(start_time=at),  # never completed
        ]

        # when / then
        assert cloud_run.task_seconds(tasks) == 50

    def test_given_an_execution_of_several_tasks_when_mapping_then_task_counts(self) -> None:
        # given
        job = run_v2.Job(name="projects/a/locations/r/jobs/dl-x-1")
        execution = run_v2.Execution(name="e", task_count=10, succeeded_count=4, failed_count=1, running_count=5)

        # when / then
        assert cloud_run.status_from(job, execution, "cloudrun").tasks == TaskCounts(10, 4, 1, 5)
