"""Greenhouse public feeds: trust only a locally verified employer-board anchor."""

import argparse
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import requests

from ..config import Settings
from ..storage.application_repository import QueueError
from .application_browser import Destination, latest_observation, vacancy_identity
from .ashby_recovery import MAX_JOBS, fetch, norm
from .destination_recovery import recover, recovery_plan
from .worker_claim import open_queue


@dataclass(frozen=True)
class Board:
    employer: str
    slug: str
    anchor_application: int
    anchor_posting: int


# Allego's exact public application was previously verified by the local browser.
# Its separate careers site currently returns 403; do not bypass it.
BOARDS = {"allego": Board("Allego", "allego", 1, 4516796009)}


def posting_url(board, identifier):
    return f"https://job-boards.greenhouse.io/{board.slug}/jobs/{identifier}"


def verify_anchor(queue, board, stamp):
    view = queue.view(queue.repo.get(board.anchor_application))
    job = view["vacancy"]
    observation = latest_observation(queue.repo, board.anchor_application)
    if not job or norm(job.employer) != norm(board.employer) or not observation:
        raise QueueError("Employer board anchor unavailable")
    try:
        observed = datetime.fromisoformat(observation["observed_at"])
        fresh = timedelta(0) <= stamp - observed <= timedelta(days=1)
    except (KeyError, ValueError, TypeError):
        fresh = False
    if not (
        fresh
        and observation.get("vacancy_fingerprint") == vacancy_identity(job)
        and observation.get("hiringcafe_id") == job.hiringcafe_id
        and observation.get("destination") == posting_url(board, board.anchor_posting)
        and observation.get("platform") == "greenhouse"
        and observation.get("availability") == "open"
        and observation.get("form_accessible") is True
        and observation.get("title_matches") is True
        and observation.get("employer_matches") is True
    ):
        raise QueueError("Employer board anchor is stale or unverified")
    return job


def location_matches(job, location):
    local, public = norm(job.location), norm(location)
    uk = re.compile(r"\b(?:uk|united kingdom|england|scotland|wales|northern ireland)\b")
    if not uk.search(local) or not uk.search(public):
        return False
    if job.working_arrangement == "remote":
        return bool(re.search(r"\bremote\b", public))
    if job.working_arrangement == "hybrid":
        return all(re.search(r"\blondon\b", x) for x in (local, public)) and bool(
            re.search(r"\bhybrid\b", public)
        )
    return False


def board_brand_matches(board, published):
    legal, brand = norm(board.employer), norm(published)
    return legal == brand or (
        bool(brand) and legal == brand + " plc" and board.slug.casefold() == brand.replace(" ", "")
    )


def candidate_for(job, board, anchor, feed):
    if norm(job.employer) != norm(board.employer):
        raise QueueError("Employer does not match registered board")
    rows = feed.get("jobs") if isinstance(feed, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_JOBS:
        raise QueueError("Invalid or oversized public board feed")
    anchors = [
        row for row in rows if isinstance(row, dict) and row.get("id") == board.anchor_posting
    ]
    if len(anchors) != 1 or not (
        board_brand_matches(board, anchors[0].get("company_name"))
        and norm(anchors[0].get("title")) == norm(anchor.title)
        and anchors[0].get("absolute_url") == posting_url(board, board.anchor_posting)
    ):
        raise QueueError("Live board does not confirm verified anchor")
    if not isinstance(job.posted_at, datetime) or job.posted_at.utcoffset() is None:
        return None
    matches = []
    for row in rows:
        if not isinstance(row, dict) or norm(row.get("title")) != norm(job.title):
            continue
        if not board_brand_matches(board, row.get("company_name")):
            continue
        location = row.get("location")
        if not isinstance(location, dict):
            continue
        # The verified anchor already identifies this exact posting. Some feeds
        # shorten its location to the city and omit the working arrangement.
        anchored_city = (
            row.get("id") == board.anchor_posting
            and norm(location.get("name")) == "london"
            and re.search(r"\blondon\b", norm(job.location))
            and re.search(r"\b(?:uk|united kingdom|england)\b", norm(job.location))
        )
        if anchored_city or location_matches(job, location.get("name")):
            matches.append(row)
    if len(matches) != 1:
        return None
    row = matches[0]
    try:
        # updated_at is NOT a publication date.
        if datetime.fromisoformat(row["first_published"]) != job.posted_at:
            return None
        identifier = row["id"]
        if type(identifier) is not int or identifier <= 0:
            return None
    except (ValueError, KeyError, TypeError):
        return None
    if job.requisition_verified and row.get("requisition_id") != job.employer_requisition_id:
        return None
    url = row.get("absolute_url")
    if url != posting_url(board, identifier):
        return None
    return Destination(
        hiringcafe_id=job.hiringcafe_id,
        url=url,
        reference=url,
        source="employer_job_board",
        redirect_hosts=[],
    )


def lookup(queue, job, *, get=fetch, stamp=None):
    board = BOARDS.get(norm(job.employer))
    if board is None:
        return {"status": "board_not_registered"}
    anchor = verify_anchor(queue, board, stamp or datetime.now(UTC))
    try:
        feed = json.loads(
            get(f"https://boards-api.greenhouse.io/v1/boards/{board.slug}/jobs?content=true")
        )
    except requests.RequestException as exc:
        return {"status": "provider_unavailable", "reason": type(exc).__name__}
    candidate = candidate_for(job, board, anchor, feed)
    if candidate is None:
        return {"status": "no_exact_public_match"}
    return {"status": "exact_public_candidate", "destination": candidate.model_dump(mode="json")}


def run(settings, app_id, *, stage=False):
    with open_queue(settings) as queue:
        if stage:
            offers = recovery_plan(queue, settings.orchestration_directory, 100000)["offers"]
            if not any(o["application_id"] == app_id for o in offers):
                return {"status": "not_in_destination_backlog", "application_id": app_id}
        job = queue.view(queue.repo.get(app_id))["vacancy"]
        result = lookup(queue, job)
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
