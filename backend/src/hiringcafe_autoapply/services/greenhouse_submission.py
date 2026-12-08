"""Greenhouse execution for verified native HTML forms, with a single permitted POST."""

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urljoin

from ..models.application import fingerprint
from ..storage.application_repository import QueueError
from .application_browser import (
    FIELDS_SCRIPT,
    adapter_for,
    assess_page,
    public_host,
    redacted_url,
    route_allowed,
)
from .application_submission import Confirmation

RECEIPT = re.compile(
    r"thank you for applying|your application (?:has been|was) (?:received|submitted)"
    r"|application submitted successfully",
    re.I,
)
REFERENCE = re.compile(
    r"\b(?:application|confirmation) (?:reference|number|id)[: #]+([\w-]+)", re.I
)


def fill_approved_form(form, fields, *, cv_upload=None):
    for row in fields:
        value = row["value"]
        label = row["label"]
        field = form.get_by_label(label, exact=True)
        if field.count() != 1:
            raise QueueError("A reviewed control is missing or ambiguous on the current form")
        kind = row["type"]
        if value is None:
            if kind in {"checkbox", "radio"}:
                if field.is_checked():
                    raise QueueError("The employer form preselects an unapproved answer")
            elif (
                kind
                in {
                    "text",
                    "tel",
                    "email",
                    "textarea",
                    "url",
                    "number",
                    "select-one",
                    "file",
                }
                and field.input_value()
            ):
                raise QueueError("The employer form supplies an unapproved default")
            continue
        if kind == "file":
            if not cv_upload or row.get("category") != "cv":
                raise QueueError("A verified named PDF attachment is required")
            content = Path(value).read_bytes()
            if (
                not content.startswith(b"%PDF-")
                or hashlib.sha256(content).hexdigest() != cv_upload["sha256"]
            ):
                raise QueueError("Approved PDF content changed")
            field.set_input_files(
                {
                    "name": cv_upload["filename"],
                    "mimeType": "application/pdf",
                    "buffer": content,
                }
            )
        elif kind == "select-one":
            field.select_option(label=value)
        elif kind == "checkbox":
            field.set_checked(value.casefold() == "yes")
        elif kind in {"text", "tel", "email", "textarea", "url", "number"}:
            field.fill(value)
        else:
            raise QueueError("This required application control needs manual verification")


class GreenhouseSubmission:
    def __init__(self, screenshot):
        self.screenshot = screenshot

    def submit(self, snapshot, before_action):
        from playwright.sync_api import Error, sync_playwright

        landing = snapshot["destination"]
        expected = snapshot["native_submission_forms"]
        if (
            snapshot["platform"] != "greenhouse"
            or len(expected) != 1
            or snapshot["destination_fingerprint"] != fingerprint(landing)
        ):
            raise QueueError("The approved Greenhouse destination and form are not reproducible")
        host = public_host(landing)
        if adapter_for(host).name != "greenhouse":
            raise QueueError("The destination is outside the verified Greenhouse platform")
        stage = "inspect"
        action = None
        post_used = False
        confirmation_url = None

        def handle(route):
            nonlocal post_used, confirmation_url
            request = route.request
            url, method = request.url, request.method
            allowed_read = method == "GET" and (
                (stage == "inspect" and url == landing)
                or (stage == "receipt" and url == confirmation_url)
            )
            allowed_post = (
                stage == "action" and method == "POST" and url == action and not post_used
            )
            if not (allowed_read or allowed_post):
                route.abort()
                return
            if allowed_post:
                post_used = True
            try:
                response = route.fetch(max_redirects=0, max_retries=0, timeout=15000)
                location = response.headers.get("location")
                if allowed_post and 300 <= response.status < 400 and location:
                    target = urljoin(url, location)
                    if route_allowed(target, "GET", {host}):
                        confirmation_url = target
                    route.fulfill(
                        status=200, content_type="text/html", body="<p>Checking receipt</p>"
                    )
                elif 300 <= response.status < 400:
                    route.abort()
                else:
                    route.fulfill(response=response)
            except Error:
                route.abort()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=False)
            try:
                context = browser.new_context(
                    java_script_enabled=False, service_workers="block", accept_downloads=False
                )
                context.route("**/*", handle)
                context.route_web_socket("**/*", lambda websocket: websocket.close())
                page = context.new_page()
                page.set_default_timeout(20000)
                response = page.goto(landing, wait_until="domcontentloaded")
                if not response or response.status != 200 or page.url != landing:
                    raise QueueError("Current Greenhouse destination could not be verified")
                data = page.evaluate(FIELDS_SCRIPT)
                vacancy = SimpleNamespace(
                    title=snapshot["role"],
                    employer=snapshot["employer"],
                    employer_requisition_id=snapshot["requisition_id"],
                )
                if (
                    assess_page(vacancy, data, page.url, response.status, [])["availability"]
                    != "open"
                ):
                    raise QueueError("The employer form no longer verifies as open")
                native = data["nativeForms"]
                if (
                    len(native) != 1
                    or fingerprint(native[0]["action"]) != expected[0]["fingerprint"]
                    or native[0]["enctype"] != expected[0]["enctype"]
                    or not route_allowed(native[0]["action"], "GET", {host})
                ):
                    raise QueueError("Greenhouse form action changed after approval")
                observed = adapter_for(host).fields(data)
                approved = [
                    {
                        key: value
                        for key, value in row.items()
                        if key
                        not in {
                            "value",
                            "action",
                            "answer_provenance",
                            "review_note",
                        }
                    }
                    for row in snapshot["fields"]
                ]
                if observed != approved:
                    raise QueueError("Greenhouse form fields changed after approval")
                action = native[0]["action"]
                form = page.locator("form[action]")
                button = form.get_by_role("button", name="Submit application", exact=True)
                if form.count() != 1 or button.count() != 1 or not button.is_enabled():
                    raise QueueError(
                        "A unique native Greenhouse submission button was not verified"
                    )
                if any(row["type"] == "file" and row["value"] for row in snapshot["fields"]):
                    if native[0]["enctype"] != "multipart/form-data":
                        raise QueueError("The verified form cannot carry the approved attachment")
                stage = "fill"
                fill_approved_form(form, snapshot["fields"], cv_upload=snapshot.get("cv_upload"))
                if not form.evaluate("(form) => form.checkValidity()"):
                    raise QueueError("The native form has missing or invalid required answers")
                before_action()
                stage = "action"
                button.click()
                page.wait_for_load_state("domcontentloaded")
                if not post_used:
                    return None
                if confirmation_url:
                    stage = "receipt"
                    page.goto(confirmation_url, wait_until="domcontentloaded")
                text = page.locator("body").inner_text()
                if not RECEIPT.search(text):
                    return None
                reference = REFERENCE.search(text)
                self.screenshot.parent.mkdir(parents=True, exist_ok=True)
                try:
                    page.screenshot(path=str(self.screenshot))
                except Error:
                    screenshot = None
                else:
                    screenshot = str(self.screenshot.resolve())
                return Confirmation(
                    kind="employer_reference" if reference else "employer_confirmation_page",
                    reference=reference[1] if reference else redacted_url(page.url),
                    observed_at=datetime.now(UTC),
                    screenshot=screenshot,
                )
            finally:
                browser.close()
