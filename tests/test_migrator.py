import functools
import os
import unittest
from unittest import mock
import tempfile
import sqlite3
import json
import base64
from contextlib import closing
from pathlib import Path
from antigravity_conversation_migrator.paths import AntigravityPaths, canonicalize_workspace_uri
from antigravity_conversation_migrator.migrator import Migrator, default_project_id
from antigravity_conversation_migrator.proto import encode_field, get_cascade_metadata_project_id

INDEX_KEY = "antigravityUnifiedStateSync.trajectorySummaries"
RECENT_KEY = "history.recentlyOpenedPathsList"

real_is_dir = Path.is_dir

def absent_drive_is_dir(path):
    """Simulates a machine without drive B:."""
    return path.drive.lower() != "b:" and real_is_dir(path)

class TestMigrator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)

        # Mock directory structure
        self.paths = AntigravityPaths()
        self.paths.appdata = self.tmp_path / "AppData"
        self.paths.gemini = self.tmp_path / ".gemini"

        self.paths.ide_appdata = self.paths.appdata / "Antigravity IDE"
        self.paths.ide_vscdb = self.paths.ide_appdata / "User" / "globalStorage" / "state.vscdb"
        self.paths.ide_workspace_storage = self.paths.ide_appdata / "User" / "workspaceStorage"
        self.paths.ide_gemini = self.paths.gemini / "antigravity-ide"
        self.paths.ide_conversations = self.paths.ide_gemini / "conversations"
        self.paths.ide_brain = self.paths.ide_gemini / "brain"

        self.paths.ag2_appdata = self.paths.appdata / "Antigravity"
        self.paths.ag2_vscdb = self.paths.ag2_appdata / "User" / "globalStorage" / "state.vscdb"
        self.paths.ag2_workspace_storage = self.paths.ag2_appdata / "User" / "workspaceStorage"
        self.paths.ag2_app_storage = self.paths.ag2_appdata / "app_storage.json"
        self.paths.ag2_gemini = self.paths.gemini / "antigravity"
        self.paths.ag2_conversations = self.paths.ag2_gemini / "conversations"
        self.paths.ag2_brain = self.paths.ag2_gemini / "brain"
        self.paths.ag2_conv_db = self.paths.ag2_gemini / "conversation_summaries.db"
        self.paths.ag2_agyhub_pb = self.paths.ag2_gemini / "agyhub_summaries_proto.pb"

        # Create directories
        for d in [
            self.paths.ide_vscdb.parent, self.paths.ide_workspace_storage, self.paths.ide_conversations, self.paths.ide_brain,
            self.paths.ag2_vscdb.parent, self.paths.ag2_workspace_storage, self.paths.ag2_conversations, self.paths.ag2_brain,
        ]:
            d.mkdir(parents=True, exist_ok=True)

        # Init mock 2.0 conversation_summaries.db
        conn = sqlite3.connect(self.paths.ag2_conv_db)
        conn.execute("""
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT,
            preview TEXT,
            step_count INTEGER,
            last_modified_time TEXT,
            workspace_uris TEXT,
            status TEXT,
            source TEXT,
            project_id TEXT,
            agent_name TEXT,
            parent_conversation_id TEXT,
            nesting_depth INTEGER,
            battle_id TEXT,
            winning_conversation_id TEXT,
            not_fully_idle INTEGER,
            killed INTEGER,
            last_user_input_time TEXT,
            last_user_input_step_index INTEGER,
            app_data_dir TEXT,
            raw_summary BLOB,
            group_id TEXT
        )
        """)
        # Insert one conversation with empty project_id
        dummy_raw = encode_field(1, 2, "Test Chat Title")
        conn.execute(
            "INSERT INTO conversation_summaries (conversation_id, title, preview, workspace_uris, project_id, raw_summary) VALUES (?, ?, ?, ?, ?, ?)",
            ("conv-1234", "", "Test Preview", json.dumps(["file:///q:/Work/Test-Project"]), "", dummy_raw)
        )
        conn.commit()
        conn.close()

        # Init mock app_storage.json
        with open(self.paths.ag2_app_storage, "w", encoding="utf-8") as f:
            json.dump({"projectsOrder": json.dumps(["default-cli-project"])}, f)

        # Init mock state.vscdb
        conn2 = sqlite3.connect(self.paths.ag2_vscdb)
        conn2.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        conn2.commit()
        conn2.close()

        conn3 = sqlite3.connect(self.paths.ide_vscdb)
        conn3.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        conn3.commit()
        conn3.close()

    def test_migrate_ide_to_2_promotion(self):
        migrator = Migrator(paths=self.paths)
        res = migrator.migrate_ide_to_2(dry_run=False)
        self.assertEqual(res["new_projects_promoted"], 1)
        self.assertEqual(res["conversations_assigned"], 1)

        # Check DB was updated
        conn = sqlite3.connect(self.paths.ag2_conv_db)
        cur = conn.cursor()
        cur.execute("SELECT project_id, title, raw_summary FROM conversation_summaries WHERE conversation_id = 'conv-1234'")
        pid, title, raw_sum = cur.fetchone()
        conn.close()

        self.assertTrue(len(pid) > 0)
        self.assertNotEqual(pid, "outside-of-project")
        self.assertEqual(title, "Test Preview")
        self.assertEqual(get_cascade_metadata_project_id(raw_sum), pid)

        # Check app_storage projectsOrder
        with open(self.paths.ag2_app_storage, "r", encoding="utf-8") as f:
            d = json.load(f)
            order = json.loads(d["projectsOrder"])
            self.assertIn(pid, order)

    def test_migrate_ide_to_2_chats_only(self):
        migrator = Migrator(paths=self.paths)
        res = migrator.migrate_ide_to_2(dry_run=False, chats_only=True)
        self.assertEqual(res["new_projects_promoted"], 0)
        self.assertEqual(res["conversations_assigned"], 0)

        # Check DB was NOT updated with new project_id
        conn = sqlite3.connect(self.paths.ag2_conv_db)
        cur = conn.cursor()
        cur.execute("SELECT project_id FROM conversation_summaries WHERE conversation_id = 'conv-1234'")
        pid = cur.fetchone()[0]
        conn.close()

        self.assertEqual(pid, "")

        # Check app_storage projectsOrder was NOT modified
        with open(self.paths.ag2_app_storage, "r", encoding="utf-8") as f:
            d = json.load(f)
            order = json.loads(d["projectsOrder"])
            self.assertEqual(order, ["default-cli-project"])

    def read_item(self, db, key):
        with closing(sqlite3.connect(db)) as conn:
            row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def write_item(self, db, key, value):
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("INSERT OR REPLACE INTO ItemTable VALUES (?, ?)", (key, value))
            conn.commit()

    def test_ide_index_gets_wrapped_entries_and_keeps_existing_ones(self):
        existing = encode_field(1, 2, encode_field(1, 2, "ide-only") + encode_field(2, 2, encode_field(1, 2, "QUJD"))) + encode_field(9, 5, b"abcd")
        self.write_item(self.paths.ide_vscdb, INDEX_KEY, base64.b64encode(existing).decode())

        self.assertEqual(Migrator(paths=self.paths).migrate_2_to_ide()["indexed_in_ide"], 1)

        merged = base64.b64decode(self.read_item(self.paths.ide_vscdb, INDEX_KEY))
        summary = base64.b64encode(encode_field(1, 2, "Test Chat Title"))
        added = encode_field(1, 2, encode_field(1, 2, "conv-1234") + encode_field(2, 2, encode_field(1, 2, summary)))
        self.assertEqual(merged, existing + added)

    def test_unreadable_ide_entry_is_repaired(self):
        def entry(cid, payload):
            return encode_field(1, 2, encode_field(1, 2, cid) + encode_field(2, 2, payload))

        raw = encode_field(1, 2, "Test Chat Title")
        readable = entry("readable", encode_field(1, 2, base64.b64encode(encode_field(1, 2, "IDE title"))))
        # A field length in a longer form than needed shows whether other entries are re-encoded.
        tail = entry("no-row", raw) + b"\x4a\x81\x00z"
        self.write_item(self.paths.ide_vscdb, INDEX_KEY, base64.b64encode(readable + entry("conv-1234", raw) + tail).decode())
        with closing(sqlite3.connect(self.paths.ag2_conv_db)) as conn:
            conn.execute("INSERT INTO conversation_summaries (conversation_id, raw_summary) VALUES ('readable', ?)", (raw,))
            conn.commit()

        results = [Migrator(paths=self.paths).migrate_2_to_ide() for _ in range(2)]

        self.assertEqual([(r["indexed_in_ide"], r["repaired_in_ide"]) for r in results], [(0, 1), (0, 0)])
        repaired = entry("conv-1234", encode_field(1, 2, base64.b64encode(raw)))
        self.assertEqual(base64.b64decode(self.read_item(self.paths.ide_vscdb, INDEX_KEY)), readable + repaired + tail)

    def test_damaged_target_data_is_not_overwritten(self):
        damaged = base64.b64encode(encode_field(1, 2, "entry")[:-1]).decode()
        self.write_item(self.paths.ide_vscdb, INDEX_KEY, damaged)
        self.write_item(self.paths.ag2_vscdb, RECENT_KEY, "{broken")
        self.paths.ag2_agyhub_pb.write_bytes(b"\x0a\x7f")

        migrator = Migrator(paths=self.paths)
        migrator.migrate_ide_to_2()
        migrator.migrate_2_to_ide()

        self.assertEqual(self.read_item(self.paths.ide_vscdb, INDEX_KEY), damaged)
        self.assertEqual(self.read_item(self.paths.ag2_vscdb, RECENT_KEY), "{broken")
        self.assertEqual(self.paths.ag2_agyhub_pb.read_bytes(), b"\x0a\x7f")
        self.assertEqual(len(migrator.errors), 3)

    def test_recent_paths_merge_keeps_workspace_files(self):
        ag2 = [{"folderUri": "a"}, {"workspace": {"id": "1", "configPath": "x"}}, {"fileUri": "b"}]
        ide = [{"workspace": {"id": "2", "configPath": "x"}}, {"folderUri": "c"}]
        self.write_item(self.paths.ag2_vscdb, RECENT_KEY, json.dumps({"entries": ag2, "other": 1}))
        self.write_item(self.paths.ide_vscdb, RECENT_KEY, json.dumps({"entries": ide}))

        Migrator(paths=self.paths).migrate_ide_to_2()

        merged = json.loads(self.read_item(self.paths.ag2_vscdb, RECENT_KEY))
        self.assertEqual(merged, {"entries": ag2 + [{"folderUri": "c"}], "other": 1})

    def test_old_ag2_index_is_deleted_only_when_fully_indexed(self):
        def index(*ids):
            return base64.b64encode(b"".join(encode_field(1, 2, encode_field(1, 2, cid)) for cid in ids)).decode()

        for ids, chats_only, deleted in ((("conv-1234", "unknown"), False, False), (("conv-1234",), True, False), (("conv-1234",), False, True)):
            with self.subTest(ids=ids, chats_only=chats_only):
                self.write_item(self.paths.ag2_vscdb, INDEX_KEY, index(*ids))
                Migrator(paths=self.paths).migrate_ide_to_2(chats_only=chats_only)
                self.assertEqual(self.read_item(self.paths.ag2_vscdb, INDEX_KEY) is None, deleted)

    def test_agyhub_entries_without_row_are_kept(self):
        orphan = encode_field(1, 2, encode_field(1, 2, "pb-only") + encode_field(2, 2, encode_field(1, 2, "x"))) + encode_field(7, 2, "extra")
        self.paths.ag2_agyhub_pb.write_bytes(orphan)
        Migrator(paths=self.paths).migrate_ide_to_2()
        data = self.paths.ag2_agyhub_pb.read_bytes()
        self.assertTrue(data.startswith(orphan))
        self.assertIn(b"conv-1234", data[len(orphan):])

    def test_backups_include_pending_wal_changes(self):
        with closing(sqlite3.connect(self.paths.ide_vscdb)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("INSERT INTO ItemTable VALUES ('k', 'v')")
            conn.commit()
            backup = next(b for b in self.paths.create_backups() if b.parent == self.paths.ide_vscdb.parent)
        self.assertEqual(self.read_item(backup, "k"), "v")

    def test_locked_chat_file_is_updated_by_the_next_run(self):
        original = encode_field(6, 2, "conv-1234") + encode_field(18, 2, "outside-of-project")
        chat = self.paths.ag2_conversations / "conv-1234.db"
        lock = sqlite3.connect(chat, isolation_level=None)
        self.addCleanup(lock.close)
        lock.execute("CREATE TABLE trajectory_metadata_blob (id TEXT, data BLOB)")
        lock.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (original,))

        lock.execute("BEGIN EXCLUSIVE")
        migrator = Migrator(paths=self.paths)
        with mock.patch.object(sqlite3, "connect", functools.partial(sqlite3.connect, timeout=0)):
            migrator.migrate_ide_to_2()
        lock.execute("ROLLBACK")
        self.assertEqual(len(migrator.errors), 1)

        migrator = Migrator(paths=self.paths)
        migrator.migrate_ide_to_2()
        self.assertEqual(migrator.errors, [])
        blob = lock.execute("SELECT data FROM trajectory_metadata_blob").fetchone()[0]
        project_id = next(self.paths.config_projects_dir.glob("*.json")).stem
        self.assertEqual(blob, encode_field(6, 2, "conv-1234") + encode_field(18, 2, project_id))
        saved = json.loads(migrator.backup_files[0].read_text(encoding="utf-8"))
        self.assertEqual((saved["conversation_id"], base64.b64decode(saved["data"])), ("conv-1234", original))

        # A chat that has a project keeps it.
        migrator = Migrator(paths=self.paths)
        migrator.migrate_ide_to_2()
        self.assertEqual(migrator.backup_files, [])

    def test_detect_workspace_multi_uri(self):
        migrator = Migrator(paths=self.paths)
        uris = [
            "file:///q:/Work/iOS_Photo_Tools",
            "file:///q:/Work/Ollite-LiteRT-LLM-Server",
            "file:///q:/Downloads/ghidra_12.1.2_PUBLIC"
        ]
        # Matching title should select the corresponding URI
        res_ollite = migrator._detect_conversation_workspace("c1", "Fixing GPU Sampling In OlliteRT", "", uris)
        self.assertIn("Ollite-LiteRT-LLM-Server", res_ollite)

        res_ghidra = migrator._detect_conversation_workspace("c2", "Fixing Ghidra Setup Script", "", uris)
        self.assertIn("ghidra_12.1.2_PUBLIC", res_ghidra)

    def test_detect_workspace_on_disk(self):
        root = (self.tmp_path / "My-Projects").resolve()
        for name in ("Photo-Viewer", "Web-Scraper"):
            (root / name).mkdir(parents=True)
        other = (self.tmp_path / "Other-App").resolve()
        other.mkdir()
        transcript = self.paths.ag2_brain / "by-transcript" / ".system_generated" / "logs" / "transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        step = {"content": None, "tool_calls": [{"args": {"Cwd": str(root / "Web-Scraper" / "src")}}]}
        transcript.write_text(json.dumps(step) + "\n", encoding="utf-8")

        def link(path):
            return f"I will list the contents of [folder]({path.as_uri()})"

        for cid, title, uris, expected in (
            ("link", link(root / "Photo-Viewer"), [], root / "Photo-Viewer"),
            ("missing-link", link(root / "Deleted-App"), [], None),
            ("no-hint", "Fixing extensions in the user configuration", [], None),
            ("by-title", "Improve the photo viewer", [root.as_uri()], root / "Photo-Viewer"),
            ("by-transcript", "Fix a bug", [root.as_uri()], root / "Web-Scraper"),
            ("generic", "Fix a bug", [root.as_uri()], root),
            ("truncated", "Improve the photo viewer", [(root / "P").as_uri()], root / "Photo-Viewer"),
            ("existing", "Improve the photo viewer", [other.as_uri()], other),
            ("missing", "Improve the photo viewer", [(root / "Deleted-App").as_uri()], root / "Deleted-App"),
        ):
            with self.subTest(cid=cid):
                found = Migrator(paths=self.paths)._detect_conversation_workspace(cid, title, "", uris)
                self.assertEqual(found, canonicalize_workspace_uri(expected.as_uri()) if expected else "")

    def test_existing_assignments_and_folders_are_kept(self):
        apps = [(self.tmp_path / name).resolve() for name in ("App-One", "App-Two")]
        for app in apps:
            app.mkdir()
        one, two = (app.as_uri() for app in apps)
        raw_two = encode_field(17, 2, encode_field(18, 2, "native-2"))
        rows = [
            ("no-folder", "", "native-1", encode_field(1, 2, "t")),
            ("two-folders", json.dumps([one, two]), "native-1", encode_field(1, 2, "t")),
            ("only-in-summary", json.dumps([two]), "", raw_two),
            ("unassigned", json.dumps([one, two]), "outside-of-project", encode_field(1, 2, "t")),
            ("null-folders", "null", None, None),
        ]
        with closing(sqlite3.connect(self.paths.ag2_conv_db)) as conn:
            conn.execute("DELETE FROM conversation_summaries")
            conn.executemany(
                "INSERT INTO conversation_summaries (conversation_id, workspace_uris, project_id, raw_summary) VALUES (?, ?, ?, ?)", rows
            )
            conn.commit()

        results = [Migrator(paths=self.paths).migrate_ide_to_2() for _ in range(2)]

        with closing(sqlite3.connect(self.paths.ag2_conv_db)) as conn:
            stored = {cid: (uris, pid) for cid, uris, pid in conn.execute(
                "SELECT conversation_id, workspace_uris, project_id FROM conversation_summaries")}
        for cid, uris, _, _ in rows:
            self.assertEqual(stored[cid][0], uris)
        self.assertEqual(stored["no-folder"][1], "native-1")
        self.assertEqual(stored["two-folders"][1], "native-1")
        self.assertEqual(stored["only-in-summary"][1], "native-2")
        self.assertEqual(stored["null-folders"][1], "outside-of-project")
        self.assertNotIn(stored["unassigned"][1], ("", "outside-of-project", "native-1", "native-2"))
        self.assertEqual([r["conversations_assigned"] for r in results], [2, 0])

    def test_only_ghost_project_configs_are_set_aside(self):
        root = self.tmp_path.resolve()
        (root / "Moved-App").mkdir()
        absent_drive = "file:///b%3A/Work/r" if os.name == "nt" else "file:///q%3A/Work/r"
        configs = {
            "ghost": ("r", (root / "r").as_uri()),
            "ghost-with-chat": ("n", (root / "n").as_uri()),
            "missing-folder": ("Deleted App", (root / "Deleted-App").as_uri()),
            "absent-drive": ("r", absent_drive),
            "renamed": ("Moved App", (root / "Moved_App").as_uri()),
            "no-folder": ("CLI", None),
        }
        self.paths.config_projects_dir.mkdir(parents=True)
        for pid, (name, uri) in configs.items():
            data = {"id": pid, "name": name, "projectResources": {"resources": [{"folderUri": uri}]} if uri else {}}
            (self.paths.config_projects_dir / f"{pid}.json").write_text(json.dumps(data), encoding="utf-8")
        (self.paths.config_projects_dir / "unreadable.json").write_text("{", encoding="utf-8")
        odd = {"id": "odd-shape", "name": "Odd", "projectResources": {"resources": ["text"]}}
        (self.paths.config_projects_dir / "odd-shape.json").write_text(json.dumps(odd), encoding="utf-8")
        order = ["no-folder", "ghost", "unknown", "missing-folder", "unreadable"]
        self.paths.ag2_app_storage.write_text(json.dumps({"projectsOrder": json.dumps(order)}), encoding="utf-8")
        with closing(sqlite3.connect(self.paths.ag2_conv_db)) as conn:
            conn.execute("UPDATE conversation_summaries SET workspace_uris = ?", (json.dumps([(root / "Moved-App").as_uri()]),))
            conn.execute("INSERT INTO conversation_summaries (conversation_id, project_id) VALUES ('assigned', 'ghost-with-chat')")
            conn.commit()

        migrator = Migrator(paths=self.paths)
        with mock.patch.object(Path, "is_dir", absent_drive_is_dir):
            result = migrator.migrate_ide_to_2()

        kept = {p.stem for p in self.paths.config_projects_dir.iterdir()}
        self.assertEqual(kept, {*configs, "unreadable", "odd-shape"} - {"ghost"})
        self.assertEqual([w.split(":")[0] for w in migrator.warnings], [f"Ignored project config {n}.json" for n in ("odd-shape", "unreadable")])
        self.assertEqual([p.name for p in migrator.backup_files[0].iterdir()], ["ghost.json"])
        self.assertEqual(result["new_projects_promoted"], 0)
        stored = json.loads(json.loads(self.paths.ag2_app_storage.read_text(encoding="utf-8"))["projectsOrder"])
        self.assertEqual(stored, ["no-folder", "missing-folder", "unreadable", "ghost-with-chat", "renamed"])

    def test_project_config_json_generation(self):
        with closing(sqlite3.connect(self.paths.ag2_conv_db)) as conn:
            conn.execute(
                "INSERT INTO conversation_summaries (conversation_id, workspace_uris) VALUES ('space', ?)",
                (json.dumps(["file:///q%3A/Work/My%20App"]),)
            )
            # Early 0.7.0 builds assigned this project but wrote no config for it.
            root = (self.tmp_path / "My-Projects").resolve()
            root.mkdir()
            root_id = default_project_id(canonicalize_workspace_uri(root.as_uri()))
            conn.execute(
                "INSERT INTO conversation_summaries (conversation_id, workspace_uris, project_id) VALUES ('root', ?, ?)",
                (json.dumps([root.as_uri()]), root_id)
            )
            conn.commit()
        migrator = Migrator(paths=self.paths)
        res = migrator.migrate_ide_to_2(dry_run=False)
        self.assertEqual(res["new_projects_promoted"], 2)

        # Version 0.7.0 created this ID. A different one would duplicate the project after an upgrade.
        with_space = self.paths.config_projects_dir / "796a7359-df66-5549-8a7c-b4c9b182091c.json"
        self.assertEqual(json.loads(with_space.read_text(encoding="utf-8"))["name"], "My App")
        with_space.unlink()
        (self.paths.config_projects_dir / f"{root_id}.json").unlink()

        # Check config JSON was generated
        json_files = list(self.paths.config_projects_dir.glob("*.json"))
        self.assertEqual(len(json_files), 1)

        with open(json_files[0], "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["name"], "Test-Project")
        self.assertIn("Test-Project", json.dumps(data["projectResources"]))

if __name__ == "__main__":
    unittest.main()
