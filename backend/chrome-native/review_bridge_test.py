"""Synthetic isolated review bridge regression, no employer traffic."""

import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import host
import one_click
from playwright.sync_api import sync_playwright
from review_bridge import Bridge, request

URL = "https://fixture.pinpointhq.com/en/postings/12345678-abcd-1234-abcd-123456789abc/applications/new"
BACK = URL.removesuffix("/applications/new")
HTML = f"""<!doctype html>
<title>New Application | Fixture Engineer | Fixture Employer Careers</title>
<a class="external-panel__back-link" href="{BACK}">Fixture Engineer</a>
<h1>Apply</h1>
<form method="post" action="{URL.removesuffix("/new")}">
<label>First Name<input name="application_form[application][first_name]" required></label>
<label>Email<input name="application_form[application][email]" type="email" required></label>
<input name="application_form[application][address1]" required>
<label class="external-form__label"
 for="application_form_application_answers_attributes_1_boolean_answer">
<span class="external-form__label--title external-form__label--required">
Have you held clearance?</span></label>
<label><input type="radio"
 name="application_form[application][answers_attributes][1][boolean_answer]"
 value="true">Yes</label>
<label><input type="radio"
 name="application_form[application][answers_attributes][1][boolean_answer]"
 value="false">No</label>
<select name="application_form[application][date_of_birth(2i)]">
<option value="">Month</option>
<option value="1">January</option></select>
<label><input type="checkbox" name="application[process_information]" required>
Allow us to process your personal information</label>
<label>Resume<input type="file" name="application_form[application][cv]"
 accept="application/pdf"></label>
<div class="react-select__control">
<div class="react-select__value-container"><span class="react-select__single-value"></span>
<input class="react-select__input" role="combobox" aria-label="Source" aria-expanded="false"
id="application_form_application_answers_attributes_0_text_answer"></div></div>
<select hidden id="application_form_application_answers_attributes_0_mobile_select">
<option value="blank">Select...</option>
<option value="Other">Other</option>
<option value="Referral">Referral</option></select>
<label>Optional personal demographic<input name="demographic"></label>
<button>Submit Application</button></form>
<script>
window.submitted=0;
document.querySelector('form').onsubmit=e=>{{e.preventDefault();window.submitted++}};
const widget=document.querySelector('[role=combobox]');
widget.onclick=()=>{{
  if(document.querySelector('#choices'))return;
  const menu=document.createElement('div');menu.id='choices';menu.setAttribute('role','listbox');
  for(const text of ['Other','Referral']){{
    const option=document.createElement('div');option.setAttribute('role','option');
    option.textContent=text;option.onclick=()=>{{
      document.querySelector('.react-select__single-value').textContent=text;
      widget.setAttribute('aria-expanded','false');menu.remove();
    }};menu.append(option);
  }}
  widget.after(menu);widget.setAttribute('aria-controls','choices');widget.setAttribute('aria-expanded','true');
}};
</script>"""


def refuse(fn):
    try:
        fn()
    except host.Refused:
        return
    raise AssertionError("Unsafe operation accepted")


with TemporaryDirectory() as tmp, sync_playwright() as pw:
    browser = pw.chromium.launch(channel="chrome", headless=True)
    page = browser.new_page(service_workers="block")
    page.route(
        "**/*",
        lambda r: (
            r.fulfill(status=200, content_type="text/html", body=HTML)
            if r.request.url == URL and r.request.method == "GET"
            else r.abort()
        ),
    )
    page.goto(URL)
    pdf = b"%PDF-1.4 synthetic only"
    page.locator("input[type=file]").set_input_files(
        {"name": "Fixture CV.pdf", "mimeType": "application/pdf", "buffer": pdf}
    )
    packet = {
        "url": URL,
        "role": "Fixture Engineer",
        "employer": "Fixture Employer",
        "platform": "pinpoint",
        "application_id": 42,
        "attempt_id": "b" * 32,
        "fingerprint": "a" * 64,
        "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
        "fields": [],
    }
    bridge = Bridge(Path(tmp) / "review", packet, one_click.fill_page, lambda: packet)
    base = {
        "session": bridge.session,
        "attempt_id": packet["attempt_id"],
        "packet_fingerprint": packet["fingerprint"],
    }

    def call(action, **kwargs):
        return bridge.handle(page, base | {"created": time.time(), "action": action} | kwargs)

    initial = call("inspect")
    fields = {f["label"]: f for f in initial["fields"]}
    assert fields["Source"]["choices"] == ["Other", "Referral"]
    assert fields["Have you held clearance?"]["choices"] == ["Yes", "No"]
    assert "Optional personal demographic" in [m["label"] for m in initial["manual"]]
    edit = [
        {"key": fields["First name"]["key"], "value": "Fixture"},
        {"key": fields["Email address"]["key"], "value": "fixture@example.test"},
        {"key": fields["Address line 1"]["key"], "value": "Fixture street"},
        {"key": fields["Have you held clearance?"]["key"], "value": "No"},
        {"key": fields["Date of birth – month"]["key"], "value": "January"},
        {"key": fields["Allow us to process your personal information"]["key"], "value": "Yes"},
    ]
    refuse(lambda: call("edit", revision=initial["revision"], edits=edit))
    refuse(
        lambda: call(
            "approve",
            revision=initial["revision"],
            candidate_authorised=True,
            manual_fields_reviewed=True,
        )
    )
    refuse(
        lambda: call(
            "edit",
            revision=initial["revision"],
            candidate_authorised=True,
            edits=edit + [{"key": "nonexistent", "value": "bad"}],
        )
    )
    assert (
        page.locator("input[name='application_form[application][first_name]']").input_value() == ""
    )
    updated = call("edit", revision=initial["revision"], candidate_authorised=True, edits=edit)
    assert updated["revision"] != initial["revision"]
    refuse(
        lambda: call("edit", revision=initial["revision"], candidate_authorised=True, edits=edit)
    )
    refuse(
        lambda: call(
            "edit",
            revision=updated["revision"],
            candidate_authorised=True,
            edits=[{"key": fields["Source"]["key"], "value": "Invented option"}],
        )
    )
    updated = call(
        "edit",
        revision=updated["revision"],
        candidate_authorised=True,
        edits=[{"key": fields["Source"]["key"], "value": "Other"}],
    )
    assert next(f["value"] for f in updated["fields"] if f["label"] == "Source") == "Other"
    refuse(lambda: call("approve", revision=updated["revision"], candidate_authorised=True))
    final = call(
        "approve",
        revision=updated["revision"],
        candidate_authorised=True,
        manual_fields_reviewed=True,
    )
    assert final["final_approval_current"] and final["final_submit"] == "candidate_only"
    page.locator("input[name='application_form[application][first_name]']").fill("Changed")
    assert not call("inspect")["final_approval_current"]
    refuse(lambda: call("submit", revision=call("inspect")["revision"], candidate_authorised=True))
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(request, bridge.folder, "inspect")
        deadline = time.monotonic() + 8
        while not result.done() and time.monotonic() < deadline:
            bridge.poll(page)
            time.sleep(0.1)
        assert result.result(timeout=2)["ok"]
    assert page.evaluate("window.submitted===0")
    bridge.close()
    refuse(lambda: request(bridge.folder, "inspect"))
    browser.close()
print(
    "Review bridge: live field capture, exact dropdown choices, revision-bound edits, "
    "separate approval, stale rejection, mailbox, close and no-submit checks passed."
)
