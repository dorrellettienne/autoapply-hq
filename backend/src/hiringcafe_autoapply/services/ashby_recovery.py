"""Read-only Ashby feed discovery for explicitly verified employer boards."""

import argparse
import json
import re
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from uuid import UUID

import requests

from ..config import Settings
from ..storage.application_repository import QueueError
from .application_browser import Destination, public_host
from .destination_recovery import recover, recovery_plan
from .worker_claim import open_queue


@dataclass(frozen=True)
class Board:
    employer: str
    careers: str
    slug: str
    london_alias: str | None = None
    london_evidence: str | None = None
    embedded_feed: bool = False


# Public employer careers pages have directly linked these exact board slugs.
# Never infer a slug from a company name. Reverify the link on every lookup.
BOARDS = {
    "nous": Board(
        "Nous",
        "https://www.nous.co/careers",
        "nous",
        "Nous HQ",
        "proper office in London",
    ),
    "coderabbit": Board(
        "CodeRabbit",
        "https://www.coderabbit.ai/careers",
        "coderabbit",
    ),
    "abound": Board(
        "Abound",
        "https://www.getabound.com/company/careers/open-roles",
        "abound",
        embedded_feed=True,
    ),
    "immersive labs": Board(
        "Immersive Labs",
        "https://www.immersivelabs.com/company/careers",
        "immersivelabs",
    ),
}
MAX_BYTES = 8 * 1024 * 1024
MAX_JOBS = 1000


class CareersPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.parts = []
        self.scripts = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs).get("href") or "")
        if tag == "script" and not dict(attrs).get("src"):
            self.in_script = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        self.parts.append(data)
        if self.in_script:
            self.scripts.append(data)


def norm(text):
    return " ".join(text.casefold().split()) if isinstance(text, str) else ""


def fetch(url):
    # Only fixed URLs from the public board mapping are requested by lookup.
    public_host(url)
    with requests.Session() as session:
        session.trust_env = False
        with session.get(url, timeout=(5, 15), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise QueueError(f"Public employer endpoint HTTP {response.status_code}")
            data = bytearray()
            for block in response.iter_content(65536):
                data.extend(block)
                if len(data) > MAX_BYTES:
                    raise QueueError("Public employer response exceeds size budget")
            return data.decode(response.encoding or "utf-8", errors="replace")


def board_path(url, board):
    try:
        parsed = urlsplit(url)
        return public_host(url) == "jobs.ashbyhq.com" and parsed.path.split("/")[1:2] == [
            board.slug
        ]
    except (ValueError, TypeError, AttributeError):
        return False


def owns_board(page, board):
    if any(board_path(link, board) for link in page.links):
        return True
    if not board.embedded_feed:
        return False
    # Match the exact observed public fetch call in an inline script.
    # Never execute the script or use a URL extracted from arbitrary prose.
    endpoint = re.escape(f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}")
    pattern = r"\bfetch\s*\(\s*(['\"])" + endpoint + r"(?:\?includeCompensation=true)?\1\s*\)"
    return any(re.search(pattern, script) for script in page.scripts)


def uk_remote_location(value):
    return norm(value) in {
        "uk",
        "united kingdom",
        "uk remote",
        "united kingdom remote",
        "remote uk",
        "remote united kingdom",
        "remote (uk)",
        "remote (united kingdom)",
        "remote - uk",
        "remote - united kingdom",
        "uk - remote",
        "united kingdom - remote",
        "remote (uk only)",
        "remote - uk only",
        "uk only",
        "united kingdom only",
    }


def candidate_for(job, board, page_text, feed):
    if norm(job.employer) != norm(board.employer):
        raise QueueError("Employer does not match the verified board")
    page = CareersPage()
    page.feed(page_text)
    if not owns_board(page, board):
        raise QueueError("Official careers page no longer links the verified board")
    return candidate_from_feed(job, board, feed, page_parts=page.parts)


def candidate_from_feed(job, board, feed, *, page_parts=()):
    if norm(job.employer) != norm(board.employer):
        raise QueueError("Employer does not match the verified board")
    rows = feed.get("jobs") if isinstance(feed, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_JOBS:
        raise QueueError("Invalid or oversized public board feed")
    # Exact publication instants and explicit London hybrid or UK remote only.
    hybrid = job.working_arrangement == "hybrid" and bool(
        re.search(r"\blondon\b", norm(job.location))
    )
    remote = job.working_arrangement == "remote" and uk_remote_location(job.location)
    if (
        not isinstance(job.posted_at, datetime)
        or job.posted_at.utcoffset() is None
        or not (hybrid or remote)
    ):
        return None
    matches = [
        row
        for row in rows
        if isinstance(row, dict)
        and row.get("isListed") is True
        and norm(row.get("title")) == norm(job.title)
    ]
    if len(matches) != 1:
        return None
    row = matches[0]
    try:
        if datetime.fromisoformat(row["publishedAt"]) != job.posted_at:
            return None
        identifier = str(UUID(row["id"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if row["id"] != identifier or norm(row.get("workplaceType")) != job.working_arrangement:
        return None
    if job.requisition_verified and job.employer_requisition_id != identifier:
        return None
    loc = norm(row.get("location"))
    alias_ok = (
        board.london_alias is not None
        and board.london_evidence is not None
        and loc == norm(board.london_alias)
        and norm(board.london_evidence) in norm(" ".join(page_parts))
    )
    if hybrid and not (re.search(r"\blondon\b", loc) or alias_ok):
        return None
    if remote and not uk_remote_location(loc):
        return None
    # Validate actual provider-returned URLs; never construct a destination
    # in place of a missing or mismatched provider URL.
    reference, application = row.get("jobUrl"), row.get("applyUrl")
    base = f"https://jobs.ashbyhq.com/{board.slug}/{identifier}"
    if reference != base or application != base + "/application":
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
    page = get(board.careers)
    # Fail before fetching the provider if official employer ownership is not confirmed.
    parser = CareersPage()
    parser.feed(page)
    if not owns_board(parser, board):
        raise QueueError("Official careers page no longer links the verified board")
    feed = json.loads(get(f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}"))
    candidate = candidate_for(job, board, page, feed)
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
