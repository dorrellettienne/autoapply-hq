"""Deterministic evidence plans never manufacture claims or grant approval."""

from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.services.cv_profiles import choose_profile, evidence_plan


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Junior QA Engineer", "qa"),
        ("Cyber Threat Intelligence Analyst", "security"),
        ("RPA Developer", "automation"),
        ("Junior Data Analyst", "data"),
        ("Cloud Support Engineer", "infrastructure"),
        ("Application Support Analyst", "implementation"),
        ("Backend Software Engineer", "software"),
        ("Unknown Role", "general"),
    ],
)
def test_title_selects_profile(title, expected):
    assert choose_profile(title) == expected


def item(identifier, kind, verification="self_reported", **record):
    return SimpleNamespace(
        id=identifier, verification=verification, record={"kind": kind, **record}
    )


def test_evidence_plan_is_deterministic_verbatim_and_conservative():
    records = [
        item("profile", "profile", email="private@example.test"),
        item("employment", "employment"),
        item("education", "education"),
        item("project", "project", description="Python validation"),
        item("test", "achievement", parent_id="project", statement="Implemented testing"),
        item("work", "responsibility", parent_id="employment", statement="Answered enquiries"),
        item("invented", "achievement", "inferred", parent_id="project", statement="Expert"),
        item("missing", "achievement", parent_id="missing-parent", statement="Testing"),
        item("internal", "achievement", parent_id="project", statement="Completed Week 2"),
        item("eligibility", "eligibility", right_to_work=True),
    ]
    request = SimpleNamespace(
        application_id=1,
        request_id="fixture",
        evidence=records,
        vacancy=SimpleNamespace(
            title="QA Engineer", job_family="", description="Testing and validation"
        ),
    )
    result = evidence_plan(request)
    assert result == evidence_plan(request)
    assert result["profile"] == "qa"
    assert result["preserve_evidence_ids"] == ["education", "employment", "profile"]
    assert {x["id"] for x in result["ranked_snippets"]} == {"project", "test", "work"}
    assert result["ranked_snippets"][0]["role_term_overlap"] == 1
    assert result["excluded_ids"] == ["eligibility", "internal", "invented", "missing"]
    assert "private@example.test" not in repr(result)
    assert not result["ats_verified"] and not result["ready_for_submission"]
