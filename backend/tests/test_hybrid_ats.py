from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.models.application import fingerprint
from hiringcafe_autoapply.models.materials import ATSReport
from hiringcafe_autoapply.services.hybrid_ats import build_stage, keyword_check, validate_hybrid
from hiringcafe_autoapply.storage.application_repository import QueueError

DESCRIPTION = "Python, SQL, automated testing, C++ and Git."
ORIGINAL = "Python and Git."
FINAL = "Developed automated testing in Python.\nUsed Git."
TERMS = ["Python", "SQL", "automated testing", "C++", "Git"]
STRUCTURE = {"score": 86, "grade": "Good", "checks": [], "top_fixes": []}


def sample():
    initial = build_stage(DESCRIPTION, ORIGINAL, TERMS, STRUCTURE)
    final = build_stage(DESCRIPTION, FINAL, TERMS, STRUCTURE)
    stamp = datetime.now(UTC)
    return {
        "version": 2,
        "provider": "hybrid_ats",
        "source_request_id": "1" * 64,
        "job_description_fingerprint": fingerprint(DESCRIPTION),
        "materials_fingerprint": "2" * 64,
        "initial": initial["stage"],
        "final": final["stage"],
        "bullet_review": {
            "average_score": 85,
            "common_issues": [],
            "formula": "Relevance, evidence, specificity and clarity",
            "bullets": [
                {
                    "original": "Developed automated testing in Python.",
                    "draft": "Developed automated testing in Python.",
                    "score": 90,
                },
                {"original": "Used Git.", "draft": "Used Git.", "score": 80},
            ],
        },
        "initial_assessed_at": stamp.isoformat(),
        "final_assessed_at": stamp.isoformat(),
        "hybrid_review": {
            "structure_provider": "ats_resume_checker",
            "keyword_provider": "python_exact_terms_v1",
            "bullet_provider": "chatgpt_structured_self_review",
            "review_mode": "non_independent",
            "keyword_terms": TERMS,
            "reviewed_text_fingerprint": fingerprint(FINAL),
            "bullet_outcome": "supported",
            "initial_structure_receipt": initial["structure_receipt"],
            "final_structure_receipt": final["structure_receipt"],
            "initial_structure_result": STRUCTURE.copy(),
            "final_structure_result": STRUCTURE.copy(),
        },
    }


def test_keyword_exact_terms_and_boundary():
    r = keyword_check(DESCRIPTION, "NoSQL; automated\ntesting; C++; GITHUB", TERMS)
    assert r["matched_keywords"] == ["automated testing", "C++"]
    assert r["keyword_match_rate"] == 40
    with pytest.raises(QueueError, match="vacancy title or exact job description"):
        keyword_check(DESCRIPTION, FINAL, ["Kubernetes"])
    assert keyword_check(
        "Support users", "Relevant experience", ["ITS Support Engineer"], "ITS Support Engineer"
    )["missing_keywords"] == ["ITS Support Engineer"]
    with pytest.raises(QueueError, match="distinct"):
        keyword_check(DESCRIPTION, FINAL, ["Python", "python"])


def test_hybrid_provenance_and_legacy_serialization():
    data = sample()
    report = ATSReport.model_validate(data)
    assert report.model_dump(mode="json")["hybrid_review"]["review_mode"] == "non_independent"
    old = data | {"version": 1, "provider": "ats_resume_checker"}
    old.pop("hybrid_review")
    legacy = ATSReport.model_validate(old)
    assert "hybrid_review" not in legacy.canonical()
    assert "hybrid_review" not in legacy.model_dump(mode="json")
    with pytest.raises(ValueError, match="Hybrid ATS"):
        ATSReport.model_validate(data | {"hybrid_review": None})
    with pytest.raises(ValueError, match="Legacy ATS"):
        ATSReport.model_validate(data | {"version": 1})


def test_hybrid_recomputes_keyword_results_and_checks_bullets():
    request = SimpleNamespace(vacancy=SimpleNamespace(description=DESCRIPTION))
    data = sample()
    validate_hybrid(ATSReport.model_validate(data), request, FINAL, ORIGINAL)
    data["final"]["keyword_match_rate"] = 100
    with pytest.raises(QueueError, match="keyword results"):
        validate_hybrid(ATSReport.model_validate(data), request, FINAL, ORIGINAL)
    data = sample()
    data["bullet_review"]["bullets"][0]["original"] = "Made up claim."
    with pytest.raises(QueueError, match="exact final CV"):
        validate_hybrid(ATSReport.model_validate(data), request, FINAL, ORIGINAL)
    data = sample()
    data["hybrid_review"]["final_structure_result"]["score"] = 99
    with pytest.raises(QueueError, match="structural receipt"):
        validate_hybrid(ATSReport.model_validate(data), request, FINAL, ORIGINAL)
    data = sample()
    data["hybrid_review"]["bullet_outcome"] = "needs_review"
    with pytest.raises(QueueError, match="candidate reconciliation"):
        validate_hybrid(ATSReport.model_validate(data), request, FINAL, ORIGINAL)


def test_missing_structural_plugin_result_is_not_invented():
    with pytest.raises(QueueError, match="structural response"):
        build_stage(DESCRIPTION, FINAL, TERMS, {"score": 80})


def test_registered_durable_review_reuses_exact_evidence(monkeypatch, tmp_path):
    import json
    import sqlite3

    from hiringcafe_autoapply.models.native_cv import NativeHostedDraft, seal_native
    from hiringcafe_autoapply.services import quality
    from hiringcafe_autoapply.services.cv_handoff import path
    from hiringcafe_autoapply.services.orchestration import safe_write
    from hiringcafe_autoapply.storage.application_repository import APPLICATION_SCHEMA

    settings = SimpleNamespace(orchestration_directory=tmp_path)
    did, rid, source = "a" * 64, "b" * 64, "1" * 64
    cv = "* Developed automated testing in Python.\n* Used Git."
    data = sample()
    stage = build_stage(DESCRIPTION, cv, TERMS, STRUCTURE)["stage"]
    data["final"] = stage
    data["hybrid_review"]["reviewed_text_fingerprint"] = fingerprint(cv)
    for bullet in data["bullet_review"]["bullets"]:
        bullet["original"] = "* " + bullet["original"]
        bullet["draft"] = bullet["original"]
    native = seal_native(
        NativeHostedDraft(
            source_request_id=source,
            cv_content=cv,
            evidence_ids=["e"],
            claim_evidence=[{"text": line, "evidence_ids": ["e"]} for line in cv.splitlines()],
            native_document={
                "master_document_id": "test-master",
                "master_revision": "original",
                "source_fingerprint": "c" * 64,
                "copy_identity": {
                    "document_id": "test-copy",
                    "document_url": "https://docs.google.com/document/d/test-copy/edit",
                    "title": "Synthetic CV",
                    "folder_id": "private-test",
                    "mime_type": "application/vnd.google-apps.document",
                    "private": True,
                },
                "edited_revision": "edited",
                "export_fingerprints": {ext: "d" * 64 for ext in ("docx", "pdf", "txt")},
                "final_ats_fingerprint": fingerprint(stage),
            },
        )
    )
    digest = fingerprint(native.model_dump(mode="json"))
    data["materials_fingerprint"] = digest
    report = ATSReport.model_validate(data)
    report_data = report.model_dump(mode="json")
    monkeypatch.setattr(quality, "load_materials", lambda *args: (digest, native))
    monkeypatch.setattr(
        quality, "latest_ats", lambda *args: ({"report": report}, datetime.now(UTC).isoformat())
    )
    body = {
        "version": 1,
        "request_id": rid,
        "request_fingerprint": "e" * 64,
        "kind": "preparation",
        "published_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "status": "completed",
        "error_code": None,
        "payload": {
            "native_response": native.model_dump(mode="json"),
            "ats_report": report_data,
            "export_manifest": {
                "version": 1,
                "dispatch_id": did,
                "application_id": 1,
                "materials_version": 1,
                "document_id": "test-copy",
                "document_revision": "edited",
                "ats_report_fingerprint": fingerprint(report_data),
                "files": {
                    ext: {
                        "file_id": ext,
                        "revision_id": "revision",
                        "mime_type": "test",
                        "size": 1,
                        "sha256": "d" * 64,
                    }
                    for ext in ("docx", "pdf", "txt")
                },
            },
        },
    }
    response_id = fingerprint(body)
    envelope = body | {"response_id": response_id}
    receipt = {
        "request_id": rid,
        "dispatch_id": did,
        "status": "registered",
        "response_id": response_id,
    }
    with sqlite3.connect(":memory:") as db:
        db.executescript(APPLICATION_SCHEMA)
        db.execute(
            "INSERT INTO orchestration_requests VALUES (?,?)",
            (
                rid,
                json.dumps(
                    {"application_id": 1, "payload": {"preparation": {"request_id": source}}}
                ),
            ),
        )
        db.execute(
            "INSERT INTO orchestration_responses VALUES (?,?,?,?)",
            (response_id, rid, "completed", json.dumps(envelope)),
        )
        db.execute(
            "INSERT INTO bridge_dispatches VALUES (?,?,?,?,?,?)",
            (did, rid, 1, 1, "completed", "{}"),
        )
        queue = SimpleNamespace(repo=SimpleNamespace(db=db))
        app = SimpleNamespace(id=1, materials_version=1)
        assert not quality.durable_evidence_review(settings, queue, app)
        safe_write(path(settings, did, "receipts"), receipt | {"status": "published"})
        assert not quality.durable_evidence_review(settings, queue, app)
        safe_write(path(settings, did, "receipts"), receipt)
        assert quality.durable_evidence_review(settings, queue, app)
        assert not quality.durable_evidence_review(
            settings, queue, SimpleNamespace(id=1, materials_version=2)
        )
        safe_write(path(settings, did, "receipts"), receipt | {"response_id": "f" * 64})
        assert not quality.durable_evidence_review(settings, queue, app)

        # A completed legacy direct bridge import is independently verifiable.
        # Reuse the same exact registered native CV and ATS response, with a
        # fingerprinted request and authoritative completed dispatch.
        path(settings, did, "receipts").unlink()
        request_body = {
            "version": 1,
            "kind": "preparation",
            "application_id": 1,
            "hiringcafe_id": "synthetic-job",
            "payload": {"preparation": {"request_id": source}, "expected_version": 0},
        }
        legacy_rid = fingerprint(request_body)
        request = request_body | {
            "request_id": legacy_rid,
            "request_fingerprint": legacy_rid,
            "created_at": body["published_at"],
        }
        legacy_body = body | {"request_id": legacy_rid, "request_fingerprint": legacy_rid}
        legacy_id = fingerprint(legacy_body)
        dispatch = {
            "id": did,
            "request_id": legacy_rid,
            "request_fingerprint": legacy_rid,
            "version": 2,
            "worker": "hosted-chatgpt",
            "claim_nonce": "9" * 64,
        }
        db.execute("DELETE FROM orchestration_responses")
        db.execute("DELETE FROM bridge_dispatches")
        db.execute("DELETE FROM orchestration_requests")
        db.execute(
            "INSERT INTO orchestration_requests VALUES (?,?)", (legacy_rid, json.dumps(request))
        )
        db.execute(
            "INSERT INTO orchestration_responses VALUES (?,?,?,?)",
            (
                legacy_id,
                legacy_rid,
                "completed",
                json.dumps(legacy_body | {"response_id": legacy_id}),
            ),
        )
        db.execute(
            "INSERT INTO bridge_dispatches VALUES (?,?,?,?,?,?)",
            (did, legacy_rid, 1, 1, "completed", json.dumps(dispatch)),
        )
        app.hiringcafe_id = "synthetic-job"
        app.materials_fingerprint = digest
        queue.repo.history = lambda _: [
            {
                "action": "materials_registered",
                "version": 1,
                "fingerprint": digest,
                "source_request_id": source,
            }
        ]
        queue.load_request = lambda *_: SimpleNamespace()
        monkeypatch.setattr(type(native), "validate_against", lambda *_: None)
        monkeypatch.setattr(quality, "validate_materials_policy", lambda *_: [])
        monkeypatch.setattr(quality, "exports_unchanged", lambda *_: True)
        assert quality.durable_evidence_review(settings, queue, app)
        safe_write(path(settings, did, "contexts"), {"synthetic": True})
        assert not quality.durable_evidence_review(settings, queue, app)
        path(settings, did, "contexts").unlink()
        monkeypatch.setattr(quality, "exports_unchanged", lambda *_: False)
        assert not quality.durable_evidence_review(settings, queue, app)
        monkeypatch.setattr(quality, "exports_unchanged", lambda *_: True)
        queue.repo.history = lambda _: []
        assert not quality.durable_evidence_review(settings, queue, app)
