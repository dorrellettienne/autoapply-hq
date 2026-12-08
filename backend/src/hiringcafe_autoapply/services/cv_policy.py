"""Checks for employer-facing learning language and GitHub project links."""

import json
import re
import unicodedata
from urllib.request import Request, urlopen

from ..models.application import PreparationRequest, PreparationResponse
from ..models.materials import HostedDraft
from ..models.native_cv import NativeHostedResponse
from ..storage.application_repository import QueueError

PROJECT_LABEL = "GitHub Project Link: "
PROJECT_FIELD = re.compile(r"\bGitHub\s+Project\s+Link\b", re.I)
REPOSITORY = re.compile(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)", re.I | re.ASCII)
GITHUB_PROJECT_URL = re.compile(
    r"(?<![\w.-])(?:https?://)?(?:www\.)?github\.com/[^/\s]+/[^/\s]+", re.I
)
INTERNAL_LEARNING = re.compile(
    r"\b(?:lock[ -]*in|w\d{1,2}[ -]*d\d{1,2}"
    r"|week[ -]*\d+(?:[ -]*(?:session|day)[ -]*\d+)?"
    r"|(?:session|curriculum|module)[ #:-]*\d+)\b",
    re.I,
)
PROFICIENCY_CLAIM = re.compile(
    r"\b(?:expert(?:ise)?|proficien\w+|advanced|master(?:ed|y)"
    r"|(?:commercial|professional|production) experience)\b",
    re.I,
)


def normalized(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    return re.sub(r"[\s\u2010-\u2015]+", " ", value).strip()


def contains_label(text: str, label: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(normalized(label))}(?!\w)", normalized(text), re.I))


def repository_links(request: PreparationRequest, cv: str) -> dict[str, set[str]]:
    projects: dict[str, set[str]] = {}
    for item in request.evidence:
        record = item.record
        name = record.get("name", "")
        if record.get("kind") != "project" or not name:
            continue
        if not contains_label(cv, name):
            continue
        locators = [ref.get("locator", "") for ref in record.get("references", [])]
        locators.append(record.get("source", {}).get("locator", "") or "")
        urls = {url.casefold() for url in locators if REPOSITORY.fullmatch(url)}
        if urls:
            projects[name] = urls
    return projects


def validate_materials_policy(
    response: PreparationResponse, request: PreparationRequest
) -> dict[str, set[str]]:
    cv = response.cv_content or ""
    other = [response.cover_letter or "", *(answer.text for answer in response.answers)]
    internal_ids = set()
    learning_only = set()
    for item in request.evidence:
        record = item.record
        if record.get("kind") in {"learning_programme", "learning_session"}:
            internal_ids.update(value for value in (item.id, record.get("programme_id")) if value)
            learning_only.add(item.id)
        if record.get("context") in {"academic_learning", "personal_project"}:
            learning_only.add(item.id)
    for material in (cv, *other):
        content = normalized(material)
        if INTERNAL_LEARNING.search(content) or any(
            contains_label(content, identifier) for identifier in internal_ids
        ):
            raise QueueError("Employer materials expose internal learning labels or identifiers")
        if GITHUB_PROJECT_URL.search(content):
            raise QueueError("Embed GitHub repository URLs in the native CV Link text")
    if isinstance(response, HostedDraft) and any(
        set(claim.evidence_ids) <= learning_only and PROFICIENCY_CLAIM.search(claim.text)
        for claim in response.claim_evidence
    ):
        raise QueueError("Learning and personal-project evidence cannot establish proficiency")
    if any(PROJECT_FIELD.search(material) for material in other):
        raise QueueError("Put GitHub project hyperlink fields in the native CV")
    projects = repository_links(request, cv)
    if (projects or PROJECT_FIELD.search(cv)) and not isinstance(response, NativeHostedResponse):
        raise QueueError("GitHub project hyperlinks require native CV verification")
    return projects


def project_anchors(paragraphs, projects: dict[str, set[str]]) -> list[str]:
    """Each paragraph contains ordered (visible text, hyperlink URL) runs."""
    found = []
    matched = set()
    for runs in paragraphs:
        line = "".join(text for text, _ in runs)
        prefix = ""
        count = 0
        for text, url in runs:
            if url and GITHUB_PROJECT_URL.fullmatch(url):
                if (
                    not REPOSITORY.fullmatch(url)
                    or text != "Link"
                    or not prefix.endswith(PROJECT_LABEL)
                ):
                    raise QueueError("Use GitHub Project Link: Link with only Link hyperlinked")
                for name, allowed in projects.items():
                    if contains_label(line, name):
                        if url.casefold() not in allowed:
                            raise QueueError(
                                "GitHub project hyperlink differs from candidate evidence"
                            )
                        matched.add(name)
                found.append(url)
                count += 1
            prefix += text
        if len(PROJECT_FIELD.findall(line)) != count:
            raise QueueError("A GitHub Project Link field is missing its repository hyperlink")
    if projects.keys() - matched:
        raise QueueError("A GitHub project in the CV is missing its repository hyperlink")
    return found


def verify_public_repository(url: str) -> None:
    match = REPOSITORY.fullmatch(url)
    if not match:
        raise QueueError("GitHub links must identify a repository directly")
    owner, repo = match.groups()
    endpoint = f"https://api.github.com/repos/{owner}/{repo}"
    request = Request(endpoint, headers={"Accept": "application/vnd.github+json"})
    try:
        with urlopen(request, timeout=10) as response:
            data = json.load(response)
        if (
            data.get("private") is not False
            or data.get("visibility") != "public"
            or data.get("full_name", "").casefold() != f"{owner}/{repo}".casefold()
        ):
            raise ValueError("repository is not public at the supplied address")
    except (OSError, ValueError, AttributeError) as exc:
        raise QueueError("GitHub repository could not be verified as publicly accessible") from exc
