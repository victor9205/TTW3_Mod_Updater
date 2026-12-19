# Technical Documentation — TTW3 Mod Updater & Per-Mod Git Vault

> **Scope & Philosophy:** This document explains the internal structure, binary protocols, data flow, and engineering rationale of the **Total War: WARHAMMER III Mod Updater**. Every architectural component is organized around **explicit engineering objectives**—showing **what** goal it solves, **how** it works down to the byte and Git plumbing level, and **why** it was designed that way instead of simpler (but fragile) alternatives.

---

## Table of Contents

1. [System Objectives Matrix](#1-system-objectives-matrix)
2. [High-Level Architecture & Execution Pipeline](#2-high-level-architecture--execution-pipeline)
3. [Project Structure & Module Boundaries](#3-project-structure--module-boundaries)
4. [Objective 1: Zero Steam Workshop Corruption & Load-Order Priority](#4-objective-1-zero-steam-workshop-corruption--load-order-priority)
5. [Objective 2: Streaming `PFH5` Binary Parsing & O(1) Header Normalization](#5-objective-2-streaming-pfh5-binary-parsing--o1-header-normalization)
6. [Objective 3: Isolated Per-Mod Git Vault, Upstream Sync & Diffable Binary Auditing](#6-objective-3-isolated-per-mod-git-vault-upstream-sync--diffable-binary-auditing)
7. [Objective 4: Self-Contained RPFM Schema (`schema_wh3.ron`) & Binary `db` Migration](#7-objective-4-self-contained-rpfm-schema-schema_wh3ron--binary-db-migration)
8. [Objective 5: Thread-Safe Dual UX (GUI + Headless CLI) & Audit Reporting](#8-objective-5-thread-safe-dual-ux-gui--headless-cli--audit-reporting)
9. [Testing Strategy & Verification Invariants](#9-testing-strategy--verification-invariants)

---

## 1. System Objectives Matrix

Legacy *Total War: WARHAMMER III* (TTW3) mods break across game patches for two distinct reasons:
1. **Launcher / Header Rejection:** The `PFH5` archive header carries an old Unix timestamp or an improper pack type (`Boot` / `Release` / `Patch`), causing the Mod Manager to flag the mod as *Outdated* or load it in the wrong phase.
2. **Binary Database (`db/*_tables/*`) Schema Drift:** Creative Assembly adds, removes, or retypes columns in binary database tables across patches. Because Total War binary `db` tables are **unaligned, unindexed sequential byte streams** without embedded column names, a single missing column shifts every subsequent byte in the file and crashes the game on boot.

To solve both problems safely across dozens or hundreds of mods, the software is engineered around five non-negotiable objectives:

| ID | Engineering Objective | Primary Module | Success Criterion |
| :--- | :--- | :--- | :--- |
| **OBJ-1** | **Non-Destructive Workshop Isolation** | [core/pack_parser.py](file:///h:/Tools/TTW3_Mod_Updater/core/pack_parser.py) | Never write a single byte inside `steamapps/workshop/content/1142710`; deploy atomically to `Total War WARHAMMER III/data` as `@updated_<name>.pack`. |
| **OBJ-2** | **Constant-Memory Binary `PFH5` Handling** | [core/pack_parser.py](file:///h:/Tools/TTW3_Mod_Updater/core/pack_parser.py) | Parse, normalize, and rebuild `.pack` archives up to **3+ GB** using `< 15 MB` RAM via O(1) header seeks and 4 MiB chunked streaming. |
| **OBJ-3** | **Auditable Per-Mod Version Control & Instant Rollback** | [core/git_manager.py](file:///h:/Tools/TTW3_Mod_Updater/core/git_manager.py) | Give every `<WORKSHOP_MOD_ID>` an isolated Git repository with baseline snapshots, upstream author merge handling, human-diffable JSON manifests, and 1-click rollback. |
| **OBJ-4** | **Deterministic `db` Table Schema Migration** | [core/schema_migrator.py](file:///h:/Tools/TTW3_Mod_Updater/core/schema_migrator.py) | Upgrade legacy binary `db/*_tables/*` payloads to the latest `schema_wh3.ron` definition (via `rpfm_cli` or the built-in RON/binary codec) and flag unsafe primary-key mutations for human review. |
| **OBJ-5** | **Responsive Dual Interface & Traceable Auditing** | [main.py](file:///h:/Tools/TTW3_Mod_Updater/main.py), [core/reporter.py](file:///h:/Tools/TTW3_Mod_Updater/core/reporter.py) | Share a single orchestrator across a non-blocking `CustomTkinter` desktop GUI and a scriptable `--headless` CLI, producing structured JSON and Markdown audit reports. |

---

## 2. High-Level Architecture & Execution Pipeline

### Layered Component Diagram

```mermaid
flowchart TD
    subgraph Presentation["Presentation Layer (main.py)"]
        GUI["CustomTkinter Desktop GUI\n(ModUpdaterApp + RollbackDialog)"]
        CLI["Headless CLI Runner\n(argparse + console formatter)"]
    end

    subgraph Orchestration["Application Layer (main.py)"]
        ORCH["BatchUpdateOrchestrator\n(Per-Mod Transactional Pipeline)"]
    end

    subgraph Domain["Core Domain Engines (core/)"]
        PARSER["core/pack_parser.py\nPFH5 Reader, Zstd/LZ4/LZMA Codec,\nStreaming Rebuilder & Safe Deployer"]
        GIT["core/git_manager.py\nModGitManager\nIsolated Git Vaults, Upstream Sync & Rollback"]
        MIGRATOR["core/schema_migrator.py\nSchemaMigrator + RonSchemaDatabase\nrpfm_cli Wrapper & Binary DB Codec"]
        REPORTER["core/reporter.py\nMigrationReporter\nJSON & Markdown Audit Generator"]
    end

    subgraph Storage["External Filesystem Boundaries"]
        WS[("Steam Workshop (READ-ONLY)\n.../workshop/content/1142710/<ID>/*.pack")]
        VAULT[("Per-Mod Git Vault (READ/WRITE)\n./mod_git_vault/<ID>/.git + *.pack + manifest.json")]
        SCHEMA[("RPFM Schema\n./schemas/schema_wh3.ron")]
        GAMEDATA[("TTW3 Game Data (ATOMIC WRITE)\n.../Total War WARHAMMER III/data/@updated_*.pack")]
    end

    GUI -->|"Queue + Worker Thread"| ORCH
    CLI -->|"Direct Call"| ORCH
    ORCH --> PARSER
    ORCH --> GIT
    ORCH --> MIGRATOR
    ORCH --> REPORTER

    WS -.->|"Read-Only Scan & Copy"| PARSER
    WS -.->|"Baseline / Upstream Copy"| GIT
    GIT <--> VAULT
    SCHEMA --> MIGRATOR
    MIGRATOR <--> VAULT
    PARSER -->|"Atomic Temp -> Rename"| GAMEDATA
```

### End-to-End Batch Pipeline Sequence

```mermaid
sequenceDiagram
    participant User as User (GUI / CLI)
    participant Orch as BatchUpdateOrchestrator
    participant Parser as pack_parser.py
    participant Git as git_manager.py
    participant Mig as schema_migrator.py
    participant Rep as reporter.py

    User->>Orch: Start Batch Update
    Orch->>Parser: discover_workshop_packs(workshop_dir)
    Parser-->>Orch: PackInspectionResult[] (Category A / B / C)

    loop For each Workshop Mod ID
        alt Category C (Corrupted / Non-PFH5)
            Orch->>Orch: Log Error & Skip (Vault untouched)
        else Category A or B (Valid PFH5)
            Orch->>Git: ensure_baseline_or_sync_upstream(mod_id, workshop_packs)
            Note over Git: First run: git init + baseline commit<br/>Changed Workshop hash: commit to workshop-upstream -> merge to main
            Git-->>Orch: vault_repo_dir, pre_git_status

            loop For each .pack in mod
                Orch->>Mig: migrate_pack(vault_pack_path)
                alt Category A (No DB tables)
                    Mig->>Parser: normalize_pfh5_header_in_place() [O(1) 28B seek]
                else Category B (Has db/*_tables/*)
                    Mig->>Mig: Decode legacy DB -> Inject schema_wh3.ron defaults -> Re-encode
                    Mig->>Parser: rebuild_pfh5_pack() [4 MiB chunked stream]
                end
                Mig-->>Orch: PackMigrationOutcome
            end

            Orch->>Git: commit_migrated_mod(mod_id)
            Note over Git: Update manifest.json -> git commit on main -> tag vYYYYMMDD-HHMMSS
            Orch->>Parser: deploy_pack_to_game_data() -> @updated_<name>.pack
        end
    end

    Orch->>Rep: generate_reports(records)
    Rep-->>User: migration_report.json + migration_report.md
```

---

## 3. Project Structure & Module Boundaries

```text
TTW3_Mod_Updater/
├── main.py                       # Entry point: CLI parser, CustomTkinter GUI, BatchUpdateOrchestrator
├── core/
│   ├── __init__.py               # Package version marker
│   ├── pack_parser.py            # PFH5 binary format reader/writer, compression codecs, deployment guardrails
│   ├── git_manager.py            # Subprocess Git wrapper for per-mod repos, branches, tags, manifests, rollbacks
│   ├── schema_migrator.py        # Recursive-descent RON parser, binary DB row codec, rpfm_cli TSV bridge
│   ├── manual_resolver.py        # Interactive Manual Review resolution strategies, TSV compiler & LLM prompt builder
│   └── reporter.py               # Structured status enums, JSON state hydration, JSON & Markdown report writers
├── schemas/
│   └── schema_wh3.ron            # Official RPFM Warhammer III schema definitions (1,745 table types)
├── mod_git_vault/                # Runtime vault: one independent Git repository per <WORKSHOP_MOD_ID>
├── tests/
│   └── test_mod_updater.py       # Isolated pytest unit & integration tests (PFH5, RON, DB codec, Git, CLI)
├── docs/
│   ├── TECHNICAL_DOCUMENTATION.md
│   └── USER_MANUAL.md
├── pytest.ini
├── requirements.txt
└── README.md
```

### Why Strict Domain Separation Matters Here
- `core/pack_parser.py` knows **nothing** about Git or RPFM schemas; it deals purely with `PFH5` container bytes, compression frames, and filesystem safety guardrails.
- `core/git_manager.py` knows **nothing** about schema migration rules; it treats `.pack` archives as versioned artifacts paired with a deterministic `manifest.json` snapshot.
- `core/schema_migrator.py` knows **nothing** about Git or Steam Workshop folders; it operates strictly on a single vault `.pack` file and a `RonSchemaDatabase`.
- `main.py` (`BatchUpdateOrchestrator`) is the **only** coordinator that wires those engines together—meaning the GUI and `--headless` CLI cannot drift in behavior because both call the exact same orchestrator methods.

---

## 4. Objective 1: Zero Steam Workshop Corruption & Load-Order Priority

### Problem Context
Steam periodically hashes every file inside `H:\SteamLibrary\steamapps\workshop\content\1142710\<MOD_ID>\`. If an external tool edits a `.pack` file directly in the Workshop folder:
1. Steam flags the Workshop item as corrupted and silently overwrites your migrated `.pack` with the broken legacy file on next game launch.
2. Worse, while Steam re-verifies multi-gigabyte mods, the game launcher locks up in download loops.

### How It Works
1. **Read-Only Source Policy:** `discover_workshop_packs()` and `ensure_baseline_or_sync_upstream()` only open Workshop files with `"rb"` or copy them *out* via `shutil.copy2()` into `./mod_git_vault/<WORKSHOP_MOD_ID>/`.
2. **Hard Path Guardrails (`deploy_pack_to_game_data`):** Before writing any deployed `.pack`, the function resolves real paths and enforces two independent checks:
   - Calls `target_dir.relative_to(workshop_dir)`—raising `PermissionError` if `target_dir` is inside the configured Workshop tree.
   - Rejects any path string containing `/workshop/content/1142710` regardless of drive letter or symlinks.
3. **Load-Order Prefix (`@updated_<original_name>.pack`):** Deployed files are written into `Total War WARHAMMER III\data` prefixed with `@updated_`.
4. **Atomic Temp-to-Target Swap:** Deployment writes to a hidden sibling file (`.deploy_tmp_XXXX.pack`) in the `data` folder first, then executes `os.replace(tmp_path, dest_path)`.

### Why It Works That Way
- **Why `@updated_`?** Creative Assembly's engine loads `Mod`-type `.pack` files in **ASCII lexicographical order** (`!` = `0x21`, `@` = `0x40`, `A–Z` = `0x41–0x5A`, `_` = `0x5F`, `a–z` = `0x61–0x7A`). Prefixing with `@updated_` places the migrated pack ahead of standard `a–z` packs in priority/visibility, clearly distinguishes tool-managed packs from vanilla CA packs (`anim.pack`, `db.pack`, `data.pack`), and lets the user spot or delete updated copies at a glance.
- **Why `os.replace` on a sibling temp file?** On NTFS, `os.replace` within the same directory/volume is an **atomic metadata rename**. Even if power fails mid-copy on a 2 GB asset pack, the TTW3 Mod Manager never sees a half-written `@updated_*.pack`.

---

## 5. Objective 2: Streaming `PFH5` Binary Parsing & O(1) Header Normalization

### Binary Anatomy of a `PFH5` Archive
All numeric values in `PFH5` are **Little-Endian (`<`)**:

```text
+-----------------------------------------------------------------------+
| 0x00..0x04  Magic Signature: b"PFH5" (4 bytes)                        |
| 0x04..0x08  byte_mask (u32):                                          |
|               bits 0..3 (0x0F) = PackType (0=Boot,1=Release,2=Patch,  |
|                                            3=Mod, 4=Movie)            |
|               bit 4     (0x10) = HAS_BIG_HEADER (+24B at 0x1C..0x34)  |
|               bit 5     (0x20) = HAS_ENCRYPTED_INDEX                  |
|               bit 6     (0x40) = HAS_INDEX_WITH_TIMESTAMPS            |
|               bit 7     (0x80) = HAS_ENCRYPTED_DATA                   |
| 0x08..0x0C  ref_file_count (u32)        — dependent sub-pack count    |
| 0x0C..0x10  pack_file_index_size (u32)  — byte size of dep-pack list  |
| 0x10..0x14  packed_file_count (u32)     — internal file count         |
| 0x14..0x18  packed_file_index_size (u32)— byte size of file directory |
| 0x18..0x1C  header_timestamp (u32)      — Unix epoch timestamp        |
| [Optional 24 bytes if HAS_BIG_HEADER (0x10) is set]                   |
+-----------------------------------------------------------------------+
| Dependent Pack Index (`pack_file_index_size` bytes):                  |
|   NUL-terminated UTF-8 pack names                                     |
+-----------------------------------------------------------------------+
| PackedFile Directory Index (`packed_file_index_size` bytes):          |
|   Repeated `packed_file_count` times:                                 |
|     - size: u32 (stored byte length in Payload section)               |
|     - [entry_timestamp: u32 ONLY IF bit 0x40 is set]                  |
|     - is_compressed: u8 (0x00 = raw, 0x01 = compressed)               |
|     - raw_path: UTF-8 string terminated by 0x00 (uses `\`)            |
+-----------------------------------------------------------------------+
| Sequential File Payloads (concatenated tightly with zero padding)     |
+-----------------------------------------------------------------------+
```

### Payload Compression Framing
When `is_compressed == 1` in a `PFH5` directory entry, Creative Assembly prepends a **4-byte `u32` uncompressed byte count** before the compressed frame:
- **Warhammer III Standard (Zstandard):** `[u32 uncompressed_size] + [28 B5 2F FD ... Zstd frame]`
- **LZ4 Variant:** `[u32 uncompressed_size] + [04 22 4D 18 ... LZ4 frame]`
- **Legacy LZMA1 Variant:** `[u32 uncompressed_size] + [5-byte LZMA props] + [raw LZMA1 stream]` (reconstructed in `decompress_pfh5_payload` into a 13-byte `LZMA_ALONE` header `[5B props][u64 size]`).

### How Classification & Rebuilding Work
1. **Category Classification (`parse_pack_file`):**
   - **Category C (`Corrupted / Non-PFH5`):** File `< 28` bytes, magic `!= b"PFH5"`, encrypted bitflags (`0x20` or `0x80`) set, index bounds exceeding physical file size, or truncated payload section.
   - **Category B (`Database Mods`):** Valid `PFH5` containing at least one entry matching `db/*_tables/*` (excluding non-binary helper files like `.xml`, `.tsv`, `.lua`, `.png`).
   - **Category A (`Pure Assets / Lua / Movies`):** Valid `PFH5` with zero binary database tables.
2. **O(1) In-Place Header Patching (`normalize_pfh5_header_in_place`):**
   - Used for all **Category A** mods (and Category B mods whose tables already match the latest schema).
   - Opens the vault `.pack` in `"r+b"` mode, seeks directly to offset `0x04` (`byte_mask`) and `0x18` (`timestamp`), writes 8 bytes total, and flushes.
3. **4 MiB Streaming Rebuild (`rebuild_pfh5_pack`):**
   - Used when one or more `db/*_tables/*` payloads change size after schema migration.
   - Recomputes the `PackedFile` directory index (since subsequent file offsets shift when any DB payload grows or shrinks), writes the new header + index to a temporary file, writes the newly encoded DB payloads from memory, and streams all unchanged audio/texture/model payloads directly from the source `.pack` in `4 MiB` (`STREAM_CHUNK_SIZE`) buffers.

### Why It Works That Way
- **Why two update paths (In-Place vs Streaming Rebuild)?** Asset packs such as unit reskins or audio overhauls routinely exceed **2 GB**. Rewriting 2 GB of disk blocks just to refresh a 4-byte timestamp would waste minutes of SSD write endurance across a 70-mod load order. Seeking to `0x04` and `0x18` takes **under 1 millisecond**.
- **Why preserve `(byte_mask & ~0x0F)` and `PackType.MOVIE (4)`?**
  - Masking `new_byte_mask = (byte_mask & ~0x0F) | target_type` guarantees we never accidentally wipe `HAS_BIG_HEADER (0x10)` or `HAS_INDEX_TIMESTAMPS (0x40)`—which would corrupt every payload offset in the file!
  - `Movie (4)` packs (e.g., custom `.ca_vp8` startup videos or audio replacement packs that intentionally rely on `Movie` always-load behavior) must remain `4`, whereas legacy `Boot (0)`, `Release (1)`, or `Patch (2)` mods must become `Mod (3)` so theMod Manager can toggle them cleanly without overriding core engine boot archives.

---

## 6. Objective 3: Isolated Per-Mod Git Vault, Upstream Sync & Diffable Binary Auditing

### Problem Context
Modders and players face three painful failure modes when batch-updating mods:
1. **No Undo Button:** Traditional pack updaters overwrite files destructively; if a migrated mod causes a script or campaign bug, there is no clean copy left to restore.
2. **Opaque Binary Changes:** `.pack` files are binary archives—standard tools cannot tell you *which* table changed from schema `v11` to `v13` last month.
3. **Upstream Author Collisions:** If a Workshop author pushes a partial update weeks later, naively overwriting or merging binary `.pack` files in Git causes unresolvable binary merge conflicts.

### How `ModGitManager` (`core/git_manager.py`) Works

#### 1. One Isolated Git Repository per `<WORKSHOP_MOD_ID>`
Each mod lives at `./mod_git_vault/<WORKSHOP_MOD_ID>/` containing:
- `<mod_name>.pack` — The active binary packfile.
- `manifest.json` — Deterministic UTF-8 JSON index of pack header fields, file counts, and per-DB-table `schema_version`, `row_count`, `guid`, and `sha256`.
- `.upstream_hashes.json` — Tracks the exact SHA-256 of the last Workshop `.pack` imported from Steam.
- `.gitattributes` & `.gitignore` — Repository hygiene rules.

#### 2. Branch Topology & Upstream Author Sync

```mermaid
gitGraph
    commit id: "chore(baseline): import original [hash:a1b2]"
    branch workshop-upstream
    checkout main
    commit id: "feat(migrate): update to TTW3 schema" tag: "v20261127-172000"
    checkout workshop-upstream
    commit id: "chore(upstream): author updated pack [hash:f9e8]"
    checkout main
    merge workshop-upstream id: "chore(sync): merge upstream (--theirs)"
    commit id: "feat(migrate): re-migrate new upstream" tag: "v20261205-093012"
```

1. **First Run (`ensure_baseline_or_sync_upstream`):**
   - Runs `git init -b main`, sets local `user.name` / `user.email`, sets `core.autocrlf = false` and `gc.auto = 0`.
   - Copies the untouched Workshop `.pack`, writes `manifest.json` and `.upstream_hashes.json`, commits `chore(baseline): import original workshop pack [hash:<sha256>]`, and creates branch `workshop-upstream` at that baseline commit.
2. **Subsequent Run — Unchanged Workshop File:**
   - Compares live Workshop `.pack` SHA-256 against `.upstream_hashes.json` on `workshop-upstream`. If identical, no redundant baseline/upstream commit is created.
3. **Subsequent Run — Workshop Author Pushed an Update:**
   - Checks out `workshop-upstream`, copies the newly updated Steam Workshop `.pack`, updates `manifest.json` and `.upstream_hashes.json`, and commits `chore(upstream): import updated workshop pack [hash:<sha256>]`.
   - Checks out `main` and merges `workshop-upstream`. If Git halts on a binary `.pack` conflict, `ModGitManager` automatically executes `git checkout --theirs -- .`, stages, and completes the merge commit before running the fresh schema migration on `main`.
4. **Post-Migration Commit & Tag (`commit_migrated_mod`):**
   - Regenerates `manifest.json`, checks `git status --porcelain` (skipping empty commits if nothing changed), commits `feat(migrate): update pack to TTW3 target schema [<YYYY-MM-DD>]`, and creates lightweight tag `v<YYYYMMDD-HHMMSS>`.
5. **One-Click Rollback (`rollback_mod`):**
   - Resolves `"baseline"` (`git rev-list --max-parents=0 HEAD`), `"previous"` (`HEAD~1`), or an explicit tag/SHA, performs a clean `git reset --hard` + `git checkout -f <resolved_ref>`, and redeploys the restored `.pack` to the game `data` directory.

### Why It Works That Way
- **Why Per-Mod Repos Instead of One Giant Monorepo?** A 73-mod load order easily totals **15–40 GB** of `.pack` files. Putting 40 GB of binaries into one Git repository makes `git status` sluggish, prevents deleting a single retired mod's history cleanly, and tangles commit logs across unrelated mods. With isolated per-mod repos, rolling back Mod `2790061057` never touches Mod `2853239091`, and deleting an unsubscribed mod's history is just deleting one folder.
- **Why `*.pack binary -delta -merge` and `gc.auto = 0`?** `.pack` payloads are *already* Zstandard-compressed. Letting Git run sliding-window delta compression across multi-hundred-MB compressed binaries burns huge CPU time and RAM for ~0% space savings. Disabling `-delta` and `gc.auto` makes binary Git commits nearly as fast as a raw file copy.
- **Why Explicit `git checkout --theirs` During Merge?** A subtle Git pitfall: `git merge -X theirs` **only auto-resolves text hunks**—Git still aborts with an unmerged conflict when a binary file (`*.pack`) diverged on both branches! Handling binary conflict resolution explicitly in `ModGitManager` guarantees unattended batch updates never stall mid-merge.
- **Why `manifest.json`?** Because `.pack` is binary, `git diff HEAD~1 HEAD -- manifest.json` gives modders instant plain-text visibility into every single table version bump, row count, header timestamp, and payload hash change between patches.

---

## 7. Objective 4: Self-Contained RPFM Schema (`schema_wh3.ron`) & Binary `db` Migration

### Binary Anatomy of a Total War `db/*_tables/*` Subfile
Inside a `.pack` archive, each database table (once decompressed if `is_compressed == 1`) is a header-prefixed stream of packed rows with **zero field delimiters and zero column names**:

```text
+-----------------------------------------------------------------------+
| [Optional] GUID Marker: FD FE FC FF                                   |
|            char_len: u16 LE (typically 36)                            |
|            guid_str: UTF-16LE bytes (char_len * 2 bytes)              |
+-----------------------------------------------------------------------+
| [Optional] Version Marker: FC FD FE FF                                |
|            schema_version: i32 LE (if marker absent, version == 0!)   |
+-----------------------------------------------------------------------+
| mystery_byte: u8 (standard CA value: 0x01)                            |
| row_count:    u32 LE                                                  |
+-----------------------------------------------------------------------+
| Row 0..Row (row_count - 1):                                           |
|   Fields serialized strictly in `schema_wh3.ron` definition order:    |
|     - Boolean          : u8 (0x00 / 0x01)                             |
|     - I16 / I32 / I64  : <h / <i / <q                                 |
|     - F32 / F64        : <f / <d                                      |
|     - ColourRGB        : <I (4-byte packed RGB/ARGB integer)          |
|     - StringU8         : <H byte_len + UTF-8 bytes                    |
|     - StringU16        : <H char_len + UTF-16LE bytes (char_len * 2)  |
|     - OptionalStringU8 : u8 flag (0x00 = None; 0x01 = StringU8)       |
|     - OptionalI32/etc. : u8 flag (0x00 = None; 0x01 = <i/<h/<q)       |
|     - SequenceU16/U32  : <H / <I count + nested sub-rows              |
+-----------------------------------------------------------------------+
```

> **Critical Binary Nuance (`StringU8`):** Despite the name `StringU8` in RPFM schemas, its length prefix is a **16-bit unsigned integer (`u16`, 2 bytes)**—`"U8"` refers to **UTF-8 code units** (as opposed to `StringU16`, which uses UTF-16LE code units). Misreading `StringU8` with a 1-byte length prefix corrupts every table immediately.

### How `SchemaMigrator` (`core/schema_migrator.py`) Works

1. **Recursive-Descent RON Parser (`_RonParser` & `RonSchemaDatabase`):**
   - Parses RPFM's Rusty Object Notation (`schema_wh3.ron`—11.2 MB, `1,745` Warhammer III table definitions) into `TableDefinition` and `SchemaField` objects in ~3 seconds.
   - Handles RON comments (`//`, `/* */`), `#![enable(...)]` attributes, raw strings (`r#"..."#`), `Some(...)`/`None` options, tuples, maps, and recursive `SequenceU32(...)` sub-table schemas.
   - Ignores RPFM's 2-byte `{}` stub files in `config/table_patches/schema_wh3.ron` via `MIN_VALID_SCHEMA_BYTES = 256`.

2. **Dual-Engine Migration Path:**
   - **`rpfm_cli` TSV Bridge (Optional):** When legacy `rpfm_cli.exe` (v4.x) is installed and configured, `_try_rpfm_cli_tsv_migration()` extracts outdated tables to `.tsv`, upgrades the `#table;version;path` header and column list via `_upgrade_rpfm_tsv_file()`, and re-imports them.
   - **Native Python PFH5 + RON Binary Codec (Always Available):** Anchors every table's target version to `VanillaGameDBIndex` (`Total War WARHAMMER III/data/db.pack`) so historical higher-numbered definitions retained inside `schema_wh3.ron` (such as legacy `main_units_tables v36` vs. active Warhammer III `v7`, or `agent_subtypes_tables v19` vs. `v3`) are never mistakenly selected. Decodes each legacy `db/*_tables/*` binary stream using `schema_db.get_version(table_type, old_version)`, verifies zero trailing unparsed bytes (`offset == total`), transforms every row to the installed game's exact `TableDefinition`, validates `wh_*`/`wh2_*`/`wh3_*` foreign-key references against `db.pack` and **automatically prunes rows that reference deleted vanilla keys** (recorded in the table's audit note, never sent to Manual Review), and re-serializes to exact Creative Assembly binary layout (`encode_binary_db_table`).

3. **Column Migration & Safety Rules (`migrate_table_rows`):**
   - **Preserved Columns:** Values whose `field.name` exists in both `v_old` and `v_latest` are carried across (with safe type coercion if CA widened e.g. `I32 -> F32` or `StringU8 -> OptionalStringU8`).
   - **Newly Added Columns:** Populated automatically using `field.default_value` from `schema_wh3.ron`, falling back to deterministic zero/empty defaults (`False`, `0`, `0.0`, `""`, `None`, `[]`).
   - **Removed Non-Key Columns:** Cleanly dropped from the serialized output.
   - **Manual Review Safety Triggers:** A table is flagged as `MigrationStatus.MANUAL_REVIEW` when:
     1. A **primary key (`is_key: true`)** column from `v_old` was removed in `v_latest`.
     2. A **new primary key** column with no schema default was added to a multi-row table (which could cause duplicate composite keys).
     3. The table type is a custom/unregistered table absent from `schema_wh3.ron` (left untouched rather than guessing its layout).
     4. `old_version` is missing from `schema_wh3.ron` or binary decoding fails integrity validation.

### Why It Works That Way
- **Why Build a Native RON + Binary DB Engine in Addition to `rpfm_cli`?** Starting in **RPFM v5.0**, the standalone `rpfm_cli.exe` binary was officially deprecated and removed in favor of `rpfm_server`. If this tool relied exclusively on shelling out to `rpfm_cli.exe`, users with modern RPFM installations (or fresh Windows setups) could not migrate Category B database mods at all. By implementing the exact `rpfm_lib` binary codec natively in Python—while still supporting `rpfm_cli.exe` when present—the tool works **100% standalone out of the box**.
- **Why Enforce `offset == total` on Decode?** Because binary DB tables have no row markers, if a modder packed a corrupted table or mismatched version tag, partial decoding might produce garbage values. Checking that the decoder consumed the *exact* byte length of the payload before re-encoding guarantees zero silent data corruption.

---

## 8. Objective 5: Thread-Safe Dual UX (GUI + Headless CLI) & Audit Reporting

### Problem Context
Scanning and migrating 70+ mods performs heavy disk I/O, SHA-256 hashing, Git subprocess calls, and Zstandard compression. Running that work on the GUI thread freezes the Windows window ("Not Responding"), while updating `CustomTkinter` widgets directly from a background thread causes random Tcl/Tk memory access crashes.

### How It Works
1. **Queue-Driven Asynchronous UI (`ModUpdaterApp` in `main.py`):**
   - Long-running tasks (`start_scan`, `start_batch_update`, `start_fetch_schema`, `_execute_rollback`) spawn a daemon `threading.Thread`.
   - Worker threads **never** touch Tk widgets; they push typed event tuples (`("scan_done", ...)`, `("row_progress", ...)`, `("log", ...)`, `("batch_done", ...)`) onto `self._ui_queue` (`queue.Queue`).
   - On the main Tk loop, `_poll_ui_queue()` drains the queue every `80 ms` via `self.after(80, ...)` and updates individual row widgets in O(1) via `self._row_widgets[(mod_id, pack_filename)]` without redrawing the entire scrollable table.
2. **Cooperative Transactional Cancellation (`_cancel_event`):**
   - Clicking **Stop** sets `threading.Event`. `BatchUpdateOrchestrator` checks `cancel_event.is_set()` **between mods**, ensuring the currently active mod finishes its Git commit and deployment cleanly before halting.
3. **Dual-Format Audit Reporting & Session Hydration (`core/reporter.py`):**
   - Every batch run writes both `migration_report.json` (machine-readable for CI scripts or external tooling) and `migration_report.md` (human-readable Markdown summary with a dedicated **"Database Tables Requiring Manual Review"** table).
   - On GUI startup/scan, `MigrationReporter.load_records_map()` hydrates previously persisted `ModMigrationRecord` objects from `migration_report.json` (verified against active Git vaults), keeping status pills clickable across application restarts.
4. **Spreadsheet-Style Multi-Type Column Sorting (`sort_mod_rows` in `main.py`):**
   - Clicking any column header toggles Ascending (`▲`) / Descending (`▼`) ordering using domain-aware comparators: integer ordering on `Workshop Mod ID` and `Commits`, hierarchical tuple ordering `(db_count, lua_count, loc_count, asset_count)` on `Internal Contents`, case-insensitive natural ordering on filenames/statuses, and **blank-last partitioning** on `Git Commit / Tag` so uninitialized `—` rows never float above active commits on descending sorts.
5. **Interactive Status Inspection & Two-Tier Manual Review + LLM Workflow (`core/manual_resolver.py` & `main.py`):**
   - **`UpdatedSummaryDialog` (`Updated ↗`):** Renders header epoch diffs, KPI counters, per-table added/removed column lists, and live `git diff` output on `manifest.json`.
   - **`ManualReviewResolverDialog` (`Manual Review ⚙` — Tier 1):** Maps each flagged `TableMigrationNote` via `analyze_manual_review_table()` to deterministic binary strategies (`AUTO_UNIQUE_KEYS`, `DEDUPLICATE_KEYS`, `KEEP_AS_IS`, `PRUNE_TABLE`) executed transactionally via `apply_manual_resolutions()` (rebuilding/pruning the PFH5 archive, committing + tagging in Git, and redeploying `@updated_*.pack`).
   - **`ComplexReviewLLMDialog` (Tier 2 Escalation):** Generates a didactic root-cause breakdown alongside a schema-grounded LLM prompt embedding both `v_old` and `v_target` `schema_wh3.ron` column/key/reference tables and decoded mod rows in RPFM `.tsv` format—paired with `parse_rpfm_tsv_to_rows()` so an LLM's corrected `.tsv` response (even wrapped in Markdown code fences) compiles straight back into binary `db` format in one click.

### Why It Works That Way
- **Why O(1) Row Widget Caching Instead of Rebuilding the Table on Progress?** Rebuilding 75+ `CustomTkinter` row frames on every single mod completion causes visible flicker and scroll-position resets. Mutating only `status_lbl`, `commit_lbl`, `commits_lbl`, and `rb_btn` keeps scrolling smooth at 60 FPS during live batch migrations.
- **Why Stop at Mod Boundaries?** Aborting `git commit` or `.pack` rebuilding mid-flight via thread termination could leave `.git/index.lock` behind. Cooperative cancellation at mod boundaries guarantees every vault repository is always left in a valid Git state.

---

## 9. Testing Strategy & Verification Invariants

All automated tests live in [tests/test_mod_updater.py](file:///h:/Tools/TTW3_Mod_Updater/tests/test_mod_updater.py) and execute strictly inside ephemeral `pytest` `tmp_path` sandboxes:

1. **`test_pfh5_classification_and_header_normalization`:** Verifies Category A / C classification, Zstd compressed UI payloads, `Boot (0) -> Mod (3)` header conversion, and strict preservation of `Movie (4)`.
2. **`test_workshop_deployment_guardrail`:** Verifies `PermissionError` is raised if deployment ever targets a Steam Workshop path, and confirms `@updated_` filename prefixing.
3. **`test_category_b_schema_migration_git_upstream_and_rollback`:** Full lifecycle integration test covering Zstandard-compressed `v1 -> v3` DB migration (`StringU8`, `I32`, `F32`, `Boolean`, `OptionalStringU8`, `ColourRGB`), `manifest.json` Git diff inspection, simulated Steam Workshop author update (`workshop-upstream -> main` binary merge), and `--headless --rollback` verifying byte-for-byte restoration of the original `.pack`.
4. **`test_manual_review_flagged_on_destructive_primary_key_change`:** Confirms removed primary-key columns trigger `MigrationStatus.MANUAL_REVIEW`.
5. **`test_rpfm_cli_tsv_upgrade_helper`:** Confirms RPFM `.tsv` metadata and column default injection match `schema_wh3.ron` target definitions.
