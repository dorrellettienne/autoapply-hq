"""Deterministic orchestration. Submission states record local evidence only."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from importlib.resources import files

from ..models.application import (
    Application,
    Assessment,
    PreparationRequest,
    PreparationResponse,
    Question,
    State,
    fingerprint,
)
from ..models.job import Job
from ..models.materials import HostedDraft
from ..models.native_cv import NativeHostedResponse
from ..storage.application_repository import ApplicationRepository, QueueError
from .application_availability import employer_observation, merge_availability
from .application_catalog import CandidateCatalog, VacancyCatalog, recency, salary_priority
from .application_history import history_blocks, prepared_evidence
from .cv_policy import validate_materials_policy
from .freshness import rank as freshness_rank
from .materials import load_materials
from .quality import PASSING, quality_status

START = {State.ASSESSMENT_REQUIRED, State.QUEUED}
STOP = {State.CLOSED, State.WITHDRAWN}
SUBMISSION = {State.SUBMITTING, State.SUBMITTED, State.UNVERIFIED}
TRANSITIONS = {
    State.ASSESSMENT_REQUIRED: {State.QUEUED, State.NEEDS_INPUT} | STOP,
    State.QUEUED: {State.PREPARING, State.NEEDS_INPUT, State.ASSESSMENT_REQUIRED} | STOP,
    State.PREPARING: {State.MATERIALS_READY, State.NEEDS_INPUT, State.FAILED} | STOP,
    State.MATERIALS_READY: {State.REVIEW, State.PREPARING, State.NEEDS_INPUT} | STOP,
    State.NEEDS_INPUT: START | {State.PREPARING, State.MATERIALS_READY} | STOP,
    State.REVIEW: {State.APPROVED, State.PREPARING, State.NEEDS_INPUT} | STOP,
    State.APPROVED: {State.SUBMITTING, State.REVIEW, State.PREPARING, State.NEEDS_INPUT} | STOP,
    State.SUBMITTING: {State.SUBMITTED, State.UNVERIFIED, State.FAILED},
    State.UNVERIFIED: {State.SUBMITTED, State.FAILED},
    State.FAILED: {State.QUEUED, State.NEEDS_INPUT} | STOP,
    State.SUBMITTED: {State.CLOSED},
    State.WITHDRAWN: set(),
    State.CLOSED: set(),
}
ADVANCE = {
    State.QUEUED,
    State.PREPARING,
    State.MATERIALS_READY,
    State.REVIEW,
    State.APPROVED,
    State.SUBMITTING,
}
READINESS = {
    state: rank
    for rank, state in enumerate(
        (
            State.CLOSED,
            State.WITHDRAWN,
            State.SUBMITTED,
            State.UNVERIFIED,
            State.SUBMITTING,
            State.ASSESSMENT_REQUIRED,
            State.FAILED,
            State.NEEDS_INPUT,
            State.QUEUED,
            State.PREPARING,
            State.MATERIALS_READY,
            State.REVIEW,
            State.APPROVED,
        )
    )
}


class ApplicationQueue:
    def __init__(
        self,
        repo: ApplicationRepository,
        vacancies: VacancyCatalog,
        candidates: CandidateCatalog,
        *,
        max_age: timedelta,
        now: datetime | None = None,
    ):
        self.repo = repo
        self.vacancies = vacancies
        self.candidates = candidates
        self.max_age = max_age
        self.now = now or datetime.now(UTC)

    def assessment(self, app: Application, job: Job) -> tuple[Assessment, int | None]:
        published = self.vacancies.assessment(job, now=self.now, max_age=self.max_age)
        effective = app.manual_score
        if effective is None and published.reason == "current":
            effective = published.score
        return published, effective

    def add(self, identifiers: list[str]) -> list[Application]:
        with self.repo.db as db:
            db.execute("BEGIN IMMEDIATE")
            results = {}
            for identifier in identifiers:
                job, keys = self.vacancies.resolve(identifier)
                existing = self.repo.matching_ids(keys)
                if len(existing) > 1:
                    raise QueueError(
                        "Multiple applications match this vacancy identity; reconcile first"
                    )
                if existing:
                    app = self.repo.get(next(iter(existing)))
                else:
                    assessment = self.vacancies.assessment(job, now=self.now, max_age=self.max_age)
                    state = (
                        State.QUEUED
                        if assessment.reason == "current"
                        else State.ASSESSMENT_REQUIRED
                    )
                    app = self.repo.create(job.hiringcafe_id, state, self.candidates.fingerprint)
                self.repo.reserve_keys(app.id, keys)
                results[app.id] = app
        return list(results.values())

    def view(self, app: Application) -> dict:
        try:
            job, keys = self.vacancies.resolve(app.hiringcafe_id)
        except QueueError:
            return {
                "application": app,
                "queue_state": app.state,
                "vacancy": None,
                "issues": ["vacancy_unavailable"],
                "assessment": None,
                "effective_score": None,
            }
        observation = employer_observation(self.repo, app, job, self.now)
        discovery_availability = job.availability
        job = merge_availability(job, observation)
        assessment, score = self.assessment(app, job)
        issues = []
        if len(self.repo.matching_ids(keys)) > 1:
            issues.append("identity_collision")
        if app.history_status != "clear":
            issues.append(f"submission_history_{app.history_status}")
        blocked_history = history_blocks(self.repo, app, job)
        if blocked_history:
            issues.append("history_duplicate_review")
        if job.availability != "open":
            issues.append(f"vacancy_{job.availability}")
        if score is None:
            issues.append(f"assessment_{assessment.reason}")
        state = app.state
        if blocked_history and state not in STOP | SUBMISSION:
            state = State.NEEDS_INPUT
        elif score is None and state not in STOP | SUBMISSION:
            state = State.ASSESSMENT_REQUIRED
        elif score is not None and state == State.ASSESSMENT_REQUIRED:
            state = State.QUEUED
        return {
            "application": app,
            "queue_state": state,
            "vacancy": job,
            "discovery_availability": discovery_availability,
            "employer_availability": {
                key: observation[key]
                for key in ("availability", "observed_at", "fingerprint", "destination")
            }
            if observation
            else None,
            "assessment": assessment,
            "effective_score": score,
            "effective_assessment_source": "manual"
            if app.manual_score is not None
            else ("publisher" if score is not None else None),
            "issues": issues,
        }

    def queue(self) -> list[dict]:
        def rank(item):
            app, job = item["application"], item["vacancy"]
            score = item["effective_score"]
            actionable = bool(
                job
                and job.availability != "closed"
                and app.state not in STOP | SUBMISSION
                and "identity_collision" not in item["issues"]
                and "history_duplicate_review" not in item["issues"]
                and app.history_status not in {"previously_submitted", "submission_unverified"}
            )
            return (
                actionable,
                -freshness_rank(job, self.now),
                app.manual_priority or 0,
                {"open": 2, "unknown": 1, "closed": 0}[job.availability] if job else -1,
                app.history_status == "clear",
                READINESS[item["queue_state"]],
                score if score is not None else -1,
                recency(job) if job else float("-inf"),
                salary_priority(job, self.candidates.salary_floor) if job else -1,
                -app.id,
            )

        # Reuse a single history snapshot only during the read-only ranking pass.
        # Mutating transitions and subsequent reads still obtain fresh evidence.
        if getattr(self.repo, "_history_view_evidence", None) is not None:
            return sorted(
                (self.view(app) for app in self.repo.list_applications()), key=rank, reverse=True
            )
        self.repo._history_view_evidence = prepared_evidence(self.repo)
        try:
            return sorted(
                (self.view(app) for app in self.repo.list_applications()), key=rank, reverse=True
            )
        finally:
            del self.repo._history_view_evidence

    def _editable(self, app_id: int) -> tuple[Application, Job]:
        app = self.repo.get(app_id)
        job, keys = self.vacancies.resolve(app.hiringcafe_id)
        if len(self.repo.matching_ids(keys)) > 1:
            raise QueueError(
                "Vacancy identity matches multiple applications; reconcile before continuing"
            )
        self.repo.reserve_keys(app.id, keys)
        return app, merge_availability(job, employer_observation(self.repo, app, job, self.now))

    def manual_override(
        self, app_id: int, field: str, value: int | None, reason: str
    ) -> Application:
        if field not in {"manual_score", "manual_priority"} or not reason.strip():
            raise QueueError("Manual overrides require a supported field and a reason")
        with self.repo.db as db:
            db.execute("BEGIN IMMEDIATE")
            app, _ = self._editable(app_id)
            old = getattr(app, field)
            if old == value:
                return app
            updated = Application.model_validate(app.model_dump() | {field: value})
            self.repo.save(updated)
            self.repo.event(app_id, field, {"previous": old, "value": value, "reason": reason})
        return updated

    def reconcile(self, app_id: int, status: str, reference: str | None) -> Application:
        if status != "unknown" and not (reference and reference.strip()):
            raise QueueError("Reconciled application history requires an evidence reference")
        with self.repo.db as db:
            db.execute("BEGIN IMMEDIATE")
            app, _ = self._editable(app_id)
            if (app.history_status, app.history_reference) == (status, reference):
                return app
            if app.state in SUBMISSION and status == "clear":
                raise QueueError("Resolve the existing submission before recording clear history")
            if app.history_status in {
                "previously_submitted",
                "submission_unverified",
            } and status in {"clear", "unknown"}:
                raise QueueError("Existing submission evidence cannot be cleared by reconciliation")
            if app.history_status == "previously_submitted":
                raise QueueError("Existing confirmed submission evidence cannot be replaced")
            updated = Application.model_validate(
                app.model_dump() | {"history_status": status, "history_reference": reference}
            )
            self.repo.save(updated)
            self.repo.event(
                app_id,
                "history_reconciled",
                {
                    "previous": app.history_status,
                    "previous_reference": app.history_reference,
                    "status": status,
                    "reference": reference,
                },
            )
        return updated

    def _validate_advance(self, app: Application, job: Job, target: State) -> None:
        if target not in ADVANCE:
            return
        if history_blocks(self.repo, app, job):
            raise QueueError(
                "Historical application evidence blocks advancement pending reconciliation"
            )
        _, score = self.assessment(app, job)
        if score is None or job.availability == "closed":
            raise QueueError(
                "Advancing requires a current assessment and a vacancy that is not closed"
            )
        if app.history_status in {"previously_submitted", "submission_unverified"}:
            raise QueueError("Reconcile prior or unverified submission history before advancing")
        if target in {State.APPROVED, State.SUBMITTING} and (
            job.availability != "open" or app.history_status != "clear"
        ):
            raise QueueError(
                "Approval and submission bookkeeping require open availability and clear history"
            )

    def _review_materials(self, app: Application) -> None:
        if app.materials_version is None:
            raise QueueError("Register a materials version before review")
        _, response = load_materials(self.repo, app.id, app.materials_version)
        if (
            isinstance(response, NativeHostedResponse)
            and not self.repo.db.execute(
                "SELECT 1 FROM application_ats_results "
                "WHERE application_id = ? AND materials_version = ?",
                (app.id, app.materials_version),
            ).fetchone()
        ):
            raise QueueError("Import the matching native CV ATS assessment before approval")
        request = self.load_request(app.id, response.source_request_id)
        materials = set(request.requested_materials)
        required = {q.id for q in request.questions if q.required}
        answered = {a.question_id for a in response.answers}
        if (
            response.unsupported_claim_warnings
            or required - answered
            or ("cv" in materials and not response.cv_content)
            or ("cover_letter" in materials and not response.cover_letter)
        ):
            raise QueueError(
                "Resolve missing materials, required answers and claim warnings before approval"
            )
        if (
            isinstance(response, HostedDraft)
            and quality_status(self, app)["outcome"] not in PASSING
        ):
            raise QueueError("A current passing materials quality assessment is required")

    def transition(
        self,
        app_id: int,
        expected: State,
        target: State,
        *,
        materials_version: int | None = None,
        reference: str | None = None,
    ) -> Application:
        if reference is not None and not reference.strip():
            raise QueueError("Evidence reference cannot be blank")
        action = {
            "from": expected,
            "to": target,
            "materials_version": materials_version,
            "reference": reference,
        }
        with self.repo.db as db:
            db.execute("BEGIN IMMEDIATE")
            app, job = self._editable(app_id)
            if (
                app.state in {State.SUBMITTING, State.UNVERIFIED}
                and db.execute(
                    "SELECT 1 FROM submission_attempts WHERE application_id=? "
                    "AND state IN ('submission_in_progress','submission_unverified')",
                    (app_id,),
                ).fetchone()
            ):
                raise QueueError("Use submission-attempt reconciliation for this application")
            prior = self.repo.last_event(app_id)
            if (
                app.state == target
                and prior
                and prior[0] == "transition"
                and all(prior[1].get(key) == value for key, value in action.items())
            ):
                return app
            if app.state != expected or target not in TRANSITIONS[expected]:
                raise QueueError("Transition is not allowed from the current stored state")
            self._validate_advance(app, job, target)
            if (
                target in {State.MATERIALS_READY, State.REVIEW, State.APPROVED}
                and app.materials_version is None
            ):
                raise QueueError("Register a materials version before reviewing or approving")
            changes = {"state": target}
            if target == State.APPROVED:
                if materials_version != app.materials_version:
                    raise QueueError("Approval must identify the current materials version")
                self._review_materials(app)
                changes.update(
                    approved_version=materials_version,
                    approved_fingerprint=app.materials_fingerprint,
                )
                action["approved_fingerprint"] = app.materials_fingerprint
            elif expected == State.APPROVED and target != State.SUBMITTING:
                changes.update(approved_version=None, approved_fingerprint=None)
            if target in SUBMISSION or (target == State.FAILED and expected in SUBMISSION):
                if not reference:
                    raise QueueError(
                        "Recording an external submission event requires an evidence reference"
                    )
                if target == State.SUBMITTING and (
                    app.approved_version != app.materials_version
                    or app.approved_fingerprint != app.materials_fingerprint
                    or app.approved_version is None
                ):
                    raise QueueError("The current materials version must have a valid approval")
                if target == State.SUBMITTING:
                    self._review_materials(app)
                changes.update(
                    history_status="previously_submitted"
                    if target == State.SUBMITTED
                    else "submission_unverified",
                    history_reference=reference,
                )
            updated = Application.model_validate(app.model_dump() | changes)
            self.repo.save(updated)
            self.repo.event(app_id, "transition", action)
        return updated

    def preparation_request(
        self, app_id: int, evidence: list[str], materials: list[str], questions: list
    ) -> PreparationRequest:
        with self.repo.db as db:
            db.execute("BEGIN IMMEDIATE")
            app, job = self._editable(app_id)
            if app.state in STOP | SUBMISSION or job.availability == "closed":
                raise QueueError("This application cannot prepare materials")
            if "cv" in materials and (not job.employer or not job.title):
                raise QueueError("Vacancy employer and title are required for CV preparation")
            if "cv" in materials and not (job.description or "").strip():
                raise QueueError(
                    "Vacancy description missing; retrieve HiringCafe details before CV preparation"
                )
            body = {
                "version": 1,
                "application_id": app.id,
                "vacancy": job.model_copy(update={"manual_overrides": {}}).model_dump(mode="json"),
                "candidate_fingerprint": self.candidates.fingerprint,
                "evidence": self.candidates.evidence(evidence),
                "requested_materials": materials,
                "hosted_instructions": (
                    files("hiringcafe_autoapply")
                    .joinpath("hosted_cv_instructions.md")
                    .read_text(encoding="utf-8")
                    .strip()
                ),
                "questions": [
                    Question.model_validate(q).model_dump(mode="json") for q in questions
                ],
            }
            digest = fingerprint(body)
            request = PreparationRequest.model_validate(
                body | {"request_id": digest, "request_fingerprint": digest}
            )
            added = db.execute(
                "INSERT OR IGNORE INTO application_requests VALUES (?, ?, ?)",
                (digest, app.id, request.model_dump_json()),
            ).rowcount
            if added:
                self.repo.event(
                    app.id,
                    "preparation_request_exported",
                    {
                        "request_id": digest,
                        "evidence_ids": sorted(evidence),
                        "candidate_fingerprint": self.candidates.fingerprint,
                    },
                )
        return request

    def load_request(self, app_id: int, request_id: str) -> PreparationRequest:
        row = self.repo.db.execute(
            "SELECT payload FROM application_requests WHERE id = ? AND application_id = ?",
            (request_id, app_id),
        ).fetchone()
        if row is None:
            raise QueueError("Materials must reference a request exported for this application")
        return PreparationRequest.model_validate_json(row[0])

    def register_materials(
        self,
        app_id: int,
        expected_version: int,
        response: PreparationResponse,
        *,
        persist_native: Callable[[Application], None] | None = None,
    ) -> Application:
        if isinstance(response, NativeHostedResponse) != (persist_native is not None):
            raise QueueError("Native materials require the verified copy and export workflow")
        with self.repo.db as db:
            db.execute("BEGIN IMMEDIATE")
            app, job = self._editable(app_id)
            request = self.load_request(app.id, response.source_request_id)
            try:
                response.validate_against(request)
            except ValueError as exc:
                raise QueueError(str(exc)) from exc
            digest = fingerprint(response.model_dump(mode="json"))
            current = app.materials_version or 0
            if app.materials_fingerprint == digest and expected_version in {current, current - 1}:
                if persist_native:
                    persist_native(app)
                return app
            if self.repo.db.execute(
                "SELECT 1 FROM retired_native_reservations WHERE source_request_id=?",
                (request.request_id,),
            ).fetchone():
                raise QueueError("This preparation request was superseded")
            if expected_version != current:
                raise QueueError(
                    "Materials version changed; inspect the application before retrying"
                )
            if response.cv_content and (
                not (request.vacancy.description or "").strip()
                or request.vacancy.description != job.description
            ):
                raise QueueError(
                    "CV request description missing or changed; refresh the vacancy and request"
                )
            if app.state in STOP | SUBMISSION:
                raise QueueError("Materials cannot be replaced after submission or closure")
            validate_materials_policy(response, request)
            if (
                persist_native is None
                and db.execute(
                    "SELECT 1 FROM application_native_cvs "
                    "WHERE application_id = ? AND materials_version = ?",
                    (app.id, current + 1),
                ).fetchone()
            ):
                raise QueueError("The next materials version is reserved for a native CV")
            db.execute(
                "INSERT INTO application_materials VALUES (?, ?, ?, ?)",
                (app.id, current + 1, digest, response.model_dump_json()),
            )
            current_state = app.state
            if current_state in {State.APPROVED, State.REVIEW}:
                current_state = State.MATERIALS_READY
            updated = app.model_copy(
                update={
                    "state": current_state,
                    "materials_version": current + 1,
                    "materials_fingerprint": digest,
                    "approved_version": None,
                    "approved_fingerprint": None,
                }
            )
            self.repo.save(updated)
            if persist_native:
                persist_native(updated)
            self.repo.event(
                app.id,
                "materials_registered",
                {
                    "version": current + 1,
                    "fingerprint": digest,
                    "source_request_id": request.request_id,
                    "approval_invalidated": app.approved_version is not None,
                },
            )
        return updated
