"""Credential-safe HTTPS transport shared by the read-only V2 projection senders."""

import json
import urllib.request
from urllib.request import Request


def send_projection_request(origin, value, agent_secret, site_token=None):
    if not origin.startswith(("https://", "http://127.0.0.1:")):
        raise ValueError("Projection transport requires HTTPS or the local preview")
    if not agent_secret:
        raise ValueError("Projection service credential is missing")
    # The Sites gateway reserves Authorization for its own authentication.
    headers = {
        "Content-Type": "application/json",
        "X-AutoApply-Agent-Authorization": "Bearer " + agent_secret,
    }
    if site_token:
        headers["OAI-Sites-Authorization"] = "Bearer " + site_token
    request = Request(
        origin.rstrip("/") + "/api/agent",
        data=json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, response_headers, newurl):
            return None

    with urllib.request.build_opener(NoRedirect()).open(request, timeout=35) as response:
        if response.headers.get_content_type() != "application/json":
            raise ValueError("Projection service did not return JSON")
        return json.load(response)
