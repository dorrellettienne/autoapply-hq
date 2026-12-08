"""Read-only backlog for public employer destination recovery.

Possible duplicate listings are review hints, not identity merges.
"""

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser

from ..config import Settings
from ..models.application import State, fingerprint
from ..storage.application_repository import QueueError
from .application_browser import Destination, inspect_browser, public_host
from .application_queue import STOP, SUBMISSION
from .freshness import rank as freshness_rank
from .hq import protected
from .hq_scope import employer_allowed
from .orchestration import inspection_target, read_json, runner_lock, safe_write
from .worker_claim import open_queue

BOARD_HOSTS = {"hiringcafe.com", "www.hiringcafe.com"}
VERIFICATION_VERSION = 2


def duplicate_key(job):
    if not all((job.employer, job.title, job.location, job.posted_at, job.description)):
        return None
    return fingerprint(
        [
            job.employer.casefold().strip(),
            job.title.casefold().strip(),
            job.location.casefold().strip(),
            str(job.posted_at),
            job.description.strip(),
        ]
    )


def recovery_identity(job):
    key = duplicate_key(job)
    if key is None:
        # A provider may omit a posting date. Bind recovery to the actual
        # stored vacancy instead of treating optional metadata as identity.
        from .vacancy_content import description_has_role_content

        if not all(
            (job.hiringcafe_id, job.employer, job.title)
        ) or not description_has_role_content(job.description):
            return None
        key = fingerprint(
            [
                job.employer.casefold().strip(),
                job.title.casefold().strip(),
                (job.location or "").casefold().strip(),
                str(job.posted_at) if job.posted_at else None,
                job.description.strip(),
            ]
        )
    return fingerprint(
        [
            key,
            job.hiringcafe_id,
            getattr(job, "working_arrangement", None),
            getattr(job, "employer_requisition_id", None),
            getattr(job, "requisition_verified", False),
        ]
    )


def employer_url(value):
    if not value:
        return None
    try:
        host = public_host(str(value))
    except ValueError:
        return None
    if host in BOARD_HOSTS:
        return None
    return str(value)


# Explicit labels in the original employer description only. A candidate
# requisition is a search hint, never a verified local identity or an URL.
REQUISITION_LABEL = re.compile(
    r"(?im)(?:^|(?<=\s))(?:job\s+(?:id|requisition\s+id)|requisition\s+(?:id|number)|"
    r"req\s+id|job\s+reference)\s*:\s*([A-Z0-9][A-Z0-9_-]{3,39})"
    r"(?=\s*$|[ \t]*[\r\n]|\s+(?:date posted|company name|location|profession|"
    r"job schedule|work arrangement)\s*:)"
)


def requisition_hint(job):
    if getattr(job, "requisition_verified", False) and getattr(
        job, "employer_requisition_id", None
    ):
        return {"value": job.employer_requisition_id, "source": "verified_local"}
    matches = {
        value
        for value in REQUISITION_LABEL.findall(job.description or "")
        if any(c.isdigit() for c in value)
    }
    if len(matches) == 1:
        return {"value": next(iter(matches)), "source": "provider_description_unverified"}
    return None


def selected_applications(queue):
    db = getattr(getattr(queue, "repo", None), "db", None)
    if db is None:
        return set()
    selected = {
        row[0]
        for row in db.execute(
            "SELECT DISTINCT application_id FROM application_events "
            "WHERE action='private_preparation_interest'"
        )
    }
    if hasattr(queue.repo, "list_applications"):
        selected.update(app.id for app in queue.repo.list_applications() if app.materials_version)
    return selected


def recovery_plan(
    queue,
    directory,
    limit=8,
    *,
    include_candidate_pending=False,
    selected_ids=(),
    include_existing=False,
    include_observed=False,
    views=None,
):
    selected_ids = set(selected_ids) or selected_applications(queue)
    views = list(views) if views is not None else queue.queue()
    selected_ids |= {
        v["application"].id for v in views if getattr(v["application"], "materials_version", None)
    }
    groups = defaultdict(list)
    for view in views:
        app, job = view["application"], view["vacancy"]
        if job is None or protected(job.employer) or not employer_allowed(job.employer):
            continue
        key = duplicate_key(job)
        if key:
            groups[key].append(app.id)
    duplicate_groups = [sorted(ids) for ids in groups.values() if len(ids) > 1]
    ambiguous = {i for ids in duplicate_groups for i in ids}
    counts = Counter()
    offers = []
    ranks = {}
    for view in views:
        app, job = view["application"], view["vacancy"]
        if job is None or protected(job.employer) or not employer_allowed(job.employer):
            continue
        if (
            app.state in STOP | SUBMISSION
            or job.availability == "closed"
            or app.history_status in {"previously_submitted", "submission_unverified"}
        ):
            counts["inactive"] += 1
            continue
        if app.id in ambiguous or set(view["issues"]) & {
            "identity_collision",
            "history_duplicate_review",
        }:
            counts["identity_review"] += 1
            continue
        attempts_path = directory / "destination-attempts" / f"{app.id}.json"
        if not include_candidate_pending and attempts_path.is_file():
            attempt = read_json(attempts_path)
            if (
                attempt.get("hiringcafe_id") == job.hiringcafe_id
                and attempt.get("employer") == job.employer
                and attempt.get("title") == job.title
                and (
                    attempt.get("status") == "manual_review_required"
                    or attempt.get("failed_attempts", 0) >= 3
                )
            ):
                counts["manual_review_required"] += 1
                continue
        if view.get("employer_availability") and not include_observed:
            counts["current_employer_observation"] += 1
            continue
        if not include_candidate_pending and candidate_status(directory, app.id).get("status") in {
            "pending",
            "checking",
        }:
            counts["candidate_link_pending"] += 1
            continue
        if not include_existing and (directory / "destinations" / f"{app.id}.json").exists():
            counts["existing_handoff"] += 1
            continue
        if not include_existing and inspection_target(queue, directory, app, job) is not None:
            counts["existing_inspection_target"] += 1
            continue
        if not (job.description or "").strip():
            counts["missing_description"] += 1
            continue
        if not job.hiringcafe_url:
            counts["missing_board_url"] += 1
            continue
        counts["missing_employer_destination"] += 1
        ranks[app.id] = freshness_rank(job, getattr(queue, "now", None))
        offers.append(
            {
                "application_id": app.id,
                "hiringcafe_id": job.hiringcafe_id,
                "employer": job.employer,
                "title": job.title,
                "location": job.location,
                "hiringcafe_url": str(job.hiringcafe_url),
                "public_application_url_hint": employer_url(job.application_url),
                "requisition_hint": requisition_hint(job),
                "score": view["effective_score"],
                "freshness_rank": ranks[app.id],
                "manual_priority": app.manual_priority or 0,
            }
        )

    def last_attempt(offer):
        path = directory / "destination-attempts" / f"{offer['application_id']}.json"
        if not path.exists():
            return ""
        record = read_json(path)
        if record.get("hiringcafe_id") != offer["hiringcafe_id"]:
            return ""
        return record.get("attempted_at", "")

    offers.sort(
        key=lambda offer: (
            offer["application_id"] not in selected_ids,
            last_attempt(offer),
            ranks[offer["application_id"]],
            -offer["manual_priority"],
        )
    )
    return {
        "counts": dict(counts),
        "potential_duplicate_groups": sorted(duplicate_groups),
        "offers": offers[:limit],
        "status": "read_only_recovery_plan",
    }


def attempt_record(directory, offer, status, *, strategy="research"):
    path = directory / "destination-attempts" / f"{offer['application_id']}.json"
    previous = read_json(path) if path.exists() else {}
    same_vacancy = all(
        previous.get(key) == offer.get(key) for key in ("hiringcafe_id", "employer", "title")
    )
    stamp = datetime.now(UTC).isoformat()
    research_at = previous.get("research_attempted_at")
    if previous.get("strategy", "research") == "research":
        research_at = previous.get("attempted_at", research_at)
    if strategy == "research":
        research_at = stamp
    safe_write(
        path,
        {
            **previous,
            "hiringcafe_id": offer["hiringcafe_id"],
            "employer": offer["employer"],
            "title": offer["title"],
            "attempted_at": stamp,
            "status": status,
            "strategy": strategy,
            "research_attempted_at": research_at,
            "failed_attempts": (
                0 if status == "verified_handoff_staged"
                else (previous.get("failed_attempts", 0) if same_vacancy else 0) + 1
            ),
        },
    )


def recover(
    settings,
    app_id,
    candidate=None,
    *,
    expected_identity=None,
    candidate_handoff=False,
    strategy="research",
):
    directory = settings.orchestration_directory
    with runner_lock(directory / "destination-recovery"):
        with open_queue(settings) as queue:
            offers = recovery_plan(
                queue,
                directory,
                limit=100000,
                include_candidate_pending=candidate_handoff,
                include_existing=True,
            )["offers"]
            offer = next((o for o in offers if o["application_id"] == app_id), None)
            if not offer:
                raise QueueError("Application is not in the eligible destination backlog")
            if candidate is None:
                attempt_record(directory, offer, "no_verified_destination", strategy=strategy)
                return {"status": "no_verified_destination", "application_id": app_id}
            if candidate.hiringcafe_id != offer["hiringcafe_id"]:
                raise QueueError("Destination candidate belongs to another vacancy")
            if not employer_url(candidate.url):
                raise QueueError("A HiringCafe URL is not an employer destination or reference")
            job = queue.view(queue.repo.get(app_id))["vacancy"]
            cooldown = directory / "destination-attempts" / f"{app_id}.json"
            if cooldown.exists():
                blocked = read_json(cooldown)
                if (
                    blocked.get("rate_limited_until")
                    and public_host(str(candidate.url)) == blocked.get("rate_limited_host")
                    and datetime.now(UTC) < datetime.fromisoformat(blocked["rate_limited_until"])
                ):
                    raise QueueError("Employer rate limit cooldown is still active")
            reference_ok = employer_url(candidate.reference) or (
                candidate.source == "hiringcafe"
                and str(candidate.reference) == str(job.hiringcafe_url)
            )
            if not employer_url(candidate.url) or not reference_ok:
                raise QueueError("A HiringCafe URL is not an employer destination or reference")
            if expected_identity is not None and recovery_identity(job) != expected_identity:
                raise QueueError("Vacancy changed since employer feed lookup")
        # No DB or candidate data is written to the employer. Reuse the existing
        # isolated, bounded, read-only browser and require positive identity evidence.
        from .public_posting import verify as verify_public

        result = verify_public(job, candidate)
        if result is None:
            result = inspect_browser(job, candidate, headless=True)
        elif result.get("public_listing_verified") and not result.get("form_accessible"):
            # Public ATS metadata proves the vacancy, not the application form.
            # Inspect the Apply route separately so sign-in gates stop at manual
            # review even when the public listing itself is verified open.
            form_result = inspect_browser(job, candidate, headless=True)
            for key in (
                "title_matches",
                "employer_matches",
                "form_accessible",
                "authentication",
                "fields",
                "native_submission_forms",
                "browser_blockers",
                "visited",
                "blocked_redirects",
            ):
                if key in form_result:
                    result[key] = form_result[key]
            if form_result.get("availability") == "closed":
                result["availability"] = "closed"
            if form_result.get("form_accessible") and form_result.get("destination"):
                result["destination"] = form_result["destination"]
                result["destination_fingerprint"] = form_result.get(
                    "destination_fingerprint"
                )
        form_verified = bool(
            result.get("title_matches")
            and result.get("employer_matches")
            and result.get("requisition") != "differs"
            and result.get("availability") == "open"
            and result.get("form_accessible")
            and result.get("authentication") == "not_observed"
        )
        status = "verified_handoff_staged"
        if not form_verified:
            if "manual_authentication_required" in result.get("browser_blockers", []):
                status = "manual_review_required"
            elif result.get("availability") == "closed":
                status = "employer_verification_inconclusive"
            elif result.get("public_listing_verified"):
                status = "public_listing_verified_form_pending"
            else:
                status = "employer_verification_inconclusive"
            if status != "public_listing_verified_form_pending":
                attempt_record(directory, offer, status, strategy=strategy)
                if result.get("http_status") == 429:
                    saved = read_json(cooldown)
                    safe_write(cooldown, saved | {
                        "rate_limited_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
                        "rate_limited_host": public_host(str(candidate.url)),
                    })
                response = {
                    "status": status,
                    "application_id": app_id,
                }
                return response | ({"observation": result} if candidate_handoff else {})
        with open_queue(settings) as queue:
            current = next(
                (
                    o
                    for o in recovery_plan(
                        queue,
                        directory,
                        limit=100000,
                        include_candidate_pending=candidate_handoff,
                        include_existing=True,
                    )["offers"]
                    if o["application_id"] == app_id
                ),
                None,
            )
            if current is None or current["hiringcafe_id"] != offer["hiringcafe_id"]:
                raise QueueError("Vacancy changed while verifying destination")
            current_job = queue.view(queue.repo.get(app_id))["vacancy"]
            if recovery_identity(current_job) != recovery_identity(job):
                raise QueueError("Vacancy details changed while verifying destination")
        if result.get("public_listing_verified") and result["destination"] != str(candidate.url):
            candidate = Destination.model_validate(
                candidate.model_dump(mode="json")
                | {
                    "url": result["destination"],
                    "listing_url": result.get("listing_destination")
                    or candidate.listing_url
                    or str(candidate.url),
                }
            )
        path = directory / "destinations" / f"{app_id}.json"
        if path.exists():
            previous = Destination.model_validate(read_json(path))
            if previous != candidate:
                history = directory / "destination-attempts" / f"{app_id}.json"
                saved = read_json(history) if history.exists() else {}
                prior = saved.get("previous_destinations", [])
                value = previous.model_dump(mode="json")
                if value not in prior:
                    prior.append(value)
                safe_write(history, saved | {"previous_destinations": prior})
        safe_write(path, candidate.model_dump(mode="json"))
        attempt_record(directory, offer, status, strategy=strategy)
        safe_write(
            directory / "worker-bridge-wake" / f"destination-{app_id}.json",
            {
                "kind": "verified_destination",
                "application_id": app_id,
                "at": datetime.now(UTC).isoformat(),
            },
        )
        response = {"status": status, "application_id": app_id}
        if candidate_handoff:
            response["observation"] = result
        return response


def candidate_path(directory, app_id):
    return directory / "candidate-destinations" / f"{app_id}.json"


def candidate_status(directory, app_id):
    path = candidate_path(directory, app_id)
    return read_json(path) if path.is_file() else {}


def stage_candidate(queue, settings, app_id, url, *, source="employer_careers", reference=None):
    """Candidate supplies only a public navigation target, not verification."""
    from .bridge import active_policy_row, interest_ids

    app = queue.repo.get(app_id)
    job = queue.view(app)["vacancy"]
    if (
        not job
        or not employer_allowed(job.employer)
        or app.id not in interest_ids(queue.repo, active_policy_row(queue.repo))
        and not app.materials_version
    ):
        raise QueueError("Choose Interested before providing an employer link")
    return _queue_public_link(queue, settings, app_id, url, source=source, reference=reference)


def stage_recheck(queue, settings, app_id):
    """Queue a fresh inspection of the evidenced route, never assert verification."""
    from .application_browser import latest_observation
    from .local_hq import active_claim
    from .orchestration import inspection_retry_at

    directory = settings.orchestration_directory
    app = queue.repo.get(app_id)
    job = queue.view(app)["vacancy"]
    offers = recovery_plan(
        queue, directory, 100000, include_candidate_pending=True,
        include_existing=True, include_observed=True,
    )["offers"]
    if not any(o["application_id"] == app_id for o in offers) or active_claim(queue, app_id):
        raise QueueError("This application is not eligible for an employer recheck")
    target = inspection_target(queue, directory, app, job, respect_cooldown=False)
    prior = candidate_status(directory, app_id)
    if (
        target is None and prior.get("identity") == recovery_identity(job)
        and prior.get("candidate")
    ):
        target = Destination.model_validate(prior["candidate"])
        if target.hiringcafe_id != app.hiringcafe_id or not employer_url(str(target.url)):
            raise QueueError("Stored employer link no longer matches this vacancy")
    if target is None:
        raise QueueError("Provide an employer vacancy link before requesting a recheck")
    now = datetime.now(UTC)
    observation = latest_observation(queue.repo, app_id)
    not_before = inspection_retry_at(observation) if observation else now
    rate_path = directory / "destination-attempts" / f"{app_id}.json"
    rate = read_json(rate_path) if rate_path.exists() else {}
    if rate.get("rate_limited_until"):
        not_before = max(not_before, datetime.fromisoformat(rate["rate_limited_until"]))
    with runner_lock(directory / "candidate-destinations"):
        prior = candidate_status(directory, app_id)
        if prior.get("status") in {"pending", "checking"}:
            return "An employer check is already queued. Existing cooldowns still apply."
        safe_write(candidate_path(directory, app_id), {
            "status": "pending", "recheck": True,
            "submitted_at": now.isoformat(), "not_before": not_before.isoformat(),
            "application_id": app_id, "identity": recovery_identity(job),
            "candidate": target.model_dump(mode="json"),
        })
    safe_write(directory / "worker-bridge-wake" / f"employer-recheck-{app_id}.json", {
        "kind": "employer_recheck", "application_id": app_id, "at": now.isoformat(),
    })
    if not_before > now:
        return (
            "Employer recheck queued. The existing cooldown is preserved; eligible after "
            + not_before.strftime("%d %b %Y %H:%M UTC")
            + ". The form is not yet verified."
        )
    return "Employer recheck queued for the runner. The form is not yet verified."


def stage_public_link(queue, settings, app_id, url, *, source="hiringcafe", reference=None):
    """Stage an explicit provider link for verification; grants no preparation consent."""
    app = queue.repo.get(app_id)
    job = queue.view(app)["vacancy"]
    if not job or not employer_allowed(job.employer):
        raise QueueError("Vacancy unavailable for public recovery")
    return _queue_public_link(
        queue, settings, app_id, url, source=source, reference=reference or str(job.hiringcafe_url)
    )


def _queue_public_link(queue, settings, app_id, url, *, source, reference):
    directory = settings.orchestration_directory
    app = queue.repo.get(app_id)
    job = queue.view(app)["vacancy"]
    if not employer_url(url) or len(url) > 2000:
        raise QueueError("Copy the public HTTPS employer page URL, not the HiringCafe listing")
    candidate = Destination(
        hiringcafe_id=app.hiringcafe_id,
        url=url,
        reference=reference or url,
        source=source,
        redirect_hosts=[],
    )
    offers = recovery_plan(queue, directory, limit=100000, include_candidate_pending=True)["offers"]
    if not any(o["application_id"] == app_id for o in offers):
        raise QueueError(
            "The vacancy already has an inspection route or is not eligible for recovery"
        )
    with runner_lock(directory / "candidate-destinations"):
        prior = candidate_status(directory, app_id)
        if prior.get("status") in {"pending", "checking"}:
            raise QueueError("Your previous link is already queued for verification")
        if prior.get("candidate") == candidate.model_dump(mode="json") and prior.get(
            "status"
        ) not in {None, "interrupted"}:
            raise QueueError("That link was already checked. Provide a corrected employer URL")
        safe_write(
            candidate_path(directory, app_id),
            {
                "status": "pending",
                "submitted_at": datetime.now(UTC).isoformat(),
                "application_id": app_id,
                "identity": recovery_identity(job),
                "candidate": candidate.model_dump(mode="json"),
            },
        )
        safe_write(
            directory / "worker-bridge-wake" / f"candidate-destination-{app_id}.json",
            {
                "kind": "candidate_destination",
                "application_id": app_id,
                "at": datetime.now(UTC).isoformat(),
            },
        )


def source_expiry_matches(job, evidence):
    from .application_browser import words

    if not isinstance(evidence, dict) or not job:
        return False
    if not all(isinstance(evidence.get(k), str) for k in (
        "source_url", "hiringcafe_id", "employer", "title", "observed_at", "notice"
    )):
        return False
    try:
        stamp = datetime.fromisoformat(evidence.get("observed_at", ""))
        source = evidence.get("source_url", "")
        from urllib.parse import urlsplit
        bound = (
            public_host(source) in BOARD_HOSTS
            and urlsplit(source).path.rstrip("/").endswith("-" + job.hiringcafe_id)
        )
    except (ValueError, TypeError):
        return False
    return bool(
        employer_allowed(job.employer) and bound
        and evidence.get("hiringcafe_id") == job.hiringcafe_id
        and source == str(job.hiringcafe_url)
        and words(evidence.get("title", "")) == words(job.title)
        and words(evidence.get("employer", "")) == words(job.employer)
        and evidence.get("notice") == (
            "This job posting is no longer active and is not accepting applications."
        )
        and stamp.utcoffset() is not None
        and timedelta(0) <= datetime.now(UTC) - stamp <= timedelta(days=1)
    )


def stage_source_expiry(queue, settings, app_id, evidence):
    """Record exact public source expiry for the sole runner; never infer employer closure."""
    app = queue.repo.get(app_id)
    job = queue.view(app)["vacancy"]
    if not source_expiry_matches(job, evidence):
        raise QueueError("Expiry evidence does not match this exact current source listing")
    directory = settings.orchestration_directory
    with runner_lock(directory / "candidate-destinations"):
        prior = candidate_status(directory, app_id)
        safe_write(candidate_path(directory, app_id), prior | {
            "application_id": app_id, "identity": recovery_identity(job),
            "status": "source_expired_pending", "source_expiry": evidence,
        })
    safe_write(directory / "worker-bridge-wake" / f"source-expiry-{app_id}.json", {
        "kind": "source_expiry", "application_id": app_id,
        "at": datetime.now(UTC).isoformat(),
    })


def consume_source_expiry(queue, record, view):
    """Retain applied/approved/active work and independently open employer evidence."""
    from .local_hq import active_claim

    app, job = view["application"], view["vacancy"]
    evidence = record.get("source_expiry", {})
    if not source_expiry_matches(job, evidence):
        return "source_expiry_unverified"
    if record.get("identity") != recovery_identity(job):
        return "vacancy_changed"
    if (view.get("employer_availability") or {}).get("availability") == "open":
        return "source_expired_employer_status_retained"
    if app.state in STOP:
        return "source_expired_recorded"
    if (
        app.materials_version or app.state not in {
            State.QUEUED, State.ASSESSMENT_REQUIRED, State.NEEDS_INPUT
        }
        or app.history_status in {"previously_submitted", "submission_unverified"}
        or active_claim(queue, app.id)
    ):
        return "source_expiry_requires_review"
    queue.transition(app.id, app.state, State.CLOSED, reference=evidence["source_url"])
    return "source_expired_recorded"


def consume_candidates(queue, settings, *, limit):
    """Only the existing runner invokes bounded, isolated read-only verification."""
    directory = settings.orchestration_directory
    results = []
    attempts = 0
    with runner_lock(directory / "candidate-destinations"):
        views = queue.queue()
        selected = selected_applications(queue)
        def candidate_priority(view):
            app_id = view["application"].id
            item = candidate_status(directory, app_id)
            requested = item.get("recheck") and item.get("status") in {"pending", "checking"}
            return not requested, app_id not in selected

        for view in sorted(views, key=candidate_priority):
            if not view["vacancy"] or not employer_allowed(view["vacancy"].employer):
                continue
            app = view["application"]
            path = candidate_path(directory, app.id)
            if not path.exists():
                continue
            record = candidate_status(directory, app.id)
            state = record.get("status")
            attempts_path = directory / "destination-attempts" / f"{app.id}.json"
            attempts_record = read_json(attempts_path) if attempts_path.exists() else {}
            job = view["vacancy"]
            same_vacancy = all(
                attempts_record.get(key) == getattr(job, key, None)
                for key in ("hiringcafe_id", "employer", "title")
            )
            if (
                record.get("recheck")
                and same_vacancy
                and attempts_record.get("failed_attempts", 0) >= 3
                and state not in {"checking", "verified_handoff_staged"}
            ):
                safe_write(path, record | {
                    "status": "manual_review_required",
                    "finished_at": datetime.now(UTC).isoformat(),
                })
                results.append({"application_id": app.id, "status": "manual_review_required"})
                continue
            if record.get("recheck"):
                from .application_browser import latest_observation
                from .local_hq import active_claim
                from .orchestration import inspection_retry_at

                if active_claim(queue, app.id):
                    continue
                observed = latest_observation(queue.repo, app.id)
                due = datetime.fromisoformat(record["not_before"])
                if observed:
                    due = max(due, inspection_retry_at(observed))
                if datetime.now(UTC) < due:
                    continue
            if state == "source_expired_pending":
                status = consume_source_expiry(queue, record, view)
                safe_write(path, record | {
                    "status": status, "finished_at": datetime.now(UTC).isoformat()
                })
                results.append({"application_id": app.id, "status": status})
                continue
            if attempts >= limit:
                continue
            rate = directory / "destination-attempts" / f"{app.id}.json"
            if rate.exists():
                until = read_json(rate).get("rate_limited_until")
                if until and datetime.now(UTC) < datetime.fromisoformat(until):
                    continue
            if state == "checking":
                record = record | {"status": "interrupted"}
                safe_write(path, record)
                state = "interrupted"
            if state in {
                "interrupted",
                "verification_unavailable",
                "employer_verification_inconclusive",
            }:
                prior = (
                    record.get("finished_at") or record.get("started_at") or record["submitted_at"]
                )
                if (
                    record.get("verification_version") == VERIFICATION_VERSION
                    and datetime.now(UTC) - datetime.fromisoformat(prior) < timedelta(minutes=15)
                ):
                    continue
            elif state != "pending":
                continue
            if (
                record.get("application_id") != app.id
                or not view["vacancy"]
                or record.get("identity") != recovery_identity(view["vacancy"])
            ):
                safe_write(
                    path,
                    record
                    | {"status": "vacancy_changed", "finished_at": datetime.now(UTC).isoformat()},
                )
                continue
            safe_write(
                path, record | {
                    "status": "checking", "started_at": datetime.now(UTC).isoformat(),
                    "verification_version": VERIFICATION_VERSION,
                }
            )
            attempts += 1
            try:
                if record.get("recheck"):
                    from .orchestration import inspect_target

                    offers = recovery_plan(
                        queue, directory, 100000, include_candidate_pending=True,
                        include_existing=True, include_observed=True,
                    )["offers"]
                    if not any(o["application_id"] == app.id for o in offers):
                        raise QueueError("Application is no longer eligible for recheck")
                    inspect_target(
                        queue, app, view["vacancy"], Destination.model_validate(record["candidate"])
                    )
                    checked = latest_observation(queue.repo, app.id)
                    verified = bool(
                        checked and checked.get("availability") == "open"
                        and checked.get("form_accessible") and checked.get("title_matches")
                        and checked.get("employer_matches")
                        and checked.get("authentication") == "not_observed"
                        and checked.get("requisition") != "differs"
                    )
                    result = {
                        "status": "verified_handoff_staged" if verified
                        else "employer_verification_inconclusive"
                    }
                    queue.now = datetime.now(UTC)
                else:
                    result = recover(
                        settings,
                        app.id,
                        Destination.model_validate(record["candidate"]),
                        expected_identity=record["identity"],
                        candidate_handoff=True,
                        strategy="verification",
                    )
                status = result["status"]
                observation = result.get("observation")
                if observation:
                    from .application_browser import save_observation, vacancy_identity

                    job = queue.view(queue.repo.get(app.id))["vacancy"]
                    if recovery_identity(job) != record["identity"]:
                        raise QueueError("Vacancy changed during verification")
                    candidate = Destination.model_validate(record["candidate"])
                    save_observation(
                        queue.repo,
                        app.id,
                        observation
                        | {
                            "source": candidate.source,
                            "reference": str(candidate.reference),
                            "hiringcafe_id": app.hiringcafe_id,
                            "vacancy_fingerprint": vacancy_identity(job),
                            "requested_destination": str(candidate.url),
                        },
                    )
                    # The observation was created after this queue snapshot.
                    # Make it eligible for preparation in this same occurrence.
                    queue.now = datetime.now(UTC)
            except (QueueError, ValueError, OSError, KeyError, TypeError):
                status = "verification_unavailable"
            if record.get("recheck") and status != "verified_handoff_staged":
                job = view["vacancy"]
                attempt_record(
                    directory,
                    {
                        "application_id": app.id,
                        "hiringcafe_id": app.hiringcafe_id,
                        "employer": job.employer,
                        "title": job.title,
                    },
                    status,
                    strategy="verification",
                )
            safe_write(
                path, record | {
                    "status": status, "finished_at": datetime.now(UTC).isoformat(),
                    "verification_version": VERIFICATION_VERSION,
                }
            )
            results.append({"application_id": app.id, "status": status})
    return attempts, results


def verification_progress(queue, settings, app_id, duplicate_ids):
    from .application_browser import latest_observation
    from .orchestration import inspection_retry_at

    directory = settings.orchestration_directory
    phase, message, next_at = (
        "research",
        "Finding the employer vacancy link. Existing link recovery will continue automatically.",
        None,
    )
    if app_id in duplicate_ids:
        return {
            "phase": "duplicate_review",
            "message": (
                "These listings may be the same vacancy. "
                "Duplicate checks must be resolved before preparation."
            ),
            "next_attempt_at": None,
        }
    attempts = directory / "destination-attempts" / f"{app_id}.json"
    saved = read_json(attempts) if attempts.exists() else {}
    same_vacancy = False
    if saved.get("failed_attempts") or saved.get("rate_limited_until"):
        job = queue.view(queue.repo.get(app_id))["vacancy"]
        same_vacancy = job is not None and all(
            saved.get(key) == getattr(job, key) for key in ("hiringcafe_id", "employer", "title")
        )
    candidate_pending = candidate_status(directory, app_id).get("status") in {
        "pending", "checking"
    }
    if (
        same_vacancy
        and (
            saved.get("status") == "manual_review_required"
            or saved.get("failed_attempts", 0) >= 3
        )
        and not candidate_pending
    ):
        return {
            "phase": "manual_review",
            "message": (
                "Employer authentication is required, or bounded recovery attempts are "
                "complete. Review this vacancy and continue manually. CV preparation "
                "continues independently."
            ),
            "next_attempt_at": None,
        }
    if (
        same_vacancy
        and saved.get("rate_limited_until")
        and datetime.now(UTC) < datetime.fromisoformat(saved["rate_limited_until"])
    ):
        return {
            "phase": "rate_limited",
            "message": (
                "The employer site has limited automated checks. "
                "Verification will retry after its cooldown."
            ),
            "next_attempt_at": saved["rate_limited_until"],
        }
    candidate = candidate_status(directory, app_id)
    observation = latest_observation(queue.repo, app_id)
    if candidate.get("status") in {
        "pending",
        "checking",
        "interrupted",
        "verification_unavailable",
        "employer_verification_inconclusive",
    }:
        phase, message = (
            "verification",
            (
                "An employer link is queued for verification. "
                "CV preparation continues independently while these checks run."
            ),
        )
        if candidate.get("recheck"):
            message = (
                "Your employer recheck is queued. Existing cooldowns still apply; "
                "only a successful inspection verifies the form."
            )
    elif (directory / "destinations" / f"{app_id}.json").exists() or observation:
        phase, message = (
            "verification",
            (
                "Checking the employer vacancy and its application form. "
                "CV preparation continues independently while these checks run."
            ),
        )
    if observation:
        next_at = inspection_retry_at(observation).isoformat()
        blockers = set(observation.get("browser_blockers", []))
        if observation.get("http_status") == 429:
            employer_site = (
                "Workday" if observation.get("platform") == "workday" else "The employer site"
            )
            phase, message = (
                "rate_limited",
                f"{employer_site} limited the automated check. The application page is "
                "not verified, but this does not mean the vacancy is closed. "
                "You can open the employer listing and review any prepared CV while "
                "the existing cooldown is in effect.",
            )
        elif "manual_authentication_required" in blockers:
            phase, message = (
                "sign_in",
                "The employer requires sign-in before its application form can be verified.",
            )
        elif "vacancy_identity_unverified" in blockers:
            phase, message = (
                "identity_mismatch",
                "The employer page does not match this vacancy. "
                "The application check will retry after the waiting period.",
            )
        elif "browser_navigation_failed" in blockers:
            phase, message = (
                "navigation_retry",
                "The employer page could not be reached. "
                "Verification will retry after the cooldown.",
            )
        elif "application_availability_unverified" in blockers:
            phase, message = (
                "availability_check",
                "We could not confirm whether this vacancy is still open. "
                "Verification will retry after the cooldown.",
            )
        elif "captcha_or_access_challenge" in blockers:
            phase, message = (
                "access_check",
                (
                    "The employer form requires an access check. "
                    "Automated verification will respect its access controls."
                ),
            )
        elif "employer_access_restricted" in observation.get("browser_blockers", []):
            phase, message = (
                "access_restricted",
                "The employer site has restricted automated access. Verification remains pending.",
            )
    direct = directory / "public-detail-recovery" / "employer-links.json"
    if phase == "research" and direct.exists():
        status = read_json(direct)
        if status.get("status") in {"source_access_restricted", "source_rate_limited"}:
            next_at = status.get("next_due")
            message = (
                "HiringCafe automated page access is restricted. "
                "Connected-browser or official employer recovery remains available; "
                "the source retry time is shown separately."
            )
    return {"phase": phase, "message": message, "next_attempt_at": next_at}


class DirectEmployerLink(HTMLParser):
    """Read only the explicit HiringCafe employer-site action, not arbitrary links."""

    def __init__(self):
        super().__init__()
        self.current = None
        self.links = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            self.current = [attrs.get("href"), attrs.get("aria-label", "")]

    def handle_data(self, data):
        if self.current is not None:
            self.current[1] += data

    def handle_endtag(self, tag):
        if tag != "a" or self.current is None:
            return
        url, label = self.current
        words = " ".join(re.findall(r"[a-z]+", label.casefold()))
        if words in {
            "apply directly on employer site",
            "apply directly on employer s site",
            "apply directly on employer website",
            "apply directly on employer s website",
        } and employer_url(url):
            self.links.add(url)
        self.current = None


def hiringcafe_employer_link(job):
    """Use a stored employer URL or one explicit public CTA; never infer an URL."""
    stored = employer_url(job.canonical_application_url) or employer_url(job.application_url)
    if stored:
        return {"status": "stored_destination", "url": stored}
    from urllib.parse import urlsplit

    import requests

    source = str(job.hiringcafe_url or "")
    parsed = urlsplit(source)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in BOARD_HOSTS
        or parsed.username
        or parsed.password
        or not parsed.path.rstrip("/").endswith("-" + job.hiringcafe_id)
    ):
        return {"status": "source_identity_unavailable"}
    with requests.Session() as session:
        session.trust_env = False
        with session.get(source, timeout=(5, 12), allow_redirects=False, stream=True) as response:
            if response.status_code == 429:
                return {"status": "source_rate_limited"}
            if response.status_code in {401, 403}:
                return {"status": "source_access_restricted"}
            if response.status_code != 200:
                return {"status": "source_unavailable"}
            content = bytearray()
            for chunk in response.iter_content(65536):
                content.extend(chunk)
                if len(content) > 2_000_000:
                    return {"status": "source_response_too_large"}
            parser = DirectEmployerLink()
            parser.feed(content.decode(response.encoding or "utf-8", errors="replace"))
    if not parser.links:
        return hiringcafe_button_destination(job, source)
    if len(parser.links) != 1:
        return {"status": "no_unambiguous_direct_link"}
    return {"status": "direct_destination", "url": next(iter(parser.links))}


def resolve_direct_candidates(queue, settings, *, limit=2, fetch=hiringcafe_employer_link):
    """Resolve public opportunities, prioritising interest without requiring consent."""
    if not 1 <= limit <= 2:
        raise ValueError("Direct-link batch must contain one or two vacancies")
    directory = settings.orchestration_directory
    receipt = directory / "public-detail-recovery" / "employer-links.json"
    stamp = datetime.now(UTC)
    prior = read_json(receipt) if receipt.exists() else {}
    if prior.get("next_due") and stamp < datetime.fromisoformat(prior["next_due"]):
        return {
            "status": "not_due",
            "next_due": prior["next_due"],
            "previous_status": prior.get("status"),
        }
    selected = selected_applications(queue)
    plan = recovery_plan(queue, directory, 100000, selected_ids=selected)
    result = {
        "status": "completed",
        "attempted": 0,
        "staged": 0,
        "outcomes": [],
        "next_due": (stamp + timedelta(minutes=5)).isoformat(),
    }
    # Reserve before network calls, so restart never repeats an interrupted batch.
    safe_write(receipt, result | {"status": "running"})

    def last_attempt(offer):
        path = receipt.parent / "link-attempts" / f"{offer['application_id']}.json"
        return read_json(path).get("attempted_at", "") if path.exists() else ""

    offers = sorted(
        plan["offers"],
        key=lambda offer: (offer["application_id"] not in selected, last_attempt(offer)),
    )
    for offer in offers:
        if result["attempted"] >= limit:
            break
        prior_attempt = last_attempt(offer)
        cooldown = timedelta(hours=1) if offer["application_id"] in selected else timedelta(days=1)
        if prior_attempt and stamp - datetime.fromisoformat(prior_attempt) < cooldown:
            continue
        app = queue.repo.get(offer["application_id"])
        if candidate_status(directory, app.id).get("candidate"):
            continue
        job = queue.view(app)["vacancy"]
        result["attempted"] += 1
        safe_write(receipt, result | {"status": "running"})
        safe_write(
            receipt.parent / "link-attempts" / f"{app.id}.json",
            {"attempted_at": stamp.isoformat()},
        )
        try:
            found = fetch(job)
            if found.get("url"):
                stage_public_link(queue, settings, app.id, found["url"])
                result["staged"] += 1
                status = "direct_link_queued"
            elif found.get("status") == "source_listing_expired":
                stage_source_expiry(queue, settings, app.id, {
                    "hiringcafe_id": job.hiringcafe_id, "source_url": str(job.hiringcafe_url),
                    "employer": job.employer, "title": job.title,
                    "observed_at": datetime.now(UTC).isoformat(),
                    "notice": (
                        "This job posting is no longer active and is not accepting applications."
                    ),
                })
                status = "source_expiry_queued"
            else:
                status = found["status"]
        except (QueueError, OSError, ValueError):
            status = "direct_link_unavailable"
        result["outcomes"].append({"application_id": app.id, "status": status})
        if status in {"source_access_restricted", "source_rate_limited"}:
            result["status"] = status
            cooldown = timedelta(days=1) if status == "source_rate_limited" else timedelta(hours=1)
            result["next_due"] = (stamp + cooldown).isoformat()
            break
    result["finished_at"] = datetime.now(UTC).isoformat()
    safe_write(receipt, result)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=8, choices=range(1, 51))
    parser.add_argument("--application", type=int)
    parser.add_argument("--input", help="Exact public Destination JSON file")
    parser.add_argument("--record-unavailable", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    if args.application is not None:
        if bool(args.input) == args.record_unavailable:
            parser.error("Use exactly one of --input or --record-unavailable")
        from pathlib import Path

        candidate = Destination.model_validate(read_json(Path(args.input))) if args.input else None
        print(json.dumps(recover(settings, args.application, candidate)))
    else:
        if args.input or args.record_unavailable:
            parser.error("An application ID is required")
        with open_queue(settings) as queue:
            print(json.dumps(recovery_plan(queue, settings.orchestration_directory, args.limit)))


def hiringcafe_button_destination(job, source):
    """Observe only the exact public Apply button's navigation; never disclose candidate data."""
    import ipaddress
    import socket
    from functools import lru_cache
    from urllib.parse import urlsplit

    from playwright.sync_api import Error, sync_playwright

    parsed = urlsplit(source)
    if (
        parsed.hostname not in BOARD_HOSTS
        or parsed.scheme != "https"
        or not parsed.path.rstrip("/").endswith("-" + job.hiringcafe_id)
    ):
        return {"status": "source_identity_unavailable"}
    found = set()
    clicked = False

    @lru_cache(maxsize=128)
    def public(host):
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        return bool(addresses) and all(ipaddress.ip_address(a[4][0]).is_global for a in addresses)

    def route(request_route):
        request = request_route.request
        try:
            host = public_host(request.url)
            if request.method not in {"GET", "HEAD"} or not public(host):
                request_route.abort()
                return
            main = request.is_navigation_request() and request.frame.parent_frame is None
            if main and host not in BOARD_HOSTS:
                if clicked:
                    found.add(request.url)
                request_route.abort()
                return
            request_route.continue_()
        except (Error, OSError, ValueError):
            request_route.abort()

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            try:
                context = browser.new_context(service_workers="block", accept_downloads=False)
                context.route("**/*", route)
                context.route_web_socket("**/*", lambda ws: ws.close())
                page = context.new_page()
                response = page.goto(source, wait_until="domcontentloaded", timeout=18000)
                if not response or response.status != 200:
                    return {"status": "source_access_restricted"}
                from .application_browser import words

                page.locator("h1").first.wait_for(state="visible", timeout=5000)
                headings = [words(t) for t in page.locator("h1").all_text_contents()]
                if words(job.title) not in headings:
                    return {"status": "source_identity_unavailable"}
                if words(job.employer) not in words(page.locator("main").inner_text()):
                    return {"status": "source_identity_unavailable"}
                if (
                    "This job has expired" in page.locator("main").inner_text()
                    and "This job posting is no longer active and is not accepting applications."
                    in page.locator("main").inner_text()
                ):
                    return {"status": "source_listing_expired"}
                action = page.get_by_role(
                    "button", name=re.compile(r"^Apply directly on employer['’]s site$", re.I)
                )
                action.first.wait_for(state="visible", timeout=5000)
                if action.count() != 1:
                    return {"status": "no_unambiguous_direct_link"}
                clicked = True
                try:
                    action.click(timeout=5000)
                except Error:
                    if not found:
                        raise
                # A popup may remain about:blank because its employer navigation
                # was deliberately intercepted before making the request.
                for _ in range(20):
                    if found:
                        break
                    page.wait_for_timeout(100)
                if len(found) == 1:
                    return {"status": "direct_destination", "url": next(iter(found))}
                return {"status": "no_unambiguous_direct_link"}
            finally:
                browser.close()
    except (Error, OSError, ValueError):
        return {"status": "source_access_restricted"}


if __name__ == "__main__":
    main()
