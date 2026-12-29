"""In-memory fakes of duckless.ports: structural (Protocol) matches, no inheritance needed."""

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from duckless.core.errors import InvalidJobError, JobNotFoundError
from duckless.core.job import JobSpec, JobState, JobStatus, LogLine, TaskCounts
from duckless.core.quota import Quota

NOW = datetime(2026, 10, 2, 9, 30, tzinfo=UTC)


class FakeExecutor:
    def __init__(self) -> None:
        self.submitted: dict[str, JobSpec] = {}
        self.states: dict[str, JobState] = {}
        self.tasks: dict[str, TaskCounts] = {}
        self.cancelled: list[str] = []

    def submit(self, spec: JobSpec) -> JobStatus:
        self.submitted[spec.job_id] = spec
        self.states[spec.job_id] = JobState.QUEUED
        return self.get(spec.job_id)

    def get(self, job_id: str) -> JobStatus:
        if job_id not in self.submitted:
            raise JobNotFoundError(job_id)
        spec = self.submitted[job_id]
        return JobStatus(
            job_id=job_id,
            uid=f"uid-{job_id}",
            state=self.states[job_id],
            machine=spec.machine.name,
            spot=spec.spot,
            created_at=NOW,
            billed_seconds=600.0 if self.states[job_id].is_terminal else None,
            local_ssd_gb=375 * spec.local_ssd_count,
            tasks=self.tasks.get(job_id),
        )

    def cancel(self, job_id: str) -> None:
        self.get(job_id)
        self.cancelled.append(job_id)

    def recent(self, limit: int) -> tuple[JobStatus, ...]:
        return tuple(self.get(job_id) for job_id in reversed(self.submitted))[:limit]


class FakeArtifactStore:
    def __init__(self) -> None:
        self.uploads: dict[str, Path] = {}
        self.stage_uploads: list[tuple[str, Path, str]] = []
        self.code: dict[str, Path] = {}
        self.documents: dict[tuple[str, str], Mapping[str, Any]] = {}
        self.partition_metrics: dict[str, tuple[Mapping[str, Any], ...]] = {}
        self.metrics: dict[str, Mapping[str, Any]] = {}
        self.reads: list[str] = []

    def upload_source(self, job_id: str, source: Path, name: str | None = None) -> str:
        self.uploads[job_id] = source
        self.stage_uploads.append((job_id, source, name or source.name))
        return f"gs://work/runs/{job_id}/{name or source.name}"

    def upload_code(self, job_id: str, directory: Path) -> str:
        if not directory.is_dir():
            raise InvalidJobError(f"--code {directory}: not a directory")
        self.code[job_id] = directory
        return f"gs://work/runs/{job_id}/code.zip"

    def runner_env(self, job_id: str) -> Mapping[str, str]:
        return {"DUCKLESS_JOB_ID": job_id, "DUCKLESS_BUCKET": "work"}

    def read_metrics(self, job_id: str) -> Mapping[str, Any] | None:
        self.reads.append(job_id)
        return self.metrics.get(job_id)

    def upload_document(self, job_id: str, name: str, document: Mapping[str, Any]) -> str:
        self.documents[(job_id, name)] = document
        return f"gs://work/runs/{job_id}/{name}"

    def read_document(self, job_id: str, name: str) -> Mapping[str, Any] | None:
        return self.documents.get((job_id, name))

    def output_uri(self, job_id: str) -> str:
        return f"gs://work/runs/{job_id}/output"

    def partitions(self, job_id: str) -> Mapping[str, Any]:
        return self.documents[(job_id, "partitions.json")]

    def read_partition_metrics(self, job_id: str) -> tuple[Mapping[str, Any], ...]:
        return self.partition_metrics.get(job_id, ())

    def run_ids(self, prefix: str) -> tuple[str, ...]:
        return tuple(job_id for job_id in self.metrics if job_id.startswith(prefix))


class FakeLogReader:
    def __init__(self) -> None:
        self.lines: dict[str, tuple[LogLine, ...]] = {}

    def read(self, status: JobStatus, since: datetime | None = None, limit: int = 200) -> tuple[LogLine, ...]:
        return tuple(line for line in self.lines.get(status.uid, ()) if since is None or line.at > since)[:limit]


class FakeQuotaReader:
    def __init__(self, quotas: Mapping[str, Quota]) -> None:
        self.quotas = quotas

    def regional_quotas(self, region: str) -> Mapping[str, Quota]:
        return self.quotas


@pytest.fixture
def executor() -> FakeExecutor:
    return FakeExecutor()


@pytest.fixture
def artifact_store() -> FakeArtifactStore:
    return FakeArtifactStore()


@pytest.fixture
def log_reader() -> FakeLogReader:
    return FakeLogReader()


@pytest.fixture
def sql_file(tmp_path: Path) -> Path:
    path = tmp_path / "daily_revenue.sql"
    path.write_text("SELECT 42;")
    return path
