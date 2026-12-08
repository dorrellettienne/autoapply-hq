"""Bounded public Workday vacancy discovery; never authenticates or writes application data."""

import json
import re
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

from ..storage.application_repository import QueueError
from .application_browser import Destination
from .ashby_recovery import fetch, norm

# Public, employer-branded Workday site verified from Wiley's official posting
# and live hiringOrganization metadata. Never derive a tenant from employer name.
BOARDS = {
    "wiley": ("wiley.wd1.myworkdayjobs.com", "wiley", "wiley_careers"),
    # Observed official Leidos careers Apply handoff; not inferred from its name.
    "leidos": ("leidos.wd5.myworkdayjobs.com", "leidos", "External"),
}


def request_search(url, body):
    with requests.Session() as session:
        session.trust_env = False
        with session.post(
            url, json=body, timeout=(5, 15), allow_redirects=False, stream=True
        ) as response:
            if response.status_code != 200:
                raise QueueError(f"Public employer endpoint HTTP {response.status_code}")
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 2_000_000:
                    raise QueueError("Public Workday response exceeds size budget")
            return json.loads(data)


def verified_detail(job, board, row, info, *, exact=False):
    host, tenant, site = board
    if not isinstance(info, dict) or not isinstance(row, dict):
        return None
    posting = info.get("jobPostingInfo")
    org = info.get("hiringOrganization")
    if not isinstance(posting, dict) or not isinstance(org, dict):
        return None
    path = row.get("externalPath")
    if not isinstance(path, str) or not re.fullmatch(
        r"/job/(?:[A-Za-z0-9_%.-]+/)*[A-Za-z0-9_%.-]+", path
    ):
        return None
    if any(x in {".", ".."} or re.search(r"%2e|%2f|%5c", x, re.I) for x in path.split("/")):
        return None
    url = f"https://{host}/{site}{path}"
    if exact:
        # Preserve the provider-returned canonical URL. Workday site names may
        # differ in case; the posting path must still match byte-for-byte.
        canonical = posting.get("externalUrl")
        if not isinstance(canonical, str):
            return None
        parsed = urlsplit(canonical)
        parts = parsed.path.split("/", 2)
        if (
            parsed.scheme != "https" or parsed.hostname != host
            or parsed.username or parsed.password or parsed.port not in {None, 443}
            or parsed.query or parsed.fragment or len(parts) != 3
            or parts[1].casefold() != site.casefold() or "/" + parts[2] != path
        ):
            return None
        url = canonical
    requisition = posting.get("jobReqId")
    if not (
        norm(row.get("title")) == norm(job.title) == norm(posting.get("title"))
        and posting.get("externalUrl") == url
        and isinstance(requisition, str)
        and requisition in row.get("bulletFields", [])
        and re.fullmatch(r"[A-Za-z0-9_-]{3,60}", requisition)
        and (not job.requisition_verified or requisition == job.employer_requisition_id)
        and posting.get("posted") is True
        and posting.get("canApply") is True
        and re.search(r"\b" + re.escape(norm(job.employer)) + r"\b", norm(org.get("name")))
        and (
            exact or (
                isinstance(job.posted_at, datetime)
                and job.posted_at.utcoffset() is not None
                and posting.get("startDate")
                == job.posted_at.astimezone(ZoneInfo("Europe/London")).date().isoformat()
            )
        )
    ):
        return None
    country = posting.get("country")
    if not isinstance(country, dict) or norm(country.get("descriptor")) != "united kingdom":
        return None
    local = norm(job.location)
    places = [posting.get("location"), *(posting.get("additionalLocations") or [])]
    if not re.search(r"\b(?:uk|united kingdom|england|london|oxford)\b", local):
        return None
    arrangement = posting.get("remoteType")
    if not arrangement and re.match(r"^remote(?:,|\s)", posting.get("location") or "", re.I):
        arrangement = "remote"
    arrangement = norm(arrangement)
    if not exact and arrangement != norm(job.working_arrangement):
        return None
    if exact and arrangement in {"remote", "hybrid", "onsite"} and (
        arrangement != norm(job.working_arrangement)
    ):
        return None
    if exact and job.working_arrangement == "remote" and arrangement != "remote":
        return None
    if job.working_arrangement == "hybrid":
        if not ("london" in local and any("london" in norm(p) for p in places)):
            return None
    elif job.working_arrangement != "remote":
        return None
    return Destination(
        hiringcafe_id=job.hiringcafe_id, url=url, reference=url, source="employer_job_board"
    )


def lookup(job, *, search=request_search, get=fetch):
    board = BOARDS.get(norm(job.employer))
    if not board:
        return {"status": "board_not_registered"}
    host, tenant, site = board
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    feed = search(
        base + "/jobs", {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": job.title}
    )
    rows = feed.get("jobPostings") if isinstance(feed, dict) else None
    total = feed.get("total") if isinstance(feed, dict) else None
    if not isinstance(rows, list) or len(rows) > 20 or type(total) is not int or total > len(rows):
        return {"status": "no_exact_public_match"}
    matching = [r for r in rows if isinstance(r, dict) and norm(r.get("title")) == norm(job.title)]
    if len(matching) != 1:
        return {"status": "no_exact_public_match"}
    row = matching[0]
    path = row.get("externalPath")
    if (
        not isinstance(path, str)
        or not re.fullmatch(r"/job/(?:[A-Za-z0-9_%.-]+/)*[A-Za-z0-9_%.-]+", path)
        or any(x in {".", ".."} or re.search(r"%2e|%2f|%5c", x, re.I) for x in path.split("/"))
    ):
        return {"status": "no_exact_public_match"}
    info = json.loads(get(base + path))
    candidate = verified_detail(job, board, row, info)
    if not candidate:
        return {"status": "no_exact_public_match"}
    return {"status": "exact_public_candidate", "destination": candidate.model_dump(mode="json")}


def candidate_board(candidate):
    """Read a public Workday tenant/site from an evidenced URL, never an employer name."""
    parsed = urlsplit(str(candidate.url))
    host = parsed.hostname or ""
    tenant = re.fullmatch(r"([a-z0-9-]+)\.wd[0-9]+\.myworkdayjobs\.com", host)
    site = re.match(r"^/([A-Za-z0-9_-]+)/job/", parsed.path)
    if parsed.scheme != "https" or parsed.query or parsed.fragment or not tenant or not site:
        return None
    if parsed.username or parsed.password or parsed.port not in {None, 443}:
        return None
    return host, tenant[1], site[1]


def resolve_candidate(job, candidate, *, get=fetch):
    """Resolve an evidenced posting using exact identity, retaining provider canonical casing."""
    board = BOARDS.get(norm(job.employer)) or candidate_board(candidate)
    if not board:
        return None, None, None
    host, tenant, site = board
    parsed = urlsplit(str(candidate.url))
    prefix = f"/{site}"
    if (
        parsed.hostname != host
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith(prefix + "/job/")
    ):
        return None, None, None
    path = parsed.path[len(prefix) :]
    if not re.fullmatch(r"/job/(?:[A-Za-z0-9_%.-]+/)*[A-Za-z0-9_%.-]+", path) or any(
        x in {".", ".."} or re.search(r"%2e|%2f|%5c", x, re.I) for x in path.split("/")
    ):
        return None, None, None
    endpoint = f"https://{host}/wday/cxs/{tenant}/{site}{path}"
    info = json.loads(get(endpoint))
    posting = info.get("jobPostingInfo", {})
    if not isinstance(posting, dict):
        return None, None, None
    row = {
        "externalPath": path,
        "title": posting.get("title"),
        "bulletFields": [posting.get("jobReqId")],
    }
    confirmed = verified_detail(job, board, row, info, exact=True)
    return confirmed, endpoint, info


def confirm_candidate(job, candidate, *, get=fetch):
    """Validate a known posting independently of optional discovery metadata."""
    return bool(resolve_candidate(job, candidate, get=get)[0])



def public_observation(job, candidate, result):
    """Verify public vacancy availability without claiming access to private forms."""
    if (
        result.get("platform") != "workday"
        or result.get("availability") == "closed"
        or not confirm_candidate(job, candidate)
    ):
        return result
    return result | {
        "availability": "open",
        "title_matches": True,
        "employer_matches": True,
        "public_listing_verified": True,
        "browser_blockers": [
            reason for reason in result.get("browser_blockers", [])
            if reason not in {"application_availability_unverified", "vacancy_identity_unverified"}
        ],
    }
