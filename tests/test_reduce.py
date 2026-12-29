"""Reduce: one more job once every partition of a fan-out job has succeeded, reading their outputs."""

from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from duckless import cli, service
from duckless.core.errors import InvalidJobError
from duckless.core.fanout import Partition, partition_env
from duckless.core.job import JobKind, JobReport, JobRequest, JobState, JobStatus, job_kind, job_stages
from duckless.core.reduce import plan_reduce, reduce_request
from duckless.core.routing import ExecutorKind
from tests.conftest import NOW, FakeArtifactStore, FakeExecutor

MONTHS = ("m=1", "m=2", "m=3")
ENV = {"DUCKLESS_PROJECT": "p", "DUCKLESS_BUCKET": "b", "DUCKLESS_SA": "sa@p.iam", "DUCKLESS_IMAGE": "img"}


def metric(name: str, status: str = "succeeded") -> dict:
    return {"partition": name, "status": status}


def fan_out(sql_file: Path, **overrides) -> JobRequest:
    summary = sql_file.with_name("summary.sql")
    summary.write_text("SELECT count(*) FROM read_parquet('${PARTITIONS_OUTPUT}/*/*.parquet');")
    fields = {
        "machine": "n2-highmem-16",
        "source": sql_file,
        "partition_values": MONTHS,
        "workers": 2,
        "reduce": (summary,),
        "env": {"TARGET": "gs://marts"},
        "name": "monthly",
        **overrides,
    }
    return JobRequest(**fields)


def submit(request: JobRequest, executor: FakeExecutor, store: FakeArtifactStore) -> JobStatus:
    return service.run_job(
        request,
        executor=executor,
        artifact_store=store,
        default_image="img",
        clock=lambda: NOW,
        nonce=lambda: "abcd1234",
        is_file=lambda path: Path(path).is_file(),
    )


def reduce(executor: FakeExecutor, store: FakeArtifactStore, job_id: str) -> JobStatus:
    return service.reduce_job(
        job_id, executor=executor, artifact_store=store, clock=lambda: NOW + timedelta(hours=1), nonce=lambda: "ef56"
    )


@pytest.fixture
def mapped(executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path) -> JobStatus:
    """An ended fan-out job submitted with a reduce, every partition succeeded."""
    status = submit(fan_out(sql_file), executor, artifact_store)
    executor.states[status.job_id] = JobState.SUCCEEDED
    artifact_store.partition_metrics[status.job_id] = tuple(metric(name) for name in MONTHS)
    return status


class TestPartitionOutput:
    def test_given_an_outputs_root_when_building_the_env_then_each_partition_has_its_directory(self) -> None:
        # when
        env = partition_env(Partition("gs://raw/year=1995/month=6", "year=1995/month=6"), 4, 80, "gs://w/out/")

        # then
        assert env["PARTITION_OUTPUT"] == "gs://w/out/year=1995/month=6"

    def test_given_a_fan_out_job_when_submitted_then_its_partitions_write_under_the_run(
        self, executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # when: no reduce, the directory is there all the same
        status = submit(fan_out(sql_file, reduce=()), executor, artifact_store)

        # then
        entry = artifact_store.partitions(status.job_id)["partitions"][1]
        assert entry["env"]["PARTITION_OUTPUT"] == f"gs://work/runs/{status.job_id}/output/m=2"


class TestReduceRequest:
    def test_given_no_reduce_when_building_then_none(self, sql_file: Path) -> None:
        assert reduce_request(fan_out(sql_file, reduce=())) is None

    def test_given_a_reduce_when_building_then_the_partitions_machine_code_and_variables(
        self, sql_file: Path, tmp_path: Path
    ) -> None:
        # when
        reduce = reduce_request(fan_out(sql_file, code=tmp_path, spot=True, local_ssd_count=2))

        # then
        assert reduce is not None
        assert (reduce.machine, reduce.code, reduce.spot, reduce.local_ssd_count) == (
            "n2-highmem-16",
            tmp_path,
            True,
            2,
        )
        assert (reduce.name, dict(reduce.env), reduce.partitions) == ("monthly-reduce", {"TARGET": "gs://marts"}, None)

    def test_given_a_reduce_machine_when_building_then_it_wins_with_its_own_disks(self, sql_file: Path) -> None:
        # when
        reduce = reduce_request(fan_out(sql_file, reduce_machine="n2-standard-4", local_ssd_count=2))

        # then
        assert reduce is not None and (reduce.machine, reduce.local_ssd_count) == ("n2-standard-4", None)

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"partition_values": (), "workers": None}, "--reduce goes with --partitions"),
            ({"reduce": (), "reduce_machine": "n2-standard-4"}, "--reduce-machine goes with --reduce"),
        ],
    )
    def test_given_a_reduce_out_of_place_when_validating_then_refused(
        self, sql_file: Path, overrides: dict, message: str
    ) -> None:
        # given
        request = fan_out(sql_file, **overrides)

        # when / then
        with pytest.raises(InvalidJobError, match=message):
            job_kind(request, job_stages(request, lambda p: Path(p).is_file()))

    def test_given_one_sql_file_when_planning_the_reduce_then_a_stages_job(self, sql_file: Path) -> None:
        # given
        reduce = reduce_request(fan_out(sql_file))
        assert reduce is not None

        # when
        spec = plan_reduce(reduce, default_image="img", now=NOW, nonce="ab", is_file=lambda p: Path(p).is_file())

        # then: uploaded as stages/reduce files of the fan-out job, never as one source
        assert (spec.kind, spec.source_uri) == (JobKind.STAGES, None)
        assert spec.stages == (f"sql:{sql_file.with_name('summary.sql')}",)


class TestSubmitWithReduce:
    def test_given_a_reduce_when_submitting_then_its_files_and_how_to_run_it_are_saved_with_the_job(
        self, mapped: JobStatus, artifact_store: FakeArtifactStore
    ) -> None:
        # when
        submitted = artifact_store.documents[(mapped.job_id, "job.json")]

        # then
        assert (mapped.job_id, Path("summary.sql").name, "reduce/01-summary.sql") in {
            (job_id, source.name, name) for job_id, source, name in artifact_store.stage_uploads
        }
        assert submitted["outputs"] == f"gs://work/runs/{mapped.job_id}/output"
        step = submitted["reduce"]
        assert step["name"] == "monthly-reduce"
        assert step["stages"] == [f"sql:gs://work/runs/{mapped.job_id}/reduce/01-summary.sql"]
        assert (step["machine"], step["env"]) == ("n2-highmem-16", {"TARGET": "gs://marts"})


class TestReduceJob:
    def test_given_every_partition_succeeded_when_reducing_then_a_job_reading_their_outputs(
        self, mapped: JobStatus, executor: FakeExecutor, artifact_store: FakeArtifactStore
    ) -> None:
        # given
        uploads = len(artifact_store.stage_uploads)

        # when
        status = reduce(executor, artifact_store, mapped.job_id)

        # then
        spec = executor.submitted[status.job_id]
        assert status.job_id.startswith("dl-monthly-reduce-")
        assert len(artifact_store.stage_uploads) == uploads  # the files uploaded at submit time
        assert (spec.kind, spec.task_count, spec.partitions_uri) == (JobKind.STAGES, 1, None)
        assert spec.stages == (f"sql:gs://work/runs/{mapped.job_id}/reduce/01-summary.sql",)
        env = dict(spec.env)
        assert env["PARTITIONS_OUTPUT"] == f"gs://work/runs/{mapped.job_id}/output"
        assert (env["MAP_JOB_ID"], env["TARGET"], env["DUCKLESS_JOB_ID"]) == (
            mapped.job_id,
            "gs://marts",
            status.job_id,
        )
        assert artifact_store.documents[(status.job_id, "job.json")]["reduce_of"] == mapped.job_id

    def test_given_a_failed_partition_when_reducing_then_refused_with_the_retry(
        self, mapped: JobStatus, executor: FakeExecutor, artifact_store: FakeArtifactStore
    ) -> None:
        # given
        artifact_store.partition_metrics[mapped.job_id] = (metric("m=1"), metric("m=2", "failed"))

        # when / then
        with pytest.raises(InvalidJobError, match=rf"2 partition\(s\) did not succeed.*duckless retry {mapped.job_id}"):
            reduce(executor, artifact_store, mapped.job_id)

    def test_given_a_running_job_when_reducing_then_refused(
        self, mapped: JobStatus, executor: FakeExecutor, artifact_store: FakeArtifactStore
    ) -> None:
        # given
        executor.states[mapped.job_id] = JobState.RUNNING

        # when / then
        with pytest.raises(InvalidJobError, match="once it has ended"):
            reduce(executor, artifact_store, mapped.job_id)

    def test_given_a_job_without_reduce_when_reducing_then_refused(
        self, executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # given
        status = submit(fan_out(sql_file, reduce=()), executor, artifact_store)
        executor.states[status.job_id] = JobState.SUCCEEDED

        # when / then
        with pytest.raises(InvalidJobError, match="no reduce step"):
            reduce(executor, artifact_store, status.job_id)
        assert not service.has_reduce(status.job_id, artifact_store=artifact_store)

    def test_given_a_retry_that_succeeded_when_reducing_it_then_it_reads_the_first_runs_outputs(
        self, mapped: JobStatus, executor: FakeExecutor, artifact_store: FakeArtifactStore
    ) -> None:
        # given: m=2 failed, then its retry succeeded
        executor.states[mapped.job_id] = JobState.FAILED
        artifact_store.partition_metrics[mapped.job_id] = (metric("m=1"), metric("m=2", "failed"), metric("m=3"))
        again = service.retry_job(
            mapped.job_id,
            executor=executor,
            artifact_store=artifact_store,
            clock=lambda: NOW + timedelta(minutes=30),
            nonce=lambda: "cd34",
        )
        executor.states[again.job_id] = JobState.SUCCEEDED
        artifact_store.partition_metrics[again.job_id] = (metric("m=2"),)

        # when
        status = reduce(executor, artifact_store, again.job_id)

        # then: the retried partition wrote where the first run's did, and the reduce reads it all
        entry = artifact_store.partitions(again.job_id)["partitions"][0]
        assert entry["env"]["PARTITION_OUTPUT"] == f"gs://work/runs/{mapped.job_id}/output/m=2"
        assert service.has_reduce(again.job_id, artifact_store=artifact_store)
        env = dict(executor.submitted[status.job_id].env)
        assert (env["PARTITIONS_OUTPUT"], env["MAP_JOB_ID"]) == (f"gs://work/runs/{mapped.job_id}/output", again.job_id)


def job_status(job_id: str, state: JobState = JobState.QUEUED) -> JobStatus:
    return JobStatus(job_id, "u", state, "n2-highmem-16", False, NOW, executor=ExecutorKind.BATCH)


class FakeServices:
    """Run, then follow: the fan-out job ends in `map_state`."""

    def __init__(self, map_state: JobState) -> None:
        self.map_state = map_state
        self.reduced: list[str] = []

    def run_job(self, request):
        return job_status("dl-monthly-20261002-093000-abcd")

    def get_job(self, job_id):
        return JobReport(job_status(job_id, JobState.SUCCEEDED if "reduce" in job_id else self.map_state))

    def reduce_job(self, job_id):
        self.reduced.append(job_id)
        return job_status("dl-monthly-reduce-20261002-100000-ef56")


class TestCli:
    @pytest.fixture(autouse=True)
    def no_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cli, "_settled", lambda services, report: report)
        monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)

    def invoke(self, monkeypatch: pytest.MonkeyPatch, services: FakeServices, sql_file: Path, *extra: str):
        monkeypatch.setattr(cli, "gcp_services", lambda settings: services)
        args = ["run", str(sql_file), "--partition-values", "m=1,m=2", "--reduce", str(sql_file), *extra]
        return CliRunner().invoke(cli.app, args, env=ENV)

    def test_given_the_partitions_succeed_when_running_then_the_reduce_runs_after(
        self, monkeypatch: pytest.MonkeyPatch, sql_file: Path
    ) -> None:
        # given
        services = FakeServices(JobState.SUCCEEDED)

        # when
        result = self.invoke(monkeypatch, services, sql_file)

        # then
        assert result.exit_code == 0, result.output
        assert services.reduced == ["dl-monthly-20261002-093000-abcd"]
        assert "reduce of dl-monthly-20261002-093000-abcd" in result.output

    def test_given_a_partition_fails_when_running_then_no_reduce_and_the_retry_is_named(
        self, monkeypatch: pytest.MonkeyPatch, sql_file: Path
    ) -> None:
        # given
        services = FakeServices(JobState.FAILED)

        # when
        result = self.invoke(monkeypatch, services, sql_file)

        # then
        assert result.exit_code == 1 and services.reduced == []
        assert "duckless retry dl-monthly-20261002-093000-abcd" in result.output

    def test_given_no_wait_when_running_then_the_reduce_command_is_named(
        self, monkeypatch: pytest.MonkeyPatch, sql_file: Path
    ) -> None:
        # given
        services = FakeServices(JobState.SUCCEEDED)

        # when
        result = self.invoke(monkeypatch, services, sql_file, "--no-wait")

        # then
        assert result.exit_code == 0 and services.reduced == []
        assert "duckless reduce dl-monthly-20261002-093000-abcd" in result.output
