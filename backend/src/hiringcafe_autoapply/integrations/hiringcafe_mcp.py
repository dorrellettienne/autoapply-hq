"""Read-only public HiringCafe MCP detail transport, no account credentials."""

import argparse
import json
from urllib.parse import urlsplit

from .hiringcafe import ProviderError

ENDPOINT = "https://hiringcafe.com/api/chatgpt/mcp"
TOOL = "get_hiringcafe_job_details"


def detail(job_id, *, timeout=15, post=None):
    if not isinstance(job_id, str) or not job_id.isalnum() or len(job_id) > 128:
        raise ProviderError("Invalid public HiringCafe vacancy ID")
    if post is None:
        import requests

        # Fresh session, no netrc credentials, cookies or ambient proxy credentials.
        with requests.Session() as session:
            session.trust_env = False
            return detail(job_id, timeout=timeout, post=session.post)
    try:
        response = post(
            ENDPOINT,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": TOOL, "arguments": {"job_id": job_id}},
            },
            headers={"Accept": "application/json, text/event-stream"},
            timeout=timeout,
            allow_redirects=False,
        )
        if response.status_code == 429:
            raise ProviderError("Public MCP rate limit; stop batch and retry after provider limit")
        if response.status_code != 200:
            raise ProviderError("Public MCP unavailable")
        envelope = response.json()
        result = envelope.get("result", {})
        if envelope.get("id") != 1 or envelope.get("error") or result.get("isError"):
            raise ProviderError("Public MCP tool failed")
        job = result["structuredContent"]["job"]
        if job.get("id") != job_id:
            raise ProviderError("Public MCP vacancy identity mismatch")
        if any(
            not isinstance(job.get(key), str) or not job[key].strip()
            for key in ("company", "title", "description", "applyUrl")
        ):
            raise ProviderError("Public MCP full detail unavailable")
        url = urlsplit(job["applyUrl"])
        if (
            url.scheme != "https"
            or url.netloc.lower() != "hiringcafe.com"
            or not url.path.startswith("/job/")
            or not url.path.rstrip("/").endswith("-" + job_id)
        ):
            raise ProviderError("Public MCP returned an unexpected vacancy-page URL")
        return job
    except ProviderError:
        raise
    except (ValueError, KeyError, AttributeError, TypeError, OSError) as exc:
        raise ProviderError("Public MCP invalid or unavailable response") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args()
    try:
        job = detail(args.job_id)
    except ProviderError as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}))
        raise SystemExit(2) from None
    print(
        json.dumps(
            {
                "status": "public_detail_verified",
                "id": job["id"],
                "company": job["company"],
                "title": job["title"],
                "description_characters": len(job["description"]),
                "hiringcafe_url": job["applyUrl"],
                "employer_destination_verified": False,
            }
        )
    )


if __name__ == "__main__":
    main()
