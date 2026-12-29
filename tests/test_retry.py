"""Retry: a new job running again the partitions of a fan-out job that failed or left no metrics."""

from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from duckless import cli, service
from duckless.core.errors import InvalidJobError
from duckless.core.job import JobRequest, JobState, JobStatus
from duckless.core.retry import failed_partitions, submitted_spec
from duckless.core.routing import ExecutorKind
from tests.conftest import NOW, FakeArtifactStore, FakeExecutor

MONTHS = ("m=1", "m=2", "m=3", "m=4")


def metric(name: str, status: str = "succeeded") -> dict:
    return {"partition": name, "status": status}


@pytest.fixture
def first_run(executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path) -> JobStatus:
    """An ended fan-out job of 4 partitions: m=2 failed, m=4 left no metrics."""
    status = service.run_job(
        JobRequest(
            machine="n2-highmem-16",
            source=sql_file,
            partition_values=MONTHS,
            workers=3,
            env={"TARGET": "gs://marts"},
            name="monthly",
        ),
        executor=executor,
        artifact_store=artifact_store,
        default_image="img",
        clock=lambda: NOW,
        nonce=lambda: "abcd1234",
        is_file=lambda path: Path(path).is_file(),
    )
    executor.states[status.job_id] = JobState.FAILED
    artifact_store.partition_metrics[status.job_id] = (metric("m=1"), metric("m=2", "failed"), metric("m=3"))
    return status


def retry(executor: FakeExecutor, artifact_store: FakeArtifactStore, job_id: str, workers: int | None = None):
    return service.retry_job(
        job_id,
        executor=executor,
        artifact_store=artifact_store,
        clock=lambda: NOW + timedelta(hours=1),
        nonce=lambda: "ef567890",
        workers=workers,
    )


class TestFailedPartitions:
    def test_given_metrics_when_selecting_then_the_failed_and_the_missing_ones(self) -> None:
        # given
        document = {"partitions": [{"name": name} for name in MONTHS]}

        # when / then
        assert failed_partitions(document, (metric("m=1"), metric("m=2", "failed"), metric("m=3"))) == (1, 3)

    def test_given_an_unreadable_submission_when_building_the_spec_then_refused(self) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match=r"job\.json"):
            submitted_spec({"image": "img"}, job_id="dl-x-20261217-000000-abcd")


class TestRetryJob:
    def test_given_a_failed_fan_out_job_when_retrying_then_only_its_failed_partitions_run_again(
        self, first_run: JobStatus, executor: FakeExecutor, artifact_store: FakeArtifactStore
    ) -> None:
        # given
        uploads = len(artifact_store.stage_uploads)

        # when
        status = retry(executor, artifact_store, first_run.job_id)

        # then: a new job of 2 partitions, with the same sources, image, machine and variables
        first, again = executor.submitted[first_run.job_id], executor.submitted[status.job_id]
        assert status.job_id.startswith("dl-monthly-") and status.job_id != first_run.job_id
        assert len(artifact_store.stage_uploads) == uploads  # the first run's sources are reused
        assert (again.stages, again.image, again.machine, again.executor) == (
            first.stages,
            first.image,
            first.machine,
            first.executor,
        )
        assert (again.task_count, again.parallelism) == (2, 2)
        document = artifact_store.partitions(status.job_id)
        assert [p["name"] for p in document["partitions"]] == ["m=2", "m=4"]
        assert document["partitions"][0]["env"]["PARTITION_INDEX"] == "1"  # as in the first run
        assert document["retry_of"] == first_run.job_id
        env = dict(again.env)
        assert env["TARGET"] == "gs://marts" and env["DUCKLESS_JOB_ID"] == status.job_id

    def test_given_a_retry_when_retrying_it_then_it_can_be_retried_too(
        self, first_run: JobStatus, executor: FakeExecutor, artifact_store: FakeArtifactStore
    ) -> None:
        # given: the retry ended with m=4 failed again
        second = retry(executor, artifact_store, first_run.job_id)
        executor.states[second.job_id] = JobState.FAILED
        artifact_store.partition_metrics[second.job_id] = (metric("m=2"), metric("m=4", "failed"))

        # when
        third = retry(executor, artifact_store, second.job_id, workers=1)

        # then
        assert [p["name"] for p in artifact_store.partitions(third.job_id)["partitions"]] == ["m=4"]
        assert executor.submitted[third.job_id].parallelism == 1

    def test_given_a_running_job_when_retrying_then_refused(
        self, first_run: JobStatus, executor: FakeExecutor, artifact_store: FakeArtifactStore
    ) -> None:
        # given
        executor.states[first_run.job_id] = JobState.RUNNING

        # when / then
        with pytest.raises(InvalidJobError, match="once it has ended"):
            retry(executor, artifact_store, first_run.job_id)

    def test_given_every_partition_succeeded_when_retrying_then_nothing_to_retry(
        self, first_run: JobStatus, executor: FakeExecutor, artifact_store: FakeArtifactStore
    ) -> None:
        # given
        artifact_store.partition_metrics[first_run.job_id] = tuple(metric(name) for name in MONTHS)

        # when / then
        with pytest.raises(InvalidJobError, match="nothing to retry"):
            retry(executor, artifact_store, first_run.job_id)

    def test_given_a_job_without_partitions_when_retrying_then_refused(
        self, executor: FakeExecutor, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # given: a job of one task (or one submitted before 0.11)
        status = service.run_job(
            JobRequest(machine="n2-highmem-16", source=sql_file),
            executor=executor,
            artifact_store=artifact_store,
            default_image="img",
            clock=lambda: NOW,
            nonce=lambda: "abcd1234",
            is_file=lambda path: Path(path).is_file(),
        )
        executor.states[status.job_id] = JobState.FAILED

        # when / then
        with pytest.raises(InvalidJobError, match="not a fan-out job"):
            retry(executor, artifact_store, status.job_id)


class TestRetryCommand:
    def test_given_a_job_id_when_retrying_then_submitted_without_waiting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # given
        calls = []

        class Services:
            def has_reduce(self, job_id):
                return False

            def retry_job(self, job_id, workers):
                calls.append((job_id, workers))
                return JobStatus(
                    job_id="dl-monthly-20261217-010000-ef56",
                    uid="u",
                    state=JobState.QUEUED,
                    machine="n2-highmem-16",
                    spot=False,
                    created_at=NOW,
                    executor=ExecutorKind.BATCH,
                )

        monkeypatch.setattr(cli, "gcp_services", lambda settings: Services())

        # when
        result = CliRunner().invoke(
            cli.app,
            ["retry", "dl-monthly-20261217-000000-abcd", "--workers", "2", "--no-wait"],
            env={"DUCKLESS_PROJECT": "p", "DUCKLESS_BUCKET": "b", "DUCKLESS_SA": "sa@p.iam", "DUCKLESS_IMAGE": "img"},
        )

        # then
        assert result.exit_code == 0, result.output
        assert calls == [("dl-monthly-20261217-000000-abcd", 2)]
        assert "retry of dl-monthly-20261217-000000-abcd" in result.output
