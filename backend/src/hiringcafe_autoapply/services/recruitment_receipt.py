"""Read-only receipt for an exact staged recruitment window.

The existing runner remains the only normal importer. Do not start a second
writer merely to verify a staged inbox entry.
"""

import argparse
import json
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep

from ..config import Settings
from ..models.application import fingerprint
from ..storage.application_repository import QueueError
from .application_cli import read_only
from .orchestration import read_json
from .recruitment import RecruitmentWindow


def receipt(db, bundle):
    payload = bundle.model_dump(mode="json")
    payload["records"].sort(key=lambda item: item["locator"])
    digest = fingerprint(payload)
    row = db.execute(
        "SELECT recorded_at,coverage,counts FROM recruitment_windows WHERE fingerprint=?",
        (digest,),
    ).fetchone()
    if not row:
        return {"status": "awaiting_runner_import", "fingerprint": digest}
    counts = json.loads(row[2])
    return {
        "status": "import_review_required" if counts["conflicts"] else "import_verified",
        "fingerprint": digest,
        "imported_at": row[0],
        "coverage": row[1],
        "counts": counts,
    }


def verify(settings, name, wait_seconds=0):
    if Path(name).name != name or not name.endswith(".json"):
        raise QueueError("Use an exact recruitment inbox JSON filename")
    path = settings.orchestration_directory / "recruitment-inbox" / name
    if path.is_symlink() or not path.is_file():
        raise QueueError("Expected existing local recruitment inbox entry")
    bundle = RecruitmentWindow.model_validate(read_json(path))
    deadline = monotonic() + wait_seconds
    while True:
        with closing(read_only(settings.application_database_path)) as db:
            result = receipt(db, bundle)
        if result["status"] != "awaiting_runner_import" or monotonic() >= deadline:
            return result
        sleep(min(5, max(0, deadline - monotonic())))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inbox-file", required=True)
    parser.add_argument("--wait-seconds", type=int, default=0, choices=range(0, 361))
    args = parser.parse_args()
    print(json.dumps(verify(Settings(), args.inbox_file, args.wait_seconds)))


if __name__ == "__main__":
    main()
