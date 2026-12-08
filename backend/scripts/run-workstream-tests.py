"""Run selected real production-contract tests in a fresh offline workspace.

No production database copy, .env, live credentials, scheduler or employer
access. Existing pytest fixtures exercise the same implementation. Reports
are synthetic acceptance evidence, not proof of unattended production runs.
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
WORKSTREAMS = {
    "preparation": (
        "cv_handoff",
        "cv_recovery",
        "ats_baseline",
        "evidence_coverage",
        "worker_claim",
        "worker_capture",
        "worker_native_edit",
        "worker_cv_finish",
        "worker_publish",
        "suitability_handoff",
        "worker_selection",
        "hybrid_ats",
    ),
    "discovery": ("discovery_publish", "discovery", "sync", "public_detail_recovery"),
    "eligibility": (
        "application_queue",
        "history_plan",
        "history_review",
        "private_preparation",
        "recruitment",
    ),
    "quality": ("writing_review", "screening_evidence", "hybrid_ats"),
    "dashboard": ("hq_workflow", "ops_dashboard", "tracker_sync", "review_summary"),
    "submission": ("application_submission",),
    "scheduler": (
        "intelligence_route",
        "employer_recovery_budget",
        "recruitment_wake",
        "scheduler_workstream",
        "recovery_migration",
    ),
    "integration": ("workstream_integration",),
}
# Pass only mundane OS/runtime variables, never token/config variables from the parent.
OS_ENV = {
    "SYSTEMROOT",
    "WINDIR",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "OS",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    "SYSTEMDRIVE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
}


def sandbox_environment(workspace):
    workspace = workspace.resolve()
    env = {k: v for k, v in os.environ.items() if k.upper() in OS_ENV}
    home = workspace / "home"
    temp = workspace / "tmp"
    home.mkdir()
    temp.mkdir()
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(home),
            "LOCALAPPDATA": str(home),
            "TEMP": str(temp),
            "TMP": str(temp),
            "TMPDIR": str(temp),
            "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT / "scripts")]),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "HIRINGCAFE_DRY_RUN": "true",
            "HIRINGCAFE_ENVIRONMENT": "development",
            "AUTOAPPLY_TEST_ROOT": str(workspace),
            "PYTHONUTF8": "1",
        }
    )
    return env


def run(names):
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    workspace = ROOT / "data" / "test-harness" / f"{stamp}-{uuid4().hex[:8]}"
    workspace.mkdir(parents=True, exist_ok=False)
    tests = sorted({f"test_{t}.py" for name in names for t in WORKSTREAMS[name]})
    env = sandbox_environment(workspace)
    xml = workspace / "pytest.xml"
    args = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "sandbox_guard",
        "-p",
        "no:cacheprovider",
        "-c",
        str(ROOT / "pyproject.toml"),
        "--basetemp",
        str(workspace / "fixtures"),
        "--junitxml",
        str(xml),
        *[str(ROOT / "tests" / t) for t in tests],
    ]
    proc = subprocess.run(args, cwd=workspace, env=env, check=False)
    result = {
        "status": "failed",
        "mode": "isolated_synthetic",
        "workstreams": names,
        "test_files": len(tests),
        "exit_code": proc.returncode,
        "production_acceptance": False,
        "workspace": str(workspace),
    }
    if xml.is_file():
        tree = ElementTree.parse(xml)
        suites = list(tree.getroot().iter("testsuite"))
        counts = {
            k: sum(int(s.get(k, "0")) for s in suites)
            for k in ("tests", "failures", "errors", "skipped")
        }
        result.update(
            counts,
            passed=counts["tests"] - counts["failures"] - counts["errors"] - counts["skipped"],
        )
        if proc.returncode == 0 and not any(counts[k] for k in ("failures", "errors", "skipped")):
            result["status"] = "passed"
        elif proc.returncode == 0:
            result["status"] = "incomplete_skipped"
    (workspace / "report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result), flush=True)
    return 0 if result["status"] == "passed" else 1


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("workstreams", nargs="*", choices=[*WORKSTREAMS, "all"])
    args = p.parse_args()
    names = (
        list(WORKSTREAMS) if not args.workstreams or "all" in args.workstreams else args.workstreams
    )
    return run(names)


if __name__ == "__main__":
    raise SystemExit(main())
