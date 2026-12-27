"""
Core Migration Logic: Antigravity IDE <-> Antigravity 2.0
=========================================================
Performs bidirectional conversation and project synchronization:
- File-level session migration (conversations/*.db, brain transcripts/artifacts)
- WorkspaceStorage cache migration
- Database indexing: state.vscdb (Protobuf map & recentlyOpenedPathsList)
- Antigravity 2.0 Project Entity promotion (conversation_summaries.db, Field 18,
  agyhub_summaries_proto.pb, and app_storage.json projectsOrder)
"""

import os
import sys
import re
import json
import sqlite3
import time
import base64
import uuid
import urllib.parse
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Tuple, Any, Optional

from .proto import (
    decode_proto_fields,
    encode_field,
    encode_varint,
    add_or_replace_field,
    set_cascade_metadata_project_id,
    get_cascade_metadata_project_id,
    get_cascade_metadata_conversation_id,
)
from .paths import AntigravityPaths, canonicalize_workspace_uri
from .files import PARTIAL_SUFFIX, SQLITE_SIDECARS, content_signature, copy_file, copy_folder, open_snapshot, sqlite_readonly_uri, write_atomic

def copy_directory_files(
    src_dir: Path, dst_dir: Path, is_dir: bool = False, dry_run: bool = False, errors: Optional[List[str]] = None
) -> int:
    """
    Copies missing files (and subdirectories when is_dir is True) from src_dir to dst_dir.
    A failed item is added to errors and does not stop the others.
    """
    if not src_dir.exists():
        return 0
    if not dry_run:
        dst_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    for item in src_dir.iterdir():
        target = dst_dir / item.name
        # Changes in SQLite sidecar files are copied together with their database.
        if target.exists() or item.name.endswith((*SQLITE_SIDECARS, PARTIAL_SUFFIX, ".orphaned")):
            continue
        if item.is_dir() and not is_dir:
            continue
        if not dry_run:
            try:
                copy_folder(item, target) if item.is_dir() else copy_file(item, target)
            except (OSError, sqlite3.Error) as e:
                if errors is None:
                    raise
                errors.append(f"Could not copy {item}: {e}")
                continue
        copied += 1
    return copied

def count_differing_files(dir_a: Path, dir_b: Path) -> int:
    """Counts conversation files that exist in both folders but do not have the same content size."""
    if not dir_a.exists() or not dir_b.exists():
        return 0
    differing = 0
    for item in dir_a.iterdir():
        other = dir_b / item.name
        if item.suffix in (".db", ".pb") and other.is_file():
            pair = content_signature(item), content_signature(other)
            differing += None not in pair and pair[0] != pair[1]
    return differing

def parse_uris(ws_json: Optional[str]) -> List[str]:
    """Parses a workspace_uris column. It can hold NULL, "" or JSON null besides a list."""
    try:
        uris = json.loads(ws_json) if ws_json else []
    except ValueError:
        return []
    return [u for u in uris if isinstance(u, str) and u] if isinstance(uris, list) else []

def decode_base64_proto(value: Any) -> List[Tuple[int, int, Any]]:
    """Decodes a Base64 protobuf value of state.vscdb. Raises ValueError when it is damaged."""
    if isinstance(value, str):
        value = value.encode("ascii")
    return decode_proto_fields(base64.b64decode(value.strip(), validate=True))

def entry_key(entry: Any) -> Optional[str]:
    """Returns the key (field 1) of a serialized map entry, or None when it has none."""
    try:
        for fn, wire, val in decode_proto_fields(entry):
            if fn == 1 and wire == 2:
                return val.decode("utf-8")
    except (ValueError, TypeError):
        pass
    return None

def recent_entry_key(entry: Any) -> str:
    """Identifies an item of recentlyOpenedPathsList. A multi-root workspace item is an object."""
    if isinstance(entry, dict):
        target = entry.get("folderUri") or entry.get("workspace") or entry.get("fileUri")
        if isinstance(target, dict):
            target = target.get("configPath") or target
        if isinstance(target, str):
            return target
        entry = target or entry
    return json.dumps(entry, sort_keys=True)

class Migrator:
    def __init__(self, paths: Optional[AntigravityPaths] = None):
        self.paths = paths or AntigravityPaths()
        # Problems met during a run. Errors mean the migration is incomplete.
        self.errors: List[str] = []
        self.warnings: List[str] = []
        self.backup_stamp = time.strftime("%Y%m%d_%H%M%S")
        # Backups made during the migration, in addition to AntigravityPaths.create_backups().
        self.backup_files: List[Path] = []

    @staticmethod
    def _note(target: List[str], message: str) -> None:
        if message not in target:
            target.append(message)

    def get_status_report(self) -> Dict[str, Any]:
        """Inspects and returns conversation and project counts across both environments."""
        report = {
            "ide_exists": self.paths.ide_vscdb.exists(),
            "ag2_exists": self.paths.ag2_conv_db.exists() or self.paths.ag2_vscdb.exists(),
            "ide_conv_files": len(list(self.paths.ide_conversations.glob("*.db"))) if self.paths.ide_conversations.exists() else 0,
            "ag2_conv_files": len(list(self.paths.ag2_conversations.glob("*.db"))) if self.paths.ag2_conversations.exists() else 0,
            "ide_indexed_convs": 0,
            "ag2_indexed_convs": 0,
            "ag2_projects_count": 0,
            "ag2_unassigned_convs": 0,
            "errors": [],
        }

        # IDE index check
        if self.paths.ide_vscdb.exists():
            try:
                with closing(sqlite3.connect(sqlite_readonly_uri(self.paths.ide_vscdb), uri=True)) as conn:
                    row = conn.execute("SELECT value FROM ItemTable WHERE key = 'antigravityUnifiedStateSync.trajectorySummaries'").fetchone()
                if row and row[0]:
                    raw = base64.b64decode(row[0])
                    fields = decode_proto_fields(raw)
                    report["ide_indexed_convs"] = len(fields)
            except Exception as e:
                report["ide_indexed_convs"] = None
                report["errors"].append(f"Could not read {self.paths.ide_vscdb}: {e}")

        # 2.0 DB check
        if self.paths.ag2_conv_db.exists():
            try:
                with closing(sqlite3.connect(sqlite_readonly_uri(self.paths.ag2_conv_db), uri=True)) as conn:
                    cur = conn.cursor()
                    cur.execute("SELECT count(*) FROM conversation_summaries")
                    report["ag2_indexed_convs"] = cur.fetchone()[0]
                    cur.execute("SELECT count(DISTINCT project_id) FROM conversation_summaries WHERE project_id != '' AND project_id != 'outside-of-project'")
                    report["ag2_projects_count"] = cur.fetchone()[0]
                    cur.execute("SELECT count(*) FROM conversation_summaries WHERE project_id = '' OR project_id IS NULL OR project_id = 'outside-of-project'")
                    report["ag2_unassigned_convs"] = cur.fetchone()[0]
            except Exception as e:
                for key in ("ag2_indexed_convs", "ag2_projects_count", "ag2_unassigned_convs"):
                    report[key] = None
                report["errors"].append(f"Could not read {self.paths.ag2_conv_db}: {e}")

        return report

    def migrate_ide_to_2(self, dry_run: bool = False, chats_only: bool = False) -> Dict[str, Any]:
        """
        Migrates conversations and workspaces from Antigravity IDE (1.x) to Antigravity 2.0.
        When chats_only is True, skips promoting workspaces to First-Class 2.0 Project entities.
        """
        results = {
            "direction": "IDE -> 2.0",
            "copied_conv_files": 0,
            "differing_conv_files": 0,
            "copied_brain_dirs": 0,
            "copied_workspace_storage": 0,
            "new_projects_promoted": 0,
            "conversations_assigned": 0,
            "total_sidebar_projects": 0,
            "copied_not_indexed": 0,
        }

        # 1. Copy raw conversation .db files & brain directories
        results["copied_conv_files"] = copy_directory_files(
            self.paths.ide_conversations, self.paths.ag2_conversations, is_dir=False, dry_run=dry_run, errors=self.errors
        )
        results["differing_conv_files"] = count_differing_files(self.paths.ide_conversations, self.paths.ag2_conversations)
        results["copied_brain_dirs"] = copy_directory_files(
            self.paths.ide_brain, self.paths.ag2_brain, is_dir=True, dry_run=dry_run, errors=self.errors
        )
        results["copied_workspace_storage"] = copy_directory_files(
            self.paths.ide_workspace_storage, self.paths.ag2_workspace_storage, is_dir=True, dry_run=dry_run, errors=self.errors
        )

        # 2. Merge state.vscdb entries
        if self.paths.ide_vscdb.exists() and self.paths.ag2_vscdb.exists():
            self._merge_vscdb_ide_to_2(dry_run=dry_run, chats_only=chats_only)

        if not self.paths.ag2_conv_db.exists():
            self._note(self.warnings, "conversation_summaries.db was not found. Start Antigravity 2.0 once, then run the migration again to assign projects.")

        if self.paths.ide_conversations.exists():
            ide_ids = {f.stem for f in self.paths.ide_conversations.iterdir() if f.suffix in (".db", ".pb")}
            results["copied_not_indexed"] = len(ide_ids - self._summary_ids())

        # 3. Synchronize conversation_summaries.db & Project Entities (if not chats_only)
        if not chats_only and self.paths.ag2_conv_db.exists():
            project_stats = self._promote_projects_in_ag2(dry_run=dry_run)
            results["new_projects_promoted"] = project_stats["new_projects"]
            results["conversations_assigned"] = project_stats["convs_updated"]
            results["total_sidebar_projects"] = project_stats["total_sidebar_projects"]
        elif chats_only and self.paths.ag2_app_storage.exists():
            try:
                with open(self.paths.ag2_app_storage, "r", encoding="utf-8") as f:
                    st_data = json.load(f)
                    raw_ord = st_data.get("projectsOrder", "[]")
                    order = json.loads(raw_ord) if isinstance(raw_ord, str) else raw_ord
                    results["total_sidebar_projects"] = len(order)
            except Exception as e:
                self._note(self.warnings, f"Could not read {self.paths.ag2_app_storage.name}: {e}")

        return results

    def _merge_vscdb_ide_to_2(self, dry_run: bool = False, chats_only: bool = False):
        """Merges trajectorySummaries, sidebarWorkspaces, and recentlyOpenedPathsList into 2.0 state.vscdb."""
        with closing(sqlite3.connect(sqlite_readonly_uri(self.paths.ide_vscdb), uri=True)) as conn_ide, \
                closing(sqlite3.connect(self.paths.ag2_vscdb if not dry_run else sqlite_readonly_uri(self.paths.ag2_vscdb), uri=dry_run)) as conn_ag2:
            self._merge_vscdb(conn_ide, conn_ag2, dry_run, chats_only)

    def _merge_vscdb(self, conn_ide: sqlite3.Connection, conn_ag2: sqlite3.Connection, dry_run: bool, chats_only: bool):
        # A. history.recentlyOpenedPathsList (JSON merge)
        def recent_paths(conn: sqlite3.Connection) -> Dict[str, Any]:
            value = self._read_item(conn, "history.recentlyOpenedPathsList")
            data = json.loads(value) if value else {}
            if not isinstance(data, dict) or not isinstance(data.get("entries", []), list):
                raise ValueError("unexpected structure")
            return data

        source = self._read_mergeable("recent folders", recent_paths, conn_ide, conn_ag2)
        if source:
            ide_recent, merged = source
            entries = list(merged.get("entries", []))
            seen = {recent_entry_key(item) for item in entries}
            for item in ide_recent.get("entries", []):
                key = recent_entry_key(item)
                if key not in seen:
                    seen.add(key)
                    entries.append(item)
            if len(entries) > len(merged.get("entries", [])) and not dry_run:
                merged["entries"] = entries
                self._write_item(conn_ag2, "history.recentlyOpenedPathsList", json.dumps(merged))

        # B. sidebarWorkspaces (Protobuf merge)
        ws_key = "antigravityUnifiedStateSync.sidebarWorkspaces"

        def sidebar_workspaces(conn: sqlite3.Connection) -> List[Tuple[int, int, Any]]:
            value = self._read_item(conn, ws_key)
            return decode_base64_proto(value) if value else []

        source = self._read_mergeable("sidebar workspaces", sidebar_workspaces, conn_ide, conn_ag2)
        if source:
            ide_fields, ag2_fields = source
            ide_by_uri = {entry_key(val): val for fn, _, val in ide_fields if fn == 1 and entry_key(val)}
            merged_fields = []
            for fn, wire, val in ag2_fields:
                if fn == 1:
                    val = ide_by_uri.pop(entry_key(val), val)
                merged_fields.append((fn, wire, val))
            merged_fields.extend((1, 2, val) for val in ide_by_uri.values())
            if merged_fields != ag2_fields and not dry_run:
                encoded = b"".join(encode_field(*field) for field in merged_fields)
                self._write_item(conn_ag2, ws_key, base64.b64encode(encoded).decode("ascii"))

        # Ensure Antigravity 2.0 does not read stale trajectorySummaries protobuf from state.vscdb
        if not dry_run and not chats_only and self._is_fully_indexed(conn_ag2):
            conn_ag2.execute("DELETE FROM ItemTable WHERE key = 'antigravityUnifiedStateSync.trajectorySummaries'")

        if not dry_run:
            conn_ag2.commit()

    @staticmethod
    def _read_item(conn: sqlite3.Connection, key: str) -> Any:
        row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _write_item(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute("INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)", (key, value))

    def _read_mergeable(self, label: str, read: Any, conn_source: sqlite3.Connection, conn_target: sqlite3.Connection) -> Optional[Tuple[Any, Any]]:
        """Reads both sides of a merge. Returns None when one is damaged, so that the target is not overwritten."""
        try:
            source = read(conn_source)
        except ValueError as e:
            self._note(self.warnings, f"The {label} of Antigravity IDE were not merged because they are damaged: {e}")
            return None
        try:
            return source, read(conn_target)
        except ValueError as e:
            self._note(self.errors, f"The {label} of Antigravity 2.0 are damaged and were left unchanged: {e}")
            return None

    def _summary_ids(self) -> set:
        """Returns the IDs of all conversations that Antigravity 2.0 has indexed."""
        if not self.paths.ag2_conv_db.exists():
            return set()
        with closing(sqlite3.connect(sqlite_readonly_uri(self.paths.ag2_conv_db), uri=True)) as conn:
            return {row[0] for row in conn.execute("SELECT conversation_id FROM conversation_summaries")}

    def _is_fully_indexed(self, conn_ag2: sqlite3.Connection) -> bool:
        """True when each conversation of the old 2.0 index also has a row in conversation_summaries.db."""
        value = self._read_item(conn_ag2, "antigravityUnifiedStateSync.trajectorySummaries")
        if not value:
            return False
        try:
            ids = {entry_key(val) for fn, _, val in decode_base64_proto(value)}
        except ValueError:
            return False
        return ids <= self._summary_ids()

    @staticmethod
    def _score_project_match(candidate_name: str, text: str) -> int:
        """Scores relevance between candidate project folder name and conversation text."""
        c_clean = re.sub(r"[^a-z0-9]+", "", candidate_name.lower())
        t_clean = re.sub(r"[^a-z0-9]+", "", text.lower())
        if not c_clean or not t_clean:
            return 0
        if c_clean in t_clean:
            return 100
        tokens = [t for t in re.split(r"[^a-z0-9]+", candidate_name.lower()) if len(t) >= 4]
        matched = [t for t in tokens if t in t_clean]
        if matched:
            return 30 * len(matched)
        return 0

    def _detect_conversation_workspace(self, cid: str, title: str, preview: str, uris: List[str]) -> str:
        """
        Infers the canonical project workspace URI for a conversation:
        - Multi-URI: Disambiguates by scoring candidate folder names against title/preview.
        - Single URI: If generic root, refines to specific subproject via title/links/transcript.
        - Empty URI: Scans title markdown links, transcript active documents, and known project folders.
        """
        combined_text = f"{title} {preview}"

        # Collect candidate child directories under Google_Antigravity_Projects
        cand_bases = [Path(r"F:\Projects\Google_Antigravity_Projects"), Path(r"C:\Projects\Google_Antigravity_Projects")]
        existing_subdirs = {}
        for cb in cand_bases:
            if cb.exists():
                for child in cb.iterdir():
                    if child.is_dir() and not child.name.startswith("."):
                        existing_subdirs[child.name.lower()] = child

        # 1. Multi-URI: Disambiguate by matching against title/preview
        if len(uris) > 1:
            best_uri = canonicalize_workspace_uri(uris[0])
            best_score = -1
            for u in uris:
                canon = canonicalize_workspace_uri(u)
                base = canon.split("/")[-1]
                score = self._score_project_match(base, combined_text)
                if score > best_score:
                    best_score = score
                    best_uri = canon
            return best_uri

        # 2. Single URI: Check if it's already a specific subproject
        if len(uris) == 1:
            raw_u = re.sub(r"/+\.?$", "", uris[0])
            canon = canonicalize_workspace_uri(raw_u)
            slido_check = "slido" in re.sub(r"[^a-z0-9]+", "", combined_text.lower())
            if slido_check and "slido" not in canon.lower():
                return "file:///f:/Projects/Google_Antigravity_Projects/Slido-Upvoter"
            clean = canon.rstrip("/").lower()
            if not (clean.endswith("google_antigravity_projects") or clean.endswith("projects")):
                sub_part = canon.rstrip("/").split("/")[-1].lower()
                if sub_part in existing_subdirs:
                    return canonicalize_workspace_uri(existing_subdirs[sub_part].as_uri())
                elif "google_antigravity_projects" in clean:
                    # Non-existent or truncated subfolder (e.g. /r, /n, /iO, /.), fall through to re-detection
                    pass
                else:
                    return canon

        # 3. Check title / preview for explicit markdown file links
        m_links = re.findall(r"file:///([^\s\)\"'>]+)", combined_text)
        for flink in m_links:
            canon = canonicalize_workspace_uri("file:///" + flink)
            clean = canon.rstrip("/").lower()
            if canon and not (clean.endswith("google_antigravity_projects") or clean.endswith("projects")):
                sub_part = canon.rstrip("/").split("/")[-1].lower()
                if sub_part in existing_subdirs:
                    return canonicalize_workspace_uri(existing_subdirs[sub_part].as_uri())
                elif "google_antigravity_projects" not in clean:
                    return canon

        # Conversations created outside of project without workspaces or explicit file links stay outside-of-project
        if not uris:
            return ""

        # 4. Check transcript for files accessed in subfolders
        tpath = self.paths.ag2_brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not tpath.exists():
            tpath = self.paths.ide_brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if tpath.exists():
            try:
                with open(tpath, "r", encoding="utf-8") as f:
                    for i in range(60):
                        line = f.readline()
                        if not line:
                            break
                        try:
                            step_data = json.loads(line)
                        except Exception:
                            continue

                        # Check user prompt mentions (e.g. @[path])
                        content = step_data.get("content", "")
                        if "@[" in content:
                            at_matches = re.findall(r"@\[([^\]]+)\]", content)
                            for at_p in at_matches:
                                at_canon = canonicalize_workspace_uri(at_p)
                                at_sub = at_canon.rstrip("/").split("/")[-1].lower()
                                if at_sub in existing_subdirs:
                                    return canonicalize_workspace_uri(existing_subdirs[at_sub].as_uri())

                        # Check tool calls
                        for tc in step_data.get("tool_calls", []):
                            args = tc.get("args", {})
                            for arg_key in ["Cwd", "AbsolutePath", "TargetFile", "DirectoryPath"]:
                                val = args.get(arg_key, "")
                                if isinstance(val, str) and "Google_Antigravity_Projects" in val:
                                    val_canon = canonicalize_workspace_uri(val)
                                    val_clean = val_canon.rstrip("/").lower()
                                    for sub_name, sub_path in existing_subdirs.items():
                                        if f"google_antigravity_projects/{sub_name}" in val_clean:
                                            return canonicalize_workspace_uri(sub_path.as_uri())
            except Exception:
                pass

        # 5. Check keywords in title against project folders ONLY if conversation has an existing workspace URI
        if uris:
            best_folder = None
            best_folder_score = 0
            for sub_name, sub_path in existing_subdirs.items():
                score = self._score_project_match(sub_path.name, combined_text)
                if score > best_folder_score and score >= 60:
                    best_folder_score = score
                    best_folder = sub_path
            if best_folder:
                return canonicalize_workspace_uri(best_folder.as_uri())

        # 6. Fallback to existing single URI if available (normalized)
        if len(uris) == 1:
            raw_u = re.sub(r"/+\.?$", "", uris[0])
            canon = canonicalize_workspace_uri(raw_u)
            sub_part = canon.rstrip("/").split("/")[-1].lower()
            if sub_part in existing_subdirs:
                return canonicalize_workspace_uri(existing_subdirs[sub_part].as_uri())
            if "google_antigravity_projects" in canon.lower():
                return "file:///f:/Projects/Google_Antigravity_Projects"
            return canon

        return ""

    def _promote_projects_in_ag2(self, dry_run: bool = False) -> Dict[str, int]:
        """
        Discovers established 2.0 projects, canonicalizes workspaces, generates deterministic
        UUIDs for unassigned workspaces, stamps Field 18 into conversation blobs, and updates projectsOrder.
        """
        with closing(sqlite3.connect(self.paths.ag2_conv_db if not dry_run else sqlite_readonly_uri(self.paths.ag2_conv_db), uri=dry_run)) as conn:
            return self._promote_projects(conn, dry_run)

    def _promote_projects(self, conn: sqlite3.Connection, dry_run: bool) -> Dict[str, int]:
        cur = conn.cursor()
        has_fts = bool(cur.execute("SELECT 1 FROM sqlite_master WHERE name = 'conversations_fts'").fetchone())

        cur.execute("SELECT conversation_id, title, preview, workspace_uris, project_id, raw_summary FROM conversation_summaries")
        all_convs = cur.fetchall()

        # 1. Detect canonical workspaces for all conversations
        detected_ws_map = {}
        for cid, title, preview, ws_json, pid, raw in all_convs:
            uris = parse_uris(ws_json)
            detected_ws_map[cid] = self._detect_conversation_workspace(cid, title or "", preview or "", uris)

        # 2. Establish project IDs (map each canonical workspace to a unique project ID)
        ws_to_pid = {}
        claimed_pids = set()

        # A. Read authoritative existing project JSON files from ~/.gemini/config/projects
        if self.paths.config_projects_dir.exists():
            for pfile in self.paths.config_projects_dir.glob("*.json"):
                if pfile.name == "outside-of-project.json":
                    continue
                try:
                    with open(pfile, "r", encoding="utf-8") as f:
                        pdata = json.load(f)
                    p_id = pdata.get("id")
                    name = pdata.get("name", "")
                    res = pdata.get("projectResources", {}).get("resources", [])
                    uri = None
                    if res:
                        uri = res[0].get("folderUri") or res[0].get("gitFolder", {}).get("folderUri")

                    is_bogus = False
                    if not uri or len(name) <= 1:
                        is_bogus = True
                    elif uri.startswith("file:///"):
                        clean_fs = urllib.parse.unquote(uri[8:])
                        if len(clean_fs) >= 2 and clean_fs[1] in (':', '%'):
                            p_path = Path(clean_fs)
                            if not p_path.exists() or not p_path.is_dir():
                                is_bogus = True

                    if is_bogus:
                        if not dry_run:
                            try:
                                pfile.unlink(missing_ok=True)
                            except Exception:
                                pass
                        continue

                    if uri and p_id:
                        canon = canonicalize_workspace_uri(uri)
                        ws_to_pid[canon] = p_id
                        claimed_pids.add(p_id)
                except Exception:
                    pass

        # B. Preserve established native 2.0 projects from database without collision
        for cid, title, preview, ws_json, pid, raw in all_convs:
            if pid and pid != "outside-of-project":
                ws = detected_ws_map[cid]
                if ws and pid not in claimed_pids and ws not in ws_to_pid:
                    ws_to_pid[ws] = pid
                    claimed_pids.add(pid)

        # C. Assign deterministic UUID5 for any workspaces without an established project ID
        newly_promoted = {}
        for cid, ws in detected_ws_map.items():
            if ws and ws not in ws_to_pid:
                assigned_pid = str(uuid.uuid5(uuid.NAMESPACE_URL, ws))
                ws_to_pid[ws] = assigned_pid
                claimed_pids.add(assigned_pid)
                basename = urllib.parse.unquote(ws.rstrip("/").split("/")[-1])
                newly_promoted[ws] = (assigned_pid, basename)

        # D. Ensure all promoted projects have authoritative project config JSON files in ~/.gemini/config/projects/
        new_project_configs_created = 0
        if not dry_run:
            try:
                self.paths.config_projects_dir.mkdir(parents=True, exist_ok=True)
                for ws, pid_val in ws_to_pid.items():
                    if not ws or pid_val == "outside-of-project":
                        continue
                    basename = urllib.parse.unquote(ws.rstrip("/").split("/")[-1])
                    if len(basename) <= 1:
                        continue
                    pfile = self.paths.config_projects_dir / f"{pid_val}.json"
                    if not pfile.exists():
                        folder_uri = re.sub(r"^file:///([a-zA-Z]):/", r"file:///\1%3A/", ws)
                        has_git = False
                        if ws.startswith("file:///"):
                            clean_fs = ws[8:]
                            if len(clean_fs) >= 2 and clean_fs[1] == ':':
                                has_git = (Path(clean_fs) / ".git").exists()

                        res_item = {
                            "gitFolder": {
                                "folderUri": folder_uri,
                                "allowWrite": True
                            }
                        } if has_git else {
                            "folderUri": folder_uri
                        }
                        proj_data = {
                            "id": pid_val,
                            "name": basename,
                            "projectResources": {
                                "resources": [res_item]
                            }
                        }
                        write_atomic(pfile, json.dumps(proj_data, indent=2).encode("utf-8"))
            except Exception as e:
                self._note(self.errors, f"Could not create project configs in {self.paths.config_projects_dir}: {e}")

        # 3. Read existing projectsOrder
        current_order = []
        order_readable = False
        if self.paths.ag2_app_storage.exists():
            try:
                with open(self.paths.ag2_app_storage, "r", encoding="utf-8") as f:
                    st_data = json.load(f)
                raw_ord = st_data.get("projectsOrder") or "[]"
                order = json.loads(raw_ord) if isinstance(raw_ord, str) else raw_ord
                if not isinstance(order, list):
                    raise ValueError(f"projectsOrder is {type(order).__name__}, expected a list")
                current_order = order
                order_readable = True
            except Exception as e:
                self._note(self.errors, f"Sidebar order not updated, {self.paths.ag2_app_storage.name} is not readable: {e}")

        updated_order = list(current_order)
        # Ensure all active project IDs exist in projectsOrder
        all_active_pids = set(ws_to_pid.values())
        for pid_val in all_active_pids:
            if pid_val and pid_val != "outside-of-project" and pid_val not in updated_order:
                updated_order.append(pid_val)

        # Count conversations per project to prune any empty ghost projects
        conv_counts = defaultdict(int)
        for cid, ws in detected_ws_map.items():
            p = ws_to_pid.get(ws)
            if p and p != "outside-of-project":
                conv_counts[p] += 1

        updated_order = [p for p in updated_order if conv_counts.get(p, 0) > 0]

        # 4. Update conversations
        convs_updated = 0
        damaged = set()
        project_of_chat = {}

        for cid, title, preview, ws_json, pid, raw in all_convs:
            canonical_ws = detected_ws_map[cid]
            target_pid = ws_to_pid.get(canonical_ws, "outside-of-project") if canonical_ws else "outside-of-project"
            new_ws_json = json.dumps([canonical_ws]) if canonical_ws else ""

            current_proto_pid = get_cascade_metadata_project_id(raw) if raw else None
            current_proto_cid = get_cascade_metadata_conversation_id(raw) if raw else None

            new_pid = target_pid
            new_title = preview if (not title and preview) else title
            try:
                expected_raw = set_cascade_metadata_project_id(
                    raw,
                    new_pid,
                    title=new_title,
                    conversation_id=cid,
                    workspace_uri=canonical_ws,
                    is_workspace=lambda u: canonicalize_workspace_uri(u) == canonical_ws
                ) if raw else raw
            except ValueError as e:
                self._note(self.warnings, f"Skipped {cid}: its stored summary is damaged ({e}).")
                damaged.add(cid)
                continue
            if new_pid != "outside-of-project":
                project_of_chat[cid] = new_pid

            needs_pid = bool(pid != target_pid or current_proto_pid != target_pid)
            needs_ws = bool(ws_json != new_ws_json)
            needs_cid = bool(not current_proto_cid)
            needs_title = bool(not title and preview)
            needs_raw = bool(raw and expected_raw != raw)

            if needs_pid or needs_ws or needs_cid or needs_title or needs_raw:
                new_raw = expected_raw

                convs_updated += 1

                if not dry_run:
                    cur.execute(
                        "UPDATE conversation_summaries SET project_id = ?, workspace_uris = ?, title = ?, raw_summary = ? WHERE conversation_id = ?",
                        (new_pid, new_ws_json, new_title, new_raw, cid)
                    )
                    if has_fts:
                        try:
                            cur.execute(
                                "UPDATE conversations_fts SET project = ?, workspace = ?, title = ? WHERE conversation_id = ?",
                                (new_pid, canonical_ws, new_title, cid)
                            )
                        except sqlite3.Error as e:
                            self._note(self.errors, f"Search index not updated: {e}")

        if not dry_run:
            conn.commit()

            # Checked for every assigned chat: an update that failed in an earlier run is repeated.
            for cid, pid in project_of_chat.items():
                self._bind_chat_file(cid, pid)

            # Update agyhub_summaries_proto.pb from conversation_summaries. Entries without a row stay.
            if self.paths.ag2_agyhub_pb.exists():
                try:
                    cur.execute("SELECT conversation_id, raw_summary FROM conversation_summaries WHERE raw_summary IS NOT NULL")
                    all_db_summaries = cur.fetchall()
                    summaries = {cid_val: raw_bytes for cid_val, raw_bytes in all_db_summaries if raw_bytes and cid_val not in damaged}
                    old_pb = self.paths.ag2_agyhub_pb.read_bytes()
                    new_pb = bytearray()
                    known = set()
                    for fn, wire, val in decode_proto_fields(old_pb):
                        cid_val = entry_key(val) if fn == 1 else None
                        if cid_val in summaries:
                            known.add(cid_val)
                            val = add_or_replace_field(val, 2, 2, summaries[cid_val])
                        new_pb.extend(encode_field(fn, wire, val))
                    for cid_val, raw_bytes in summaries.items():
                        if cid_val not in known:
                            new_pb.extend(encode_field(1, 2, encode_field(1, 2, cid_val) + encode_field(2, 2, raw_bytes)))

                    if new_pb != old_pb:
                        write_atomic(self.paths.ag2_agyhub_pb, bytes(new_pb))
                except Exception as e:
                    self._note(self.errors, f"Could not update {self.paths.ag2_agyhub_pb.name}: {e}")

            # Update app_storage.json projectsOrder
            if order_readable:
                try:
                    with open(self.paths.ag2_app_storage, "r", encoding="utf-8") as f:
                        st_data = json.load(f)
                    st_data["projectsOrder"] = json.dumps(updated_order)
                    write_atomic(self.paths.ag2_app_storage, json.dumps(st_data, indent=2).encode("utf-8"))
                except Exception as e:
                    self._note(self.errors, f"Could not update {self.paths.ag2_app_storage.name}: {e}")

        return {
            "new_projects": len(newly_promoted),
            "convs_updated": convs_updated,
            "total_sidebar_projects": len(updated_order),
        }

    @staticmethod
    def _read_unbound_metadata(conn: sqlite3.Connection) -> Optional[bytes]:
        """Returns the metadata blob of a chat file when it has no project yet."""
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'trajectory_metadata_blob'").fetchone():
            return None
        row = conn.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
        if not row or not row[0]:
            return None
        bound = {val for fn, _, val in decode_proto_fields(row[0]) if fn == 18}
        return row[0] if bound <= {b"", b"outside-of-project"} else None

    def _bind_chat_file(self, cid: str, pid: str) -> None:
        """Writes the project ID into the metadata of an unassigned chat file."""
        c_file = self.paths.ag2_conversations / f"{cid}.db"
        if not c_file.exists():
            return
        try:
            with closing(open_snapshot(c_file)) as cdb:
                if self._read_unbound_metadata(cdb) is None:
                    return
            with closing(sqlite3.connect(c_file, isolation_level=None)) as cdb:
                cdb.execute("BEGIN IMMEDIATE")
                blob = self._read_unbound_metadata(cdb)
                if blob is None:
                    return
                self._backup_metadata(cid, blob)
                cdb.execute(
                    "UPDATE trajectory_metadata_blob SET data = ? WHERE id = 'main'",
                    (add_or_replace_field(blob, 18, 2, pid),)
                )
                cdb.execute("COMMIT")
        except ValueError as e:
            self._note(self.warnings, f"Skipped project update in {c_file.name}: its metadata is damaged ({e}).")
        except (OSError, sqlite3.Error) as e:
            self._note(self.errors, f"Could not update project in {c_file.name}: {e}")

    def _backup_metadata(self, cid: str, blob: bytes) -> None:
        """Saves the original blob. A copy of every chat database could need many gigabytes."""
        backup = self.paths.ag2_gemini / f"trajectory_metadata.backup_{self.backup_stamp}.jsonl"
        with open(backup, "a", encoding="utf-8") as f:
            f.write(json.dumps({"conversation_id": cid, "data": base64.b64encode(blob).decode("ascii")}) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if backup not in self.backup_files:
            self.backup_files.append(backup)

    def migrate_2_to_ide(self, dry_run: bool = False, chats_only: bool = False) -> Dict[str, Any]:
        """
        Migrates conversations and workspace history from Antigravity 2.0 back to Antigravity IDE (1.x).
        """
        results = {
            "direction": "2.0 -> IDE",
            "copied_conv_files": 0,
            "differing_conv_files": 0,
            "copied_brain_dirs": 0,
            "copied_workspace_storage": 0,
            "indexed_in_ide": 0,
        }

        # 1. Copy raw files from 2.0 back to IDE
        results["copied_conv_files"] = copy_directory_files(
            self.paths.ag2_conversations, self.paths.ide_conversations, is_dir=False, dry_run=dry_run, errors=self.errors
        )
        results["differing_conv_files"] = count_differing_files(self.paths.ide_conversations, self.paths.ag2_conversations)
        results["copied_brain_dirs"] = copy_directory_files(
            self.paths.ag2_brain, self.paths.ide_brain, is_dir=True, dry_run=dry_run, errors=self.errors
        )
        results["copied_workspace_storage"] = copy_directory_files(
            self.paths.ag2_workspace_storage, self.paths.ide_workspace_storage, is_dir=True, dry_run=dry_run, errors=self.errors
        )

        # 2. Synchronize 2.0 state into IDE state.vscdb
        for required in (self.paths.ag2_conv_db, self.paths.ide_vscdb):
            if not required.exists():
                self._note(self.warnings, f"{required.name} was not found. Chat files were copied, but the IDE index was not updated.")
        if self.paths.ag2_conv_db.exists() and self.paths.ide_vscdb.exists():
            indexed = self._sync_ag2_db_into_ide_vscdb(dry_run=dry_run)
            results["indexed_in_ide"] = indexed

        return results

    def _sync_ag2_db_into_ide_vscdb(self, dry_run: bool = False) -> int:
        """Reads conversations from 2.0 database and merges them into IDE state.vscdb."""
        with closing(sqlite3.connect(sqlite_readonly_uri(self.paths.ag2_conv_db), uri=True)) as conn_ag2:
            ag2_convs = dict(conn_ag2.execute("SELECT conversation_id, raw_summary FROM conversation_summaries WHERE raw_summary IS NOT NULL"))

        with closing(sqlite3.connect(self.paths.ide_vscdb if not dry_run else sqlite_readonly_uri(self.paths.ide_vscdb), uri=dry_run)) as conn_ide:
            return self._merge_ide_index(conn_ide, ag2_convs, dry_run)

    def _merge_ide_index(self, conn_ide: sqlite3.Connection, ag2_convs: Dict[str, bytes], dry_run: bool) -> int:
        """Appends missing conversations to the IDE index. Existing entries stay byte for byte."""
        index_key = "antigravityUnifiedStateSync.trajectorySummaries"
        value = self._read_item(conn_ide, index_key)
        try:
            fields = decode_base64_proto(value) if value else []
        except ValueError as e:
            self._note(self.errors, f"The conversation index of Antigravity IDE is damaged and was left unchanged: {e}")
            return 0

        known = {entry_key(val) for fn, _, val in fields if fn == 1}
        merged = bytearray(base64.b64decode(value) if value else b"")
        new_count = 0
        for cid, raw_sum in ag2_convs.items():
            if cid in known or not raw_sum:
                continue
            try:
                decode_proto_fields(raw_sum)
            except ValueError as e:
                self._note(self.warnings, f"Skipped {cid}: its stored summary is damaged ({e}).")
                continue
            new_count += 1
            # The IDE stores each summary as Base64 text inside a wrapper message.
            wrapper = encode_field(1, 2, base64.b64encode(raw_sum))
            merged.extend(encode_field(1, 2, encode_field(1, 2, cid) + encode_field(2, 2, wrapper)))

        if not dry_run and new_count > 0:
            self._write_item(conn_ide, index_key, base64.b64encode(merged).decode("ascii"))
            conn_ide.commit()

        return new_count
