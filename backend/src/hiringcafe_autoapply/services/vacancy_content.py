"""Reject empty, heading-only and access-error job descriptions."""

import re

HEADINGS = {
    "key",
    "responsibilities",
    "responsibility",
    "requirements",
    "qualifications",
    "description",
    "job",
    "about",
    "role",
    "duties",
    "skills",
    "benefits",
    "overview",
    "essential",
    "desirable",
    "the",
    "and",
    "our",
    "your",
    "you",
}
ERRORS = (
    "access denied",
    "enable javascript",
    "just a moment",
    "page not found",
    "sign in to view",
    "description unavailable",
)


def description_has_role_content(value):
    if not isinstance(value, str):
        return False
    words = re.findall(r"[^\W\d_]+", value.casefold(), re.UNICODE)
    text = " ".join(words)
    if len(words) < 2 or (len(words) < 30 and any(error in text for error in ERRORS)):
        return False
    return any(word not in HEADINGS for word in words)
