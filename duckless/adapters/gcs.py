"""Work bucket layout: gs://<bucket>/runs/<job_id>/{<source>, stages/<nn>-<source>, code.zip, metrics.json}."""

import io
import json
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from google.api_core.exceptions import Forbidden, NotFound
from google.cloud import storage

from duckless.core.code import check_code_size, is_shipped
from duckless.core.errors import InvalidJobError

RUNS_PREFIX = "runs"
OUTPUT_DIR = "output"  # the partitions' outputs, read by a reduce
METRICS_FILE = "metrics.json"
CODE_FILE = "code.zip"
PARTITION_METRICS_DIR = "partitions"  # runs/<id>/partitions/<index>.json, written by the runner


def run_object(job_id: str, name: str) -> str:
    return f"{RUNS_PREFIX}/{job_id}/{name}"


def zip_code(directory: Path) -> bytes:
    """The directory's files at their relative paths, without caches, virtualenvs and .env files."""
    if not directory.is_dir():
        raise InvalidJobError(f"--code {directory}: not a directory")
    files = sorted(p for p in directory.rglob("*") if p.is_file() and is_shipped(p.relative_to(directory)))
    check_code_size(sum(p.stat().st_size for p in files), str(directory))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(directory).as_posix())
    return buffer.getvalue()


def parse_metrics(raw: str) -> Mapping[str, Any] | None:
    """The runner writes metrics with DuckDB's COPY … (FORMAT json): one object per line."""
    first = next((line for line in raw.splitlines() if line.strip()), None)
    return json.loads(first) if first else None


class GcsArtifactStore:
    def __init__(self, client: storage.Client, bucket: str) -> None:
        self._bucket = client.bucket(bucket)

    def upload_source(self, job_id: str, source: Path, name: str | None = None) -> str:
        blob = self._bucket.blob(run_object(job_id, name or source.name))
        blob.upload_from_filename(str(source))
        return f"gs://{self._bucket.name}/{blob.name}"

    def upload_code(self, job_id: str, directory: Path) -> str:
        blob = self._bucket.blob(run_object(job_id, CODE_FILE))
        blob.upload_from_string(zip_code(directory), content_type="application/zip")
        return f"gs://{self._bucket.name}/{blob.name}"

    def runner_env(self, job_id: str) -> Mapping[str, str]:
        return {
            "DUCKLESS_JOB_ID": job_id,
            "DUCKLESS_BUCKET": self._bucket.name,
            "DUCKLESS_METRICS_URI": f"gs://{self._bucket.name}/{run_object(job_id, METRICS_FILE)}",
        }

    def run_ids(self, prefix: str) -> tuple[str, ...]:
        # One "directory" per run: list the prefixes, not every object.
        blobs = self._bucket.client.list_blobs(self._bucket, prefix=f"{RUNS_PREFIX}/{prefix}", delimiter="/")
        for _ in blobs.pages:  # prefixes are filled while paging
            pass
        return tuple(p.removeprefix(f"{RUNS_PREFIX}/").rstrip("/") for p in blobs.prefixes)

    def read_metrics(self, job_id: str) -> Mapping[str, Any] | None:
        blob = self._bucket.blob(run_object(job_id, METRICS_FILE))
        return parse_metrics(blob.download_as_text()) if blob.exists() else None

    def upload_document(self, job_id: str, name: str, document: Mapping[str, Any]) -> str:
        blob = self._bucket.blob(run_object(job_id, name))
        blob.upload_from_string(json.dumps(document), content_type="application/json")
        return f"gs://{self._bucket.name}/{blob.name}"

    def output_uri(self, job_id: str) -> str:
        return f"gs://{self._bucket.name}/{run_object(job_id, OUTPUT_DIR)}"

    def read_document(self, job_id: str, name: str) -> Mapping[str, Any] | None:
        blob = self._bucket.blob(run_object(job_id, name))
        return json.loads(blob.download_as_text()) if blob.exists() else None

    def read_partition_metrics(self, job_id: str) -> tuple[Mapping[str, Any], ...]:
        blobs = self._bucket.client.list_blobs(self._bucket, prefix=run_object(job_id, f"{PARTITION_METRICS_DIR}/"))
        parsed = (parse_metrics(blob.download_as_text()) for blob in blobs if blob.name.endswith(".json"))
        return tuple(m for m in parsed if m)


class GcsObjectLister:
    """Lists with the caller's credentials: they need storage.objects.list on the data bucket."""

    def __init__(self, client: storage.Client) -> None:
        self._client = client

    def objects(self, bucket: str, prefix: str):
        try:
            return [(blob.name, blob.size or 0) for blob in self._client.list_blobs(bucket, prefix=prefix)]
        except (NotFound, Forbidden) as e:
            raise InvalidJobError(
                f"cannot list gs://{bucket}/{prefix} to find the partitions: {e.message}; your credentials "
                "need storage.objects.list on that bucket (roles/storage.objectViewer)"
            ) from e
