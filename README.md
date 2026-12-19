# TTW3 Mod Updater & Per-Mod Git Vault

> **Batch-update legacy Total War: WARHAMMER III (`.pack`) mods safely** — anchored to your installed game's `db.pack`, backed by compact per-mod Git vaults for instant rollback, and deployed with clear `_UPDATED` naming and version-badged thumbnails for third-party mod managers.

---

## Why This Tool Exists

Game patches in *Total War: WARHAMMER III* routinely break older Steam Workshop mods in three ways:
1. **Outdated `PFH5` headers** cause launchers to warn or misclassify legacy packs.
2. **Database (`db/*_tables/*`) schema drift** shifts binary columns and crashes the game at startup.
3. **Deleted vanilla Creative Assembly keys** leave dead foreign-key rows that trigger database crash dialogs.

**TTW3 Mod Updater** automates all three fixes **without ever modifying your Steam Workshop folder**, giving you a modern desktop GUI (`CustomTkinter`) and a scriptable `--headless` CLI.

---

## Key Features

- **Non-Destructive Deployment & Mod Manager Identification (`core/mod_identity.py`):**
  - Never writes inside `steamapps\workshop\content\1142710` (prevents Steam verification loops).
  - Deploys updated packs to `Total War WARHAMMER III\data` as `<original_name>_UPDATED.pack` (idempotent — never duplicates `_UPDATED`).
  - Reuses each mod's original Workshop thumbnail (preserving artwork, dimensions, and aspect ratio) and adds a crisp bottom yellow banner displaying bold centered `UPDATED_<GAME_VERSION>` dynamically read from `Warhammer3.exe`.
- **Live `db.pack` Anchoring & Automatic Dead FK Pruning (`core/schema_migrator.py`):**
  - Parses official RPFM `schema_wh3.ron` definitions natively in Python (works standalone without requiring deprecated `rpfm_cli.exe`, while still supporting `rpfm_cli.exe` if configured).
  - Reads authoritative live table versions directly from your installed `data\db.pack` so legacy historical definitions in `schema_wh3.ron` are never selected by mistake.
  - Automatically prunes rows pointing to deleted vanilla Creative Assembly keys (`wh_*`, `wh2_*`, `wh3_*`).
- **Compact Per-Mod Git Vault & One-Click Rollback (`core/git_manager.py`):**
  - Gives every Steam Workshop Mod ID an isolated Git repository (`./mod_git_vault/<WORKSHOP_MOD_ID>/`) with diffable `manifest.json` snapshots.
  - Cleanly recreates a **2-commit tree** (`baseline` $\rightarrow$ `updated`) on Batch Update so multi-GB `.pack` blobs never bloat disk space; Manual Review resolutions preserve a **Commit 3** checkpoint.
- **Interactive Desktop GUI & Headless CLI (`main.py`, `core/manual_resolver.py`, `core/reporter.py`):**
  - Google Sheets / Excel-style clickable column sorting (`▲` / `▼`) across every column.
  - Quick filters including **`Pending`** (update only newly added/unmigrated mods), **`Category B (DB Tables)`**, **`Manual Review`**, and live search.
  - Click **`Updated ↗`** for a full Changes Resume + `manifest.json` Git diff, or click **`Manual Review ⚙`** to apply resolution choices or open the **Complex Review & LLM Prompt Assistant** (with direct TSV paste-back compilation).
  - Generates `migration_report.json` and `migration_report.md` after every batch run.

---

## Project Structure

```text
TTW3_Mod_Updater/
├── main.py                         # CustomTkinter Desktop GUI + --headless CLI entry point
├── core/
│   ├── __init__.py
│   ├── pack_parser.py              # Binary PFH5 reader, Zstd/LZ4/LZMA codec & 4 MiB streaming rebuilder
│   ├── git_manager.py              # Compact per-mod Git vault, stale-lock recovery & rollback engine
│   ├── schema_migrator.py          # RON schema parser, db.pack version anchor & binary DB migrator
│   ├── manual_resolver.py          # Interactive Manual Review resolver & LLM prompt/TSV compiler
│   ├── mod_identity.py             # _UPDATED naming, PE game version reader & thumbnail banner overlay
│   └── reporter.py                 # JSON/Markdown audit report writer & GUI state hydration
├── tests/
│   └── test_mod_updater.py         # Isolated pytest unit & integration test suite (11 tests)
├── docs/
│   ├── USER_MANUAL.md              # Quick-start recipes + complete didactic user guide
│   └── TECHNICAL_DOCUMENTATION.md  # Objective-oriented architecture & binary format deep dive
├── CHANGELOG.md
├── LICENSE
├── NOTICE
├── pytest.ini
├── requirements.txt
└── README.md
```

---

## Quick Start

### Prerequisites
- **Windows** with **Python 3.11+** and **Git** (`git --version`) on `PATH`.
- *Total War: WARHAMMER III* installed via Steam (auto-detected; falls back to `./updated_packs` if not installed).

### Installation
```powershell
git clone https://github.com/victor9205/TTW3_Mod_Updater.git
cd TTW3_Mod_Updater

python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### Launch Desktop GUI
```powershell
.\.venv\Scripts\python.exe main.py
```
1. Click **"Download Official Schema"** (top-right) to fetch the latest `schema_wh3.ron` from [`Frodo45127/rpfm-schemas`](https://github.com/Frodo45127/rpfm-schemas).
2. Filter to **`All Mods`** (or **`Pending`** for newly subscribed mods) and click **"Batch Update Filtered"**.
3. In your mod manager (`wh3mm` / CA Launcher), enable `<mod_name>_UPDATED` and disable the original outdated Workshop copy.

### Headless CLI Usage
```powershell
# Safe non-destructive scan sorted by DB table count
.\.venv\Scripts\python.exe main.py --headless --scan-only --sort-by contents --desc

# Download latest schema_wh3.ron and batch-update all Workshop mods
.\.venv\Scripts\python.exe main.py --headless --fetch-schema

# Update specific Workshop Mod IDs only
.\.venv\Scripts\python.exe main.py --headless --mod-id 2790061057 3052191996

# Roll back a mod to its untouched baseline and redeploy
.\.venv\Scripts\python.exe main.py --headless --rollback 3052191996 --target baseline
```

### Run Automated Tests
```powershell
.\.venv\Scripts\pytest.exe -v
```

---

## Documentation

- **[User Manual](docs/USER_MANUAL.md)** — Direct quick-start guide followed by a complete didactic walkthrough of every screen, status badge, log message, and FAQ.
- **[Technical Documentation](docs/TECHNICAL_DOCUMENTATION.md)** — Objective-oriented architectural guide covering `PFH5` / binary `db` layouts, `VanillaGameDBIndex`, per-mod Git vaults, and concurrency design.
- **[Changelog](CHANGELOG.md)** — Release history.

## License

Licensed under the [Apache License, Version 2.0](LICENSE) (see [NOTICE](NOTICE) for attribution requirements).
