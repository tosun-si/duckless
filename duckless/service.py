"""Operations shared by the CLI, the SDK and (later) the SaaS control plane.

Each function takes the ports it needs as keyword arguments; duckless.wiring binds them to
the GCP adapters. Rules stay in duckless.core, side effects go through the ports.
"""

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from itertools import islice
from pathlib import Path

from duckless.core.cost import PriceTable, job_cost
from duckless.core.errors import DucklessError, InvalidJobError
from duckless.core.fanout import (
    Partition,
    check_partitions,
    combine_partition_metrics,
    match_partitions,
    parse_pattern,
    partitions_document,
    task_groups,
    value_partitions,
    workers_for,
)
from duckless.core.infra import (
    BOOTSTRAP_APIS,
    CATALOG_BOOTSTRAP_APIS,
    IAM_ADMIN_ROLE,
    RUNNER_GRANTS_ONLY,
    DestroyPlan,
    InfraRequest,
    InfraStatus,
    deployment_id,
    deployment_inputs,
    destroy_plan,
    infra_sa_roles,
    infra_service_account_id,
    module_prefix,
    psa_cleanup_command,
    psa_range_name,
    resolved_request,
    runner_service_account,
    staging_bucket,
)
from duckless.core.job import (
    JobKind,
    JobReport,
    JobRequest,
    JobSpec,
    JobStatus,
    LogLine,
    Stage,
    is_fan_out,
    job_id_head,
    job_name,
    job_stages,
    merged_env,
    new_job_id,
    plan_job,
    runs_of,
)
from duckless.core.machine import resolve_machine
from duckless.core.org_policy import CONSTRAINTS, org_policy_checks
from duckless.core.preflight import PreflightReport, preflight_report, rejected_machine
from duckless.core.reduce import OUTPUTS_KEY, REDUCE_KEY, plan_reduce, reduce_env, reduce_request
from duckless.core.retry import (
    PARTITIONS_DOCUMENT,
    SUBMISSION_DOCUMENT,
    failed_partitions,
    retry_partitions,
    retry_partitions_document,
    submission_document,
    submitted_spec,
)
from duckless.core.sizing import HISTORY_RUNS, Sizing, choose_machine
from duckless.ports import (
    ArtifactStore,
    Executor,
    InfraBootstrap,
    InfraDeployer,
    LogReader,
    ObjectLister,
    QuotaReader,
)

# Runs without metrics (running, killed) are skipped: read a few more than HISTORY_RUNS at most.
MAX_METRICS_READS = 2 * HISTORY_RUNS


def run_job(
    request: JobRequest,
    *,
    executor: Executor,
    artifact_store: ArtifactStore,
    default_image: str,
    clock: Callable[[], datetime],
    nonce: Callable[[], str],
    platform_env: Mapping[str, str] | None = None,
    is_file: Callable[[str], bool],
    object_lister: ObjectLister | None = None,
) -> JobStatus:
    # Everything that can be rejected is rejected before the upload.
    job_stages(request, is_file)  # a bad source fails before listing a bucket
    partitions = list_partitions(request, object_lister=object_lister) if is_fan_out(request) else ()
    groups = task_groups(partitions, workers_for(request.workers, len(partitions)), request.partitions_per_task)
    draft = plan_job(
        request,
        default_image=default_image,
        now=clock(),
        nonce=nonce(),
        is_file=is_file,
        task_count=len(groups),
    )
    reduce = reduce_request(request)
    reduce_draft = (
        plan_reduce(reduce, default_image=default_image, now=clock(), nonce=nonce(), is_file=is_file)
        if reduce
        else None
    )
    uploaded = _upload(draft, request, job_stages(request, is_file), artifact_store)
    if partitions:
        outputs = artifact_store.output_uri(draft.job_id)
        document = partitions_document(partitions, groups, outputs)
        uri = artifact_store.upload_document(draft.job_id, PARTITIONS_DOCUMENT, document)
        uploaded = replace(uploaded, partitions_uri=uri)
        submitted = {
            **submission_document(
                uploaded, name=job_name(request), user_env=request.env, partitions_per_task=request.partitions_per_task
            ),
            OUTPUTS_KEY: outputs,
        }
        if reduce and reduce_draft:  # uploaded now, with the partitions' code: `duckless reduce` needs no local file
            reduce_spec = replace(
                reduce_draft,
                code_uri=uploaded.code_uri,
                stages=_upload_stages(draft.job_id, job_stages(reduce, is_file), artifact_store, "reduce"),
            )
            submitted[REDUCE_KEY] = submission_document(
                reduce_spec, name=job_name(reduce), user_env=request.env, partitions_per_task=None
            )
        artifact_store.upload_document(draft.job_id, SUBMISSION_DOCUMENT, submitted)  # what a retry reuses
    return executor.submit(replace(uploaded, env=_runner_env(uploaded, request.env, platform_env, artifact_store)))


def _runner_env(
    spec: JobSpec, user_env: Mapping[str, str], platform_env: Mapping[str, str] | None, store: ArtifactStore
) -> tuple[tuple[str, str], ...]:
    run_facts = {"DUCKLESS_IMAGE_REF": spec.image}  # recorded in the job's metrics
    return merged_env(user_env, {**(platform_env or {}), **run_facts, **store.runner_env(spec.job_id)})


def retry_job(
    job_id: str,
    *,
    executor: Executor,
    artifact_store: ArtifactStore,
    clock: Callable[[], datetime],
    nonce: Callable[[], str],
    platform_env: Mapping[str, str] | None = None,
    workers: int | None = None,
) -> JobStatus:
    """A new job running again the partitions of an ended fan-out job that failed or left no metrics,
    with its code, image, machine and variables; `workers` defaults to the first run's."""
    status = executor.get(job_id)
    if not status.state.is_terminal:
        raise InvalidJobError(f"{job_id} is {status.state}: retry it once it has ended")
    document = artifact_store.read_document(job_id, PARTITIONS_DOCUMENT)
    submitted = artifact_store.read_document(job_id, SUBMISSION_DOCUMENT)
    if document is None or submitted is None:
        raise InvalidJobError(
            f"{job_id}: not a fan-out job submitted by DuckLess 0.11 or later; run it again with `duckless run`"
        )
    failed = failed_partitions(document, artifact_store.read_partition_metrics(job_id))
    if not failed:
        raise InvalidJobError(f"{job_id}: every partition succeeded, nothing to retry")
    partitions = retry_partitions(document, failed)
    count = workers_for(workers or submitted.get("workers"), len(partitions))
    groups = task_groups(partitions, count, submitted.get("partitions_per_task"))
    spec = submitted_spec(
        submitted,
        job_id=new_job_id(submitted["name"], clock(), nonce()),
        task_count=len(groups),
        parallelism=min(count, len(groups)),
        partitions_uri="pending-upload",
    )
    uri = artifact_store.upload_document(
        spec.job_id, PARTITIONS_DOCUMENT, retry_partitions_document(document, failed, groups, retry_of=job_id)
    )
    artifact_store.upload_document(spec.job_id, SUBMISSION_DOCUMENT, {**submitted, "retry_of": job_id})
    spec = replace(spec, partitions_uri=uri)
    return executor.submit(
        replace(spec, env=_runner_env(spec, submitted.get("env") or {}, platform_env, artifact_store))
    )


def reduce_job(
    job_id: str,
    *,
    executor: Executor,
    artifact_store: ArtifactStore,
    clock: Callable[[], datetime],
    nonce: Callable[[], str],
    platform_env: Mapping[str, str] | None = None,
) -> JobStatus:
    """The reduce of an ended fan-out job (or of its retry) whose partitions all succeeded: a new job
    with the sources given at submit time, reading the partitions' outputs under PARTITIONS_OUTPUT."""
    status = executor.get(job_id)
    if not status.state.is_terminal:
        raise InvalidJobError(f"{job_id} is {status.state}: its reduce runs once it has ended")
    submitted = artifact_store.read_document(job_id, SUBMISSION_DOCUMENT)
    document = artifact_store.read_document(job_id, PARTITIONS_DOCUMENT)
    if submitted is None or document is None or not submitted.get(REDUCE_KEY):
        raise InvalidJobError(f"{job_id}: no reduce step; give one at submit time with --reduce")
    failed = failed_partitions(document, artifact_store.read_partition_metrics(job_id))
    if failed:
        raise InvalidJobError(
            f"{job_id}: {len(failed)} partition(s) did not succeed; run `duckless retry {job_id}`, "
            "the reduce runs after it"
        )
    step = submitted[REDUCE_KEY]
    spec = submitted_spec(step, job_id=new_job_id(step["name"], clock(), nonce()))
    artifact_store.upload_document(spec.job_id, SUBMISSION_DOCUMENT, {**step, "reduce_of": job_id})
    env = reduce_env(submitted, job_id)
    return executor.submit(replace(spec, env=_runner_env(spec, env, platform_env, artifact_store)))


def has_reduce(job_id: str, *, artifact_store: ArtifactStore) -> bool:
    """Whether the fan-out job (or the job it retries) was submitted with a reduce."""
    submitted = artifact_store.read_document(job_id, SUBMISSION_DOCUMENT)
    return bool(submitted and submitted.get(REDUCE_KEY))


def _upload(draft: JobSpec, request: JobRequest, stages: tuple[Stage, ...], store: ArtifactStore) -> JobSpec:
    """The spec with the URIs of its uploaded code and source files (modules travel by name)."""
    if draft.kind is JobKind.COMMAND:
        return draft
    code_uri = store.upload_code(draft.job_id, request.code) if request.code else None  # first: may be refused
    if draft.kind is not JobKind.STAGES:
        return replace(draft, source_uri=store.upload_source(draft.job_id, Path(stages[0].ref)))
    return replace(draft, code_uri=code_uri, stages=_upload_stages(draft.job_id, stages, store, "stages"))


def _upload_stages(job_id: str, stages: tuple[Stage, ...], store: ArtifactStore, folder: str) -> tuple[str, ...]:
    """The runner args of the stages, their files uploaded to <folder>/NN-<name> of the run."""
    return tuple(
        stage.runner_arg(
            store.upload_source(job_id, Path(stage.ref), f"{folder}/{i:02d}-{Path(stage.ref).name}")
            if stage.is_file
            else None
        )
        for i, stage in enumerate(stages, 1)
    )


def list_partitions(request: JobRequest, *, object_lister: ObjectLister | None) -> tuple[Partition, ...]:
    """The partitions of a fan-out job, in the order of its tasks: listed from GCS, or the values given."""
    if request.partition_values:
        partitions = value_partitions(request.partition_values)
        check_partitions(partitions, "--partition-values")
        return partitions
    if object_lister is None or not request.partitions:
        raise DucklessError("listing partitions needs an object lister")
    pattern = parse_pattern(request.partitions)
    partitions = match_partitions(pattern, object_lister.objects(pattern.bucket, pattern.prefix))
    check_partitions(partitions, f"--partitions {request.partitions}")
    return partitions


def _metrics(job_id: str, store: ArtifactStore) -> Mapping | None:
    """The runner's metrics; for a fan-out job, its partitions' metrics combined."""
    metrics = store.read_metrics(job_id)
    return metrics if metrics is not None else combine_partition_metrics(store.read_partition_metrics(job_id))


def size_job(request: JobRequest, *, artifact_store: ArtifactStore) -> Sizing:
    """The machine for `--machine auto`, from the metrics of the job's recent runs (same name); for a
    fan-out job, the machine of one worker, from the partition that needed the most."""
    head = job_id_head(job_name(request))
    candidates = runs_of(head, artifact_store.run_ids(head))[:MAX_METRICS_READS]
    metrics = (_metrics(job_id, artifact_store) for job_id in candidates)
    history = tuple(islice((m for m in metrics if m), HISTORY_RUNS))  # stops reading once enough
    return choose_machine(
        history, placement=request.placement, spot=request.spot, local_ssd_count=request.local_ssd_count
    )


def get_job(
    job_id: str,
    *,
    executor: Executor,
    artifact_store: ArtifactStore,
    prices: Callable[[], PriceTable] | None = None,
    region: str = "",
) -> JobReport:
    """Status; once the job has ended, its metrics and its cost at list prices (when `prices` is given)."""
    status = executor.get(job_id)
    if not status.state.is_terminal:
        return JobReport(status)
    cost = job_cost(status, region, prices()) if prices is not None else None
    return JobReport(status, _metrics(job_id, artifact_store), cost)


def list_jobs(
    limit: int,
    *,
    executor: Executor,
    prices: Callable[[], PriceTable] | None = None,
    region: str = "",
) -> tuple[JobReport, ...]:
    """Most recent jobs first, with the cost of the ended ones; no metrics (one GCS read per job)."""
    statuses = executor.recent(limit)
    table = prices() if prices is not None and any(s.state.is_terminal for s in statuses) else None
    return tuple(
        JobReport(status, cost=job_cost(status, region, table) if table and status.state.is_terminal else None)
        for status in statuses
    )


def job_logs(
    job_id: str, *, executor: Executor, log_reader: LogReader, since: datetime | None = None, limit: int = 200
) -> tuple[LogLine, ...]:
    # Log entries are labelled by platform-specific ids (Batch job uid, Cloud Run execution).
    return log_reader.read(executor.get(job_id), since=since, limit=limit)


def cancel_job(job_id: str, *, executor: Executor) -> None:
    executor.cancel(job_id)


def preflight(
    machine: str,
    *,
    spot: bool,
    local_ssd_count: int | None,
    quota_reader: QuotaReader,
    region: str,
    workers: int = 1,
) -> PreflightReport:
    try:
        resolved, count = resolve_machine(machine, local_ssd_count)
    except DucklessError as e:
        return rejected_machine(region, str(e))
    return preflight_report(region, resolved, count, spot, quota_reader.regional_quotas(region), workers)


def _infra_email(request: InfraRequest) -> str:
    return f"{infra_service_account_id(request)}@{request.project}.iam.gserviceaccount.com"


def _infra_account(request: InfraRequest) -> str:
    return f"serviceAccount:{_infra_email(request)}"


def _grant_infra_roles(
    request: InfraRequest, bootstrap: InfraBootstrap, wait_for_iam: Callable[[], None], on_step: Callable[[str], None]
) -> None:
    """The Infrastructure Manager account gets its roles only while it applies or deletes."""
    member = _infra_account(request)
    roles = infra_sa_roles(bool(request.ducklake), request.bigquery)
    changed = bootstrap.grant_project_roles(request.project, member, roles)
    # Project IAM admin, but only to grant or revoke the runner's roles: never Owner, never anyone else's.
    changed = bootstrap.grant_project_roles(request.project, member, (IAM_ADMIN_ROLE,), RUNNER_GRANTS_ONLY) or changed
    if changed:
        on_step("waiting for the new IAM grants to propagate")
        wait_for_iam()


def _revoke_infra_roles(request: InfraRequest, bootstrap: InfraBootstrap) -> None:
    member = _infra_account(request)
    # Every role it may hold, including the unconditional IAM admin of DuckLess 0.4.0 and earlier.
    roles = (*infra_sa_roles(ducklake=True, bigquery=True), IAM_ADMIN_ROLE)
    bootstrap.revoke_project_roles(request.project, member, roles)
    bootstrap.revoke_project_roles(request.project, member, (IAM_ADMIN_ROLE,), RUNNER_GRANTS_ONLY)


def init_infra(
    request: InfraRequest,
    *,
    bootstrap: InfraBootstrap,
    deployer: InfraDeployer,
    module_dir: Path,
    version: str,
    on_step: Callable[[str], None],
    wait_for_iam: Callable[[], None],
) -> InfraStatus:
    """Idempotent: a second run applies the module of the current CLI version (upgrade)."""
    on_step("enabling the APIs Infra Manager needs")
    bootstrap.enable_apis(request.project, BOOTSTRAP_APIS)

    on_step("checking organization policies")
    policies = {c: bootstrap.effective_org_policy(request.project, c) for c in CONSTRAINTS}
    checks = org_policy_checks(request.region, policies)
    for check in checks:
        on_step(f"  {'ok  ' if check.ok else 'FAIL'}  {check.name}: {check.detail}")
    blocking = [c for c in checks if not c.ok]
    if blocking:
        # Nothing created yet: stop before Infra Manager fails on it minutes later.
        return InfraStatus(
            deployment_id(request), "BLOCKED", error="\n".join(f"{c.name}: {c.detail}" for c in blocking)
        )

    current = deployer.get(request.project, request.region, deployment_id(request))
    request = resolved_request(request, current)
    if request.ducklake:
        bootstrap.enable_apis(request.project, CATALOG_BOOTSTRAP_APIS)
        if bootstrap.has_private_service_access(request.project, request.network):
            on_step(f"DuckLake catalog: reusing the private services access of network '{request.network}'")
        else:
            on_step(f"DuckLake catalog: setting up private services access on network '{request.network}'")
            bootstrap.create_private_service_access(request.project, request.network, psa_range_name(request))

    on_step("service account for Infra Manager")
    infra_sa = bootstrap.ensure_service_account(
        request.project, infra_service_account_id(request), "DuckLess infra (Infrastructure Manager)"
    )
    _grant_infra_roles(request, bootstrap, wait_for_iam, on_step)
    try:
        on_step(f"uploading the Terraform module {version}")
        bucket = staging_bucket(request)
        bootstrap.ensure_bucket(request.project, request.region, bucket)
        source = bootstrap.upload_directory(module_dir, bucket, module_prefix(version))

        on_step(
            "applying with Infrastructure Manager (a few minutes"
            + (", ~10 more for Cloud SQL)" if request.ducklake else ")")
        )
        return deployer.apply(
            request.project,
            request.region,
            deployment_id(request),
            source,
            deployment_inputs(request),
            infra_sa,
        )
    finally:
        on_step("removing the Infra Manager account's roles (given back by the next init or destroy)")
        _revoke_infra_roles(request, bootstrap)


def plan_destroy(request: InfraRequest, *, bootstrap: InfraBootstrap, deployer: InfraDeployer) -> DestroyPlan:
    current = deployer.get(request.project, request.region, deployment_id(request))
    bucket = (current.outputs.get("work_bucket") if current else None) or None
    leftovers = current is None and (
        bootstrap.service_account_exists(request.project, _infra_email(request))
        or bootstrap.bucket_exists(staging_bucket(request))
    )
    return destroy_plan(request.name, current, bool(bucket) and bootstrap.bucket_has_objects(bucket), leftovers)


def destroy_infra(
    request: InfraRequest,
    *,
    bootstrap: InfraBootstrap,
    deployer: InfraDeployer,
    on_step: Callable[[str], None],
    wait_for_iam: Callable[[], None] = lambda: None,
) -> InfraStatus:
    """Deletes the Cloud Run jobs of past runs, the deployment, then what `init` created outside
    Terraform (infra SA, its grants, staging)."""
    on_step("deleting the Cloud Run jobs of past runs")
    deleted = bootstrap.delete_cloud_run_jobs(request.project, request.region, runner_service_account(request))
    on_step(f"  {deleted} deleted")
    current = deployer.get(request.project, request.region, deployment_id(request))
    if current is None:
        # An earlier destroy stopped after deleting the deployment: finish what it left.
        on_step("the deployment is already gone: removing what an interrupted destroy left")
        status = InfraStatus(deployment_id(request), "DELETED")
    else:
        on_step("giving the Infra Manager account its roles back for the deletion")
        _grant_infra_roles(resolved_request(request, current), bootstrap, wait_for_iam, on_step)
        on_step("deleting the Infra Manager deployment (a few minutes)")
        status = deployer.destroy(request.project, request.region, deployment_id(request))
        if not status.ok:
            _revoke_infra_roles(request, bootstrap)
            return status  # keep the infra SA (without roles): the next destroy needs it
    if current and current.outputs.get("ducklake_instance"):
        network = current.outputs.get("network", "default")
        on_step(f"kept: the private services access of network '{network}', shared by every Cloud SQL instance on it")
        on_step(
            "  only if nothing else on that network uses it (other Cloud SQL, Memorystore...), remove it with: "
            + psa_cleanup_command(request.project, network)
        )

    on_step("removing the Infra Manager service account and the staging bucket")
    infra_sa = f"{infra_service_account_id(request)}@{request.project}.iam.gserviceaccount.com"
    _revoke_infra_roles(request, bootstrap)
    bootstrap.delete_service_account(request.project, infra_sa)
    bootstrap.delete_bucket(staging_bucket(request))
    return status
