"""Route Job Intelligence by intended occurrence, never by actual pickup time."""

import argparse
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from ..storage.application_repository import QueueError

ZONE = ZoneInfo("Europe/London")
SLOTS = {7: "discovery", 12: "discovery", 17: "discovery_and_rank", 18: "status_only"}


def route(scheduled_for: str):
    try:
        stamp = datetime.fromisoformat(scheduled_for.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as exc:
        raise QueueError("Invalid scheduled occurrence timestamp") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise QueueError("Scheduled occurrence must have a timezone offset")
    local = stamp.astimezone(ZONE)
    if local.minute or local.second or local.microsecond or local.hour not in SLOTS:
        raise QueueError("Occurrence is not an authorised Job Intelligence slot")
    return {
        "scheduled_for": stamp.isoformat(),
        "local_date": local.date().isoformat(),
        "local_hour": local.hour,
        "slot_key": f"{local.date().isoformat()}-{local.hour:02d}",
        "branch": SLOTS[local.hour],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scheduled-for", required=True)
    args = parser.parse_args()
    print(json.dumps(route(args.scheduled_for)))


if __name__ == "__main__":
    main()
