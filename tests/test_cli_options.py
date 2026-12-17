"""--project / --region work before or after the command name (`duckless init --project p`)."""

import pytest
from typer.testing import CliRunner

from duckless import cli
from duckless.core.infra import DestroyPlan, InfraRequest, InfraStatus
from duckless.wiring import InfraServices

ENV = {"DUCKLESS_BUCKET": "b", "DUCKLESS_SA": "sa", "DUCKLESS_IMAGE": "img"}


@pytest.fixture
def init_requests(monkeypatch: pytest.MonkeyPatch) -> list[InfraRequest]:
    requests: list[InfraRequest] = []

    def init(request: InfraRequest, on_step) -> InfraStatus:
        requests.append(request)
        return InfraStatus("d", "ACTIVE", {"envrc": "export DUCKLESS_PROJECT=p"})

    monkeypatch.setattr(
        cli,
        "_infra",
        lambda: InfraServices(
            init=init,
            destroy=lambda r, s: InfraStatus("d", "DELETED"),
            plan_destroy=lambda r: DestroyPlan(r.name, deployment_exists=True),
        ),
    )
    return requests


@pytest.fixture
def settings_projects(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    projects: list[str] = []

    class Services:
        def get_job(self, job_id):
            raise SystemExit(0)

    def fake(settings):
        projects.append(settings.project)
        return Services()

    monkeypatch.setattr(cli, "gcp_services", fake)
    return projects


class TestProjectAndRegionOptions:
    def test_given_options_after_init_when_running_then_request_uses_them(
        self, init_requests: list[InfraRequest]
    ) -> None:
        # when
        result = CliRunner().invoke(cli.app, ["init", "--project", "p1", "--region", "us-central1"], env={})

        # then
        assert result.exit_code == 0, result.output
        assert (init_requests[0].project, init_requests[0].region) == ("p1", "us-central1")

    def test_given_global_and_command_project_when_running_then_command_level_wins(
        self, init_requests: list[InfraRequest]
    ) -> None:
        # when
        result = CliRunner().invoke(cli.app, ["--project", "global", "init", "--project", "local"], env={})

        # then
        assert result.exit_code == 0, result.output
        assert init_requests[0].project == "local"

    def test_given_global_project_only_when_running_then_it_is_used(self, init_requests: list[InfraRequest]) -> None:
        # when
        CliRunner().invoke(cli.app, ["--project", "global", "init"], env={})

        # then
        assert init_requests[0].project == "global"

    def test_given_project_after_status_when_running_then_job_settings_use_it(
        self, settings_projects: list[str]
    ) -> None:
        # when
        CliRunner().invoke(cli.app, ["status", "dl-job", "--project", "p2"], env=ENV)

        # then
        assert settings_projects == ["p2"]


class TestRunSources:
    def test_given_files_a_module_and_code_when_running_then_one_request_with_the_stages_in_order(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        # given
        requests = []

        class Services:
            def run_job(self, request):
                requests.append(request)
                raise SystemExit(0)

        monkeypatch.setattr(cli, "gcp_services", lambda settings: Services())
        (tmp_path / "src").mkdir()

        # when
        result = CliRunner().invoke(
            cli.app,
            ["run", "prepare.sql", "shop.jobs.score", "--code", str(tmp_path / "src"), "--image", "acme/jobs:1"],
            env={**ENV, "DUCKLESS_PROJECT": "p"},
        )

        # then
        assert result.exit_code == 0, result.output
        assert requests[0].sources == ("prepare.sql", "shop.jobs.score")
        assert requests[0].code == tmp_path / "src" and requests[0].image == "acme/jobs:1"


class TestFanOutOptions:
    def test_given_plan_only_when_running_then_partitions_listed_and_nothing_submitted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # given
        from duckless.core.fanout import Partition

        requests = []

        class Services:
            def list_partitions(self, request):
                requests.append(request)
                return (Partition("gs://b/d=1", "d=1", 3 * 1024**2), Partition("gs://b/d=2", "d=2", 1024**2))

            def run_job(self, request):
                raise AssertionError("--plan-only must not submit")

        monkeypatch.setattr(cli, "gcp_services", lambda settings: Services())

        # when
        result = CliRunner().invoke(
            cli.app,
            ["run", "daily.sql", "--partitions", "gs://b/d=*", "--workers", "4", "--plan-only"],
            env={**ENV, "DUCKLESS_PROJECT": "p"},
        )

        # then
        assert result.exit_code == 0, result.output
        assert requests[0].partitions == "gs://b/d=*" and requests[0].workers == 4
        assert result.output.splitlines()[0] == "2 partition(s), 0.00 GB in 2 task(s), 2 at a time"
        assert "d=1" in result.output and "3.0 MB" in result.output

    def test_given_partitions_per_task_when_planning_then_grouped_and_passed_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # given
        from duckless.core.fanout import Partition

        requests = []

        class Services:
            def list_partitions(self, request):
                requests.append(request)
                return tuple(Partition(f"gs://b/d={i}", f"d={i}", 1024) for i in range(5))

        monkeypatch.setattr(cli, "gcp_services", lambda settings: Services())

        # when
        result = CliRunner().invoke(
            cli.app,
            ["run", "daily.sql", "--partitions", "gs://b/d=*", "--partitions-per-task", "2", "--plan-only"],
            env={**ENV, "DUCKLESS_PROJECT": "p"},
        )

        # then
        assert result.exit_code == 0, result.output
        assert requests[0].partitions_per_task == 2
        assert result.output.splitlines()[0] == "5 partition(s), 0.00 GB in 3 task(s), 3 at a time"


class TestFanOutRendering:
    def test_given_a_failed_fan_out_job_when_rendering_then_the_retry_command(self) -> None:
        # given
        metrics = {"job_id": "dl-m-1", "status": "failed", "partitions": [{"partition": "m=2", "status": "failed"}]}

        # when
        lines = cli.metrics_lines(metrics)

        # then
        assert "  run the failed partitions again: duckless retry dl-m-1" in lines
        assert not any("retry" in line for line in cli.metrics_lines({**metrics, "status": "succeeded"}))

    def test_given_task_counts_when_rendering_then_progress_without_empty_states(self) -> None:
        # given
        from duckless.core.job import TaskCounts

        # when / then
        assert cli.progress(TaskCounts(40, succeeded=12, running=8)) == "12/40 succeeded, 8 running"

    def test_given_partitions_when_rendering_then_failed_first_with_their_error(self) -> None:
        # given
        metrics = {
            "partitions": [
                {"index": 0, "partition": "d=1", "status": "succeeded", "seconds": 3.0, "peak_rss_gb": 1.0},
                {
                    "index": 1,
                    "partition": "d=2",
                    "status": "failed",
                    "seconds": 1.0,
                    "peak_rss_gb": 0.5,
                    "error": "Boom",
                },
            ]
        }

        # when
        lines = cli.partition_lines(metrics)

        # then
        assert lines == ["  d=2  failed  1.0s  rss 0.5 GB  Boom", "  d=1  succeeded  3.0s  rss 1.0 GB"]
