"""Exercise the real urllib sender against isolated loopback fixtures."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import HTTPError

import pytest

from hiringcafe_autoapply.services.hq_transport import send_projection_request


@contextmanager
def server(handler):
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        thread.join(timeout=2)
        httpd.server_close()


def capture_handler(received, redirect=None, status=200):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(
                (
                    self.path,
                    {key.lower(): value for key, value in self.headers.items()},
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            self.send_response(status)
            if redirect:
                self.send_header("Location", redirect)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"accepted"}')

        def log_message(self, *_):
            pass

    return Handler


def test_projection_credentials_use_application_header_and_exact_site_route():
    received = []
    with server(capture_handler(received)) as origin:
        result = send_projection_request(
            origin, {"kind": "poll"}, "synthetic-agent", "synthetic-platform"
        )
    assert result == {"status": "accepted"}
    assert len(received) == 1
    path, headers, payload = received[0]
    assert path == "/api/agent"
    assert payload == {"kind": "poll"}
    assert "authorization" not in headers
    assert headers["x-autoapply-agent-authorization"] == "Bearer synthetic-agent"
    assert headers["oai-sites-authorization"] == "Bearer synthetic-platform"


def test_projection_fits_hosted_body_limit_without_changing_unicode_payload():
    received = []
    payload = {"rows": [{"title": "Engineer — UK", "value": "x" * 100}] * 13100}
    assert len(json.dumps(payload).encode("utf-8")) > 1_900_000
    with server(capture_handler(received)) as origin:
        assert send_projection_request(origin, payload, "synthetic-agent") == {
            "status": "accepted"
        }
    _, headers, decoded = received[0]
    assert int(headers["content-length"]) < 1_900_000
    assert decoded == payload


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_projection_redirect_never_forwards_credentials_to_another_origin(status):
    first, destination = [], []
    with server(capture_handler(destination)) as other_origin:
        with server(capture_handler(first, other_origin + "/capture", status)) as origin:
            with pytest.raises(HTTPError) as result:
                send_projection_request(
                    origin, {"kind": "poll"}, "synthetic-agent", "synthetic-platform"
                )
    assert result.value.code == status
    assert len(first) == 1
    assert destination == []
