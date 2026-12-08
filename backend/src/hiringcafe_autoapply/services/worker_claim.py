"""Verify and claim the exact hosted offer; only the dispatcher grants leases."""

import argparse
import json
import re
import secrets
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic, sleep

from ..config import Settings
from ..integrations.google_bridge import DOC, MIMES, connect_bridge
from ..models.application import fingerprint
from ..models.orchestration import OrchestrationRequest
from ..storage.application_repository import ApplicationRepository, QueueError
from ..storage.candidate_repository import CandidateRepository
from .application_catalog import CandidateCatalog, VacancyCatalog
from .application_cli import read_only
from .application_queue import ApplicationQueue
from .bridge import (
    REQUEST_COLUMNS,
    REQUEST_TAB,
    RESPONSE_COLUMNS,
    RESPONSE_TAB,
    check_claim,
    export_slot_key,
)
from .candidate import reject_duplicate_keys
from .native_cv import get_native
from .orchestration import request_status, runner_lock, safe_write
from .worker_selection import eligibility, select_offers

WORKER = "hosted-chatgpt"


@contextmanager
def open_queue(settings):
    with ExitStack() as stack:
        repo = ApplicationRepository(
            stack.enter_context(closing(read_only(settings.application_database_path)))
        )
        vacancies = VacancyCatalog(stack.enter_context(closing(read_only(settings.database_path))))
        candidates = CandidateRepository(
            stack.enter_context(closing(read_only(settings.candidate_database_path)))
        )
        yield ApplicationQueue(
            repo,
            vacancies,
            CandidateCatalog(candidates),
            max_age=timedelta(days=settings.assessment_max_age_days),
        )


def reserved_file(repo, key):
    row = repo.db.execute(
        "SELECT file_id FROM bridge_operations WHERE operation_key=?", (key,)
    ).fetchone()
    if not row or not row[0]:
        raise QueueError("Reserved bridge file is unavailable")
    return row[0]


def doc_url(identifier):
    return f"https://docs.google.com/document/d/{identifier}/edit"


def latest(queue, request_id):
    db = queue.repo.db
    row = db.execute(
        "SELECT payload FROM orchestration_requests WHERE request_id=?", (request_id,)
    ).fetchone()
    if not row or request_status(queue.repo, request_id) != "pending":
        raise QueueError("Request is missing or no longer pending")
    request = OrchestrationRequest.model_validate_json(row[0])
    row = db.execute(
        "SELECT payload,status FROM bridge_dispatches WHERE request_id=? "
        "ORDER BY fence DESC LIMIT 1",
        (request_id,),
    ).fetchone()
    if not row:
        raise QueueError("Dispatch is missing")
    return request, json.loads(row[0]), row[1]


def verify_offer(queue, settings, client, request, dispatch):
    """Cross-check private request row, envelope, local reservations and empty response."""
    client.check()
    client.check_header(REQUEST_TAB, REQUEST_COLUMNS)
    client.check_header(RESPONSE_TAB, RESPONSE_COLUMNS)
    repo = queue.repo
    payload_id = reserved_file(repo, fingerprint(["payload", dispatch["id"]]))
    response_id = reserved_file(repo, fingerprint(["response-slot", dispatch["id"]]))
    if payload_id == response_id or {payload_id, response_id} & client.forbidden:
        raise QueueError("Offer files are not distinct private reservations")
    for identifier in (payload_id, response_id):
        client.private(identifier, DOC, in_folder=True)
    wrapper = json.loads(client.text(payload_id), object_pairs_hook=reject_duplicate_keys)
    if (
        wrapper.get("request") != request.model_dump(mode="json")
        or wrapper.get("dispatch") != dispatch
        or wrapper.get("response_document_url") != doc_url(response_id)
    ):
        raise QueueError("Private offer disagrees with the local request or dispatch")
    expected = [
        1,
        request.request_id,
        request.request_fingerprint,
        request.kind,
        request.application_id,
        request.hiringcafe_id,
        request.created_at.isoformat(),
        doc_url(payload_id),
        fingerprint(wrapper),
        "queued",
        dispatch["id"],
        WORKER,
        dispatch["fence"],
        "",
        dispatch["expires_at"],
    ]
    row = dispatch["row"]
    if client.values(REQUEST_TAB, f"A{row}:O{row}") != [expected]:
        raise QueueError("Published workbook row differs from the exact offer")
    for cells in client.values(RESPONSE_TAB, "A2:M"):
        if len(cells) > 10 and cells[10] == dispatch["id"]:
            raise QueueError("A response row already exists for this dispatch")
    if client.text(response_id).strip():
        raise QueueError("Reserved response is not empty; reconcile rather than overwrite")
    if request.kind == "preparation":
        native = get_native(repo, request.application_id, request.payload["expected_version"] + 1)
        if wrapper.get("bound_native_copy") != native:
            raise QueueError("Offer copy differs from the local reservation")
        copy = native["copy"]["document_id"]
        if copy in client.forbidden or copy in {payload_id, response_id}:
            raise QueueError("Offer identifies a protected or conflicting copy")
        client.private(copy, DOC, in_folder=True)
        if not request.payload.get("export_capture"):
            slots = {
                ext: {
                    "file_id": reserved_file(repo, export_slot_key(dispatch["id"], ext)),
                    "mime_type": mime,
                }
                for ext, mime in MIMES.items()
            }
            if wrapper.get("export_slots") != slots:
                raise QueueError("Offer export slots differ from local reservations")
            identifiers = {item["file_id"] for item in slots.values()}
            if len(identifiers) != len(MIMES) or identifiers & (
                client.forbidden | {payload_id, response_id, copy}
            ):
                raise QueueError("Offer export slots conflict with protected files")
            for item in slots.values():
                client.private(item["file_id"], item["mime_type"], in_folder=True)
    return {
        "request_id": request.request_id,
        "application_id": request.application_id,
        "kind": request.kind,
        "dispatch_id": dispatch["id"],
        "fence": dispatch["fence"],
        "sheet_row": row,
        "payload_document_url": doc_url(payload_id),
        "response_document_url": doc_url(response_id),
        "response_file_id": response_id,
        "expires_at": dispatch["expires_at"],
    }


def eligible_for_capabilities(offers, suitability_only=False):
    # Capability restriction only narrows the existing verified eligibility set.
    return (
        [offer for offer in offers if offer["kind"] == "suitability"]
        if suitability_only
        else offers
    )


def check_offer(
    settings,
    client,
    request_id=None,
    dispatch_id=None,
    *,
    claim=False,
    suitability_only=False,
    durable_cv=False,
):
    if durable_cv and (not request_id or not dispatch_id or suitability_only):
        raise QueueError("Durable CV continuation requires exact preparation IDs")
    with open_queue(settings) as queue:
        offers = eligible_for_capabilities(
            select_offers(queue, settings, WORKER, datetime.now(UTC), durable_cv)["offers"],
            suitability_only,
        )
        if not offers:
            raise QueueError("No eligible offers")
        first = offers[0]
        if durable_cv:
            selected = [
                o
                for o in offers
                if o["kind"] == "preparation"
                and o["request_id"] == request_id
                and o["dispatch_id"] == dispatch_id
            ]
            if len(selected) != 1:
                raise QueueError("Staged CV offer no longer eligible")
            first = selected[0]
        if request_id is not None and (
            first["request_id"] != request_id or first["dispatch_id"] != dispatch_id
        ):
            raise QueueError("Highest-priority eligible offer changed")
        request, dispatch, status = latest(queue, first["request_id"])
        if status != "published" or eligibility(
            queue, settings, request, dispatch, WORKER, datetime.now(UTC)
        ):
            raise QueueError("Offer is no longer eligible")
        verified = verify_offer(queue, settings, client, request, dispatch)
    if not claim:
        return verified | {"status": "offer_verified_not_claimed"}
    # Close the first snapshot. Recheck local state immediately before the only write.
    with open_queue(settings) as queue:
        current, current_dispatch, current_status = latest(queue, request.request_id)
        if (
            current != request
            or current_dispatch != dispatch
            or current_status != "published"
            or eligibility(queue, settings, current, current_dispatch, WORKER, datetime.now(UTC))
        ):
            raise QueueError("Offer changed before claim")
    nonce = secrets.token_hex(32)
    client.private(verified["response_file_id"], DOC, in_folder=True)
    client.payload(verified["response_file_id"], {"dispatch": dispatch, "claim_nonce": nonce})
    signal_bridge(settings, request.request_id, dispatch["id"], "claim")
    return verified | {"status": "claim_written_awaiting_dispatcher", "claim_nonce": nonce}


def signal_bridge(settings, request_id, dispatch_id, kind):
    """Wake hint only; the actual private claim or response remains authoritative."""
    if kind not in {"claim", "response"} or not all(
        isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v) for v in (request_id, dispatch_id)
    ):
        return
    try:
        safe_write(
            settings.orchestration_directory / "worker-bridge-wake" / f"{dispatch_id}-{kind}.json",
            {"request_id": request_id, "dispatch_id": dispatch_id, "kind": kind},
        )
    except (OSError, AttributeError):
        pass  # Periodic dispatcher remains the fallback.


def verify_grant(settings, client, request_id, dispatch_id, nonce):
    with open_queue(settings) as queue:
        request, dispatch, status = latest(queue, request_id)
        if dispatch["id"] != dispatch_id or dispatch["worker"] != WORKER:
            raise QueueError("Claim dispatch changed")
        if dispatch.get("claim_nonce") not in {None, nonce}:
            raise QueueError("Claim nonce changed")
        if datetime.now(UTC) >= datetime.fromisoformat(dispatch["expires_at"]):
            raise QueueError("Offer expired")
        if dispatch.get("claim_nonce") is None or status == "reserved":
            return None
        if status != "published":
            raise QueueError("Grant is not active")
        check_claim(queue.repo, dispatch, request)
        # Recheck eligibility against the unclaimed shape of the original offer.
        original = dispatch | {"claim_nonce": None, "lease_expires_at": dispatch["expires_at"]}
        if eligibility(queue, settings, request, original, WORKER, datetime.now(UTC)):
            raise QueueError("Application eligibility changed before grant use")
        grant_id = reserved_file(queue.repo, fingerprint(["lease-grant-v1", dispatch_id, nonce]))
        if grant_id in client.forbidden:
            raise QueueError("Grant points to a protected file")
        client.private(grant_id, DOC, in_folder=True)
        grant = json.loads(client.text(grant_id), object_pairs_hook=reject_duplicate_keys)
        if grant != {"version": 1, "dispatch": dispatch}:
            raise QueueError("Grant document does not match the dispatcher ledger")
        return {
            "status": "lease_verified",
            "dispatch": dispatch,
            "grant_document_url": doc_url(grant_id),
        }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--claim", action="store_true")
    parser.add_argument("--suitability-only", action="store_true")
    parser.add_argument("--grant", action="store_true")
    parser.add_argument("--request")
    parser.add_argument("--dispatch")
    parser.add_argument("--nonce")
    parser.add_argument("--wait-seconds", type=int, default=0, choices=range(0, 361))
    args = parser.parse_args()
    if args.claim and args.grant:
        parser.error("Choose claim or grant")
    if (args.claim or args.grant) and not (
        args.request
        and args.dispatch
        and re.fullmatch("[a-f0-9]{64}", args.request)
        and re.fullmatch("[a-f0-9]{64}", args.dispatch)
    ):
        parser.error("Exact request and dispatch IDs are required")
    if args.grant and not (args.nonce and re.fullmatch("[a-f0-9]{64}", args.nonce)):
        parser.error("Exact nonce required")
    settings = Settings()
    with connect_bridge(settings) as client:
        if args.grant:
            deadline = monotonic() + args.wait_seconds
            while True:
                result = verify_grant(settings, client, args.request, args.dispatch, args.nonce)
                if result is not None or monotonic() >= deadline:
                    break
                sleep(min(5, max(0, deadline - monotonic())))
            print(json.dumps(result or {"status": "awaiting_dispatcher"}))
        elif args.claim:
            with runner_lock(settings.orchestration_directory / "worker-claim"):
                print(
                    json.dumps(
                        check_offer(
                            settings,
                            client,
                            args.request,
                            args.dispatch,
                            claim=True,
                            suitability_only=args.suitability_only,
                        )
                    )
                )
        else:
            print(
                json.dumps(
                    check_offer(
                        settings,
                        client,
                        args.request,
                        args.dispatch,
                        suitability_only=args.suitability_only,
                    )
                )
            )


if __name__ == "__main__":
    main()
