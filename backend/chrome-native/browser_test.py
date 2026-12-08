import base64
import hashlib
import json
from pathlib import Path

from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parent.parent
origin = "chrome-extension://oekfjnojjgecaaakfkflmmgfdpcgdhna/"
manifest = json.loads((root / "chrome-extension" / "manifest.json").read_text())
assert (
    manifest["permissions"] == ["activeTab", "scripting", "nativeMessaging"]
    and "host_permissions" not in manifest
)
key = base64.b64decode(manifest["key"])
assert (
    "".join(chr(97 + int(c, 16)) for c in hashlib.sha256(key).hexdigest()[:32])
    == origin.split("/")[2]
)
print("Manifest permissions and ID passed", flush=True)
url = "https://jobs.ashbyhq.com/demo/00000000-0000-4000-8000-000000000000/application"
html = """<!DOCTYPE html>
<h1>Fixture Engineer</h1>
<form>
<label for="name">Name</label>
<input id="name">
<div>
<div>What's your current notice period?</div>
<input id="notice">
</div>
<label for="mission">How can you accelerate our mission?</label>
<textarea id="mission">
</textarea>
<label for="email">Email</label>
<input id="email" value="keep@example.test" type="email">
<div>
<label>Will you need sponsorship?</label>
<button type="button">Yes</button>
<button type="button">No</button>
</div>
<label for="cv">Resume</label>
<input type=file id=cv>
<button id=submit>Submit Application</button>
</form>
<script>window.submits=0;
document.querySelector('form').addEventListener('submit',e=>{e.preventDefault();
window.submits++});
window.clicks=0;
document.querySelectorAll('button').forEach(b=>b.addEventListener('click',()=>window.clicks++));</script>"""
fields = [
    {"label": "Name", "type": "text", "value": "Fixture Person"},
    {"label": "What's your current notice period?", "type": "text", "value": "one month"},
    {
        "label": "How can you accelerate our mission?",
        "type": "textarea",
        "value": "Synthetic statement.",
    },
    {"label": "Email", "type": "email", "value": "new@example.test"},
    {"label": "Will you need sponsorship?", "type": "yes-no", "value": "No"},
    {"label": "Nonexistent question", "type": "text", "value": "must not leak"},
]
packet = {"role": "Fixture Engineer", "url": url, "fields": fields}
with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="chrome", headless=True)
    page = browser.new_page()
    page.route(
        "**/*",
        lambda route: (
            route.fulfill(status=200, content_type="text/html", body=html)
            if route.request.url == url
            else route.abort()
        ),
    )
    page.goto(url)
    page.add_script_tag(content=(root / "chrome-extension" / "fill.js").read_text(encoding="utf-8"))
    bad = page.evaluate(
        "p=>fillApproved({...p,url:'https://jobs.ashbyhq.com/wrong/application'})", packet
    )
    assert "error" in bad and page.locator("#name").input_value() == ""
    bad = page.evaluate("p=>fillApproved({...p,role:'Wrong Role'})", packet)
    assert "error" in bad and page.locator("#name").input_value() == ""
    r = page.evaluate("p=>fillApproved(p)", packet)
    print(json.dumps(r), flush=True)
    assert page.locator("#name").input_value() == "Fixture Person"
    assert page.locator("#notice").input_value() == "one month"
    assert page.locator("#mission").input_value() == "Synthetic statement."
    assert page.locator("#email").input_value() == "keep@example.test"
    assert page.locator("#cv").input_value() == ""
    assert page.evaluate("window.submits===0 && window.clicks===0")
    browser.close()
print("Offline browser fixture passed; no real employer form used.", flush=True)
