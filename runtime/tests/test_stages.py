import json
import os
import sys
import zipfile
from pathlib import Path

import duckdb
import pytest
from duckless_runtime import connect, share_session
from duckless_runtime.__main__ import (
    main,
    parse_stage,
    parse_stages_args,
    partition_metrics_uri,
    prepare_code,
    run_stages,
    stage_label,
    task_index,
    task_partitions,
)


@pytest.fixture
def session():
    """A plain connection shared like the runner does; sys.path and imported modules restored after."""
    con = duckdb.connect()
    share_session(con)
    path, modules = list(sys.path), set(sys.modules)
    yield con
    share_session(None)
    sys.path[:] = path
    for name in set(sys.modules) - modules:
        del sys.modules[name]


def write(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return str(path)


def zip_dir(directory: Path, archive: Path) -> str:
    with zipfile.ZipFile(archive, "w") as z:
        for f in directory.rglob("*"):
            z.write(f, f.relative_to(directory).as_posix())
    return str(archive)


class TestParseStages:
    def test_given_stage_args_when_parsing_then_kind_and_where_with_the_uri_colons_kept(self) -> None:
        # when
        options, stages = parse_stages_args(
            ["--code", "gs://b/code.zip", "--partitions", "gs://b/p.json", "sql:gs://b/a.sql", "mod:pkg.jobs.score"]
        )

        # then
        assert options == {"--code": "gs://b/code.zip", "--partitions": "gs://b/p.json"}
        assert stages == (("sql", "gs://b/a.sql"), ("mod", "pkg.jobs.score"))

    @pytest.mark.parametrize("arg", ["gs://b/a.sql", "sh:run.sh", "mod:"])
    def test_given_a_bad_stage_when_parsing_then_refused(self, arg: str) -> None:
        # when / then
        with pytest.raises(ValueError, match="bad stage"):
            parse_stage(arg)

    def test_given_only_code_when_parsing_then_refused(self) -> None:
        # when / then
        with pytest.raises(ValueError, match="no stage"):
            parse_stages_args(["--code", "gs://b/code.zip"])


class TestRunStages:
    def test_given_sql_python_and_a_module_when_running_then_they_share_one_session(
        self, session: duckdb.DuckDBPyConnection, tmp_path: Path
    ) -> None:
        # given: a project with a package, shipped as --code
        project = tmp_path / "src"
        write(project / "ducks_shop" / "__init__.py", "")
        write(
            project / "ducks_shop" / "rules.py",
            "def doubled(con):\n    con.sql('CREATE TABLE doubled AS SELECT x * 2 AS x FROM prepared')\n",
        )
        write(
            project / "ducks_shop" / "jobs" / "score.py",
            "import duckless_runtime\nfrom ducks_shop.rules import doubled\n\n"
            "if __name__ == '__main__':\n    con = duckless_runtime.connect()\n    doubled(con)\n    con.close()\n",
        )
        write(project / "ducks_shop" / "jobs" / "__init__.py", "")
        code = zip_dir(project, tmp_path / "code.zip")
        prepare = write(tmp_path / "prepare.sql", "CREATE TABLE prepared AS SELECT range AS x FROM range(3);")
        publish = write(tmp_path / "publish.sql", "SELECT sum(x) FROM doubled;")

        # when
        stages = (("sql", prepare), ("mod", "ducks_shop.jobs.score"), ("sql", publish))
        outcome = run_stages(session, stages, *prepare_code(session, code))

        # then
        assert outcome["status"] == "succeeded"
        assert [s["status"] for s in outcome["stages"]] == ["succeeded"] * 3
        assert outcome["steps"][-1]["stage"] == 3 and outcome["steps"][-1]["preview"] == (("6",),)
        assert outcome["code_sha256"] and outcome["source_sha256"]

    def test_given_a_failing_stage_when_running_then_the_next_ones_do_not_run(
        self, session: duckdb.DuckDBPyConnection, tmp_path: Path
    ) -> None:
        # given
        ok = write(tmp_path / "ok.sql", "SELECT 1;")
        broken = write(tmp_path / "broken.py", "raise ValueError('bad rows')\n")
        never = write(tmp_path / "never.sql", "CREATE TABLE never AS SELECT 1;")

        # when
        outcome = run_stages(session, (("sql", ok), ("py", broken), ("sql", never)))

        # then
        assert outcome["status"] == "failed"
        assert outcome["error"] == "stage 2 (broken.py): ValueError: bad rows"
        assert [s["index"] for s in outcome["stages"]] == [1, 2]
        assert not session.sql("SELECT * FROM duckdb_tables() WHERE table_name = 'never'").fetchall()

    @pytest.mark.parametrize(("code", "status"), [("0", "succeeded"), ("None", "succeeded"), ("3", "failed")])
    def test_given_a_stage_calling_sys_exit_when_running_then_its_code_decides(
        self, session: duckdb.DuckDBPyConnection, tmp_path: Path, code: str, status: str
    ) -> None:
        # given
        job = write(tmp_path / "job.py", f"import sys\nsys.exit({code})\n")

        # when
        outcome = run_stages(session, (("py", job),))

        # then
        assert outcome["status"] == status

    def test_given_a_missing_module_when_running_then_a_failed_stage_naming_it(
        self, session: duckdb.DuckDBPyConnection
    ) -> None:
        # when
        outcome = run_stages(session, (("mod", "no_such_project.job"),))

        # then
        assert outcome["status"] == "failed" and "No module named 'no_such_project'" in outcome["error"]


class TestSharedSession:
    def test_given_a_shared_session_when_connecting_then_a_cursor_that_closes_alone(
        self, session: duckdb.DuckDBPyConnection
    ) -> None:
        # given
        session.sql("CREATE TABLE t AS SELECT 1 AS x")

        # when
        cursor = connect()
        rows = cursor.sql("SELECT x FROM t").fetchall()
        cursor.close()

        # then
        assert rows == [(1,)]
        assert session.sql("SELECT count(*) FROM t").fetchall() == [(1,)]


@pytest.fixture
def clean_env():
    """main() exports the partition's variables and shares its session: both restored after."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)
    share_session(None)


class TestPartitions:
    @pytest.mark.parametrize(
        ("env", "index"),
        [({"BATCH_TASK_INDEX": "3"}, 3), ({"CLOUD_RUN_TASK_INDEX": "7"}, 7), ({}, 0)],
    )
    def test_given_the_platform_env_when_reading_the_task_index_then_batch_or_cloud_run(self, env, index) -> None:
        # when / then
        assert task_index(env) == index

    def test_given_the_job_metrics_uri_when_a_partition_ends_then_a_file_of_its_own(self) -> None:
        # when / then
        assert partition_metrics_uri("gs://w/runs/dl-x/metrics.json", 12) == "gs://w/runs/dl-x/partitions/0012.json"

    def test_given_the_document_when_reading_a_task_then_its_partitions_with_their_index(self) -> None:
        # given
        document = {"partitions": [{"name": "a"}, {"name": "b"}, {"name": "c"}], "tasks": [[0, 2], [1]]}

        # when / then
        assert task_partitions(document, 0) == ((0, {"name": "a"}), (2, {"name": "c"}))

    @pytest.mark.parametrize(
        ("where", "label"),
        [
            ("gs://w/runs/dl-x/stages/02-daily.sql", "daily.sql"),
            ("gs://w/runs/dl-x/stages/01-01-prepare.sql", "01-prepare.sql"),
            ("/tmp/jobs/daily.sql", "daily.sql"),
            ("shop.jobs.score", "shop.jobs.score"),
        ],
    )
    def test_given_a_stage_source_when_naming_it_then_the_file_the_user_gave(self, where: str, label: str) -> None:
        # when / then
        assert stage_label(where) == label

    def partitions(self, tmp_path: Path, values: list[str], tasks: list[list[int]]) -> Path:
        path = tmp_path / "partitions.json"
        entries = [
            {"name": f"v={v}", "uri": f"gs://raw/v={v}", "env": {"PARTITION_NAME": f"v={v}", "PARTITION_V": v}}
            for v in values
        ]
        path.write_text(json.dumps({"partitions": entries, "tasks": tasks}))
        (tmp_path / "partitions").mkdir()
        return path

    @pytest.fixture
    def in_process(self, monkeypatch: pytest.MonkeyPatch):
        """Each partition's process, run in this one: the child sees the env the task gives it."""
        spawned = []

        def spawn(args, env):
            spawned.append(args)
            saved = dict(os.environ)
            os.environ.update(env)
            try:
                return main(["runner", *args])
            finally:
                os.environ.clear()
                os.environ.update(saved)
                share_session(None)

        monkeypatch.setattr("duckless_runtime.__main__.spawn", spawn)
        monkeypatch.setattr("duckless_runtime.__main__.connect", duckdb.connect)  # no gcs extension needed
        return spawned

    def metrics(self, tmp_path: Path, index: int) -> dict:
        return json.loads((tmp_path / "partitions" / f"{index:04d}.json").read_text().splitlines()[0])

    def test_given_a_task_of_several_partitions_when_one_fails_then_the_others_run_and_the_task_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env, in_process
    ) -> None:
        # given: task 1 runs partitions 1, 2 and 3; partition 2 is not a number
        partitions = self.partitions(tmp_path, ["1", "2", "x", "4"], [[0], [1, 2, 3]])
        job = write(tmp_path / "job.sql", "CREATE TABLE t AS SELECT CAST('${PARTITION_V}' AS INTEGER) AS v;")
        monkeypatch.setenv("BATCH_TASK_INDEX", "1")
        monkeypatch.setenv("DUCKLESS_METRICS_URI", str(tmp_path / "metrics.json"))

        # when
        code = main(["runner", "stages", "--partitions", str(partitions), f"sql:{job}"])

        # then: one process each, CREATE TABLE t in each works: each ran in a session of its own
        assert [args[3:5] for args in in_process] == [["--partition", "1"], ["--partition", "2"], ["--partition", "3"]]
        assert code == 1 and not (tmp_path / "metrics.json").exists()
        assert [self.metrics(tmp_path, i)["status"] for i in (1, 2, 3)] == ["succeeded", "failed", "succeeded"]
        second = self.metrics(tmp_path, 1)
        assert (second["task_index"], second["partition"], second["partition_count"]) == (1, "v=2", 4)
        assert "Conversion Error" in self.metrics(tmp_path, 2)["error"]
        assert not (tmp_path / "partitions" / "0000.json").exists()

    def test_given_a_retried_task_when_running_then_the_partitions_done_before_are_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env, in_process
    ) -> None:
        # given: partition 0 succeeded in the attempt a Spot preemption stopped
        partitions = self.partitions(tmp_path, ["1", "2"], [[0, 1]])
        (tmp_path / "partitions" / "0000.json").write_text(json.dumps({"status": "succeeded", "marker": "before"}))
        job = write(tmp_path / "job.sql", "SELECT ${PARTITION_V} AS v;")
        monkeypatch.setenv("BATCH_TASK_RETRY_ATTEMPT", "1")
        monkeypatch.setenv("DUCKLESS_METRICS_URI", str(tmp_path / "metrics.json"))

        # when
        code = main(["runner", "stages", "--partitions", str(partitions), f"sql:{job}"])

        # then
        assert code == 0
        assert self.metrics(tmp_path, 0)["marker"] == "before"
        assert self.metrics(tmp_path, 1)["steps"][0]["preview"] == [["2"]]

    @pytest.mark.parametrize(
        ("written", "exit_code", "task_code", "status"),
        [(False, 139, 1, "failed"), (True, 139, 0, "succeeded"), (False, 1, 1, "failed")],
    )
    def test_given_a_partition_process_that_crashes_when_running_then_judged_by_its_metrics(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        clean_env,
        written: bool,
        exit_code: int,
        task_code: int,
        status: str,
    ) -> None:
        # given: the process exits (139: SIGSEGV; 1: an error before the job ran), before or after its metrics
        partitions = self.partitions(tmp_path, ["1"], [[0]])
        job = write(tmp_path / "job.sql", "SELECT 1;")

        def crash(args, env):
            if written:
                (tmp_path / "partitions" / "0000.json").write_text(json.dumps({"status": "succeeded"}))
            return exit_code

        monkeypatch.setattr("duckless_runtime.__main__.spawn", crash)
        monkeypatch.setattr("duckless_runtime.__main__.connect", duckdb.connect)
        monkeypatch.setenv("DUCKLESS_METRICS_URI", str(tmp_path / "metrics.json"))

        # when
        code = main(["runner", "stages", "--partitions", str(partitions), f"sql:{job}"])

        # then
        assert code == task_code and self.metrics(tmp_path, 0)["status"] == status
        if not written:
            assert f"exited with code {exit_code}" in self.metrics(tmp_path, 0)["error"]
