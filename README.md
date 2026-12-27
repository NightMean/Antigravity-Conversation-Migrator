# Antigravity Conversation Migrator

A zero-dependency, bidirectional conversation history, session, and workspace migrator between **Google Antigravity IDE (1.x)** and **Antigravity 2.0**.

[![Version](https://img.shields.io/badge/version-0.7.0-blue.svg)](#)
[![Python](https://img.shields.io/badge/python-3.8+-brightgreen.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](#)

## Table of Contents

- [Quick Start](#quick-start)
- [Overview & Architecture Shift](#overview--architecture-shift)
- [Features](#features)
- [Architecture](#architecture)
- [CLI Reference](#cli-reference)
- [Safety & Backups](#safety--backups)
- [Testing](#testing)
- [License](#license)

## Quick Start

The recommended way to run the migrator is in interactive mode. It automatically detects your Antigravity installations, checks for active processes, and guides you step-by-step.

### Prerequisites

- Python 3.8 or higher
- Supported platforms: Windows, macOS, Linux / WSL

### Launch Interactive Mode

```bash
git clone https://github.com/NightMean/Antigravity-Conversation-Migrator.git
cd Antigravity-Conversation-Migrator
python migrator.py
```

When launched without arguments, the interactive assistant will:
1. Scan standard installation locations for Antigravity IDE (1.x) and Antigravity 2.0.
2. Show the detected folders, and conversation counts on request.
3. Prompt you to select your desired migration mode (Full: Chats + Projects, Chats Only: No Projects, 2.0 to IDE, or Bidirectional Sync), run a simulation preview (`dry-run`), or specify custom paths.
4. Check for running Antigravity processes before a migration, to ensure data is not overwritten by Electron in-memory caches.

## Overview & Architecture Shift

Antigravity 2.0 introduces an entirely redesigned storage architecture and project management model. Because the two versions operate with different file schemas and directory structures, conversations and workspaces from Antigravity IDE (1.x) are not automatically migrated upon upgrading.

### Architecture Comparison

| Aspect | Antigravity IDE (1.x) | Antigravity 2.0 | Migrator Solution |
| :--- | :--- | :--- | :--- |
| **Conversation Index** | Base64 Protobuf map in `state.vscdb` (`trajectorySummaries`) | SQLite database (`conversation_summaries.db`) and binary proto (`agyhub_summaries_proto.pb`) | Adds 2.0 conversations to the IDE index, and updates existing 2.0 summaries |
| **Workspace Model** | Folder URI keyed map | First-Class Projects with dedicated `project_id` UUIDs | Deterministic `UUIDv5` generation and Protobuf Field 18 binding |
| **Project Registry & Config** | Implicit folder associations | Authoritative config files (`~/.gemini/config/projects/*.json`) and `projectsOrder` in `app_storage.json` | Automatic generation of 2.0 project JSON configs and sidebar registry order |
| **Session Storage** | `~/.gemini/antigravity-ide/conversations/` and `brain/` | `~/.gemini/antigravity/conversations/` and `brain/` | Copies missing files and folders |
| **Process Cache** | In-memory Electron SQLite cache | In-memory Electron SQLite cache | Pre-flight process guard and timestamped file backups |

## Features

### Bidirectional Migration & Synchronization
- **IDE to 2.0 (`ide-to-2`)**: Copies legacy IDE conversation files into 2.0, assigns indexed conversations to projects, updates the binary search index, and registers workspaces. The migrator does not create rows in `conversation_summaries.db`. Antigravity 2.0 owns that index, and the result shows chats without a row as "Copied, not yet indexed by 2.0". If 2.0 indexes them later, run the migration again to assign their projects.
- **Chats-Only Mode (`--chats-only`)**: Migrates conversation sessions, transcripts, and histories without promoting workspaces to First-Class Project entities or editing project registries. Chats remain unassigned under "outside of project".
- **2.0 to IDE (`2-to-ide`)**: Backports conversations and sessions created in Antigravity 2.0 into the IDE's `state.vscdb` Protobuf schema, enabling complete portability back to 1.x. It also repairs entries that version 0.7.0 wrote in a form that the IDE cannot read.
- **Two-Way Synchronization (`both`)**: Copies the chats that are missing on each side without creating duplicate conversation entries.

All directions copy missing chats only. When you continue a chat in one application after the migration, the copy in the other application does not change. The result counts these chats as "On both sides but different (kept)".

### First-Class Project Promotion & Verification
- Identifies unassigned workspace folders and elevates them into first-class Project entities in the Antigravity 2.0 sidebar.
- Generates authoritative project configuration files in `~/.gemini/config/projects/<project_id>.json` with `folderUri` and Git repository metadata required by the 2.0 language server.
- Derives stable, deterministic `UUIDv5` identifiers from folder paths, ensuring repeated migrations never duplicate projects.
- Injects the `project_id` into Protobuf Field 18 of conversation summary blobs and updates `projectsOrder` in `app_storage.json`.
- Validates candidate subprojects against physical directories on disk, preventing name truncation.
- Removes ghost projects: a config that has a one-character name, no chats, and a folder that is missing on an available drive moves to `~/.gemini/config/projects.backup_YYYYMMDD_HHMMSS/`. All other configs stay. The sidebar order loses only entries that have neither a config file nor chats.
- Preserves workspace-free conversations strictly under "outside of project", ensuring general chat history remains intact.
- Assigns only chats that have no project. A chat that already belongs to a project keeps it, and every chat keeps its list of folders.

### Intelligent Drive & Path Normalization
- Automatically recognizes relocated projects across drive letters (for example, repositories moved from `J:\Projects\...` to `F:\Projects\...`).
- Matches folder structures and merges conversations into existing projects rather than generating phantom project entries.
- Normalizes URL-encoded file paths transparently across operating systems (`file:///C:/...` vs `file:///c%3A/...`) and standardizes trailing directory dots.

### Built-in Pure-Python Protobuf Engine
- Operates entirely with zero third-party dependencies using Python's standard library (`sqlite3`, `json`, `urllib`, `hashlib`, `uuid`, `pathlib`).
- Features a purpose-built pure-Python Protobuf wire format decoder and encoder, eliminating the need for `protoc`, compiled proto stubs, or native extensions.

### Safe by Design
- **Process Guard**: Stops when Antigravity, Antigravity IDE, or Antigravity Manager is running, to prevent database overwrites on application shutdown. It also stops when it cannot list processes. Inside WSL it does not see Windows processes, so close Antigravity yourself.
- **Automated Backups**: Creates timestamped backups of the index databases and state files, including changes that are still in SQLite `-wal` files, before performing any modifications.
- **Safe Dry Run**: Supports full simulation via `--dry-run`, which counts the planned file copies, project creations, and database writes without modifying any data.
- **Detached Launching**: Launches the external Antigravity process completely detached with `DEVNULL` streams to prevent console log inheritance.

## Architecture

```
                                  MIGRATION BRIDGE
                                  
  Antigravity IDE (1.x)                               Antigravity 2.0
┌───────────────────────────────┐                   ┌───────────────────────────────────┐
│ ~/.gemini/antigravity-ide/    │                   │ ~/.gemini/antigravity/            │
│  ├── conversations/*.db       │ ◄───────────────► │  ├── conversations/*.db           │
│  └── brain/<UUID>/            │    File Copy      │  └── brain/<UUID>/                │
│                               │                   │                                   │
│ AppData/.../Antigravity IDE/  │                   │ ~/.gemini/antigravity/            │
│  └── User/globalStorage/      │                   │  ├── conversation_summaries.db    │
│       └── state.vscdb         │ ◄───────────────► │  └── agyhub_summaries_proto.pb    │
│            (Protobuf Base64)  │   Schema Adapt    │                                   │
│                               │                   │ ~/.gemini/config/projects/        │
│                               │                   │  └── <UUID>.json (Project config) │
│                               │                   │                                   │
│                               │                   │ AppData/.../Antigravity/          │
│                               │                   │  ├── app_storage.json             │
│                               │                   │  │    (projectsOrder registry)    │
│                               │                   │  └── User/globalStorage/          │
│                               │                   │       └── state.vscdb             │
└───────────────────────────────┘                   └───────────────────────────────────┘
```

## CLI Reference

The command-line interface provides complete headless control for automated workflows, scripting, or environments with non-standard paths.

### Common Commands

| Task | Command |
| :--- | :--- |
| **Inspect Environment Status** | `python migrator.py --status` |
| **Simulate Changes (Dry Run)** | `python migrator.py --dry-run` |
| **Migrate IDE to 2.0 (Full: Chats + Projects)** | `python migrator.py --direction ide-to-2` |
| **Migrate Chats Only (No Projects)** | `python migrator.py --chats-only` |
| **Migrate 2.0 back to IDE** | `python migrator.py --direction 2-to-ide` |
| **Bidirectional Sync** | `python migrator.py --direction both` |
| **Custom AppData / Paths** | `python migrator.py --ide-path "<path>" --ag2-path "<path>" --gemini-dir "<path>"` |
| **Bypass Process Lock Check** | `python migrator.py --force` |

### CLI Options

```
usage: antigravity-migrator [-h] [--direction {ide-to-2,2-to-ide,both}]
                            [--chats-only] [--dry-run] [--status] [--force]
                            [--non-interactive] [--ide-path IDE_PATH]
                            [--ag2-path AG2_PATH] [--gemini-dir GEMINI_DIR]
                            [-v]

Bidirectional conversation history & project migrator between Antigravity IDE
and Antigravity 2.0.

options:
  -h, --help            show this help message and exit
  --direction {ide-to-2,2-to-ide,both}
                        Direction of migration (ide-to-2, 2-to-ide, both)
  --chats-only, --skip-projects, --no-projects
                        Migrate conversation sessions and history only,
                        without promoting workspaces to First-Class Projects in 2.0
  --dry-run             Preview all planned changes without modifying any
                        files or databases
  --status              Display current conversation and project counts across
                        both environments
  --force               Skip active process detection check (Caution: Electron
                        can overwrite databases on exit)
  --non-interactive     Run without interactive prompts (uses default
                        --direction ide-to-2 unless specified)
  --ide-path IDE_PATH   Custom path to Antigravity IDE AppData directory
  --ag2-path AG2_PATH   Custom path to Antigravity 2.0 AppData directory
  --gemini-dir GEMINI_DIR
                        Custom path to .gemini directory
  -v, --version         Show version number and exit
```

### Exit Codes

| Code | Meaning |
| :--- | :--- |
| `0` | The command completed. Warnings do not change this code. |
| `1` | Nothing was migrated (Antigravity is running, no source data, failed backup), or some changes failed. The output lists each error. `--status` also returns `1` when a database is not readable. |
| `2` | The command-line arguments are not valid. |

## Safety & Backups

Before writing any changes, the tool generates timestamped backups in the respective storage directories:

| Target File | Backup Pattern | Purpose |
| :--- | :--- | :--- |
| `state.vscdb` | `state.vscdb.backup_YYYYMMDD_HHMMSS` | Preserves IDE trajectory Protobuf state |
| `conversation_summaries.db` | `conversation_summaries.db.backup_YYYYMMDD_HHMMSS` | Preserves 2.0 SQLite conversation index |
| `agyhub_summaries_proto.pb` | `agyhub_summaries_proto.pb.backup_YYYYMMDD_HHMMSS` | Preserves 2.0 binary Protobuf search index |
| `app_storage.json` | `app_storage.json.backup_YYYYMMDD_HHMMSS` | Preserves 2.0 workspace and project list |
| `conversations/*.db` | `trajectory_metadata.backup_YYYYMMDD_HHMMSS.jsonl` in `~/.gemini/antigravity/` | Preserves the original metadata of each chat file that gets a project ID |
| `config/projects/*.json` | `config/projects.backup_YYYYMMDD_HHMMSS/` | Preserves the configs of removed ghost projects |

The tool does not copy complete chat files, because they can need many gigabytes. It only changes the metadata record of a chat, and saves that record first. Files that the tool adds, such as copied chats and new project configs, have no backup.

### Restore a Backup

1. Close Antigravity.
2. Delete `state.vscdb-wal`, `state.vscdb-shm`, `conversation_summaries.db-wal`, and `conversation_summaries.db-shm` beside the databases that you restore. Otherwise SQLite applies newer changes to the restored file and can damage it.
3. Replace each file with its backup: remove the `.backup_YYYYMMDD_HHMMSS` suffix.
4. Move the project configs from `projects.backup_YYYYMMDD_HHMMSS` back to `~/.gemini/config/projects/`.
5. To restore the chat metadata, run this script with the path of the `.jsonl` file:

```python
import base64, json, pathlib, sqlite3, sys

backup = pathlib.Path(sys.argv[1])
for line in backup.read_text(encoding="utf-8").splitlines():
    item = json.loads(line)
    conn = sqlite3.connect(backup.parent / "conversations" / f"{item['conversation_id']}.db")
    conn.execute("UPDATE trajectory_metadata_blob SET data = ? WHERE id = 'main'", (base64.b64decode(item["data"]),))
    conn.commit()
    conn.close()
```

## Testing

The test suite runs using Python's built-in `unittest` framework and tests Protobuf encoding, path detection, and schema adaptation against isolated mock databases:

```bash
python -m unittest discover -s tests
```

## Support this project

<p align="center"><sub><sub>
  <a href="https://github.com/sponsors/NightMean"><img src="https://raw.githubusercontent.com/NightMean/NightMean/main/assets/sponsors/sponsor-github.png" width="184" height="37" alt="Sponsor NightMean on GitHub"></a>
  <a href="https://www.buymeacoffee.com/nightmean"><img src="https://raw.githubusercontent.com/NightMean/NightMean/main/assets/sponsors/sponsor-buy-me-a-coffee.png" width="132" height="37" alt="Buy me a coffee"></a>
  <a href="https://ko-fi.com/nightmean"><img src="https://raw.githubusercontent.com/NightMean/NightMean/main/assets/sponsors/sponsor-ko-fi.png" width="184" height="37" alt="Support me on Ko-fi"></a>
</sub></sub></p>

## License

This project is licensed under the [MIT License](LICENSE).
