"""Tests for local extension report handoff; temporary directory only."""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import host

url = "https://job-boards.greenhouse.io/demo/jobs/1234?source=approved"
packet = {
    "ok": True,
    "application_id": 7,
    "url": url,
    "platform": "greenhouse",
    "fields": [{"id": "field-1", "label": "Notice period", "value": "one month"}],
}
message = {
    "action": "report",
    "url": url,
    "report": {
        "unmatched": [{"id": "field-1", "status": "manual: unmatched or ambiguous"}],
        "additional_fields": [
            {"labels": ["new question?"], "type": "textarea", "required": True, "choices": []}
        ],
        "truncated": False,
    },
}
with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    with (
        patch.object(host, "ROOT", root),
        patch.object(host, "packet", return_value=packet) as read,
    ):
        result = host.save_report(message)
        read.assert_called_once_with({"action": "packet", "url": url})
        path = root / result["report_path"]
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["application_id"] == 7 and saved["url"] == url
        assert saved["trust"] == "untrusted_page_metadata_review_required"
        assert "one month" not in path.read_text(encoding="utf-8")
        bad = json.loads(json.dumps(message))
        bad["report"]["additional_fields"][0]["value"] = "private value"
        try:
            host.save_report(bad)
        except host.Refused:
            pass
        else:
            raise AssertionError("field value accepted")
        bad = json.loads(json.dumps(message))
        bad["report"]["unmatched"][0]["id"] = "other-application-field"
        try:
            host.save_report(bad)
        except host.Refused:
            pass
        else:
            raise AssertionError("unapproved field accepted")
        assert len(list(path.parent.glob("*.json"))) == 1
assert host.canonical_url(url) == url
assert host.canonical_url(
    "https://demo.wd1.myworkdayjobs.com/en-US/careers/job/X/apply?source=careers"
).endswith("?source=careers")
for bad in [
    "http://example.test/jobs/1",
    "https://user:pass@example.test/apply",
    "https://example.test:9999/apply",
]:
    try:
        host.canonical_url(bad)
    except host.Refused:
        pass
    else:
        raise AssertionError("unsafe URL accepted")
print(
    "Private report handoff, metadata-only checks, URL preservation and unsafe URL refusal passed."
)
