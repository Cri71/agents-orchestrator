"""Textual dashboard: prompt box, live agent and task tables, log and totals."""

from __future__ import annotations

import time

from rich.markdown import Markdown
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Footer, Header, Input, RichLog, Static

from .config import Config
from .store import Store
from .supervisor import Supervisor

STATUS_STYLE = {
    "pending": "dim", "running": "bold yellow", "done": "green", "failed": "bold red",
    "skipped": "magenta", "skipped_budget": "magenta", "idle": "dim", "busy": "bold yellow",
}


def _dur(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}"


def _styled(status: str) -> Text:
    return Text(status, style=STATUS_STYLE.get(status, ""))


class OrchApp(App):
    TITLE = "orch"
    SUB_TITLE = "agent orchestrator"
    CSS = """
    #prompt { margin: 0 1; }
    #summary { height: 1; padding: 0 1; background: $boost; }
    #tables { height: 2fr; }
    #tables > Vertical { width: 1fr; }
    .label { padding: 0 1; color: $text-muted; }
    DataTable { height: 1fr; }
    #log { height: 1fr; border-top: solid $primary; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+c", "quit", "Quit", show=False),
        Binding("l", "focus_log", "Log"),
    ]

    def __init__(self, cfg: Config, store: Store, prompt: str | None = None):
        super().__init__()
        self.cfg = cfg
        self.store = store
        self.initial_prompt = prompt
        self.sup: Supervisor | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Input(placeholder="Describe what the agents should do, then press Enter",
                    id="prompt")
        yield Static(id="summary")
        with Horizontal(id="tables"):
            with Vertical():
                yield Static("Agents", classes="label")
                yield DataTable(id="agents", zebra_stripes=True)
            with Vertical():
                yield Static("Tasks", classes="label")
                yield DataTable(id="tasks", zebra_stripes=True)
        yield RichLog(id="log", wrap=True, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#agents", DataTable).add_columns(
            "Agent", "Model", "Status", "Task", "Time", "Live tok", "Total tok", "Done", "Fail")
        self.query_one("#tasks", DataTable).add_columns(
            "Task", "Title", "Status", "Agent", "Try", "Time", "Tokens")
        self.sub_title = (f"{self.cfg.agents} agents · planner {self.cfg.planner.label()} · "
                          f"permissions: {self.cfg.permissions} · {self.cfg.cwd}")
        self.set_interval(0.5, self.refresh_tables)
        if self.initial_prompt:
            self.start(self.initial_prompt)
        else:
            self.query_one("#prompt", Input).focus()
        self.refresh_tables()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if text and self.sup is None:
            self.start(text)

    def start(self, prompt: str) -> None:
        box = self.query_one("#prompt", Input)
        box.value = prompt
        box.disabled = True
        log = self.query_one("#log", RichLog)
        self.sup = Supervisor(self.cfg, self.store, log=log.write)
        self.run_worker(self._run(prompt), exclusive=True, name="supervisor")

    async def _run(self, prompt: str) -> None:
        assert self.sup
        run_id = await self.sup.run(prompt)
        log = self.query_one("#log", RichLog)
        log.write(Text(f"\nRun #{run_id} finished: {self.sup.phase}. "
                       f"Details: orch show {run_id}", style="bold"))
        if self.sup.final_output:
            log.write(Markdown(self.sup.final_output))
        self.refresh_tables()

    def action_focus_log(self) -> None:
        self.query_one("#log", RichLog).focus()

    def refresh_tables(self) -> None:
        sup = self.sup
        summary = self.query_one("#summary", Static)
        agents = self.query_one("#agents", DataTable)
        tasks = self.query_one("#tasks", DataTable)
        now = time.time()
        if sup is None:
            summary.update("Waiting for a prompt")
            if not agents.row_count:
                for i, p in enumerate(self.cfg.slot_profiles()):
                    agents.add_row(f"agent-{i + 1}", p.label(), _styled("idle"),
                                   "", "", "", "", "", "")
            return

        done = sum(t.status == "done" for t in sup.tasks.values())
        failed = sum(t.status in ("failed", "skipped", "skipped_budget")
                     for t in sup.tasks.values())
        elapsed = (sup.finished or now) - (sup.started or now)
        cost = f" · ${sup.cost:.4f}" if sup.cost else ""
        summary.update(
            f"Run #{sup.run_id} · {sup.phase} · {_dur(elapsed)} · tasks {done}/{len(sup.tasks)} done"
            f"{f', {failed} failed' if failed else ''} · {sup.tokens:,} tokens{cost}"
        )

        agents.clear()
        slots = list(sup.slots)
        if sup.special.status == "busy":
            slots.insert(0, sup.special)
        for s in slots:
            agents.add_row(
                s.name, s.label, _styled(s.status), s.task_key or "",
                _dur(now - s.started) if s.started else "",
                f"{s.live_tokens:,}" if s.status == "busy" else "",
                f"{s.tokens:,}", str(s.completed), str(s.failed),
            )

        tasks.clear()
        for t in sup.tasks.values():
            end = t.finished or (now if t.status == "running" else None)
            tasks.add_row(
                t.key, t.planned.title[:40], _styled(t.status), t.agent or "",
                str(t.attempts), _dur(end - t.started) if t.started and end else "",
                f"{t.tokens:,}",
            )


def run_tui(cfg: Config, store: Store, prompt: str | None) -> int | None:
    app = OrchApp(cfg, store, prompt)
    app.run()
    return app.sup.run_id if app.sup else None
