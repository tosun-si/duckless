from datetime import UTC, datetime
from pathlib import Path

import pytest

from duckless.core.errors import InvalidJobError, InvalidLocalSsdCountError
from duckless.core.job import (
    JobKind,
    JobRequest,
    JobSpec,
    JobState,
    Stage,
    StageKind,
    job_id_is_valid,
    job_name,
    new_job_id,
    parse_stage,
    plan_job,
)
from duckless.core.machine import MachineType

NOW = datetime(2026, 10, 2, 9, 30, tzinfo=UTC)


def spec(**overrides) -> JobSpec:
    return JobSpec(
        **{
            "job_id": "dl-job-1",
            "kind": JobKind.SQL,
            "image": "img",
            "machine": MachineType.parse("n2-highmem-16"),
            "spot": False,
            "local_ssd_count": 2,
            "max_run_seconds": 60,
            "source_uri": "gs://b/job.sql",
        }
        | overrides
    )


class TestNewJobId:
    def test_given_name_with_symbols_when_generating_then_id_is_a_valid_batch_id(self) -> None:
        # when
        job_id = new_job_id("Daily_Revenue (v2)", NOW, "ABCDEF")

        # then
        assert job_id == "dl-daily-revenue--v2-20261002-093000-abcd"
        assert job_id_is_valid(job_id)

    def test_given_very_long_name_when_generating_then_id_fits_63_chars(self) -> None:
        # when
        job_id = new_job_id("x" * 200, NOW, "abcd")

        # then
        assert len(job_id) <= 63
        assert job_id_is_valid(job_id)


class TestJobSpec:
    def test_given_sql_job_when_building_args_then_runner_gets_kind_and_uri(self) -> None:
        # when / then
        assert spec().runner_args == ("sql", "gs://b/job.sql")

    def test_given_command_job_when_building_args_then_command_is_passed_as_is(self) -> None:
        # when / then
        assert spec(kind=JobKind.COMMAND, source_uri=None, command=("dbt", "build")).runner_args == ("dbt", "build")

    @pytest.mark.parametrize(
        "overrides",
        [
            {"job_id": "Bad_Id"},
            {"kind": JobKind.COMMAND, "source_uri": None},
            {"source_uri": None},
            {"max_run_seconds": 0},
        ],
        ids=["bad-id", "command-without-command", "sql-without-source", "no-duration"],
    )
    def test_given_inconsistent_fields_when_building_then_raises(self, overrides: dict) -> None:
        # when / then
        with pytest.raises(InvalidJobError):
            spec(**overrides)

    def test_given_disallowed_local_ssd_count_when_building_then_raises(self) -> None:
        # when / then
        with pytest.raises(InvalidLocalSsdCountError):
            spec(local_ssd_count=1)


class TestJobState:
    @pytest.mark.parametrize("state", [JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED])
    def test_given_final_state_when_checking_then_terminal(self, state: JobState) -> None:
        # when / then
        assert state.is_terminal

    @pytest.mark.parametrize("state", [JobState.QUEUED, JobState.SCHEDULED, JobState.RUNNING, JobState.UNKNOWN])
    def test_given_live_state_when_checking_then_not_terminal(self, state: JobState) -> None:
        # when / then
        assert not state.is_terminal


class TestStages:
    @pytest.mark.parametrize(
        ("source", "kind"),
        [("jobs/a.sql", StageKind.SQL), ("b.PY", StageKind.PYTHON), ("shop.jobs.score", StageKind.MODULE)],
    )
    def test_given_a_source_when_parsing_then_file_or_module(self, source: str, kind: StageKind) -> None:
        # when
        stage = parse_stage(source, is_file=lambda path: path.endswith((".sql", ".PY")))

        # then
        assert stage == Stage(kind, source)

    @pytest.mark.parametrize(
        ("source", "is_file", "message"),
        [
            ("missing.sql", False, "no such file"),
            ("notes.txt", True, "unsupported source"),
            ("jobs/score", False, "unsupported source"),
            ("shop.class.score", False, "unsupported source"),
        ],
        ids=["missing-file", "other-file", "path", "keyword"],
    )
    def test_given_a_bad_source_when_parsing_then_refused(self, source: str, is_file: bool, message: str) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match=message):
            parse_stage(source, is_file=lambda _: is_file)

    def test_given_one_file_when_planning_then_the_runner_args_older_images_read(self) -> None:
        # when
        planned = plan(JobRequest(machine="n2-highmem-16", source="job.sql"))

        # then
        assert planned.kind is JobKind.SQL and planned.stages == ()

    def test_given_files_and_a_module_when_planning_then_a_stages_job_in_order(self) -> None:
        # when
        planned = plan(JobRequest(machine="n2-highmem-16", sources=("a.sql", "shop.jobs.score"), code=Path("src")))

        # then
        assert planned.kind is JobKind.STAGES
        assert planned.stages == ("sql:a.sql", "mod:shop.jobs.score")

    def test_given_a_module_without_code_or_image_when_planning_then_says_how_to_ship_it(self) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match=r"--code <directory>.*--image"):
            plan(JobRequest(machine="n2-highmem-16", source="shop.jobs.score"))

    def test_given_a_module_in_an_image_when_planning_then_accepted(self) -> None:
        # when
        planned = plan(JobRequest(machine="n2-highmem-16", source="shop.jobs.score", image="acme/jobs:1"))

        # then
        assert planned.stages == ("mod:shop.jobs.score",) and planned.image == "acme/jobs:1"

    def test_given_a_stages_spec_when_building_args_then_code_first_then_stages(self) -> None:
        # given
        stages = spec(
            kind=JobKind.STAGES, source_uri=None, stages=("sql:gs://b/a.sql", "mod:shop.x"), code_uri="gs://c"
        )

        # when / then
        assert stages.runner_args == ("stages", "--code", "gs://c", "sql:gs://b/a.sql", "mod:shop.x")

    @pytest.mark.parametrize(
        ("request_", "name"),
        [
            (JobRequest(machine="m", sources=("jobs/prepare.sql", "shop.score")), "prepare"),
            (JobRequest(machine="m", source="shop.jobs.score"), "score"),
            (JobRequest(machine="m", source="shop.jobs.score", name="daily"), "daily"),
        ],
    )
    def test_given_sources_when_naming_then_the_first_one_or_the_name_given(
        self, request_: JobRequest, name: str
    ) -> None:
        # when / then
        assert job_name(request_) == name

    def test_given_source_and_sources_when_planning_then_refused(self) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="not both"):
            plan(JobRequest(machine="n2-highmem-16", source="a.sql", sources=("b.sql",)))


def plan(request: JobRequest) -> JobSpec:
    return plan_job(request, default_image="img", now=NOW, nonce="abcd", is_file=lambda p: p.endswith(".sql"))
