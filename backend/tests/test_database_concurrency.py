import sqlite3
from contextlib import closing

import pytest

from hiringcafe_autoapply.services.application_cli import read_only
from hiringcafe_autoapply.storage.database import open_database


def test_snapshot_does_not_block_writer_and_writers_remain_serial(tmp_path):
    path = tmp_path / "applications.sqlite3"
    with closing(
        open_database(path, schema="CREATE TABLE items(value INTEGER);", concurrent_readers=True)
    ) as writer:
        writer.execute("INSERT INTO items VALUES (1)")
        writer.commit()
        with (
            closing(read_only(path)) as snapshot,
            closing(sqlite3.connect(path, timeout=0)) as other,
        ):
            assert snapshot.execute("SELECT value FROM items").fetchone()[0] == 1
            writer.execute("UPDATE items SET value=2")
            writer.commit()
            assert snapshot.execute("SELECT value FROM items").fetchone()[0] == 1
            assert other.execute("SELECT value FROM items").fetchone()[0] == 2
            writer.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
            writer.rollback()
        # Existing backup uses SQLite's backup API, which includes WAL contents.
        with sqlite3.connect(tmp_path / "backup.sqlite3") as backup:
            writer.backup(backup)
            assert backup.execute("SELECT value FROM items").fetchone()[0] == 2
