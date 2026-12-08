"""Learn employer-board mappings only from positive local browser observations."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from ..storage.application_repository import QueueError
from . import ashby_recovery, greenhouse_recovery, lever_recovery
from .application_browser import latest_observation, public_host, vacancy_identity
from .ashby_recovery import MAX_JOBS, Board, fetch, norm


@dataclass(frozen=True)
class Anchor:
    employer: str
    provider: str
    slug: str
    posting: str
    application_id: int
    title: str


def parse_destination(url):
    try:
        host = public_host(url)
        parsed = urlsplit(url)
        if parsed.query or parsed.fragment:
            return None
        if host == "job-boards.greenhouse.io":
            match = re.fullmatch(r"/([a-zA-Z0-9_-]{1,100})/jobs/([1-9][0-9]{0,18})", parsed.path)
            if match:
                return "greenhouse", *match.groups()
        elif host in {"jobs.ashbyhq.com", "jobs.lever.co"}:
            provider = "ashby" if host == "jobs.ashbyhq.com" else "lever"
            suffix = "application" if provider == "ashby" else "apply"
            match = re.fullmatch(
                rf"/([a-zA-Z0-9_-]{{1,100}})/([0-9a-f-]{{36}})(?:/{suffix})?", parsed.path
            )
            if match and str(UUID(match[2])) == match[2]:
                return provider, *match.groups()
    except (ValueError, TypeError, AttributeError):
        pass
    return None


def anchor_for(job, app_id, observation, stamp):
    if not job or not observation:
        return None
    try:
        observed = datetime.fromisoformat(observation["observed_at"])
        if not timedelta(0) <= stamp - observed <= timedelta(days=1):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    if not (
        observation.get("vacancy_fingerprint") == vacancy_identity(job)
        and observation.get("hiringcafe_id") == job.hiringcafe_id
        and observation.get("title_matches") is True
        and observation.get("employer_matches") is True
        and observation.get("form_accessible") is True
        and observation.get("availability") == "open"
        and observation.get("authentication") == "not_observed"
        and observation.get("requisition") != "differs"
        and job.employer
        and job.title
    ):
        return None
    parsed = parse_destination(observation.get("destination"))
    if not parsed or observation.get("platform") != parsed[0]:
        return None
    provider, slug, posting = parsed
    return Anchor(job.employer, provider, slug, posting, app_id, job.title)


def registry(queue, stamp=None):
    stamp = stamp or datetime.now(UTC)
    anchors = {}
    conflicts = set()
    for view in queue.queue():
        job = view["vacancy"]
        app_id = view["application"].id
        if not job or not job.employer:
            continue
        anchor = anchor_for(job, app_id, latest_observation(queue.repo, app_id), stamp)
        if anchor is None:
            continue
        key = norm(anchor.employer)
        previous = anchors.get(key)
        if previous and (previous.provider, previous.slug) != (anchor.provider, anchor.slug):
            conflicts.add(key)
        elif previous is None or app_id < previous.application_id:
            anchors[key] = anchor
    for key in conflicts:
        anchors.pop(key, None)
    return anchors, conflicts


def anchored_lookup(job, anchor, *, get=fetch):
    if norm(job.employer) != norm(anchor.employer):
        raise QueueError("Employer does not match local board anchor")
    # Recheck the local proof against a current provider listing before using
    # that employer's feed. Only fixed provider domains and validated slugs.
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", anchor.slug):
        raise QueueError("Invalid anchored board slug")
    if anchor.provider == "greenhouse":
        identifier = int(anchor.posting)
        board = greenhouse_recovery.Board(
            anchor.employer, anchor.slug, anchor.application_id, identifier
        )
        feed = json.loads(
            get(f"https://boards-api.greenhouse.io/v1/boards/{anchor.slug}/jobs?content=true")
        )
        result = greenhouse_recovery.candidate_for(job, board, anchor, feed)
    elif anchor.provider in {"ashby", "lever"}:
        board = Board(anchor.employer, "", anchor.slug)
        if anchor.provider == "ashby":
            feed = json.loads(get(f"https://api.ashbyhq.com/posting-api/job-board/{anchor.slug}"))
            rows = feed.get("jobs") if isinstance(feed, dict) else None
            key, refkey = "title", "jobUrl"
            base = f"https://jobs.ashbyhq.com/{anchor.slug}/{anchor.posting}"
        else:
            rows = json.loads(get(f"https://api.lever.co/v0/postings/{anchor.slug}?mode=json"))
            key, refkey = "text", "hostedUrl"
            base = f"https://jobs.lever.co/{anchor.slug}/{anchor.posting}"
        if not isinstance(rows, list) or len(rows) > MAX_JOBS:
            raise QueueError("Invalid or oversized public board feed")
        matches = [row for row in rows if isinstance(row, dict) and row.get("id") == anchor.posting]
        if len(matches) != 1 or not (
            norm(matches[0].get(key)) == norm(anchor.title)
            and matches[0].get(refkey) == base
            and (anchor.provider != "ashby" or matches[0].get("isListed") is True)
        ):
            raise QueueError("Live feed does not confirm local employer anchor")
        if anchor.provider == "ashby":
            result = ashby_recovery.candidate_from_feed(job, board, {"jobs": rows})
        else:
            result = lever_recovery.candidate_from_feed(job, board, rows)
    else:
        raise QueueError("Unknown anchored provider")
    if result is None:
        return {"status": "no_exact_public_match"}
    return {"status": "exact_public_candidate", "destination": result.model_dump(mode="json")}
