# Changelog

All notable changes to **TTW3 Mod Updater** are documented in this file.

## [1.0.0] - 2026-12-18

### Added
- **Binary `PFH5` Engine (`core/pack_parser.py`):** Recursive Workshop `.pack` discovery, Category A/B/C classification, Zstandard/LZ4/LZMA1 payload codec, O(1) in-place header normalization for multi-GB asset packs, 4 MiB streaming archive rebuilds, and strict Steam Workshop write-protection guardrails.
- **Compact Per-Mod Git Vault (`core/git_manager.py`):** Isolated Git repositories per Steam Workshop Mod ID (`./mod_git_vault/<WORKSHOP_MOD_ID>/`) with clean 2-commit tree recreation (`baseline` -> `updated`) on Batch Update, automatic stale `.git/*.lock` cleanup, diffable `manifest.json` snapshots, Commit 3 preservation for Manual Review resolutions, and one-click Rollback.
- **RPFM Schema & Live `db.pack` Migrator (`core/schema_migrator.py`):** Recursive-descent `schema_wh3.ron` parser, `VanillaGameDBIndex` anchoring target table versions directly to the installed game's `db.pack`, automatic pruning of rows referencing deleted vanilla CA foreign keys (`wh_*`/`wh2_*`/`wh3_*`), and optional `rpfm_cli.exe` TSV round-trip support.
- **Updated Mod Identification (`core/mod_identity.py`):** Idempotent `<original_name>_UPDATED.pack` naming, dynamic Windows PE version detection from `Warhammer3.exe` (`UPDATED_<GAME_VERSION>`), and lossless bottom yellow thumbnail banners (`<original_name>_UPDATED.png`) preserving original artwork, dimensions, and aspect ratio.
- **Desktop GUI & Headless CLI (`main.py`, `core/manual_resolver.py`, `core/reporter.py`):**
  - `CustomTkinter` desktop interface with Excel/Google Sheets-style clickable column sorting (`▲`/`▼`), `Pending` status filter, and live KPI counters.
  - Interactive status dialogs: **`Updated ↗`** Changes Resume (with `manifest.json` Git diff), **`Manual Review ⚙`** Resolution Choices, and **`Complex Review & LLM Prompt Assistant`** with direct TSV paste-back compilation.
  - Full `--headless` CLI support plus `migration_report.json` and `migration_report.md` audit reports.
- **Documentation & Automated Tests:** `docs/USER_MANUAL.md`, `docs/TECHNICAL_DOCUMENTATION.md`, Apache-2.0 `LICENSE` + `NOTICE`, and 11 isolated `pytest` unit/integration tests.
