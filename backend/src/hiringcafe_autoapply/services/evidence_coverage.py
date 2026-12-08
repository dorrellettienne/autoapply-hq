"""Read-only coverage audit: exact master claims vs scoped candidate evidence."""

import argparse
import json
from datetime import UTC, datetime

from ..config import Settings
from ..integrations.google_docs import read_master_cv
from ..models.application import fingerprint
from ..storage.application_repository import QueueError
from .bridge import PreparationPolicy
from .master_cv import Proposal, master_source, read_paragraphs
from .orchestration import safe_write
from .worker_claim import open_queue

CONTRIBUTIONS = {"responsibility", "achievement"}
TRUSTED = {"self_reported", "verified"}


def bullet_coverage(master, evidence, *, available=None):
    """Exact matches only. Missing exact match is not proof of an unsupported claim.

    Use the source parser to establish employment/project parentage. Never treat a
    profile, job title, or another activity with matching wording as direct proof.
    Only scoped IDs are provided to a hosted worker. The wider local review can
    identify existing catalog records which would need explicit scope approval.
    """
    source = master_source(master)
    rows = read_paragraphs(master)
    proposal = Proposal(
        f"https://docs.google.com/document/d/{source['document_id']}/edit",
        source["fingerprint"],
        datetime.now(UTC),
    ).build(rows)
    parents = {}
    for record in proposal.records:
        if record.kind not in CONTRIBUTIONS:
            continue
        for ref in record.references:
            if ref.label == "Google Docs paragraph":
                parents[ref.locator] = record.parent_id

    def scoped_map(records):
        return {
            item["id"]: item["record"]
            for item in records
            if item["record"].get("kind") in CONTRIBUTIONS
            and item["record"].get("verification") in TRUSTED
            and item.get("verification") in TRUSTED
        }

    scoped = scoped_map(evidence)
    catalog = scoped_map(available or [])
    report = []
    for i, row in enumerate(rows):
        if not row["bullet"]:
            continue
        parent = parents.get(row["locator"])
        text = row["text"]

        def exact(records, parent=parent, text=text):
            return sorted(
                key
                for key, item in records.items()
                if parent and item.get("parent_id") == parent and item.get("statement") == text
            )

        allowed = exact(scoped)
        excluded = [key for key in exact(catalog) if key not in scoped]
        record = {
            "index": i,
            "text": text,
            "parent_id": parent,
            "exact_evidence_ids": allowed,
            "status": "exact_scoped_match" if allowed else "semantic_review_required",
        }
        if available is not None:
            record["catalog_only_evidence_ids"] = excluded
            if excluded and not allowed:
                record["status"] = "existing_evidence_outside_scope"
        report.append(record)
    return report


def audit(settings):
    with open_queue(settings) as queue:
        row = queue.repo.db.execute(
            "SELECT id,payload FROM bridge_policies WHERE active=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            raise QueueError("No active preparation policy")
        policy = PreparationPolicy.model_validate_json(row[1])
        if (
            policy.expires_at <= datetime.now(UTC)
            or policy.master_document_id != settings.google_cv_document_id
            or policy.private_folder_id != settings.bridge_folder_id
        ):
            raise QueueError("Preparation policy changed or expired")
        evidence = queue.candidates.evidence(policy.evidence_ids)
        available = [
            {
                "id": key,
                "verification": record.verification,
                "record": record.model_dump(mode="json"),
            }
            for key, (record, _, _) in queue.candidates.entries.items()
            if record.kind in CONTRIBUTIONS and record.verification in TRUSTED
        ]
        master = read_master_cv(settings)
    coverage = bullet_coverage(master, evidence, available=available)
    omitted = sorted(
        {
            key
            for r in coverage
            if r["status"] == "existing_evidence_outside_scope"
            for key in r["catalog_only_evidence_ids"]
        }
    )
    body = {
        "version": 1,
        "policy_id": row[0],
        "policy_fingerprint": fingerprint(policy.model_dump(mode="json")),
        "master_fingerprint": master_source(master)["fingerprint"],
        "coverage": coverage,
        "proposed_additional_evidence_ids": omitted,
        "status": "proposal_only",
        "policy_changed": False,
    }
    return body | {"proposal_fingerprint": fingerprint(body)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    s = Settings()
    result = audit(s)
    path = s.orchestration_directory / "evidence-coverage" / "latest.json"
    safe_write(path, result)
    print(
        json.dumps(
            {
                "status": result["status"],
                "policy_id": result["policy_id"],
                "exact_scoped": sum(
                    r["status"] == "exact_scoped_match" for r in result["coverage"]
                ),
                "outside_scope": sum(
                    r["status"] == "existing_evidence_outside_scope" for r in result["coverage"]
                ),
                "semantic_review": sum(
                    r["status"] == "semantic_review_required" for r in result["coverage"]
                ),
                "proposed_additional_evidence_ids": result["proposed_additional_evidence_ids"],
                "proposal_fingerprint": result["proposal_fingerprint"],
                "policy_changed": False,
            }
        )
    )


if __name__ == "__main__":
    main()
