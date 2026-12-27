import contextlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from antigravity_conversation_migrator import cli
from antigravity_conversation_migrator.paths import AntigravityPaths


class TestCliExitCodes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.args = ["--ide-path", str(root / "ide"), "--ag2-path", str(root / "ag2"), "--gemini-dir", str(root / "gemini")]
        self.paths = AntigravityPaths(*self.args[1::2])

    def run_cli(self, *extra, running=()):
        out = io.StringIO()
        with mock.patch.object(cli, "check_active_processes", return_value=list(running)), \
                mock.patch("sys.argv", ["migrator", *self.args, *extra]), \
                mock.patch("sys.stdin", io.StringIO()), \
                contextlib.redirect_stdout(out), \
                self.assertRaises(SystemExit) as caught:
            cli.main()
        return caught.exception.code, out.getvalue()

    def make_databases(self):
        for db in (self.paths.ide_vscdb, self.paths.ag2_conv_db):
            db.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(self.paths.ide_vscdb)) as conn:
            conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        with contextlib.closing(sqlite3.connect(self.paths.ag2_conv_db)) as conn:
            conn.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, "
                "preview TEXT, workspace_uris TEXT, project_id TEXT, raw_summary BLOB)"
            )

    def test_missing_source_fails(self):
        code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertNotIn("COMPLETED SUCCESSFULLY", out)

    def test_running_process_fails(self):
        self.make_databases()
        self.assertEqual(self.run_cli(running=["Antigravity.exe"])[0], 1)

    def test_success_and_partial_failure(self):
        self.make_databases()
        self.assertEqual(self.run_cli()[0], 0)

        self.paths.ag2_app_storage.parent.mkdir(parents=True, exist_ok=True)
        self.paths.ag2_app_storage.write_text("not json", encoding="utf-8")
        code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("MIGRATION IS INCOMPLETE", out)

    def test_status_reports_unreadable_database(self):
        self.make_databases()
        self.paths.ag2_conv_db.write_bytes(b"not a database" * 100)
        code, out = self.run_cli("--status")
        self.assertEqual(code, 1)
        self.assertIn("Unreadable", out)


if __name__ == "__main__":
    unittest.main()
