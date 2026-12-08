from contextlib import closing

from hiringcafe_autoapply.services.recruitment import RecruitmentWindow, import_window
from hiringcafe_autoapply.services.recruitment_receipt import receipt
from hiringcafe_autoapply.storage.application_repository import (
    APPLICATION_SCHEMA,
    ApplicationRepository,
)
from hiringcafe_autoapply.storage.database import open_database


def test_exact_window_receipt_pending_then_verified(tmp_path):
    data = {
        "version": 1,
        "source": "gmail",
        "coverage": "sample",
        "window_start": "2025-01-01T00:00:00Z",
        "window_end": "2025-01-03T00:00:00Z",
        "records": [
            {
                "locator": "abcdef01",
                "employer": "Example",
                "role": "Engineer",
                "status": "interview",
                "message_at": "2025-01-02T00:00:00Z",
            }
        ],
    }
    bundle = RecruitmentWindow.model_validate(data)
    with closing(open_database(tmp_path / "app.db", schema=APPLICATION_SCHEMA)) as db:
        assert receipt(db, bundle)["status"] == "awaiting_runner_import"
        import_window(ApplicationRepository(db), bundle)
        actual = receipt(db, bundle)
        assert actual["status"] == "import_verified"
        assert actual["counts"]["inserted"] == 1
        other = RecruitmentWindow.model_validate(data | {"window_end": "2025-01-04T00:00:00Z"})
        assert receipt(db, other)["status"] == "awaiting_runner_import"
