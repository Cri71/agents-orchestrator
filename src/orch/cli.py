"""Command line entry point: `orch`, `orch run`, `orch runs`, `orch show`, `orch stats`,
`orch rate`, `orch rework`, `orch apply`, `orch bench`, `orch export`."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from . import cache
from .agents import UsageLimitError
from .config import (BACKENDS, PERMISSIONS, SCHEDULERS, TOPOLOGIES, WORKSPACES, Config,
                     default_db_path)
from .modes import DEFAULT_MODE, MODES
from .profiles import parse_spec
from .ranking import RANKING_POLICIES
from .store import SchemaTooNew, Store

console = Console()
EXIT_BUDGET = 3  # --max-cost stopped the run before every task ran
EXIT_USAGE_LIMIT = 4  # an agent CLI hit the account's usage limit


def _provider_policy_options(parser, *, inspect=False):
    parser.add_argument("policy" if inspect else "--provider-policy", type=Path,
                        help="absolute path to an operator-owned hardened CONNECT policy",
                        **({"nargs": "?"} if inspect else {}))
    parser.add_argument("--approve-provider-policy", metavar="SHA256",
                        help="explicitly approve the exact reviewed canonical provider policy")


def _provider_selection(args):
    from .provider_policy import Selection

    if args.provider_policy is None:
        if args.approve_provider_policy is not None:
            raise ValueError("--approve-provider-policy requires --provider-policy")
        return None
    if args.codex_execution != "hardened":
        raise ValueError("--provider-policy requires --codex-execution hardened")
    return Selection(args.provider_policy, args.approve_provider_policy)


def _validation_options(parser):
    parser.add_argument("--validation-bundle", type=Path, help="absolute path to a reviewed public test runtime")
    parser.add_argument("--approve-validation-bundle", metavar="SHA256", help="approve the exact runtime digest")
    parser.add_argument("--validation-test", action="append", default=[], metavar="PATH",
                        help="relative public test file included in the approved validation command")


def _validation_selection(args, *, check=False):
    if not (args.validation_bundle or args.approve_validation_bundle or args.validation_test):
        return None
    if (not check and args.codex_execution != "hardened"
            or not (args.validation_bundle and args.approve_validation_bundle and args.validation_test)):
        raise ValueError("public validation requires hardened execution, a bundle, an approved digest and test files")
    from .public_validation import Selection

    return Selection(args.validation_bundle, args.approve_validation_bundle, tuple(args.validation_test))


def _add_run_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--router", choices=("off", "shadow", "rules", "adaptive"), default="off",
                   help="observe model selection or opt in to live rules routing (default: off)")
    p.add_argument("--promotion", help="inspect a promotion ID on a refused adaptive live request")
    p.add_argument("--registry", type=Path,
                   help="registry snapshot for shadow or rules routing (default: active or bundled)")
    p.add_argument("--ranking-policy", choices=RANKING_POLICIES,
                   help="ranking policy for shadow or rules routing (default: balanced)")
    p.add_argument("--cold-start", metavar="default|FILE", help="record experimental cold-start advice in shadow")
    p.add_argument("--performance-shadow", type=Path, metavar="SELECTION",
                   help="record reviewed performance advice in non-adaptive Shadow")
    p.add_argument("--exploration-live", type=Path, metavar="SELECTION",
                   help="explicitly allow bounded Worker assignments with Codex Rules")
    p.add_argument("--exploration-shadow", type=Path, metavar="SELECTION",
                   help="record exploration proposals with non-adaptive Shadow or Rules")
    p.add_argument("--calibration", type=Path, help="freeze an explicit Phase 4B artifact for adaptive shadow")
    p.add_argument("--adaptive-protocol", help="declared comparable benchmark protocol SHA-256")
    p.add_argument("--adaptive-policy", choices=RANKING_POLICIES, help="adaptive objective (default: balanced)")
    p.add_argument("--adaptive-fallback", choices=("abstain", "rules"), default="abstain",
                   help="explicit advice fallback after hard admission (default: abstain)")
    p.add_argument("--codex-auth", choices=("subscription", "api-key"))
    p.add_argument("--codex-execution", choices=("hardened",),
                   help="require the separately qualified hardened subscription launcher")
    _provider_policy_options(p)
    _validation_options(p)
    p.add_argument("--allow-codex-request", action="append", default=[], metavar="CODEX:MODEL:EFFORT",
                   help="approve this exact Rules profile with unknown provider-served identity")
    p.add_argument("--codex-input-tokens", default=100_000, type=int, help="per-attempt API-equivalent input estimate")
    p.add_argument("--codex-output-tokens", default=20_000, type=int, help="per-attempt API-equivalent output estimate")
    p.add_argument("--strict-billing", action="store_true",
                   help="require a provider-enforced billing bound (unsupported by current CLIs)")
    p.add_argument("-n", "--agents", type=int, default=None,
                   help="parallel agents, 1-10 (default: one per --agent profile, else 10)")
    p.add_argument("-a", "--agent", action="append", default=[], metavar="SPEC",
                   help="agent profile backend[:model[:effort]][*count], e.g. claude:opus:low "
                        "or codex:gpt-5-codex:high*3; repeatable, slots cycle through them")
    p.add_argument("-b", "--backend", choices=[*BACKENDS, "mixed"], default="claude",
                   help="shorthand when no --agent is given: CLI for all agents; 'mixed' "
                        "alternates claude and codex (default claude)")
    p.add_argument("--effort", help="shorthand when no --agent is given: reasoning effort")
    p.add_argument("-C", "--cwd", type=Path, default=Path.cwd(), help="working directory for agents")
    p.add_argument("--max-tasks", type=int, default=20)
    p.add_argument("--model", help="shorthand when no --agent is given: model for all agents")
    p.add_argument("--no-review", action="store_true", help="skip the final review pass")
    p.add_argument("--no-tui", action="store_true", help="print plain log lines instead of the dashboard")
    from .evidence_ingestion import enabled_options

    enabled_options(p)
    collection = p.add_mutually_exclusive_group()
    collection.add_argument("--evidence-archive", type=Path, default=os.environ.get("ORCH_EVIDENCE_ARCHIVE") or None,
                            help="opt in to evidence capture using an initialized private archive")
    collection.add_argument("--no-evidence-collection", dest="evidence_archive", action="store_const", const=None,
                            help="disable archive publication for this invocation")
    p.add_argument("--topology-advice", metavar="default|FILE", help="record advisory topology observations")
    p.add_argument("--topology", choices=TOPOLOGIES,
                   help="fanout: the planner splits the goal across agents (default). solo: one "
                        "agent, the first profile, does the whole goal. auto: plan, then merge "
                        "coupled tasks and fall back to solo when splitting would not pay")
    p.add_argument("--mode", choices=list(MODES), default=DEFAULT_MODE,
                   help="low: cheapest, time matters least. medium: balance (default). high: "
                        "fastest and best, cost matters least. Explicit flags win")
    p.add_argument("--require-checks", action="store_true", default=None,
                   help="a failed --check after an attempt fails that attempt (default in high mode)")
    p.add_argument("--max-cost", type=float, metavar="USD",
                   help="run admission limit for estimated costs (provider charges can exceed it)")
    p.add_argument("--scheduler", choices=SCHEDULERS, default="shadow",
                   help="shadow: first fit, the scheduler's choice only recorded (default). "
                        "live: the critical-path scheduler dispatches")
    p.add_argument("--predictions", metavar="PATH|off",
                   help="predictions file used as the prior (default: the one bundled with "
                        "orch); 'off' uses the hardcoded priors")
    p.add_argument("--explore", type=float, metavar="P",
                   help="chance that a task with slack tries a profile with no history for "
                        "it (default by mode: 0.1, high 0.05; 0 turns it off)")
    p.add_argument("--prior-k", type=float, metavar="K",
                   help="debugging: override the predictions file's k, the history weight "
                        "n / (n + K) against the prior")
    p.add_argument("--check", action="append", default=[], metavar="CMD",
                   help="shell command orch runs after each successful attempt and once at the "
                        "end, e.g. 'pytest -q'; results are recorded; repeatable")
    p.add_argument("--workspace", choices=WORKSPACES, default="auto",
                   help="worktree: each attempt in its own git worktree, results merged into "
                        "a branch orch/run-N/integration. shared: all agents in the working "
                        "directory. auto (default): worktree when in a git repository")
    p.add_argument("--keep-worktrees", action="store_true",
                   help="leave the worktrees under .orch/worktrees after the run")
    p.add_argument("--apply", action="store_true",
                   help="worktree mode: merge the result into the current branch when the "
                        "final checks pass")
    p.add_argument("--force", action="store_true",
                   help="with --apply: apply even without checks configured")
    _add_agent_run_options(p)


def _add_agent_run_options(p: argparse.ArgumentParser) -> None:
    """Options shared by `orch run` and `orch bench` that are not about the lineup."""
    p.add_argument("--planner", metavar="SPEC",
                   help="profile for planning and review, same format as --agent (default: "
                        "claude, with --model/--effort if given)")
    p.add_argument("--max-attempts", type=int, default=None,
                   help="tries per task before giving up (default: 2 in low mode, else 3)")
    p.add_argument("--timeout", type=float, default=900, help="seconds per attempt (default 900)")
    p.add_argument("--stall-timeout", type=float, default=300,
                   help="seconds without output before an agent counts as stalled (default 300)")
    p.add_argument("--permissions", choices=PERMISSIONS, default="edit",
                   help="edit: agents only edit files (default). commands: agents may also run "
                        "shell commands to test their work; read the README's Permissions section first")
    p.add_argument("--allow-tool", action="append", default=[], metavar="RULE",
                   help="Claude tool rule allowed without approval, e.g. 'Bash(npm test:*)'; "
                        "repeatable; with --permissions commands it replaces the default of all Bash")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orch", description=__doc__)
    parser.add_argument("--db", type=Path, default=None, help=f"SQLite file (default {default_db_path()})")
    sub = parser.add_subparsers(dest="cmd")
    cache.options(sub.add_parser("cache", help="inspect or manage private temporary artifacts"))

    run = sub.add_parser("run", help="plan and run a prompt ('-' reads it from stdin)")
    run.add_argument("prompt", nargs="?", help="the goal; omit to type it in the dashboard")
    _add_run_options(run)

    runs = sub.add_parser("runs", help="list recent runs")
    runs.add_argument("--limit", type=int, default=20)

    show = sub.add_parser("show", help="show tasks, attempts and the final output of a run")
    show.add_argument("run_id", type=int)

    stats = sub.add_parser("stats", help="tokens, time, success and score per model and agent")
    stats.add_argument("--run", type=int, help="limit to one run")
    stats.add_argument("--by", choices=["profile", "type", "prediction", "mode"], default="profile",
                       help="profile: per model, effort and role (default). type: per task "
                            "type and difficulty, with quality per dollar and per minute. "
                            "prediction: predicted vs actual time and tokens. mode: runs "
                            "compared by --mode")

    rate = sub.add_parser("rate", help="record a 0-1 quality score for an attempt or whole run")
    rate.add_argument("attempt_id", type=int, metavar="ID", help="attempt ID from `orch show`, or run ID with --run")
    rate.add_argument("score", type=float)
    rate.add_argument("--note")
    rate.add_argument("--run", action="store_true", help="rate the whole run instead of an attempt")

    apply = sub.add_parser("apply", help="merge a worktree run's result branch into the "
                                         "current branch")
    apply.add_argument("run_id", type=int)
    apply.add_argument("--force", action="store_true",
                       help="apply even if the run had no final checks or they failed")

    rework = sub.add_parser("rework", help="mark an accepted attempt's result as needing rework")
    rework.add_argument("attempt_id", type=int, help="the # column of `orch show`")
    rework.add_argument("--note")

    exclude = sub.add_parser("exclude", help="leave attempts out of local history and the "
                                             "export's training rows (no rows are deleted)")
    exclude.add_argument("attempt_ids", type=int, nargs="+", help="the # column of `orch show`")
    exclude.add_argument("--reason", help="why, e.g. 'bench #2: Codex prompt bug (#30)'")
    exclude.add_argument("--undo", action="store_true", help="include them again")

    export = sub.add_parser("export", help="write attempts as JSON lines for orch_trainer "
                                           "(docs/trainer-contract.md)")
    export.add_argument("--anonymized", action="store_true",
                        help="features and outcomes only: no goals, prompts, paths, diffs, "
                             "repo names or reviewer text (required; the only export)")
    export.add_argument("-o", "--output", type=Path, help="file to write (default stdout)")

    bench = sub.add_parser("bench", help="run a benchmark suite under one or more configs")
    bench.add_argument("suite", help="suite directory, or a name under ./bench/")
    bench.add_argument("--config", action="append", required=True,
                       metavar="TOPOLOGY[@MODE]:SPEC",
                       help="e.g. solo:claude:opus, fanout:claude:sonnet*4 or "
                            "fanout@high:claude*3; repeatable")
    bench.add_argument("--repeat", type=int, default=3, help="runs per case and config (default 3)")
    bench.add_argument("--cases", help="comma-separated case ids to run (default: all)")
    bench.add_argument("--grader", default="claude", metavar="SPEC",
                       help="fixed profile that grades every result (default claude)")
    bench.add_argument("--keep", action="store_true", help="keep the throwaway clones")
    bench.add_argument("--max-cost", type=float, metavar="USD",
                       help="hard budget for each run, as in `orch run --max-cost`; the "
                            "grader is not counted")
    _add_agent_run_options(bench)

    verify = sub.add_parser("bench-verify", help="check a suite's cases: `orch bench verify SUITE`")
    verify.add_argument("suite", help="suite directory, or a name under ./bench/")
    verify.add_argument("--cases", help="comma-separated case ids (default: all)")
    verify.add_argument("--timeout", type=float, default=900, help="seconds per check")

    report = sub.add_parser("bench-report", help="report a bench: `orch bench report SUITE`")
    report.add_argument("suite", help="suite directory, or a name under ./bench/")
    report.add_argument("--bench", type=int, help="bench id (default: the latest for the suite)")

    models = sub.add_parser("models", help="inspect model registry and execution evidence")
    model_commands = models.add_subparsers(dest="models_cmd", required=True)
    from .evidence_cli import options as evidence_options
    from .evidence_db_cli import options as evidence_db_options
    from .materialised_cli import options as performance_options

    evidence_options(model_commands.add_parser("archive", help="collect and reconcile portable evidence"))
    evidence_db_options(model_commands.add_parser("evidence-db", help="inspect and import persistent evidence offline"))
    performance_options(model_commands.add_parser("performance", help="materialise and review performance offline"))
    listing = model_commands.add_parser("list", help="list registry models (does not enable them)")
    listing.add_argument("--registry", type=Path, help="registry JSON (default: active or bundled snapshot)")
    listing.add_argument("--json", action="store_true", help="print the complete snapshot as JSON")
    model = model_commands.add_parser("show", help="show a model's facts and evidence")
    model.add_argument("identity", metavar="PROVIDER/MODEL_ID")
    model.add_argument("--version", help="exact version when an identity has several records")
    model.add_argument("--registry", type=Path, help="registry JSON (default: active or bundled snapshot)")
    validate = model_commands.add_parser("validate", help="validate a registry without changing it")
    validate.add_argument("path", type=Path)
    refresh = model_commands.add_parser("refresh", help="collect public provider facts and publish a candidate")
    refresh.add_argument("--providers", default="openai,anthropic", help="comma-separated providers")
    refresh.add_argument("--output", type=Path, help="candidate directory (default: registry state/candidates)")
    refresh.add_argument("--registry", type=Path, help="reviewed base (default: active or bundled)")
    refresh.add_argument("--stale-days", type=int, default=30, help="unverified evidence age threshold")
    refresh.add_argument("--dry-run", action="store_true", help="fetch and compare without writing files")
    difference = model_commands.add_parser("diff", help="compare two validated registries offline")
    difference.add_argument("old", type=Path)
    difference.add_argument("new", type=Path)
    activate = model_commands.add_parser("activate", help="select a validated registry for future runs")
    activate.add_argument("path", type=Path)
    status = model_commands.add_parser("status", help="show selected registry and offline evidence age")
    status.add_argument("--stale-days", type=int, default=30, help="evidence age threshold")
    for command in (refresh, difference, activate, status, validate):
        command.add_argument("--json", action="store_true", help="print machine-readable output")
    importing = model_commands.add_parser("import", help="validate and copy to a new snapshot file")
    importing.add_argument("path", type=Path)
    importing.add_argument("--output", type=Path, required=True,
                           help="new destination; must not already exist (never activates models)")

    for name, help_text in (
        ("stats", "summarize model execution performance"),
        ("evidence", "inspect model execution evidence and coverage"),
    ):
        inspection = model_commands.add_parser(name, help=help_text)
        inspection.add_argument("--db", type=Path, default=argparse.SUPPRESS,
                                help="existing schema-v4 SQLite file (required, read-only)")
        inspection.add_argument("--json", action="store_true")
        inspection.add_argument("--backend", choices=BACKENDS)
        inspection.add_argument("--model", help="exact observed identity")
        inspection.add_argument("--requested-model", help="exact configured identity (including aliases)")
        inspection.add_argument("--model-version", help="explicitly observed version")
        inspection.add_argument("--requested-effort")
        inspection.add_argument("--observed-effort")
        inspection.add_argument("--cli-version")
        inspection.add_argument("--role")
        inspection.add_argument("--run-id", type=int)
        inspection.add_argument("--task-type")
        inspection.add_argument("--difficulty")
        inspection.add_argument("--size")
        inspection.add_argument("--permission-profile")
        inspection.add_argument("--workspace", choices=("worktree", "shared"))
        inspection.add_argument("--since", type=float, help="inclusive UTC Unix timestamp (seconds)")
        inspection.add_argument("--until", type=float, help="exclusive UTC Unix timestamp (seconds)")
        inspection.add_argument("--cohort", choices=("exact", "task_type", "role"), default="exact")
        inspection.add_argument("--observations", action="store_true",
                                help="include per-attempt and associated run records (JSON only)")

    for name, help_text in (("calibrate", "estimate model performance before a historical cutoff"),
                            ("backtest", "evaluate frozen estimates on a later holdout")):
        analysis = model_commands.add_parser(name, help=help_text)
        analysis.add_argument("--db", type=Path, default=argparse.SUPPRESS, help="read-only Schema v4 or v5 file")
        analysis.add_argument("--cutoff", required=True, metavar="YYYY-MM-DD")
        analysis.add_argument("--since", metavar="YYYY-MM-DD", help="inclusive training start")
        if name == "backtest":
            analysis.add_argument("--until", required=True, metavar="YYYY-MM-DD", help="exclusive holdout end")
        analysis.add_argument("--output", type=Path, required=True, help="new JSON artifact")
        analysis.add_argument("--backend", choices=BACKENDS)
        analysis.add_argument("--model", help="exact observed identity")
        analysis.add_argument("--task-type")
        analysis.add_argument("--role", default="worker")
        analysis.add_argument("--cohort", choices=("exact", "task_type", "role"), default="exact")
        analysis.add_argument("--benchmark-pool", action="store_true", help="pool cases under a fixed suite protocol")
        analysis.add_argument("--data-kind", choices=("historical", "synthetic"), default="historical")
        analysis.add_argument("--min-units", type=int)
        for threshold in ("min-coverage", "min-overlap", "confidence",
                          "max-interval-width", "max-calibration-gap"):
            analysis.add_argument("--" + threshold, type=float)
        analysis.add_argument("--json", action="store_true", help="also print the full artifact")
    artifacts = model_commands.add_parser("calibration", help="inspect a saved offline analysis")
    artifact_commands = artifacts.add_subparsers(dest="calibration_cmd", required=True)
    show_artifact = artifact_commands.add_parser("show", help="validate and show an artifact")
    show_artifact.add_argument("path", type=Path)
    show_artifact.add_argument("--json", action="store_true")

    from . import requested_cli

    requested_cli.options(model_commands.add_parser(
        "requested-profile", help="collect and analyse separately labelled operational request evidence"))

    routing = sub.add_parser("routing", help="verify local access or inspect routing decisions")
    routing_commands = routing.add_subparsers(dest="routing_cmd", required=True)
    usage = routing_commands.add_parser("usage", help="report model usage and routing for one run")
    usage.add_argument("--run-id", required=True, type=int)
    usage.add_argument("--evidence-db", type=Path, help="existing persistent evidence Store (read-only)")
    usage.add_argument("--json", action="store_true", help="print deterministic JSON")
    lifecycle = routing_commands.add_parser("lifecycle", help="report a read-only development episode")
    lifecycle.add_argument("--manifest", type=Path, required=True)
    lifecycle.add_argument("--json", action="store_true", help="print deterministic JSON")
    routing_show = routing_commands.add_parser("show")
    routing_commands.add_parser("isolation-check", help="run disposable, call-free offline role probes")
    from .exploration_cli import options as exploration_options

    exploration_options(routing_commands.add_parser("exploration", help="inspect offline and Shadow exploration proposals"))
    performance = routing_commands.add_parser("performance", help="inspect saved performance Shadow advice")
    performance.add_argument("decision_id", type=int)
    performance.add_argument("--selection", type=Path, help="explicit alternate reviewed selection for counterfactual replay")
    performance.add_argument("--registry", type=Path)
    performance.add_argument("--hints", type=Path)
    capabilities = routing_commands.add_parser("capabilities", help="inspect Codex and local verification receipts")
    capabilities.add_argument("--backend", choices=("codex",), default="codex")
    capabilities.add_argument("--agent", action="append", default=[], metavar="codex:MODEL:EFFORT")
    capabilities.add_argument("--attestation", metavar="SHA256", help="inspect a historical Codex receipt")
    capabilities.add_argument("--registry", type=Path)
    capabilities.add_argument("--auth", choices=("api-key", "subscription"),
                              help="inspect account binding for shared-edit verification")
    capabilities.add_argument("-C", "--cwd", type=Path, default=Path.cwd())
    capabilities.add_argument("--json", action="store_true")
    capabilities.add_argument("--codex-execution", choices=("hardened",))
    _provider_policy_options(capabilities)
    _validation_options(capabilities)
    policy = routing_commands.add_parser("provider-policy", help="inspect a hardened provider policy without connecting")
    _provider_policy_options(policy, inspect=True)
    validation_check = routing_commands.add_parser("public-validation-check",
                                                    help="probe the approved runtime without network or login")
    validation_check.add_argument("-C", "--cwd", type=Path, default=Path.cwd())
    _validation_options(validation_check)
    policy.add_argument("--runtime-contract", default=None, help="reviewed runtime contract for the policy")
    policy.add_argument("-C", "--cwd", type=Path, default=Path.cwd())
    verify_access = routing_commands.add_parser("verify", help="make one explicitly authorised verification call")
    verify_access.add_argument("--agent", required=True, metavar="BACKEND:MODEL[:EFFORT]")
    verify_access.add_argument("--auth", choices=("api-key", "subscription"), help="required for Codex verification")
    verify_access.add_argument("--codex-execution", choices=("hardened",))
    _provider_policy_options(verify_access)
    _validation_options(verify_access)
    verify_access.add_argument("--qualify-runtime", metavar="CONTRACT",
                               help="confirm the exact reviewed runtime contract for a newer shared-edit verifier")
    verify_access.add_argument("--scope", choices=("disposable-read-only", "shared-edit"),
                               help="verification scope (default: shared-edit for subscription)")
    verify_access.add_argument("--registry", type=Path)
    verify_access.add_argument("-C", "--cwd", type=Path, default=Path.cwd())
    verify_access.add_argument("--estimate-usd", type=float,
                               help="conservative operator estimate for each invocation")
    verify_access.add_argument("--confirm-model-call", action="store_true",
                               help="authorise one verification invocation that may incur charges")
    from .cold_start_cli import add_arguments as add_cold_start_arguments

    add_cold_start_arguments(routing_commands.add_parser("cold-start", help="replay experimental task-aware advice"))
    from .topology_cli import add_arguments as add_topology_arguments

    add_topology_arguments(routing_commands.add_parser("topology", help="inspect read-only topology advice"))
    routing_show.add_argument("decision_id", type=int)
    routing_show.add_argument("--json", action="store_true", help="print decision JSON (default)")
    for name, help_text in (("validate", "screen calibration and optionally reproduce it from a snapshot"),
                            ("evaluate", "replay policies on later recorded decisions")):
        offline = routing_commands.add_parser(name, help=help_text)
        offline.add_argument("--calibration", type=Path, required=True)
        offline.add_argument("--registry", type=Path)
        offline.add_argument("--source-db", type=Path, help="explicit archived calibration source")
        if name == "evaluate":
            offline.add_argument("--db", type=Path, default=argparse.SUPPRESS,
                                 help="explicit Schema v4 or v5 evaluation database (read-only)")
            offline.add_argument("--adaptive-protocol", required=True)
            offline.add_argument("--fixed", required=True, metavar="BACKEND:MODEL:EFFORT")
            offline.add_argument("--until", required=True, metavar="YYYY-MM-DD")
            offline.add_argument("--data-kind", choices=("synthetic", "historical"), default="historical")
            offline.add_argument("--adaptive-fallback", choices=("abstain", "rules"), default="abstain")
            offline.add_argument("--output", type=Path, required=True)
    status = routing_commands.add_parser("promotion-status", help="inspect the adaptive live promotion gate")
    status.add_argument("--promotion", metavar="SHA256")
    prospective = routing_commands.add_parser("prospective", help="preregister, assess or inspect a trial")
    trials = prospective.add_subparsers(dest="trial_cmd", required=True)
    for name in ("freeze", "evaluate"):
        trial = trials.add_parser(name)
        trial.add_argument("--spec" if name == "freeze" else "--protocol", type=Path, required=True)
        trial.add_argument("--calibration", type=Path, required=True)
        trial.add_argument("--registry", type=Path, required=True)
        trial.add_argument("--source-db", type=Path, required=True)
        trial.add_argument("--output", type=Path, required=True)
        if name == "evaluate":
            trial.add_argument("--observations", type=Path, required=True)
    trials.add_parser("show").add_argument("path", type=Path)
    readiness = trials.add_parser("readiness", help="inspect scope and execution blockers without model calls")
    readiness.add_argument("--protocol", type=Path, required=True)
    capture = trials.add_parser("capture", help="capture unverified run evidence against a frozen schedule")
    for option in ("protocol", "source-db", "assignments", "output"):
        capture.add_argument("--" + option, type=Path, required=True)
    authorize = trials.add_parser("authorize", help="record operator authorization for a synthetic trial")
    authorize.add_argument("--protocol", type=Path, required=True)
    authorize.add_argument("--confirm-protocol", required=True, metavar="SHA256")
    authorize.add_argument("--budget-usd", required=True, type=float)
    authorize.add_argument("--acknowledge-estimates", action="store_true")
    authorize.add_argument("--valid-seconds", required=True, type=int)
    promote = routing_commands.add_parser("promote", help="approve a synthetic rehearsal in the operator ledger")
    for option in ("protocol", "calibration", "registry", "source-db", "observations", "evaluation"):
        promote.add_argument("--" + option, type=Path, required=True)
    promote.add_argument("--authorization", required=True, metavar="SHA256")
    promote.add_argument("--confirm-evaluation", required=True, metavar="SHA256")
    promote.add_argument("--valid-seconds", required=True, type=int)
    promote.add_argument("--rehearsal", action="store_true")
    revoke = routing_commands.add_parser("revoke", help="durably revoke an operator record")
    revoke.add_argument("--promotion", required=True, metavar="SHA256")
    revoke.add_argument("--reason", required=True, help="non-sensitive reason code")
    revoke.add_argument("--confirm-revocation", action="store_true")
    return parser


READ_ONLY_COMMANDS = ("runs", "show", "stats", "export", "bench-report")


def main(argv: list[str] | None = None, *, supervisor_factory=None, verification_admit=None, account_check=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    commands = ("run", "runs", "show", "stats", "rate", "rework", "exclude", "apply", "bench",
                "export", "models", "routing", "cache",
                "-h", "--help", "--db")
    if not argv or argv[0] not in commands:
        argv = ["run", *argv]  # `orch "prompt"` and bare `orch` mean `orch run`
    for i, a in enumerate(argv[:-1]):  # `orch bench report SUITE`
        if a == "bench" and argv[i + 1] in ("report", "verify"):
            argv[i:i + 2] = [f"bench-{argv[i + 1]}"]
            break
    args = build_parser().parse_args(argv)
    if args.cmd == "cache":
        try:
            return cache.execute(args)
        except (OSError, ValueError) as exc:
            print(f"orch cache: {exc}", file=sys.stderr)
            return 2
    if args.cmd == "models":  # registry commands never open a database
        return cmd_models(args)
    if args.cmd == "routing":
        return cmd_routing(args, verification_admit=verification_admit, account_check=account_check)
    if args.cmd == "run" and args.router == "adaptive":
        refusal = {"status": "policy_incompatible", "reason": "adaptive_live_unavailable"}
        if args.promotion:
            from .promotion import ledger

            try:
                with ledger() as records:
                    refusal["promotion_state"] = records.status(args.promotion)["state"]
            except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
                refusal["promotion_state"] = "unavailable_or_invalid"
        print(json.dumps(refusal), file=sys.stderr)
        return 2
    if args.cmd == "run" and args.promotion is not None:
        print("orch run: --promotion requires --router adaptive", file=sys.stderr)
        return 2
    if args.cmd == "run" and args.router != "shadow" and (
        args.calibration or args.adaptive_protocol or args.adaptive_policy or args.adaptive_fallback != "abstain"
    ):
        print("orch run: adaptive evidence options require --router shadow", file=sys.stderr)
        return 2
    if args.cmd == "run" and args.cold_start and (args.router != "shadow" or args.calibration
            or args.adaptive_protocol or args.adaptive_policy or args.adaptive_fallback != "abstain"):
        print("orch run: --cold-start requires non-adaptive --router shadow", file=sys.stderr)
        return 2
    if args.cmd == "run" and args.exploration_live is not None:
        from .exploration_live import Selection

        try:
            if (args.router != "rules" or args.scheduler != "shadow"
                    or args.exploration_shadow is not None or args.performance_shadow is not None):
                raise ValueError
            args.exploration_live = Selection.read(args.exploration_live)
            if args.exploration_live.interactive and (not args.no_tui or not sys.stdin.isatty()):
                raise ValueError
        except (OSError, ValueError, TypeError, LookupError, ArithmeticError, RecursionError):
            print("orch run: invalid --exploration-live selection or incompatible routing options", file=sys.stderr)
            return 2
    if args.cmd == "run" and args.exploration_shadow is not None:
        from .exploration_shadow import Selection

        try:
            if args.router not in ("shadow", "rules") or (args.calibration or args.adaptive_protocol
                    or args.adaptive_policy or args.adaptive_fallback != "abstain"):
                raise ValueError
            args.exploration_shadow = Selection.read(args.exploration_shadow)
        except (OSError, ValueError, TypeError, LookupError, ArithmeticError, RecursionError):
            print("orch run: valid --exploration-shadow selection requires non-adaptive --router shadow or rules",
                  file=sys.stderr)
            return 2
    if args.cmd == "run" and args.performance_shadow is not None:
        from .performance_shadow import Selection

        try:
            if args.router != "shadow" or (args.calibration or args.adaptive_protocol or args.adaptive_policy
                                           or args.adaptive_fallback != "abstain"):
                raise ValueError
            args.performance_shadow = Selection.read(args.performance_shadow)
        except (OSError, ValueError, TypeError, RecursionError):
            print("orch run: valid --performance-shadow selection requires non-adaptive --router shadow",
                  file=sys.stderr)
            return 2
    try:
        # a database from a newer orch can still be read, not written
        store = Store(args.db or default_db_path(),
                      read_only_if_newer=args.cmd in READ_ONLY_COMMANDS, migrate_evidence=False)
    except SchemaTooNew as e:
        print(f"orch: {e}", file=sys.stderr)
        return 2
    try:
        if args.cmd == "run":
            if supervisor_factory is None:
                return cmd_run(args, store)
            return cmd_run(args, store, supervisor_factory=supervisor_factory)
        if args.cmd == "runs":
            return cmd_runs(args, store)
        if args.cmd == "show":
            return cmd_show(args, store)
        if args.cmd == "stats":
            return cmd_stats(args, store)
        if args.cmd == "rate":
            return cmd_rate(args, store)
        if args.cmd == "rework":
            return cmd_rework(args, store)
        if args.cmd == "exclude":
            return cmd_exclude(args, store)
        if args.cmd == "apply":
            return cmd_apply(args, store)
        if args.cmd == "bench":
            return cmd_bench(args, store)
        if args.cmd == "export":
            return cmd_export(args, store)
        if args.cmd == "bench-verify":
            return cmd_bench_verify(args)
        if args.cmd == "bench-report":
            return cmd_bench_report(args, store)
        build_parser().print_help()
        return 0
    finally:
        store.close()


def cmd_models(args: argparse.Namespace) -> int:
    if args.models_cmd == "archive":
        from .evidence_cli import run

        return run(args)
    if args.models_cmd == "evidence-db":
        from .evidence_db_cli import run

        return run(args)
    if args.models_cmd == "performance":
        from .materialised_cli import run

        return run(args)
    if args.models_cmd == "requested-profile":
        from . import requested_cli

        return requested_cli.run(args)
    if args.models_cmd in ("stats", "evidence"):
        return cmd_model_evidence(args)
    if args.models_cmd in ("calibrate", "backtest", "calibration"):
        return cmd_calibration(args)

    from . import registry

    try:
        if args.models_cmd == "import":
            snapshot = registry.import_snapshot(args.path, args.output)
            print(f"Imported {snapshot.content_hash} to {args.output}; not activated")
            return 0
        if args.models_cmd in ("refresh", "diff", "activate", "status"):
            return _cmd_registry_maintenance(args)
        snapshot = (registry.load(args.path) if args.models_cmd == "validate"
                    else registry.selection(args.registry)[0])
        data = snapshot.as_dict()
        if args.models_cmd == "validate":
            if args.json:
                print(json.dumps({"valid": True, "format_version": data["format_version"],
                                  "models": len(data["models"]), "content_hash": snapshot.content_hash}))
            else:
                print(f"Valid registry format {data['format_version']}: "
                      f"{len(data['models'])} models; sha256 {snapshot.content_hash}")
        elif args.models_cmd == "show":
            model = snapshot.find(args.identity, args.version)
            ids = {sid for refs in model["evidence"].values() for sid in refs}
            print(json.dumps({"model": model, "sources": [s for s in data["sources"]
                                                       if s["id"] in ids],
                              "content_hash": snapshot.content_hash}, indent=2))
        elif args.json:
            print(json.dumps(data, indent=2))
        else:
            table = Table(title="Model registry facts (not execution availability)")
            for column in ("Provider", "Model ID", "Version", "API lifecycle"):
                table.add_column(column)
            for model in data["models"]:
                table.add_row(*(Text(value) for value in (
                    model["provider"], model["model_id"], model["version"] or "unknown",
                    model["lifecycle"]["status"] or "unknown")))
            console.print(table)
        return 0
    except (registry.Invalid, OSError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"outcome": "error", "message": str(exc)}))
        else:
            print(f"orch models: {exc}", file=sys.stderr)
        return 2


def _cmd_registry_maintenance(args: argparse.Namespace) -> int:
    from . import registry
    from . import registry_refresh as refresh
    from .registry_sources import timestamp

    command = args.models_cmd
    if getattr(args, "stale_days", 0) not in range(36601):
        raise registry.Invalid("--stale-days must be between 0 and 36600")
    if command == "refresh":
        providers = tuple(dict.fromkeys(p.strip() for p in args.providers.split(",")))
        if not all(p in refresh.PROVIDERS for p in providers):
            raise registry.Invalid("--providers must contain only openai and/or anthropic")
        base, _, _ = registry.selection(args.registry)
        candidate, report = refresh.refresh(base, providers, stale_days=args.stale_days)
        if not args.dry_run:
            output = args.output if args.output is not None else registry.state_directory() / "candidates"
            report = refresh.publish(output, candidate, report)
        code = refresh.EXIT_CODES[report["outcome"]]
    elif command == "diff":
        candidate = registry.load(args.new)
        report = refresh.diff(registry.load(args.old), candidate)
        report["freshness"] = refresh.freshness(candidate, timestamp(), 30)
        code = 0
    else:
        if command == "activate":
            snapshot, path = registry.activate(args.path)
            selected = "active"
        else:
            snapshot, path, selected = registry.selection()
        report = {"selection": selected, "path": str(path), "content_hash": snapshot.content_hash,
                  "models": len(snapshot.as_dict()["models"])}
        if command == "status":
            report["freshness"] = refresh.freshness(snapshot, timestamp(), args.stale_days)
        code = 0
    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    elif command in ("refresh", "diff"):
        _print_registry_report(report)
    else:
        print(f"{report['selection']} registry {report['content_hash']} at {report['path']} "
              f"({report['models']} models)")
        if command == "status":
            _print_registry_freshness(report["freshness"])
    return code


def _print_registry_freshness(fields) -> None:
    for status in ("stale", "unknown"):
        count = sum(field["status"] == status for field in fields)
        if count:
            print(f"{count} {status} fact(s). Use --json to see the affected fields.")


def _print_registry_report(report) -> None:
    changes = report["changes"]
    print(f"{report.get('outcome', 'diff')}: {len(changes)} change(s)")
    print(f"{report['base_hash']} -> {report['candidate_hash']}")
    for row in changes:
        subject = f"{row['provider']}/{row['model_id']}"
        if row["version"]:
            subject += "@" + row["version"]
        print(f"  {row['category']} {json.dumps(subject)} {json.dumps(row['field'])} "
              f"{json.dumps(row['old'])} -> {json.dumps(row['new'])}")
    for error in report.get("source_failures", []):
        print(f"  {error['outcome']} {error['source']}: {error['message']}")
    for conflict in report.get("conflicts", []):
        claims = [claim["value"] for claim in conflict["claims"]]
        print(f"  {conflict['category']} {conflict['provider']}/{conflict['model_id']} "
              f"{conflict['field']}: {conflict['message']} {json.dumps(claims)}")
    if failure := report.get("validation_failure"):
        print(f"  {failure['message']}")
    if "sources" in report:
        print(f"{len(report['sources'])} parsed source(s). Use --json for provenance and coverage.")
    if "freshness" in report:
        _print_registry_freshness(report["freshness"])
    if path := report.get("candidate_path"):
        print(f"Candidate {path}")
    if path := report.get("report_path"):
        print(f"Report {path}")


def cmd_model_evidence(args: argparse.Namespace) -> int:
    from dataclasses import fields

    from .evidence import EvidenceFilters, report

    try:
        if args.db is None:
            raise ValueError("--db is required and must point to an existing Schema v4 or v5 database")
        if args.observations and not args.json:
            raise ValueError("--observations requires --json")
        filters = EvidenceFilters(**{f.name: getattr(args, f.name) for f in fields(EvidenceFilters)})
        store = Store(args.db, read_only=True)
        try:
            data = report(store, filters, level=args.cohort, observations=args.observations)
        finally:
            store.close()
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"orch models {args.models_cmd}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(data, indent=2, allow_nan=False))
        return 0

    console.print(f"{data['sample_count']} attempt(s), {data['run_count']} run(s), "
                  f"{data['cohort_level']} grouping")
    if data["filters"]:
        console.print(Text(", ".join(f"{k}={v}" for k, v in data["filters"].items())))

    def ratio(rate: dict) -> str:
        return f"{rate['positive']}/{rate['known']} known, {rate['unknown']} unknown"

    for cohort in data["cohorts"]:
        dimensions = cohort["dimensions"]
        title = " ".join(str(dimensions.get(k) or "unknown") for k in
                         ("backend", "observed_model", "observed_version", "role"))
        console.print(Text(title, style="bold"))
        console.print(Text(", ".join(f"{key}={value}" for key, value in dimensions.items())))
        console.print(f"  attempts {cohort['sample_count']} · runs {cohort['independent_run_count']} "
                      f"· benchmark cases {cohort['independent_benchmark_case_count']}")
        stats = cohort["reliability"]
        console.print("  CLI completed " + ratio(stats["subprocess_completion"])
                      + " · associated run verified " + ratio(stats["associated_run_verified"]))
        console.print("  isolated checks " + ratio(stats["attempt_checks"])
                      + " · retried runs " + ratio(stats["associated_run_retried"])
                      + " · required review failed " + ratio(stats["associated_run_mandatory_review_failure"]))
        cost = cohort["attempt_cost"]
        console.print(Text(
            f"  reported subtotal {cost['known_cost_subtotal']} · estimated subtotal "
            f"{cost['estimated_cost_subtotal']} · complete {cost['complete_cost_count']} "
            f"· partial {cost['partial_cost_count']} · missing {cost['missing_cost_count']}"))
        latency = cohort["latency_ms"]["subprocess"]
        console.print(f"  subprocess ms p50 {latency['p50']} · p90 {latency['p90']} "
                      f"· p95 {latency['p95']} (measured n={latency['n']})")
        end_to_end = cohort["latency_ms"]["run_end_to_end"]
        console.print(f"  end-to-end run ms p50 {end_to_end['p50']} · p90 {end_to_end['p90']} "
                      f"· p95 {end_to_end['p95']} (measured n={end_to_end['n']})")
        if args.models_cmd == "evidence":
            for key in ("usage_coverage", "reason_counts", "run_and_case_reason_counts"):
                console.print(Text(f"  {key.replace('_', ' ')} {cohort[key]}"))
    return 0


def cmd_calibration(args: argparse.Namespace) -> int:
    from dataclasses import fields

    from .calibration import Policy
    from .calibration_artifact import build, load, save
    from .evidence import EvidenceFilters

    def epoch(day: str) -> float:
        date = dt.date.fromisoformat(day)
        if date.isoformat() != day:
            raise ValueError("use YYYY-MM-DD for time boundaries")
        return dt.datetime.combine(date, dt.time(), tzinfo=dt.timezone.utc).timestamp()

    try:
        if args.models_cmd == "calibration":
            artifact = load(args.path)
        else:
            if args.db is None:
                raise ValueError("--db is required and must point to an existing Schema v4 or v5 database")
            filters = EvidenceFilters(backend=args.backend, model=args.model, task_type=args.task_type,
                                      role=args.role, since=epoch(args.since) if args.since else None)
            policy = Policy(**{f.name: value for f in fields(Policy)
                               if (value := getattr(args, f.name)) is not None})
            with_store = Store(args.db, read_only=True)
            try:
                artifact = build(
                    with_store, filters, cutoff=epoch(args.cutoff),
                    until=epoch(args.until) if args.models_cmd == "backtest" else None,
                    level=args.cohort, benchmark_pool=args.benchmark_pool,
                    policy=policy, data_kind=args.data_kind,
                )
            finally:
                with_store.close()
            save(args.output, artifact)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"orch models {args.models_cmd}: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(artifact, indent=2, sort_keys=True, allow_nan=False))
    else:
        analysis = artifact["analysis"]
        console.print(f"{artifact['evidence_kind']} {artifact['kind']} · {analysis['scoped_runs']} runs · "
                      f"{analysis['scoped_attempts']} attempts · {len(analysis['cohorts'])} cohorts")
        console.print(Text(", ".join(analysis["reasons"])))
        for cohort in analysis["cohorts"].values():
            label = cohort["dimensions"]["observed_model"] or "unknown observed model"
            estimate = cohort["training"]["independent_success"]
            console.print(Text(f"{label} · {cohort['readiness']} · {estimate['positive']}/"
                               f"{estimate['labeled']} verified labels · {estimate['missing']} missing"))
        console.print(f"Analysis SHA-256 {artifact['analysis_sha256']}")
    return 0


def cmd_run(args: argparse.Namespace, store: Store, *, supervisor_factory=None) -> int:
    prompt = args.prompt
    if prompt == "-":
        prompt = sys.stdin.read().strip()
    try:
        cold_start = None
        if args.cold_start:
            from .cold_start import load_policy

            try:
                cold_start = load_policy(args.cold_start)
            except (OSError, ValueError, TypeError, RecursionError):
                raise ValueError("invalid cold-start policy configuration") from None
        advisor = None
        if args.topology_advice:
            from .topology_cli import load_policy

            try:
                advisor = load_policy(args.topology_advice)
            except (OSError, ValueError, TypeError, RecursionError):
                raise ValueError("invalid topology advice configuration") from None
        if args.strict_billing:
            raise ValueError("billing_bound_unsupported: current CLIs cannot guarantee a strict billing cap")
        profiles = [p for spec in args.agent for p in parse_spec(spec)]
        planner = parse_spec(args.planner) if args.planner else [None]
        if len(planner) != 1:
            raise ValueError("--planner takes a single profile")
        cfg = Config(
            agents=args.agents if args.agents is not None else (len(profiles) or 10),
            backends=list(BACKENDS) if args.backend == "mixed" else [args.backend],
            profiles=profiles,
            planner=planner[0],
            effort=args.effort,
            cwd=args.cwd.resolve(),
            max_tasks=args.max_tasks,
            max_attempts=args.max_attempts,
            task_timeout=args.timeout,
            stall_timeout=args.stall_timeout,
            review=not args.no_review,
            model=args.model,
            permissions=args.permissions,
            allowed_tools=args.allow_tool,
            db_path=_db_path(store),
            topology=args.topology or "fanout",
            topology_advice=advisor,
            evidence_archive=args.evidence_archive,
            evidence_db=args.evidence_db,
            topology_explicit=args.topology is not None,
            agents_explicit=args.agents is not None,
            checks=args.check,
            workspace=args.workspace,
            keep_worktrees=args.keep_worktrees,
            mode=args.mode,
            require_checks=args.require_checks,
            max_cost=args.max_cost,
            scheduler=args.scheduler,
            predictions=args.predictions,
            prior_k=args.prior_k,
            explore=args.explore,
            profiles_explicit=bool(profiles),
            reviewer=planner[0],  # an explicit --planner also reviews; None lets the mode pick
            router=args.router,
            codex_request_profiles=tuple(p for spec in args.allow_codex_request for p in parse_spec(spec)),
            codex_auth=args.codex_auth, codex_execution=args.codex_execution,
            provider_policy=_provider_selection(args), public_validation=_validation_selection(args),
            codex_input_tokens=args.codex_input_tokens,
            codex_output_tokens=args.codex_output_tokens,
            registry_path=args.registry,
            ranking_policy=args.ranking_policy,
            cold_start=cold_start,
            performance_shadow=args.performance_shadow,
            exploration_shadow=args.exploration_shadow,
            exploration_live=args.exploration_live,
            calibration_path=args.calibration,
            adaptive_protocol=args.adaptive_protocol,
            adaptive_policy=args.adaptive_policy,
            adaptive_fallback=args.adaptive_fallback,
        )
        from .supervisor import Supervisor

        workspace = Supervisor.workspace_mode(cfg)  # fails early for worktree outside git
        if args.apply and workspace != "worktree":
            raise ValueError("--apply needs worktree mode (a git repository)")
        if args.apply and not cfg.checks and not args.force:
            raise ValueError("--apply without --check needs --force: nothing would verify "
                             "the result before it lands on your branch")
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    if cfg.topology == "solo" and (args.agents or 1) > 1:
        console.print("[yellow]--topology solo uses one agent; the extra slots are unused[/yellow]")
    if cfg.exploration_live is not None:
        required_backends = {"codex"}
    else:
        required_backends = {"claude"} if cfg.router == "rules" else {*cfg.backends, cfg.planner.backend}
    missing = [b for b in required_backends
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

        factory = supervisor_factory or Supervisor
        sup = factory(cfg, store, log=lambda line: console.print(line, markup=False, highlight=False))
        try:
            run_id = asyncio.run(sup.run(prompt))
        except KeyboardInterrupt:
            console.print("[yellow]cancelled[/yellow]")
            return 130
        if sup.final_output:
            console.rule(f"Run #{run_id}: {sup.phase}")
            console.print(Markdown(sup.final_output))
        if sup.usage_limit:
            console.print(f"[red]run stopped: usage limit reached: {sup.usage_limit}[/red]")
            return EXIT_USAGE_LIMIT
        if sup.budget_stop:
            console.print(f"[red]{store.run(run_id)['budget_stop']}[/red]")
            return EXIT_BUDGET
        if args.apply and _apply(store, run_id, args.force) != 0:
            return 1
        return 0 if sup.phase == "done" else 1

    from .tui import run_tui

    run_id = run_tui(cfg, store, prompt)
    if run_id is not None:
        _print_run_summary(store, run_id)
        if store.run(run_id)["budget_stop"]:
            console.print(f"[red]{store.run(run_id)['budget_stop']}[/red]")
            return EXIT_BUDGET
        if args.apply:
            return _apply(store, run_id, args.force)
        if cfg.router == "rules":
            return 0 if store.run(run_id)["status"] == "done" else 1
    return 0


def cmd_routing(args: argparse.Namespace, *, verification_admit=None, account_check=None) -> int:
    if args.routing_cmd == "lifecycle":
        from .routing_lifecycle import human, report

        try:
            data = report(args.manifest)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError,
                RecursionError) as exc:
            print(f"orch routing lifecycle: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
              if args.json else human(data))
        return 0
    if args.routing_cmd == "usage":
        from contextlib import closing

        from .routing_usage import human, report

        try:
            execution_path = args.db or default_db_path()
            with closing(Store(execution_path, read_only=True)) as store:
                if args.evidence_db is None:
                    data = report(store, args.run_id, store_path=execution_path)
                else:
                    with closing(Store(args.evidence_db, read_only=True)) as evidence_store:
                        data = report(store, args.run_id, evidence_store=evidence_store,
                                      store_path=execution_path)
        except (OSError, sqlite3.Error, ValueError) as exc:
            print(f"orch routing usage: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
              if args.json else human(data))
        return 0
    if args.routing_cmd == "exploration":
        from .exploration_cli import run

        return run(args)
    if args.routing_cmd == "performance":
        from .performance_shadow import inspect

        args.db = args.db or default_db_path()
        return inspect(args)
    if args.routing_cmd == "topology":
        from .topology_cli import run

        return run(args)
    if args.routing_cmd == "cold-start":
        from .cold_start_cli import run

        return run(args)
    if args.routing_cmd in ("prospective", "promote", "revoke") or (
        args.routing_cmd == "promotion-status" and args.promotion
    ):
        return cmd_prospective(args)
    if args.routing_cmd in ("validate", "evaluate", "promotion-status"):
        return cmd_adaptive_analysis(args)
    if args.routing_cmd == "provider-policy":
        return _cmd_provider_policy(args)
    if args.routing_cmd == "public-validation-check":
        from .live_routing import RoutingUnavailable
        from .public_validation import preflight

        try:
            selected = _validation_selection(args, check=True)
            if selected is None:
                raise ValueError("public validation requires a bundle, an approved digest and test files")
            print(json.dumps(preflight(Config(cwd=args.cwd.resolve(), workspace="shared"), selected), sort_keys=True))
        except (OSError, RoutingUnavailable, ValueError) as exc:
            print(f"orch routing: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.routing_cmd == "capabilities":
        return _cmd_codex_capabilities(args, account_check=account_check)
    if args.routing_cmd == "isolation-check":
        from .execution_preflight import check
        from .isolation import IsolationUnavailable

        try:
            print(json.dumps(check(), sort_keys=True))
        except IsolationUnavailable as exc:
            print(json.dumps({"offline_boundary": "failed", "reason": str(exc),
                              "hardened_subscription": "unqualified"}, sort_keys=True))
            return 2
        return 0
    if args.routing_cmd == "verify":
        from . import codex_rules, registry
        from .live_routing import SANDBOX_TEMP_ROOTS, RoutingUnavailable, verify

        diagnostics = None
        try:
            selection = _provider_selection(args)
            validation = _validation_selection(args)
            profiles = parse_spec(args.agent)
            if len(profiles) != 1:
                raise ValueError("--agent must specify one exact profile")
            profile, = profiles
            scope = args.scope or ("shared-edit" if args.auth == "subscription" else "disposable-read-only")
            if args.codex_execution and (profile.backend != "codex" or scope != "shared-edit"
                                         or args.auth != "subscription"):
                raise ValueError("hardened verification requires Codex shared-edit subscription")
            if args.qualify_runtime is not None and (profile.backend != "codex" or scope != "shared-edit"):
                raise ValueError("--qualify-runtime requires Codex shared-edit verification")
            if profile.backend == "codex":
                if scope == "shared-edit":
                    diagnostics = codex_rules.verification_diagnostics()
                print(json.dumps({"profile": profile.spec, "requested_model": profile.model,
                                  "requested_effort": profile.effort, "authentication": args.auth,
                                  "verification_scope": scope, "expected_invocations": 1,
                                  "api_equivalent_estimate_usd": args.estimate_usd,
                                  "subscription_usage_possible": args.auth == "subscription"}),
                      file=sys.stderr, flush=True)
            if not args.confirm_model_call:
                raise ValueError("--confirm-model-call is required and may incur charges or subscription usage")
            cwd = args.cwd.resolve()
            snapshot, _, _ = registry.selection(args.registry, write_roots=(cwd, *SANDBOX_TEMP_ROOTS))
            cfg = Config(cwd=cwd, workspace="shared")
            if profile.backend == "codex":
                from . import attestations

                options = {"confirm": True, "authentication": args.auth}
                verifier = attestations.verify
                if diagnostics is not None:
                    verifier = attestations.verify_shared
                    options.update(diagnostics=diagnostics, qualify_runtime=args.qualify_runtime,
                                   admit=verification_admit)
                    if args.codex_execution:
                        if validation:
                            from .public_validation import preflight

                            preflight(cfg, validation)
                        options.update(hardened=True, provider_policy=selection, validation=validation)
                outcome = asyncio.run(verifier(cfg, snapshot, profile, args.estimate_usd, **options))
            else:
                if args.auth or args.scope:
                    raise ValueError("--auth and --scope are only supported for Codex verification")
                if args.estimate_usd is None:
                    raise ValueError("--estimate-usd is required for Claude verification")
                ref = asyncio.run(verify(cfg, snapshot, profile, args.estimate_usd))
                outcome = {"attestation": ref, "profile": profile.spec}
        except (RoutingUnavailable, OSError, ValueError) as exc:
            if diagnostics is not None:
                if not diagnostics["reasons"]:
                    reason = str(exc) if isinstance(exc, RoutingUnavailable) else "codex_verification_not_committed"
                    diagnostics["reasons"].append(reason)
                if changes := getattr(exc, "changes", ()):
                    diagnostics["context_changes"] = list(changes)
                print(json.dumps(diagnostics), file=sys.stderr)
            print(f"orch routing: {exc}", file=sys.stderr)
            return 2
        if diagnostics is not None:
            diagnostics["result"] = "verified"
            print(json.dumps(diagnostics), file=sys.stderr)
        print(json.dumps(outcome))
        return 0
    try:
        store = Store(args.db or default_db_path(), read_only=True)
        try:
            decision = store.routing_decision(args.decision_id)
            if decision and ("performance_shadow" in decision or "performance_shadow_sha256" in decision):
                from .performance_shadow import checked_advice

                checked_advice(decision)
            if decision and ("exploration_shadow" in decision or "exploration_shadow_sha256" in decision):
                from .exploration_shadow import checked_advice

                checked_advice(decision)
            if decision and ("exploration_live" in decision or "exploration_live_sha256" in decision):
                from .exploration_live import attribution, checked_assignment

                decision["exploration_outcome"] = attribution(decision, checked_assignment(decision))
        finally:
            store.close()
    except (sqlite3.Error, ValueError, TypeError, LookupError, AttributeError, RecursionError):
        print("orch routing: unable to read or validate saved decision", file=sys.stderr)
        return 2
    if decision is None:
        print(f"orch routing: no decision #{args.decision_id}", file=sys.stderr)
        return 1
    print(json.dumps(decision, indent=2))
    return 0


def _cmd_provider_policy(args: argparse.Namespace) -> int:
    from . import codex_hardened, provider_policy
    from .live_routing import RoutingUnavailable

    runtime = args.runtime_contract or codex_hardened.RUNTIME
    try:
        if args.policy is None:
            if args.approve_provider_policy is not None:
                raise RoutingUnavailable("codex_hardened_provider_policy_missing")
            report = {"status": "no_policy_selected", "required_context": codex_hardened.policy_context(runtime)}
        else:
            policy, status = codex_hardened.inspect_policy(
                provider_policy.Selection(args.policy, args.approve_provider_policy), args.cwd, runtime=runtime)
            report = {"status": status, "sha256": policy.sha256, "policy": json.loads(policy.canonical)}
    except (OSError, RoutingUnavailable, RuntimeError) as exc:
        report = {"status": str(exc) if isinstance(exc, RoutingUnavailable)
                  else "codex_hardened_provider_context_unavailable"}
    print(json.dumps(report, indent=2))
    return 0 if report["status"] in ("approved", "no_policy_selected",
                                    "codex_hardened_provider_policy_approval_missing") else 2


def _cmd_codex_capabilities(args: argparse.Namespace, *, account_check=None) -> int:
    from . import attestations, codex_capability, registry
    from .live_routing import SANDBOX_TEMP_ROOTS, RoutingUnavailable

    try:
        selection = _provider_selection(args)
        validation = _validation_selection(args)
        if args.codex_execution and (args.auth != "subscription" or args.attestation):
            raise ValueError("hardened capability inspection requires --auth subscription without --attestation")
        cfg = Config(cwd=args.cwd.resolve(), workspace="shared")
        profiles = tuple(dict.fromkeys(p for spec in args.agent for p in parse_spec(spec)))
        if any(p.backend != "codex" for p in profiles):
            raise ValueError("capability inspection accepts Codex profiles only")
        if args.attestation:
            report = attestations.show(cfg, args.attestation)
        else:
            snapshot, _, _ = registry.selection(args.registry, write_roots=(cfg.cwd, *SANDBOX_TEMP_ROOTS))
            capability = codex_capability.inspect(cfg)
            invocation = None
            auth_status = None
            context_changes = ()
            if args.auth is not None:
                from .codex_account import resolve
                from .codex_rules import Invocation, project_check

                try:
                    project_check(cfg.cwd, hardened=bool(args.codex_execution))
                    if args.codex_execution:
                        invocation = Invocation.resolve(cfg, capability, args.auth, hardened=True,
                                                        provider_policy=selection, validation=validation)
                    else:
                        invocation = Invocation(capability, resolve(cfg, capability, args.auth))
                    if account_check is not None:
                        account_check(invocation)
                    auth_status = "account_binding_available"
                except RoutingUnavailable as exc:
                    auth_status = str(exc)
                    context_changes = getattr(exc, "changes", ())
            model_fields = ("identity", "api_alias_target", "codex_cli_listed", "codex_cli_efforts")
            published = [{"model": model["model_id"], "version": model["version"],
                          **{field: model["published"].get(field) for field in model_fields}}
                         for model in snapshot.as_dict()["models"] if model["provider"] == "openai"
                         and model.get("published", {}).get("codex_cli_listed")]
            now = time.time()
            report = {**capability.public(), "registry_hash": snapshot.content_hash,
                      "published_models": published,
                      "profiles": [{"profile": p.spec, **attestations.profile_preflight(cfg, snapshot, p, now), **(
                          attestations.shared_compatibility(cfg, snapshot, p, invocation, now)
                          if invocation else {"status": auth_status} if auth_status else
                          attestations.compatibility(cfg, snapshot, p, capability))}
                          for p in profiles]}
            if args.auth:
                report.update(authentication=args.auth, account_binding=auth_status,
                              subscription_quota=None)
                if args.codex_execution:
                    report["codex_execution"] = "hardened"
                    report["provider_policy_sha256"] = invocation.parent.provider_sha256 if invocation else None
                    if validation:
                        report["public_validation"] = (invocation.parent.validation.binding() if invocation else None)
                if context_changes:
                    report["context_changes"] = list(context_changes)
    except (OSError, ValueError, RoutingUnavailable, KeyError, TypeError, RecursionError) as exc:
        if args.attestation:
            print("orch routing: attestation_unverifiable", file=sys.stderr)
        else:
            print(f"orch routing: {exc}", file=sys.stderr)
        return 2
    if args.json or args.attestation:
        print(json.dumps(report, indent=2))
    else:
        print(f"Codex {report['version'] or 'unknown'} · {report['verification_support']}")
        print(f"Authentication {report['authentication']} · {len(report['published_models'])} published listings")
        if args.auth:
            print(f"Account scope {report['account_binding']}")
        for entry in report["profiles"]:
            print(f"{entry['profile']}  {entry['status']}")
    return 0


def cmd_adaptive_analysis(args: argparse.Namespace) -> int:
    from contextlib import ExitStack

    from . import registry
    from .adaptive import LIVE_BLOCKERS, sha256
    from .adaptive_evaluation import evaluate, inspect, save_evaluation

    if args.routing_cmd == "promotion-status":
        print(json.dumps({"live_enabled": False, "promotion_supported": False,
                          "blockers": list(LIVE_BLOCKERS)}, indent=2))
        return 0
    try:
        with ExitStack() as stack:
            def open_read_only(path):
                store = Store(path, read_only=True)
                stack.callback(store.close)
                return store

            catalog = registry.load(args.registry)
            source = open_read_only(args.source_db) if args.source_db else None
            if args.routing_cmd == "validate":
                output = inspect(args.calibration, catalog, source=source)
            else:
                if args.db is None:
                    raise ValueError("--db is required and must point to the evaluation snapshot")
                if not sha256(args.adaptive_protocol):
                    raise ValueError("--adaptive-protocol requires a SHA-256 protocol ID")
                fixed = parse_spec(args.fixed)
                if len(fixed) != 1 or not fixed[0].model or not fixed[0].effort:
                    raise ValueError("--fixed requires exactly one model and effort")
                end = dt.date.fromisoformat(args.until)
                if end.isoformat() != args.until:
                    raise ValueError("--until requires YYYY-MM-DD")
                until = dt.datetime.combine(end, dt.time(), tzinfo=dt.timezone.utc).timestamp()
                output = evaluate(open_read_only(args.db), args.calibration, catalog,
                                  protocol=args.adaptive_protocol, fixed=fixed[0], until=until,
                                  data_kind=args.data_kind, fallback=args.adaptive_fallback, source=source)
                save_evaluation(args.output, output)
                output = {"output": str(args.output), "strata": len(output["strata"]),
                          "evidence_kind": output["evidence_kind"], "live_enabled": False}
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, OverflowError, RecursionError) as exc:
        print(f"orch routing {args.routing_cmd}: {type(exc).__name__}", file=sys.stderr)
        if isinstance(exc, ValueError) and args.routing_cmd == "evaluate":
            print("Check the input window, protocol, artifact and fixed profile.", file=sys.stderr)
        return 2
    print(json.dumps(output, indent=2))
    return 0


def cmd_prospective(args: argparse.Namespace) -> int:
    from . import promotion, prospective, prospective_capture, registry
    from .execution_facts import identifier

    command = args.trial_cmd if args.routing_cmd == "prospective" else args.routing_cmd
    try:
        if command == "show":
            value = prospective.read_json(args.path)
            if value.get("kind") == "prospective_protocol":
                result = prospective.validate_protocol(value)
            elif value.get("kind") == prospective_capture.KIND:
                result = prospective_capture.validate(value)
            else:
                result = prospective.validate_evaluation(value)
        elif command == "readiness":
            result = prospective_capture.readiness(prospective.read_json(args.protocol))
        elif command == "capture":
            protocol = prospective.read_json(args.protocol)
            assignments = prospective.read_json(args.assignments)
            with prospective.open_archive(args.source_db) as source:
                value = prospective_capture.capture(source, protocol, assignments)
            prospective_capture.save(args.output, value)
            result = {key: value[key] for key in ("capture_sha256", "evidence_kind", "coverage")}
        elif command == "promotion-status":
            with promotion.ledger() as records:
                result = records.status(args.promotion)
        elif command == "authorize":
            if not args.acknowledge_estimates:
                raise ValueError("estimated_budget_acknowledgement_required")
            with promotion.ledger(write=True) as records:
                result = promotion.authorize(records, prospective.read_json(args.protocol),
                                             confirmed_protocol=args.confirm_protocol, budget=args.budget_usd,
                                             valid_seconds=args.valid_seconds)
        elif command == "revoke":
            if not args.confirm_revocation:
                raise ValueError("explicit_revocation_required")
            with promotion.ledger(write=True) as records:
                result = records.revoke(args.promotion, args.reason)
        else:
            if command == "promote" and not args.rehearsal:
                raise ValueError("production_evidence_unavailable")
            catalog = registry.load(args.registry)
            with prospective.open_archive(args.source_db) as source:
                bindings = {"calibration": args.calibration, "registry": catalog, "source": source}
                if command == "freeze":
                    value = prospective.freeze(prospective.read_json(args.spec), **bindings)
                    prospective.save(args.output, value)
                    result = {key: value[key] for key in ("protocol_sha256", "evidence_kind")}
                else:
                    protocol = prospective.read_json(args.protocol)
                    observations = prospective.read_json(args.observations)
                    if command == "evaluate":
                        value = prospective.evaluate(protocol, observations, **bindings)
                        prospective.save(args.output, value, evaluation=True)
                        result = {key: value[key] for key in ("evaluation_sha256", "evidence_kind", "gates")}
                    else:
                        with promotion.ledger(write=True) as records:
                            result = promotion.promote(records, protocol, prospective.read_json(args.evaluation),
                                                       observations, **bindings, authorization=args.authorization,
                                                       confirmed_evaluation=args.confirm_evaluation,
                                                       valid_seconds=args.valid_seconds)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, OverflowError, RecursionError) as exc:
        reason = identifier(str(exc)) if type(exc) is ValueError else None
        print(json.dumps({"status": "unavailable", "reason": reason or "invalid_or_unavailable_input"}),
              file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


def _apply(store: Store, run_id: int, force: bool) -> int:
    from .gitutil import git
    from .workspace import apply_result

    run = store.run(run_id)
    if not run or not run["result_branch"]:
        console.print(f"[red]run #{run_id} has no result branch (not a worktree run)[/red]")
        return 1
    m = store.run_metrics(run_id)
    passed = m["final_check_passed"] if m else None
    if passed != 1 and not force:
        why = "had no final checks" if passed is None else "failed its final checks"
        console.print(f"[red]run #{run_id} {why}; not applying (use --force)[/red]")
        return 1
    try:
        apply_result(Path(run["workdir"]), run["result_branch"], run_id)
    except RuntimeError as exc:
        console.print(f"[red]could not apply {run['result_branch']}: {exc}[/red]")
        return 1
    head = git(Path(run["workdir"]), "rev-parse", "--short", "HEAD").strip()
    console.print(f"applied {run['result_branch']} to the current branch ({head})")
    return 0


def cmd_apply(args: argparse.Namespace, store: Store) -> int:
    return _apply(store, args.run_id, args.force)


def _db_path(store: Store) -> Path:
    return Path(store.conn.execute("PRAGMA database_list").fetchone()[2] or ":memory:")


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
    if run["result_branch"]:
        from .gitutil import git

        stat = git(Path(run["workdir"]), "diff", "--stat", run["base_commit"],
                   run["result_branch"], check=False).strip()
        console.print(f"Result branch: {run['result_branch']} (from {run['base_commit'][:8]}); "
                      f"`orch apply {run['id']}` merges it into your current branch",
                      markup=False, highlight=False)
        console.print(stat or "(no changes)", markup=False, highlight=False)

    tasks = Table(title="Tasks")
    for col in ("Key", "Title", "Type", "Status", "Tries", "Depends on", "Depth", "Wall"):
        tasks.add_column(col)
    for t in store.tasks(run["id"]):
        wall = (t["finished_at"] - t["started_at"]) if t["finished_at"] and t["started_at"] else None
        kind = "/".join(x for x in (t["type"], t["difficulty"]) if x) or "-"
        tasks.add_row(t["key"], t["title"], kind, t["status"], str(t["attempts"]), t["depends_on"],
                      str(t["depth"] or "-"), f"{wall:.1f}s" if wall is not None else "-")
    console.print(tasks)

    attempts = Table(title="Agent attempts")
    decision_ids = []
    for col in ("#", "Role", "Task", "Try", "Agent", "Model", "Status", "Wall", "In tok",
                "Out tok", "Cache rd", "Cost", "Reviewer", "Human", "Denied", "Error"):
        attempts.add_column(col)
    for a in store.attempts(run["id"]):
        if "routing_decision_id" in a.keys() and a["routing_decision_id"] is not None:
            decision_ids.append(f"#{a['id']} → #{a['routing_decision_id']}")
        cost = _cost(a["cost_usd"]) + ("~" if a["cost_source"] == "estimated" else "")
        rework = " rework" if a["rework"] else ""
        attempts.add_row(str(a["id"]), a["role"], a["task_key"] or "-",
                         str(a["attempt_no"] or "-"), a["agent"], a["label"] or a["backend"],
                         a["status"], _secs(a["wall_ms"]), f"{a['input_tokens'] or 0:,}",
                         f"{a['output_tokens'] or 0:,}", f"{a['cache_read_tokens'] or 0:,}",
                         cost, _score(a["reviewer_score"]) + rework, _score(a["human_score"]),
                         str(a["permission_denials"] or 0), (a["error"] or "")[:60])
    console.print(attempts)
    if decision_ids:
        rules = json.loads(run["config_json"]).get("router") == "rules"
        prefix = "Live" if rules else "Shadow"
        console.print(f"{prefix} routing decisions (attempt → decision): " + ", ".join(decision_ids))
    abstentions = store.routing_abstentions(run["id"])
    if abstentions:
        console.print("Routing abstentions: " + ", ".join(f"#{decision}" for decision in abstentions))
    checks = store.checks(run["id"])
    if checks:
        ct = Table(title="Checks")
        for col in ("Attempt", "Kind", "Command", "Result", "Wall", "Others running"):
            ct.add_column(col)
        for c in checks:
            ct.add_row(str(c["attempt_id"] or "final"), c["kind"], c["command"],
                       "pass" if c["passed"] else f"fail ({c['exit_code']})", _secs(c["wall_ms"]),
                       str(c["concurrent_attempts"]))
        console.print(ct)
    _print_schedule(store, run["id"])
    if run["final_output"]:
        console.rule("Final output")
        console.print(Markdown(run["final_output"]))
    return 0


def _print_schedule(store: Store, run_id: int) -> None:
    m = store.run_metrics(run_id)
    if not m:
        return
    ratio = lambda x: f"{x:.2f}" if x is not None else "-"
    bottleneck = "-"
    if m["bottleneck_task_id"]:
        t = store.conn.execute(
            "SELECT t.key, a.label FROM tasks t LEFT JOIN attempts a ON a.id = t.accepted_attempt_id"
            " WHERE t.id = ?", (m["bottleneck_task_id"],)).fetchone()
        bottleneck = f"{t['key']} ({t['label'] or '?'})"
    console.rule("Schedule")
    console.print(
        f"wall {_secs(m['wall_ms'])} · plan {_secs(m['plan_ms'])} · review {_secs(m['review_ms'])}"
        f" · checks {_secs(m['check_ms'])}\n"
        f"execution makespan {_secs(m['execution_makespan_ms'])} · "
        f"legacy worker makespan {_secs(m['makespan_ms'])} · busy-time critical path {_secs(m['critical_path_ms'])} · "
        f"legacy composite gap {_secs(m['schedule_overhead_ms'])} · retries {m['retries']} "
        f"({_secs(m['retry_ms'])})\n"
        f"latest-finish critical chain {' → '.join(json.loads(m['critical_chain'] or '[]')) or '-'} · "
        f"largest busy task on that chain {bottleneck}\n"
        f"slots {m['slots']} · execution agent utilization {ratio(m['execution_utilization'])} · average active agents "
        f"{ratio(m['execution_parallelism'])} · dependency average-parallelism bound {ratio(m['max_parallelism'])}\n"
        f"tasks {m['tasks_done']}/{m['tasks']} done · reworks {m['reworks']} · quality "
        f"{_score(m['avg_quality'])} ({m['unscored']} unscored) · cost "
        f"{_cost(m['total_cost'])}{' (partly estimated)' if m['cost_estimated'] else ''} · "
        f"final checks {({1: 'passed', 0: 'FAILED', None: '-'})[m['final_check_passed']]}",
        markup=False, highlight=False)


def _score(s: float | None) -> str:
    return f"{s:.2f}" if s is not None else "-"


def cmd_stats(args: argparse.Namespace, store: Store) -> int:
    if args.by == "type":
        return _stats_by_type(store)
    if args.by == "prediction":
        return _stats_predictions(store)
    if args.by == "mode":
        return _stats_by_mode(store)
    table = Table(title="By model, effort and role" + (f" (run #{args.run})" if args.run else ""))
    for col in ("Profile", "Model id", "Effort", "Role", "Attempts", "Success", "Avg wall",
                "In tok", "Out tok", "Cost", "Avg score"):
        table.add_column(col)
    for r in store.profile_stats(args.run):
        rate = f"{100 * (r['ok'] or 0) / r['n']:.0f}%" if r["n"] else "-"
        score = f"{r['avg_score']:.2f} ({r['n_scored']})" if r["n_scored"] else "-"
        table.add_row(r["label"] or r["backend"], r["model"] or "default", r["effort"] or "default",
                      r["role"], str(r["n"]), rate, _secs(r["avg_ms"]), f"{r['in_tok'] or 0:,}",
                      f"{r['out_tok'] or 0:,}", _cost(r["cost"]), score)
    console.print(table)
    if args.run:
        per_agent = Table(title="By agent")
        for col in ("Agent", "Profile", "Attempts", "OK", "Busy", "In tok", "Out tok", "Cost",
                    "Avg score"):
            per_agent.add_column(col)
        for r in store.agent_stats(args.run):
            per_agent.add_row(r["agent"], r["label"] or "-", str(r["n"]), str(r["ok"] or 0),
                              _secs(r["busy_ms"]), f"{r['in_tok'] or 0:,}",
                              f"{r['out_tok'] or 0:,}", _cost(r["cost"]), _score(r["avg_score"]))
        console.print(per_agent)
    return 0


MIN_BUCKET = 5  # fewer tasks than this: shown dim, not trusted


def _stats_by_type(store: Store) -> int:
    table = Table(title="By task type, difficulty and profile (one row per task, retries included)")
    for col in ("Type", "Difficulty", "Profile", "Effort", "Tasks", "Done", "Avg tries",
                "Avg busy", "Cost", "Quality (n)", "Quality/$", "Quality/min"):
        table.add_column(col)
    for r in store.outcome_stats():
        per_usd = (f"{r['costed_quality'] / r['scored_cost']:.1f}"
                   if r["scored_cost"] and r["costed_quality"] is not None else "-")
        per_min = (f"{r['sum_quality'] / (r['scored_ms'] / 60000):.2f}"
                   if r["scored_ms"] and r["sum_quality"] is not None else "-")
        cost = _cost(r["cost"]) + (f" (+{r['cost_unknown']} unknown)" if r["cost_unknown"] else "")
        unscored = r["n"] - (r["n_scored"] or 0)
        quality = (f"{r['avg_quality']:.2f} ({r['n_scored']})" if r["avg_quality"] is not None
                   else "-") + (f", {unscored} unscored" if unscored else "")
        table.add_row(r["type"] or "?", r["difficulty"] or "?",
                      f"{r['backend'] or '-'} {r['model'] or 'default'}", r["effort"] or "default",
                      str(r["n"]), f"{100 * (r['done_rate'] or 0):.0f}%",
                      f"{r['avg_attempts']:.1f}", _secs(r["avg_busy_ms"]), cost, quality,
                      per_usd, per_min, style="dim" if r["n"] < MIN_BUCKET else None)
    console.print(table)
    console.print(f"Rows with fewer than {MIN_BUCKET} tasks are dim. Quality is the human score "
                  "if given, else the reviewer's; failed tasks count as 0.")
    return 0


def _stats_by_mode(store: Store) -> int:
    import statistics

    groups: dict[str, list] = {}
    for r in store.mode_rows():
        groups.setdefault(r["mode"] or "(before modes)", []).append(r)
    table = Table(title="By run mode (everyday runs; compare modes on a bench for a fair test)")
    for col in ("Mode", "Runs", "Median wall", "Median execution makespan", "Median cost", "Mean quality",
                "Check pass rate", "Mean execution agent utilization"):
        table.add_column(col)
    med = lambda xs: statistics.median(xs) if xs else None
    mean = lambda xs: statistics.mean(xs) if xs else None
    for mode, rows in groups.items():
        col = lambda k: [r[k] for r in rows if r[k] is not None]
        checks = col("final_check_passed")
        table.add_row(mode, str(len(rows)), _secs(med(col("wall_ms"))),
                      _secs(med(col("execution_makespan_ms"))), _cost(med(col("total_cost"))),
                      _score(mean(col("avg_quality"))),
                      f"{100 * sum(checks) / len(checks):.0f}%" if checks else "-",
                      _score(mean(col("execution_utilization"))),
                      style="dim" if len(rows) < MIN_BUCKET else None)
    console.print(table)
    return 0


def _stats_predictions(store: Store) -> int:
    """Median abs(log(actual / predicted)) per profile, task type and prediction source
    (hardcoded, bundled, blended, local): 0 is perfect, 0.69 means off by a factor of 2."""
    import statistics

    from .scheduler import log_error

    groups: dict[tuple, list] = {}
    for r in store.prediction_rows():
        groups.setdefault((r["backend"], r["model"], r["effort"], r["type"],
                           r["pred_source"]), []).append(r)
    table = Table(title="Predicted vs actual (median |log(actual / predicted)|; 0.69 = off by 2x)")
    for col in ("Profile", "Effort", "Type", "Source", "Attempts", "Time error", "Token error",
                "Scheduler agreed"):
        table.add_column(col)
    for (backend, model, effort, kind, source), rows in sorted(groups.items(), key=str):
        med = lambda xs: f"{statistics.median(xs):.2f}" if xs else "-"
        t_err = [e for r in rows if (e := log_error(r["wall_ms"], r["pred_ms"])) is not None]
        k_err = [e for r in rows if (e := log_error(r["tokens"], r["pred_tokens"])) is not None]
        agreed = sum(r["would_pick"] == r["agent"] for r in rows)
        table.add_row(f"{backend} {model or 'default'}", effort or "default", kind or "?",
                      source or "-", str(len(rows)), med(t_err), med(k_err),
                      f"{agreed}/{len(rows)}",
                      style="dim" if len(rows) < MIN_BUCKET else None)
    console.print(table)
    return 0


def cmd_export(args: argparse.Namespace, store: Store) -> int:
    if not args.anonymized:
        console.print("[red]only `orch export --anonymized` exists: rows hold features and "
                      "outcomes, never prompts or code[/red]")
        return 2
    from .export import rows

    out = args.output.open("w") if args.output else sys.stdout
    try:
        n = 0
        for row in rows(store):
            out.write(json.dumps(row) + "\n")
            n += 1
    finally:
        if args.output:
            out.close()
    if args.output:
        console.print(f"{n} attempts written to {args.output}")
    return 0


def cmd_rework(args: argparse.Namespace, store: Store) -> int:
    if not store.set_rework(args.attempt_id, "human", args.note):
        console.print(f"[red]no attempt #{args.attempt_id}[/red]")
        return 1
    console.print(f"attempt #{args.attempt_id} marked for rework")
    return 0


def cmd_exclude(args: argparse.Namespace, store: Store) -> int:
    if not args.undo and not args.reason:
        console.print("[red]--reason is required (or --undo)[/red]")
        return 2
    missing = [i for i in args.attempt_ids
               if not store.set_excluded(i, None if args.undo else args.reason)]
    done = len(args.attempt_ids) - len(missing)
    console.print(f"{done} attempt(s) {'included again' if args.undo else 'excluded'}")
    if missing:
        console.print(f"[red]no attempt #{', #'.join(map(str, missing))}[/red]")
        return 1
    return 0


def cmd_rate(args: argparse.Namespace, store: Store) -> int:
    try:
        found = (store.set_run_human_score(args.attempt_id, args.score, args.note) if args.run
                 else store.set_human_score(args.attempt_id, args.score, args.note))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    if not found:
        console.print(f"[red]no {'run' if args.run else 'attempt'} #{args.attempt_id}[/red]")
        return 1
    console.print(f"{'run' if args.run else 'attempt'} #{args.attempt_id} scored {args.score:.2f}")
    return 0


def cmd_bench(args: argparse.Namespace, store: Store) -> int:
    from .bench import Bench, parse_config, resolve_suite

    try:
        suite_dir = resolve_suite(args.suite)
        configs = [parse_config(c) for c in args.config]
        (grader,) = parse_spec(args.grader)
        planner = parse_spec(args.planner)[0] if args.planner else None
        if args.repeat < 1:
            raise ValueError("--repeat must be at least 1")
        base = Config(planner=planner, max_attempts=args.max_attempts, task_timeout=args.timeout,
                      stall_timeout=args.stall_timeout, permissions=args.permissions,
                      allowed_tools=args.allow_tool, db_path=_db_path(store),
                      max_cost=args.max_cost)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    bench = Bench(store, base, grader,
                  log=lambda line: console.print(line, markup=False, highlight=False),
                  keep=args.keep)
    cases = [c.strip() for c in args.cases.split(",")] if args.cases else None
    try:
        bench_id = asyncio.run(bench.run(suite_dir, configs, args.repeat, cases))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    except UsageLimitError as exc:
        console.print(f"[red]bench stopped: {exc}. Runs graded before this are kept; "
                      "rerun the rest with --cases once the limit resets.[/red]")
        return EXIT_USAGE_LIMIT
    except KeyboardInterrupt:
        console.print("[yellow]cancelled[/yellow]")
        return 130
    args.bench = bench_id
    return cmd_bench_report(args, store)


def cmd_bench_verify(args: argparse.Namespace) -> int:
    """For every case: leak-free setup, hidden checks fail at the start commit and every
    check passes with the reference solution. Exit 1 if any case is unsound."""
    from .bench import load_suite, resolve_suite, verify_case

    try:
        cases = load_suite(resolve_suite(args.suite))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    wanted = set(args.cases.split(",")) if args.cases else None
    bad = 0
    for case in cases:
        if wanted and case.id not in wanted:
            continue
        res = asyncio.run(verify_case(case, args.timeout))
        if res.get("skipped"):
            console.print(f"[dim]-- {case.id}: {res['skipped']}[/dim]")
            continue
        start = " ".join("F" if not c.passed else "." for c in res["start"])
        ref = " ".join("F" if not c.passed else "." for c in res["reference"])
        mark = "[green]ok[/green]" if res["ok"] else "[red]UNSOUND[/red]"
        console.print(f"{mark} {case.id}: start [{start}] reference [{ref}]")
        for c in res["start"]:  # why it fails at the start: should be the assertion
            if not c.passed:
                lines = [ln for ln in c.output_tail.splitlines() if ln.strip()]
                why = [ln for ln in lines if ln.startswith(("FAILED", "ERROR"))] or lines[-1:]
                for ln in why or ["(no output)"]:
                    console.print(f"    start: {ln[:160]}", markup=False)
        for p in res["problems"]:
            console.print(f"    {p}", markup=False)
        bad += not res["ok"]
    return 1 if bad else 0


def cmd_bench_report(args: argparse.Namespace, store: Store) -> int:
    from .bench import load_suite, resolve_suite, summarize

    try:
        suite_dir = resolve_suite(args.suite)
        cases = {c.id: c for c in load_suite(suite_dir)}
    except ValueError:
        suite_dir, cases = None, {}
    suite = suite_dir.name if suite_dir else Path(args.suite).name
    bench = store.bench(suite, args.bench)
    if not bench:
        console.print(f"[red]no bench for suite {suite!r}[/red]")
        return 1
    rows = store.bench_results(bench["id"])
    if not rows:
        console.print(f"[red]bench #{bench['id']} has no results[/red]")
        return 1
    skills = {}
    for r in rows:
        if r["run_id"]:
            skills[r["run_id"]] = {s["skill"] for s in store.skills(r["run_id"])}
    rep = summarize(rows, cases, skills)
    pct = lambda x: f"{100 * x:.0f}%" if x is not None else "-"
    table = Table(title=f"Bench #{bench['id']} · {suite} · orch {(bench['orch_commit'] or '?')[:8]}"
                        f" · prompts {bench['prompts_hash']} · grader {bench['grader_profile']}"
                        f" · cohort {bench['cohort'] or '?'}")
    for col in ("Config", "Runs", "Mean score", "Pass rate", f"pass^{bench['repeats']}",
                "Median wall", "Median cost", "Ungraded"):
        table.add_column(col)
    for c in rep["configs"]:
        table.add_row(c["config"], str(c["runs"]), _score(c["mean_score"]), pct(c["pass_rate"]),
                      pct(c["pass_k"]), _secs(c["median_wall_ms"]), _cost(c["median_cost"]),
                      str(c["ungraded"]))
    console.print(table)
    if rep["flips"]:
        flips = Table(title="Flips (cases whose outcome differs between configs)")
        flips.add_column("Case")
        names = [c["config"] for c in rep["configs"]]
        for n in names:
            flips.add_column(n)
        for f in rep["flips"]:
            cells = []
            for n in names:
                side = f["sides"].get(n)
                cells.append("-" if not side else
                             f"{side['outcome']} " + " ".join(_score(s) for s in side["scores"]))
            flips.add_row(f["case"], *cells)
        console.print(flips)
    else:
        console.print("No flips: every case has the same outcome under every config.")
    for case_id in sorted({r["case_id"] for r in rows}):
        ran = {(r["case_hash"], r["hidden_hash"]) for r in rows if r["case_id"] == case_id}
        now = cases.get(case_id)
        if len(ran) > 1:
            console.print(f"[yellow]{case_id}: this bench graded more than one version of the "
                          f"case: {', '.join(f'{a}/{b}' for a, b in sorted(ran, key=str))}[/yellow]")
        elif now and ran != {(None, None)} and ran != {(now.case_hash, now.hidden_hash)}:
            (a, b), = ran
            console.print(f"[yellow]{case_id} changed since this bench: graded {a}/{b}, the suite "
                          f"now has {now.case_hash}/{now.hidden_hash}[/yellow]")
    for m in rep["missed_skills"]:
        console.print(f"[yellow]{m['case']} · {m['config']} · repeat {m['repeat']} did not load "
                      f"{', '.join(m['skills'])}[/yellow]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
