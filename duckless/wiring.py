"""Single wiring point: binds the service functions to the GCP adapters.

Adapters are built lazily (and once): `duckless --help` or a rejected job must not pay
for, or fail on, Google credential discovery.
"""

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from importlib import metadata, resources
from pathlib import Path

from duckless import service
from duckless.core.cost import PriceTable
from duckless.core.fanout import Partition
from duckless.core.infra import DestroyPlan, InfraRequest, InfraStatus
from duckless.core.job import JobReport, JobRequest, JobStatus, LogLine
from duckless.core.lake import lake_env
from duckless.core.preflight import PreflightReport
from duckless.core.sizing import Sizing
from duckless.settings import Settings


@dataclass(frozen=True, slots=True)
class Services:
    run_job: Callable[[JobRequest], JobStatus]
    size_job: Callable[[JobRequest], Sizing]
    get_job: Callable[[str], JobReport]
    list_jobs: Callable[[int], tuple[JobReport, ...]]
    job_logs: Callable[[str, datetime | None], tuple[LogLine, ...]]
    cancel_job: Callable[[str], None]
    preflight: Callable[[str, bool, int | None, int], PreflightReport]
    list_partitions: Callable[[JobRequest], tuple[Partition, ...]]
    retry_job: Callable[[str, int | None], JobStatus]
    reduce_job: Callable[[str], JobStatus]
    has_reduce: Callable[[str], bool]


def gcp_services(settings: Settings) -> Services:
    @cache
    def executor():
        from duckless.core.routing import ExecutorKind
        from duckless.executor_router import RoutingExecutor

        def batch():
            from google.cloud import batch_v1

            from duckless.adapters.batch import BatchExecutor

            return BatchExecutor(batch_v1.BatchServiceClient(), settings)

        def cloud_run():
            from google.cloud import run_v2

            from duckless.adapters.cloud_run import CloudRunExecutor

            return CloudRunExecutor(run_v2.JobsClient(), run_v2.ExecutionsClient(), settings, run_v2.TasksClient())

        # Order matters for lookups by id: Batch first, it holds most jobs.
        return RoutingExecutor({ExecutorKind.BATCH: batch, ExecutorKind.CLOUD_RUN: cloud_run})

    @cache
    def storage_client():
        from google.cloud import storage

        return storage.Client(project=settings.project)

    @cache
    def artifact_store():
        from duckless.adapters.gcs import GcsArtifactStore

        return GcsArtifactStore(storage_client(), settings.bucket)

    @cache
    def object_lister():
        from duckless.adapters.gcs import GcsObjectLister

        return GcsObjectLister(storage_client())

    @cache
    def log_reader():
        from google.cloud import logging as cloud_logging

        from duckless.adapters.cloud_logging import CloudLoggingLogReader

        return CloudLoggingLogReader(cloud_logging.Client(project=settings.project), settings.project)

    @cache
    def quota_reader():
        from google.cloud import compute_v1

        from duckless.adapters.compute_quotas import ComputeQuotaReader

        return ComputeQuotaReader(compute_v1.RegionsClient(), settings.project)

    return Services(
        run_job=lambda request: service.run_job(
            request,
            executor=executor(),
            artifact_store=artifact_store(),
            default_image=settings.image,
            clock=lambda: datetime.now(UTC),
            nonce=lambda: uuid.uuid4().hex,
            platform_env={**lake_env(settings.lake), "DUCKLESS_CLI_VERSION": cli_version()},
            is_file=lambda path: Path(path).is_file(),
            object_lister=object_lister(),
        ),
        size_job=lambda request: service.size_job(request, artifact_store=artifact_store()),
        get_job=lambda job_id: service.get_job(
            job_id, executor=executor(), artifact_store=artifact_store(), prices=price_table, region=settings.region
        ),
        list_jobs=lambda limit: service.list_jobs(
            limit, executor=executor(), prices=price_table, region=settings.region
        ),
        job_logs=lambda job_id, since: service.job_logs(
            job_id, executor=executor(), log_reader=log_reader(), since=since
        ),
        cancel_job=lambda job_id: service.cancel_job(job_id, executor=executor()),
        preflight=lambda machine, spot, local_ssd_count, workers=1: service.preflight(
            machine,
            spot=spot,
            local_ssd_count=local_ssd_count,
            quota_reader=quota_reader(),
            region=settings.region,
            workers=workers,
        ),
        list_partitions=lambda request: service.list_partitions(request, object_lister=object_lister()),
        retry_job=lambda job_id, workers=None: service.retry_job(
            job_id,
            executor=executor(),
            artifact_store=artifact_store(),
            clock=lambda: datetime.now(UTC),
            nonce=lambda: uuid.uuid4().hex,
            platform_env={**lake_env(settings.lake), "DUCKLESS_CLI_VERSION": cli_version()},
            workers=workers,
        ),
        reduce_job=lambda job_id: service.reduce_job(
            job_id,
            executor=executor(),
            artifact_store=artifact_store(),
            clock=lambda: datetime.now(UTC),
            nonce=lambda: uuid.uuid4().hex,
            platform_env={**lake_env(settings.lake), "DUCKLESS_CLI_VERSION": cli_version()},
        ),
        has_reduce=lambda job_id: service.has_reduce(job_id, artifact_store=artifact_store()),
    )


@cache
def price_table() -> PriceTable:
    """List prices shipped with the package (scripts/update_prices.py), read on the first ended job."""
    return PriceTable.from_dict(json.loads((resources.files("duckless") / "prices.json").read_text()))


IAM_PROPAGATION_SECONDS = 60


@dataclass(frozen=True, slots=True)
class InfraServices:
    init: Callable[[InfraRequest, Callable[[str], None]], InfraStatus]
    destroy: Callable[[InfraRequest, Callable[[str], None]], InfraStatus]
    plan_destroy: Callable[[InfraRequest], DestroyPlan]


def module_dir() -> Path:
    """The Terraform module shipped in the package (same version as the CLI)."""
    return Path(str(resources.files("duckless") / "terraform"))


def cli_version() -> str:
    return metadata.version("duckless")


def gcp_infra_services() -> InfraServices:
    """Only needs the caller's credentials: `init` creates what the job settings point to."""

    @cache
    def deployer():
        from google.cloud import config_v1

        from duckless.adapters.infra_manager import InfraManagerDeployer

        return InfraManagerDeployer(config_v1.ConfigClient())

    def bootstrap(project: str):
        import google.auth
        from google.auth.transport.requests import AuthorizedSession
        from google.cloud import storage

        from duckless.adapters.gcp_bootstrap import GcpInfraBootstrap

        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return GcpInfraBootstrap(AuthorizedSession(credentials), storage.Client(project=project))

    return InfraServices(
        init=lambda request, on_step: service.init_infra(
            request,
            bootstrap=bootstrap(request.project),
            deployer=deployer(),
            module_dir=module_dir(),
            version=cli_version(),
            on_step=on_step,
            wait_for_iam=lambda: time.sleep(IAM_PROPAGATION_SECONDS),
        ),
        destroy=lambda request, on_step: service.destroy_infra(
            request,
            bootstrap=bootstrap(request.project),
            deployer=deployer(),
            on_step=on_step,
            wait_for_iam=lambda: time.sleep(IAM_PROPAGATION_SECONDS),
        ),
        plan_destroy=lambda request: service.plan_destroy(
            request, bootstrap=bootstrap(request.project), deployer=deployer()
        ),
    )
