"""tl-agent CLI entry point.

Subcommands wire to the orchestrator; everything heavy lives in `phases/`.
The CLI itself stays thin so the same code paths run under tests and the web UI.
"""

from __future__ import annotations

import asyncio
from datetime import date as date_cls
from typing import TYPE_CHECKING, Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from tl_agent import __version__

if TYPE_CHECKING:
    from tl_agent.models import Decision


def _opt(*param_decls: str, **kwargs: Any) -> Any:
    """typer.Option wrapper — typer's overloaded stub reports Any, which trips
    pyright strict's reportUnknownMemberType at every call site. Funnelling
    through one explicitly-typed helper clears the noise while keeping the
    global check live for the rest of the module."""
    return typer.Option(*param_decls, **kwargs)  # pyright: ignore[reportUnknownMemberType]


app = typer.Typer(
    name="tl-agent",
    help="Team lead agentic workflow",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()


@app.command()
def version() -> None:
    """Print the package version."""
    console.print(f"tl-agent {__version__}")


@app.command()
def run(
    run_date: Annotated[
        str,
        _opt("--date", help="ISO date for the run (defaults to today)"),
    ] = "",
    verbose: Annotated[
        bool,
        _opt("--verbose/--quiet", help="Stream phase progress + tool calls to stderr"),
    ] = True,
    reuse: Annotated[
        bool,
        _opt("--reuse/--fresh", help="Reuse locally-cached collection instead of fetching"),
    ] = False,
) -> None:
    """Run the full 8-phase tech-lead loop for the given date."""
    import logging

    from tl_agent.phases.orchestrator import run as orch_run

    if verbose:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)-5s %(name)s — %(message)s",
            datefmt="%H:%M:%S",
        )
        # Mute noisy third-party loggers; keep our own + warnings + the OTLP
        # exporter (so "Failed to export span batch" still surfaces).
        for noisy in ("httpx", "httpcore", "urllib3", "anthropic", "openai"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    target = date_cls.fromisoformat(run_date) if run_date else date_cls.today()
    console.print(f"[bold]tl-agent[/bold] running for {target.isoformat()}")
    _print_router_summary()
    result = asyncio.run(orch_run(target, reuse_cached=reuse))

    table = Table(title=f"Run {result.run_id} — {result.run_date.isoformat()}")
    table.add_column("metric")
    table.add_column("value")
    table.add_row("commits collected", str(result.commits_count))
    table.add_row("standups received", str(result.standups_count))
    table.add_row("decisions drafted", str(len(result.brief.decisions)))
    table.add_row("deep-dives", str(result.deep_dives_count))
    table.add_row("open flags", str(result.open_flag_count))
    table.add_row("closed flags", str(result.closed_flag_count))
    console.print(table)

    for d in result.brief.decisions:
        console.print(
            f"  [yellow]{d.proposed_mode.value}[/yellow] {d.hotspot_id}: {d.proposed_body[:160]}"
        )

    if result.notes:
        console.print("\n[dim]notes:[/dim]")
        for n in result.notes:
            console.print(f"  - {n}")


def _print_router_summary() -> None:
    """Show which provider + model each phase will use, plus relevant env knobs.

    Loads the same router the orchestrator will use, so the CLI banner is
    authoritative — no risk of drift between what we print and what runs.
    """
    from tl_agent.llm.router import build_default
    from tl_agent.settings import get_settings

    settings = get_settings()
    router = build_default()
    cfg_path = router.config_path
    cfg_label = (
        cfg_path.relative_to(settings.repo_root)
        if cfg_path is not None and cfg_path.is_absolute()
        else cfg_path
    )

    console.print(f"[dim]router config:[/dim] {cfg_label}")
    providers_in_use = {r.provider for r in router.routes.values()}
    if "ollama" in providers_in_use:
        console.print(
            f"[dim]ollama:[/dim] base_url={settings.ollama_base_url} "
            f"timeout={settings.ollama_timeout_seconds:.0f}s"
        )
    if "anthropic" in providers_in_use:
        key_state = "set" if settings.anthropic_api_key else "[red]EMPTY[/red]"
        console.print(f"[dim]anthropic:[/dim] api_key={key_state}")

    table = Table(title="Router")
    table.add_column("route")
    table.add_column("provider")
    table.add_column("model")
    table.add_column("max_tokens", justify="right")
    table.add_column("temp", justify="right")
    table.add_column("cache_sys", justify="right")
    for name in sorted(router.routes):
        r = router.routes[name]
        table.add_row(
            name,
            r.provider,
            r.model,
            str(r.max_tokens),
            f"{r.temperature:.1f}",
            "y" if r.cache_system else "n",
        )
    console.print(table)


@app.command(name="init-db")
def init_db(
    db_path: Annotated[
        str,
        _opt("--path", help="override DB path (defaults to settings.sqlite_path)"),
    ] = "",
) -> None:
    """Apply schema.sql to the SQLite DB, creating it if missing (idempotent)."""
    from pathlib import Path

    from tl_agent.settings import get_settings
    from tl_agent.storage.db import connect, initialize

    target = Path(db_path) if db_path else get_settings().sqlite_path
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(target)
    try:
        initialize(conn)
    finally:
        conn.close()
    console.print(f"[green]initialised SQLite at {target}[/green]")


@app.command()
def status(
    run_date: Annotated[
        str,
        _opt("--date", help="ISO date to inspect (defaults to most recent run)"),
    ] = "",
) -> None:
    """Show what phase 1 collected in the last run: commits, standups, tickets."""
    import json

    from tl_agent.settings import get_settings
    from tl_agent.storage import connect

    conn = connect(get_settings().sqlite_path)
    if run_date:
        rows = conn.execute(
            "SELECT * FROM runs WHERE run_date = ? ORDER BY started_at DESC LIMIT 5",
            (run_date,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 5").fetchall()

    if not rows:
        console.print("[yellow]no runs found[/yellow]")
        return

    table = Table(title="Run status")
    table.add_column("date")
    table.add_column("status")
    table.add_column("commits")
    table.add_column("commit dates")
    table.add_column("standups")
    table.add_column("tickets")
    table.add_column("run id")

    for r in rows:
        notes: dict[str, Any] = json.loads(r["notes"]) if r["notes"] else {}
        sig: dict[str, Any] = notes.get("signals", {})
        dates = ", ".join(sig.get("commit_dates", []) or []) or "—"
        table.add_row(
            r["run_date"],
            r["status"],
            str(sig.get("commits", "?")),
            dates,
            str(sig.get("standups_today", "?")),
            str(sig.get("sprint_tickets", "?")),
            r["id"],
        )

    console.print(table)


@app.command()
def pending(
    run_date: Annotated[
        str,
        _opt("--date", help="ISO run date to list (defaults to all run dates)"),
    ] = "",
) -> None:
    """List drafts still waiting for the team lead's approval, oldest first."""
    from tl_agent.settings import get_settings
    from tl_agent.storage import connect
    from tl_agent.storage.repos import decisions as decisions_repo

    try:
        target = date_cls.fromisoformat(run_date).isoformat() if run_date else None
    except ValueError as exc:
        raise typer.BadParameter(
            f"{run_date!r} is not a valid ISO date (YYYY-MM-DD)", param_hint="--date"
        ) from exc

    rows: list[Decision] = []
    db_path = get_settings().sqlite_path
    # connect() would create a missing file, and `status` can leave one without tables.
    if db_path.exists():
        conn = connect(db_path)
        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'decisions'"
            ).fetchone():
                rows = decisions_repo.list_pending(conn, run_date=target)
        finally:
            conn.close()

    if not rows:
        console.print("no pending decisions")
        return

    for d in rows:
        text = " ".join(d.proposed_body.splitlines())
        if len(text) > 80:
            text = text[:79] + "…"
        review = "yes" if d.needs_review else "no"
        # Not console.print: rich would wrap the line and interpret markup in the draft.
        typer.echo(
            f"{d.run_date}  {d.proposed_mode.value}  {d.hotspot_id}  needs review: {review}  {text}"
        )


@app.command(name="import-jira")
def import_jira(
    run_date: Annotated[
        str,
        _opt("--date", help="ISO date to snapshot against (defaults to today)"),
    ] = "",
) -> None:
    """Pull the active sprint from Jira and save a ticket snapshot for the given date."""
    from datetime import date as _date

    from tl_agent.settings import get_settings
    from tl_agent.storage import connect, load_team, transaction
    from tl_agent.storage.repos import snapshots as snapshots_repo
    from tl_agent.tools.jira import ListSprintIn, ListSprintTool

    target = _date.fromisoformat(run_date) if run_date else _date.today()

    board_id = load_team().board_id
    if not board_id:
        raise typer.BadParameter(
            "no board configured — add `- **board_id:** <id>` under Sprint scope "
            "in team.md (config/ default, or your local override dir). The active "
            "sprint on that board is what gets imported."
        )

    async def _run() -> int:
        tool = ListSprintTool()
        from tl_agent.tools.base import ToolError

        args = ListSprintIn(board_id=board_id).model_dump()
        outcome = await tool.invoke(args, run_date_iso=target.isoformat())
        if isinstance(outcome, ToolError):
            raise RuntimeError(outcome.message)
        result = outcome.value
        conn = connect(get_settings().sqlite_path)
        with transaction(conn):
            for ticket in result.tickets:
                snapshots_repo.upsert(conn, target, ticket)
        return len(result.tickets)

    n = asyncio.run(_run())
    console.print(f"[green]imported {n} tickets for {target.isoformat()}[/green]")


# Instance-specific config: per-deployment, must survive a `git pull`. The
# contract files (router*.yaml, prompts.yaml, escalation.md) are intentionally
# excluded — those should keep tracking the committed version.
_LOCAL_CONFIG_FILES = (
    "team.md",
    "ownership.md",
    "tl_preferences.md",
    "gitlab_projects.yaml",
    "chat_channels.yaml",
)


@app.command(name="init-local-config")
def init_local_config(
    force: Annotated[
        bool,
        _opt("--force", help="overwrite files that already exist in the local dir"),
    ] = False,
) -> None:
    """Seed the local override dir with copies of the committed instance config.

    Files placed in `local_config_dir` shadow the committed defaults, so you can
    edit your roster / allowlists there and `git pull` won't clobber them. Run
    once per machine, then edit the copies. Override the location with
    `TLA_LOCAL_CONFIG_DIR` (defaults to `$XDG_CONFIG_HOME/tl-agent`).
    """
    import shutil

    from tl_agent.settings import get_settings

    settings = get_settings()
    dest_dir = settings.local_config_dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    console.print(f"local config dir: [cyan]{dest_dir}[/cyan]")
    for name in _LOCAL_CONFIG_FILES:
        src = settings.config_dir / name
        dest = dest_dir / name
        if dest.exists() and not force:
            console.print(f"  [yellow]skip[/yellow] {name} (exists — use --force)")
            continue
        shutil.copyfile(src, dest)
        console.print(f"  [green]copied[/green] {name}")


@app.command()
def reset(
    confirm: Annotated[
        bool,
        _opt("--confirm", help="required — refuses to run without it"),
    ] = False,
    db_path: Annotated[
        str,
        _opt("--path", help="override DB path (defaults to settings.sqlite_path)"),
    ] = "",
) -> None:
    """Delete the SQLite state file and re-apply schema.sql."""
    from pathlib import Path

    from tl_agent.settings import get_settings
    from tl_agent.storage.db import connect, initialize

    if not confirm:
        console.print("[red]refusing to reset without --confirm[/red]")
        raise typer.Exit(code=2)

    target = Path(db_path) if db_path else get_settings().sqlite_path
    if target.exists():
        target.unlink()
        console.print(f"deleted {target}")
    else:
        console.print(f"[dim]no db at {target} — creating fresh[/dim]")

    target.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(target)
    try:
        initialize(conn)
    finally:
        conn.close()
    console.print(f"[green]re-applied schema at {target}[/green]")


if __name__ == "__main__":
    app()
