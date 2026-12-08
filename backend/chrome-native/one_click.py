"""One-click, fingerprint-bound application launch. No automatic retries."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import host
from review_bridge import Bridge, directory

ROOT = host.ROOT
FILL = ROOT / "chrome-extension" / "fill.js"
TRANSITIONS = {
    "assessment_required": "queued",
    "queued": "preparing_materials",
    "preparing_materials": "materials_ready",
    "materials_ready": "ready_for_review",
    "needs_input": "materials_ready",
    "failed": "queued",
}


def now():
    return datetime.now(UTC).isoformat()


def emit(value):
    print(json.dumps(value, ensure_ascii=True), flush=True)


def cli(*args, execute=False):
    env = os.environ.copy()
    env.update(
        HIRINGCAFE_DRY_RUN="false" if execute else "true",
        HIRINGCAFE_ENVIRONMENT="production" if execute else "development",
    )
    r = subprocess.run(
        [str(host.PYTHON), "-m", "hiringcafe_autoapply.cli", *map(str, args)],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=180 if execute else 45,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if r.returncode:
        raise host.Refused(
            "AutoApply command refused: " + args[0] + ". Inspect the current state before retrying."
        )
    return json.loads(r.stdout)


def review(app_id, mode):
    return cli(
        "application-submission-review", app_id, *(["--manual"] if mode == "assisted" else [])
    )


def check(app_id, mode, expected, *, retry_confirmed=False):
    r = review(app_id, mode)
    s = r.get("snapshot", {})
    if r.get("blockers") or r.get("fingerprint") != expected or s.get("application_id") != app_id:
        raise host.Refused("Review blocked or snapshot changed.")
    attempts = r.get("attempts", [])
    if attempts and not (
        mode == "assisted"
        and retry_confirmed
        and all(
            a.get("state") == "confirmed_failure"
            and (a.get("evidence") or {}).get("kind") == "confirmed_not_received"
            for a in attempts
        )
    ):
        raise host.Refused("Existing submission attempt; reconcile instead of retrying.")
    host.canonical_url(s.get("destination"))
    if mode == "assisted" and s.get("submission_mode") != "manual":
        raise host.Refused("Manual handoff not verified.")
    if mode == "verified-submit" and (
        s.get("platform") != "greenhouse" or len(s.get("native_submission_forms", [])) != 1
    ):
        raise host.Refused("No verified native submission route.")
    return r


def approval(app_id, mode, expected, approve_reviewed, *, retry_confirmed=False):
    r = check(app_id, mode, expected, retry_confirmed=retry_confirmed)
    if r.get("approval_current"):
        return r
    if not approve_reviewed:
        raise host.Refused("Candidate must approve the exact reviewed snapshot.")
    for _ in range(5):
        a = cli("application-show", app_id).get("application", {})
        state = a.get("state")
        if state in {"ready_for_review", "approved_for_submission"}:
            break
        target = TRANSITIONS.get(state)
        if not target or not a.get("materials_version"):
            raise host.Refused("Lifecycle or registered materials not ready.")
        check(app_id, mode, expected, retry_confirmed=retry_confirmed)
        cli(
            "application-transition",
            app_id,
            target,
            "--from-state",
            state,
            "--reference",
            "Explicit candidate one-click approval of the reviewed snapshot",
        )
    check(app_id, mode, expected, retry_confirmed=retry_confirmed)
    cli(
        "application-submission-approve",
        app_id,
        "--candidate-authorised",
        "--fingerprint",
        expected,
        "--reference",
        "Explicit candidate approval of exact reviewed packet",
        *(["--manual"] if mode == "assisted" else []),
    )
    r = check(app_id, mode, expected, retry_confirmed=retry_confirmed)
    if not r.get("approval_current"):
        raise host.Refused("Approval not current.")
    return r


def get_packet(url, app_id, digest, attempt):
    p = host.packet({"action": "packet", "url": url})
    if (
        not p.get("ok")
        or p.get("application_id") != app_id
        or p.get("fingerprint") != digest
        or p.get("attempt_id") != attempt
    ):
        raise host.Refused("Packet does not match reserved attempt.")
    return p


def fill_page(page, packet, mode):
    code = FILL.read_text(encoding="utf-8")
    return page.evaluate(
        "(a)=>{" + code + "\nreturn fillApproved(a.packet,a.mode);}",
        {
            "packet": {
                k: packet[k]
                for k in ("url", "role", "fields", "employer", "platform")
                if k in packet
            },
            "mode": mode,
        },
    )


def attach_pdf(page, packet):
    if page.url != packet["url"] or fill_page(page, packet, "preview").get("error"):
        return "manual: vacancy identity changed"
    label = packet.get("pdf_label")
    if not label:
        return "manual: CV label unavailable"
    field = page.get_by_label(label, exact=True).and_(page.locator("input[type=file]"))
    if (
        field.count() == 0
        and packet.get("platform") == "pinpoint"
        and label == "Resume/CV"
        and urlsplit(page.url).hostname.endswith(".pinpointhq.com")
    ):
        field = page.locator('form input[type=file][name="application_form[application][cv]"]')
    if field.count() != 1 or field.is_disabled():
        return "manual: CV control not uniquely matched"
    if field.evaluate("e=>e.files.length"):
        return "manual: existing attachment preserved"
    accept = (field.get_attribute("accept") or "").casefold()
    if accept and not any(x in accept for x in (".pdf", "application/pdf", "*/*")):
        return "manual: PDF not accepted"
    path = Path(packet["pdf_path"])
    if not path.is_file() or path.stat().st_size > 10 * 1024 * 1024:
        raise host.Refused("Registered CV missing or too large.")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != packet["pdf_sha256"] or not data.startswith(b"%PDF-"):
        raise host.Refused("Registered PDF integrity failed.")
    if page.url != packet["url"] or field.count() != 1:
        return "manual: destination or CV field changed"
    filename = host.cv_basename() + ".pdf"
    field.set_input_files({"name": filename, "mimeType": "application/pdf", "buffer": data})
    return (
        "attached: review"
        if field.evaluate("(e, name)=>e.files.length===1 && e.files[0].name===name", filename)
        else "manual: verify upload"
    )


def save(path, data):
    tmp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=True, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def hint(page, landing):
    a, b = urlsplit(page.url), urlsplit(landing)
    if (a.scheme, a.netloc) != (b.scheme, b.netloc):
        return None
    if page.get_by_role("button", name=re.compile(r"^submit(?: application)?$", re.I)).count():
        return None
    m = re.search(
        r"\b(?:thank you for applying|thank you for your application|"
        r"application (?:has been |was )?(?:successfully )?(?:submitted|received))\b",
        page.locator("body").inner_text(timeout=2000)[:20000],
        re.I,
    )
    if m:
        return {
            "observed_at": now(),
            "phrase": m.group(0),
            "url": a.scheme + "://" + a.netloc + a.path,
            "requires_reconciliation": True,
        }
    return None


def assisted(app_id, expected, approve_reviewed, hold_minutes, *, retry_confirmed=False):
    from playwright.sync_api import sync_playwright

    initial = check(app_id, "assisted", expected, retry_confirmed=retry_confirmed)
    s = initial["snapshot"]
    url = s["destination"]
    report = None
    path = None
    bridge = None
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=False)
        try:
            ctx = browser.new_context(service_workers="block", accept_downloads=False)
            page = ctx.new_page()
            page.set_default_timeout(15000)
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if not response or response.status >= 400 or page.url != url:
                raise host.Refused("Reviewed destination did not open.")
            public = {
                "url": url,
                "role": s["role"],
                "employer": s["employer"],
                "platform": s["platform"],
                "fields": [],
            }
            if fill_page(page, public, "preview").get("error"):
                page.wait_for_timeout(2500)
                if fill_page(page, public, "preview").get("error"):
                    raise host.Refused("Live role identity not verified.")
            # Reuse the core employer/form identity verifier before disclosure.
            from types import SimpleNamespace

            from hiringcafe_autoapply.services.application_browser import FIELDS_SCRIPT, assess_page

            job = SimpleNamespace(
                title=s["role"],
                employer=s["employer"],
                employer_requisition_id=s.get("requisition_id"),
            )
            live = assess_page(job, page.evaluate(FIELDS_SCRIPT), page.url, response.status, [])
            if (
                live.get("availability") != "open"
                or not live.get("title_matches")
                or not live.get("employer_matches")
                or not live.get("form_accessible")
                or live.get("platform") != s.get("platform")
                or live.get("destination_fingerprint") != s.get("destination_fingerprint")
            ):
                raise host.Refused(
                    "Current employer form, platform or destination cannot be verified. "
                    "No attempt reserved."
                )
            approval(
                app_id, "assisted", expected, approve_reviewed, retry_confirmed=retry_confirmed
            )
            r = cli(
                "application-submission-execute",
                app_id,
                "--manual",
                "--execute",
                "--candidate-authorised",
                "--fingerprint",
                expected,
                execute=True,
            )
            attempt = r.get("attempt_id", "")
            if not re.fullmatch(r"[a-f0-9]{32}", attempt) or r.get("snapshot") != s:
                raise host.Refused("Reservation changed; inspect the existing attempt.")
            folder = ROOT / "data" / "browser-assistant" / f"application-{app_id}"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"one-click-{attempt}.json"
            if path.exists():
                raise host.Refused("Existing attempt report; do not retry.")
            report = {
                "application_id": app_id,
                "attempt_id": attempt,
                "fingerprint": expected,
                "stage": "reserved",
                "started_at": now(),
                "final_submit": "candidate_only",
            }
            save(path, report)
            p = get_packet(url, app_id, expected, attempt)
            filled = fill_page(page, p, "fill")
            if filled.get("error"):
                raise host.Refused(filled["error"])
            report.update(
                field_results=filled.get("results", []), additional_fields=filled.get("unknown", [])
            )
            p = get_packet(url, app_id, expected, attempt)
            report.update(
                attachment=attach_pdf(page, p), stage="awaiting_candidate", updated_at=now()
            )
            save(path, report)
            emit(
                {
                    "application_id": app_id,
                    "attempt_id": attempt,
                    "stage": report["stage"],
                    "attachment": report["attachment"],
                    "filled": sum(
                        x["status"].startswith("filled:") for x in report["field_results"]
                    ),
                    "manual": sum(
                        x["status"].startswith(("manual:", "existing "))
                        for x in report["field_results"]
                    ),
                    "report_path": str(path.relative_to(ROOT)),
                    "message": "Review Chrome, finish remaining questions and CAPTCHA, "
                    "submit yourself.",
                }
            )
            if p.get("platform") == "pinpoint" and report["attachment"] == "attached: review":
                bridge = Bridge(
                    directory(app_id, attempt),
                    p,
                    fill_page,
                    lambda: get_packet(url, app_id, expected, attempt),
                )
            deadline = time.monotonic() + hold_minutes * 60
            while browser.is_connected() and not page.is_closed() and time.monotonic() < deadline:
                try:
                    if "receipt_hint" not in report:
                        evidence = hint(page, url)
                        if evidence:
                            report.update(
                                receipt_hint=evidence,
                                stage="receipt_observed_review_required",
                                updated_at=now(),
                            )
                            save(path, report)
                            emit(
                                {
                                    "application_id": app_id,
                                    "stage": report["stage"],
                                    "message": "Receipt hint requires genuine "
                                    "confirmation reconciliation.",
                                }
                            )
                    if bridge and page.url == url and "receipt_hint" not in report:
                        bridge.poll(page)
                    page.wait_for_timeout(1500)
                except Exception:
                    if page.is_closed() or not browser.is_connected():
                        break
                    time.sleep(1)
        except Exception:
            if report is not None:
                report.update(stage="manual_recovery_required", updated_at=now())
                save(path, report)
            raise
        finally:
            if bridge:
                bridge.close()
            if browser.is_connected():
                browser.close()
            if report is not None:
                report["window_closed_at"] = now()
                save(path, report)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("application_id", type=int)
    actions = p.add_mutually_exclusive_group(required=True)
    for a in ("review", "status", "launch"):
        actions.add_argument("--" + a, action="store_true")
    p.add_argument("--mode", choices=("assisted", "verified-submit"), default="assisted")
    p.add_argument("--candidate-authorised", action="store_true")
    p.add_argument("--approve-reviewed", action="store_true")
    p.add_argument("--retry-confirmed", action="store_true")
    p.add_argument("--fingerprint")
    p.add_argument("--hold-minutes", type=int, default=45)
    a = p.parse_args()
    if a.application_id < 1 or not 1 <= a.hold_minutes <= 120:
        p.error("Invalid ID or hold time")
    try:
        if a.review:
            r = review(a.application_id, a.mode)
            s = r.get("snapshot", {})
            emit(
                {
                    "application_id": a.application_id,
                    "employer": s.get("employer"),
                    "role": s.get("role"),
                    "mode": a.mode,
                    "fingerprint": r.get("fingerprint"),
                    "blockers": r.get("blockers", []),
                    "approval_current": r.get("approval_current"),
                    "attempts": [
                        {"attempt_id": x.get("attempt_id"), "state": x.get("state")}
                        for x in r.get("attempts", [])
                    ],
                }
            )
        elif a.status:
            rows = sorted(
                (ROOT / "data" / "browser-assistant" / f"application-{a.application_id}").glob(
                    "one-click-*.json"
                ),
                key=lambda x: x.stat().st_mtime,
                reverse=True,
            )
            emit(
                {
                    "application_id": a.application_id,
                    "state": cli("application-show", a.application_id)["application"]["state"],
                    "attempts": cli("application-submission-attempts", a.application_id),
                    "progress": json.loads(rows[0].read_text(encoding="utf-8")) if rows else None,
                }
            )
        else:
            if not a.candidate_authorised or not re.fullmatch(r"[a-f0-9]{64}", a.fingerprint or ""):
                raise host.Refused(
                    "Explicit candidate authorisation and exact fingerprint required."
                )
            if a.retry_confirmed and (a.mode != "assisted" or not a.approve_reviewed):
                raise host.Refused("Confirmed retry requires a new explicit assisted approval.")
            if a.mode == "assisted":
                assisted(
                    a.application_id,
                    a.fingerprint,
                    a.approve_reviewed,
                    a.hold_minutes,
                    retry_confirmed=a.retry_confirmed,
                )
            else:
                approval(a.application_id, a.mode, a.fingerprint, a.approve_reviewed)
                emit(
                    cli(
                        "application-submission-execute",
                        a.application_id,
                        "--execute",
                        "--candidate-authorised",
                        "--fingerprint",
                        a.fingerprint,
                        execute=True,
                    )
                )
    except host.Refused as e:
        emit(
            {"ok": False, "error": str(e), "message": "No automatic retry; inspect attempt status."}
        )
        return 1
    except Exception:
        emit(
            {
                "ok": False,
                "error": "Local browser workflow interrupted. "
                "Inspect application and attempt status; no automatic retry.",
            }
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
