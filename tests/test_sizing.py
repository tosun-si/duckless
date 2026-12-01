from pathlib import Path

import pytest
from typer.testing import CliRunner

import duckless
from duckless import cli, service
from duckless.core.errors import InvalidJobError
from duckless.core.job import JobRequest, job_id_head, new_job_id, runs_of
from duckless.core.routing import Placement
from duckless.core.sizing import DEFAULT_MACHINE, Sizing, choose_machine, needed_gb
from tests.conftest import NOW, FakeArtifactStore


def succeeded(rss: float, spill: float = 0.0) -> dict:
    return {"status": "succeeded", "peak_rss_gb": rss, "peak_spill_gb": spill, "settings": {"memory_limit_gb": 51}}


def out_of_memory(limit: int) -> dict:
    return {
        "status": "failed",
        "error": "OutOfMemoryException: Out of Memory Error: failed to allocate block of 262144 bytes",
        "settings": {"memory_limit_gb": limit},
    }


class TestNeededGb:
    @pytest.mark.parametrize(
        ("metrics", "expected"),
        [
            (succeeded(10.0, 4.5), 14.5),  # what fit in memory + what had to spill
            (out_of_memory(51), 102.0),  # at least twice what it had
            ({"status": "failed", "error": "BinderException: column x"}, None),  # tells nothing on memory
            ({"status": "failed", "error": "MemoryError", "settings": {}}, None),  # limit unknown
            ({"status": "succeeded"}, None),
        ],
    )
    def test_given_run_metrics_when_reading_then_memory_the_run_needed(self, metrics: dict, expected) -> None:
        # when / then
        assert needed_gb(metrics) == expected


class TestChooseMachine:
    def test_given_no_usable_history_when_sizing_then_default_machine(self) -> None:
        # when
        sizing = choose_machine([{"status": "failed", "error": "ParserException"}])

        # then
        assert sizing.machine == DEFAULT_MACHINE
        assert "no previous run" in sizing.reason

    def test_given_a_small_job_when_sizing_then_smallest_size_on_cloud_run_memory(self) -> None:
        # when: 3 GB +25 % fits the 4.8 GB DuckDB gets on Cloud Run with 8 GiB (2 vCPU)
        sizing = choose_machine([succeeded(3.0)])

        # then
        assert sizing.machine == "n2-standard-2"

    def test_given_a_job_over_the_smallest_size_when_sizing_then_first_highmem(self) -> None:
        # when: 6 GB +25 % = 7.5 GB, over 4.8 GB, within the 9.6 GB of n2-highmem-2 on Cloud Run
        sizing = choose_machine([succeeded(6.0)])

        # then
        assert sizing.machine == "n2-highmem-2"

    def test_given_spills_when_sizing_then_memory_covers_peak_plus_spill(self) -> None:
        # when: 52 GB +25 % = 65 GB; n2-highmem-8 gives DuckDB 51.2 GB, n2-highmem-16 102.4 GB
        sizing = choose_machine([succeeded(40.0, 12.0)])

        # then
        assert sizing.machine == "n2-highmem-16"
        assert "52.0 GB" in sizing.reason

    def test_given_several_runs_when_sizing_then_the_largest_need_wins(self) -> None:
        # when
        sizing = choose_machine([succeeded(3.0), out_of_memory(51), succeeded(5.0)])

        # then: 102 GB +25 % = 127.5 GB -> n2-highmem-32 (204.8 GB for DuckDB)
        assert sizing.machine == "n2-highmem-32"

    def test_given_a_need_beyond_the_ladder_when_sizing_then_largest_machine_and_says_it_spills(self) -> None:
        # when
        sizing = choose_machine([succeeded(900.0, 400.0)])

        # then
        assert sizing.machine == "n2-highmem-128"
        assert "spills to local SSD" in sizing.reason

    def test_given_spot_when_sizing_small_job_then_batch_memory_share_applies(self) -> None:
        # when: Spot forces Batch, where DuckDB gets 80 % of the 16 GiB
        sizing = choose_machine([succeeded(10.0)], spot=True)

        # then: 12.5 GB is over the 6.4 GB of n2-standard-2, within the 12.8 GB of n2-highmem-2
        assert sizing.machine == "n2-highmem-2"

    def test_given_cloud_run_placement_and_a_need_too_big_for_it_when_sizing_then_raises(self) -> None:
        # when / then
        with pytest.raises(InvalidJobError, match="use --on batch"):
            choose_machine([succeeded(30.0)], placement=Placement.CLOUD_RUN)


class TestRunsOf:
    def test_given_ids_of_several_jobs_when_filtering_then_only_this_job_newest_first(self) -> None:
        # given
        head = job_id_head("daily")
        ids = [
            "dl-daily-20261101-060000-ab12",
            "dl-daily-revenue-20261130-060000-cd34",  # another job sharing the prefix
            "dl-daily-20261130-060000-ef56",
            "dl-daily-notes",  # not a run id
        ]

        # when / then
        assert runs_of(head, ids) == ("dl-daily-20261130-060000-ef56", "dl-daily-20261101-060000-ab12")

    def test_given_a_long_name_when_building_ids_then_every_run_shares_the_head(self) -> None:
        # given
        name = "a-very-long-job-name-that-does-not-fit-in-a-batch-job-id-at-all"

        # when
        job_id = new_job_id(name, NOW, "abcd1234")

        # then
        assert job_id.startswith(job_id_head(name))
        assert runs_of(job_id_head(name), [job_id]) == (job_id,)


class TestSizeJob:
    def test_given_recent_runs_when_sizing_then_reads_newest_runs_with_metrics_only(
        self, artifact_store: FakeArtifactStore, sql_file: Path
    ) -> None:
        # given: the job is named after its file, daily_revenue
        artifact_store.metrics = {
            f"dl-daily-revenue-202611{day:02d}-060000-ab{day:02d}": succeeded(float(day)) for day in range(1, 11)
        }

        # when
        sizing = service.size_job(JobRequest(machine="auto", source=sql_file), artifact_store=artifact_store)

        # then: the five newest runs (days 10 to 6) decide: 10 GB +25 % = 12.5 GB, more than the
        # 9.6 GB DuckDB gets on Cloud Run with n2-highmem-2, within the 19.2 GB of n2-highmem-4
        assert sizing.machine == "n2-highmem-4"
        assert "5 previous run(s) needed up to 10.0 GB" in sizing.reason
        assert len(artifact_store.reads) == 5


class FakeServices:
    def __init__(self) -> None:
        self.requests: list[JobRequest] = []

    def size_job(self, request: JobRequest) -> Sizing:
        return Sizing("n2-highmem-4", "auto: n2-highmem-4, 1 previous run(s) needed up to 20.0 GB")

    def run_job(self, request: JobRequest):
        self.requests.append(request)
        raise SystemExit(0)  # enough: the request is what is checked


class TestEntrypoints:
    def test_given_machine_auto_when_running_from_the_cli_then_prints_why_and_submits_the_sized_machine(
        self, monkeypatch: pytest.MonkeyPatch, sql_file: Path
    ) -> None:
        # given
        services = FakeServices()
        monkeypatch.setattr(cli, "gcp_services", lambda settings: services)
        env = {"DUCKLESS_PROJECT": "p", "DUCKLESS_BUCKET": "b", "DUCKLESS_SA": "sa", "DUCKLESS_IMAGE": "img"}

        # when
        result = CliRunner().invoke(cli.app, ["run", str(sql_file), "-m", "auto"], env=env)

        # then
        assert "auto: n2-highmem-4" in result.output
        assert services.requests[0].machine == "n2-highmem-4"

    @pytest.mark.parametrize("command", [["run", "SOURCE"], ["exec", "--image", "img", "--", "dbt", "build"]])
    def test_given_a_name_when_submitting_from_the_cli_then_the_request_carries_it(
        self, monkeypatch: pytest.MonkeyPatch, sql_file: Path, command: list[str]
    ) -> None:
        # given
        services = FakeServices()
        monkeypatch.setattr(cli, "gcp_services", lambda settings: services)
        env = {"DUCKLESS_PROJECT": "p", "DUCKLESS_BUCKET": "b", "DUCKLESS_SA": "sa", "DUCKLESS_IMAGE": "img"}
        args = [str(sql_file) if a == "SOURCE" else a for a in command]
        args = (
            [*args[: args.index("--")], "--name", "nightly", *args[args.index("--") :]]
            if "--" in args
            else [*args, "--name", "nightly"]
        )

        # when
        CliRunner().invoke(cli.app, args, env=env)

        # then
        assert services.requests[0].name == "nightly"

    def test_given_machine_auto_when_running_from_python_then_the_sized_machine_is_submitted(self) -> None:
        # given
        services = FakeServices()
        client = duckless.Client(services)

        # when
        with pytest.raises(SystemExit):
            client.run("job.sql", machine="auto")

        # then
        assert services.requests[0].machine == "n2-highmem-4"


class FakeBlobListing:
    """Like the GCS HTTPIterator: `prefixes` is only filled while the pages are read."""

    def __init__(self, pages: list[list[str]]) -> None:
        self._pages = pages
        self.prefixes: set[str] = set()

    @property
    def pages(self):
        for page in self._pages:
            self.prefixes |= set(page)
            yield page


class FakeStorageClient:
    def __init__(self, pages: list[list[str]]) -> None:
        self.pages = pages
        self.calls: list[dict] = []

    def list_blobs(self, bucket, prefix: str, delimiter: str) -> FakeBlobListing:
        self.calls.append({"prefix": prefix, "delimiter": delimiter})
        return FakeBlobListing(self.pages)


class FakeBucket:
    def __init__(self, client: FakeStorageClient) -> None:
        self.client, self.name = client, "work"


class TestGcsRunIds:
    def test_given_runs_over_several_pages_when_listing_then_every_run_id_once(self) -> None:
        # given
        from duckless.adapters.gcs import GcsArtifactStore

        client = FakeStorageClient([["runs/dl-daily-20261101-060000-ab12/"], ["runs/dl-daily-20261130-060000-ef56/"]])
        store = GcsArtifactStore.__new__(GcsArtifactStore)
        store._bucket = FakeBucket(client)

        # when
        ids = store.run_ids("dl-daily")

        # then: one "directory" per run, listed without reading every object
        assert sorted(ids) == ["dl-daily-20261101-060000-ab12", "dl-daily-20261130-060000-ef56"]
        assert client.calls == [{"prefix": "runs/dl-daily", "delimiter": "/"}]
