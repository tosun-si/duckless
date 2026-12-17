"""Runner entrypoint.

    python -m duckless_runtime sql <gs://…/job.sql | path>
    python -m duckless_runtime py  <gs://…/job.py  | path> [args…]
    python -m duckless_runtime stages [--code <uri>] [--partitions <uri> [--partition <index>]] <stage>…

A stage is sql:<uri>, py:<uri> or mod:<package.module>; stages run in order, in one DuckDB
session, and the first failure stops the job. --code is a zip put on the Python path.
--partitions is the JSON document of a fan-out job: the task BATCH_TASK_INDEX (or
CLOUD_RUN_TASK_INDEX) runs its partitions one after the other, each in a process of its own
(--partition <index>) with its PARTITION_* variables, writes partitions/<index>.json for each,
and fails if any failed.

Env: DUCKLESS_JOB_ID, DUCKLESS_METRICS_URI (gs://…/metrics.json).
"""

import hashlib
import importlib
import io
import json
import os
import re
import resource
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from importlib import metadata
from pathlib import Path
from string import Template

import duckdb

from duckless_runtime import connect, log, runtime_settings, share_session
from duckless_runtime.bigquery_write import written_to_bigquery

PREVIEW_ROWS = 20
GCS_SCHEMES = ("gs://", "gcs://", "gcss://")
ROW_STATEMENTS = frozenset({duckdb.StatementType.SELECT, duckdb.StatementType.PRAGMA})
STAGE_KINDS = ("sql", "py", "mod")
STAGE_OPTIONS = ("--code", "--partitions", "--partition")
TASK_INDEX_VARS = ("BATCH_TASK_INDEX", "CLOUD_RUN_TASK_INDEX")
PARTITION_ENTRY_VAR = "DUCKLESS_PARTITION_ENTRY"
RETRY_ATTEMPT_VARS = ("BATCH_TASK_RETRY_ATTEMPT", "CLOUD_RUN_TASK_ATTEMPT")
_STAGE_UPLOAD = re.compile(r"/stages/\d+-")


# ---------- pure ----------


def render(source: str, env: Mapping[str, str]) -> str:
    """${VAR} placeholders come from the job env; $1-style params are left alone."""
    return Template(source).safe_substitute(env)


def to_gb(n_bytes: float) -> float:
    return round(n_bytes / 1024**3, 2)


def peak_rss_bytes(ru_maxrss: int, platform: str) -> int:
    """ru_maxrss is bytes on macOS, KiB on Linux."""
    return ru_maxrss if platform == "darwin" else ru_maxrss * 1024


def parse_stage(arg: str) -> tuple[str, str]:
    """`kind:where` -> (kind, where); the URI after the first colon keeps its own."""
    kind, colon, where = arg.partition(":")
    if not colon or kind not in STAGE_KINDS or not where:
        raise ValueError(f"bad stage '{arg}': expected sql:<uri>, py:<uri> or mod:<package.module>")
    return kind, where


def parse_stages_args(args: Sequence[str]) -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    """[--code <uri>] [--partitions <uri>] <stage>… -> ({"--code": uri, …}, stages)."""
    options: dict[str, str] = {}
    rest = list(args)
    while rest and rest[0] in STAGE_OPTIONS:
        if len(rest) < 2:
            raise ValueError(f"{rest[0]} needs a value")
        options[rest[0]], rest = rest[1], rest[2:]
    if not rest:
        raise ValueError("no stage to run")
    return options, tuple(parse_stage(a) for a in rest)


def task_index(env: Mapping[str, str]) -> int:
    return int(next((env[v] for v in TASK_INDEX_VARS if env.get(v)), "0"))


def retry_attempt(env: Mapping[str, str]) -> int:
    return int(next((env[v] for v in RETRY_ATTEMPT_VARS if env.get(v)), "0"))


def task_partitions(document: Mapping, index: int) -> tuple[tuple[int, Mapping], ...]:
    """(partition index, entry) of each partition task `index` runs."""
    entries = document["partitions"]
    return tuple((i, entries[i]) for i in document["tasks"][index])


def partition_metrics_uri(metrics_uri: str | None, index: int) -> str | None:
    """runs/<id>/metrics.json -> runs/<id>/partitions/<index>.json: one file per partition."""
    return f"{metrics_uri.rsplit('/', 1)[0]}/partitions/{index:04d}.json" if metrics_uri else None


def stage_label(where: str) -> str:
    """gs://…/runs/<id>/stages/02-daily.sql -> daily.sql; a module keeps its name."""
    if not where.startswith(GCS_SCHEMES):
        return where.rsplit("/", 1)[-1]
    return _STAGE_UPLOAD.sub("/", where).rsplit("/", 1)[-1]


def stages_sha256(stages: Sequence[Mapping], code_sha256: str | None) -> str:
    """One fingerprint for the job: each stage's code (a module by name), and the --code archive."""
    parts = [f"{s['kind']}:{s.get('source_sha256') or s['source']}" for s in stages]
    return source_sha256("\n".join([*parts, f"code:{code_sha256 or ''}"]))


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.is_dir() else 0


# ---------- effects ----------


def spill_samples(path: Path, stop: threading.Event, every_s: float) -> Iterator[int]:
    while not stop.wait(every_s):
        try:
            yield dir_size(path)
        except OSError:  # a spill file vanished mid-walk
            continue


def watch_peak_spill(path: Path, stop: threading.Event, every_s: float = 1.0) -> Future[int]:
    """Peak size of DuckDB's spill directory, resolved once `stop` is set."""
    return ThreadPoolExecutor(max_workers=1).submit(lambda: max(spill_samples(path, stop, every_s), default=0))


def written_status(con: duckdb.DuckDBPyConnection, uri: str | None) -> str | None:
    """The status in the metrics a partition wrote; None when it wrote none."""
    if not uri:
        return None
    try:
        return json.loads(read_source(con, uri).splitlines()[0]).get("status")
    except (duckdb.Error, OSError, ValueError, AttributeError, IndexError):
        return None


def already_succeeded(con: duckdb.DuckDBPyConnection, uri: str | None) -> bool:
    """A retried task (Spot preemption) skips the partitions it finished before."""
    return written_status(con, uri) == "succeeded"


def read_source(con: duckdb.DuckDBPyConnection, uri: str) -> str:
    if uri.startswith(GCS_SCHEMES):
        # fetchall: since DuckDB 2.0 a result left unread blocks the connection (fetchone leaves it open).
        return con.execute("SELECT content FROM read_text(?)", [uri]).fetchall()[0][0]
    return Path(uri).read_text()


def read_bytes(con: duckdb.DuckDBPyConnection, uri: str) -> bytes:
    if uri.startswith(GCS_SCHEMES):
        return con.execute("SELECT content FROM read_blob(?)", [uri]).fetchall()[0][0]
    return Path(uri).read_bytes()


def install_code(con: duckdb.DuckDBPyConnection, uri: str) -> str:
    """Extracts the --code archive and puts it first on the Python path (and PYTHONPATH, for
    subprocesses); returns its sha256."""
    archive = read_bytes(con, uri)
    target = Path(tempfile.mkdtemp(prefix="duckless_code_"))
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        z.extractall(target)
    sys.path.insert(0, str(target))
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (str(target), os.environ.get("PYTHONPATH")) if p)
    importlib.invalidate_caches()
    log("code_installed", source=uri, path=str(target), bytes=len(archive))
    return hashlib.sha256(archive).hexdigest()


def run_statement(con: duckdb.DuckDBPyConnection, index: int, statement, stage: int | None = None) -> dict:
    query = statement.query.strip()
    started = time.perf_counter()
    con.execute(query)
    preview = (
        tuple(tuple(map(str, row)) for row in con.fetchmany(PREVIEW_ROWS)) if statement.type in ROW_STATEMENTS else ()
    )
    con.abort()  # drop the rows past the preview: since DuckDB 2.0 an unread result blocks the next statement
    step = {
        **({"stage": stage} if stage is not None else {}),
        "index": index,
        "type": statement.type.name,
        "sql": query[:200],
        "preview": preview,
        "seconds": round(time.perf_counter() - started, 3),
    }
    log("statement_done", **step)
    return step


def run_sql(con: duckdb.DuckDBPyConnection, source: str, stage: int | None = None) -> dict:
    statements = con.extract_statements(render(source, os.environ))
    return {"steps": tuple(run_statement(con, i, s, stage) for i, s in enumerate(statements))}


def exiting(run) -> None:
    """sys.exit() in the job's code: 0 or None is a success, anything else a failure with metrics."""
    try:
        run()
    except SystemExit as e:
        if e.code not in (None, 0):
            raise RuntimeError(f"exited with {e.code}") from e


def run_python(source: str, args: list[str]) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(source)
    sys.argv = [f.name, *args]
    exiting(lambda: runpy.run_path(f.name, run_name="__main__"))
    return {}


def run_module(name: str) -> dict:
    """Like `python -m name`: __name__ == "__main__", a package runs its __main__ module."""
    sys.argv = [name]
    exiting(lambda: runpy.run_module(name, run_name="__main__", alter_sys=True))
    return {}


def run_stage(con: duckdb.DuckDBPyConnection, index: int, kind: str, where: str) -> dict:
    """One stage; its statements (SQL) in "steps", tagged with the stage index."""
    started = time.perf_counter()
    facts: dict = {"index": index, "kind": kind, "source": where}
    log("stage_started", **facts)
    try:
        if kind == "mod":
            outcome = run_module(where)
        else:
            source = read_source(con, where)
            facts["source_sha256"] = source_sha256(source)
            outcome = run_sql(con, source, index) if kind == "sql" else run_python(source, [])
        record = {**facts, "status": "succeeded", **outcome}
    except Exception as e:
        record = {**facts, "status": "failed", "error": f"{type(e).__name__}: {e}"}
    record["seconds"] = round(time.perf_counter() - started, 3)
    log("stage_done", **{k: v for k, v in record.items() if k != "steps"})
    return record


def prepare_code(con: duckdb.DuckDBPyConnection, code_uri: str | None) -> tuple[str | None, str | None]:
    """(sha256, error) of the --code archive, installed once per task."""
    if not code_uri:
        return None, None
    try:
        return install_code(con, code_uri), None
    except Exception as e:
        return None, f"code {code_uri}: {type(e).__name__}: {e}"


def run_stages(
    con: duckdb.DuckDBPyConnection,
    stages: Sequence[tuple[str, str]],
    code_sha256: str | None = None,
    code_error: str | None = None,
) -> dict:
    """Stages in order until the first failure; stages that did not run are not listed."""
    if code_error:
        log("job_failed", severity="ERROR", error=code_error)
        return {"status": "failed", "error": code_error, "stages": (), "steps": ()}
    done: list[dict] = []
    for index, (kind, where) in enumerate(stages, 1):
        done.append(run_stage(con, index, kind, where))
        if done[-1]["status"] != "succeeded":
            break
    failed = next((s for s in done if s["status"] != "succeeded"), None)
    outcome = {
        "status": "failed" if failed else "succeeded",
        "source_sha256": stages_sha256(done, code_sha256),
        **({"code_sha256": code_sha256} if code_sha256 else {}),
        "stages": tuple({k: v for k, v in s.items() if k != "steps"} for s in done),
        "steps": tuple(step for s in done for step in s.get("steps", ())),
    }
    if failed:
        outcome["error"] = f"stage {failed['index']} ({stage_label(failed['source'])}): {failed['error']}"
        log("job_failed", severity="ERROR", error=outcome["error"])
    return outcome


def source_sha256(source: str) -> str:
    """Fingerprint of the code that ran, to tell two runs of a job apart afterwards."""
    return hashlib.sha256(source.encode()).hexdigest()


def versions(con: duckdb.DuckDBPyConnection) -> dict:
    """The CLI that submitted the job, the runner and DuckDB with the extensions it loaded."""
    try:
        loaded = dict(
            con.sql(
                "SELECT extension_name, extension_version FROM duckdb_extensions() WHERE loaded ORDER BY 1"
            ).fetchall()
        )
    except duckdb.Error:
        loaded = {}
    return {
        "cli": os.environ.get("DUCKLESS_CLI_VERSION"),
        "runtime": metadata.version("duckless-runtime"),
        "duckdb": duckdb.__version__,
        "extensions": loaded,
    }


def run_job(con: duckdb.DuckDBPyConnection, mode: str, uri: str, args: list[str]) -> dict:
    facts: dict = {}
    try:
        source = read_source(con, uri)
        facts = {"source_sha256": source_sha256(source)}
        outcome = run_sql(con, source) if mode == "sql" else run_python(source, args)
        return {"status": "succeeded", **facts, **outcome}
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        log("job_failed", severity="ERROR", error=error)
        return {"status": "failed", **facts, "error": error}


def write_metrics(con: duckdb.DuckDBPyConnection, uri: str | None, metrics: dict) -> None:
    if not uri:
        return
    local = Path(tempfile.gettempdir()) / "duckless_metrics.json"
    local.write_text(json.dumps(metrics, default=str))
    con.execute(f"COPY (SELECT * FROM read_json('{local}')) TO '{uri}' (FORMAT json)")


def measured(
    con: duckdb.DuckDBPyConnection, settings, run, facts: Mapping, source: str, mode: str = "stages"
) -> tuple[dict, str]:
    """Runs `run()` and returns (metrics, status): time, peaks of memory and spill, versions."""
    started = time.time()
    stop = threading.Event()
    peak_spill = watch_peak_spill(Path(settings.temp_directory), stop)
    outcome = run()
    stop.set()
    metrics = {
        "job_id": os.environ.get("DUCKLESS_JOB_ID"),
        "mode": mode,
        **facts,
        "source": source,
        "settings": asdict(settings),
        "started_at": started,
        **outcome,
        "seconds": round(time.time() - started, 3),
        "peak_rss_gb": to_gb(peak_rss_bytes(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, sys.platform)),
        "peak_spill_gb": to_gb(peak_spill.result()),
        "image": os.environ.get("DUCKLESS_IMAGE_REF"),
        "versions": versions(con),
        "bigquery_writes": written_to_bigquery(),
    }
    log("job_done", **{k: v for k, v in metrics.items() if k not in ("steps", "stages")})
    return metrics, outcome["status"]


def stage_args(stages: Sequence[tuple[str, str]]) -> list[str]:
    return [f"{kind}:{where}" for kind, where in stages]


def spawn(args: list[str], env: Mapping[str, str]) -> int:
    """`python -m duckless_runtime <args>` in a new process; its logs go where the task's go."""
    return subprocess.run([sys.executable, "-m", "duckless_runtime", *args], env=dict(env), check=False).returncode


def run_partitions(
    con: duckdb.DuckDBPyConnection, settings, stages: Sequence[tuple[str, str]], options: Mapping[str, str]
) -> int:
    """The partitions of this task, one after the other, each in a process of its own: a fresh
    DuckDB, its own peak memory, and a crash that stays with its partition (one process opening and
    closing several DuckDB databases with the gcs extension crashed at exit, measured). A failed
    partition does not stop the next; the task fails if any partition did."""
    index = task_index(os.environ)
    document = json.loads(read_source(con, options["--partitions"]))
    code_sha256, code_error = prepare_code(con, options.get("--code"))  # PYTHONPATH, for the processes
    retried = retry_attempt(os.environ) > 0
    metrics_uri = os.environ.get("DUCKLESS_METRICS_URI")
    source = " ".join(where for _, where in stages)
    statuses: list[str] = []
    for partition_index, entry in task_partitions(document, index):
        uri = partition_metrics_uri(metrics_uri, partition_index)
        facts = {
            "task_index": index,
            "partition_index": partition_index,
            "partition": entry["name"],
            "partition_count": len(document["partitions"]),
        }
        if retried and already_succeeded(con, uri):
            log("partition_skipped", **facts, reason="succeeded in an earlier attempt")
            statuses.append("succeeded")
            continue
        if code_error:
            metrics, status = measured(con, settings, lambda: run_stages(con, stages, None, code_error), facts, source)
            write_metrics(con, uri, metrics)
            statuses.append(status)
            continue
        log("partition_started", **facts, uri=entry["uri"])
        args = ["stages", "--partitions", options["--partitions"], "--partition", str(partition_index)]
        env = {
            **os.environ,
            PARTITION_ENTRY_VAR: json.dumps({**entry, "partition_count": facts["partition_count"]}),
            "DUCKLESS_CODE_SHA256": code_sha256 or "",
        }
        code = spawn([*args, *stage_args(stages)], env)
        if code == 0:
            statuses.append("succeeded")
            continue
        written = written_status(con, uri)
        if written is None:  # stopped before its metrics: killed, crashed, or the runner failed early
            error = f"the runner process exited with code {code} before writing the partition's metrics"
            log("job_failed", severity="ERROR", **facts, error=error)
            write_metrics(con, uri, {"job_id": os.environ.get("DUCKLESS_JOB_ID"), **facts, "source": source,
                                     "status": "failed", "error": error})  # fmt: skip
        elif written == "succeeded":  # crashed on its way out, after its metrics
            log("partition_exit", severity="WARNING", **facts, exit_code=code)
        statuses.append(written or "failed")
    failed = sum(status != "succeeded" for status in statuses)
    log("task_done", task_index=index, partitions=len(statuses), failed=failed)
    return 1 if failed else 0


def run_partition(
    con: duckdb.DuckDBPyConnection, settings, stages: Sequence[tuple[str, str]], options: Mapping[str, str]
) -> int:
    """One partition, in the process run_partitions started for it."""
    partition_index = int(options["--partition"])
    given = os.environ.get(PARTITION_ENTRY_VAR)  # from the task: no GCS read before the job's own
    if given:
        entry = json.loads(given)
        count = entry["partition_count"]
    else:
        document = json.loads(read_source(con, options["--partitions"]))
        entry, count = document["partitions"][partition_index], len(document["partitions"])
    os.environ.update(entry["env"])  # ${PARTITION…} in SQL, os.environ in Python
    share_session(con)  # the job's connect() calls get cursors on this session
    facts = {
        "task_index": task_index(os.environ),
        "partition_index": partition_index,
        "partition": entry["name"],
        "partition_count": count,
    }
    code_sha256 = os.environ.get("DUCKLESS_CODE_SHA256") or None
    source = " ".join(where for _, where in stages)
    metrics, status = measured(con, settings, lambda: run_stages(con, stages, code_sha256), facts, source)
    write_metrics(con, partition_metrics_uri(os.environ.get("DUCKLESS_METRICS_URI"), partition_index), metrics)
    return 0 if status == "succeeded" else 1


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in ("sql", "py", "stages"):
        print(__doc__)
        return 2
    mode = argv[1]
    try:
        options, stages = parse_stages_args(argv[2:]) if mode == "stages" else ({}, ())
    except ValueError as e:
        print(f"{e}\n{__doc__}", file=sys.stderr)
        return 2

    settings = runtime_settings()
    con = connect()
    if "--partition" in options:
        return run_partition(con, settings, stages, options)
    if "--partitions" in options:
        return run_partitions(con, settings, stages, options)
    share_session(con)  # the job's connect() calls get cursors on this session

    def run() -> dict:
        if mode != "stages":
            return run_job(con, mode, argv[2], argv[3:])
        return run_stages(con, stages, *prepare_code(con, options.get("--code")))

    source = " ".join(where for _, where in stages) if mode == "stages" else argv[2]
    metrics, status = measured(con, settings, run, {}, source, mode)
    write_metrics(con, os.environ.get("DUCKLESS_METRICS_URI"), metrics)
    return 0 if status == "succeeded" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
