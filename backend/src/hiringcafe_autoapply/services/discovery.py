import logging
import re
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from ..integrations.hiringcafe import HiringCafeProvider, ProviderError, request
from ..models.job import Job, Source, parse_vacancy
from ..models.search import DiscoveryReport
from ..storage.job_repository import JobRepository

logger = logging.getLogger(__name__)

FAMILIES = {
    "software": r"software|back[ -]?end|front[ -]?end|full[ -]?stack|developer|programmer",
    "data": r"data (?:analy\w+|engineer\w*|scien\w+)|analytics|business intelligence",
    "ai": r"ai|machine learning|ml engineer|artificial intelligence",
    "automation": r"automation|rpa|robotic process",
    "qa": r"qa|quality assurance|software test\w+|test engineer|sdet",
    "infrastructure": (
        r"it support|service desk|cloud|infrastructure|devops|site reliability|"
        r"(?:systems?|network) (?:administrator|engineer)|help ?desk"
    ),
    "cybersecurity": (
        r"cyber ?security|information security|threat intelligence|soc analyst|infosec"
    ),
    "implementation": r"technical support|implementation|application support",
    "systems": r"business systems?|systems analyst|technical operations|platform operations",
    "graduate": (
        r"(?:technical|technology|digital|it) (?:graduate|apprentice\w*)|"
        r"(?:graduate|apprentice\w*) (?:technology|digital|it)"
    ),
}
EXCLUDED = (
    r"\b(?:sales|account executive|business development|administrative|administrator|"
    r"office manager|coordinat\w+)\b"
)
UK = r"\b(?:uk|united kingdom|great britain|england|scotland|wales|northern ireland)\b"


def classify(
    job: Job, *, now: datetime, timezone: ZoneInfo, salary_floor=29000, arrangements=None
) -> Job:
    title = (job.title or "").casefold()
    family = next(
        (name for name, pattern in FAMILIES.items() if re.search(rf"\b(?:{pattern})\b", title)),
        None,
    )
    # Explicitly technical coordinators and system administrators remain eligible.
    if re.search(EXCLUDED, title) and (
        not family or re.search(r"\b(?:sales|account executive|business development)\b", title)
    ):
        family = None
    location = (job.location or "").casefold()
    hybrid = job.working_arrangement == "hybrid" and bool(re.search(r"\blondon\b", location))
    remote = job.working_arrangement == "remote" and bool(re.search(UK, location))
    status = "excluded"
    if family and (hybrid or remote) and job.availability != "closed" and (
        arrangements is None or job.working_arrangement in arrangements
    ):
        status = "secondary"
        posted = job.posted_at
        recent = isinstance(posted, datetime) and now - timedelta(hours=24) <= posted <= now
        if isinstance(posted, date) and not isinstance(posted, datetime):
            recent = posted == now.astimezone(timezone).date()
        undisclosed = job.salary_minimum is None and job.salary_maximum is None
        known_floor = job.salary_minimum if job.salary_minimum is not None else job.salary_maximum
        qualifies = (
            (job.currency or "").upper() == "GBP"
            and job.salary_frequency in {"year", "yearly", "annual", "annually", "per year"}
            and known_floor is not None
            and known_floor >= salary_floor
        )
        if recent and (undisclosed or qualifies):
            status = "priority"
    return job.model_copy(
        update={"job_family": family or job.job_family, "processing_status": status}
    )


def collect(
    provider: HiringCafeProvider,
    source: Source,
    query: str,
    report: DiscoveryReport,
) -> Iterator[Job]:
    cursor = None
    seen = {None}
    while True:
        try:
            page = request(
                lambda timeout, current=cursor: provider.page(
                    source, query, current, timeout=timeout
                )
            )
            if (page.source, page.query, page.cursor) != (source, query, cursor):
                raise ProviderError("Provider returned an unexpected page")
        except ProviderError:
            report.incomplete.append(f"{source}/{query}: page unavailable")
            return
        for row in page.jobs:
            try:
                if not isinstance(row, dict):
                    report.invalid_rows += 1
                    report.incomplete.append(f"{source}/{query}: invalid vacancy")
                    continue
                job = parse_vacancy(row, source)
                if source == "detail" and job.hiringcafe_id != query:
                    report.invalid_rows += 1
                    report.incomplete.append(f"{source}/{query}: wrong vacancy ID")
                    continue
                yield job
            except ValidationError:
                report.invalid_rows += 1
                report.incomplete.append(f"{source}/{query}: invalid vacancy")
        cursor = page.next_cursor
        if cursor is None:
            if not page.complete:
                report.incomplete.append(f"{source}/{query}: full coverage unconfirmed")
            return
        if cursor in seen:
            report.incomplete.append(f"{source}/{query}: repeated cursor")
            return
        seen.add(cursor)


def discover(
    provider: HiringCafeProvider, repository: JobRepository, timezone: ZoneInfo, *,
    salary_floor=29000, arrangements=None
) -> DiscoveryReport:
    report = DiscoveryReport(counts={}, incomplete=[])
    classification = partial(classify, now=datetime.now(UTC), timezone=timezone,
                             salary_floor=salary_floor, arrangements=arrangements)
    public = [
        f"{family}/{scope}" for family in FAMILIES for scope in ("london-hybrid", "uk-remote")
    ]
    saved_queries = provider.queries("saved_search")
    try:
        saved_queries.extend(
            search.name
            for search in request(lambda timeout: provider.saved_searches(timeout=timeout))
        )
    except ProviderError:
        report.incomplete.append("saved_search: directory unavailable")
    plans: dict[Source, list[str]] = {
        "public": public,
        "saved_search": list(dict.fromkeys(saved_queries)),
        "saved_job": provider.queries("saved_job"),
        "talent_agent": provider.queries("talent_agent"),
        "detail": provider.queries("detail"),
    }
    encountered = set()
    for source, queries in plans.items():
        if not queries and source != "detail":
            report.incomplete.append(f"{source}: no result pages supplied")
        for query in queries:
            for job in collect(provider, source, query, report):
                try:
                    repository.upsert(job, query, classification)
                    encountered.add(job.hiringcafe_id)
                except ValidationError:
                    report.invalid_rows += 1
                    report.incomplete.append(f"{source}/{query}: incompatible vacancy update")
    jobs = {job.hiringcafe_id: job for key in encountered if (job := repository.get(key))}
    report.jobs = sorted(jobs.values(), key=lambda job: job.hiringcafe_id)
    report.counts = dict(Counter(job.processing_status for job in report.jobs))
    report.incomplete = list(dict.fromkeys(report.incomplete))
    logger.info(
        "Discovery stored %d unique vacancies; %d coverage notices",
        len(report.jobs),
        len(report.incomplete),
    )
    return report
