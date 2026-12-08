"""Local, attempt-bound chat review mailbox. Never submits an employer form."""

import argparse
import hashlib
import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

import host

ROOT = host.ROOT
SCRIPT = Path(__file__).with_name("review_controls.js")
HEX = re.compile(r"[a-f0-9]{32}")
DIGEST = re.compile(r"[a-f0-9]{64}")
TTL = 30


def hash_json(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()


def atomic(path, value):
    tmp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=True), encoding="utf-8")
    # Windows readers can briefly lock a file during replacement. Retry only local I/O,
    # never a browser action or submission.
    try:
        for i in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == 19:
                    raise
                time.sleep(0.025)
    finally:
        tmp.unlink(missing_ok=True)


def read(path):
    if path.stat().st_size > 2_000_000:
        raise host.Refused("Oversized review message.")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def directory(app_id, attempt):
    if not isinstance(app_id, int) or app_id < 1 or not HEX.fullmatch(attempt or ""):
        raise host.Refused("Invalid application or attempt ID.")
    return ROOT / "data" / "browser-assistant" / f"application-{app_id}" / f"review-{attempt}"


class Bridge:
    """Runs inside the existing browser owner; no debugging port or new service."""

    def __init__(self, folder, packet, identity, verify):
        self.folder = folder
        self.packet = packet
        self.identity = identity
        self.verify = verify
        self.session = uuid4().hex
        self.folder.mkdir(parents=True, exist_ok=False)
        self.code = SCRIPT.read_text(encoding="utf-8")
        self.approval = None
        self.heartbeat()

    def heartbeat(self, closed=False):
        atomic(
            self.folder / "session.json",
            {
                "application_id": self.packet["application_id"],
                "attempt_id": self.packet["attempt_id"],
                "packet_fingerprint": self.packet["fingerprint"],
                "session": self.session,
                "heartbeat": time.time(),
                "closed": closed,
            },
        )

    def capture(self, page):
        if (
            page.url != self.packet["url"]
            or self.packet["platform"] != "pinpoint"
            or self.identity(page, self.packet, "preview").get("error")
        ):
            raise host.Refused("Live application identity changed.")
        data = page.evaluate(
            "(a)=>{" + self.code + "\nreturn reviewControls(a.action,a.expected,a.edits);}",
            {"action": "capture", "expected": None, "edits": []},
        )
        if data.get("error"):
            raise host.Refused(data["error"])
        files = [f for f in data["fields"] if f["type"] == "file"]
        if len(files) != 1 or files[0].get("sha256") != self.packet["pdf_sha256"]:
            raise host.Refused("Live attachment does not match registered CV.")
        return data

    def revision(self, data):
        return hash_json(
            {"session": self.session, "packet": self.packet["fingerprint"], "live": data}
        )

    def snapshot(self, data):
        return {
            "application_id": self.packet["application_id"],
            "attempt_id": self.packet["attempt_id"],
            "session": self.session,
            "revision": self.revision(data),
            "role": self.packet["role"],
            "employer": self.packet["employer"],
            "fields": data["fields"],
            "manual": data["manual"],
            "final_approval_current": self.approval == self.revision(data),
            "final_submit": "candidate_only",
        }

    def edit_widget(self, page, field, value):
        """Use the actual visible dropdown, never mutate hidden fallback inputs."""
        id_ = field["key"].removeprefix("widget:")
        if not re.fullmatch(
            r"application_form_application_answers_attributes_\d+_text_answer", id_
        ):
            raise host.Refused("Unverified dropdown identity.")
        widget = page.locator(f'input[id="{id_}"][role=combobox]')
        if widget.count() != 1 or not widget.is_visible():
            raise host.Refused("Dropdown changed.")
        widget.click()
        try:
            controlled = widget.get_attribute("aria-controls")
            if not controlled or not re.fullmatch(r"[\w-]{1,100}", controlled):
                raise host.Refused("Dropdown list identity unavailable.")
            menu = page.locator(f'[id="{controlled}"]')
            if menu.count() != 1 or not menu.is_visible():
                raise host.Refused("Dropdown list unavailable.")
            option = menu.get_by_role("option", name=value, exact=True)
            if option.count() != 1 or not option.is_visible():
                raise host.Refused("Exact visible choice not verified.")
            option.click()
        finally:
            if widget.count() == 1 and widget.get_attribute("aria-expanded") == "true":
                widget.press("Escape")

    def handle(self, page, req):
        if (
            req.get("session") != self.session
            or req.get("attempt_id") != self.packet["attempt_id"]
            or req.get("packet_fingerprint") != self.packet["fingerprint"]
            or not isinstance(req.get("created"), (int, float))
            or not 0 <= time.time() - req["created"] <= TTL
        ):
            raise host.Refused("Stale or mismatched review request.")
        self.verify()
        data = self.capture(page)
        rev = self.revision(data)
        if self.approval is not None and self.approval != rev:
            self.approval = None
            (self.folder / "final-review-approval.json").unlink(missing_ok=True)
        action = req.get("action")
        if action == "inspect":
            return self.snapshot(data)
        if req.get("candidate_authorised") is not True or req.get("revision") != rev:
            raise host.Refused("Explicit confirmation of the current live review is required.")
        if action == "edit":
            edits = req.get("edits")
            if (
                not isinstance(edits, list)
                or not 1 <= len(edits) <= 50
                or any(
                    not isinstance(e, dict)
                    or set(e) != {"key", "value"}
                    or not isinstance(e["key"], str)
                    or not isinstance(e["value"], str)
                    or len(e["value"]) > 500
                    for e in edits
                )
                or len({e["key"] for e in edits}) != len(edits)
            ):
                raise host.Refused("Invalid review edits.")
            fields = {f["key"]: f for f in data["fields"]}
            for e in edits:
                f = fields.get(e["key"])
                if not f or f["type"] == "file" or f["choices"] and e["value"] not in f["choices"]:
                    raise host.Refused("Unverified field or choice.")
            widgets = [e for e in edits if fields[e["key"]]["type"] == "widget"]
            if widgets and len(edits) != 1:
                raise host.Refused("Confirm custom dropdown edits individually.")
            self.approval = None
            (self.folder / "final-review-approval.json").unlink(missing_ok=True)
            if widgets:
                self.edit_widget(page, fields[widgets[0]["key"]], widgets[0]["value"])
            else:
                result = page.evaluate(
                    "(a)=>{" + self.code + "\nreturn reviewControls(a.action,a.expected,a.edits);}",
                    {"action": "edit", "expected": data, "edits": edits},
                )
                if result.get("error"):
                    raise host.Refused(result["error"] + "; refresh before retrying.")
            after = self.capture(page)
            values = {f["key"]: f["value"] for f in after["fields"]}
            if any(values.get(e["key"]) != e["value"] for e in edits):
                raise host.Refused("Some changes not verified; inspect the form again.")
            atomic(
                self.folder / f"edit-{uuid4().hex}.json",
                {
                    "session": self.session,
                    "before": rev,
                    "after": self.revision(after),
                    "fields": [e["key"] for e in edits],
                    "confirmed_at": time.time(),
                },
            )
            return self.snapshot(after)
        if action == "approve":
            if req.get("manual_fields_reviewed") is not True:
                raise host.Refused("Review all unsupported fields personally first.")
            if any(
                f["required"]
                and (not f["value"] or f["type"] == "checkbox" and f["value"] != "Yes")
                for f in data["fields"]
            ):
                raise host.Refused("Detected required field unresolved.")
            self.approval = rev
            atomic(
                self.folder / "final-review-approval.json",
                {
                    "session": self.session,
                    "revision": rev,
                    "packet_fingerprint": self.packet["fingerprint"],
                    "approved_at": time.time(),
                    "manual_fields_reviewed": True,
                    "final_submit": "candidate_only",
                },
            )
            return self.snapshot(data)
        raise host.Refused("Unsupported review action; submission is not available.")

    def poll(self, page):
        self.heartbeat()
        for request in sorted(self.folder.glob("request-*.json")):
            nonce = request.stem.removeprefix("request-")
            if not HEX.fullmatch(nonce):
                continue
            claimed = self.folder / f"processing-{nonce}.json"
            try:
                os.replace(request, claimed)
            except FileNotFoundError:
                continue
            try:
                result = {"ok": True, "review": self.handle(page, read(claimed))}
            except host.Refused as exc:
                result = {"ok": False, "error": str(exc)}
            except Exception:
                result = {"ok": False, "error": "Review operation failed; inspect before retrying."}
            finally:
                claimed.unlink(missing_ok=True)
            atomic(self.folder / f"response-{nonce}.json", result)

    def close(self):
        self.approval = None
        (self.folder / "final-review-approval.json").unlink(missing_ok=True)
        self.heartbeat(closed=True)


def request(folder, action, revision=None, edits=None, authorised=False, manual=False):
    session = read(folder / "session.json")
    if session["closed"] or time.time() - session["heartbeat"] > 10:
        raise host.Refused("Review bridge is not active; do not reopen an existing attempt.")
    nonce = uuid4().hex
    path = folder / f"request-{nonce}.json"
    response = folder / f"response-{nonce}.json"
    atomic(
        path,
        {
            "action": action,
            "session": session["session"],
            "attempt_id": session["attempt_id"],
            "packet_fingerprint": session["packet_fingerprint"],
            "created": time.time(),
            "revision": revision,
            "candidate_authorised": authorised,
            "edits": edits,
            "manual_fields_reviewed": manual,
        },
    )
    deadline = time.monotonic() + TTL
    while time.monotonic() < deadline:
        if response.exists():
            result = read(response)
            response.unlink()
            return result
        time.sleep(0.2)
    path.unlink(missing_ok=True)
    raise host.Refused("No verified response; inspect before retrying.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("application_id", type=int)
    p.add_argument("attempt_id")
    p.add_argument("action", choices=("inspect", "edit", "approve"))
    p.add_argument("--revision")
    p.add_argument("--input", type=Path)
    p.add_argument("--candidate-authorised", action="store_true")
    p.add_argument("--manual-fields-reviewed", action="store_true")
    a = p.parse_args()
    try:
        if a.action != "inspect" and (
            not a.candidate_authorised or not DIGEST.fullmatch(a.revision or "")
        ):
            raise host.Refused("Explicit authorisation and exact live review revision required.")
        folder = directory(a.application_id, a.attempt_id)
        if not (folder / "session.json").is_file():
            raise host.Refused("This browser attempt predates the bridge or is unavailable.")
        edits = read(a.input) if a.action == "edit" and a.input else None
        result = request(
            folder, a.action, a.revision, edits, a.candidate_authorised, a.manual_fields_reviewed
        )
    except (OSError, ValueError, host.Refused) as exc:
        result = {"ok": False, "error": str(exc)}
    print(json.dumps(result, ensure_ascii=True), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
