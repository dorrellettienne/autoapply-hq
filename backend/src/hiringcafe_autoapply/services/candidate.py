"""Candidate import and review commands. All I/O stays on the local machine."""

import json
from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from pydantic import ValidationError

from ..config import Settings
from ..models.candidate import CandidateBundle, LearningBundle, Skill, validate_catalog
from ..storage.candidate_repository import CandidateRepository, open_candidate_database

CANDIDATE_COMMANDS = {
    "candidate-profile": "Show candidate profile and contact information",
    "candidate-import": "Import a local candidate JSON bundle",
    "candidate-validate": "Validate an import or the stored candidate catalog",
    "candidate-evidence": "List candidate records and provenance",
    "candidate-skills": "List skills with their supporting evidence",
    "candidate-learning-import": "Import a local learning progress handoff",
    "candidate-learning-schema": "Print the exact learning progress JSON Schema",
    "candidate-export": "Print a version 1 candidate JSON bundle",
    "candidate-gaps": "Show unrecorded and unverified candidate information",
    "candidate-approve": "Approve and lock a local candidate record or revision",
}


def register_candidate_commands(commands) -> None:
    for name, help_text in CANDIDATE_COMMANDS.items():
        parser: ArgumentParser = commands.add_parser(name, help=help_text)
        if name == "candidate-evidence":
            parser.add_argument("--id", help="Show the revisions of one candidate record")
        if name == "candidate-validate":
            parser.add_argument(
                "--learning", action="store_true", help="Validate a learning handoff"
            )
        if name == "candidate-approve":
            parser.add_argument("id")
            parser.add_argument(
                "--revision", help="Select a retained revision instead of the active one"
            )


def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("Candidate JSON contains duplicate object keys")
        values[key] = value
    return values


def read_bundle(path: Path, *, learning: bool = False) -> CandidateBundle | LearningBundle:
    try:
        raw = json.loads(
            path.read_text(encoding="utf-8-sig"), object_pairs_hook=reject_duplicate_keys
        )
    except (OSError, UnicodeError, RecursionError, ValueError) as exc:
        raise ValueError("Unable to read valid candidate JSON") from exc
    try:
        if learning:
            bundle = LearningBundle.model_validate(raw)
            CandidateBundle(version=bundle.version, records=bundle.records)
            return bundle
        return CandidateBundle.model_validate(raw)
    except ValidationError as exc:
        raise ValueError("Candidate JSON does not match the selected version 1 schema") from exc


def run_candidate(args: Namespace, settings: Settings, emit: Callable[[object], None]) -> int:
    command = args.command
    if command == "candidate-learning-schema":
        emit(LearningBundle.model_json_schema())
        return 0
    try:
        if settings.candidate_database_path.resolve() == settings.database_path.resolve():
            raise ValueError("Candidate and vacancy databases must use separate paths")
        importing = command in {"candidate-import", "candidate-learning-import"}
        learning = command == "candidate-learning-import" or (
            command == "candidate-validate" and args.learning
        )
        if (importing or learning) and args.input is None:
            raise ValueError("This candidate command requires --input")
        bundle = None
        if importing or (command == "candidate-validate" and args.input is not None):
            bundle = read_bundle(args.input, learning=learning)
        with closing(open_candidate_database(settings.candidate_database_path)) as connection:
            repo = CandidateRepository(connection)
            if bundle is not None:
                result = repo.import_records(
                    bundle.records,
                    validate_only=command == "candidate-validate",
                    programme_id=bundle.programme_id
                    if isinstance(bundle, LearningBundle)
                    else None,
                )
                emit(result)
                return 2 if result["conflicts"] else 0
            if command == "candidate-approve":
                emit(repo.approve(args.id, args.revision))
                return 0
            entries = repo.entries()
            records = {key: item[0] for key, item in entries.items()}
            match command:
                case "candidate-validate":
                    validate_catalog(records)
                    emit({"valid": True, "records": len(records)})
                case "candidate-profile":
                    entry = entries.get("profile")
                    emit(
                        {"profile": entry[0], "approved_at": entry[2]}
                        if entry
                        else {"profile": None}
                    )
                case "candidate-evidence":
                    if args.id and args.id not in entries:
                        raise ValueError("Candidate record was not found")
                    evidence = [
                        {"record": record, "revision": rev, "approved_at": approved}
                        for key, (record, rev, approved) in entries.items()
                        if args.id is None or key == args.id
                    ]
                    if args.id:
                        evidence[0]["revisions"] = repo.revisions(args.id)
                    emit(evidence)
                case "candidate-skills":
                    emit(
                        [
                            {
                                "skill": skill,
                                "evidence": [records[ref] for ref in skill.evidence_ids],
                            }
                            for skill in records.values()
                            if isinstance(skill, Skill)
                        ]
                    )
                case "candidate-export":
                    emit(CandidateBundle(version=1, records=list(records.values())))
                case "candidate-gaps":
                    emit(
                        {
                            "missing_profile_fields": [
                                field
                                for field in ("full_name", "email", "phone", "location")
                                if getattr(records.get("profile"), field, None) is None
                            ],
                            "unrecorded_sections": sorted(
                                {
                                    "employment",
                                    "education",
                                    "certification",
                                    "skill",
                                    "project",
                                    "learning_programme",
                                    "preferences",
                                    "eligibility",
                                    "application_answer",
                                }
                                - {record.kind for record in records.values()}
                            ),
                            "unverified_records": [
                                {"id": record.id, "verification": record.verification}
                                for record in records.values()
                                if record.verification != "verified"
                            ],
                            "unknown_fields": {
                                record.id: [
                                    key
                                    for key, value in record.model_dump().items()
                                    if value is None
                                ]
                                for record in records.values()
                                if any(value is None for value in record.model_dump().values())
                            },
                        }
                    )
    except ValidationError:
        emit({"error": "Stored candidate data failed schema validation"})
        return 1
    except ValueError as exc:
        emit({"error": str(exc)})
        return 1
    return 0
