import json
import os

import pytest
from test_application_queue import job, publish

from hiringcafe_autoapply.services import hq, hq_read, hq_transport, hq_v2

pytest_plugins = ("test_local_hq",)


@pytest.mark.skipif(
    os.environ.get("AUTOAPPLY_V2_HOSTED_SYNTHETIC") != "1",
    reason="requires explicit hosted synthetic acceptance",
)
def test_hosted_synthetic_projection_transport(local):
    queue, jobs, settings = local
    vacancy = publish(
        jobs,
        job("v2-hosted-synthetic", score=76, posted_at=queue.now, availability="open"),
        at=queue.now,
        run="v2-hosted-synthetic",
    )
    application = queue.add([vacancy.hiringcafe_id])[0]
    data = hq_read.projection(settings, now=queue.now)
    assert {row["id"] for row in data["applications"]} == {application.id}
    assert {row["source_id"] for row in data["vacancies"]} == {vacancy.hiringcafe_id}
    assert "Synthetic Employer" in json.dumps(data)

    agent_secret = hq_v2.read_generic_credential(hq_v2.AGENT_SECRET_TARGET)
    site_token = hq_v2.read_generic_credential(hq_v2.SIWC_BEARER_TARGET)
    assert agent_secret and site_token
    response = hq_transport.send_projection_request(
        hq_v2.SITE_URL,
        {"kind": "read_projection", "projection": data},
        agent_secret,
        site_token,
    )
    assert response.get("status") in {"accepted", "unchanged"}


def test_v2_enable_switch_is_fail_closed_and_reversible(tmp_path):
    config = tmp_path / "hq-agent-v2.json"
    assert not hq.v2_publisher_enabled(config)

    config.write_text(json.dumps({"enabled": False, "interval_seconds": 60}), encoding="utf-8")
    assert not hq.v2_publisher_enabled(config)

    config.write_text(json.dumps({"enabled": True, "interval_seconds": 60}), encoding="utf-8")
    assert hq.v2_publisher_enabled(config)

    config.write_text(
        json.dumps({"enabled": True, "interval_seconds": 60, "extra": "ignored"}),
        encoding="utf-8",
    )
    assert not hq.v2_publisher_enabled(config)


def test_heartbeat_preserves_last_success_after_failure(tmp_path):
    path = tmp_path / "heartbeat.json"
    hq_v2.record_heartbeat("accepted", path=path)
    successful_at = json.loads(path.read_text(encoding="utf-8"))["last_success_at"]

    hq_v2.record_heartbeat("error", "HTTPError", path=path)
    heartbeat = json.loads(path.read_text(encoding="utf-8"))
    assert heartbeat["runtime_mode"] == "v2"
    assert heartbeat["status"] == "error"
    assert heartbeat["error_type"] == "HTTPError"
    assert heartbeat["last_success_at"] == successful_at
    assert "secret" not in path.read_text(encoding="utf-8").lower()


def test_v2_publisher_sends_only_read_projection(monkeypatch):
    credentials = {
        hq_v2.AGENT_SECRET_TARGET: "dedicated-agent-secret",
        hq_v2.SIWC_BEARER_TARGET: "site-bypass-token",
    }
    monkeypatch.setattr(hq_v2, "read_generic_credential", credentials.get)
    projection = {"version": 2, "applications": [], "vacancies": []}
    monkeypatch.setattr(hq_v2, "projection", lambda settings: projection)
    calls = []

    def send(origin, payload, agent_secret, site_token):
        calls.append((origin, payload, agent_secret, site_token))
        return {"status": "accepted"}

    monkeypatch.setattr(hq_v2, "send_projection_request", send)

    assert hq_v2.publish_live_projection(object()) == "accepted"
    assert calls == [
        (
            hq_v2.SITE_URL,
            {"kind": "read_projection", "projection": projection},
            credentials[hq_v2.AGENT_SECRET_TARGET],
            credentials[hq_v2.SIWC_BEARER_TARGET],
        )
    ]


def test_wire_projection_prunes_only_unselected_older_descriptions():
    original = {
        "applications": [
            {
                "id": 1,
                "vacancy_id": 10,
                "selected": False,
                "stage": "needs_candidate_input",
                "submission": "none",
            },
            {
                "id": 2,
                "vacancy_id": 20,
                "selected": False,
                "stage": "closed",
                "submission": "none",
            },
            {
                "id": 3,
                "vacancy_id": 30,
                "selected": True,
                "stage": "needs_candidate_input",
                "submission": "none",
            },
        ],
        "vacancies": [
            {"id": 10, "posting_bucket": "older", "description_gzip": "old"},
            {"id": 20, "posting_bucket": "older", "description_gzip": "history"},
            {"id": 30, "posting_bucket": "older", "description_gzip": "selected"},
            {"id": 40, "posting_bucket": "recent", "description_gzip": "recent"},
            {"id": 50, "posting_bucket": "fresh", "description_gzip": "fresh"},
        ],
    }

    wire = hq_v2.site_projection_for_wire(original)

    assert wire is not original
    assert wire["applications"] is not original["applications"]
    assert wire["applications"][0] is original["applications"][0]
    assert [row["id"] for row in wire["vacancies"]] == [10, 20, 30, 40, 50]
    assert [row["description_gzip"] for row in wire["vacancies"]] == [
        None,
        "history",
        "selected",
        "recent",
        "fresh",
    ]
    assert original["vacancies"][0]["description_gzip"] == "old"
    assert original["applications"][1]["stage"] == "closed"


def test_wire_projection_omits_only_text_duplicated_by_registered_pdf():
    original = {
        "applications": [
            {"id": 1, "cv": {"text": "registered CV text", "pdf_sha256": "a" * 64}},
            {"id": 2, "cv": {"text": "unregistered CV text", "pdf_sha256": None}},
        ],
        "vacancies": [],
    }

    wire = hq_v2.site_projection_for_wire(original)

    assert wire["applications"][0]["cv"]["text"] == ""
    assert wire["applications"][0]["cv"]["pdf_sha256"] == "a" * 64
    assert wire["applications"][1]["cv"]["text"] == "unregistered CV text"
    assert original["applications"][0]["cv"]["text"] == "registered CV text"


def test_v2_publisher_waits_when_credentials_are_missing(monkeypatch):
    monkeypatch.setattr(hq_v2, "read_generic_credential", lambda target: None)
    monkeypatch.setattr(
        hq_v2,
        "projection",
        lambda settings: (_ for _ in ()).throw(AssertionError("projection must stay idle")),
    )
    monkeypatch.setattr(
        hq_v2,
        "send_projection_request",
        lambda *args: (_ for _ in ()).throw(AssertionError("transport must stay idle")),
    )

    assert hq_v2.publish_live_projection(object()) == "credentials_unavailable"


def test_v2_failure_is_isolated_and_next_tick_recovers(monkeypatch):
    from unittest.mock import Mock

    publish = Mock(side_effect=[OSError("connection failed"), "accepted", "unchanged"])
    monkeypatch.setattr(hq_v2, "publish_live_projection", publish)
    monkeypatch.setattr(hq_v2, "record_heartbeat", lambda *args: None)

    assert hq.v2_publisher_tick(object()) == (None, "OSError")
    assert hq.v2_publisher_tick(object()) == ("accepted", None)
    assert hq.v2_publisher_tick(object()) == ("unchanged", None)
    assert publish.call_count == 3


def test_resume_private_preparation_requires_selection_and_clear_prerequisites(monkeypatch):
    called = []
    monkeypatch.setattr(hq, "prepare", lambda settings, app_id: called.append(app_id))
    active = dict(
        id=277,
        selected=True,
        policy_allows=True,
        stage="awaiting_preparation",
        submission="none",
        preparation=None,
        cv=None,
        blockers=[],
        questions=[],
    )
    changes = [
        dict(selected=False),
        dict(policy_allows=False),
        dict(preparation="queued"),
        dict(cv={"version": 1}),
        dict(blockers=["vacancy_unknown"]),
        dict(questions=["History?"]),
    ]
    hq_v2.resume_selected_preparation(None, {"applications": [active | c for c in changes]})
    assert called == []
    hq_v2.resume_selected_preparation(None, {"applications": [active]})
    assert called == [277]


def test_command_batch_immediately_publishes_authoritative_state(monkeypatch):
    import sqlite3

    sent = []
    data = {"applications": [], "vacancies": []}
    monkeypatch.setattr(hq_v2, "read_generic_credential", lambda _: "fixture")
    monkeypatch.setattr(hq_v2, "projection", lambda _: data)
    monkeypatch.setattr(hq_v2, "_process_site_commands", lambda *args: None)

    def transport(url, value, *args):
        sent.append(value["kind"])
        return {"status": "accepted", "commands": [{"id": "fixture"}]}

    monkeypatch.setattr(hq_v2, "send_projection_request", transport)
    with sqlite3.connect(":memory:") as journal:
        assert hq_v2.publish_live_projection(object(), journal) == "accepted"
    assert sent == ["exchange", "read_projection"]


def test_empty_lightweight_pickup_does_not_build_projection(monkeypatch):
    import sqlite3

    monkeypatch.setattr(hq_v2, "read_generic_credential", lambda _: "fixture")
    monkeypatch.setattr(
        hq_v2, "projection", lambda *a, **k: pytest.fail("Empty pickup built projection")
    )
    messages = []

    def send(url, value, *args):
        messages.append(value)
        return {"status": "accepted", "commands": []}

    monkeypatch.setattr(hq_v2, "send_projection_request", send)
    with sqlite3.connect(":memory:") as journal:
        assert hq_v2.poll_site_commands(object(), journal) == 0
    assert messages == [{"kind": "poll"}]


def test_lightweight_pickup_reads_only_target_applications(monkeypatch):
    import sqlite3

    monkeypatch.setattr(hq_v2, "read_generic_credential", lambda _: "fixture")
    calls = []

    def read(settings, *, sample_ids):
        calls.append(sample_ids)
        return {"applications": [], "vacancies": []}

    monkeypatch.setattr(hq_v2, "projection", read)
    monkeypatch.setattr(
        hq_v2,
        "send_projection_request",
        lambda *a: {"status": "accepted", "commands": [{"id": "fixture", "application_id": 41}]},
    )
    monkeypatch.setattr(hq_v2, "_process_site_commands", lambda *a: None)
    with sqlite3.connect(":memory:") as journal:
        assert hq_v2.poll_site_commands(object(), journal) == 1
    assert calls == [{41}]


def test_pickup_failure_backs_off_and_recovers_in_same_consumer(monkeypatch, tmp_path):
    monkeypatch.setattr(hq, "v2_publisher_enabled", lambda: True)
    calls, delays = [], []

    def poll(*_):
        calls.append(True)
        if len(calls) == 1:
            raise OSError("isolated connection failure")
        return 0

    monkeypatch.setattr(hq_v2, "poll_site_commands", poll)

    class Stop:
        def is_set(self):
            return len(calls) >= 2

        def wait(self, delay):
            delays.append(delay)

    hq_v2.command_pickup_loop(object(), Stop(), tmp_path / "journal.sqlite3")
    assert delays == [10.0, 1.0]
    assert len(calls) == 2


def test_answer_pickup_uses_scoped_identity_without_loading_documents(monkeypatch):
    import sqlite3

    monkeypatch.setattr(hq_v2, "read_generic_credential", lambda _: "fixture")
    calls = []
    monkeypatch.setattr(hq_v2, "answer_context", lambda settings, ids: calls.append(ids) or {})
    monkeypatch.setattr(
        hq_v2, "projection", lambda *a, **kw: pytest.fail("Answer pickup loaded documents")
    )
    monkeypatch.setattr(hq_v2, "_process_site_commands", lambda *a: None)
    monkeypatch.setattr(
        hq_v2,
        "send_projection_request",
        lambda *a: {
            "status": "accepted",
            "commands": [
                {
                    "id": "fixture",
                    "application_id": 41,
                    "action": "local_action",
                    "payload": {"values": {"action": "answer"}},
                }
            ],
        },
    )
    with sqlite3.connect(":memory:") as journal:
        assert hq_v2.poll_site_commands(object(), journal) == 1
    assert calls == [{41}]


def test_answer_context_reads_existing_scope(local):
    queue, jobs, settings = local
    vacancy = publish(
        jobs, job("answer-scope", score=80, availability="open"), at=queue.now, run="answer-scope"
    )
    app = queue.add([vacancy.hiringcafe_id])[0]
    context = hq_v2.answer_context(settings, {app.id, 999999})
    assert [row["id"] for row in context["applications"]] == [app.id]
    assert context["vacancies"][0]["source_id"] == vacancy.hiringcafe_id
    assert "cv" not in context["applications"][0]


def test_enabled_v2_runtime_retires_legacy_exchange_with_config_rollback(tmp_path):
    from types import SimpleNamespace

    config = tmp_path / "hq-agent-v2.json"
    config.write_text(
        json.dumps(
            {
                "enabled": True,
                "interval_seconds": 60,
                "submission_execution_enabled": True,
            }
        ),
        encoding="utf-8",
    )
    assert hq.v2_only_runtime(SimpleNamespace(once=False), config)
    assert not hq.v2_only_runtime(SimpleNamespace(once=True), config)

    config.write_text(json.dumps({"enabled": False, "interval_seconds": 60}), encoding="utf-8")
    assert not hq.v2_only_runtime(SimpleNamespace(once=False), config)


def test_projection_due_is_event_driven_with_bounded_keepalive():
    baseline = ("applications", 1)
    assert hq_v2.projection_due(None, baseline, None, 0)
    assert not hq_v2.projection_due(baseline, baseline, 10, 39)
    assert hq_v2.projection_due(baseline, ("applications", 2), 10, 11)
    assert hq_v2.projection_due(baseline, baseline, 10, 40)
    # An idle source must refresh before the Site disables actions at 90s.
    assert hq_v2.V2_PUBLISH_KEEPALIVE_SECONDS < 90


def test_projection_signature_tracks_sqlite_and_wal_metadata(tmp_path):
    from types import SimpleNamespace

    databases = [
        tmp_path / name
        for name in ("vacancies.sqlite3", "candidate.sqlite3", "applications.sqlite3")
    ]
    settings = SimpleNamespace(
        database_path=databases[0],
        candidate_database_path=databases[1],
        application_database_path=databases[2],
    )
    for database in databases:
        database.write_bytes(b"initial")
    before = hq_v2.projection_signature(settings)
    databases[2].write_bytes(b"changed")
    assert hq_v2.projection_signature(settings) != before

    before = hq_v2.projection_signature(settings)
    databases[1].with_name(databases[1].name + "-wal").write_bytes(b"new committed state")
    assert hq_v2.projection_signature(settings) != before


@pytest.mark.parametrize("http_status", [401, 403, 413, 503])
def test_publisher_http_diagnostic_retains_only_status_and_recovers(
    monkeypatch, tmp_path, http_status
):
    from functools import partial
    from io import BytesIO
    from unittest.mock import Mock
    from urllib.error import HTTPError

    path = tmp_path / "heartbeat.json"
    writer = partial(hq_v2.record_heartbeat, path=path)
    writer("accepted")
    last_success = json.loads(path.read_text(encoding="utf-8"))["last_success_at"]
    failure = HTTPError(
        "https://fixture.invalid/?secret=private",
        http_status,
        "private provider message",
        {
            "X-Private": "private header",
            "Content-Type": "application/json; private=header",
            "cf-mitigated": "challenge",
            "Server": "cloudflare",
        },
        BytesIO(b"private provider body"),
    )
    publish = Mock(side_effect=[failure, "accepted"])
    monkeypatch.setattr(hq_v2, "publish_live_projection", publish)
    monkeypatch.setattr(hq_v2, "record_heartbeat", writer)

    assert hq.v2_publisher_tick(object()) == (None, "HTTPError")
    diagnostic = path.read_text(encoding="utf-8")
    heartbeat = json.loads(diagnostic)
    assert heartbeat["http_status"] == http_status
    assert heartbeat["response_cf_challenge"] is True
    assert heartbeat["response_is_json"] is True
    assert heartbeat["response_is_cloudflare"] is True
    assert heartbeat["last_success_at"] == last_success
    assert "private" not in diagnostic
    assert "fixture.invalid" not in diagnostic

    assert hq.v2_publisher_tick(object()) == ("accepted", None)
    recovered = json.loads(path.read_text(encoding="utf-8"))
    assert recovered["status"] == "accepted"
    assert "http_status" not in recovered
    assert "error_type" not in recovered
    assert not any(key.startswith("response_") for key in recovered)
    assert publish.call_count == 2


def test_projection_keepalive_accounts_for_generation_and_upload_time():
    baseline = ("applications", 1)
    started = 100
    finished = started + 25
    assert not hq_v2.projection_due(baseline, baseline, started, finished)
    assert hq_v2.projection_due(baseline, baseline, started, finished + 5)
    # Two 25-second generations with a five-second gap remain below 90 seconds.
    assert finished + 5 + 25 - started < 90


def test_wire_budget_preserves_all_rows_and_selected_details(monkeypatch):
    monkeypatch.setattr(hq_v2, "V2_WIRE_TARGET_BYTES", 1300)
    original = {
        "applications": [
            {"id": 1, "vacancy_id": 10, "selected": False, "stage": "closed", "submission": "none"},
            {
                "id": 2,
                "vacancy_id": 20,
                "selected": False,
                "stage": "needs_candidate_input",
                "submission": "none",
            },
            {
                "id": 3,
                "vacancy_id": 30,
                "selected": True,
                "stage": "needs_candidate_input",
                "submission": "none",
            },
        ],
        "vacancies": [
            {"id": 10, "posting_bucket": "older", "description_gzip": "a" * 700},
            {"id": 20, "posting_bucket": "recent", "description_gzip": "b" * 700},
            {"id": 30, "posting_bucket": "fresh", "description_gzip": "c" * 500},
        ],
    }
    wire = hq_v2.site_projection_for_wire(original)
    assert wire["applications"] == original["applications"]
    assert [v["id"] for v in wire["vacancies"]] == [10, 20, 30]
    assert wire["vacancies"][0]["description_gzip"] is None
    assert wire["vacancies"][1]["description_gzip"] is None
    assert wire["vacancies"][2]["description_gzip"] == "c" * 500
    assert original["vacancies"][0]["description_gzip"] == "a" * 700
    assert hq_v2.wire_bytes({"kind": "exchange", "projection": wire}) <= 1300
