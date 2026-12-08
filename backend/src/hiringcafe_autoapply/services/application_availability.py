"""Project current employer observations without rewriting discovery records."""

from datetime import datetime, timedelta

from .application_browser import latest_observation, vacancy_identity


def employer_observation(repo, app, job, now):
    result = latest_observation(repo, app.id)
    if not result or result.get("vacancy_fingerprint") != vacancy_identity(job):
        return None
    observed = datetime.fromisoformat(result["observed_at"])
    if not timedelta(0) <= now - observed <= timedelta(days=1):
        return None
    if not result.get("title_matches") or not result.get("employer_matches"):
        return None
    if result.get("requisition") == "differs":
        return None
    # Public vacancy status is enough for preparation. Submission review applies
    # its own stricter form-access and authentication compatibility gate.
    if result["availability"] not in {"open", "closed"}:
        return None
    return result


def merge_availability(job, observation):
    if observation and (job.availability != "closed" or observation["availability"] == "closed"):
        return job.model_copy(update={"availability": observation["availability"]})
    return job
