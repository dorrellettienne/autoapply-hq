import json
import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from hiringcafe_autoapply.config import JsonFormatter, Settings, configure_logging


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for field in Settings.model_fields:
        monkeypatch.delenv(f"HIRINGCAFE_{field.upper()}", raising=False)


def test_safe_defaults():
    settings = Settings()
    assert settings.environment == "development"
    assert settings.dry_run is True
    assert settings.timezone == "Europe/London"
    assert settings.log_level == "INFO"


def test_environment_overrides_dotenv(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(
        "HIRINGCAFE_DRY_RUN=false\nHIRINGCAFE_LOG_LEVEL=DEBUG\n", encoding="utf-8"
    )
    monkeypatch.setenv("HIRINGCAFE_DRY_RUN", "true")
    settings = Settings()
    assert settings.dry_run is True
    assert settings.log_level == "DEBUG"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("TIMEZONE", "Invalid/Timezone"),
        ("DRY_RUN", "maybe"),
        ("ENVIRONMENT", "unknown"),
        ("LOG_LEVEL", "verbose"),
    ],
)
def test_invalid_environment_values(monkeypatch, field, value):
    monkeypatch.setenv(f"HIRINGCAFE_{field}", value)
    with pytest.raises(ValidationError, match=field.lower()):
        Settings()


@pytest.mark.parametrize(("month", "offset"), [(1, "+00:00"), (7, "+01:00")])
def test_json_timestamp_tracks_london_daylight_saving(month, offset):
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    record.created = datetime(2025, month, 1, 12, tzinfo=UTC).timestamp()
    payload = json.loads(JsonFormatter(ZoneInfo("Europe/London")).format(record))
    assert payload["timestamp"].endswith(offset)
    assert payload["level"] == "INFO"
    assert payload["logger"] == "test"
    assert payload["message"] == "hello world"


def test_configure_logging_uses_settings(monkeypatch):
    configuration = {}

    def capture_configuration(**kwargs):
        configuration.update(kwargs)

    monkeypatch.setattr(logging, "basicConfig", capture_configuration)
    configure_logging(Settings(log_level="WARNING", timezone="UTC"))
    assert configuration["level"] == "WARNING"
    (handler,) = configuration["handlers"]
    assert handler.formatter.timezone.key == "UTC"
