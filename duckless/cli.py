"""`duckless` CLI: a driving adapter, translates args <-> service calls and renders the results."""

import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from duckless.core.cost import CostEstimate
from duckless.core.errors import DucklessError
from duckless.core.fanout import Partition, task_groups, workers_for
from duckless.core.infra import (
    InfraRequest,
    InfraStatus,
    default_runner_tag,
    destroy_blockers,
    destroy_summary,
    envrc_lines,
    needs_typed_name,
)
from duckless.core.job import JobReport, JobRequest, JobState, LogLine, TaskCounts
from duckless.core.preflight import PreflightReport
from duckless.core.reduce import reduce_request
from duckless.core.routing import ExecutorKind, Placement
from duckless.core.sizing import AUTO
from duckless.core.skills import SkillTarget, install_plan, installed_name, skill_dirs, stale
from duckless.settings import Settings, SettingsError
from duckless.wiring import InfraServices, Services, cli_version, gcp_infra_services, gcp_services

POLL_SECONDS = 10
SETTLE_SECONDS = 5
PREVIEW_COLUMN_WIDTH = 24

app = typer.Typer(help="Serverless DuckDB on GCP.", no_args_is_help=True, pretty_exceptions_enable=False)

Machine = Annotated[
    str,
    typer.Option(
        "--machine",
        "-m",
        help="Compute Engine machine type, e.g. n2-highmem-32, or auto: sized from the job's previous runs",
    ),
]
Spot = Annotated[bool, typer.Option("--spot", help="Spot VM (cheaper, may be preempted and retried)")]
LocalSsd = Annotated[
    int | None, typer.Option("--local-ssd", help="375 GB local SSDs for spill (default: smallest allowed)")
]
Env = Annotated[list[str] | None, typer.Option("--env", "-e", help="KEY=VALUE passed to the job, repeatable")]
MaxRun = Annotated[int, typer.Option("--max-run-seconds", help="Hard limit on the job duration")]
Wait = Annotated[bool, typer.Option("--wait/--no-wait", help="Follow the job until it ends")]
Name = Annotated[
    str | None,
    typer.Option(
        "--name",
        help="Job name: the start of its id, and what --machine auto groups runs by "
        "(default: the file name, or the command)",
    ),
]
On = Annotated[
    Placement,
    typer.Option(
        "--on",
        help="Where to run: auto (Cloud Run Jobs when the machine fits it and no Spot or local SSD is asked, "
        "else Cloud Batch), batch, cloudrun",
    ),
]
# Accepted before or after the command name (`duckless --project p init` or `duckless init --project p`).
Project = Annotated[str | None, typer.Option(help="GCP project (default: $DUCKLESS_PROJECT)")]
Region = Annotated[str | None, typer.Option(help="Region (default: $DUCKLESS_REGION or europe-west1)")]


# ---------- rendering (pure) ----------


def report_lines(report: JobReport) -> list[str]:
    status = report.status
    run = f"{status.run_seconds:.1f}s" if status.run_seconds is not None else "-"
    head = [
        f"{status.job_id}  {status.state}",
        f"  {status.executor.value} · {status.machine}{' (spot)' if status.spot else ''}  run {run}",
    ]
    tasks = [f"  tasks: {progress(status.tasks)}"] if status.tasks else []
    events = [f"  {e.at:%H:%M:%S}  {e.description}" for e in status.events]
    return head + tasks + cost_lines(report.cost) + events + metrics_lines(report.metrics)


def progress(tasks: TaskCounts) -> str:
    parts = [f"{tasks.succeeded}/{tasks.total} succeeded"]
    parts += [f"{tasks.failed} failed"] if tasks.failed else []
    parts += [f"{tasks.running} running"] if tasks.running else []
    return ", ".join(parts)


def partition_lines(metrics: Mapping[str, Any], limit: int = 50) -> list[str]:
    """One line per partition of a fan-out job, the failed ones first, with their error."""
    rows = sorted(metrics.get("partitions") or (), key=lambda p: (p.get("status") == "succeeded", p.get("index") or 0))

    def line(p: Mapping[str, Any]) -> str:
        error = f"  {p['error']}" if p.get("error") else ""
        return f"  {p.get('partition')}  {p.get('status')}  {p.get('seconds')}s  rss {p.get('peak_rss_gb')} GB{error}"

    more = [f"  … {len(rows) - limit} more"] if len(rows) > limit else []
    return [line(p) for p in rows[:limit]] + more


def plan_lines(partitions: tuple[Partition, ...], groups: tuple[tuple[int, ...], ...], workers: int) -> list[str]:
    sizes = [p.size_bytes for p in partitions if p.size_bytes is not None]
    total = f", {sum(sizes) / 1024**3:.2f} GB" if sizes else ""
    head = f"{len(partitions)} partition(s){total} in {len(groups)} task(s), {min(workers, len(groups))} at a time"
    task_of = {i: t for t, group in enumerate(groups) for i in group}

    def size(p: Partition) -> str:
        return f"  {p.size_bytes / 1024**2:>10.1f} MB" if p.size_bytes is not None else ""

    return [head, *(f"  {p.name}{size(p)}  task {task_of[i]}" for i, p in enumerate(partitions))]


def cost_lines(cost: CostEstimate | None) -> list[str]:
    if cost is None:
        return []
    return [f"  cost ≈ ${cost.usd:.4f}  ({cost.billed_seconds:.0f}s billed, list prices of {cost.prices_as_of})"]


def metrics_lines(metrics: Mapping[str, Any] | None) -> list[str]:
    if not metrics:
        return []
    summary = (
        f"  runner {metrics.get('status')}  {metrics.get('seconds')}s"
        f"  peak rss {metrics.get('peak_rss_gb')} GB  spill {metrics.get('peak_spill_gb')} GB"
    )
    error = [f"  error: {metrics['error']}"] if metrics.get("error") else []
    duckdb_version = (metrics.get("versions") or {}).get("duckdb")
    sha = metrics.get("source_sha256")
    ran = [f"  ran {metrics.get('image')}  duckdb {duckdb_version}  source sha256 {sha[:12]}"] if sha else []
    writes = [
        f"  bigquery {w['mode']} {w['table']}  {w['rows']} rows  billed {w['bytes_billed'] / 1024**2:.0f} MB"
        for w in metrics.get("bigquery_writes") or ()
    ]
    retry = (
        [f"  run the failed partitions again: duckless retry {metrics['job_id']}"]
        if metrics.get("partitions") and metrics.get("status") != "succeeded" and metrics.get("job_id")
        else []
    )
    return [summary, *error, *retry, *ran, *writes, *partition_lines(metrics), *step_lines(metrics)]


def step_lines(metrics: Mapping[str, Any]) -> list[str]:
    """Statements of a SQL job; for a job of several stages, each stage (file name, or module) then
    its statements."""

    def statement(step: Mapping[str, Any], indent: str) -> str:
        return f"{indent}{step['seconds']:>9.2f}s  {step['type']:<7} {' '.join(step['sql'].split())[:80]}"

    steps = metrics.get("steps", ())
    if not metrics.get("stages"):
        return [statement(s, "  ") for s in steps]
    return [
        line
        for stage in metrics["stages"]
        for line in (
            f"  stage {stage['index']}  {stage['kind']:<3} {stage['source'].rsplit('/', 1)[-1]}  {stage['status']}"
            f"  {stage['seconds']:.2f}s",
            *(statement(s, "    ") for s in steps if s.get("stage") == stage["index"]),
        )
    ]


def job_list_lines(reports: Iterable[JobReport]) -> list[str]:
    """One line per job, newest first, then the total cost of the ended jobs that have one."""
    reports = tuple(reports)
    if not reports:
        return ["no DuckLess job in this region"]
    rows = [
        (
            r.status.job_id,
            r.status.state.value,
            r.status.executor.value,
            f"{r.status.machine}{' spot' if r.status.spot else ''}",
            f"{r.status.created_at:%Y-%m-%d %H:%M}",
            f"{r.status.run_seconds:.0f}s" if r.status.run_seconds is not None else "-",
            f"${r.cost.usd:.4f}" if r.cost else "-",
        )
        for r in reports
    ]
    header = ("JOB", "STATE", "ON", "MACHINE", "CREATED (UTC)", "RUN", "COST")
    widths = [max(len(row[i]) for row in (header, *rows)) for i in range(len(header))]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in (header, *rows)
    ]
    costs = [r.cost for r in reports if r.cost]
    total = (
        [f"total ≈ ${sum(c.usd for c in costs):.4f} for {len(costs)} job(s), list prices of {costs[0].prices_as_of}"]
        if costs
        else []
    )
    return [*lines, *total]


def last_preview(metrics: Mapping[str, Any] | None) -> list[list[str]]:
    """Rows of the last statement that returned some (the runner keeps up to 20)."""
    steps = (metrics or {}).get("steps", ())
    return next((list(s["preview"]) for s in reversed(steps) if s.get("preview")), [])


def table_lines(rows: Iterable[Iterable[str]]) -> list[str]:
    return [" | ".join(str(c)[:PREVIEW_COLUMN_WIDTH].ljust(PREVIEW_COLUMN_WIDTH) for c in row).rstrip() for row in rows]


def log_line(line: LogLine) -> str:
    extras = " ".join(f"{k}={v}" for k, v in line.fields.items() if k in {"seconds", "type", "error", "status"})
    return f"{line.at:%H:%M:%S} {line.severity:<7} {line.message} {extras}".rstrip()


def preflight_lines(report: PreflightReport) -> list[str]:
    checks = [f"  {'ok  ' if c.ok else 'FAIL'}  {c.name:<28} {c.detail}" for c in report.checks]
    return [f"preflight {report.region}: {'ok' if report.ok else 'blocked'}", *checks]


def infra_lines(status: InfraStatus) -> list[str]:
    if not status.ok:
        return [f"{status.deployment}: {status.state}", *(f"  {line}" for line in (status.error or "").splitlines())]
    envrc = envrc_lines(status)
    return [f"{status.deployment}: {status.state}", *(["", "# add to .envrc:", *envrc] if envrc else [])]


def parse_env(pairs: list[str] | None) -> dict[str, str]:
    bad = [p for p in pairs or () if "=" not in p]
    if bad:
        raise typer.BadParameter(f"expected KEY=VALUE, got {bad}", param_hint="--env")
    return dict(p.split("=", 1) for p in pairs or ())


# ---------- effects ----------


@dataclass
class CliContext:
    """Options from the command line; job settings are only read by the commands that need them."""

    project: str | None
    region: str | None
    _services: Services | None = field(default=None, repr=False)

    def services(self) -> Services:
        if self._services is None:
            try:
                settings = Settings.from_env(os.environ, project=self.project, region=self.region)
            except SettingsError as e:
                typer.echo(f"{e}\nrun `duckless init` first, it prints these lines.", err=True)
                raise typer.Exit(2) from e
            self._services = gcp_services(settings)
        return self._services

    def infra_request(self, **fields) -> InfraRequest:
        project = self.project or os.environ.get("DUCKLESS_PROJECT")
        region = self.region or os.environ.get("DUCKLESS_REGION", "europe-west1")
        if not project:
            raise typer.BadParameter("give --project or set DUCKLESS_PROJECT", param_hint="--project")
        return InfraRequest(project=project, region=region, **fields)


def _scoped(ctx: typer.Context, project: str | None, region: str | None) -> CliContext:
    """Command-level --project / --region win over the global ones."""
    base: CliContext = ctx.obj
    return replace(base, project=project or base.project, region=region or base.region, _services=None)


def _infra() -> InfraServices:
    return gcp_infra_services()


def _echo(lines: list[str]) -> None:
    typer.echo("\n".join(lines))


def _settled(services: Services, report: JobReport, attempts: int = 6) -> JobReport:
    """Batch fills run_duration and the last events a few seconds after the final state."""
    for _ in range(attempts):
        if report.status.run_seconds is not None:
            return report
        time.sleep(SETTLE_SECONDS)
        report = services.get_job(report.status.job_id)
    return report


def _follow(services: Services, job_id: str) -> int:
    last = None
    while True:
        report = services.get_job(job_id)
        tasks = report.status.tasks
        seen = (report.status.state, tasks)
        if seen != last:
            detail = f"  {progress(tasks)}" if tasks and report.status.state is JobState.RUNNING else ""
            typer.echo(f"{datetime.now():%H:%M:%S}  {report.status.state}{detail}")
            last = seen
        if report.status.state.is_terminal:
            final = _settled(services, report)
            _echo(report_lines(final))
            return 0 if final.status.state is JobState.SUCCEEDED else 1
        time.sleep(POLL_SECONDS)


def _submit(cli: CliContext, request: JobRequest, wait: bool) -> None:
    services = cli.services()
    try:
        if request.machine == AUTO:
            sizing = services.size_job(request)
            typer.echo(sizing.reason)
            request = replace(request, machine=sizing.machine)
        reduce = reduce_request(request)
        if reduce and reduce.machine == AUTO:
            sizing = services.size_job(reduce)
            typer.echo(f"reduce: {sizing.reason}")
            request = replace(request, reduce_machine=sizing.machine)
        status = services.run_job(request)
    except DucklessError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    where = "Cloud Run Jobs" if status.executor is ExecutorKind.CLOUD_RUN else "Cloud Batch"
    typer.echo(f"submitted {status.job_id} on {where}  ({status.machine}{' spot' if status.spot else ''})")
    if not wait:
        if request.reduce:
            typer.echo(f"once it has succeeded, run the reduce: duckless reduce {status.job_id}")
        return
    code = _follow(services, status.job_id)
    raise typer.Exit(_reduce_after(services, status.job_id, code) if request.reduce else code)


def _reduce_after(services: Services, job_id: str, code: int, wait: bool = True) -> int:
    """Launches the reduce of a fan-out job that succeeded (exit code 0), and follows it."""
    if code != 0:
        typer.echo(f"reduce not run: it runs after the failed partitions succeed (duckless retry {job_id})")
        return code
    try:
        status = services.reduce_job(job_id)
    except DucklessError as e:
        typer.echo(f"error: {e}", err=True)
        return 2
    where = "Cloud Run Jobs" if status.executor is ExecutorKind.CLOUD_RUN else "Cloud Batch"
    typer.echo(f"submitted {status.job_id} (reduce of {job_id}) on {where}  ({status.machine})")
    return _follow(services, status.job_id) if wait else 0


@app.callback()
def main_options(
    ctx: typer.Context,
    project: Project = None,
    region: Region = None,
) -> None:
    ctx.obj = CliContext(project=project, region=region)
    if ctx.invoked_subcommand != "skills":
        _warn_stale_skills()


def stale_skills_lines(stale_dirs: tuple[Path, ...], version: str) -> list[str]:
    if not stale_dirs:
        return []
    homes = sorted({str(d.parent) for d in stale_dirs})
    return [
        f"note: DuckLess skills in {', '.join(homes)} are not from this CLI ({version}); "
        "refresh them with `duckless skills install` (add --user for the home ones)"
    ]


def _warn_stale_skills() -> None:
    from duckless.skills import installed_markers

    version = cli_version()
    markers = {**installed_markers(Path.cwd()), **installed_markers(Path.home())}
    for line in stale_skills_lines(stale(markers, version), version):
        typer.echo(line, err=True)


skills_app = typer.Typer(help="Agent Skills for coding agents (Claude Code, and agents reading .agents/skills).")
app.add_typer(skills_app, name="skills")


@skills_app.command("install")
def skills_install(
    user: Annotated[
        bool, typer.Option("--user", help="Install in your home directory instead of this project")
    ] = False,
    target: Annotated[
        SkillTarget,
        typer.Option(help="claude: .claude/skills; agents: .agents/skills (other agents); all: both"),
    ] = SkillTarget.ALL,
) -> None:
    """Copy the skills of this CLI version into the project (default) or your home directory."""
    from duckless.skills import bundled_skills, write

    skills = bundled_skills()
    base = Path.home() if user else Path.cwd()
    dirs = skill_dirs(target, base)
    write(install_plan(skills, dirs, cli_version()), tuple(skills))
    for directory in dirs:
        typer.echo(f"{directory}: {', '.join(installed_name(s) for s in sorted(skills))}")
    if not user:
        typer.echo("commit them so everyone working on this project gets the same skills")


@app.command()
def init(
    ctx: typer.Context,
    data_bucket: Annotated[
        list[str] | None, typer.Option("--data-bucket", help="Bucket jobs may read/write, repeatable")
    ] = None,
    runner_tag: Annotated[
        str | None, typer.Option(help="Runner image tag (default: the CLI version, edge for dev builds)")
    ] = None,
    name: Annotated[str, typer.Option(help="Prefix of the created resources")] = "duckless",
    ducklake: Annotated[
        bool | None,
        typer.Option(
            "--ducklake/--no-ducklake",
            help="Create a DuckLake catalog (Cloud SQL Postgres, private IP); default: keep the deployment's choice",
        ),
    ] = None,
    network: Annotated[
        str | None, typer.Option(help="VPC network of the jobs and the catalog (default: the deployment's, or default)")
    ] = None,
    bigquery_dataset: Annotated[
        list[str] | None,
        typer.Option(
            "--bigquery-dataset",
            help="BigQuery dataset of this project jobs may read, repeatable; default: the deployment's",
        ),
    ] = None,
    bigquery_jobs: Annotated[
        bool | None,
        typer.Option(
            "--bigquery-jobs/--no-bigquery-jobs",
            help="Let jobs run BigQuery queries (ATTACH, bigquery_query); default: the deployment's",
        ),
    ] = None,
    bigquery_write_dataset: Annotated[
        list[str] | None,
        typer.Option(
            "--bigquery-write-dataset",
            help="BigQuery dataset of this project jobs may write (to_bigquery), repeatable; default: the deployment's",
        ),
    ] = None,
    project: Project = None,
    region: Region = None,
) -> None:
    """Deploy (or upgrade) DuckLess in a project with Infrastructure Manager."""
    request = _scoped(ctx, project, region).infra_request(
        data_buckets=tuple(data_bucket or ()),
        runner_image_tag=runner_tag or default_runner_tag(cli_version()),
        name=name,
        ducklake=ducklake,
        network=network,
        bigquery_datasets=tuple(bigquery_dataset) if bigquery_dataset else None,
        bigquery_jobs=bigquery_jobs,
        bigquery_write_datasets=tuple(bigquery_write_dataset) if bigquery_write_dataset else None,
    )
    typer.echo(f"duckless init: {request.project} ({request.region})")
    status = _infra().init(request, lambda step: typer.echo(f"  - {step}"))
    _echo(infra_lines(status))
    raise typer.Exit(0 if status.ok else 1)


@app.command()
def destroy(
    ctx: typer.Context,
    name: Annotated[str, typer.Option(help="Prefix given to init")] = "duckless",
    force: Annotated[
        bool, typer.Option("--force", help="Also delete a non-empty work bucket and a DuckLake catalog")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask for confirmation (not enough with a catalog)")] = False,
    confirm_name: Annotated[
        str | None,
        typer.Option("--confirm-name", help="The installation name, to delete a DuckLake catalog without a prompt"),
    ] = None,
    project: Project = None,
    region: Region = None,
) -> None:
    """Delete everything `duckless init` created in the project (never your data buckets or datasets)."""
    request = _scoped(ctx, project, region).infra_request(name=name, force_destroy=force)
    plan = _infra().plan_destroy(request)
    blockers = destroy_blockers(plan, force)
    if blockers:
        for reason in blockers:
            typer.echo(f"refused: {reason}", err=True)
        if plan.deployment_exists:
            typer.echo("nothing was deleted; add --force to delete them too", err=True)
        raise typer.Exit(1)
    _echo(destroy_summary(plan))
    if needs_typed_name(plan):
        typed = confirm_name or typer.prompt(f"Type the installation name ({name}) to delete it and its lake")
        if typed != name:
            typer.echo("names differ: nothing was deleted", err=True)
            raise typer.Exit(1)
    elif not yes:
        typer.confirm(f"Delete the DuckLess installation '{name}' in {request.project}?", abort=True)
    if force and plan.deployment_exists:  # never re-create a deployment that is already gone
        typer.echo("  - re-applying with force_destroy so the work bucket can be deleted")
        _infra().init(request, lambda step: typer.echo(f"    {step}"))
    status = _infra().destroy(request, lambda step: typer.echo(f"  - {step}"))
    _echo(infra_lines(status))
    raise typer.Exit(0 if status.ok else 1)


@app.command()
def run(
    ctx: typer.Context,
    sources: Annotated[
        list[str],
        typer.Argument(
            help="job.sql, job.py or a Python module (package.module); several run one after the other "
            "in the same DuckDB session",
            show_default=False,
        ),
    ],
    code: Annotated[
        Path | None,
        typer.Option(
            "--code",
            exists=True,
            file_okay=False,
            help="Local directory put on the job's Python path, like PYTHONPATH: where your modules are",
        ),
    ] = None,
    image: Annotated[
        str | None, typer.Option(help="Runner image to use, e.g. one built FROM it with your project installed")
    ] = None,
    partitions: Annotated[
        str | None,
        typer.Option(
            "--partitions",
            help="Run once per partition: gs://bucket/path/date=* (each matching directory, in parallel); "
            "the sources see it as ${PARTITION}, ${PARTITION_NAME}, ${PARTITION_<KEY>}",
        ),
    ] = None,
    partition_values: Annotated[
        str | None, typer.Option("--partition-values", help="Run once per value instead: FR,DE,IT")
    ] = None,
    workers: Annotated[
        int | None, typer.Option("--workers", min=1, help="Machines running partitions at a time (default: 8)")
    ] = None,
    partitions_per_task: Annotated[
        int | None,
        typer.Option(
            "--partitions-per-task",
            min=1,
            help="Partitions a task runs one after the other (default: grouped into 4 tasks per worker when "
            "there are more; 1 for long partitions)",
        ),
    ] = None,
    plan_only: Annotated[
        bool, typer.Option("--plan-only", help="List the partitions and stop, without running anything")
    ] = False,
    reduce: Annotated[
        list[str] | None,
        typer.Option(
            "--reduce",
            help="Run once every partition has succeeded, reading what they wrote to ${PARTITION_OUTPUT} "
            "under ${PARTITIONS_OUTPUT}; repeat it for several stages",
        ),
    ] = None,
    reduce_machine: Annotated[
        str | None, typer.Option("--reduce-machine", help="Machine of the reduce (default: the partitions')")
    ] = None,
    machine: Machine = "n2-highmem-16",
    spot: Spot = False,
    local_ssd: LocalSsd = None,
    env: Env = None,
    max_run_seconds: MaxRun = 3 * 3600,
    wait: Wait = True,
    on: On = Placement.AUTO,
    name: Name = None,
    project: Project = None,
    region: Region = None,
) -> None:
    """Run .sql / .py files and Python modules on the runner (DuckDB + GCS via ADC).

    `duckless run prepare.sql my_project.jobs.score publish.sql --code src` runs the three in order,
    in one DuckDB session: tables created by a stage are there for the next ones (TEMP tables
    excepted); the first failure stops the job.

    `--partitions 'gs://raw/events/date=*' --workers 8` runs them once per partition, 8 machines at a
    time, each partition in a DuckDB session of its own; a failed partition does not stop the others.
    `--reduce summary.sql` then runs once, after every partition has succeeded."""
    request = JobRequest(
        machine=machine,
        sources=tuple(sources),
        code=code,
        image=image,
        partitions=partitions,
        partition_values=tuple((partition_values or "").split(",")) if partition_values else (),
        workers=workers,
        partitions_per_task=partitions_per_task,
        reduce=tuple(reduce or ()),
        reduce_machine=reduce_machine,
        spot=spot,
        local_ssd_count=local_ssd,
        env=parse_env(env),
        max_run_seconds=max_run_seconds,
        name=name,
        placement=on,
    )
    cli = _scoped(ctx, project, region)
    if plan_only:
        if not (partitions or partition_values):
            raise typer.BadParameter("--plan-only lists partitions: give --partitions or --partition-values")
        try:
            found = cli.services().list_partitions(request)
        except DucklessError as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(2) from e
        try:
            groups = task_groups(found, workers_for(workers, len(found)), partitions_per_task)
        except DucklessError as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(2) from e
        _echo(plan_lines(found, groups, workers_for(workers, len(found))))
        return
    _submit(cli, request, wait)


@app.command()
def retry(
    ctx: typer.Context,
    job_id: Annotated[str, typer.Argument(help="An ended fan-out job, e.g. dl-daily-20261217-080000-ab12")],
    workers: Annotated[
        int | None, typer.Option("--workers", min=1, help="Machines at a time (default: the first run's)")
    ] = None,
    wait: Wait = True,
    project: Project = None,
    region: Region = None,
) -> None:
    """Run again the partitions of a fan-out job that failed or left no metrics, as a new job with
    the same code, image, machine and variables; the partitions that succeeded are not run again."""
    services = _scoped(ctx, project, region).services()
    try:
        status = services.retry_job(job_id, workers)
    except DucklessError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    tasks = f", {status.tasks.total} task(s)" if status.tasks else ""
    typer.echo(
        f"submitted {status.job_id} (retry of {job_id}{tasks})  ({status.machine}{' spot' if status.spot else ''})"
    )
    reduces = services.has_reduce(job_id)
    if not wait:
        if reduces:
            typer.echo(f"once it has succeeded, run the reduce: duckless reduce {status.job_id}")
        return
    code = _follow(services, status.job_id)
    raise typer.Exit(_reduce_after(services, status.job_id, code) if reduces else code)


@app.command("reduce")
def reduce_(
    ctx: typer.Context,
    job_id: Annotated[str, typer.Argument(help="An ended fan-out job submitted with --reduce, or its retry")],
    wait: Wait = True,
    project: Project = None,
    region: Region = None,
) -> None:
    """Run the reduce of a fan-out job whose partitions all succeeded (after `duckless run
    --no-wait`, or when the client stopped before launching it)."""
    services = _scoped(ctx, project, region).services()
    code = _reduce_after(services, job_id, 0, wait)
    raise typer.Exit(code)


@app.command("exec")
def exec_(
    ctx: typer.Context,
    command: Annotated[list[str], typer.Argument(help="Command run in the image, after --")],
    image: Annotated[str, typer.Option(help="Image extending the DuckLess runner image")],
    machine: Machine = "n2-highmem-16",
    spot: Spot = False,
    local_ssd: LocalSsd = None,
    env: Env = None,
    max_run_seconds: MaxRun = 3 * 3600,
    wait: Wait = True,
    on: On = Placement.AUTO,
    name: Name = None,
    project: Project = None,
    region: Region = None,
) -> None:
    """Run your own image + command, e.g. `duckless exec --image … -- dbt build`."""
    request = JobRequest(
        machine=machine,
        image=image,
        command=tuple(command),
        spot=spot,
        local_ssd_count=local_ssd,
        env=parse_env(env),
        max_run_seconds=max_run_seconds,
        name=name,
        placement=on,
    )
    _submit(_scoped(ctx, project, region), request, wait)


@app.command()
def status(ctx: typer.Context, job_id: str, project: Project = None, region: Region = None) -> None:
    """Job state, timeline and, once over, the runner's metrics."""
    _echo(report_lines(_scoped(ctx, project, region).services().get_job(job_id)))


@app.command("list")
def list_(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, help="How many jobs, newest first")] = 20,
    project: Project = None,
    region: Region = None,
) -> None:
    """Recent jobs of the region (Cloud Batch and Cloud Run), with what the ended ones cost."""
    _echo(job_list_lines(_scoped(ctx, project, region).services().list_jobs(limit)))


@app.command()
def logs(
    ctx: typer.Context,
    job_id: str,
    follow: Annotated[bool, typer.Option("--follow", "-f")] = False,
    project: Project = None,
    region: Region = None,
) -> None:
    """Runner logs from Cloud Logging."""
    services = _scoped(ctx, project, region).services()
    since = None
    while True:
        lines = services.job_logs(job_id, since)
        for line in lines:
            typer.echo(log_line(line))
        since = lines[-1].at if lines else since
        if not follow or services.get_job(job_id).status.state.is_terminal:
            return
        time.sleep(POLL_SECONDS)


@app.command()
def result(ctx: typer.Context, job_id: str, project: Project = None, region: Region = None) -> None:
    """Rows of the job's last SELECT (first 20)."""
    report = _scoped(ctx, project, region).services().get_job(job_id)
    if not report.status.state.is_terminal:
        typer.echo(f"{job_id} is still {report.status.state}", err=True)
        raise typer.Exit(1)
    _echo(table_lines(last_preview(report.metrics)) or ["(no rows)"])


@app.command()
def cancel(ctx: typer.Context, job_id: str, project: Project = None, region: Region = None) -> None:
    """Cancel a queued or running job."""
    _scoped(ctx, project, region).services().cancel_job(job_id)
    typer.echo(f"cancellation requested for {job_id}")


@app.command()
def preflight(
    ctx: typer.Context,
    machine: Machine = "n2-highmem-16",
    spot: Spot = False,
    local_ssd: LocalSsd = None,
    workers: Annotated[int, typer.Option("--workers", min=1, help="Machines at once, for a fan-out job")] = 1,
    project: Project = None,
    region: Region = None,
) -> None:
    """Check a machine choice against GCE rules and the region's quotas."""
    report = _scoped(ctx, project, region).services().preflight(machine, spot, local_ssd, workers)
    _echo(preflight_lines(report))
    raise typer.Exit(0 if report.ok else 1)


def google_error_line(error: Exception) -> str:
    """One line for a Google API or credentials error, instead of a traceback."""
    from google.auth.exceptions import RefreshError

    if isinstance(error, RefreshError):
        return "your Google credentials expired: run `gcloud auth login --update-adc`"
    message = str(getattr(error, "message", "") or error).strip().splitlines()[0][:300]
    return f"{type(error).__name__}: {message} (DUCKLESS_DEBUG=1 for the full trace; retry if it is transient)"


def main() -> None:
    from google.api_core.exceptions import GoogleAPIError
    from google.auth.exceptions import GoogleAuthError

    try:
        app()
    except DucklessError as e:
        typer.echo(f"error: {e}", err=True)
        raise SystemExit(2) from e
    except (GoogleAPIError, GoogleAuthError) as e:
        if os.environ.get("DUCKLESS_DEBUG"):
            raise
        typer.echo(f"error: {google_error_line(e)}", err=True)
        raise SystemExit(2) from e
