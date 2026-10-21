"""Command line entry point: `orch`, `orch run`, `orch runs`, `orch show`, `orch stats`."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import shutil
import sys
from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table

from .config import BACKENDS, PERMISSIONS, Config, default_db_path
from .store import Store

console = Console()


def _add_run_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("-n", "--agents", type=int, default=10, help="parallel agents, 1-10 (default 10)")
    p.add_argument("-b", "--backend", choices=[*BACKENDS, "mixed"], default="claude",
                   help="CLI used by workers; 'mixed' alternates claude and codex (default claude)")
    p.add_argument("--planner", choices=BACKENDS, default="claude",
                   help="CLI used for planning and review (default claude)")
    p.add_argument("-C", "--cwd", type=Path, default=Path.cwd(), help="working directory for agents")
    p.add_argument("--max-tasks", type=int, default=20)
    p.add_argument("--max-attempts", type=int, default=3, help="tries per task before giving up")
    p.add_argument("--timeout", type=float, default=900, help="seconds per attempt (default 900)")
    p.add_argument("--stall-timeout", type=float, default=300,
                   help="seconds without output before an agent counts as stalled (default 300)")
    p.add_argument("--model", help="model passed to the CLI")
    p.add_argument("--no-review", action="store_true", help="skip the final review pass")
    p.add_argument("--permissions", choices=PERMISSIONS, default="edit",
                   help="edit: agents only edit files (default). commands: agents may also run "
                        "shell commands to test their work; read the README's Permissions section first")
    p.add_argument("--allow-tool", action="append", default=[], metavar="RULE",
                   help="Claude tool rule allowed without approval, e.g. 'Bash(npm test:*)'; "
                        "repeatable; with --permissions commands it replaces the default of all Bash")
    p.add_argument("--no-tui", action="store_true", help="print plain log lines instead of the dashboard")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orch", description=__doc__)
    parser.add_argument("--db", type=Path, default=None, help=f"SQLite file (default {default_db_path()})")
    sub = parser.add_subparsers(dest="cmd")

    run = sub.add_parser("run", help="plan and run a prompt ('-' reads it from stdin)")
    run.add_argument("prompt", nargs="?", help="the goal; omit to type it in the dashboard")
    _add_run_options(run)

    runs = sub.add_parser("runs", help="list recent runs")
    runs.add_argument("--limit", type=int, default=20)

    show = sub.add_parser("show", help="show tasks, attempts and the final output of a run")
    show.add_argument("run_id", type=int)

    stats = sub.add_parser("stats", help="token, time and success metrics per backend and agent")
    stats.add_argument("--run", type=int, help="limit to one run")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("run", "runs", "show", "stats", "-h", "--help", "--db"):
        argv = ["run", *argv]  # `orch "prompt"` and bare `orch` mean `orch run`
    args = build_parser().parse_args(argv)
    store = Store(args.db or default_db_path())
    try:
        if args.cmd == "run":
            return cmd_run(args, store)
        if args.cmd == "runs":
            return cmd_runs(args, store)
        if args.cmd == "show":
            return cmd_show(args, store)
        if args.cmd == "stats":
            return cmd_stats(args, store)
        build_parser().print_help()
        return 0
    finally:
        store.close()


def cmd_run(args: argparse.Namespace, store: Store) -> int:
    prompt = args.prompt
    if prompt == "-":
        prompt = sys.stdin.read().strip()
    try:
        cfg = Config(
            agents=args.agents,
            backends=list(BACKENDS) if args.backend == "mixed" else [args.backend],
            planner_backend=args.planner,
            cwd=args.cwd.resolve(),
            max_tasks=args.max_tasks,
            max_attempts=args.max_attempts,
            task_timeout=args.timeout,
            stall_timeout=args.stall_timeout,
            review=not args.no_review,
            model=args.model,
            permissions=args.permissions,
            allowed_tools=args.allow_tool,
            db_path=Path(store.conn.execute("PRAGMA database_list").fetchone()[2] or ":memory:"),
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    missing = [b for b in {*cfg.backends, cfg.planner_backend}
               if not shutil.which(cfg.claude_bin if b == "claude" else cfg.codex_bin)]
    if missing:
        console.print(f"[red]CLI not found on PATH: {', '.join(missing)}[/red]")
        return 2

    if cfg.permissions == "commands":
        console.print("[yellow]Agents may run shell commands as your user in "
                      f"{cfg.cwd}. See README > Permissions.[/yellow]")

    if args.no_tui:
        if not prompt:
            console.print("[red]--no-tui needs a prompt[/red]")
            return 2
        from .supervisor import Supervisor

        sup = Supervisor(cfg, store, log=lambda line: console.print(line, markup=False, highlight=False))
        try:
            run_id = asyncio.run(sup.run(prompt))
        except KeyboardInterrupt:
            console.print("[yellow]cancelled[/yellow]")
            return 130
        if sup.final_output:
            console.rule(f"Run #{run_id}: {sup.phase}")
            console.print(Markdown(sup.final_output))
        return 0 if sup.phase == "done" else 1

    from .tui import run_tui

    run_id = run_tui(cfg, store, prompt)
    if run_id is not None:
        _print_run_summary(store, run_id)
    return 0


def _ts(t: float | None) -> str:
    return dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"


def _secs(ms: float | None) -> str:
    return f"{ms / 1000:.1f}s" if ms is not None else "-"


def _cost(c: float | None) -> str:
    return f"${c:.4f}" if c else "-"


def _print_run_summary(store: Store, run_id: int) -> None:
    run = store.run(run_id)
    if run:
        wall = (run["finished_at"] or run["created_at"]) - run["created_at"]
        console.print(f"Run #{run_id} {run['status']} in {wall:.0f}s. "
                      f"See `orch show {run_id}` and `orch stats --run {run_id}`.")


def cmd_runs(args: argparse.Namespace, store: Store) -> int:
    table = Table(title="Runs")
    for col in ("#", "Started", "Status", "Wall", "Attempts", "In tok", "Out tok", "Cost", "Prompt"):
        table.add_column(col)
    for r in store.runs(args.limit):
        wall = (r["finished_at"] - r["created_at"]) if r["finished_at"] else None
        table.add_row(str(r["id"]), _ts(r["created_at"]), r["status"],
                      f"{wall:.0f}s" if wall is not None else "-", str(r["n_attempts"]),
                      f"{r['in_tok']:,}", f"{r['out_tok']:,}", _cost(r["cost"]),
                      r["prompt"][:60].replace("\n", " "))
    console.print(table)
    return 0


def cmd_show(args: argparse.Namespace, store: Store) -> int:
    run = store.run(args.run_id)
    if not run:
        console.print(f"[red]no run #{args.run_id}[/red]")
        return 1
    console.rule(f"Run #{run['id']} · {run['status']} · {_ts(run['created_at'])}")
    console.print(run["prompt"])

    tasks = Table(title="Tasks")
    for col in ("Key", "Title", "Status", "Tries", "Depends on", "Wall"):
        tasks.add_column(col)
    for t in store.tasks(run["id"]):
        wall = (t["finished_at"] - t["started_at"]) if t["finished_at"] and t["started_at"] else None
        tasks.add_row(t["key"], t["title"], t["status"], str(t["attempts"]), t["depends_on"],
                      f"{wall:.1f}s" if wall is not None else "-")
    console.print(tasks)

    attempts = Table(title="Agent attempts")
    for col in ("#", "Role", "Task", "Agent", "Backend", "Status", "Wall", "In tok", "Out tok",
                "Cache rd", "Cost", "Denied", "Error"):
        attempts.add_column(col)
    for a in store.attempts(run["id"]):
        attempts.add_row(str(a["id"]), a["role"], a["task_key"] or "-", a["agent"], a["backend"],
                         a["status"], _secs(a["wall_ms"]), f"{a['input_tokens'] or 0:,}",
                         f"{a['output_tokens'] or 0:,}", f"{a['cache_read_tokens'] or 0:,}",
                         _cost(a["cost_usd"]), str(a["permission_denials"] or 0),
                         (a["error"] or "")[:60])
    console.print(attempts)
    if run["final_output"]:
        console.rule("Final output")
        console.print(Markdown(run["final_output"]))
    return 0


def cmd_stats(args: argparse.Namespace, store: Store) -> int:
    table = Table(title="By backend and role" + (f" (run #{args.run})" if args.run else ""))
    for col in ("Backend", "Role", "Attempts", "Success", "Avg wall", "In tok", "Out tok", "Cost"):
        table.add_column(col)
    for r in store.backend_stats(args.run):
        rate = f"{100 * (r['ok'] or 0) / r['n']:.0f}%" if r["n"] else "-"
        table.add_row(r["backend"], r["role"], str(r["n"]), rate, _secs(r["avg_ms"]),
                      f"{r['in_tok'] or 0:,}", f"{r['out_tok'] or 0:,}", _cost(r["cost"]))
    console.print(table)
    if args.run:
        per_agent = Table(title="By agent")
        for col in ("Agent", "Attempts", "OK", "Busy", "In tok", "Out tok", "Cost"):
            per_agent.add_column(col)
        for r in store.agent_stats(args.run):
            per_agent.add_row(r["agent"], str(r["n"]), str(r["ok"] or 0), _secs(r["busy_ms"]),
                              f"{r['in_tok'] or 0:,}", f"{r['out_tok'] or 0:,}", _cost(r["cost"]))
        console.print(per_agent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
