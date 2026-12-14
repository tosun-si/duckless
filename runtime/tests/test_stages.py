import json
import os
import sys
import zipfile
from pathlib import Path

import duckdb
import pytest
from duckless_runtime import connect, share_session
from duckless_runtime.__main__ import main, parse_stage, parse_stages_args, run_stages, task_index, task_metrics_uri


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
        outcome = run_stages(session, (("sql", prepare), ("mod", "ducks_shop.jobs.score"), ("sql", publish)), code)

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
        outcome = run_stages(session, (("sql", ok), ("py", broken), ("sql", never)), None)

        # then
        assert outcome["status"] == "failed"
        assert outcome["error"] == f"stage 2 ({broken}): ValueError: bad rows"
        assert [s["index"] for s in outcome["stages"]] == [1, 2]
        assert not session.sql("SELECT * FROM duckdb_tables() WHERE table_name = 'never'").fetchall()

    @pytest.mark.parametrize(("code", "status"), [("0", "succeeded"), ("None", "succeeded"), ("3", "failed")])
    def test_given_a_stage_calling_sys_exit_when_running_then_its_code_decides(
        self, session: duckdb.DuckDBPyConnection, tmp_path: Path, code: str, status: str
    ) -> None:
        # given
        job = write(tmp_path / "job.py", f"import sys\nsys.exit({code})\n")

        # when
        outcome = run_stages(session, (("py", job),), None)

        # then
        assert outcome["status"] == status

    def test_given_a_missing_module_when_running_then_a_failed_stage_naming_it(
        self, session: duckdb.DuckDBPyConnection
    ) -> None:
        # when
        outcome = run_stages(session, (("mod", "no_such_project.job"),), None)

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

    def test_given_the_job_metrics_uri_when_a_task_writes_then_one_file_per_partition(self) -> None:
        # when / then
        assert task_metrics_uri("gs://w/runs/dl-x/metrics.json", 12) == "gs://w/runs/dl-x/tasks/0012.json"

    def test_given_a_task_index_when_running_then_its_partition_variables_and_its_own_metrics(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env
    ) -> None:
        # given: two partitions, this task is the second
        partitions = tmp_path / "partitions.json"
        partitions.write_text(
            json.dumps(
                [
                    {"name": n, "uri": f"gs://raw/{n}", "env": {"PARTITION_NAME": n, "PARTITION_DATE": n[5:]}}
                    for n in ("date=2026-12-01", "date=2026-12-02")
                ]
            )
        )
        job = write(tmp_path / "job.sql", "SELECT '${PARTITION_DATE}' AS day;")
        (tmp_path / "tasks").mkdir()
        monkeypatch.setattr("duckless_runtime.__main__.connect", duckdb.connect)  # no gcs extension needed
        monkeypatch.setenv("BATCH_TASK_INDEX", "1")
        monkeypatch.setenv("DUCKLESS_METRICS_URI", str(tmp_path / "metrics.json"))

        # when
        code = main(["runner", "stages", "--partitions", str(partitions), f"sql:{job}"])

        # then
        metrics = json.loads((tmp_path / "tasks" / "0001.json").read_text().splitlines()[0])
        assert code == 0 and not (tmp_path / "metrics.json").exists()
        assert metrics["task_index"] == 1 and metrics["partition"] == "date=2026-12-02"
        assert metrics["steps"][0]["preview"] == [["2026-12-02"]]
