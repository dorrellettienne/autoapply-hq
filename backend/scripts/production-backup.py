"""Create a retained private backup and verify restores into a new empty directory."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

EXCLUDED = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "test-harness",
    "acceptance-tests",
    "hq-agent-lock",
    "node_modules",
}
VOLATILE = {"stop.request", "runner.lock"}
SQLITE = {".sqlite", ".sqlite3", ".db"}


def winlong(path):
    absolute = os.path.abspath(str(path))
    if os.name == "nt" and not absolute.startswith("\\\\?\\"):
        return "\\\\?\\" + absolute
    return absolute


def sqlite_readonly(path):
    absolute = os.path.abspath(str(path)).replace("\\\\?\\", "")
    if os.name == "nt":
        absolute = "/" + absolute.replace("\\\\", "/").replace("\\", "/")
    return sqlite3.connect("file:" + quote(absolute, safe="/:") + "?mode=ro", uri=True)


def digest(path):
    with open(winlong(path), "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_file(source, target):
    source, target = winlong(source), winlong(target)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(source, "rb") as incoming, open(target, "wb") as outgoing:
        shutil.copyfileobj(incoming, outgoing)


def integrity(path):
    with closing(sqlite_readonly(path)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Database integrity failed: " + os.path.basename(path))
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Database foreign key check failed: " + os.path.basename(path))


def verify(folder):
    folder = winlong(folder)
    with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as stream:
        manifest = json.load(stream)
    for item in manifest["files"]:
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Invalid manifest path")
        path = os.path.join(folder, "payload", *relative.parts)
        if digest(path) != item["sha256"]:
            raise ValueError("Backup hash mismatch: " + relative.as_posix())
        if item["sqlite"]:
            integrity(path)
    bundle = os.path.join(folder, "history.bundle")
    if digest(bundle) != manifest["history_sha256"]:
        raise ValueError("Git bundle hash mismatch")
    return manifest


def backup(root, destination):
    root, destination = os.path.abspath(root), os.path.abspath(destination)
    if destination == root or destination.startswith(root + os.sep):
        raise ValueError("Backup destination must be outside the working repository")
    os.makedirs(winlong(destination), exist_ok=False)
    payload, files = os.path.join(destination, "payload"), []
    for current, dirs, names in os.walk(winlong(root)):
        current_plain = current.replace("\\\\?\\", "")
        relative_dir = os.path.relpath(current_plain, root)
        dirs[:] = [
            name
            for name in dirs
            if name not in EXCLUDED and not os.path.islink(os.path.join(current, name))
        ]
        for name in names:
            source = os.path.join(current, name)
            relative = name if relative_dir == "." else os.path.join(relative_dir, name)
            if os.path.islink(source) or name in VOLATILE or name.endswith(".lock"):
                continue
            if name.endswith(("-wal", "-shm", "-journal", ".pyc")):
                continue
            target = os.path.join(payload, relative)
            database = os.path.splitext(name)[1].lower() in SQLITE
            if database:
                os.makedirs(os.path.dirname(winlong(target)), exist_ok=True)
                with closing(sqlite_readonly(source)) as src:
                    with closing(sqlite3.connect(winlong(target))) as dst:
                        src.backup(dst)
                integrity(target)
            else:
                for _attempt in range(3):
                    before = digest(source)
                    copy_file(source, target)
                    if before == digest(target) == digest(source):
                        break
                else:
                    raise ValueError("Source changed during backup: " + relative)
            files.append(
                {
                    "path": relative.replace("\\\\", "/"),
                    "sha256": digest(target),
                    "sqlite": database,
                }
            )
    bundle = os.path.join(destination, "history.bundle")
    subprocess.run(
        ["git", "-C", root, "bundle", "create", bundle, "--all"], check=True, capture_output=True
    )
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "git_head": subprocess.check_output(
            ["git", "-C", root, "rev-parse", "HEAD"], text=True
        ).strip(),
        "consistency": "per-database SQLite online snapshots; stable individual file copies",
        "cross_database_atomic": False,
        "machine_credentials": "External Windows credential stores must be rebound separately",
        "history_sha256": digest(bundle),
        "files": files,
    }
    with open(winlong(os.path.join(destination, "manifest.json")), "w", encoding="utf-8") as stream:
        json.dump(manifest, stream, indent=2)
    verify(destination)
    return {
        "status": "verified",
        "files": len(files),
        "databases": sum(item["sqlite"] for item in files),
    }


def restore(folder, destination):
    folder, destination = os.path.abspath(folder), os.path.abspath(destination)
    manifest = verify(folder)
    os.makedirs(winlong(destination), exist_ok=False)
    for item in manifest["files"]:
        source = os.path.join(folder, "payload", *item["path"].split("/"))
        target = os.path.join(destination, *item["path"].split("/"))
        copy_file(source, target)
        if digest(target) != item["sha256"]:
            raise ValueError("Restored file hash mismatch")
        if item["sqlite"]:
            integrity(target)
    return {"status": "restore_verified", "files": len(manifest["files"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["backup", "verify", "restore"])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    if args.operation == "backup":
        result = backup(args.root, args.folder)
    elif args.operation == "restore":
        if args.destination is None:
            parser.error("restore requires --destination")
        result = restore(args.folder, args.destination)
    else:
        manifest = verify(args.folder)
        result = {"status": "verified", "files": len(manifest["files"])}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
