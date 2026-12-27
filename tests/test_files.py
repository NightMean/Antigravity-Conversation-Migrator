import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from antigravity_conversation_migrator import files
from antigravity_conversation_migrator.migrator import copy_directory_files, count_differing_files


class TestCopy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "src"
        self.dst = Path(tmp.name) / "dst"
        self.src.mkdir()
        self.dst.mkdir()

    def open_wal(self, path, rows):
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE steps (data TEXT)")
        conn.executemany("INSERT INTO steps VALUES (?)", [("x" * 900,)] * rows)
        conn.commit()
        return conn

    def count(self, path):
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return conn.execute("SELECT count(*) FROM steps").fetchone()[0]

    def test_wal_changes_are_copied_with_a_new_database(self):
        self.open_wal(self.src / "c.db", 20)
        self.assertEqual(copy_directory_files(self.src, self.dst), 1)
        self.assertEqual([p.name for p in self.dst.iterdir()], ["c.db"])
        self.assertEqual(self.count(self.dst / "c.db"), 20)

    def test_wal_is_never_added_to_an_existing_database(self):
        conn = self.open_wal(self.src / "c.db", 50)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.open_wal(self.dst / "c.db", 400).close()
        self.assertEqual(count_differing_files(self.src, self.dst), 1)
        conn.execute("INSERT INTO steps VALUES ('new')")
        conn.commit()

        self.assertEqual(copy_directory_files(self.src, self.dst), 0)
        self.assertEqual(self.count(self.dst / "c.db"), 400)

    def test_orphaned_wal_is_not_applied_to_a_copied_database(self):
        self.open_wal(self.src / "c.db", 5)
        (self.dst / "c.db-wal").write_bytes(b"left over")
        copy_directory_files(self.src, self.dst)
        self.assertEqual(self.count(self.dst / "c.db"), 5)
        self.assertEqual((self.dst / "c.db-wal.orphaned").read_bytes(), b"left over")

    def test_interrupted_copy_is_repeated(self):
        (self.src / "chat").mkdir()
        (self.src / "chat" / "a.txt").write_text("a")
        (self.src / "file.pb").write_text("b")

        def fail_midway(src, dst, **kwargs):
            Path(dst).mkdir() if Path(src).is_dir() else Path(dst).write_text("")
            raise OSError("disk full")

        errors = []
        with mock.patch.object(files.shutil, "copytree", fail_midway), mock.patch.object(files.shutil, "copy2", fail_midway):
            self.assertEqual(copy_directory_files(self.src, self.dst, is_dir=True, errors=errors), 0)
        self.assertEqual(len(errors), 2)
        self.assertEqual(list(self.dst.iterdir()), [])

        self.assertEqual(copy_directory_files(self.src, self.dst, is_dir=True), 2)
        self.assertEqual((self.dst / "chat" / "a.txt").read_text(), "a")


if __name__ == "__main__":
    unittest.main()
