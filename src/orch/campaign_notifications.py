"""Send low-detail ntfy events at most once per persisted event identity."""

import os
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import campaign_runner as runner
from .calibration import digest
from .evidence_archive import sealed, verify
from .requested_evidence import require

EVENTS = {
    "campaign_completed": "Benchmark campaign completed",
    "campaign_interrupted": "Benchmark campaign interrupted",
    "approval_expired": "Benchmark campaign approval expired",
    "budget_exhausted": "Benchmark campaign budget exhausted",
    "ingestion_completed": "Benchmark evidence ingestion completed",
    "ingestion_conflict": "Benchmark evidence needs review",
    "profiles_updated": "Benchmark performance profiles updated",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def send(endpoint, message):
    url = urlsplit(endpoint)
    require(url.scheme == "https" and url.hostname and url.username is None and url.password is None
            and url.path not in ("", "/") and not url.query and not url.fragment, "invalid ntfy endpoint")
    request = Request(endpoint, data=message.encode(), method="POST", headers={"Content-Type": "text/plain"})
    with build_opener(NoRedirect()).open(request, timeout=5) as response:
        require(200 <= response.status < 300, "ntfy did not acknowledge delivery")


def notify(directory, endpoint_digest, campaign, kind, evidence):
    event = sealed({"kind": kind, "campaign": campaign, "evidence": evidence})
    key = event["sha256"]
    claim = directory / f"{key}.claim.json"
    result = directory / f"{key}.result.json"
    if not endpoint_digest:
        return
    if claim.exists():
        require(runner.load(claim) == event, "notification claim differs from persisted event")
        return
    endpoint = os.environ.get("ORCH_CAMPAIGN_NTFY_URL")
    if not endpoint or digest(endpoint) != endpoint_digest:
        return
    # An interrupted or ambiguous HTTP send is never replayed automatically.
    runner.publish(claim, event)
    try:
        send(endpoint, EVENTS[kind])
    except (OSError, ValueError):
        state = "failed_or_uncertain"
    else:
        state = "sent"
    runner.publish(result, sealed({"event": key, "status": state}))


def status(directory):
    records = []
    for path in sorted(directory.glob("*.claim.json")):
        event = runner.load(path)
        verify(event)
        require(path.name == f"{event['sha256']}.claim.json" and event["kind"] in EVENTS, "invalid notification event")
        result = path.with_name(f"{event['sha256']}.result.json")
        outcome = "delivery_uncertain"
        if result.exists():
            row = runner.load(result)
            verify(row)
            require(row["event"] == event["sha256"] and row["status"] in ("sent", "failed_or_uncertain"),
                    "notification result does not match event")
            outcome = row["status"]
        records.append({"event": event["sha256"], "kind": event["kind"], "status": outcome})
    return records
