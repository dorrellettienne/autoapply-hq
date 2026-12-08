"""Keep public vacancy evidence distinct from actual application form access."""


def combine(public, browser):
    if not public or public.get("availability") != "open":
        return browser
    if browser.get("availability") in {"open", "closed"}:
        # A form is usable only on the browser's own identity/access evidence.
        return browser
    # An unavailable private form does not erase independently verified public
    # availability. Preserve the actual access failure, never unverified fields.
    return public | {
        "form_accessible": False,
        "authentication": browser.get("authentication", "unknown"),
        "http_status": browser.get("http_status"),
        "fields": [],
        "native_submission_forms": [],
        "browser_blockers": list(
            dict.fromkeys([*browser.get("browser_blockers", []), "application_form_unverified"])
        ),
        "visited": list(dict.fromkeys([*public.get("visited", []), *browser.get("visited", [])])),
        "form_inspection_destination": browser.get("destination"),
        "form_inspection_failure_type": browser.get("failure_type"),
    }
