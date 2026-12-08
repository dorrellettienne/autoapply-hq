"""One rolling hourly public recovery budget shared by hosted and local workers."""

import argparse
import json
from datetime import UTC, datetime, timedelta

from ..config import Settings
from .application_browser import latest_observation
from .destination_recovery import employer_url, recovery_plan
from .orchestration import inspection_target, read_json, runner_lock, safe_write
from .worker_claim import open_queue

LIMIT = 2
WINDOW = timedelta(hours=1)


def reserve(directory, owner, offers, *, limit=LIMIT, stamp=None):
    if owner not in {"hosted", "local"} or not 1 <= limit <= LIMIT:
        raise ValueError("Invalid recovery reservation")
    stamp = stamp or datetime.now(UTC)
    if stamp.utcoffset() is None:
        raise ValueError("Timezone-aware recovery timestamp required")
    folder = directory / "employer-recovery-budget"
    path = folder / "reservations.json"
    with runner_lock(folder):
        previous = read_json(path) if path.exists() else {"version": 1, "reservations": []}
        if previous.get("version") != 1 or not isinstance(previous.get("reservations"), list):
            raise ValueError("Invalid recovery budget ledger")
        recent = []
        for item in previous["reservations"]:
            at = datetime.fromisoformat(item["reserved_at"])
            if at.utcoffset() is None or at > stamp:
                raise ValueError("Invalid recovery reservation time")
            if stamp - at < WINDOW:
                recent.append(item)
        # Respect pre-cutover/manual attempts recorded by the existing verifier.
        # Do not double-count a completed attempt already reserved in this window.
        recorded = {item["application_id"] for item in recent}
        for file in (directory / "destination-attempts").glob("*.json"):
            item = read_json(file)
            research_at = (
                item.get("research_attempted_at")
                if item.get("strategy", "research") != "research"
                else item.get("attempted_at")
            )
            if not research_at:
                continue
            at = datetime.fromisoformat(research_at)
            if at.utcoffset() is None or at > stamp:
                raise ValueError("Invalid existing recovery attempt time")
            if stamp - at < WINDOW and int(file.stem) not in recorded:
                recent.append(
                    {
                        "application_id": int(file.stem),
                        "owner": "prior_attempt",
                        "reserved_at": at.isoformat(),
                    }
                )
                recorded.add(int(file.stem))
        remaining = max(0, LIMIT - len(recent))
        chosen = []
        for offer in offers:
            app_id = offer["application_id"]
            if len(chosen) >= min(limit, remaining):
                break
            if type(app_id) is not int or app_id <= 0:
                raise ValueError("Invalid application reservation")
            if app_id in recorded:
                continue
            chosen.append(offer)
            recorded.add(app_id)
            recent.append(
                {"application_id": app_id, "owner": owner, "reserved_at": stamp.isoformat()}
            )
        safe_write(path, {"version": 1, "reservations": recent})
        return {
            "status": "reserved" if chosen else "no_budget_or_eligible_offers",
            "owner": owner,
            "offers": chosen,
            "reserved": len(chosen),
            "remaining": max(0, LIMIT - len(recent)),
            "next_release": min(
                (datetime.fromisoformat(r["reserved_at"]) + WINDOW).isoformat() for r in recent
            )
            if recent
            else None,
        }


def hosted(settings):
    with open_queue(settings) as queue:
        from .destination_recovery import selected_applications

        selected = selected_applications(queue)
        plan = recovery_plan(
            queue,
            settings.orchestration_directory,
            100000,
            selected_ids=selected,
            include_existing=True,
        )
        offers = []
        for offer in plan["offers"]:
            app = queue.repo.get(offer["application_id"])
            job = queue.view(app)["vacancy"]
            observation = latest_observation(queue.repo, app.id)
            staged = settings.orchestration_directory / "destinations" / f"{app.id}.json"
            target = inspection_target(queue, settings.orchestration_directory, app, job)
            known_route = (
                staged.exists()
                or target is not None
                or job.canonical_application_url
                or employer_url(job.application_url)
            )
            if known_route:
                # Ordinary verification gets first use of an evidenced route.
                if (
                    not observation
                    or observation.get("availability") != "unknown"
                    or target is None
                ):
                    continue
                first = observation.get("first_observed_at") or observation["observed_at"]
                if datetime.now(UTC) - datetime.fromisoformat(first) < WINDOW:
                    continue
                if (
                    staged.exists()
                    and staged.stat().st_mtime
                    > datetime.fromisoformat(observation["observed_at"]).timestamp()
                ):
                    continue
                if not {"destination_unavailable", "vacancy_identity_unverified"}.intersection(
                    observation.get("browser_blockers", [])
                ):
                    continue
            offers.append(offer)
    result = reserve(settings.orchestration_directory, "hosted", offers)
    return result | {"counts": plan["counts"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reserve-hosted", action="store_true", required=True)
    parser.parse_args()
    print(json.dumps(hosted(Settings())))


if __name__ == "__main__":
    main()
