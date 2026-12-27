"""
Environment, Path Resolution & Installation Detection
======================================================
Locates Antigravity IDE and Antigravity 2.0 databases and configuration across
Windows, WSL, macOS, and Linux. Supports auto-detection via Windows Registry,
filesystem candidate scanning, active process paths, and explicit CLI overrides.
"""

import csv
import os
import re
import sys
import time
import urllib.parse
import subprocess
from pathlib import Path
from typing import Optional, List, Dict, Tuple, Any

from .files import copy_file

def get_appdata_dir() -> Path:
    """Returns Roaming AppData on Windows, ~/Library/Application Support on macOS, or ~/.config on Linux."""
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata)
        return Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    else:
        config = os.environ.get("XDG_CONFIG_HOME")
        if config:
            return Path(config)
        return Path.home() / ".config"

def get_gemini_dir() -> Path:
    """Returns ~/.gemini directory."""
    return Path.home() / ".gemini"

def _workspace_fs_path(u: str) -> str:
    """
    Returns the absolute path of a file URI or plain path with forward slashes: "c:/dir",
    "/dir" or "//server/share". Returns "" for relative paths and other URI schemes.
    """
    m = re.match(r"file:(?://([^/\\]*))?(.*)", u, re.IGNORECASE | re.DOTALL)
    if m:
        # Older entries are not percent-encoded, so "#" and "?" belong to the path.
        host, path = m.group(1) or "", urllib.parse.unquote(m.group(2)).replace("\\", "/")
        host = urllib.parse.unquote(host)
        if re.fullmatch(r"[a-zA-Z]:", host):
            path = host + path
        elif host and host.lower() != "localhost":
            path = f"//{host}{path}"
        elif re.match(r"/[a-zA-Z]:(/|$)", path):
            path = path[1:]
    else:
        path = u.replace("\\", "/")

    if re.match(r"[a-zA-Z]:(/|$)", path):
        path = path[0].lower() + path[1:]
    elif not path.startswith("/"):
        return ""
    stripped = re.sub(r"/+\.?$", "", path)
    return stripped + "/" if len(stripped) in (0, 2) and not stripped.startswith("/") else stripped

def _fs_path_to_uri(path: str) -> str:
    drive, rest = (path[:2], path[2:]) if path[1:2] == ":" else ("", path)
    prefix = "file:" if path.startswith("//") else "file://"
    return prefix + ("/" + drive if drive else "") + urllib.parse.quote(rest)

def uri_to_path(u: str) -> str:
    """Converts a file URI to a Windows path (F:\\path, \\\\server\\share) or a POSIX path. Returns "" for other URIs."""
    path = _workspace_fs_path(u)
    return path.replace("/", "\\") if path[1:2] == ":" or path.startswith("//") else path

def _find_folder_variant(path: Path) -> Optional[Path]:
    """Finds the only sibling whose name differs just in punctuation, such as My-App for My_App."""
    def key(name: str) -> str:
        return re.sub(r"[\W_]+", "", name.lower())

    wanted = key(path.name)
    if not wanted:
        return None
    try:
        found = [c for c in path.parent.iterdir() if key(c.name) == wanted and c.is_dir()]
    except OSError:
        return None
    return found[0] if len(found) == 1 else None

def canonicalize_workspace_uri(u: str) -> str:
    """
    Normalizes a workspace URI to a percent-encoded form with a lowercase drive letter, so that
    each folder has one URI. When the folder is not on disk, looks for it:
    - at the same path on another drive (e.g. moved from J: to F:)
    - under the same parent with other punctuation (hyphens vs underscores)
    Returns URIs of other schemes and relative paths unchanged.
    """
    fs_path = _workspace_fs_path(u) if u else ""
    if not fs_path:
        return u

    has_drive = fs_path[1:2] == ":"
    if (has_drive or fs_path.startswith("//")) and os.name != "nt":
        return _fs_path_to_uri(fs_path)

    candidates = [Path(fs_path)]
    if has_drive and len(fs_path) > 3:
        candidates += [Path(d + fs_path[1:]) for d in "cdefghij" if d != fs_path[0]]
    for find in (lambda p: p if p.is_dir() else None, _find_folder_variant):
        for candidate in candidates:
            try:
                folder = find(candidate)
                if folder and os.name == "nt":
                    # resolve() gives the real letter case. It also turns a mapped network
                    # drive into its server path, but the application uses the drive.
                    real = folder.resolve()
                    folder = real if real.drive.lower() == folder.drive.lower() else folder
            except OSError:
                continue
            if folder:
                return _fs_path_to_uri(_workspace_fs_path(folder.as_posix()))

    return _fs_path_to_uri(fs_path)

def normalize_workspace_uri(u: str) -> str:
    """Normalizes a workspace URI using canonicalize_workspace_uri, lowercased."""
    return urllib.parse.unquote(canonicalize_workspace_uri(u)).lower()

def list_process_names() -> List[str]:
    """Returns the executable name (macOS: full path) of every running process. Raises when the list is not available."""
    if os.name == "nt":
        cmd = ["tasklist", "/FO", "CSV", "/NH"]
    else:
        cmd = ["ps", "-A", "-o", "comm="]
    out = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", timeout=30, check=True
    ).stdout
    if os.name == "nt":
        return [row[0] for row in csv.reader(out.splitlines()) if row]
    return [line.strip() for line in out.splitlines() if line.strip()]

def check_active_processes() -> List[str]:
    """Returns running conflicting Antigravity processes. Raises when processes cannot be listed."""
    names = {"antigravity", "antigravity-manager", "antigravity manager", "antigravity ide", "antigravity-ide"}
    # Linux truncates process names to 15 characters.
    names |= {n[:15] for n in names}
    found = []
    for proc in list_process_names():
        base = proc.rsplit("/", 1)[-1]
        stem = base.lower()[:-4] if base.lower().endswith(".exe") else base.lower()
        # The main binary inside a macOS bundle can have a generic name such as "Electron".
        bundle = re.search(r"/(antigravity[^/]*)\.app/", proc, re.IGNORECASE)
        label = bundle.group(1) if bundle else base
        if (stem in names or bundle) and label not in found:
            found.append(label)
    return found

def find_registry_install_paths() -> Dict[str, Path]:
    """Inspects Windows Registry for registered Antigravity installation directories."""
    paths = {}
    if os.name != "nt":
        return paths

    try:
        import winreg
        for root in [winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE]:
            try:
                with winreg.OpenKey(root, r"Software\Microsoft\Windows\CurrentVersion\Uninstall") as uninstall_key:
                    num_subkeys = winreg.QueryInfoKey(uninstall_key)[0]
                    for i in range(num_subkeys):
                        try:
                            subkey_name = winreg.EnumKey(uninstall_key, i)
                            with winreg.OpenKey(uninstall_key, subkey_name) as subkey:
                                try:
                                    name, _ = winreg.QueryValueEx(subkey, "DisplayName")
                                    name_lower = name.lower()
                                    if "antigravity" in name_lower:
                                        loc = ""
                                        try:
                                            loc, _ = winreg.QueryValueEx(subkey, "InstallLocation")
                                        except Exception:
                                            pass
                                        if not loc:
                                            try:
                                                uninst, _ = winreg.QueryValueEx(subkey, "UninstallString")
                                                loc = os.path.dirname(uninst.strip('"'))
                                            except Exception:
                                                pass
                                        if loc and os.path.exists(loc):
                                            if "ide" in name_lower:
                                                paths["ide_install"] = Path(loc)
                                            else:
                                                paths["ag2_install"] = Path(loc)
                                except Exception:
                                    pass
                        except Exception:
                            pass
            except Exception:
                pass
    except Exception:
        pass

    return paths

class AntigravityPaths:
    """
    Encapsulates all path resolution for Antigravity IDE and Antigravity 2.0.
    Supports auto-detection across multi-drive / non-standard setups and CLI overrides.
    """
    def __init__(
        self,
        custom_ide_path: Optional[str] = None,
        custom_ag2_path: Optional[str] = None,
        custom_gemini_dir: Optional[str] = None,
    ):
        base_appdata = get_appdata_dir()
        base_gemini = Path(custom_gemini_dir) if custom_gemini_dir else get_gemini_dir()
        self.appdata = base_appdata
        self.gemini = base_gemini

        # 1. Antigravity IDE (1.x) AppData Resolution
        if custom_ide_path:
            self.ide_appdata = Path(custom_ide_path)
        else:
            # Candidate checks
            candidates = [
                base_appdata / "Antigravity IDE",
                base_appdata / "antigravity-ide",
            ]
            self.ide_appdata = candidates[0]
            for c in candidates:
                if c.exists() and (c / "User").exists():
                    self.ide_appdata = c
                    break

        self.ide_vscdb = self.ide_appdata / "User" / "globalStorage" / "state.vscdb"
        self.ide_workspace_storage = self.ide_appdata / "User" / "workspaceStorage"
        self.ide_gemini = base_gemini / "antigravity-ide"
        self.ide_conversations = self.ide_gemini / "conversations"
        self.ide_brain = self.ide_gemini / "brain"

        # 2. Antigravity 2.0 AppData Resolution
        if custom_ag2_path:
            self.ag2_appdata = Path(custom_ag2_path)
        else:
            # Candidate checks
            candidates = [
                base_appdata / "Antigravity",
                base_appdata / "antigravity",
            ]
            self.ag2_appdata = candidates[0]
            for c in candidates:
                if (c / "app_storage.json").exists() or (c / "User").exists():
                    self.ag2_appdata = c
                    break

        self.ag2_vscdb = self.ag2_appdata / "User" / "globalStorage" / "state.vscdb"
        self.ag2_workspace_storage = self.ag2_appdata / "User" / "workspaceStorage"
        self.ag2_app_storage = self.ag2_appdata / "app_storage.json"
        self.ag2_gemini = base_gemini / "antigravity"
        self.ag2_conversations = self.ag2_gemini / "conversations"
        self.ag2_brain = self.ag2_gemini / "brain"
        self.ag2_conv_db = self.ag2_gemini / "conversation_summaries.db"
        self.ag2_agyhub_pb = self.ag2_gemini / "agyhub_summaries_proto.pb"

    @property
    def config_projects_dir(self) -> Path:
        return self.gemini / "config" / "projects"

    def create_backups(self, dry_run: bool = False) -> List[Path]:
        """Creates timestamped backups of all authoritative database files, including pending -wal changes."""
        stamp = time.strftime("%Y%m%d_%H%M%S")
        backed_up = []
        files_to_backup = [
            self.ide_vscdb,
            self.ag2_vscdb,
            self.ag2_conv_db,
            self.ag2_agyhub_pb,
            self.ag2_app_storage,
        ]
        for f in files_to_backup:
            if f.exists():
                dst = f.with_name(f"{f.name}.backup_{stamp}")
                backed_up.append(dst)
                if not dry_run:
                    copy_file(f, dst)
        return backed_up

    def get_executable_path(self, target: str) -> Optional[Path]:
        """
        Locates the executable for the given environment ('ag2' or 'ide').
        Checks Registry install locations, local AppData Programs, and standard install paths.
        """
        reg_paths = find_registry_install_paths()
        if target == "ag2":
            if "ag2_install" in reg_paths:
                exe = reg_paths["ag2_install"] / "Antigravity.exe"
                if exe.exists():
                    return exe
            candidates = [
                Path.home() / "AppData" / "Local" / "Programs" / "Antigravity" / "Antigravity.exe",
                Path("C:/Program Files/Antigravity/Antigravity.exe"),
            ]
            for c in candidates:
                if c.exists():
                    return c
        elif target == "ide":
            if "ide_install" in reg_paths:
                exe = reg_paths["ide_install"] / "Antigravity IDE.exe"
                if exe.exists():
                    return exe
            candidates = [
                Path.home() / "AppData" / "Local" / "Programs" / "Antigravity IDE" / "Antigravity IDE.exe",
                Path("C:/Program Files/Antigravity IDE/Antigravity IDE.exe"),
            ]
            for c in candidates:
                if c.exists():
                    return c
        return None

    def get_detection_summary(self) -> Dict[str, Dict[str, Any]]:
        """Returns structured detection information for both environments."""
        return {
            "ide": {
                "detected": self.ide_vscdb.exists() or self.ide_conversations.exists(),
                "appdata": str(self.ide_appdata),
                "state_vscdb": str(self.ide_vscdb) if self.ide_vscdb.exists() else "Not Found",
                "conversations_dir": str(self.ide_conversations) if self.ide_conversations.exists() else "Not Found",
            },
            "ag2": {
                "detected": self.ag2_conv_db.exists() or self.ag2_vscdb.exists(),
                "appdata": str(self.ag2_appdata),
                "conversation_summaries": str(self.ag2_conv_db) if self.ag2_conv_db.exists() else "Not Found",
                "app_storage": str(self.ag2_app_storage) if self.ag2_app_storage.exists() else "Not Found",
                "conversations_dir": str(self.ag2_conversations) if self.ag2_conversations.exists() else "Not Found",
            }
        }

