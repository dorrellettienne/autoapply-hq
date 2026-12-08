from types import SimpleNamespace

import pytest
from test_hybrid_ats import DESCRIPTION, FINAL, ORIGINAL, sample

from hiringcafe_autoapply.models.materials import ATSReport
from hiringcafe_autoapply.services.ats_baseline import (
    export_text,
    native_master_text,
    original_text,
)
from hiringcafe_autoapply.services.hybrid_ats import build_stage, validate_hybrid
from hiringcafe_autoapply.services.master_cv import master_source
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.fixture
def master():
    return {
        "documentId": "synthetic-master",
        "revisionId": "revision-a",
        "body": {
            "content": [
                {
                    "startIndex": 1,
                    "paragraph": {"elements": [{"textRun": {"content": "WORK EXPERIENCE\n"}}]},
                },
                {
                    "startIndex": 20,
                    "paragraph": {
                        "paragraphStyle": {"bullet": {}},
                        "elements": [{"textRun": {"content": "Python and Git.\n"}}],
                    },
                },
            ]
        },
    }


def test_same_native_export_with_bullets_and_no_master_writes(master):
    settings = SimpleNamespace(google_cv_document_id=master["documentId"])
    calls = []

    def call(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return b"\xef\xbb\xbfWORK EXPERIENCE\r\n\r\n* Python and Git.\r\n"

    client = SimpleNamespace(document=lambda _: master, call=call)
    expected = master_source(master)["fingerprint"]
    assert original_text(settings, 2, expected, master=master) == "WORK EXPERIENCE\nPython and Git."
    assert (
        original_text(settings, 3, expected, client=client, master=master)
        == "WORK EXPERIENCE\n\n* Python and Git."
    )
    assert len(calls) == 1 and calls[0][0] == "GET"
    assert calls[0][2] == {"params": {"mimeType": "text/plain"}, "binary": True}


def test_missing_bullets_and_changed_revision_fail_closed(master):
    settings = SimpleNamespace(google_cv_document_id=master["documentId"])
    expected = master_source(master)["fingerprint"]
    client = SimpleNamespace(document=lambda _: master, call=lambda *a, **k: b"Python and Git.")
    with pytest.raises(QueueError, match="bullet order"):
        native_master_text(settings, client, master, expected)
    replies = iter([master, master | {"revisionId": "revision-b"}])
    client.document = lambda _: next(replies)
    client.call = lambda *a, **k: b"* Python and Git."
    with pytest.raises(QueueError, match="changed during"):
        native_master_text(settings, client, master, expected)


def test_v3_exact_initial_native_export_bound_and_v2_unchanged():
    legacy = sample()
    legacy_before = ATSReport.model_validate(legacy).canonical()
    data = sample()
    data["version"] = 3
    provenance = data["hybrid_review"]
    baseline = "* " + ORIGINAL
    new = build_stage(
        DESCRIPTION, baseline, provenance["keyword_terms"], provenance["initial_structure_result"]
    )
    data["initial"] = new["stage"]
    provenance["initial_structure_receipt"] = new["structure_receipt"]
    request = SimpleNamespace(vacancy=SimpleNamespace(description=DESCRIPTION))
    report = ATSReport.model_validate(data)
    validate_hybrid(report, request, FINAL, baseline)
    with pytest.raises(QueueError, match="keyword results"):
        validate_hybrid(report, request, FINAL, ORIGINAL)
    assert report.version == 3
    assert ATSReport.model_validate(legacy).version == 2
    assert ATSReport.model_validate(legacy).canonical() == legacy_before


@pytest.mark.parametrize("blob", [b"", b"   ", b"\x00"])
def test_invalid_export(blob):
    with pytest.raises(QueueError):
        export_text(blob)
