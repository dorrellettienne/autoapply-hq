from copy import deepcopy

import pytest

from hiringcafe_autoapply.services.cv_template_fixture import BULLETS, ORIGINAL, REPO
from hiringcafe_autoapply.services.worker_native_edit import (
    PROJECT,
    assert_readback,
    batch_requests,
    proposed,
    utf16,
)
from hiringcafe_autoapply.storage.application_repository import QueueError


@pytest.fixture
def rows():
    return [
        {
            "text": text,
            "bullet": i in BULLETS,
            "links": [{"label": "GitHub Project Link", "locator": REPO}] if i == PROJECT else [],
        }
        for i, text in enumerate(ORIGINAL)
    ]


def draft(*extras):
    return {
        "copy_revision": "test-revision",
        "edits": [
            {"index": 1, "text": "Synthetic technical candidate", "evidence_ids": ["e"]},
            {"index": 4, "text": "Synthetic revised overview.", "evidence_ids": ["e"]},
            *extras,
        ],
    }


def test_protected_template_and_project(rows):
    edits, expected, repo = proposed(rows, draft(), {"e"})
    assert set(edits) == {1, 4, PROJECT}
    assert expected[12:16] == ORIGINAL[12:16]
    assert expected[21:25] == ORIGINAL[21:25]
    assert expected[PROJECT].endswith("GitHub Project Link: Link")
    assert repo == REPO


@pytest.mark.parametrize(
    "index,text,evidence",
    [
        (13, "Changed history", ["e"]),
        (22, "Changed education", ["e"]),
        (25, "One cell only", ["e"]),
        (7, "Unsupported evidence", ["unknown"]),
        (7, "Internal Lock In programme", ["e"]),
        (7, "Two\nparagraphs", ["e"]),
        (7, "https://github.com/example/private", ["e"]),
    ],
)
def test_invalid_edits_rejected(rows, index, text, evidence):
    with pytest.raises(QueueError):
        proposed(rows, draft({"index": index, "text": text, "evidence_ids": evidence}), {"e"})


def test_template_drift_rejected(rows):
    rows[12]["text"] = "Different section"
    with pytest.raises(QueueError, match="Unrecognised"):
        proposed(rows, draft(), {"e"})


def test_readback_requires_protected_content_and_exact_link(rows):
    _, expected, repo = proposed(rows, draft(), {"e"})
    after = deepcopy(rows)
    for i, r in enumerate(after):
        r["text"] = expected[i]
    after[PROJECT]["links"] = [{"label": "Link", "locator": repo}]
    assert_readback(rows, after, expected, repo)
    after[13]["text"] = "Different employer"
    with pytest.raises(QueueError, match="readback"):
        assert_readback(rows, after, expected, repo)


def test_utf16_project_link_positions_after_multiple_edits(rows):
    edits, expected, repo = proposed(
        rows,
        draft(
            {
                "index": 7,
                "text": "Synthetic revised responsibility \U0001f600.",
                "evidence_ids": ["e"],
            }
        ),
        {"e"},
    )
    nodes = []
    start = 1
    for row in rows:
        text = row["text"] + "\n"
        nodes.append(
            {"startIndex": start, "paragraph": {"elements": [{"textRun": {"content": text}}]}}
        )
        start += utf16(text)
    doc = {
        "tabs": [{"tabProperties": {"tabId": "test"}, "documentTab": {"body": {"content": nodes}}}]
    }
    requests = batch_requests(doc, rows, edits, repo)
    link = requests[-1]["updateTextStyle"]
    final_start = 1 + sum(utf16(x + "\n") for x in expected[:PROJECT])
    end = final_start + utf16(expected[PROJECT])
    assert link["range"] == {"startIndex": end - 4, "endIndex": end, "tabId": "test"}
    assert link["textStyle"] == {"link": {"url": REPO}}
