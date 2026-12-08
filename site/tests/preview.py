"""Exercise the actual Site Worker and local D1 with synthetic records in Edge."""

import argparse
import json
import os
import subprocess
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def fixture():
    source = """
    import { syntheticProjection } from './tests/fixture.ts';
    process.stdout.write(JSON.stringify(syntheticProjection()));
    """
    return json.loads(subprocess.check_output(["node", "--import", "tsx", "--input-type=module", "-e", source]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default="http://127.0.0.1:4173", choices=["http://127.0.0.1:4173"])
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    projection = fixture()
    origin = args.origin
    headers = {"X-AutoApply-Agent-Authorization": "Bearer " + os.environ["HQ_AGENT_SECRET"]}
    payload = {"kind": "read_projection", "projection": projection}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        desktop = browser.new_context(viewport={"width": 1390, "height": 960})
        api = desktop.request
        paths = origin + "/api/"
        assert api.get(paths + "hq").status == 401
        # The local gateway removes bogus browser identity and simulates the Sites sign-in.
        assert api.get(paths + "hq", headers={"oai-authenticated-user-id": "local_seedy"}).status == 401
        assert api.get(paths + "hq", headers=headers).status == 401
        assert api.post(paths + "agent", data=payload).status == 401
        assert api.post(paths + "agent", headers=headers, data={"kind": "exchange"}).status == 405
        assert api.post(paths + "hq", data={"action": "prepare"}).status == 405
        accepted = api.post(paths + "agent", headers=headers, data=payload)
        assert accepted.status == 200 and accepted.json()["status"] == "accepted", accepted.status
        assert api.post(paths + "agent", headers=headers, data=payload).json()["status"] == "unchanged"
        older = payload | {"projection": projection | {"generated_at": "2026-01-01T00:00:00.000Z"}}
        assert api.post(paths + "agent", headers=headers, data=older).json()["status"] == "unchanged"

        page = desktop.new_page()
        page.goto(origin + "/signin-with-chatgpt?return_to=%2F")
        report = api.get(paths + "hq")
        assert report.headers.get("cache-control") == "private, no-store"
        assert report.json()["projection"] == projection
        assert api.post(paths + "hq", data={"action": "approve"}).status == 405
        expect(page.get_by_role("heading", name="Overview", exact=True)).to_be_visible()
        expect(page.get_by_text("Latest successful synchronisation")).to_be_visible()
        expect(page.get_by_role("link", name="Open application")).to_be_visible()
        if args.screenshots:
            args.screenshots.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=args.screenshots / "phase1-desktop.png", full_page=True)
        page.keyboard.press("Tab")
        expect(page.get_by_role("link", name="Skip to content")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator("main")).to_be_focused()

        page.get_by_role("link", name="Open application").click()
        expect(page.get_by_text("CV version 2")).to_be_visible()
        expect(page.get_by_text("91%", exact=False)).to_be_visible()
        page.get_by_role("link", name="Discover", exact=True).click()
        role = page.locator('details').filter(has_text='Software Support Engineer')
        role.get_by_text('Software Support Engineer', exact=True).click()
        expect(role.get_by_text('Employer form verified', exact=False)).to_be_visible()
        expect(role.get_by_text('Service monitoring', exact=True)).to_be_visible()
        page.get_by_label("Posting date").select_option("older")
        expect(page.get_by_text("Provisional fit 69/100", exact=True)).to_be_visible()
        page.get_by_label("Posting date").select_option("unknown")
        expect(page.get_by_text("Systems Support Analyst")).to_be_visible()
        page.get_by_role("link", name="Pipeline", exact=True).click()
        page.get_by_label("Stage").select_option("confirmed_submission")
        page.get_by_text("Application Engineer", exact=True).click()
        expect(page.get_by_text("Acknowledged", exact=True)).to_be_visible()
        page.get_by_role("link", name="Discover", exact=True).click()
        expect(page.get_by_label("Posting date")).to_have_value("unknown")
        page.get_by_role("link", name="Settings", exact=True).click()
        expect(page.get_by_role("heading", name="System diagnostics")).to_be_visible()
        expect(page.get_by_text("Latest complete import", exact=True)).to_be_visible()

        for age, state in (("2026-01-01T00:00:00.000Z", "Source offline."), (report.json()["received_at"], "Last update is stale.")):
            response = report.json()
            response["projection"]["generated_at"] = "2026-01-01T00:00:00.000Z"
            response["received_at"] = age
            handler = lambda route: route.fulfill(json=response)  # noqa: E731
            page.route("**/api/hq", handler)
            page.get_by_role("button", name="Refresh").click()
            expect(page.get_by_text(state)).to_be_visible()
            page.unroute("**/api/hq", handler)
        page.route("**/api/hq", lambda route: route.fulfill(status=503, json={"error": "synthetic"}))
        page.get_by_role("button", name="Refresh").click()
        expect(page.get_by_text("The latest update could not be retrieved.")).to_be_visible()
        expect(page.get_by_text("Showing the last verified update.")).to_be_visible()

        mobile = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, device_scale_factor=1)
        phone = mobile.new_page()
        phone.goto(origin + "/signin-with-chatgpt?return_to=%2F")
        expect(phone.get_by_role("link", name="Open application")).to_be_visible()
        assert not phone.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        if args.screenshots:
            phone.screenshot(path=args.screenshots / "phase1-mobile.png", full_page=True)
        phone.get_by_role("link", name="Review", exact=True).click()
        expect(phone.get_by_role("heading", name="Review", exact=True)).to_be_visible()
        assert not phone.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        browser.close()
    print("Local D1 routes, desktop and mobile layouts, keyboard, filters and degraded states passed.")


if __name__ == "__main__":
    main()
