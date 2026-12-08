"""Verify an orchestration request or seal a response using standard Python only.

Copy this script and the private inputs into an authorised hosted code runtime.
Credentials and network access are unnecessary.
"""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path


def fingerprint(value):
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def unique_keys(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_keys)


def verify_request(request):
    if type(request.get("version", 1)) is not int or request.get("version", 1) != 1:
        raise ValueError("Unsupported request version")
    body = {
        key: value
        for key, value in request.items()
        if key not in {"request_id", "request_fingerprint", "created_at"}
    }
    body.setdefault("version", 1)
    digest = fingerprint(body)
    if request["request_id"] != digest or request["request_fingerprint"] != digest:
        raise ValueError("Request fingerprint mismatch")
    return digest


def seal_response(request, draft):
    digest = verify_request(request)
    if set(draft) - {"published_at", "status", "payload", "error_code"}:
        raise ValueError("Response draft contains unexpected fields")
    status = draft["status"]
    error = draft.get("error_code")
    if status not in {"completed", "blocked", "error"} or (
        (status == "completed") != (error is None)
    ):
        raise ValueError("Response status and error code disagree")
    if not isinstance(draft["payload"], dict):
        raise ValueError("Response payload must be an object")
    stamp = (
        datetime.fromisoformat(draft["published_at"])
        if "published_at" in draft
        else datetime.now(UTC)
    )
    created = datetime.fromisoformat(request["created_at"])
    if (
        stamp.utcoffset() is None
        or created.utcoffset() is None
        or not created <= stamp <= datetime.now(UTC)
    ):
        raise ValueError("Response time is outside the request's valid time range")
    body = {
        "version": 1,
        "request_id": digest,
        "request_fingerprint": digest,
        "kind": request["kind"],
        "published_at": stamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "status": status,
        "payload": draft["payload"],
        "error_code": error,
    }
    return body | {"response_id": fingerprint(body)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("--draft", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if bool(args.draft) != bool(args.output):
        parser.error("--draft and --output are required together")
    try:
        request = read(args.request)
        if not args.draft:
            print(verify_request(request))
            return
        sealed = seal_response(request, read(args.draft))
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(sealed, output, ensure_ascii=False, indent=2)
            output.write("\n")
        print(sealed["response_id"])
    except (KeyError, ValueError, TypeError, OSError):
        parser.exit(1, "Invalid input or unavailable output. No response was published.\n")


if __name__ == "__main__":
    main()
