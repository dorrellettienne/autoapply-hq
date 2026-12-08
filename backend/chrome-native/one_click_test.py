"""One-click safety regression; all browser requests intercepted."""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import host
import one_click as oc
from playwright.sync_api import sync_playwright

url = "https://careers.example.test/apply/123"
digest = "a" * 64
snap = {
    "application_id": 42,
    "destination": url,
    "submission_mode": "manual",
    "platform": "fixture",
}
r = {
    "snapshot": snap,
    "fingerprint": digest,
    "blockers": [],
    "attempts": [],
    "approval_current": True,
}
with patch.object(oc, "review", return_value=r):
    assert oc.check(42, "assisted", digest) == r
    assert oc.approval(42, "assisted", digest, False) == r
    for mode, key in [("assisted", "b" * 64), ("verified-submit", digest)]:
        try:
            oc.check(42, mode, key)
        except host.Refused:
            pass
        else:
            raise AssertionError("Changed snapshot or unsupported submission accepted")
with patch.object(oc, "review", return_value=r | {"attempts": [{"state": "confirmed_submitted"}]}):
    try:
        oc.check(42, "assisted", digest)
    except host.Refused:
        pass
    else:
        raise AssertionError("Existing attempt accepted")
failed = {"state": "confirmed_failure", "evidence": {"kind": "confirmed_not_received"}}
with patch.object(oc, "review", return_value=r | {"attempts": [failed]}):
    assert oc.check(42, "assisted", digest, retry_confirmed=True)["attempts"] == [failed]
    try:
        oc.check(42, "assisted", digest)
    except host.Refused:
        pass
    else:
        raise AssertionError("Retry accepted without explicit retry flag")
for prior in (
    {"state": "submission_in_progress"},
    {"state": "submission_unverified"},
    {"state": "confirmed_submitted"},
    {"state": "confirmed_failure", "evidence": None},
):
    with patch.object(oc, "review", return_value=r | {"attempts": [failed, prior]}):
        try:
            oc.check(42, "assisted", digest, retry_confirmed=True)
        except host.Refused:
            pass
        else:
            raise AssertionError("Unsafe retry accepted")
print("Explicit confirmed non-submission retry and duplicate protections passed.", flush=True)
print("Fingerprint, explicit approval, duplicate and adapter checks passed.", flush=True)
html = """<!doctype html><h1>Fixture Engineer</h1><form>
<label for=name>Name</label><input id=name>
<label for=cv>Resume</label><input id=cv type=file accept=".pdf">
<label for=cover>Cover letter</label><input id=cover type=file accept=".pdf">
<button>Submit Application</button></form>
<script>window.submitted=0;document.querySelector('form').onsubmit=e=>{e.preventDefault();window.submitted++}</script>"""
with TemporaryDirectory() as tmp, sync_playwright() as pw:
    file = Path(tmp) / "cv.pdf"
    file.write_bytes(b"%PDF-1.4 synthetic fixture only")
    p = {
        "url": url,
        "role": "Fixture Engineer",
        "fields": [
            {
                "id": "name",
                "label": "Name",
                "type": "text",
                "category": "full_name",
                "value": "Fixture Candidate",
            }
        ],
        "pdf_label": "Resume",
        "pdf_path": str(file),
        "pdf_sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
    }
    browser = pw.chromium.launch(channel="chrome", headless=True)
    ctx = browser.new_context(service_workers="block")
    page = ctx.new_page()
    page.route(
        "**/*",
        lambda route: (
            route.fulfill(status=200, content_type="text/html", body=html)
            if route.request.url == url
            else route.abort()
        ),
    )
    page.goto(url)
    assert not oc.fill_page(page, p, "preview").get("error")
    assert page.locator("#name").input_value() == ""
    assert not oc.fill_page(page, p, "fill").get("error")
    assert page.locator("#name").input_value() == "Fixture Candidate"
    bad = p | {"pdf_sha256": "b" * 64}
    try:
        oc.attach_pdf(page, bad)
    except host.Refused:
        pass
    else:
        raise AssertionError("Tampered PDF accepted")
    assert not page.locator("#cv").input_value()
    with patch.object(host, "cv_basename", return_value="Fixture Candidate CV"):
        assert oc.attach_pdf(page, p) == "attached: review"
    assert page.locator("#cv").evaluate("e=>e.files[0].name") == "Fixture Candidate CV.pdf"
    assert not page.locator("#cover").input_value()
    assert "existing" in oc.attach_pdf(page, p)
    assert page.evaluate("window.submitted===0")
    assert oc.hint(page, url) is None
    browser.close()
print(
    "Offline form fill, named CV integrity, attachment preservation and no-submit checks passed.",
    flush=True,
)

# Pinpoint uses a generic Apply heading, an exact branded title and a posting backlink.
pin_url = (
    "https://fixture.pinpointhq.com/en/postings/"
    "12345678-abcd-1234-abcd-123456789abc/applications/new"
)
back = pin_url.removesuffix("/applications/new")
pin_html = (
    "<title>New Application | Fixture Engineer | Fixture Employer Careers</title>"
    '<a class="external-panel__back-link" href="' + back + '">Fixture Engineer</a>'
    '<h1>Apply</h1><form><label for="name">Name</label><input id="name">'
    '<input name="application_form[application][address1]" id="address">'
    '<label for="application_form_application_answers_attributes_1_boolean_answer" '
    'class="external-form__label"><span class="external-form__label--title">'
    "Do you hold clearance?</span></label>"
    '<label><input id="yes" type="radio" '
    'name="application_form[application][answers_attributes][1][boolean_answer]">Yes</label>'
    '<label><input id="no" type="radio" '
    'name="application_form[application][answers_attributes][1][boolean_answer]">No</label>'
    '<label for="file">Attach Resume</label><input type="file" id="file" '
    'name="application_form[application][cv]" accept="application/pdf">'
    "<button>Submit Application</button></form>"
    '<script>window.submitted=0;document.querySelector("form").onsubmit=e=>'
    "{e.preventDefault();window.submitted++}</script>"
)
with TemporaryDirectory() as tmp, sync_playwright() as pw:
    file = Path(tmp) / "cv.pdf"
    file.write_bytes(b"%PDF-1.4 synthetic fixture only")
    packet = {
        "url": pin_url,
        "role": "Fixture Engineer",
        "employer": "Fixture Employer",
        "platform": "pinpoint",
        "fields": [
            {"label": "Name", "type": "text", "category": "full_name", "value": "Fixture Person"},
            {
                "label": "Address line 1",
                "type": "text",
                "category": "question",
                "value": "Fixture street",
            },
            {"label": "Do you hold clearance?", "type": "radio", "value": "No"},
        ],
        "pdf_label": "Resume/CV",
        "pdf_path": str(file),
        "pdf_sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
    }
    browser = pw.chromium.launch(channel="chrome", headless=True)
    page = browser.new_page()
    page.route(
        "**/*",
        lambda route: (
            route.fulfill(status=200, content_type="text/html", body=pin_html)
            if route.request.url == pin_url
            else route.abort()
        ),
    )
    page.goto(pin_url)
    for bad in (
        packet | {"role": "Wrong Role"},
        packet | {"employer": "Wrong Employer"},
        packet | {"url": pin_url + "#wrong"},
    ):
        assert oc.fill_page(page, bad, "fill").get("error")
    page.locator("a").evaluate("(e)=>e.href='/en/postings/wrong'")
    assert oc.fill_page(page, packet, "fill").get("error")
    page.locator("a").evaluate("(e,url)=>e.href=url", back)
    assert not oc.fill_page(page, packet, "preview").get("error")
    assert not page.locator("#name").input_value()
    assert not page.locator("#no").is_checked()
    assert not oc.fill_page(page, packet, "fill").get("error")
    assert page.locator("#name").input_value() == "Fixture Person"
    assert page.locator("#address").input_value() == "Fixture street"
    assert page.locator("#no").is_checked()
    assert not page.locator("#yes").is_checked()
    with patch.object(host, "cv_basename", return_value="Fixture CV"):
        assert oc.attach_pdf(page, packet) == "attached: review"
    assert page.locator("#file").evaluate("e=>e.files[0].name") == "Fixture CV.pdf"
    assert page.evaluate("window.submitted===0")
    browser.close()
print("Pinpoint identity, wrong employer/role/URL rejection, radio, address and CV tests passed.")
