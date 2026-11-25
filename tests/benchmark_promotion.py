"""Measure the synthetic promotion, rank, admission and persistence paths."""

import json
import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from benchmark_adaptive import timing
from test_adaptive_router import END, observe, write_artifact
from test_prospective_routing import freeze_trial, observations_for, run_trial, spec_for

from orch.adaptive import load_frozen, rank
from orch.admission import (
    BudgetState,
    CostEvidence,
    RequiredReserves,
    evaluate_budget_admission,
)
from orch.promotion import _Ledger
from orch.router import encode, replay_ranking
from orch.store import Store


def benchmark(root, cases):
    package = write_artifact(root)
    snapshot, _, _, calibration, _ = package
    protocol = freeze_trial(package, spec_for(package, cases))
    evidence = observations_for(package, protocol)
    frozen = load_frozen(calibration, snapshot)
    assert frozen.status == "adaptive_supported"
    decision = observe(package)
    rule_ranking = replay_ranking(decision["candidates"], decision["policy"])
    payload = encode(decision)
    quote = CostEvidence(.5, "estimate", "operator_verified_profile_quote", "fixture", "fixture")
    reserves = RequiredReserves("required", (quote,))
    budget = BudgetState(10, 2, 1, active_reservations_bounded=True)
    ledger_dir = root / "ledger"
    ledger_dir.mkdir(mode=0o700)
    fd = os.open(ledger_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        ledger = _Ledger(fd, os.getuid())
        active = ledger.approve(protocol, purpose="synthetic_evaluation_authorization",
                                valid_seconds=1000, now=END + 31)["promotion_id"]
        approval = timing(lambda: ledger.status(active, now=END + 32), 51)
        ledger.revoke(active, "fixture_revocation", now=END + 33)
        revoked = timing(lambda: ledger.status(active, now=END + 34), 51)
        with closing(Store(root / "routing.db")) as store:
            run = store.create_run("synthetic", "", {})

            def persist():
                store.start_attempt(run, None, "worker", "fixture", "claude", decision_json=payload)

            return {
                "families": cases, "runs": len(evidence["runs"]),
                "validation_and_full_reproduction": timing(lambda: run_trial(package, protocol, evidence), 7),
                "promotion_status": approval, "revoked_status": revoked,
                "rank_two": timing(lambda: rank(decision["candidates"], decision["policy"]["adaptive"], rule_ranking), 51),
                "one_admission_with_review": timing(lambda: evaluate_budget_admission(budget, quote, reserves), 51),
                "decision_and_attempt_commit": timing(persist, 51),
            }
    finally:
        os.close(fd)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="orch-synthetic-promotion-") as temp:
        for size in (8, 64):
            directory = Path(temp) / str(size)
            directory.mkdir()
            print(json.dumps(benchmark(directory, size)), flush=True)
