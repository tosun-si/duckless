from datetime import UTC, datetime, timedelta

import pytest
from google.cloud import batch_v1

from duckless.adapters.batch import build_job, container_invocation, status_from_job
from duckless.core.job import JobKind, JobSpec, JobState
from duckless.core.machine import MachineType
from duckless.settings import Settings

SETTINGS = Settings.from_env(
    {"DUCKLESS_PROJECT": "acme", "DUCKLESS_BUCKET": "work", "DUCKLESS_SA": "runner@acme.iam", "DUCKLESS_IMAGE": "img"}
)


def spec(local_ssd_count: int = 4, spot: bool = True) -> JobSpec:
    return JobSpec(
        job_id="dl-job-1",
        kind=JobKind.SQL,
        image="img",
        machine=MachineType.parse("n2-highmem-32"),
        spot=spot,
        local_ssd_count=local_ssd_count,
        max_run_seconds=600,
        source_uri="gs://work/job.sql",
        env=(("DUCKLESS_JOB_ID", "dl-job-1"),),
    )


class TestBuildJob:
    def test_given_spot_job_with_local_ssd_when_building_then_vm_disk_and_scratch_mount_are_set(self) -> None:
        # when
        job = build_job(spec(), SETTINGS)

        # then
        policy = job.allocation_policy.instances[0].policy
        task = job.task_groups[0].task_spec
        assert policy.machine_type == "n2-highmem-32"
        assert policy.provisioning_model == batch_v1.AllocationPolicy.ProvisioningModel.SPOT
        assert policy.disks[0].new_disk.size_gb == 1500
        assert len(task.runnables) == 2  # scratch formatting, then the runner
        assert list(task.runnables[1].container.volumes) == ["/mnt/disks/scratch:/mnt/disks/scratch"]

    def test_given_local_ssd_when_building_then_duckless_formats_it_without_discard(self) -> None:
        # when
        task = build_job(spec(), SETTINGS).task_groups[0].task_spec

        # then the slow Batch volume (mkfs with discard) is not used
        script = task.runnables[0].script.text
        assert list(task.volumes) == []
        assert "mkfs.ext4 -q -F -E nodiscard" in script
        assert "mountpoint -q /mnt/disks/scratch" in script  # a retry on the same VM skips it

    def test_given_job_when_building_then_runner_gets_args_env_and_project(self) -> None:
        # when
        runner = build_job(spec(), SETTINGS).task_groups[0].task_spec.runnables[-1]

        # then
        assert list(runner.container.commands) == ["sql", "gs://work/job.sql"]
        assert dict(runner.environment.variables) == {"DUCKLESS_JOB_ID": "dl-job-1", "GOOGLE_CLOUD_PROJECT": "acme"}

    def test_given_default_settings_when_building_then_vm_has_no_external_ip_on_full_network_paths(self) -> None:
        # when
        nic = build_job(spec(), SETTINGS).allocation_policy.network.network_interfaces[0]

        # then
        assert nic.no_external_ip_address
        assert nic.network == "projects/acme/global/networks/default"
        assert nic.subnetwork == "projects/acme/regions/europe-west1/subnetworks/default"

    def test_given_job_when_building_then_single_lifecycle_policy_fails_fast_on_runner_errors(self) -> None:
        # when
        task = build_job(spec(), SETTINGS).task_groups[0].task_spec

        # then
        assert len(task.lifecycle_policies) == 1  # Batch rejects more than one
        assert task.lifecycle_policies[0].action == batch_v1.LifecyclePolicy.Action.FAIL_TASK

    def test_given_no_local_ssd_when_building_then_no_disk_no_volume_single_runnable(self) -> None:
        # when
        job = build_job(spec(local_ssd_count=0, spot=False), SETTINGS)

        # then
        task = job.task_groups[0].task_spec
        assert list(job.allocation_policy.instances[0].policy.disks) == []
        assert list(task.volumes) == []
        assert len(task.runnables) == 1
        assert list(task.runnables[0].container.volumes) == []


class TestContainerInvocation:
    def test_given_sql_job_when_invoking_then_image_entrypoint_is_kept(self) -> None:
        # when / then
        assert container_invocation(spec()) == ("", ["sql", "gs://work/job.sql"])

    def test_given_command_job_when_invoking_then_command_replaces_the_entrypoint(self) -> None:
        # given
        command_spec = JobSpec(
            job_id="dl-job-2",
            kind=JobKind.COMMAND,
            image="acme/dbt:1.2",
            machine=MachineType.parse("n2-highmem-16"),
            spot=False,
            local_ssd_count=2,
            max_run_seconds=600,
            command=("dbt", "build", "--target", "duckless"),
        )

        # when
        runner = build_job(command_spec, SETTINGS).task_groups[0].task_spec.runnables[-1]

        # then
        assert runner.container.entrypoint == "dbt"
        assert list(runner.container.commands) == ["build", "--target", "duckless"]


class TestStatusFromJob:
    def test_given_batch_job_when_mapping_then_status_carries_id_uid_state(self) -> None:
        # given
        job = build_job(spec(), SETTINGS)
        job.name = "projects/acme/locations/europe-west1/jobs/dl-job-1"
        job.uid = "dl-job-1-uid"
        job.status.state = batch_v1.JobStatus.State.RUNNING

        # when
        status = status_from_job(job)

        # then
        assert (status.job_id, status.uid, status.state) == ("dl-job-1", "dl-job-1-uid", JobState.RUNNING)
        assert status.spot
        assert status.local_ssd_gb == 1500
        assert status.billed_seconds is None  # still running

    def test_given_ended_job_when_mapping_then_billed_time_runs_from_vm_request_to_end(self) -> None:
        # given: queued 20 s, VM requested at 09:00:20, job ended at 09:10:20
        job = ended_job(
            ("QUEUED to SCHEDULED", 20),
            ("SCHEDULED to RUNNING", 80),
            ("RUNNING to SUCCEEDED", 620),
        )
        job.status.run_duration = timedelta(seconds=500)

        # when
        status = status_from_job(job)

        # then: the VM's boot is billed, the queue is not
        assert status.billed_seconds == 600.0
        assert status.run_seconds == 500.0

    def test_given_ended_job_without_known_events_when_mapping_then_billed_time_is_the_run_time(self) -> None:
        # given
        job = ended_job(("something else", 10))
        job.status.run_duration = timedelta(seconds=500)

        # when / then
        assert status_from_job(job).billed_seconds == 500.0


def ended_job(*events: tuple[str, int]) -> batch_v1.Job:
    job = build_job(spec(), SETTINGS)
    job.name = "projects/acme/locations/europe-west1/jobs/dl-job-1"
    job.status.state = batch_v1.JobStatus.State.SUCCEEDED
    start = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
    job.status.status_events = [
        batch_v1.StatusEvent(
            description=f"Job state is set from {change} for job {job.name}",
            event_time=start + timedelta(seconds=at),
        )
        for change, at in events
    ]
    return job


class TestOlderBatchClients:
    """Airflow 2.10 pins google-cloud-batch 0.17.33, which has no CANCELLED state and no cancel_job."""

    def test_given_a_client_without_cancelled_when_mapping_states_then_the_others_still_map(self) -> None:
        # given
        import enum

        from duckless.adapters.batch import batch_states

        class OldState(enum.IntEnum):
            QUEUED = 1
            SCHEDULED = 2
            RUNNING = 3
            SUCCEEDED = 4
            FAILED = 5

        # when
        states = batch_states(OldState)

        # then
        assert states == {
            OldState.QUEUED: JobState.QUEUED,
            OldState.SCHEDULED: JobState.SCHEDULED,
            OldState.RUNNING: JobState.RUNNING,
            OldState.SUCCEEDED: JobState.SUCCEEDED,
            OldState.FAILED: JobState.FAILED,
        }

    @pytest.mark.skipif(
        not hasattr(batch_v1.JobStatus.State, "CANCELLED"), reason="an older google-cloud-batch is installed"
    )
    def test_given_the_current_client_when_mapping_states_then_cancelled_included(self) -> None:
        # given
        from duckless.adapters.batch import batch_states

        # when / then
        assert batch_states(batch_v1.JobStatus.State)[batch_v1.JobStatus.State.CANCELLED] is JobState.CANCELLED

    def test_given_a_client_without_cancel_job_when_cancelling_then_says_which_version(self) -> None:
        # given
        from duckless.adapters.batch import BatchExecutor
        from duckless.core.errors import DucklessError

        class OldClient:
            pass

        executor = BatchExecutor(OldClient(), SETTINGS)

        # when / then
        with pytest.raises(DucklessError, match=r"google-cloud-batch>=0\.17\.34"):
            executor.cancel("dl-job-1")
