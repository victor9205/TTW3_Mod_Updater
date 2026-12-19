# User Manual — TTW3 Mod Updater & Per-Mod Git Vault

> **How This Manual Is Organized:**
> - **Part I — Direct Quick-Start Guide:** Straight-to-the-point instructions to launch, update your mods, enable them in Total War: WARHAMMER III, and roll back if needed.
> - **Part II — Complete Didactic Guide:** A step-by-step explanation of every screen control, how the software behaves behind the scenes, what every status badge and log message means, and how to handle special cases.

---

# Part I — Direct Quick-Start Guide

## 1. How to Start the Software

Open **PowerShell** inside `H:\Tools\TTW3_Mod_Updater`:

- **Launch the Desktop Window (GUI):**
  ```powershell
  .\.venv\Scripts\python.exe main.py
  ```
- **Run in Command-Line Mode (No Window):**
  ```powershell
  .\.venv\Scripts\python.exe main.py --headless --scan-only
  ```

> **Prerequisites Check:** Make sure **Git** is installed (`git --version` works in PowerShell). Your Steam Workshop mods remain **100% untouched** at all times.

---

## 2. First-Time Setup (30 Seconds)

1. Launch the GUI (`.\.venv\Scripts\python.exe main.py`).
2. Verify the top two paths (auto-filled automatically):
   - **Workshop Source:** `H:\SteamLibrary\steamapps\workshop\content\1142710`
   - **TTW3 Data Folder:** `H:\SteamLibrary\steamapps\common\Total War WARHAMMER III\data`
3. If **schema_wh3.ron** is blank (or after a new Warhammer III patch), click **"Download Official Schema"** (top-right teal button) and wait ~3 seconds until the log says `Loaded official TTW3 schema`.

---

## 3. Core Actions (Direct Recipes)

### A. Update All Your Mods at Once
1. Make sure the filter dropdown says **`All Mods`** and the search box is empty.
2. Keep **`Deploy @updated_*.pack to Data`** checked.
3. Click **"Batch Update Filtered"** (green button).
4. Wait for the progress bar to reach `100%`. Every valid mod is now backed up in Git, updated, and copied into your game `data` folder as `@updated_<mod_name>.pack`.

### B. Update Only One Specific Mod
1. Type the **Mod ID** (e.g., `2790061057`) or **`.pack` name** (e.g., `singe_units`) into the search box.
2. Confirm only the mod(s) you want are visible in the table.
3. Click **"Batch Update Filtered"**.

### C. Sort the Sheet by Any Column (Excel / Google Sheets Style)
1. Click **any column title** at the top of the mod table (`Workshop Mod ID`, `.pack Filename`, `Category`, `Internal Contents`, `Migration Status`, `Git Commit / Tag`, `Commits`, or `Git Rollback`).
2. First click sorts **Ascending (`▲`)**; clicking the same column again switches to **Descending (`▼`)**.

### D. Inspect Changes (`Updated ↗`) or Resolve `Manual Review ⚙` Directly
- **Click a green `Updated ↗` badge:** Opens the **Migration Changes Resume** window showing old vs. new timestamps, KPI totals, added/removed columns per DB table, and the `manifest.json` Git diff.
- **Click an orange `Manual Review ⚙` badge:** Opens the **Manual Review Resolution** window where you can:
  1. Pick a direct resolution choice per table (*Auto-Generate Unique Keys*, *Deduplicate Colliding Keys*, *Keep Custom Framework Table*, or *Prune Obsolete Table*) and click **"Apply Choices, Commit to Git & Redeploy"**, **or**
  2. Click **"Complex Review & LLM Prompt →"** to open a dedicated screen explaining the exact schema conflict, step-by-step instructions, a one-click **Copy LLM Prompt** button, and a box to **paste the LLM's corrected `.tsv` straight back** to compile and deploy automatically!

### E. Roll Back a Mod (Undo an Update)
1. Find the mod row in the table and click its purple **"Rollback"** button on the right.
2. In the popup window:
   - Click **"Quick Rollback to Baseline"** to restore the untouched original Workshop version, **or**
   - Pick any earlier `vYYYYMMDD-HHMMSS` tag from the dropdown and click **"Checkout Selected & Restore"**.
3. The clean `.pack` is immediately restored into your game `data` folder.

### F. Use Updated Mods Inside Total War: WARHAMMER III
1. Open your **Total War Mod Manager** (CA Launcher or Prop Joe's WH3 Mod Manager).
2. Enable the **`@updated_<mod_name>.pack`** entry and **disable** the old outdated Workshop entry for that same mod (so the game doesn't load both copies twice).
3. Launch the game.

### G. Fast CLI Commands Cheat Sheet

| Goal | Command |
| :--- | :--- |
| **Scan mods safely (no changes)** | `.\.venv\Scripts\python.exe main.py --headless --scan-only` |
| **Scan & sort by DB table count descending** | `.\.venv\Scripts\python.exe main.py --headless --scan-only --sort-by contents --desc` |
| **Download latest WH3 schema & update all mods** | `.\.venv\Scripts\python.exe main.py --headless --fetch-schema` |
| **Update specific Mod IDs only** | `.\.venv\Scripts\python.exe main.py --headless --mod-id 2790061057 2853239091` |
| **Update Git vault only (don't copy to game `data`)** | `.\.venv\Scripts\python.exe main.py --headless --no-deploy` |
| **List a mod's Git commits & tags** | `.\.venv\Scripts\python.exe main.py --headless --list-commits 2790061057` |
| **Roll back a mod to its original state** | `.\.venv\Scripts\python.exe main.py --headless --rollback 2790061057 --target baseline` |

---

## 4. Quick Lookup: Status Badges

| Status Badge | Color | Direct Meaning | Action Needed? |
| :--- | :--- | :--- | :--- |
| **`Pending`** | Gray | Scanned and ready; not updated in this session yet. | Click **Batch Update Filtered** when ready. |
| **`Updated`** | Green | Database (`db/`) tables were migrated to the latest Warhammer III schema and deployed. | None — ready to play! |
| **`No DB Changes`** | Blue | Header timestamp & pack type were refreshed; no outdated `db/` tables needed changing. | None — ready to play! |
| **`Manual Review`** | Orange | Header updated & pack deployed, **but** at least one custom or key-changed `db/` table needs a human check. | Check `migration_report.md` if the mod misbehaves in game. |
| **`Rolled Back`** | Purple | Restored to an earlier Git commit/baseline and redeployed. | None. |
| **`Error`** | Red | Corrupted/non-PFH5 `.pack` or disk/Git permission issue; safely skipped. | Check the bottom log box or `migration_report.md`. |

---
---

# Part II — Complete Didactic Guide

This section explains **why** each part of the window exists, **what** the software is doing at every step, and **how to read every indicator, message, and report** with confidence.

---

## 5. Tour of the Desktop Interface

When you open the GUI, the window is divided into **five horizontal zones** from top to bottom:

### Zone 1: Path & Tool Configuration Panel (Top)
- **`Workshop Source`:** Where Steam downloads your subscribed Warhammer III mods (`...\steamapps\workshop\content\1142710`). Every subfolder inside here is a numeric **Steam Workshop Mod ID** (for example, `2790061057`). The tool **only reads** from this folder—it will never modify or delete your Steam files.
- **`TTW3 Data Folder`:** Your actual game `data` directory (`...\Total War WARHAMMER III\data`). When a mod is updated, the tool places a clean copy here named `@updated_<original_name>.pack`. *(If Warhammer III is not found on disk, this automatically falls back to `./updated_packs` inside the tool folder).*
- **`rpfm_cli.exe Path` *(Optional)*:** Path to RPFM v4's command-line tool if you have it installed. **Leaving this blank is completely fine!** The updater has its own built-in Warhammer III `PFH5` and `schema_wh3.ron` binary engine.
- **`schema_wh3.ron`:** The schema dictionary file that tells the updater what columns and versions every table in the latest Total War: WARHAMMER III patch expects.
- **`Download Official Schema` button:** Connects to the official Rusted PackFile Manager (`Frodo45127/rpfm-schemas`) repository on GitHub and saves the newest `schema_wh3.ron` into `./schemas/schema_wh3.ron`. **Click this whenever Creative Assembly releases a new game patch!**

### Zone 2: Action & Filter Toolbar
- **`Scan Workshop`:** Reads all `.pack` headers in your Workshop folder, classifies every mod, and checks if each mod already has a Git backup history—without changing any files.
- **`Batch Update Filtered`:** Runs the update pipeline **only on the mods currently shown in the table**.
  - *Tip:* If **`All Mods`** is selected and the search bar is blank, it updates everything. If you filtered down to `Category B (DB Tables)` or typed `vlad` into the search bar, it updates **only** those matching rows!
- **`Stop`:** Safely stops a running batch right after the current mod finishes committing (never cuts a file in half).
- **`Deploy *_UPDATED.pack & Thumb` / `Only deploy changed (skip No DB Changes)` checkboxes:**
  - By default, **`Only deploy changed (skip No DB Changes)`** is checked: mods whose status is **`No DB Changes`** are already compatible with your game, so **no duplicate `*_UPDATED.pack`** is created in `data` (and any old duplicate for that mod is cleaned up), leaving you to use the original Workshop mod directly.
  - Uncheck **`Only deploy changed`** (or pass `--deploy-unchanged` in CLI) if you explicitly want `*_UPDATED.pack` copies for every mod.
  - Uncheck **`Deploy *_UPDATED.pack & Thumb`** to update only the Git vault and audit reports without copying files to `data`.
- **Filter Dropdown & Search Box:** Lets you narrow the table by category (`Category B`, `Category A`), status (`Pending`, `Updated`, `Manual Review`, `Errors / Category C`), Mod ID, or filename in real time. Selecting **`Pending`** shows only newly added or unmigrated mods so you can click **Batch Update Filtered** to update just those mods.
- **KPI Counter (`Mods | DB | Updated | Review | Errors`):** Live scoreboard summarizing your load order at a glance.

### Zone 3: Real-Time Mod Table (Center — With Interactive Column Sorting & Clickable Status Pills)
Every column header at the top of the table works like **Google Sheets / Excel**:
- Click any column header once to sort **Ascending (`▲`)**, and click it again to flip to **Descending (`▼`)**:
  - **`Workshop Mod ID`** and **`Commits`** sort **numerically** (`99` comes before `1000`, `2` comes before `12`).
  - **`Internal Contents`** sorts by database table count (`DB:<N>`), then Lua scripts, localization files, and assets—ideal for surfacing your heaviest overhaul mods first.
  - **`Git Commit / Tag`** keeps uninitialized blank rows (`—`) pinned cleanly at the bottom regardless of `▲` or `▼` direction.

Each row represents one `.pack` file discovered in your Workshop directory:
1. **`Workshop Mod ID`:** The numeric Steam ID (matches the URL `steamcommunity.com/sharedfiles/filedetails/?id=<ID>`).
2. **`.pack Filename`:** Original archive name inside that Workshop folder.
3. **`Category`:** `Category A`, `Category B`, or `Category C` (explained in Section 6 below).
4. **`Internal Contents`:** Breakdown of what is packed inside the mod:
   - `DB:<N>` — Number of binary database tables (`db/*_tables/*`).
   - `Lua:<N>` — Number of campaign/battle/frontend `.lua` scripts.
   - `Loc:<N>` — Number of text localization (`.loc`) files.
   - `Assets:<N>` — UI layouts, 3D models, textures, animations, audio, or movies.
5. **`Migration Status` *(Interactive Button!)*:** Clicking a row's status pill opens context-specific tools:
   - **`Updated  ↗` (Green):** Opens the **Migration Changes Resume** screen displaying header timestamp updates, KPI counters (`DB Tables Changed`, `New Columns Populated`, `Deprecated Columns Dropped`), per-table version & column lists, and the live `manifest.json` Git diff.
   - **`Manual Review  ⚙` (Orange):** Opens the **Manual Review Resolution** screen where you choose how to resolve each flagged table—or escalate to the **Complex Review & LLM Prompt Assistant** screen (detailed in Section 7 below).
   - **`No DB Changes` (Blue) / `Error` (Red):** Opens the header summary or full error diagnostic dialog.
6. **`Git Commit / Tag`:** Short 7-character Git commit hash (e.g., `a4f91c2`) plus the latest version tag (e.g., `(v20261128-174500)`). Shows `—` before a mod's first backup.
7. **`Commits`:** Total number of saved history checkpoints in that mod's Git vault (`0` before first run, `2+` after baseline + migration).
8. **`Git Rollback`:** Disabled (gray) when `Commits` is `0`; turns purple and clickable as soon as a Git backup exists.

### Zone 4 & Zone 5: Progress Bar & Live Execution Log Console (Bottom)
Displays current progress (`Processed 18/73`) and a timestamped live feed of every Git, schema, and deployment step.

---

## 6. Understanding Software Behaviors (What Happens & Why)

### Behavior 1: How the Tool Classifies Your Mods (`Category A`, `B`, `C`)
When you click **Scan Workshop**, the software inspects the binary `PFH5` index of every `.pack` file:

- **`Category A` (Pure Assets / Lua Scripts / Movies — No Database Tables):**
  - *Examples:* Unit reskins, audio packs, camera tweaks, pure `.lua` script mods, intro movies.
  - *How the updater treats them:* Because they contain zero `db/` tables, they cannot suffer database column crashes. However, the TTW3 Launcher still marks them *"Outdated"* because their header timestamp is old. The updater refreshes their 28-byte header in-place (even a **2 GB** reskin pack updates in **less than 1 millisecond**!) and ensures their pack type is `Mod` (unless it is intentionally a `Movie` pack). Result status: **`No DB Changes`**.

- **`Category B` (Database Mods — Contains `db/*_tables/*`):**
  - *Examples:* Custom unit packs, faction overhauls, skill/building tweaks, balance mods.
  - *How the updater treats them:* Compares every internal `db/` table's binary version number against `schema_wh3.ron`:
    - If every `db/` table is **already** at the latest Warhammer III schema version, it validates the binary rows, refreshes the header timestamp, and marks the mod **`No DB Changes`**.
    - If one or more `db/` tables use an **older** schema version (e.g., `v12` when the game now expects `v14`), it decodes all rows, fills any newly added mandatory columns with safe default values from `schema_wh3.ron`, re-encodes the binary table to `v14`, rebuilds the `.pack`, and marks the mod **`Updated`**.

- **`Category C` (Corrupted / Non-PFH5 / Encrypted):**
  - *Examples:* Half-downloaded files, Warhammer I/ Rome II `PFH4` packs accidentally placed in Warhammer III, or encrypted archives.
  - *How the updater treats them:* Flags the row **`Error`** immediately, logs the exact reason, and **skips it completely** so your Git vault and game `data` folder stay clean.

### Behavior 2: Compact Usable Git History (2 Commits on Batch Update, Commit 3 Only for Manual Review)
- **On Every "Batch Update Filtered" Run:**
  1. Rebuilds `./mod_git_vault/<MOD_ID>/.git` cleanly so obsolete binary `.pack` copies never bloat your disk.
  2. Saves the untouched current Steam Workshop `.pack` as **Commit #1 (`baseline`)** so **Rollback to Baseline** always works.
  3. Migrates the `.pack` and saves the updated version + `manifest.json` as **Commit #2 (`feat(migrate)` + tag `vYYYYMMDD-HHMMSS`)**. (`Commits` column stays cleanly at **`2`**).
- **Resolving a `Manual Review`:**
  - Applying choices or an LLM TSV resolution is the **only** case that adds a **Commit #3** on top of Commit #2 (letting you roll back either to the pre-review migration or all the way to `baseline`). On your next **Batch Update Filtered**, the tree compacts back to **2** usable commits.

---

## 7. Complete Dictionary of Messages & How to React

### Live Log Console Messages

| Log Prefix & Example | Meaning | What You Should Do |
| :--- | :--- | :--- |
| `Scan complete: 73 .pack file(s) indexed.` | All `.pack` files in the Workshop folder were inspected successfully. | Review the table or click **Batch Update Filtered**. |
| `Loaded official TTW3 schema: ...\schema_wh3.ron` | Official Warhammer III table definitions downloaded and loaded. | Ready to migrate Category B database mods. |
| `[GIT] Mod 2790061057: Initialized baseline commit (8f3a12b).` | First-time backup of the original Workshop `.pack` was safely recorded in Git. | None — informational. |
| `[GIT] Mod 2790061057: Upstream Workshop change imported via workshop-upstream -> main.` | The mod author updated their Workshop mod on Steam since your last run; the new version was imported cleanly. | None — informational. |
| `[GIT] Mod 2790061057: Committed migration (c91e04d) with tag v20261128-174012.` | Updated `.pack` and `manifest.json` were saved to Git and tagged. | You can roll back to this exact tag anytime. |
| `[DEPLOY] Mod 2790061057: my_mod.pack -> @updated_my_mod.pack (Updated)` | The migrated `.pack` was copied atomically into your game `data` folder. | Enable `@updated_my_mod.pack` in your Mod Manager. |
| `[ROLLBACK] Mod 2790061057 -> 8f3a12b (baseline); deployed: @updated_my_mod.pack` | Mod was reverted in Git and the restored `.pack` replaced `@updated_my_mod.pack` in `data`. | None — rollback complete. |
| `[SKIP/ERROR] Mod <ID> (<file>.pack): Non-PFH5 magic signature...` | File is corrupted or from an older Total War format; skipped safely. | Unsubscribe/re-verify that mod in Steam if broken. |
| `Cancellation requested — finishing active mod...` | You clicked **Stop**; the current mod will finish cleanly before stopping. | Wait ~1–2 seconds for `Idle` / `Completed`. |

### Understanding & Resolving `Manual Review` (Interactive Screen + LLM Assistant)

Whenever a mod receives the orange **`Manual Review  ⚙`** status pill, click directly on the orange badge in the table:

1. **Screen 1 — Manual Review Resolution Choices:**
   - Lists each flagged `db/*_tables/*` table alongside a dropdown of concrete actions:
     - **Auto-generate unique sequential IDs:** Fills newly introduced empty primary-key columns with unique IDs (`id_1`, `id_2`, ...).
     - **Migrate & deduplicate colliding keys:** Upgrades the table to the latest schema and merges duplicate composite keys if CA dropped an old key column.
     - **Keep custom / mod-framework table intact:** Approves mod-specific framework tables (such as MCT configuration tables) as safe without altering their bytes.
     - **Prune obsolete table from `.pack`:** Cleanly removes a deprecated table that CA deleted from Warhammer III so the rest of the mod loads without crashing.
   - Clicking **"Apply Choices, Commit to Git & Redeploy"** rebuilds the `.pack`, creates a new Git commit & tag, updates `@updated_<mod>.pack`, and turns the badge green (**`Updated  ↗`**).

2. **Screen 2 — Complex Review & LLM Prompt Assistant (`Complex Review & LLM Prompt →`):**
   - For semantic key redesigns or complex foreign-key changes where automated defaults cannot guess gameplay intent, click **"Complex Review & LLM Prompt →"** on that table's card:
     - **Situation Breakdown:** Explains in plain English *what Creative Assembly changed* and *why automated migration paused*.
     - **Ready-to-Use LLM Prompt:** Pre-builds a complete prompt containing both the legacy (`v_old`) and latest (`v_target`) `schema_wh3.ron` column tables, primary/foreign-key rules, and your mod's actual rows exported as RPFM `.tsv`.
     - **1-Click Paste-Back Compilation:** Click **"Copy LLM Prompt to Clipboard"**, paste it into ChatGPT / Claude / Gemini, copy the corrected `.tsv` block the LLM returns, paste it into the bottom **"Apply LLM-Resolved RPFM TSV"** box, and click **"Encode TSV, Commit to Git & Redeploy"**.

Also, after every batch run, **[migration_report.md](file:///h:/Tools/TTW3_Mod_Updater/README.md)** (and `migration_report.json`) summarizes any unresolved items:

| Reason Shown in `migration_report.md` | Why It Happened | Recommended Action |
| :--- | :--- | :--- |
| `schema_wh3.ron not found; normalized PFH5 header and flagged DB tables for review` | You ran a batch update before downloading/selecting `schema_wh3.ron`. | Click **Download Official Schema**, then click **Batch Update Filtered** again. |
| `Table <name>_tables not found in schema_wh3.ron (custom or deprecated table)` | The mod uses a custom framework table (e.g., MCT / custom mod table) or a table CA deleted entirely from the game. | Usually harmless for mod-framework tables; test in game. If CA removed the table, open the `@updated_*.pack` in RPFM Desktop to delete the obsolete table. |
| `Table version v15 is newer than local schema_wh3.ron (max v14)` | Your local `schema_wh3.ron` is older than the mod itself. | Click **Download Official Schema** to grab the newest RPFM schema, then re-run. |
| `Primary key column(s) removed in v<N>: <col_name>` | Creative Assembly redesigned that table's primary keys; automatic defaults cannot guess new unique IDs. | Test the mod in game; if units/effects are missing, inspect that single table in RPFM Desktop. |
| `New primary key column(s) added in v<N> with empty default` | CA added a mandatory primary key column to a multi-row table; filling all rows with `""` could create duplicate keys. | Check that specific table in RPFM Desktop and fill unique key values if needed. |

### CLI Exit Codes (For PowerShell Scripts / Automation)
- **`0`:** Completed with zero errors.
- **`1`:** Invalid rollback target, missing Git vault history, or missing prerequisite.
- **`2`:** Batch completed, but one or more packs reported **`Error`** (e.g., a corrupted Category C pack was skipped).

---

## 8. Frequently Asked Questions & Troubleshooting

### Q1: Why do I see BOTH `<mod>.pack` and `@updated_<mod>.pack` in my Mod Manager?
Because the tool **never deletes or overwrites** Steam's Workshop copy in `workshop\content\1142710` (doing so would cause Steam to think the download is corrupted and overwrite your fix!). Instead, it places `@updated_<mod>.pack` in your `Total War WARHAMMER III\data` folder.
- **Best Practice:** In your Mod Manager, **enable `@updated_<mod>.pack`** and **uncheck the original `<mod>.pack`**.

### Q2: How do I completely uninstall an `@updated_` mod copy?
Simply delete `@updated_<mod_name>.pack` from `H:\SteamLibrary\steamapps\common\Total War WARHAMMER III\data\`. Your original Steam Workshop mod in `1142710` is still completely intact!

### Q3: How can I see *exactly* which database tables changed inside a mod between two game patches?
Every mod's Git folder (`.\mod_git_vault\<MOD_ID>\`) stores a plain-text `manifest.json` next to the `.pack`. Run:
```powershell
git -C .\mod_git_vault\<MOD_ID> diff HEAD~1 HEAD -- manifest.json
```
You will see a clean line-by-line diff of the old vs. new `schema_version`, `row_count`, `timestamp`, and `sha256` for every single internal `db/` table!

### Q4: Creative Assembly just released a new Warhammer III hotfix today. What is my routine?
1. Open the TTW3 Mod Updater (`.\.venv\Scripts\python.exe main.py`).
2. Click **"Download Official Schema"** (wait until RPFM contributors have published the hotfix schema—usually within hours/days of a CA patch).
3. Click **"Batch Update Filtered"**. Every mod will automatically update to the new patch schema and create a fresh dated Git tag!


### Q5: A mod shows `Error` with `Deployment failed: [WinError 5] Access is denied: ...\data\.deploy_tmp_XXXX.pack -> ...\data\@updated_<name>.pack`. What is wrong?
This is **not** a corrupted mod. Windows refuses to replace a file that another program currently has open, and **Total War: WARHAMMER III (`Warhammer3.exe`) keeps every enabled `@updated_*.pack` open for the whole play session** (the CA Launcher, a mod manager, or antivirus scanning the new file can do the same).
- The mod itself was already migrated and committed to its Git vault; **only the final copy into `data` failed**. Nothing is lost.
- **Fix:**
  1. Fully close the game (check Task Manager for `Warhammer3.exe`), the CA Launcher, and any mod manager.
  2. Click **"Batch Update Filtered"** again (filter by `Errors / Category C` to re-run only the failed ones). The run is safe to repeat: each mod restarts from its pristine Git baseline and the deployment then succeeds.
  3. If it still fails, add the `data` folder to your antivirus exclusions and make sure the files are not marked read-only (right-click -> Properties).
- **Rule of thumb:** only run **Batch Update** or **Rollback** with Total War closed.

### Q6: Why don't I see `Manual Review` for rows pointing at deleted vanilla keys anymore?
When a mod row references a vanilla Creative Assembly key (`wh_*`, `wh2_*`, `wh3_*`) that no longer exists in your installed `db.pack`, the game crashes on startup with *"The first invalid database record is ..."*. The updater now **removes those rows automatically** during migration and records it in the mod's **`Updated ↗`** summary (for example `Auto-pruned 3 row(s) referencing deleted vanilla CA keys: ...`). The original rows stay recoverable: use **Rollback** to restore the untouched pack.
