from datetime import UTC, datetime

from test_master_cv import synthetic_cv

from hiringcafe_autoapply.services.evidence_coverage import bullet_coverage
from hiringcafe_autoapply.services.master_cv import Proposal, master_source, read_paragraphs


def test_distinguish_scoped_missing_and_catalog_only_exact_claims():
    doc = synthetic_cv()
    proposal = Proposal(
        "https://docs.google.com/document/d/synthetic_e1b8b56ea6af40d9286d3f4f28/edit",
        master_source(doc)["fingerprint"],
        datetime.now(UTC),
    ).build(read_paragraphs(doc))
    records = [
        {"id": r.id, "verification": r.verification, "record": r.model_dump(mode="json")}
        for r in proposal.records
        if r.kind in {"responsibility", "achievement"}
    ]
    by_statement = {r["record"]["statement"]: r for r in records}
    first = by_statement["Maintain services"]
    second = by_statement["Improved build time"]
    # Matching wording from a different activity is not direct evidence.
    wrong = second | {"record": second["record"] | {"parent_id": "wrong-parent"}}
    rows = bullet_coverage(doc, [first, wrong], available=records)
    lookup = {r["text"]: r for r in rows}
    assert lookup["Maintain services"]["status"] == "exact_scoped_match"
    # A mismatched same ID is not offered for automatic inclusion.
    assert lookup["Improved build time"]["status"] == "semantic_review_required"
    clean = bullet_coverage(doc, [first], available=records)
    lookup = {r["text"]: r for r in clean}
    assert lookup["Improved build time"]["status"] == "existing_evidence_outside_scope"
    assert lookup["Improved build time"]["catalog_only_evidence_ids"] == [second["id"]]
    scoped = bullet_coverage(doc, [first])
    assert all("catalog_only_evidence_ids" not in r for r in scoped)
    assert {r["status"] for r in scoped} == {"exact_scoped_match", "semantic_review_required"}


def test_untrusted_record_never_establishes_exact_match():
    doc = synthetic_cv()
    proposal = Proposal(
        "https://docs.google.com/document/d/synthetic_e1b8b56ea6af40d9286d3f4f28/edit",
        master_source(doc)["fingerprint"],
        datetime.now(UTC),
    ).build(read_paragraphs(doc))
    record = next(r for r in proposal.records if r.kind == "responsibility")
    item = {"id": record.id, "verification": "inferred", "record": record.model_dump(mode="json")}
    rows = bullet_coverage(doc, [item])
    assert all(not r["exact_evidence_ids"] for r in rows)
