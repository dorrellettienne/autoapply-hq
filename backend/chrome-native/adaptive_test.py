"""Synthetic multi-platform regression. All page requests intercepted; no live forms."""

from pathlib import Path

from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parent.parent
code = (root / "chrome-extension" / "fill.js").read_text(encoding="utf-8")
urls = [
    ("Ashby", "https://jobs.ashbyhq.com/demo/00000000-0000-4000-8000-000000000000/application"),
    ("Greenhouse", "https://job-boards.greenhouse.io/demo/jobs/1234"),
    ("Pinpoint", "https://demo.pinpointhq.com/en/postings/test/applications/new"),
    ("Workable", "https://apply.workable.com/demo/j/TEST/apply/"),
    (
        "Workday",
        "https://demo.wd1.myworkdayjobs.com/en-US/careers/job/Engineer/apply?source=careers",
    ),
    ("Generic employer", "https://careers.example.test/apply/engineering?job=123"),
]
html = """<!doctype html><h1>Apply for Fixture Engineer</h1>
<form><label for="first">Given name *</label><input id="first">
<label for="last">Surname</label><input id="last">
<label for="email">E-mail address</label><input id="email" type=email>
<label for="salary">Expected annual salary</label><input id="salary" type=number>
<label for="why">Why this role?</label><textarea id="why"></textarea>
<label for="remote">Can you work remotely?</label><select id="remote">
<option value="">Select an option</option><option value="y">Yes</option>
<option value="n">No</option></select>
<label for="notice">Notice period</label><input id="notice" value="keep me">
<label for="duplicate1">Portfolio</label><input id="duplicate1" type=url>
<label for="duplicate2">Portfolio</label><input id="duplicate2" type=url>
<label for="unseen">New question?</label><textarea id="unseen"></textarea>
<label for="password">Password</label><input id="password" type=password>
<label for="hidden">Hidden question</label><input id="hidden" type=hidden>
<label for="cv">Resume</label><input id="cv" type=file>
<button id="submit">Submit Application</button></form>
<script>window.submits=0;window.clicks=0;document.querySelector('form').addEventListener('submit',e=>{e.preventDefault();window.submits++});document.querySelector('button').addEventListener('click',()=>window.clicks++);</script>"""


def f(id, label, kind, value, category="question"):
    return {"id": id, "label": label, "type": kind, "value": value, "category": category}


fields = [
    f("1", "First name", "text", "Fixture", "first_name"),
    f("2", "Last name", "text", "Candidate", "last_name"),
    f("3", "Email", "email", "fixture@example.test", "email"),
    f("4", "Expected annual salary", "number", "45000"),
    f("5", "Why this role?", "textarea", "Fixture answer"),
    f("6", "Can you work remotely?", "yes-no", "Yes"),
    f("7", "Notice period", "text", "one month"),
    f("8", "Portfolio", "url", "https://example.test/portfolio"),
    f("9", "Password", "text", "do-not-fill"),
    f("10", "Hidden question", "text", "do-not-fill"),
]


def fixture_handler(target):
    def handle(route):
        if route.request.url == target:
            route.fulfill(status=200, content_type="text/html", body=html)
        else:
            route.abort()

    return handle


with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="chrome", headless=True)
    for name, url in urls:
        ctx = browser.new_context(service_workers="block")
        page = ctx.new_page()
        page.route("**/*", fixture_handler(url))
        page.goto(url)
        page.add_script_tag(content=code)
        packet = {"role": "Fixture Engineer", "url": url, "fields": fields}
        preview = page.evaluate("p=>fillApproved(p,'preview')", packet)
        assert not preview.get("error"), preview
        assert (
            page.locator("#first").input_value() == ""
            and page.locator("#remote").input_value() == ""
        )
        bad = page.evaluate("p=>fillApproved({...p,url:p.url+'#changed'})", packet)
        assert "error" in bad and page.locator("#first").input_value() == ""
        result = page.evaluate("p=>fillApproved(p,'fill')", packet)
        assert page.locator("#first").input_value() == "Fixture", result
        assert page.locator("#last").input_value() == "Candidate"
        assert page.locator("#email").input_value() == "fixture@example.test"
        assert page.locator("#salary").input_value() == "45000"
        assert page.locator("#why").input_value() == "Fixture answer"
        assert page.locator("#remote").input_value() == "y"
        assert page.locator("#notice").input_value() == "keep me"
        assert all(
            page.locator("#" + x).input_value() == ""
            for x in ["duplicate1", "duplicate2", "unseen", "password", "hidden", "cv"]
        )
        assert page.evaluate("window.submits===0 && window.clicks===0")
        assert any("new question?" in x["labels"] for x in result["unknown"])
        assert not any("value" in x for x in result["unknown"])
        print(
            name
            + ": synthetic preview, alias mapping, dropdown, ambiguity and no-submit checks passed",
            flush=True,
        )
        ctx.close()
    browser.close()
print("Six synthetic platform URL fixtures passed; no live applications accessed.", flush=True)
