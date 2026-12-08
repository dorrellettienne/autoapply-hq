from hiringcafe_autoapply.services import orchestration
from hiringcafe_autoapply.services.orchestration import (
    recruitment_inbox_signature,
    safe_write,
    wait_for_cycle,
)


def test_new_inbox_wakes_wait_without_second_writer(tmp_path, monkeypatch):
    before = recruitment_inbox_signature(tmp_path)
    folder = tmp_path / "recruitment-inbox"
    folder.mkdir()
    (folder / ".pending-test").write_text("not ready", encoding="utf-8")
    assert recruitment_inbox_signature(tmp_path) == before
    calls = []

    def stage_after_sleep(_):
        calls.append(1)
        safe_write(folder / "new.json", {"test": "isolated"})

    monkeypatch.setattr(orchestration, "sleep", stage_after_sleep)
    assert wait_for_cycle(tmp_path, tmp_path / "stop.request", 30, before) == (
        "recruitment_inbox_changed"
    )
    assert calls == [1]


def test_unchanged_inbox_does_not_wake_and_stop_takes_precedence(tmp_path, monkeypatch):
    folder = tmp_path / "recruitment-inbox"
    safe_write(folder / "prior.json", {"test": "isolated"})
    before = recruitment_inbox_signature(tmp_path)
    times = iter([0, 2])
    monkeypatch.setattr(orchestration, "monotonic", lambda: next(times))
    stop = tmp_path / "stop.request"
    assert wait_for_cycle(tmp_path, stop, 1, before) == "interval_elapsed"
    stop.touch()
    safe_write(folder / "second.json", {"test": "isolated"})
    times = iter([0, 0])
    assert wait_for_cycle(tmp_path, stop, 30, before) == "stop_requested"
