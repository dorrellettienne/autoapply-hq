"""Employer identity gate for the Site adapter and derived read model."""

import json
import re
import unicodedata

from ..storage.application_repository import QueueError

AMBIGUOUS = {
    "anonymous",
    "agency",
    "client",
    "confidential",
    "confidential company",
    "employer",
    "hidden",
    "n a",
    "na",
    "none",
    "null",
    "private",
    "redacted",
    "stealth",
    "tbc",
    "tbd",
    "undisclosed",
    "unknown",
    "unverified",
}


def employer_identifier(value):
    if not isinstance(value, str) or not value.strip():
        return None
    value = unicodedata.normalize("NFKD", value).lower()
    if any(unicodedata.category(char) in {"Cc", "Cf"} for char in value):
        return None
    value = "".join(char for char in value if not unicodedata.category(char).startswith("M"))
    return " ".join(re.findall(r"[^\W_]+", value)) or None


def employer_allowed(value):
    key = employer_identifier(value)
    if not key or not any(char.isalpha() for char in key) or key in AMBIGUOUS:
        return False
    compact = key.replace(" ", "")
    return (
        "ncc" not in key.split()
        and not compact.startswith("ncc")
        and "nccgroup" not in compact
        and not re.search(
            r"confidential|undisclosed|unknown|redacted|unverified|anonymous|"
            r"\b(?:stealth|recruitment agency|private client|not disclosed)\b",
            key,
        )
        and not re.search(r"[/|?]|(?:\s(?:or|on behalf of)\s)", value, flags=re.I)
    )


def vacancy_scope(vacancies, source_id=None):
    # Return identity metadata only after the SQL identity gate admits the vacancy.
    vacancies.create_function("hq_employer_allowed", 1, employer_allowed, deterministic=True)
    return {
        row_id: (hiringcafe_id, employer)
        for row_id, hiringcafe_id, employer in vacancies.execute(
            "SELECT id,json_extract(record,'$.hiringcafe_id'),json_extract(record,'$.employer') "
            "FROM vacancies WHERE json_valid(record) "
            "AND hq_employer_allowed(json_extract(record,'$.employer')) "
            "AND (? IS NULL OR id=(SELECT vacancy_id FROM vacancy_keys "
            "WHERE kind='hiringcafe' AND value=?))",
            (source_id, source_id),
        )
        if hiringcafe_id
        and alias_matches(vacancies, row_id, None, "hiringcafe", hiringcafe_id)
        and all(
            alias_matches(vacancies, row_id, employer_identifier(employer), "requisition", value)
            for (value,) in vacancies.execute(
                "SELECT value FROM vacancy_keys WHERE vacancy_id=? AND kind='requisition'",
                (row_id,),
            )
        )
    }


def application_scope(db, vacancies, allowed_vacancies):
    # Confirm the application's source identity and all stored employer-bearing aliases.
    rows = db.execute("SELECT id,hiringcafe_id FROM applications")
    result = {}
    ambiguous = set()
    for identifier, hiringcafe_id in rows:
        source = vacancies.execute(
            "SELECT vacancy_id FROM vacancy_keys WHERE kind='hiringcafe' AND value=?",
            (hiringcafe_id,),
        ).fetchone()
        if not source or source[0] not in allowed_vacancies:
            continue
        vacancy_id = source[0]
        employer = employer_identifier(allowed_vacancies[vacancy_id][1])
        aliases = db.execute(
            "SELECT kind,value FROM application_keys WHERE application_id=? "
            "AND kind IN ('requisition','hiringcafe')",
            (identifier,),
        )
        if all(
            alias_matches(vacancies, vacancy_id, employer, kind, value) for kind, value in aliases
        ):
            identity = db.execute(
                "SELECT json_extract(record,'$.id'), json_extract(record,'$.hiringcafe_id') "
                "FROM applications WHERE id=? AND json_valid(record)",
                (identifier,),
            ).fetchone()
            if identity == (identifier, hiringcafe_id):
                result[identifier] = vacancy_id
                continue
        ambiguous.add(vacancy_id)
    # An employer-bearing conflict quarantines the linked vacancy and its other applications.
    for vacancy_id in ambiguous:
        allowed_vacancies.pop(vacancy_id)
    return {key: value for key, value in result.items() if value not in ambiguous}


def alias_matches(vacancies, vacancy_id, employer, kind, value):
    if kind == "hiringcafe":
        row = vacancies.execute(
            "SELECT vacancy_id FROM vacancy_keys WHERE kind='hiringcafe' AND value=?", (value,)
        ).fetchone()
        return row == (vacancy_id,)
    try:
        parsed = json.loads(value)
        if not isinstance(parsed, list) or len(parsed) != 2:
            return False
        name, requisition = parsed
    except (ValueError, TypeError):
        return False
    return bool(requisition and employer_allowed(name) and employer_identifier(name) == employer)


def require_application(db, vacancies, app_id):
    source = db.execute("SELECT hiringcafe_id FROM applications WHERE id=?", (app_id,)).fetchone()
    allowed = vacancy_scope(vacancies, source[0]) if source else {}
    if app_id not in application_scope(db, vacancies, allowed):
        raise QueueError("Application employer is unavailable or excluded by candidate policy")
