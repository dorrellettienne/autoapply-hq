"""Disposable Phase 3A fixture process; never launch from the production runner."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src"
MARKER = "autoapply-phase3a-fixture-"


def validate(settings, root):
    root = root.resolve(strict=True)
    if not root.name.startswith(MARKER) or (root / ".env").exists():
        raise RuntimeError("Fixture root is not isolated")
    for field in ("database_path", "candidate_database_path", "application_database_path"):
        target = getattr(settings, field)
        if not target.is_absolute() or target.is_symlink():
            raise RuntimeError("Database path must be explicit and non-symlink")
        if target.resolve().parent != root:
            raise RuntimeError("Database path escaped disposable fixture")
    return True


def main():
    with tempfile.TemporaryDirectory(prefix=MARKER) as directory:
        root = Path(directory).resolve()
        # Start a new interpreter with no inherited application settings or credentials.
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("HIRINGCAFE_", "GOOGLE_", "OPENAI_", "HQ_"))}
        env["PYTHONPATH"] = str(SOURCE)
        for field, filename in (
            ("DATABASE_PATH", "vacancies.sqlite3"),
            ("CANDIDATE_DATABASE_PATH", "candidate.sqlite3"),
            ("APPLICATION_DATABASE_PATH", "applications.sqlite3"),
        ):
            env["HIRINGCAFE_" + field] = str(root / filename)
        env["HIRINGCAFE_ORCHESTRATION_DIRECTORY"] = str(root / "orchestration")
        env["HIRINGCAFE_DRY_RUN"] = "true"
        env["HIRINGCAFE_ENVIRONMENT"] = "development"
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--child", str(root)],
            cwd=root, env=env, capture_output=True, text=True, timeout=120,
        )
        # Only return controlled fixture evidence, never raw child errors or environment.
        if result.returncode:
            print(json.dumps({"isolated": False, "child_exit": result.returncode}))
            raise SystemExit(1)
        print(result.stdout.strip())


def child(root):
    from hiringcafe_autoapply.config import Settings
    from hiringcafe_autoapply.services import hq
    settings = Settings()
    validate(settings, root)
    hq.ROOT = root
    # Guard every actual CLI call, including nested calls made by V2 handlers.
    original_cli = hq.run_cli
    def guarded_cli(*args):
        validate(Settings(), root)
        if Path.cwd().resolve() != root or hq.ROOT != root:
            raise RuntimeError("Fixture working directory changed")
        for field in ("database_path", "candidate_database_path", "application_database_path"):
            key = "HIRINGCAFE_" + field.upper()
            if os.environ.get(key) != str(getattr(settings, field)):
                raise RuntimeError("Fixture subprocess environment changed")
        return original_cli(*args)
    hq.run_cli = guarded_cli
    from hiringcafe_autoapply.services import hq_v2_commands
    hq_v2_commands.run_cli = guarded_cli
    # Exercise the exact subprocess configuration used by the actual HQ CLI helper.
    probe = subprocess.run(
        [sys.executable, "-c",
         "import json; from hiringcafe_autoapply.config import Settings; "
         "s=Settings(); print(json.dumps({k:str(getattr(s,k)) for k in "
         "('database_path','candidate_database_path','application_database_path')}))"],
        cwd=hq.ROOT, capture_output=True, text=True, check=True, timeout=30,
    )
    resolved = json.loads(probe.stdout)
    for field, value in resolved.items():
        if Path(value) != getattr(settings, field) or Path(value).resolve().parent != root:
            raise RuntimeError("CLI subprocess escaped fixture")
    # Prove the guard rejects every missing/default and escaped database path.
    rejected = 0
    for field in resolved:
        for target in (Path("data/default.sqlite3"), root.parent / "escape.sqlite3"):
            bad = settings.model_copy(update={field: target})
            try:
                validate(bad, root)
            except RuntimeError:
                rejected += 1
            else:
                raise RuntimeError("Invalid database path accepted")
    from hiringcafe_autoapply.storage.application_repository import APPLICATION_SCHEMA
    with sqlite3.connect(settings.application_database_path) as db:
        db.executescript(APPLICATION_SCHEMA)
    from hiringcafe_autoapply.storage.candidate_repository import open_candidate_database
    from hiringcafe_autoapply.storage.database import open_database
    open_database(settings.database_path).close()
    open_candidate_database(settings.candidate_database_path).close()
    # The handler is unchanged. This is a real CLI operation on fixture SQLite.
    debug = subprocess.run(
        [sys.executable, "-m", "hiringcafe_autoapply.cli", "application-queue"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if not debug.stdout.strip():
        raise RuntimeError(debug.stderr[-1200:])
    result = hq.run_cli("application-queue")
    print(json.dumps({"isolated": True, "subprocess_paths": 3,
                      "invalid_paths_rejected": rejected,
                      "actual_cli_queue_empty": result == []}))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        child(Path(sys.argv[2]))
    else:
        main()
