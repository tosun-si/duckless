"""Executor on Cloud Batch: one VM per job, deleted when the job ends; a fan-out job runs its tasks
(groups of partitions) on `parallelism` VMs, each VM taking the next task as it frees up."""

import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from itertools import islice

from google.api_core.exceptions import NotFound
from google.cloud import batch_v1

from duckless.core.errors import DucklessError, JobNotFoundError
from duckless.core.job import JobEvent, JobKind, JobSpec, JobState, JobStatus, TaskCounts
from duckless.core.machine import LOCAL_SSD_GB
from duckless.settings import Settings

SCRATCH_PATH = "/mnt/disks/scratch"
SCRATCH_DEVICE = "scratch"
# The local SSDs are formatted here, not by a Batch volume: Batch runs `mkfs.ext4 -F`, whose discard
# pass over a brand-new disk takes 7 to 11 s of every cold start; without it, 0.2 s. Skipped when a
# retry of the task lands on a VM where the scratch is already mounted.
PREPARE_SCRATCH = f"""set -eu
if mountpoint -q {SCRATCH_PATH}; then exit 0; fi
disks=$(ls /dev/disk/by-id/google-local-nvme-ssd-* /dev/disk/by-id/google-local-ssd-* 2>/dev/null \\
  | grep -v -- -part || true)
count=$(echo $disks | wc -w)
if [ "$count" -eq 0 ]; then echo "duckless: no local SSD found" >&2; exit 1; fi
if [ "$count" -gt 1 ]; then
  /sbin/mdadm --create /dev/md/scratch --level=0 --raid-devices="$count" $disks
  device=/dev/md/scratch
else
  device=$disks
fi
/sbin/mkfs.ext4 -q -F -E nodiscard,lazy_itable_init=1,lazy_journal_init=1 "$device"
mkdir -p {SCRATCH_PATH}
mount -o defaults,nodiscard "$device" {SCRATCH_PATH}
chmod 1777 {SCRATCH_PATH}
echo "duckless: scratch on $count local SSD(s)"
"""
# Runner exit codes (job failed / bad usage): fail at once, keep retries for infra failures
# such as a Spot preemption (exit 50001). Batch allows a single lifecycle policy per task.
RUNNER_EXIT_CODES = (1, 2)
MAX_RETRIES = 2

DUCKLESS_FILTER = 'labels.app="duckless"'

# CANCELLED and cancel_job came with google-cloud-batch 0.17.34; Airflow 2.10 pins 0.17.33.
CANCEL_MIN_VERSION = "0.17.34"


def batch_states(states) -> dict:
    """Batch states the installed client knows, mapped to DuckLess states."""
    names = {
        "QUEUED": JobState.QUEUED,
        "SCHEDULED": JobState.SCHEDULED,
        "RUNNING": JobState.RUNNING,
        "SUCCEEDED": JobState.SUCCEEDED,
        "FAILED": JobState.FAILED,
        "CANCELLED": JobState.CANCELLED,
    }
    return {getattr(states, name): state for name, state in names.items() if hasattr(states, name)}


_STATES = batch_states(batch_v1.JobStatus.State)


# ---------- pure ----------


def container_invocation(spec: JobSpec) -> tuple[str, list[str]]:
    """(entrypoint, args). Runner jobs keep the image entrypoint (`python -m duckless_runtime`) and
    pass `sql|py <uri>`; a command job replaces the entrypoint, so `-- dbt build` runs dbt itself."""
    if spec.kind is JobKind.COMMAND:
        return spec.command[0], list(spec.command[1:])
    return "", list(spec.runner_args)


def build_job(spec: JobSpec, settings: Settings) -> batch_v1.Job:
    has_scratch = spec.local_ssd_count > 0
    entrypoint, args = container_invocation(spec)
    prepare_scratch = batch_v1.Runnable(script=batch_v1.Runnable.Script(text=PREPARE_SCRATCH))
    runner = batch_v1.Runnable(
        container=batch_v1.Runnable.Container(
            image_uri=spec.image,
            entrypoint=entrypoint,
            commands=args,
            volumes=[f"{SCRATCH_PATH}:{SCRATCH_PATH}"] if has_scratch else [],
        ),
        environment=batch_v1.Environment(variables={**dict(spec.env), "GOOGLE_CLOUD_PROJECT": settings.project}),
    )
    task = batch_v1.TaskSpec(
        runnables=[prepare_scratch, runner] if has_scratch else [runner],
        max_run_duration=f"{spec.max_run_seconds}s",
        max_retry_count=MAX_RETRIES,
        lifecycle_policies=[
            batch_v1.LifecyclePolicy(
                action=batch_v1.LifecyclePolicy.Action.FAIL_TASK,
                action_condition=batch_v1.LifecyclePolicy.ActionCondition(exit_codes=list(RUNNER_EXIT_CODES)),
            )
        ],
    )
    policy = batch_v1.AllocationPolicy.InstancePolicy(
        machine_type=spec.machine.name,
        provisioning_model=(
            batch_v1.AllocationPolicy.ProvisioningModel.SPOT
            if spec.spot
            else batch_v1.AllocationPolicy.ProvisioningModel.STANDARD
        ),
        disks=[
            batch_v1.AllocationPolicy.AttachedDisk(
                new_disk=batch_v1.AllocationPolicy.Disk(type_="local-ssd", size_gb=LOCAL_SSD_GB * spec.local_ssd_count),
                device_name=SCRATCH_DEVICE,
            )
        ]
        if has_scratch
        else [],
    )
    allocation = batch_v1.AllocationPolicy(
        # Any zone of the region: Spot + highmem + local SSD stocks out zone by zone.
        location=batch_v1.AllocationPolicy.LocationPolicy(allowed_locations=[f"regions/{settings.region}"]),
        instances=[batch_v1.AllocationPolicy.InstancePolicyOrTemplate(policy=policy)],
        service_account=batch_v1.ServiceAccount(email=settings.service_account),
        network=batch_v1.AllocationPolicy.NetworkPolicy(
            network_interfaces=[
                batch_v1.AllocationPolicy.NetworkInterface(
                    network=settings.network,
                    subnetwork=settings.subnetwork,
                    no_external_ip_address=not settings.external_ip,
                )
            ]
        ),
    )
    return batch_v1.Job(
        task_groups=[
            batch_v1.TaskGroup(
                task_spec=task,
                task_count=spec.task_count,
                **({"parallelism": spec.parallelism} if spec.task_count > 1 else {}),
            )
        ],
        allocation_policy=allocation,
        logs_policy=batch_v1.LogsPolicy(destination=batch_v1.LogsPolicy.Destination.CLOUD_LOGGING),
        labels={"app": "duckless", "duckless-kind": spec.kind.value},
    )


_ENDED = ("to SUCCEEDED", "to FAILED", "to CANCELLED")


def billed_window_seconds(events) -> float | None:
    """From the VM request ("... to SCHEDULED") to the end: boot, image pull and Spot retries included.
    An upper bound: a zone stockout before the VM exists is counted too."""
    start = next((e.event_time for e in events if "to SCHEDULED" in e.description), None)
    end = next((e.event_time for e in reversed(events) if any(s in e.description for s in _ENDED)), None)
    return (end - start).total_seconds() if start and end and end >= start else None


_VM = re.compile(r"instances/([\w-]+)")
_TASK_ENDED = re.compile(r"to (SUCCEEDED|FAILED)")


def task_vm_end(events) -> tuple[str, datetime] | None:
    """The VM a task last ran on, and when it ended; None while it runs or when unknown."""
    started = (_VM.search(e.description) for e in reversed(events) if "to RUNNING" in e.description)
    vm = next((m.group(1) for m in started if m), None)
    end = next((e.event_time for e in reversed(events) if _TASK_ENDED.search(e.description)), None)
    return (vm, end) if vm and end else None


def vm_seconds(requested_at: datetime, task_ends: Iterable[tuple[str, datetime]]) -> float:
    """Batch deletes a VM once no task is left for it (measured): each VM is billed from the VM
    request to the end of its last task, boot included."""
    last: dict[str, datetime] = {}
    for vm, end in task_ends:
        last[vm] = max(end, last.get(vm, end))
    return sum(max((end - requested_at).total_seconds(), 0.0) for end in last.values())


def task_counts(job: batch_v1.Job) -> TaskCounts | None:
    total = job.task_groups[0].task_count if job.task_groups else 1
    if total <= 1:
        return None
    counts = next((dict(group.counts) for group in job.status.task_groups.values()), {})
    succeeded, failed = counts.get("SUCCEEDED", 0), counts.get("FAILED", 0)
    if "RUNNING" in counts or "ASSIGNED" in counts:
        running = counts.get("RUNNING", 0) + counts.get("ASSIGNED", 0)
    else:  # left out of the counts (measured): what is neither waiting nor ended is running
        waiting = counts.get("PENDING", 0) + counts.get("QUEUED", 0) + counts.get("SCHEDULED", 0)
        running = max(total - succeeded - failed - waiting, 0) if counts else 0
    return TaskCounts(total=total, succeeded=succeeded, failed=failed, running=running)


def requested_at(events) -> datetime | None:
    return next((e.event_time for e in events if "to SCHEDULED" in e.description), None)


def local_ssd_gb(policy: batch_v1.AllocationPolicy.InstancePolicy) -> int:
    return sum(d.new_disk.size_gb for d in policy.disks if d.new_disk.type_ == "local-ssd")


def status_from_job(job: batch_v1.Job) -> JobStatus:
    policy = job.allocation_policy.instances[0].policy
    state = _STATES.get(job.status.state, JobState.UNKNOWN)
    run_seconds = job.status.run_duration.total_seconds() if job.status.run_duration else None
    events = job.status.status_events
    return JobStatus(
        job_id=job.name.rsplit("/", 1)[-1],
        uid=job.uid,
        state=state,
        machine=policy.machine_type,
        spot=policy.provisioning_model == batch_v1.AllocationPolicy.ProvisioningModel.SPOT,
        created_at=job.create_time,
        run_seconds=run_seconds,
        events=tuple(JobEvent(at=e.event_time, description=e.description.split(" for job ")[0]) for e in events),
        billed_seconds=(billed_window_seconds(events) or run_seconds) if state.is_terminal else None,
        local_ssd_gb=local_ssd_gb(policy),
        tasks=task_counts(job),
    )


# ---------- adapter ----------


class BatchExecutor:
    def __init__(self, client: batch_v1.BatchServiceClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings

    def _parent(self) -> str:
        return f"projects/{self._settings.project}/locations/{self._settings.region}"

    def _name(self, job_id: str) -> str:
        return f"{self._parent()}/jobs/{job_id}"

    def submit(self, spec: JobSpec) -> JobStatus:
        created = self._client.create_job(
            parent=self._parent(), job_id=spec.job_id, job=build_job(spec, self._settings)
        )
        return status_from_job(created)

    def get(self, job_id: str) -> JobStatus:
        try:
            return self._status(self._client.get_job(name=self._name(job_id)))
        except NotFound as e:
            raise JobNotFoundError(job_id) from e

    def _status(self, job: batch_v1.Job) -> JobStatus:
        """A fan-out job that ended is billed per VM, from its tasks (one list call)."""
        status = status_from_job(job)
        start = requested_at(job.status.status_events)
        if status.tasks is None or not status.state.is_terminal or start is None:
            return status
        tasks = self._client.list_tasks(parent=f"{job.name}/taskGroups/{job.task_groups[0].name.rsplit('/', 1)[-1]}")
        ends = (found for t in tasks if (found := task_vm_end(t.status.status_events)))
        return replace(status, billed_seconds=vm_seconds(start, ends) or status.billed_seconds)

    def recent(self, limit: int) -> tuple[JobStatus, ...]:
        jobs = self._client.list_jobs(
            request=batch_v1.ListJobsRequest(
                parent=self._parent(), filter=DUCKLESS_FILTER, order_by="create_time desc", page_size=limit
            )
        )
        return tuple(self._status(job) for job in islice(jobs, limit))  # stops paging once enough

    def cancel(self, job_id: str) -> None:
        if not hasattr(self._client, "cancel_job"):
            raise DucklessError(
                f"cancelling a Batch job needs google-cloud-batch>={CANCEL_MIN_VERSION}; this environment has an "
                "older one (Airflow 2.10 pins 0.17.33): upgrade it, or cancel with the duckless CLI"
            )
        try:
            self._client.cancel_job(name=self._name(job_id))
        except NotFound as e:
            raise JobNotFoundError(job_id) from e
