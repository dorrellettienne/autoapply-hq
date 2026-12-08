import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hiringcafe_autoapply.integrations.google_bridge import GoogleBridge, ProviderError
from hiringcafe_autoapply.models.application import State, fingerprint
from hiringcafe_autoapply.models.orchestration import OrchestrationRequest
from hiringcafe_autoapply.services.bridge import (
    check_claim,
    dispatch_state,
    ensure_document,
    grant_hourly_claim,
    publish_lease_grant,
    queued_request_expiry,
    receive,
    reserve_dispatch,
    sync_bridge,
)
from hiringcafe_autoapply.services.native_cv import retire_failed_reservation
from hiringcafe_autoapply.services.orchestration import issue_request, request_status
from hiringcafe_autoapply.storage.application_repository import (
    APPLICATION_SCHEMA,
    ApplicationRepository,
    QueueError,
)


def test_revoked_bridge_token_becomes_actionable_provider_error_without_crashing_runner():
    from google.auth.exceptions import RefreshError

    from hiringcafe_autoapply.integrations.google_bridge import GoogleBridge
    from hiringcafe_autoapply.integrations.hiringcafe import ProviderError

    def expired(*args, **kwargs):
        raise RefreshError("synthetic revoked token")

    client = GoogleBridge(SimpleNamespace(request=expired), SimpleNamespace(
        bridge_workbook_id="book", bridge_folder_id="folder", google_spreadsheet_id="source",
        application_tracker_spreadsheet_id="tracker", google_cv_document_id="master",
    ))
    with pytest.raises(ProviderError, match="bridge-check --authorize"):
        client.call("GET", "https://www.googleapis.com/drive/v3/files/synthetic")


def test_hourly_claim_survives_delayed_pickup_and_restart(repo, monkeypatch):
    stamp = datetime.now(UTC)
    item = request(stamp)
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.now", lambda: stamp)
    offer = reserve_dispatch(repo, item, "worker", 2, hourly=True)
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='published'")
        db.execute(
            "INSERT INTO bridge_operations VALUES (?,?)",
            (fingerprint(["response-slot", offer["id"]]), "slot"),
        )
    stamp += timedelta(hours=26)
    assert stamp < queued_request_expiry(item)
    assert dispatch_state(item, offer, "published", stamp) == "awaiting_claim"
    envelope = SimpleNamespace(request_id=item.request_id)
    with pytest.raises(QueueError, match="no active"):
        check_claim(repo, offer, envelope)
    client = SimpleNamespace(
        private=lambda *args, **kwargs: None,
        text=lambda _: json.dumps({"dispatch": offer, "claim_nonce": "a" * 64}),
    )
    queue = SimpleNamespace(repo=repo)
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.screening_evidence.validate_screening_context",
        lambda *args: {},
    )
    assert not grant_hourly_claim(queue, None, client, item, "other", offer)
    assert grant_hourly_claim(queue, None, client, item, "worker", offer)
    assert not grant_hourly_claim(queue, None, client, item, "worker", offer)
    grant = reserve_dispatch(repo, item, "worker", 3, hourly=True)
    assert grant["id"] == offer["id"] and grant["row"] == offer["row"]
    assert datetime.fromisoformat(grant["lease_expires_at"]) == stamp + timedelta(minutes=30)
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='published'")
    check_claim(repo, grant, envelope)
    stamp += timedelta(minutes=31)
    with pytest.raises(QueueError, match="expired"):
        check_claim(repo, grant, envelope)


def test_grant_publication_failure_retry_and_expiry(repo, monkeypatch):
    stamp = datetime.now(UTC)
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.now", lambda: stamp)
    item = request(stamp)
    offer = reserve_dispatch(repo, item, "worker", 2, hourly=True)
    grant = offer | {
        "claim_nonce": "a" * 64,
        "lease_expires_at": (stamp + timedelta(minutes=30)).isoformat(),
    }
    with repo.db as db:
        db.execute(
            "UPDATE bridge_dispatches SET payload=?, status='reserved'", (json.dumps(grant),)
        )
    saved = {}
    broken = True

    def create(key, title, source):
        return "grant-doc"

    def payload(identifier, body):
        nonlocal broken
        if broken:
            broken = False
            raise ProviderError("interrupted")
        saved[identifier] = body

    client = SimpleNamespace(
        create_document=create,
        private=lambda *args, **kw: {
            "name": "HiringCafe lease grant "
            + fingerprint(["lease-grant-v1", grant["id"], grant["claim_nonce"]])
        },
        payload=payload,
    )
    queue = SimpleNamespace(repo=repo)
    with pytest.raises(ProviderError):
        publish_lease_grant(queue, None, client, item, grant)
    assert repo.db.execute("SELECT status FROM bridge_dispatches").fetchone() == ("reserved",)
    assert publish_lease_grant(queue, None, client, item, grant) == grant
    assert saved["grant-doc"]["dispatch"] == grant
    with pytest.raises(QueueError, match="stale"):
        publish_lease_grant(queue, None, client, item, grant)
    stamp += timedelta(minutes=31)
    with pytest.raises(QueueError, match="expired"):
        publish_lease_grant(queue, None, client, item, grant)


@pytest.fixture
def repo():
    with sqlite3.connect(":memory:") as db:
        db.executescript(APPLICATION_SCHEMA)
        yield ApplicationRepository(db)


def request(stamp, kind="screening"):
    contents = {
        "version": 1,
        "kind": kind,
        "application_id": 9,
        "hiringcafe_id": "fixture",
        "payload": {},
    }
    digest = fingerprint(contents)
    return OrchestrationRequest(
        **contents, request_id=digest, request_fingerprint=digest, created_at=stamp
    )


def test_retiring_blocked_copy_preserves_receipt_and_fences_old_worker(repo, tmp_path):
    with repo.db as db:
        app = repo.create("fixture", State.QUEUED, None)
        db.execute("INSERT INTO application_requests VALUES (?,?,?)", ("source", app.id, "{}"))
        db.execute(
            "INSERT INTO application_native_cvs(application_id,materials_version,plan,document_id)"
            " VALUES (?,?,?,?)",
            (app.id, 1, json.dumps({"source_request_id": "source"}), "old-doc"),
        )
    _, item = issue_request(
        repo,
        tmp_path,
        app,
        "preparation",
        {"preparation": {"request_id": "source"}, "expected_version": 0},
    )
    dispatch = reserve_dispatch(repo, item, "worker", 2)
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='published'")
    with pytest.raises(QueueError, match="Only blocked"):
        retire_failed_reservation(repo, item.request_id, reason="repaired master")
    with repo.db as db:
        db.execute(
            "INSERT INTO orchestration_responses VALUES (?,?,?,?)",
            ("receipt", item.request_id, "blocked", "{}"),
        )
    for _ in range(2):
        retire_failed_reservation(repo, item.request_id, reason="repaired master")
    assert request_status(repo, item.request_id) == "superseded"
    assert repo.db.execute("SELECT status FROM orchestration_responses").fetchone() == ("blocked",)
    assert repo.db.execute("SELECT count(*) FROM application_native_cvs").fetchone() == (0,)
    assert repo.db.execute("SELECT count(*) FROM retired_native_reservations").fetchone() == (1,)
    with pytest.raises(QueueError, match="stale"):
        check_claim(repo, dispatch, SimpleNamespace(request_id=item.request_id))


def test_bridge_lease_fences_old_workers_and_expires_absolute_request(repo, monkeypatch):
    stamp = datetime.now(UTC)
    current = stamp
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.now", lambda: current)
    item = request(stamp)
    first = reserve_dispatch(repo, item, "worker-a", 3)
    assert reserve_dispatch(repo, item, "worker-a", 3) == first
    with pytest.raises(QueueError, match="another"):
        reserve_dispatch(repo, item, "worker-b", 3)
    current += timedelta(minutes=36)
    newer = reserve_dispatch(repo, item, "worker-b", 3)
    assert newer["fence"] == 2 and newer["row"] == 4
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='published' WHERE id=?", (newer["id"],))
    envelope = SimpleNamespace(request_id=item.request_id)
    check_claim(repo, newer, envelope)
    with pytest.raises(QueueError, match="stale"):
        check_claim(repo, first, envelope)
    current = stamp + timedelta(days=1)
    with pytest.raises(QueueError, match="reviewed before reissuing"):
        reserve_dispatch(repo, item, "worker-b", 4)


def test_worker_outage_retries_are_bounded_and_preparation_requires_review():
    stamp = datetime.now(UTC)
    dispatch = {"fence": 1, "lease_expires_at": (stamp + timedelta(minutes=30)).isoformat()}
    screening = request(stamp)
    assert dispatch_state(screening, None, None, stamp) == "queued"
    assert dispatch_state(screening, dispatch, "published", stamp) == "awaiting_worker"
    assert dispatch_state(screening, dispatch, "retry_wait", stamp) == "backoff"
    later = stamp + timedelta(minutes=36)
    assert dispatch_state(screening, dispatch, "retry_wait", later) == "queued"
    assert (
        dispatch_state(screening, dispatch | {"fence": 3}, "published", later) == "retry_exhausted"
    )
    assert dispatch_state(request(stamp, "preparation"), dispatch, "published", later) == (
        "review_required"
    )


def test_recorded_blocked_response_replays_after_its_lease(repo, monkeypatch):
    stamp = datetime.now(UTC)
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.now", lambda: stamp)
    item = request(stamp)
    dispatch = reserve_dispatch(repo, item, "worker", 2)
    body = {
        "version": 1,
        "request_id": item.request_id,
        "request_fingerprint": item.request_id,
        "kind": "screening",
        "status": "blocked",
        "payload": {},
        "error_code": "review_required",
        "published_at": stamp.isoformat().replace("+00:00", "Z"),
    }
    response = body | {"response_id": fingerprint(body)}
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='superseded'")
        db.execute(
            "INSERT INTO orchestration_requests VALUES (?,?)",
            (item.request_id, item.model_dump_json()),
        )
        db.execute(
            "INSERT INTO orchestration_responses VALUES (?,?,?,?)",
            (response["response_id"], item.request_id, "blocked", json.dumps(response)),
        )
    queue = SimpleNamespace(repo=repo)
    stamp += timedelta(days=1)
    assert receive(queue, None, None, {"dispatch": dispatch, "response": response}) == "replay"
    with pytest.raises(QueueError, match="archived dispatch"):
        receive(
            queue, None, None, {"dispatch": dispatch | {"worker": "other"}, "response": response}
        )


def test_unconfirmed_create_is_recovered_without_second_copy(repo):
    calls = []
    found = None

    def create(key, title, source):
        calls.append((key, title, source))
        raise ProviderError("Connection lost")

    client = SimpleNamespace(
        create_document=create,
        find_operation=lambda _: found,
        private=lambda *_, **__: {"name": "Private"},
    )
    with pytest.raises(ProviderError):
        ensure_document(repo, client, "operation", "Private", "master")
    with pytest.raises(QueueError, match="uncertain"):
        ensure_document(repo, client, "operation", "Private", "master")
    found = "recovered-copy"
    assert ensure_document(repo, client, "operation", "Private", "master") == found
    assert ensure_document(repo, client, "operation", "Private", "master") == found
    assert len(calls) == 1


def test_bridge_refuses_tracker_as_write_destination():
    settings = SimpleNamespace(
        bridge_workbook_id="tracker",
        bridge_folder_id="new-folder",
        google_spreadsheet_id="discovery",
        application_tracker_spreadsheet_id="tracker",
        google_cv_document_id="cv",
    )
    with pytest.raises(ProviderError, match="protected files"):
        GoogleBridge(None, settings)


def test_bridge_writes_only_reserved_empty_row_and_replays(monkeypatch):
    settings = SimpleNamespace(
        bridge_workbook_id="dedicated",
        bridge_folder_id="private-folder",
        google_spreadsheet_id="discovery",
        application_tracker_spreadsheet_id="tracker",
        google_cv_document_id="cv",
    )
    client = GoogleBridge(None, settings)
    stored = []
    method_calls = []

    def call(method, target, **kwargs):
        method_calls.append(method)
        assert "/dedicated/" in target
        if method == "GET":
            return {"values": stored}
        stored[:] = kwargs["json"]["values"]
        return {}

    monkeypatch.setattr(client, "call", call)
    client.put_row("Application Orchestration Requests", 2, [1, "id"])
    client.put_row("Application Orchestration Requests", 2, [1, "id"])
    with pytest.raises(ProviderError, match="occupied"):
        client.put_row("Application Orchestration Requests", 2, [1, "different"])
    assert method_calls.count("PUT") == 1


def test_pending_bridge_skips_changed_suitability_before_claim(repo, tmp_path, monkeypatch):
    app = repo.create("fixture", State.QUEUED, None)
    previous = {"description": "old description"}
    current = {"description": "new description"}
    _, old = issue_request(
        repo,
        tmp_path,
        app,
        "suitability",
        {"vacancy": previous, "vacancy_fingerprint": fingerprint(previous)},
    )
    _, fresh = issue_request(
        repo,
        tmp_path,
        app,
        "suitability",
        {"vacancy": current, "vacancy_fingerprint": fingerprint(current)},
    )
    offer = reserve_dispatch(repo, old, "worker", 2, hourly=True)
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='published' WHERE id=?", (offer["id"],))
    queue = SimpleNamespace(
        repo=repo,
        view=lambda app: {
            "vacancy": SimpleNamespace(
                hiringcafe_id="fixture",
                availability="open",
                model_dump=lambda **kwargs: current,
            )
        },
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.pull", lambda *args: [])

    def unexpected_claim(*args):
        pytest.fail("Outdated suitability request must not receive a lease")

    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.grant_hourly_claim", unexpected_claim)
    published = []

    def record_publication(queue, settings, client, request, worker, **kwargs):
        published.append(request.request_id)
        return {"id": "fixture-dispatch"}

    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.publish", record_publication)
    result = sync_bridge(queue, None, None, "worker", publish_pending=True)
    assert {r["request_id"]: r["status"] for r in result["queue"]} == {
        old.request_id: "stale_vacancy",
        fresh.request_id: "queued",
    }
    assert published == [fresh.request_id]
    assert request_status(repo, old.request_id) == "pending"
    assert repo.db.execute("SELECT count(*) FROM bridge_dispatches").fetchone() == (1,)


def test_claimed_lease_beats_full_preliminary_publication_batch(repo, tmp_path, monkeypatch):
    requests = []
    for index in range(9):
        app = repo.create(f"fixture-{index}", State.QUEUED, None)
        _, item = issue_request(repo, tmp_path, app, "screening", {"index": index})
        requests.append(item)
    claimed = requests[-1]
    offer = reserve_dispatch(repo, claimed, "worker", 2, hourly=True)
    with repo.db as db:
        db.execute("UPDATE bridge_dispatches SET status='published' WHERE id=?", (offer["id"],))
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.pull", lambda *args: [])
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.bridge.grant_hourly_claim", lambda *args: True
    )
    published = []

    def record_publication(queue, settings, client, request, worker, **kwargs):
        published.append(request.request_id)
        return {"id": "fixture-dispatch"}

    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.publish", record_publication)
    sync_bridge(
        SimpleNamespace(repo=repo, view=lambda _: {"vacancy": None}),
        None,
        None,
        "worker",
        publish_pending=True,
    )
    assert published[0] == claimed.request_id
    assert len(published) == 8
    assert len(set(published)) == 8


def test_preparation_priority_does_not_bypass_policy(repo, tmp_path, monkeypatch):
    app = repo.create("fixture", State.QUEUED, None)
    _, screening = issue_request(repo, tmp_path, app, "screening", {})
    _, preparation = issue_request(repo, tmp_path, app, "preparation", {})
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.pull", lambda *args: [])
    published = []
    monkeypatch.setattr(
        "hiringcafe_autoapply.services.bridge.publish",
        lambda queue, settings, client, request, worker, **kwargs: (
            published.append(request.request_id) or {"id": "fixture-dispatch"}
        ),
    )
    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.policy_for", lambda *args: (1, None))
    queue = SimpleNamespace(repo=repo, view=lambda _: {"vacancy": None})
    sync_bridge(queue, None, None, "worker", publish_pending=True)
    assert published == [preparation.request_id, screening.request_id]
    published.clear()

    private_only = sync_bridge(queue, None, None, "worker", publish_pending="preparation_only")
    assert published == [preparation.request_id]
    assert [item["request_id"] for item in private_only["queue"]] == [preparation.request_id]
    published.clear()

    def deny(*args):
        raise QueueError("Not authorised")

    monkeypatch.setattr("hiringcafe_autoapply.services.bridge.policy_for", deny)
    result = sync_bridge(queue, None, None, "worker", publish_pending=True)
    assert published == [screening.request_id]
    assert any(
        item["request_id"] == preparation.request_id and item["status"] == "awaiting_policy"
        for item in result["queue"]
    )


def test_preparation_version_is_single_owner(repo, tmp_path):
    app = repo.create("fixture", State.QUEUED, None)
    payload = {"expected_version": 0, "preparation": {"request_id": "first"}}
    added, original = issue_request(repo, tmp_path, app, "preparation", payload)
    assert added == 1
    repeated, same = issue_request(repo, tmp_path, app, "preparation", payload)
    assert repeated == 0
    assert same == original
    with pytest.raises(QueueError, match="already reserved"):
        issue_request(
            repo,
            tmp_path,
            app,
            "preparation",
            {"expected_version": 0, "preparation": {"request_id": "different"}},
        )
    assert repo.db.execute("SELECT count(*) FROM orchestration_requests").fetchone() == (1,)
    assert len(list((tmp_path / "outbox").glob("*.json"))) == 1


def test_preparation_guard_preserves_explicit_recovery_and_other_versions(repo, tmp_path):
    app = repo.create("fixture", State.QUEUED, None)
    payload = {"expected_version": 0, "preparation": {"request_id": "first"}}
    issue_request(repo, tmp_path, app, "preparation", payload)
    added, _ = issue_request(
        repo,
        tmp_path,
        app,
        "preparation",
        payload | {"typed_recovery": {"response_id": "fixture"}},
    )
    assert added == 1
    added, _ = issue_request(repo, tmp_path, app, "preparation", payload | {"expected_version": 1})
    assert added == 1


def test_screening_request_reuses_identical_context_on_board_url_change(tmp_path):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from hiringcafe_autoapply.services.orchestration import issue_request
    from hiringcafe_autoapply.storage.application_repository import (
        APPLICATION_SCHEMA,
        ApplicationRepository,
    )

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(APPLICATION_SCHEMA)
        repo = ApplicationRepository(db)
        app = SimpleNamespace(id=87, hiringcafe_id="fixture")
        payload = {
            "vacancy": {"description": "Testing", "hiringcafe_url": "old"},
            "browser_fingerprint": "form",
            "questions": [{"id": "q", "prompt": "Summary"}],
        }
        first, original = issue_request(repo, tmp_path, app, "screening", payload)
        updated = payload | {"vacancy": payload["vacancy"] | {"hiringcafe_url": "new"}}
        second, reused = issue_request(repo, tmp_path, app, "screening", updated)
        assert first == 1 and second == 0
        assert reused == original
        changed = updated | {"vacancy": updated["vacancy"] | {"description": "Different testing"}}
        third, new = issue_request(repo, tmp_path, app, "screening", changed)
        assert third == 1 and new.request_id != original.request_id
