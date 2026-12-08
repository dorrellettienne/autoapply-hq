"""Validated runtime settings and JSON logging."""

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Load configuration when the application starts."""

    model_config = SettingsConfigDict(
        env_prefix="HIRINGCAFE_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    environment: Literal["development", "production"] = "development"
    dry_run: bool = True
    timezone: str = "Europe/London"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    database_path: Path = Path("data/hiringcafe.sqlite3")
    candidate_database_path: Path = Path("data/candidate.sqlite3")
    application_database_path: Path = Path("data/applications.sqlite3")
    assessment_max_age_days: int = Field(default=7, gt=0)
    orchestration_directory: Path = Path("data/orchestration")
    orchestration_poll_seconds: int = Field(default=900, ge=30)
    public_detail_recovery_enabled: bool = False
    employer_feed_recovery_enabled: bool = False
    bridge_client_file: Path = Path("data/bridge-oauth-client.json")
    bridge_token_file: Path = Path("data/bridge-oauth-token.json")
    bridge_workbook_id: str | None = None
    bridge_folder_id: str | None = None
    recruitment_inbox_document_id: str | None = None
    ats_structure_target: int = Field(default=80, ge=0, le=100)
    ats_max_age_days: int = Field(default=30, gt=0)
    refinement_limit: int = Field(default=2, ge=0)
    google_spreadsheet_id: str | None = None
    application_tracker_spreadsheet_id: str | None = None
    google_client_file: Path = Path("data/google-oauth-client.json")
    google_token_file: Path = Path("data/google-oauth-token.json")
    google_cv_document_id: str | None = None
    google_docs_token_file: Path = Path("data/google-docs-oauth-token.json")

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("timezone must be a valid IANA timezone name") from exc
        return value


class JsonFormatter(logging.Formatter):
    def __init__(self, timezone: ZoneInfo) -> None:
        super().__init__()
        self.timezone = timezone

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, self.timezone).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def configure_logging(settings: Settings) -> None:
    """Configure process logging at the entry point, before running application work."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(ZoneInfo(settings.timezone)))
    logging.basicConfig(level=settings.log_level, handlers=[handler], force=True)
