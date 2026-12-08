"""One Windows startup owner for the existing HQ and preparation processes."""

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from .orchestration import runner_lock, safe_write

ROOT = Path(__file__).resolve().parents[3]
RUNNER = [
    "-m",
    "hiringcafe_autoapply.cli",
    "orchestration-run",
    "--watch",
    "--browser-budget",
    "2",
    "--bridge-worker",
    "hosted-chatgpt",
]
HQ = ["-m", "hiringcafe_autoapply.services.hq"]


def runtime_environment():
    env = os.environ.copy()
    env.update(
        HIRINGCAFE_DRY_RUN="true",
        HIRINGCAFE_PUBLIC_DETAIL_RECOVERY_ENABLED="true",
        HIRINGCAFE_EMPLOYER_FEED_RECOVERY_ENABLED="true",
        HIRINGCAFE_ORCHESTRATION_POLL_SECONDS="900",
    )
    return env


def restart_delay(failures):
    return min(60, 2 ** min(failures, 6))


def write_status(path, value):
    """A transient status receipt failure must not terminate productive children."""
    try:
        safe_write(path, value)
    except OSError as exc:
        logging.getLogger(__name__).warning("Runtime status unavailable: %s", type(exc).__name__)
        return False
    return True


def supervise(
    root=ROOT, *, popen=subprocess.Popen, clock=time.monotonic, wait=time.sleep, should_stop=None
):
    directory = root / "data" / "runtime"
    directory.mkdir(parents=True, exist_ok=True)
    children = {}
    retry_at = {}
    failures = {}
    started = {}
    logs = {}
    stop_file = directory / "stop.request"
    # Consumed stop files belong to the previous runtime, not the next boot.
    if stop_file.exists():
        stop_file.unlink()
    try:
        for name in ("hq", "runner"):
            logs[name] = (directory / (name + ".log")).open("ab")
        while not (should_stop and should_stop()) and not stop_file.exists():
            now = clock()
            for name, args in (("hq", HQ), ("runner", RUNNER)):
                process = children.get(name)
                if process is not None and process.poll() is not None:
                    # A Python virtual-environment redirector may have exited;
                    # child exit closes its own runner lock before relaunch.
                    failures[name] = 0 if now - started[name] >= 120 else failures.get(name, 0)
                    failures[name] += 1
                    retry_at[name] = now + restart_delay(failures[name])
                    del children[name]
                if name not in children and now >= retry_at.get(name, 0):
                    try:
                        children[name] = popen(
                            [sys.executable, *args],
                            cwd=root,
                            env=runtime_environment(),
                            stdout=logs[name],
                            stderr=subprocess.STDOUT,
                        )
                        started[name] = now
                    except OSError:
                        failures[name] = failures.get(name, 0) + 1
                        retry_at[name] = now + restart_delay(failures[name])
            write_status(
                directory / "status.json",
                {
                    "status": "running",
                    "updated_at": time.time(),
                    "processes": {
                        name: {"pid": p.pid, "running": p.poll() is None}
                        for name, p in children.items()
                    },
                    "restart_counts": failures,
                },
            )
            wait(2)
    finally:
        # Ask both existing services to checkpoint and release their locks.
        for target in ("data/hq-agent-lock/stop.request", "data/orchestration/stop.request"):
            safe_write(root / target, {"requested_at": time.time()})
        deadline = clock() + 30
        while any(p.poll() is None for p in children.values()) and clock() < deadline:
            wait(0.5)
        for process in children.values():
            if process.poll() is None:
                # Kill the managed process tree on Windows, not unrelated Python.
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True,
                        check=False,
                    )
                else:
                    process.terminate()
        for log in logs.values():
            log.close()
        for target in (
            stop_file,
            root / "data/hq-agent-lock/stop.request",
            root / "data/orchestration/stop.request",
        ):
            target.unlink(missing_ok=True)
        write_status(directory / "status.json", {"status": "stopped", "updated_at": time.time()})


def main():
    os.chdir(ROOT)
    with runner_lock(ROOT / "data" / "runtime"):
        supervise()


if __name__ == "__main__":
    main()
