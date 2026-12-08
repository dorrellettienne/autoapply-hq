"""Prepare and verify a dedicated generated tracker tab using read-only local OAuth."""

import argparse
import json

from ..config import Settings
from ..integrations.google_sheets import read_sheet_range
from ..models.application import fingerprint
from ..storage.application_repository import QueueError
from .ops_dashboard import HEADERS, projection, tracker_rows
from .orchestration import read_json, runner_lock, safe_write

TRACKER = "1AnNOfD86PgXdzd7M-JHl4okGFedkLKumkAvjKbkCEkY"
TAB = "AutoApply Status"
SHEET_ID = 923701
WIDTH = len(HEADERS)
ROWS = 1000


def validated(plan):
    rows = plan["rows"]
    if (
        not 1 <= len(rows) <= ROWS
        or rows[0] != HEADERS
        or any(len(row) != WIDTH for row in rows)
        or fingerprint(rows) != plan["fingerprint"]
        or len({r[0] for r in rows[1:]}) != len(rows) - 1
    ):
        raise QueueError("Invalid generated tracker projection")
    return rows


def normalise(rows):
    if any(len(row) > WIDTH for row in rows):
        raise QueueError("Unexpected generated tracker width")
    padded = [list(row) + [""] * (WIDTH - len(row)) for row in rows]
    while padded and not any(v != "" for v in padded[-1]):
        padded.pop()
    return padded


def remote_rows(settings):
    if (settings.application_tracker_spreadsheet_id or settings.google_spreadsheet_id) != TRACKER:
        raise QueueError("Configured tracker identity changed")
    return normalise(read_sheet_range(settings, TRACKER, f"'{TAB}'!A1:K{ROWS}"))


def sync(settings, mode):
    folder = settings.orchestration_directory / "dashboard"
    baseline = folder / "tracker-verified.json"
    pending = folder / "tracker-pending.json"
    with runner_lock(folder / "tracker-sync"):
        actual = remote_rows(settings)
        if mode == "bootstrap":
            if baseline.exists():
                raise QueueError("Tracker baseline already exists")
            candidate = read_json(folder / "tracker.json")
            if actual != validated(candidate):
                raise QueueError("Initial tracker readback differs from local projection")
            safe_write(baseline, candidate)
            return {"status": "baseline_verified", "rows": len(actual)}
        previous = read_json(baseline)
        old = validated(previous)
        if mode == "verify":
            candidate = read_json(pending)
            if actual != validated(candidate):
                raise QueueError("Tracker write not yet verified")
            safe_write(baseline, candidate)
            pending.unlink()
            return {"status": "tracker_sync_verified", "rows": len(actual)}
        if pending.exists():
            candidate = read_json(pending)
            new = validated(candidate)
            if actual == new:
                safe_write(baseline, candidate)
                pending.unlink()
                return {"status": "previous_write_reconciled", "rows": len(actual)}
            if actual != old:
                raise QueueError("Uncertain prior tracker update; inspect before writing")
        else:
            if actual != old:
                raise QueueError("Generated tracker has changed outside the verified writer")
            candidate = tracker_rows(projection(settings))
            new = validated(candidate)
            if [r[:-1] for r in new] == [r[:-1] for r in old]:
                return {"status": "unchanged", "rows": len(actual)}
            safe_write(pending, candidate)
        return {
            "status": "prepared_not_written",
            "sheet_id": SHEET_ID,
            "tab": TAB,
            "range": f"A1:K{max(len(old), len(new))}",
            "new_rows": len(new),
            "old_rows": len(old),
            "fingerprint": candidate["fingerprint"],
            "pending_path": str(pending.resolve()),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("bootstrap", "prepare", "verify"))
    args = parser.parse_args()
    print(json.dumps(sync(Settings(), args.mode)))


if __name__ == "__main__":
    main()
