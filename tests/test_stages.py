"""Jobs of several stages and Python modules: what is uploaded and what the runner gets."""

import zipfile
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import pytest

from duckless import service
from duckless.adapters.gcs import zip_code
from duckless.core.errors import InvalidJobError
from duckless.core.job import JobKind, JobRequest, JobStatus
from tests.conftest import NOW, FakeArtifactStore, FakeExecutor


@pytest.fixture
def run(executor: FakeExecutor, artifact_store: FakeArtifactStore) -> Callable[[JobRequest], JobStatus]:
    return lambda request: service.run_job(
        request,
        executor=executor,
        artifact_store=artifact_store,
        default_image="img",
        clock=lambda: NOW,
        nonce=lambda: "abcd1234",
        is_file=lambda path: Path(path).is_file(),
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    for name, text in {
        "prepare.sql": "CREATE TABLE t AS SELECT 1;",
        "publish.sql": "SELECT * FROM t;",
        "src/shop/__init__.py": "",
        "src/shop/jobs/score.py": "print('scored')",
    }.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    return tmp_path


class TestRunStages:
    def test_given_files_and_a_module_when_running_then_files_uploaded_in_order_and_code_shipped(
        self,
        run: Callable[[JobRequest], JobStatus],
        executor: FakeExecutor,
        artifact_store: FakeArtifactStore,
        project: Path,
    ) -> None:
        # given
        request = JobRequest(
            machine="n2-highmem-16",
            sources=(project / "prepare.sql", "shop.jobs.score", project / "publish.sql"),
            code=project / "src",
        )

        # when
        status = run(request)

        # then
        spec = executor.submitted[status.job_id]
        runs = f"gs://work/runs/{status.job_id}"
        assert spec.kind is JobKind.STAGES
        assert spec.runner_args == (
            "stages",
            "--code",
            f"{runs}/code.zip",
            f"sql:{runs}/stages/01-prepare.sql",
            "mod:shop.jobs.score",
            f"sql:{runs}/stages/03-publish.sql",
        )
        assert artifact_store.code[status.job_id] == project / "src"

    def test_given_one_file_with_code_when_running_then_a_stages_job(
        self, run: Callable[[JobRequest], JobStatus], executor: FakeExecutor, project: Path
    ) -> None:
        # when
        status = run(JobRequest(machine="n2-highmem-16", source=project / "prepare.sql", code=project / "src"))

        # then
        assert executor.submitted[status.job_id].runner_args[:2] == ("stages", "--code")

    def test_given_a_code_path_that_is_not_a_directory_when_running_then_refused_before_any_upload(
        self,
        run: Callable[[JobRequest], JobStatus],
        executor: FakeExecutor,
        artifact_store: FakeArtifactStore,
        project: Path,
    ) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="not a directory"):
            run(JobRequest(machine="n2-highmem-16", source="shop.jobs.score", code=project / "prepare.sql"))
        assert artifact_store.stage_uploads == [] and executor.submitted == {}

    def test_given_a_command_and_code_when_running_then_refused(
        self, run: Callable[[JobRequest], JobStatus], project: Path
    ) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="--code goes with sources"):
            run(JobRequest(machine="n2-highmem-16", image="acme/dbt:1", command=("dbt",), code=project / "src"))


class TestZipCode:
    def test_given_a_project_when_zipping_then_code_only_at_relative_paths(self, tmp_path: Path) -> None:
        # given
        for name in (
            "shop/__init__.py",
            "shop/jobs/score.py",
            "shop/rules.yaml",
            "shop/__pycache__/score.cpython-313.pyc",
            ".venv/lib/x.py",
            ".env",
            ".env.prod",
        ):
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text("x")

        # when
        names = sorted(zipfile.ZipFile(BytesIO(zip_code(tmp_path))).namelist())

        # then
        assert names == ["shop/__init__.py", "shop/jobs/score.py", "shop/rules.yaml"]

    def test_given_a_file_when_zipping_then_refused(self, tmp_path: Path) -> None:
        # given
        (tmp_path / "job.py").write_text("x")

        # when / then
        with pytest.raises(InvalidJobError, match="not a directory"):
            zip_code(tmp_path / "job.py")

    def test_given_too_much_when_zipping_then_refused_with_the_size(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # given
        monkeypatch.setattr("duckless.core.code.MAX_CODE_BYTES", 10)
        (tmp_path / "data.csv").write_text("x" * 100)

        # when / then
        with pytest.raises(InvalidJobError, match="put data on GCS"):
            zip_code(tmp_path)
