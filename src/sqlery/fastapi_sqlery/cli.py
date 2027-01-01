"""CLI entry points for standalone mode.

This module provides CLI entry points for standalone mode, wrapping the
core CLI with additional standalone-specific commands.
"""

import uvicorn

import typer
from rich.console import Console

from ..compat import is_django_mode
from ..core.cli import app
from ..core.pool import POOL_ENV
from ..core.worker import Worker
from ..native.launch import HOST_DONE, run_native_engine
from .app import app as fastapi_app

console = Console()


# ============================================================================
# Standalone-Specific Commands
# ============================================================================

@app.command("worker")
def worker_command(
    queues: str = typer.Option("default", "--queues", "-q", help="Comma-separated queue names"),
    max_jobs: int = typer.Option(0, "--max-jobs", "-m", help="Max jobs to process (0=unlimited)"),
    database_url: str | None = typer.Option(
        None, "--database-url", envvar="SQLERY_DATABASE_URL", help="Database URL"
    ),
    pool: str | None = typer.Option(
        None, "--pool", "-P", help="prefork (default, like Celery) or fork (a child per job)"
    ),
    max_tasks_per_child: int | None = typer.Option(
        None, "--max-tasks-per-child", help="Recycle the prefork child after N jobs"
    ),
    max_memory_per_child: int | None = typer.Option(
        None, "--max-memory-per-child", help="Recycle it once its max RSS exceeds N KiB"
    ),
    db_reuse_max: int | None = typer.Option(
        None, "--db-reuse-max", help="Refresh DB connections every N jobs"
    ),
):
    """Run a standalone worker process."""
    # from ..compat import is_django_mode  # moved to top-level
    # from ..core.worker import Worker  # moved to top-level

    if is_django_mode():
        console.print("[red]Error: Use 'python manage.py worker' in Django mode[/red]")
        raise typer.Exit(1)

    queue_list = [q.strip() for q in queues.split(",")]

    console.print(f"[bold blue]Starting worker for queues: {', '.join(queue_list)}[/bold blue]")

    try:
        if database_url:
            from ..compat import initialize

            initialize(database_url=database_url, enable_daemon=False)
        given = {
            "WORKER_POOL": pool,
            "WORKER_MAX_TASKS_PER_CHILD": max_tasks_per_child,
            "WORKER_MAX_MEMORY_PER_CHILD": max_memory_per_child,
            "WORKER_DB_REUSE_MAX": db_reuse_max,
        }
        environment = {POOL_ENV[k]: str(v) for k, v in given.items() if v is not None}
        if database_url:
            environment["SQLERY_DATABASE_URL"] = database_url
        # WORKER_ENGINE="native" replaces this process; it returns to go on in Python.
        engine = run_native_engine(
            queue_list, configured_logging=False, max_jobs=max_jobs, environment=environment
        )
        if engine is HOST_DONE:
            return
        worker = Worker(
            queues=queue_list,
            pool=pool,
            max_tasks_per_child=max_tasks_per_child,
            max_memory_per_child=max_memory_per_child,
            db_reuse_max=db_reuse_max,
        )
        worker.run(max_jobs=max_jobs)
    except KeyboardInterrupt:
        console.print("\n[yellow]Worker stopped by user[/yellow]")
    except Exception as e:
        console.print(f"[red]✗ Worker error: {e}[/red]")
        raise typer.Exit(1)


@app.command("web")
def web_command(
    host: str = typer.Option("0.0.0.0", "--host", "-h", help="Host to bind to"),
    port: int = typer.Option(8000, "--port", "-p", help="Port to bind to"),
    reload: bool = typer.Option(False, "--reload", help="Enable auto-reload for development"),
):
    """Run the web UI server."""
    # from ..compat import is_django_mode  # moved to top-level

    if is_django_mode():
        console.print("[red]Error: Use 'python manage.py runserver' in Django mode[/red]")
        raise typer.Exit(1)

    console.print(f"[bold blue]Starting web UI on {host}:{port}[/bold blue]")

    try:
        # import uvicorn  # moved to top-level
        # from .app import app as fastapi_app  # moved to top-level

        uvicorn.run(
            fastapi_app,
            host=host,
            port=port,
            reload=reload,
            log_level="info",
        )
    except ImportError:
        console.print("[red]✗ FastAPI/Uvicorn not installed. Install with: pip install sqlery[standalone][/red]")
        raise typer.Exit(1)
    except Exception as e:
        console.print(f"[red]✗ Web server error: {e}[/red]")
        raise typer.Exit(1)


# ============================================================================
# Standalone Entry Points
# ============================================================================

def worker_main():
    """Entry point for sqlery-worker."""
    _worker_app = typer.Typer(no_args_is_help=True)
    _worker_app.command("run")(worker_command)
    _worker_app()


def web_main():
    """Entry point for sqlery-web."""
    _web_app = typer.Typer(no_args_is_help=True)
    _web_app.command("run")(web_command)
    _web_app()


if __name__ == "__main__":
    app()
