"""Conservative recovery from explicitly verified public Lever boards."""

import argparse
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

import requests

from ..config import Settings
from ..storage.application_repository import QueueError
from .application_browser import Destination, public_host
from .ashby_recovery import MAX_JOBS, Board, CareersPage, fetch, norm
from .destination_recovery import recover, recovery_plan
from .worker_claim import open_queue

# Employer ownership was observed through an actual official careers anchor.
BOARDS = {
    "pigment": Board("Pigment", "https://www.pigment.com/careers", "pigment"),
}


def board_link(url, board):
    try:
        return public_host(url) == "jobs.lever.co" and urlsplit(url).path.split("/")[1:2] == [
            board.slug
        ]
    except (ValueError, TypeError, AttributeError):
        return False


def verify_owner(job, board, page_text):
    if norm(job.employer) != norm(board.employer):
        raise QueueError("Employer does not match the verified board")
    page = CareersPage()
    page.feed(page_text)
    if not any(board_link(link, board) for link in page.links):
        raise QueueError("Official careers page no longer links the verified board")


def candidate_for(job, board, page_text, rows):
    verify_owner(job, board, page_text)
    return candidate_from_feed(job, board, rows)


def candidate_from_feed(job, board, rows):
    if norm(job.employer) != norm(board.employer):
        raise QueueError("Employer does not match the verified board")
    if not isinstance(rows, list) or len(rows) > MAX_JOBS:
        raise QueueError("Invalid or oversized public board feed")
    if (
        not isinstance(job.posted_at, datetime)
        or job.posted_at.utcoffset() is None
        or not re.search(r"\blondon\b", norm(job.location))
        or job.working_arrangement != "hybrid"
    ):
        return None
    # Provider-createdAt is not proof of the publication date. Require the
    # exact recorded instant as extra identity evidence, not date inference.
    title_matches = [
        row for row in rows if isinstance(row, dict) and norm(row.get("text")) == norm(job.title)
    ]
    matches = []
    for row in title_matches:
        categories = row.get("categories")
        if not isinstance(categories, dict):
            continue
        if (
            not re.search(r"\blondon\b", norm(categories.get("location")))
            or norm(row.get("workplaceType")) != "hybrid"
        ):
            continue
        matches.append(row)
    if len(matches) != 1:
        return None
    row = matches[0]
    try:
        created = row["createdAt"]
        if type(created) is not int:
            return None
        instant = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=created)
        if instant != job.posted_at:
            return None
        identifier = str(UUID(row["id"]))
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None
    if row["id"] != identifier:
        return None
    if job.requisition_verified and job.employer_requisition_id != identifier:
        return None
    reference, application = row.get("hostedUrl"), row.get("applyUrl")
    base = f"https://jobs.lever.co/{board.slug}/{identifier}"
    if reference != base or application != base + "/apply":
        return None
    return Destination(
        hiringcafe_id=job.hiringcafe_id,
        url=application,
        reference=reference,
        source="employer_job_board",
        redirect_hosts=[],
    )


def lookup(job, *, get=fetch):
    board = BOARDS.get(norm(job.employer))
    if board is None:
        return {"status": "board_not_registered"}
    try:
        page = get(board.careers)
        verify_owner(job, board, page)
        rows = json.loads(get(f"https://api.lever.co/v0/postings/{board.slug}?mode=json"))
        candidate = candidate_for(job, board, page, rows)
    except requests.RequestException as exc:
        # No retries, no fallback to a guessed URL, and no closed inference.
        return {"status": "provider_unavailable", "reason": type(exc).__name__}
    if candidate is None:
        return {"status": "no_exact_public_match"}
    return {"status": "exact_public_candidate", "destination": candidate.model_dump(mode="json")}


def run(settings, app_id, *, stage=False):
    with open_queue(settings) as queue:
        offer = next(
            (
                item
                for item in recovery_plan(queue, settings.orchestration_directory, 100000)["offers"]
                if item["application_id"] == app_id
            ),
            None,
        )
        if offer is None:
            return {"status": "not_in_destination_backlog", "application_id": app_id}
        job = queue.view(queue.repo.get(app_id))["vacancy"]
    result = lookup(job)
    if stage and result["status"] == "exact_public_candidate":
        return recover(settings, app_id, Destination.model_validate(result["destination"]))
    return result | {"application_id": app_id}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--application", required=True, type=int)
    parser.add_argument("--stage", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(Settings(), args.application, stage=args.stage)))


if __name__ == "__main__":
    main()
