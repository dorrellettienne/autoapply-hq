"""Verify exact known public ATS postings before trying private application forms."""

import json
import re
from urllib.parse import urlsplit

import requests

from ..models.application import fingerprint
from ..storage.application_repository import QueueError
from .application_browser import platform_for, public_host, redacted_url
from .ashby_recovery import BOARDS, MAX_JOBS, fetch, norm


def initial_observation(candidate):
    url = str(candidate.url)
    return {
        "destination": redacted_url(url),
        "destination_fingerprint": fingerprint(url),
        "platform": platform_for(public_host(url)),
        "http_status": None,
        "availability": "unknown",
        "form_accessible": False,
        "authentication": "unknown",
        "title_matches": False,
        "employer_matches": False,
        "requisition": "unverified",
        "observed_requisition_ids": [],
        "fields": [],
        "native_submission_forms": [],
        "visited": [],
        "browser_blockers": ["application_form_unverified"],
    }


def ashby_candidate(job, candidate, *, get):
    parsed = urlsplit(str(candidate.url))
    match = re.fullmatch(r"/([A-Za-z0-9_-]+)/([0-9a-f-]{36})(?:/application)?", parsed.path)
    if parsed.hostname != "jobs.ashbyhq.com" or parsed.query or parsed.fragment or not match:
        return None
    slug, identifier = match.groups()
    registered = BOARDS.get(norm(job.employer))
    if slug != re.sub(r"[^a-z0-9]", "", norm(job.employer)) and not (
        registered and registered.slug == slug
    ):
        return None
    endpoint = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    feed = json.loads(get(endpoint))
    rows = feed.get("jobs") if isinstance(feed, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_JOBS:
        raise QueueError("Invalid or oversized public board feed")
    matches = [row for row in rows if isinstance(row, dict) and row.get("id") == identifier]
    if len(matches) != 1:
        return None
    row = matches[0]
    if (
        row.get("isListed") is not True
        or norm(row.get("title")) != norm(job.title)
        or str(candidate.url) not in {row.get("jobUrl"), row.get("applyUrl")}
        or row.get("jobUrl") != f"https://jobs.ashbyhq.com/{slug}/{identifier}"
        or row.get("applyUrl") != row["jobUrl"] + "/application"
        or job.requisition_verified
        and job.employer_requisition_id != identifier
    ):
        return None
    arrangement = norm(row.get("workplaceType"))
    if arrangement in {"onsite", "hybrid", "remote"} and arrangement != job.working_arrangement:
        return None
    if "london" in norm(job.location) and "london" not in norm(row.get("location")):
        return None
    return row["jobUrl"], endpoint, identifier, row


def verify(job, candidate, *, get=None):
    """Public API evidence never asserts form access, candidate consent or submission readiness."""
    get = get or fetch
    seed = initial_observation(candidate)
    try:
        if seed["platform"] == "workday":
            from .workday_recovery import resolve_candidate

            confirmed, endpoint, metadata = resolve_candidate(job, candidate, get=get)
            if not confirmed:
                return None
            url = str(confirmed.url)
            requisition = metadata["jobPostingInfo"]["jobReqId"]
            source = "workday_public_api"
        elif seed["platform"] == "ashby":
            confirmed = ashby_candidate(job, candidate, get=get)
            if not confirmed:
                return None
            url, endpoint, requisition, metadata = confirmed
            source = "ashby_public_api"
        else:
            return None
    except (QueueError, requests.RequestException, ValueError, KeyError, TypeError) as exc:
        if "HTTP 429" in str(exc):
            return seed | {
                "http_status": 429,
                "browser_blockers": ["employer_access_restricted", "application_form_unverified"],
                "public_metadata_rate_limited": True,
            }
        return None
    return seed | {
        "destination": redacted_url(url),
        "destination_fingerprint": fingerprint(url),
        "http_status": 200,
        "availability": "open",
        "title_matches": True,
        "employer_matches": True,
        "public_listing_verified": True,
        "public_listing_source": source,
        "public_listing_api_url": endpoint,
        "public_listing_fingerprint": fingerprint(metadata),
        "observed_requisition_ids": [requisition],
        "requisition": "matches" if job.requisition_verified else "unverified",
        # These are metadata requests, not browser navigation or private form visits.
        "visited": [endpoint],
    }
