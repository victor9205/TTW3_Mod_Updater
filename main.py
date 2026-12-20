"""
TTW3 Mod Updater & Per-Mod Git Vault — Desktop GUI & Headless CLI Entry Point (`main.py`).

Features:
  - Spreadsheet-style interactive sorting ("Order By") on every column header (click to sort
    Ascending ▲ / Descending ▼ with numeric, natural-text, and blank-last comparators).
  - Clickable Migration Status badges:
      * `Updated` -> Opens a detailed Changes Resume & `manifest.json` Git diff viewer.
      * `Manual Review` -> Opens an interactive Manual Review Resolution dialog with per-table
        strategy choices AND an escalated Complex Review & LLM Prompt Assistant screen (with
        direct TSV paste-back compilation & redeployment).
  - Isolated per-mod Git repository management, one-click Rollback modal, and `--headless` CLI.
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import queue
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.git_manager import CommitEntry, GitVaultError, ModGitManager, ModGitStatus
from core.manual_resolver import (
    ResolutionAction,
    analyze_manual_review_table,
    apply_manual_resolutions,
    build_complex_situation_guide,
)
from core.mod_identity import (
    deploy_updated_thumbnail,
    format_updated_pack_filename,
    resolve_target_game_version,
    sync_wh3mm_mod_metadata,
)
from core.pack_parser import (
    ModCategory,
    PackInspectionResult,
    deploy_pack_to_game_data,
    discover_workshop_packs,
    resolve_game_data_folder,
)
from core.reporter import MigrationReporter, MigrationStatus, ModMigrationRecord
from core.schema_migrator import (
    SchemaMigrator,
    download_latest_wh3_schema,
    find_rpfm_cli,
    find_schema_wh3_ron,
)

DEFAULT_WORKSHOP_DIR = Path(r"H:\SteamLibrary\steamapps\workshop\content\1142710")
DEFAULT_VAULT_DIR = Path("./mod_git_vault")
DEFAULT_FALLBACK_DATA_DIR = Path("./updated_packs")

logger = logging.getLogger("ttw3_updater")


# ============================================================================
# Spreadsheet-Style Column Sorting Engine ("Order By")
# ============================================================================

SORTABLE_COLUMNS: List[Tuple[str, str, int]] = [
    ("mod_id", "Workshop Mod ID", 135),
    ("pack_filename", ".pack Filename", 265),
    ("category", "Category", 105),
    ("contents", "Internal Contents", 195),
    ("status", "Migration Status", 155),
    ("git_commit", "Git Commit / Tag", 185),
    ("commits", "Commits", 85),
    ("rollback", "Git Rollback", 115),
]


FILTER_MODES: List[str] = [
    "All Mods",
    "Pending",
    "Category B (DB Tables)",
    "Category A (Assets/Lua)",
    "Updated",
    "No DB Changes",
    "Manual Review",
    "Errors / Category C",
]


def effective_row_status(
    pack: PackInspectionResult,
    rec: Optional[ModMigrationRecord],
) -> str:
    """Resolve the displayed status string for a `(pack, rec)` pair."""
    if rec is not None:
        return rec.migration_status.value
    if pack.category == ModCategory.CATEGORY_C:
        return MigrationStatus.ERROR.value
    return MigrationStatus.PENDING.value


def filter_mod_rows(
    rows: Sequence[Tuple[PackInspectionResult, ModGitStatus]],
    records_by_key: Dict[Tuple[str, str], ModMigrationRecord],
    filter_mode: str = "All Mods",
    search_query: str = "",
) -> List[Tuple[PackInspectionResult, ModGitStatus]]:
    """Filter `(PackInspectionResult, ModGitStatus)` rows by toolbar filter mode and search query."""
    q = search_query.strip().lower()
    filtered: List[Tuple[PackInspectionResult, ModGitStatus]] = []

    for pack, git_st in rows:
        key = (pack.workshop_mod_id, pack.pack_filename)
        rec = records_by_key.get(key)
        status_val = effective_row_status(pack, rec)

        if (
            q
            and q not in pack.workshop_mod_id.lower()
            and q not in pack.pack_filename.lower()
            and q not in status_val.lower()
        ):
            continue
        if filter_mode == "Pending" and status_val != MigrationStatus.PENDING.value:
            continue
        if filter_mode == "Category B (DB Tables)" and pack.category != ModCategory.CATEGORY_B:
            continue
        if filter_mode == "Category A (Assets/Lua)" and pack.category != ModCategory.CATEGORY_A:
            continue
        if filter_mode == "Updated" and status_val != MigrationStatus.UPDATED.value:
            continue
        if filter_mode == "No DB Changes" and status_val != MigrationStatus.NO_DB_CHANGES.value:
            continue
        if filter_mode == "Manual Review" and status_val != MigrationStatus.MANUAL_REVIEW.value:
            continue
        if filter_mode == "Errors / Category C" and (
            pack.category != ModCategory.CATEGORY_C
            and status_val != MigrationStatus.ERROR.value
        ):
            continue
        filtered.append((pack, git_st))

    return filtered


def sort_mod_rows(
    rows: Sequence[Tuple[PackInspectionResult, ModGitStatus]],
    records_by_key: Dict[Tuple[str, str], ModMigrationRecord],
    column_key: str = "mod_id",
    descending: bool = False,
) -> List[Tuple[PackInspectionResult, ModGitStatus]]:
    """
    Order `(PackInspectionResult, ModGitStatus)` rows by any sheet column in Ascending or
    Descending order (emulating Google Sheets / Excel type-aware & blank-last behavior).
    """
    if column_key == "git_commit":
        # Blank cells ("—") always sort to the bottom regardless of ▲/▼ direction, like Excel/Sheets
        populated: List[Tuple[PackInspectionResult, ModGitStatus]] = []
        blanks: List[Tuple[PackInspectionResult, ModGitStatus]] = []
        for item in rows:
            pk, gst = item
            rec = records_by_key.get((pk.workshop_mod_id, pk.pack_filename))
            short_c = rec.git_short_hash if rec else gst.short_commit
            if not short_c or short_c == "—":
                blanks.append(item)
            else:
                populated.append(item)

        def git_key(item: Tuple[PackInspectionResult, ModGitStatus]) -> Tuple[str, str, str]:
            pk, gst = item
            rec = records_by_key.get((pk.workshop_mod_id, pk.pack_filename))
            tag = (rec.git_tag if rec else gst.latest_tag) or ""
            short_c = (rec.git_short_hash if rec else gst.short_commit) or ""
            return (tag.lower(), short_c.lower(), pk.pack_filename.lower())

        populated.sort(key=git_key, reverse=descending)
        blanks.sort(key=lambda it: _mod_id_sort_tuple(it[0].workshop_mod_id))
        return populated + blanks

    def key_fn(item: Tuple[PackInspectionResult, ModGitStatus]) -> Any:
        pk, gst = item
        rec = records_by_key.get((pk.workshop_mod_id, pk.pack_filename))
        total_c = rec.git_total_commits if rec else gst.total_commits

        if column_key == "mod_id":
            return (_mod_id_sort_tuple(pk.workshop_mod_id), pk.pack_filename.lower())
        if column_key == "pack_filename":
            return (pk.pack_filename.lower(), _mod_id_sort_tuple(pk.workshop_mod_id))
        if column_key == "category":
            return (pk.category.value.lower(), pk.pack_filename.lower())
        if column_key == "contents":
            return (
                pk.db_count,
                pk.lua_count,
                pk.loc_count,
                pk.ui_count + pk.asset_count,
                pk.pack_filename.lower(),
            )
        if column_key == "status":
            return (
                effective_row_status(pk, rec).lower(),
                pk.pack_filename.lower(),
            )
        if column_key == "commits":
            return (int(total_c), _mod_id_sort_tuple(pk.workshop_mod_id))
        if column_key == "rollback":
            return (1 if total_c > 0 else 0, int(total_c), pk.pack_filename.lower())
        return (_mod_id_sort_tuple(pk.workshop_mod_id), pk.pack_filename.lower())

    return sorted(rows, key=key_fn, reverse=descending)


def _mod_id_sort_tuple(mod_id: str) -> Tuple[int, int, str]:
    """Sort numeric Steam IDs numerically first, non-numeric IDs alphabetically after."""
    s = str(mod_id).strip()
    if s.isdigit():
        return (0, int(s), s)
    return (1, 0, s.lower())


def _fmt_epoch(epoch: int) -> str:
    if not epoch:
        return "0 (Unset)"
    try:
        dt_obj = dt.datetime.fromtimestamp(epoch)
        return f"{dt_obj.strftime('%Y-%m-%d %H:%M:%S')} ({epoch})"
    except (OSError, OverflowError, ValueError):
        return str(epoch)


# ============================================================================
# Shared Batch Orchestrator (Used by both CLI and CustomTkinter GUI)
# ============================================================================

ProgressCallback = Callable[[int, int, ModMigrationRecord, str], None]
LogCallback = Callable[[str], None]


class BatchUpdateOrchestrator:
    """
    Executes discovery, per-mod Git baseline/upstream sync, RPFM/RON schema migration,
    post-migration Git commit/tagging, non-destructive deployment to TTW3 `data`,
    and JSON/Markdown audit reporting.
    """

    def __init__(
        self,
        workshop_dir: Path | str = DEFAULT_WORKSHOP_DIR,
        game_data_dir: Optional[Path | str] = None,
        vault_dir: Path | str = DEFAULT_VAULT_DIR,
        schema_path: Optional[Path | str] = None,
        rpfm_cli_path: Optional[Path | str] = None,
        report_dir: Path | str = ".",
        auto_fetch_schema: bool = False,
        target_game_version: Optional[str] = None,
        lazy_schema: bool = False,
    ) -> None:
        self.workshop_dir = Path(workshop_dir)
        resolved_data, self.is_real_game_dir = resolve_game_data_folder(
            preferred_path=game_data_dir,
            workshop_dir=self.workshop_dir,
            fallback_dir=DEFAULT_FALLBACK_DATA_DIR,
        )
        self.game_data_dir = resolved_data
        self.vault_dir = Path(vault_dir).resolve()
        self.report_dir = Path(report_dir).resolve()
        self._schema_path_arg = schema_path
        self._rpfm_cli_path_arg = rpfm_cli_path
        self._auto_fetch_schema = auto_fetch_schema
        self._target_game_version_arg = target_game_version

        self.git_manager = ModGitManager(self.vault_dir)
        self.reporter = MigrationReporter(self.report_dir)

        if lazy_schema:
            self._schema_migrator: Optional[SchemaMigrator] = None
            self.target_game_version = resolve_target_game_version(
                game_data_dir=self.game_data_dir,
                explicit_version=target_game_version,
                schema_version=None,
            )
        else:
            self._schema_migrator = SchemaMigrator(
                schema_path=schema_path,
                rpfm_cli_path=rpfm_cli_path,
                auto_fetch_schema=auto_fetch_schema,
                game_data_dir=self.game_data_dir,
            )
            self.target_game_version = resolve_target_game_version(
                game_data_dir=self.game_data_dir,
                explicit_version=target_game_version,
                schema_version=(
                    self._schema_migrator.schema_db.schema_version
                    if self._schema_migrator.schema_db
                    else None
                ),
            )

    @property
    def schema_migrator(self) -> SchemaMigrator:
        if self._schema_migrator is None:
            self._schema_migrator = SchemaMigrator(
                schema_path=self._schema_path_arg,
                rpfm_cli_path=self._rpfm_cli_path_arg,
                auto_fetch_schema=self._auto_fetch_schema,
                game_data_dir=self.game_data_dir,
            )
            self.target_game_version = resolve_target_game_version(
                game_data_dir=self.game_data_dir,
                explicit_version=self._target_game_version_arg,
                schema_version=(
                    self._schema_migrator.schema_db.schema_version
                    if self._schema_migrator.schema_db
                    else None
                ),
            )
        return self._schema_migrator

    def scan_mods(
        self,
        filter_mod_ids: Optional[Sequence[str]] = None,
        inspect_db_headers: bool = True,
    ) -> List[Tuple[PackInspectionResult, ModGitStatus]]:
        """Scan Workshop `.pack` files and pair each with its current Git vault state."""
        allowed = {str(m).strip() for m in filter_mod_ids} if filter_mod_ids else None
        inspected_packs = discover_workshop_packs(
            self.workshop_dir,
            compute_hashes=False,
            inspect_db_headers=inspect_db_headers,
        )
        paired: List[Tuple[PackInspectionResult, ModGitStatus]] = []
        status_cache: Dict[str, ModGitStatus] = {}
        for item in inspected_packs:
            if allowed is not None and item.workshop_mod_id not in allowed:
                continue
            if item.workshop_mod_id not in status_cache:
                status_cache[item.workshop_mod_id] = self.git_manager.get_status(
                    item.workshop_mod_id
                )
            paired.append((item, status_cache[item.workshop_mod_id]))
        return paired

    def _cleanup_stale_updated_artifacts(self, pack_filename: str) -> List[str]:
        """Remove any redundant `*_UPDATED.pack` / `.png` left in `game_data_dir`."""
        stale_pack = self.game_data_dir / format_updated_pack_filename(pack_filename)
        stale_thumb = stale_pack.with_suffix(".png")
        removed_stale: List[str] = []
        for stale_item in (stale_pack, stale_thumb):
            if stale_item.is_file():
                try:
                    stale_item.unlink()
                    removed_stale.append(stale_item.name)
                except OSError:
                    pass
        return removed_stale

    def run_batch_update(
        self,
        packs_to_process: Optional[List[PackInspectionResult]] = None,
        filter_mod_ids: Optional[Sequence[str]] = None,
        deploy_to_game: bool = True,
        skip_unchanged_deploy: bool = True,
        on_progress: Optional[ProgressCallback] = None,
        on_log: Optional[LogCallback] = None,
        cancel_event: Optional[threading.Event] = None,
        max_workers: int = 4,
    ) -> Tuple[List[ModMigrationRecord], Path, Path]:
        """
        Execute the end-to-end batch update pipeline across all discovered (or supplied) packs.
        Uses bounded per-mod parallelism with a large-pack disk-I/O semaphore (>= 500 MB) and
        skips rebuilding multi-GB Git vaults for `No DB Changes` mods when `skip_unchanged_deploy=True`.
        Returns `(records, json_report_path, md_report_path)`.
        """
        LARGE_PACK_THRESHOLD_BYTES = 500 * 1024 * 1024

        def emit_log(msg: str) -> None:
            logger.info(msg)
            if on_log:
                on_log(msg)

        if packs_to_process is None:
            paired = self.scan_mods(filter_mod_ids=filter_mod_ids, inspect_db_headers=False)
            packs = [p for p, _st in paired]
        else:
            allowed = {str(m).strip() for m in filter_mod_ids} if filter_mod_ids else None
            packs = [
                p
                for p in packs_to_process
                if allowed is None or p.workshop_mod_id in allowed
            ]

        total_packs = len(packs)
        workers = max(1, min(int(max_workers), max(1, len({p.workshop_mod_id for p in packs}))))
        emit_log(
            f"Starting batch run across {total_packs} .pack file(s) ({workers} worker(s)) | "
            f"Target Data Dir: {self.game_data_dir} | "
            f"Schema: {self.schema_migrator.schema_path or 'None'}"
        )

        by_mod: Dict[str, List[PackInspectionResult]] = defaultdict(list)
        for p in packs:
            by_mod[p.workshop_mod_id].append(p)

        records: List[ModMigrationRecord] = []
        progress_lock = threading.Lock()
        processed_idx = 0
        batch_ts = int(time.time())
        large_io_sem = threading.Semaphore(1)

        def record_and_report(rec: ModMigrationRecord, msg: str) -> None:
            nonlocal processed_idx
            with progress_lock:
                processed_idx += 1
                cur_idx = processed_idx
                records.append(rec)
                if on_progress:
                    on_progress(cur_idx, total_packs, rec, msg)

        def process_single_mod(mod_id: str) -> None:
            if cancel_event is not None and cancel_event.is_set():
                return

            mod_packs = by_mod[mod_id]
            valid_packs = [p for p in mod_packs if p.category != ModCategory.CATEGORY_C]
            corrupted_packs = [p for p in mod_packs if p.category == ModCategory.CATEGORY_C]

            existing_git = self.git_manager.get_status(mod_id)
            for bad_pack in corrupted_packs:
                err_msg = bad_pack.error_message or "Corrupted or non-PFH5 packfile"
                emit_log(f"[SKIP/ERROR] Mod {mod_id} ({bad_pack.pack_filename}): {err_msg}")
                rec = ModMigrationRecord(
                    workshop_mod_id=mod_id,
                    pack_filename=bad_pack.pack_filename,
                    category=bad_pack.category.value,
                    pack_type="Invalid",
                    contents_summary=bad_pack.contents_summary,
                    db_count=0,
                    lua_count=0,
                    asset_count=0,
                    migration_status=MigrationStatus.ERROR,
                    engine_used="pfh5-validator",
                    git_commit_hash=existing_git.current_commit,
                    git_short_hash=existing_git.short_commit,
                    git_tag=existing_git.latest_tag,
                    git_total_commits=existing_git.total_commits,
                    message=err_msg,
                )
                record_and_report(rec, err_msg)

            if not valid_packs:
                return

            # Fast read-only pre-check: skip rebuilding multi-GB Git vaults for unchanged mods
            if skip_unchanged_deploy:
                precheck_reasons: Dict[str, Tuple[bool, str]] = {}
                any_needs_work = False
                for vp in valid_packs:
                    needs_work, reason = self.schema_migrator.needs_db_migration(vp.pack_path)
                    precheck_reasons[vp.pack_filename] = (needs_work, reason)
                    if needs_work:
                        any_needs_work = True

                if not any_needs_work:
                    for vp in valid_packs:
                        removed_stale = (
                            self._cleanup_stale_updated_artifacts(vp.pack_filename)
                            if deploy_to_game
                            else []
                        )
                        cleanup_note = (
                            f"; removed redundant {', '.join(removed_stale)}"
                            if removed_stale
                            else ""
                        )
                        _nw, reason = precheck_reasons[vp.pack_filename]
                        msg = (
                            f"{reason} — skipped vault rebuild & duplicate deploy "
                            f"(original Workshop pack is already compatible){cleanup_note}"
                        )
                        emit_log(
                            f"[SKIP-UNCHANGED] Mod {mod_id}: `{vp.pack_filename}` ({reason}){cleanup_note}"
                        )
                        rec = ModMigrationRecord(
                            workshop_mod_id=mod_id,
                            pack_filename=vp.pack_filename,
                            category=vp.category.value,
                            pack_type=vp.header.pack_type_name if vp.header else "Mod",
                            contents_summary=vp.contents_summary,
                            db_count=vp.db_count,
                            lua_count=vp.lua_count,
                            asset_count=vp.ui_count + vp.asset_count,
                            migration_status=MigrationStatus.NO_DB_CHANGES,
                            engine_used="precheck-unchanged",
                            git_commit_hash=existing_git.current_commit,
                            git_short_hash=existing_git.short_commit,
                            git_tag=existing_git.latest_tag,
                            git_total_commits=existing_git.total_commits,
                            old_timestamp=vp.header.timestamp if vp.header else 0,
                            new_timestamp=vp.header.timestamp if vp.header else 0,
                            message=msg,
                        )
                        record_and_report(rec, msg)
                    return

            if cancel_event is not None and cancel_event.is_set():
                return

            total_mod_bytes = sum(p.file_size for p in valid_packs)
            is_large_mod = total_mod_bytes >= LARGE_PACK_THRESHOLD_BYTES
            if is_large_mod:
                large_io_sem.acquire()
            try:
                if cancel_event is not None and cancel_event.is_set():
                    return

                try:
                    repo_dir, pre_git_status, upstream_updated = (
                        self.git_manager.ensure_baseline_or_sync_upstream(
                            mod_id=mod_id,
                            workshop_pack_paths=[p.pack_path for p in valid_packs],
                        )
                    )
                    if upstream_updated:
                        emit_log(
                            f"[GIT] Mod {mod_id}: Upstream Workshop change imported via `workshop-upstream` -> `main`."
                        )
                    elif pre_git_status.total_commits == 1:
                        emit_log(
                            f"[GIT] Mod {mod_id}: Initialized baseline commit ({pre_git_status.short_commit})."
                        )
                except Exception as exc:  # noqa: BLE001
                    err_text = f"Git vault error: {exc}"
                    emit_log(f"[ERROR] Mod {mod_id}: {err_text}")
                    for vp in valid_packs:
                        rec = ModMigrationRecord(
                            workshop_mod_id=mod_id,
                            pack_filename=vp.pack_filename,
                            category=vp.category.value,
                            pack_type=vp.header.pack_type_name if vp.header else "Mod",
                            contents_summary=vp.contents_summary,
                            db_count=vp.db_count,
                            lua_count=vp.lua_count,
                            asset_count=vp.ui_count + vp.asset_count,
                            migration_status=MigrationStatus.ERROR,
                            message=err_text,
                        )
                        record_and_report(rec, err_text)
                    return

                pack_outcomes = []
                any_pack_succeeded = False
                for vp in valid_packs:
                    vault_pack_path = repo_dir / vp.pack_filename
                    try:
                        outcome = self.schema_migrator.migrate_pack(
                            vault_pack_path, target_timestamp=batch_ts
                        )
                        pack_outcomes.append((vp, vault_pack_path, outcome, None))
                        if outcome.status != MigrationStatus.ERROR:
                            any_pack_succeeded = True
                    except Exception as exc:  # noqa: BLE001
                        pack_outcomes.append((vp, vault_pack_path, None, str(exc)))

                post_git_status = pre_git_status
                created_tag = pre_git_status.latest_tag
                if any_pack_succeeded:
                    try:
                        post_git_status, created_tag, committed = (
                            self.git_manager.commit_migrated_mod(mod_id=mod_id)
                        )
                        if committed:
                            emit_log(
                                f"[GIT] Mod {mod_id}: Committed migration ({post_git_status.short_commit}) "
                                f"with tag `{created_tag}`."
                            )
                    except Exception as exc:  # noqa: BLE001
                        emit_log(f"[ERROR] Mod {mod_id}: Post-migration Git commit failed: {exc}")

                for vp, vault_pack_path, outcome, exc_msg in pack_outcomes:
                    if exc_msg is not None or outcome is None:
                        msg = f"Migration failed: {exc_msg}"
                        emit_log(f"[ERROR] Mod {mod_id} ({vp.pack_filename}): {msg}")
                        rec = ModMigrationRecord(
                            workshop_mod_id=mod_id,
                            pack_filename=vp.pack_filename,
                            category=vp.category.value,
                            pack_type=vp.header.pack_type_name if vp.header else "Mod",
                            contents_summary=vp.contents_summary,
                            db_count=vp.db_count,
                            lua_count=vp.lua_count,
                            asset_count=vp.ui_count + vp.asset_count,
                            migration_status=MigrationStatus.ERROR,
                            git_commit_hash=post_git_status.current_commit,
                            git_short_hash=post_git_status.short_commit,
                            git_tag=created_tag,
                            git_total_commits=post_git_status.total_commits,
                            upstream_updated=upstream_updated,
                            message=msg,
                        )
                        record_and_report(rec, msg)
                        continue

                    deployed_str = ""
                    status_val = outcome.status
                    msg = outcome.message

                    if deploy_to_game and status_val != MigrationStatus.ERROR:
                        if skip_unchanged_deploy and status_val == MigrationStatus.NO_DB_CHANGES:
                            removed_stale = self._cleanup_stale_updated_artifacts(vp.pack_filename)
                            cleanup_note = (
                                f"; removed redundant {', '.join(removed_stale)}"
                                if removed_stale
                                else ""
                            )
                            msg = (
                                f"{msg} — skipped duplicate deploy "
                                f"(original Workshop pack is already compatible){cleanup_note}"
                            )
                            emit_log(
                                f"[SKIP-DEPLOY] Mod {mod_id}: `{vp.pack_filename}` has No DB Changes (use original){cleanup_note}"
                            )
                        else:
                            try:
                                deployed_file = deploy_pack_to_game_data(
                                    vault_pack_path=vault_pack_path,
                                    game_data_dir=self.game_data_dir,
                                    workshop_dir=self.workshop_dir,
                                )
                                deployed_str = str(deployed_file)
                                thumb_note = ""
                                try:
                                    deployed_thumb = deploy_updated_thumbnail(
                                        workshop_pack_path=vp.pack_path,
                                        deployed_pack_path=deployed_file,
                                        game_version=self.target_game_version,
                                        workshop_dir=self.workshop_dir,
                                    )
                                    if deployed_thumb is not None:
                                        thumb_note = f" + thumbnail `{deployed_thumb.name}` [UPDATED_{self.target_game_version}]"
                                except Exception as thumb_exc:  # noqa: BLE001
                                    emit_log(
                                        f"[WARN] Mod {mod_id}: Thumbnail generation skipped: {thumb_exc}"
                                    )
                                emit_log(
                                    f"[DEPLOY] Mod {mod_id}: `{vp.pack_filename}` -> `{deployed_file.name}`{thumb_note} ({status_val.value})"
                                )
                            except Exception as deploy_exc:  # noqa: BLE001
                                status_val = MigrationStatus.ERROR
                                msg = f"Deployment failed: {deploy_exc}"
                                emit_log(f"[ERROR] Mod {mod_id}: {msg}")

                    rec = ModMigrationRecord(
                        workshop_mod_id=mod_id,
                        pack_filename=vp.pack_filename,
                        category=vp.category.value,
                        pack_type=outcome.pack_type_name,
                        contents_summary=vp.contents_summary,
                        db_count=vp.db_count,
                        lua_count=vp.lua_count,
                        asset_count=vp.ui_count + vp.asset_count,
                        migration_status=status_val,
                        engine_used=outcome.engine_used,
                        git_commit_hash=post_git_status.current_commit,
                        git_short_hash=post_git_status.short_commit,
                        git_tag=created_tag,
                        git_total_commits=post_git_status.total_commits,
                        upstream_updated=upstream_updated,
                        deployed_path=deployed_str,
                        old_timestamp=outcome.old_timestamp,
                        new_timestamp=outcome.new_timestamp,
                        message=msg,
                        table_notes=outcome.table_notes,
                    )
                    record_and_report(rec, msg)
            finally:
                if is_large_mod:
                    large_io_sem.release()

        sorted_mod_ids = sorted(by_mod.keys())
        if workers == 1 or len(sorted_mod_ids) <= 1:
            for mod_id in sorted_mod_ids:
                if cancel_event is not None and cancel_event.is_set():
                    emit_log("Batch run cancelled by user.")
                    break
                process_single_mod(mod_id)
        else:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(process_single_mod, mid) for mid in sorted_mod_ids]
                for fut in as_completed(futures):
                    fut.result()
            if cancel_event is not None and cancel_event.is_set():
                emit_log("Batch run cancelled by user.")

        # Deterministic report ordering regardless of worker completion order
        records.sort(key=lambda r: (r.workshop_mod_id, r.pack_filename.lower()))

        # Sync human-readable mod titles & authors into WH3-Mod-Manager (`wh3mm/config.json`)
        deployed_pairs = {
            r.pack_filename: Path(r.deployed_path).name
            for r in records
            if r.deployed_path and r.migration_status != MigrationStatus.ERROR
        }
        if deployed_pairs:
            try:
                synced_n = sync_wh3mm_mod_metadata(deployed_pairs)
                if synced_n:
                    emit_log(
                        f"[WH3MM] Synced {synced_n} mod title(s) & author(s) to WH3-Mod-Manager."
                    )
            except Exception as sync_exc:  # noqa: BLE001
                emit_log(f"[WARN] Could not sync WH3-Mod-Manager titles: {sync_exc}")

        # Merge with any previously saved records from other mods so filtered runs keep full report context
        merged_map = self.reporter.load_records_map()
        for r in records:
            merged_map[(r.workshop_mod_id, r.pack_filename)] = r

        json_report, md_report = self.reporter.generate_reports(
            records=list(merged_map.values()),
            workshop_dir=self.workshop_dir,
            game_data_dir=self.game_data_dir,
            vault_dir=self.vault_dir,
            schema_path=self.schema_migrator.schema_path,
            rpfm_cli_path=self.schema_migrator.rpfm_cli_path,
        )
        emit_log(f"Audit reports written: {json_report.name}, {md_report.name}")
        return records, json_report, md_report

    def rollback_mod(
        self,
        mod_id: str,
        commit_or_tag: Optional[str] = "baseline",
        deploy_to_game: bool = True,
    ) -> Tuple[ModGitStatus, List[Path]]:
        """Rollback `mod_id` in its Git vault and redeploy restored `.pack`(s) to game `data`."""
        target_dir = self.game_data_dir if deploy_to_game else None
        return self.git_manager.rollback_mod(
            mod_id=mod_id,
            commit_or_tag=commit_or_tag,
            game_data_dir=target_dir,
            workshop_dir=self.workshop_dir,
        )


# ============================================================================
# Headless CLI Entry Point
# ============================================================================


def run_headless_cli(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.fetch_schema:
        dest = Path(args.schema_path) if args.schema_path else Path("./schemas/schema_wh3.ron")
        print(f"[Schema] Downloading latest official schema_wh3.ron -> {dest} ...")
        downloaded = download_latest_wh3_schema(dest)
        args.schema_path = str(downloaded)
        print(f"[Schema] Saved {downloaded} ({downloaded.stat().st_size:,} bytes)")

    orchestrator = BatchUpdateOrchestrator(
        workshop_dir=args.workshop_dir,
        game_data_dir=args.game_data_dir,
        vault_dir=args.vault_dir,
        schema_path=args.schema_path,
        rpfm_cli_path=args.rpfm_cli_path,
        report_dir=args.report_dir,
        auto_fetch_schema=False,
        lazy_schema=bool(args.scan_only or args.rollback or args.list_commits),
    )

    if args.list_commits:
        commits = orchestrator.git_manager.list_commits(args.list_commits)
        if not commits:
            print(f"No Git history found for Workshop Mod ID {args.list_commits}.")
            return 1
        print(f"Git Commit History for Mod {args.list_commits}:")
        print("-" * 88)
        for c in commits:
            tag_str = f" (tags: {', '.join(c.tags)})" if c.tags else ""
            print(f"  {c.short_hash}  {c.timestamp_iso}  {c.subject}{tag_str}")
        return 0

    if args.rollback:
        try:
            st, deployed = orchestrator.rollback_mod(
                mod_id=args.rollback,
                commit_or_tag=args.target,
                deploy_to_game=not args.no_deploy,
            )
            print(
                f"[Rollback OK] Mod {args.rollback} checked out at {st.short_commit} "
                f"({st.total_commits} total commits)."
            )
            for dp in deployed:
                print(f"  -> Restored to game data: {dp}")
            return 0
        except GitVaultError as exc:
            print(f"[Rollback FAILED] {exc}", file=sys.stderr)
            return 1

    if args.scan_only:
        paired = orchestrator.scan_mods(filter_mod_ids=args.mod_id, inspect_db_headers=True)
        saved_map = orchestrator.reporter.load_records_map()
        paired = sort_mod_rows(
            paired,
            saved_map,
            column_key=args.sort_by,
            descending=args.desc,
        )
        print(
            f"\nDiscovered {len(paired)} .pack file(s) in {orchestrator.workshop_dir}\n"
            f"Target Game Data Dir: {orchestrator.game_data_dir} "
            f"({'Detected TTW3 install' if orchestrator.is_real_game_dir else 'Fallback folder'})\n"
        )
        header_fmt = "{:<12} {:<34} {:<12} {:<24} {:<10} {:>7}"
        print(header_fmt.format("MOD ID", "PACK FILE", "CATEGORY", "CONTENTS", "COMMIT", "COMMITS"))
        print("-" * 105)
        for pack, git_st in paired:
            print(
                header_fmt.format(
                    pack.workshop_mod_id[:12],
                    pack.pack_filename[:34],
                    pack.category.value,
                    pack.contents_summary[:24],
                    git_st.short_commit,
                    git_st.total_commits,
                )
            )
        return 0

    records, json_path, md_path = orchestrator.run_batch_update(
        filter_mod_ids=args.mod_id,
        deploy_to_game=not args.no_deploy,
        skip_unchanged_deploy=not args.deploy_unchanged,
        max_workers=args.workers,
    )

    updated_n = sum(1 for r in records if r.migration_status == MigrationStatus.UPDATED)
    nodb_n = sum(1 for r in records if r.migration_status == MigrationStatus.NO_DB_CHANGES)
    rev_n = sum(1 for r in records if r.migration_status == MigrationStatus.MANUAL_REVIEW)
    err_n = sum(1 for r in records if r.migration_status == MigrationStatus.ERROR)

    print("\n" + "=" * 88)
    print(
        f"Batch Complete: {len(records)} packs | Updated: {updated_n} | "
        f"No DB Changes: {nodb_n} | Manual Review: {rev_n} | Errors: {err_n}"
    )
    print(f"JSON Report   : {json_path}")
    print(f"Markdown Audit: {md_path}")
    print("=" * 88)
    return 0 if err_n == 0 else 2


# ============================================================================
# Modern Desktop GUI (CustomTkinter)
# ============================================================================


def launch_gui(args: argparse.Namespace) -> int:
    from tkinter import filedialog, messagebox
    import customtkinter as ctk

    ctk.set_appearance_mode("Dark")
    ctk.set_default_color_theme("blue")

    STATUS_STYLES: Dict[str, Tuple[str, str, str]] = {
        # status_value: (bg_color, hover_color, text_color)
        MigrationStatus.PENDING.value: ("#3A3F4B", "#4B5262", "#D8DEE9"),
        MigrationStatus.UPDATED.value: ("#1B5E20", "#2E7D32", "#A5D6A7"),
        MigrationStatus.NO_DB_CHANGES.value: ("#0D47A1", "#1565C0", "#90CAF9"),
        MigrationStatus.MANUAL_REVIEW.value: ("#E65100", "#EF6C00", "#FFE0B2"),
        MigrationStatus.ROLLED_BACK.value: ("#4A148C", "#6A1B9A", "#E1BEE7"),
        MigrationStatus.ERROR.value: ("#8E0000", "#B71C1C", "#FFCDD2"),
    }

    def status_button_label(status_val: str) -> str:
        if status_val == MigrationStatus.UPDATED.value:
            return "Updated  ↗"
        if status_val == MigrationStatus.MANUAL_REVIEW.value:
            return "Manual Review  ⚙"
        return status_val

    # ------------------------------------------------------------------------
    # Dialog 1: Git Vault Rollback Modal
    # ------------------------------------------------------------------------

    class RollbackDialog(ctk.CTkToplevel):
        """Modal dialog allowing one-click baseline rollback or specific commit/tag selection."""

        def __init__(
            self,
            parent: "ModUpdaterApp",
            mod_id: str,
            pack_filename: str,
            commits: List[CommitEntry],
            on_confirm: Callable[[str, str], None],
        ) -> None:
            super().__init__(parent)
            self.title(f"Rollback Mod {mod_id} — {pack_filename}")
            self.geometry("700x360")
            self.transient(parent)
            self.grab_set()
            self._mod_id = mod_id
            self._on_confirm = on_confirm

            self.grid_columnconfigure(0, weight=1)
            self.grid_rowconfigure(2, weight=1)

            ctk.CTkLabel(
                self,
                text=f"Git Vault Rollback — Workshop Mod {mod_id}",
                font=ctk.CTkFont(size=16, weight="bold"),
                anchor="w",
            ).grid(row=0, column=0, padx=18, pady=(16, 4), sticky="ew")

            ctk.CTkLabel(
                self,
                text=(
                    "Select a commit or tag to checkout and redeploy cleanly as "
                    f"{format_updated_pack_filename(pack_filename)} into your TTW3 data folder:"
                ),
                text_color="#B0BEC5",
                anchor="w",
            ).grid(row=1, column=0, padx=18, pady=(0, 10), sticky="ew")

            options: List[str] = []
            self._option_to_ref: Dict[str, str] = {}
            for c in commits:
                tag_badge = f" [{', '.join(c.tags)}]" if c.tags else ""
                label = f"{c.short_hash}{tag_badge} — {c.subject} ({c.timestamp_iso[:19]})"
                options.append(label)
                self._option_to_ref[label] = c.tags[0] if c.tags else c.commit_hash

            if not options:
                options = ["baseline — Initial Workshop Pack"]
                self._option_to_ref[options[0]] = "baseline"

            self.selected_var = ctk.StringVar(value=options[-1])
            ctk.CTkOptionMenu(
                self,
                variable=self.selected_var,
                values=options,
                dynamic_resizing=False,
                width=640,
            ).grid(row=2, column=0, padx=18, pady=8, sticky="new")

            btn_bar = ctk.CTkFrame(self, fg_color="transparent")
            btn_bar.grid(row=3, column=0, padx=18, pady=(8, 18), sticky="ew")
            btn_bar.grid_columnconfigure(0, weight=1)

            ctk.CTkButton(
                btn_bar, text="Cancel", fg_color="#455A64", width=110, command=self.destroy
            ).grid(row=0, column=1, padx=(0, 8))

            ctk.CTkButton(
                btn_bar,
                text="Quick Rollback to Baseline",
                fg_color="#6A1B9A",
                hover_color="#4A148C",
                width=205,
                command=self._confirm_baseline,
            ).grid(row=0, column=2, padx=(0, 8))

            ctk.CTkButton(
                btn_bar,
                text="Checkout Selected & Restore",
                width=215,
                command=self._confirm_selected,
            ).grid(row=0, column=3)

        def _confirm_baseline(self) -> None:
            self.destroy()
            self._on_confirm(self._mod_id, "baseline")

        def _confirm_selected(self) -> None:
            ref = self._option_to_ref.get(self.selected_var.get(), "baseline")
            self.destroy()
            self._on_confirm(self._mod_id, ref)

    # ------------------------------------------------------------------------
    # Dialog 2 (Feature 2.1): Updated Mod — Migration Changes Summary Screen
    # ------------------------------------------------------------------------

    class UpdatedSummaryDialog(ctk.CTkToplevel):
        """Detailed Resume of Changes window opened when clicking an `Updated` status pill."""

        def __init__(
            self,
            parent: "ModUpdaterApp",
            rec: ModMigrationRecord,
            manifest_diff: str,
        ) -> None:
            super().__init__(parent)
            self.title(f"Changes Summary — Mod {rec.workshop_mod_id} ({rec.pack_filename})")
            self.geometry("980x720")
            self.minsize(820, 560)
            self.transient(parent)
            self.grab_set()
            self._rec = rec
            self._manifest_diff = manifest_diff

            self.grid_columnconfigure(0, weight=1)
            self.grid_rowconfigure(2, weight=3)
            self.grid_rowconfigure(3, weight=2)

            # 1. Header Metadata Banner
            top = ctk.CTkFrame(self, corner_radius=8)
            top.grid(row=0, column=0, padx=16, pady=(14, 6), sticky="ew")
            top.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                top,
                text=f"Migration Changes Resume — {rec.pack_filename}  [Mod ID: {rec.workshop_mod_id}]",
                font=ctk.CTkFont(size=16, weight="bold"),
                anchor="w",
            ).grid(row=0, column=0, padx=14, pady=(10, 2), sticky="ew")

            deployed_leaf = Path(rec.deployed_path).name if rec.deployed_path else "Not deployed"
            upstream_txt = "Yes (merged workshop-upstream)" if rec.upstream_updated else "No"
            meta_text = (
                f"Status: {rec.migration_status.value}   |   Category: {rec.category}   |   "
                f"Pack Type: {rec.pack_type}   |   Engine: {rec.engine_used or 'pfh5-ron-migrator'}\n"
                f"Header Timestamp: {_fmt_epoch(rec.old_timestamp)}  ->  {_fmt_epoch(rec.new_timestamp)}\n"
                f"Git Snapshot: {rec.git_short_hash} ({rec.git_tag or 'no tag'})   |   "
                f"Upstream Author Sync: {upstream_txt}   |   Deployed File: {deployed_leaf}"
            )
            ctk.CTkLabel(
                top,
                text=meta_text,
                justify="left",
                anchor="w",
                text_color="#CFD8DC",
                font=ctk.CTkFont(size=12),
            ).grid(row=1, column=0, padx=14, pady=(2, 10), sticky="ew")

            # 2. KPI Metrics Strip
            migrated_notes = [
                n for n in rec.table_notes if n.action in {"migrated", "approved_as_is", "pruned"}
            ]
            uptodate_notes = [n for n in rec.table_notes if n.action == "up_to_date"]
            total_added = sum(len(n.added_columns) for n in rec.table_notes)
            total_removed = sum(len(n.removed_columns) for n in rec.table_notes)
            total_rows = sum(n.row_count for n in rec.table_notes)

            kpi_strip = ctk.CTkFrame(self, fg_color="#1C2026", corner_radius=8)
            kpi_strip.grid(row=1, column=0, padx=16, pady=4, sticky="ew")
            for idx_k, (k_title, k_val, k_col) in enumerate(
                [
                    ("DB Tables Changed", str(len(migrated_notes)), "#81C784"),
                    ("Tables Already Current", str(len(uptodate_notes)), "#64B5F6"),
                    ("New Columns Populated", f"+{total_added}", "#AED581"),
                    ("Deprecated Columns Dropped", f"-{total_removed}", "#FFB74D"),
                    ("Total DB Rows Verified", str(total_rows), "#E0E0E0"),
                ]
            ):
                kpi_strip.grid_columnconfigure(idx_k, weight=1)
                cell = ctk.CTkFrame(kpi_strip, fg_color="transparent")
                cell.grid(row=0, column=idx_k, padx=8, pady=8)
                ctk.CTkLabel(
                    cell,
                    text=k_val,
                    text_color=k_col,
                    font=ctk.CTkFont(size=16, weight="bold"),
                ).pack()
                ctk.CTkLabel(
                    cell, text=k_title, text_color="#90A4AE", font=ctk.CTkFont(size=11)
                ).pack()

            # 3. Per-Table Change Cards
            tbl_frame = ctk.CTkFrame(self, corner_radius=8)
            tbl_frame.grid(row=2, column=0, padx=16, pady=6, sticky="nsew")
            tbl_frame.grid_columnconfigure(0, weight=1)
            tbl_frame.grid_rowconfigure(1, weight=1)

            ctk.CTkLabel(
                tbl_frame,
                text="Per-Table Database Schema Changes",
                font=ctk.CTkFont(size=13, weight="bold"),
                anchor="w",
            ).grid(row=0, column=0, padx=12, pady=(8, 4), sticky="ew")

            scroll = ctk.CTkScrollableFrame(tbl_frame, corner_radius=6)
            scroll.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="nsew")
            scroll.grid_columnconfigure(0, weight=1)

            if not rec.table_notes:
                ctk.CTkLabel(
                    scroll,
                    text=(
                        "No binary database (db/*_tables/*) changes — PFH5 header timestamp "
                        "and Mod pack-type flags were normalized."
                    ),
                    text_color="#B0BEC5",
                    anchor="w",
                ).grid(row=0, column=0, padx=10, pady=10, sticky="ew")
            else:
                # Show changed tables first, then already-current tables
                ordered_notes = sorted(
                    rec.table_notes,
                    key=lambda item: (0 if item.action != "up_to_date" else 1, item.internal_path),
                )
                for r_i, n in enumerate(ordered_notes):
                    card_bg = "#252B33" if n.action != "up_to_date" else "#1D2127"
                    card = ctk.CTkFrame(scroll, fg_color=card_bg, corner_radius=6)
                    card.grid(row=r_i, column=0, padx=4, pady=3, sticky="ew")
                    card.grid_columnconfigure(0, weight=1)

                    ver_str = (
                        f"v{n.old_version} -> v{n.target_version}"
                        if n.old_version != n.target_version
                        else f"v{n.target_version}"
                    )
                    head_line = (
                        f"{n.internal_path}    [{ver_str}  |  {n.row_count} row(s)  |  {n.action}]"
                    )
                    ctk.CTkLabel(
                        card,
                        text=head_line,
                        font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
                        anchor="w",
                    ).grid(row=0, column=0, padx=10, pady=(6, 2), sticky="ew")

                    details: List[str] = []
                    if n.note:
                        details.append(n.note)
                    if n.added_columns:
                        details.append(f"Added Columns (+{len(n.added_columns)}): {', '.join(n.added_columns)}")
                    if n.removed_columns:
                        details.append(
                            f"Removed Columns (-{len(n.removed_columns)}): {', '.join(n.removed_columns)}"
                        )
                    if details:
                        ctk.CTkLabel(
                            card,
                            text="\n".join(details),
                            justify="left",
                            anchor="w",
                            text_color="#B0BEC5",
                            font=ctk.CTkFont(size=11),
                        ).grid(row=1, column=0, padx=10, pady=(0, 6), sticky="ew")

            # 4. Git `manifest.json` Diff Box
            diff_outer = ctk.CTkFrame(self, corner_radius=8)
            diff_outer.grid(row=3, column=0, padx=16, pady=(4, 6), sticky="nsew")
            diff_outer.grid_columnconfigure(0, weight=1)
            diff_outer.grid_rowconfigure(1, weight=1)

            ctk.CTkLabel(
                diff_outer,
                text="Git Vault Diff (`manifest.json`)",
                font=ctk.CTkFont(size=12, weight="bold"),
                anchor="w",
            ).grid(row=0, column=0, padx=12, pady=(6, 2), sticky="ew")

            diff_box = ctk.CTkTextbox(
                diff_outer, height=130, font=ctk.CTkFont(family="Consolas", size=11)
            )
            diff_box.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="nsew")
            diff_box.insert("1.0", manifest_diff or "No manifest diff available.")
            diff_box.configure(state="disabled")

            # 5. Footer Buttons
            footer = ctk.CTkFrame(self, fg_color="transparent")
            footer.grid(row=4, column=0, padx=16, pady=(4, 14), sticky="ew")
            footer.grid_columnconfigure(0, weight=1)

            ctk.CTkButton(
                footer,
                text="Copy Resume to Clipboard",
                fg_color="#00695C",
                hover_color="#004D40",
                width=200,
                command=self._copy_summary,
            ).grid(row=0, column=1, padx=(0, 8))

            ctk.CTkButton(footer, text="Close", width=110, command=self.destroy).grid(
                row=0, column=2
            )

        def _copy_summary(self) -> None:
            lines = [
                f"Mod {self._rec.workshop_mod_id} — {self._rec.pack_filename} ({self._rec.migration_status.value})",
                f"Commit: {self._rec.git_short_hash} ({self._rec.git_tag})",
                f"Timestamp: {_fmt_epoch(self._rec.old_timestamp)} -> {_fmt_epoch(self._rec.new_timestamp)}",
                "",
                "Table Notes:",
            ]
            for n in self._rec.table_notes:
                lines.append(
                    f"  - {n.internal_path}: v{n.old_version}->v{n.target_version} "
                    f"({n.row_count} rows) [{n.action}] {n.note}"
                )
            self.clipboard_clear()
            self.clipboard_append("\n".join(lines))

    # ------------------------------------------------------------------------
    # Dialog 3 (Feature 2.2 - Screen 2): Complex Situation & LLM Prompt Assistant
    # ------------------------------------------------------------------------

    class ComplexReviewLLMDialog(ctk.CTkToplevel):
        """
        Dedicated escalation window explaining complex schema situations in detail,
        providing step-by-step instructions, a copy-ready schema-grounded LLM prompt,
        and direct paste-back TSV compilation into the `.pack`.
        """

        def __init__(
            self,
            parent_dialog: ctk.CTkToplevel,
            app_ref: "ModUpdaterApp",
            rec: ModMigrationRecord,
            note: Any,
        ) -> None:
            super().__init__(parent_dialog)
            self.title(f"Complex Review & LLM Assistant — {note.internal_path}")
            self.geometry("1040x800")
            self.minsize(880, 640)
            self.transient(parent_dialog)
            self.grab_set()

            self._parent_dialog = parent_dialog
            self._app_ref = app_ref
            self._rec = rec
            self._note = note

            orch = app_ref._make_orchestrator()
            vault_pack = orch.git_manager.mod_repo_dir(rec.workshop_mod_id) / rec.pack_filename
            self._guide = build_complex_situation_guide(
                mod_id=rec.workshop_mod_id,
                pack_filename=rec.pack_filename,
                vault_pack_path=vault_pack,
                note=note,
                schema_db=orch.schema_migrator.schema_db,
            )

            self.grid_columnconfigure(0, weight=1)
            self.grid_rowconfigure(2, weight=3)
            self.grid_rowconfigure(3, weight=2)

            # 1. Situation Explanation Banner
            exp_frame = ctk.CTkFrame(self, corner_radius=8)
            exp_frame.grid(row=0, column=0, padx=16, pady=(14, 6), sticky="ew")
            exp_frame.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                exp_frame,
                text=f"{self._guide.headline}   [{self._guide.complexity_level}]",
                font=ctk.CTkFont(size=15, weight="bold"),
                text_color="#FFCC80",
                anchor="w",
            ).grid(row=0, column=0, padx=14, pady=(10, 4), sticky="ew")

            explanation_body = (
                f"What Happened:\n  {self._guide.what_happened}\n\n"
                f"Why Automated Migration Paused:\n  {self._guide.why_auto_stopped}"
            )
            ctk.CTkLabel(
                exp_frame,
                text=explanation_body,
                justify="left",
                anchor="w",
                wraplength=980,
                text_color="#ECEFF1",
                font=ctk.CTkFont(size=12),
            ).grid(row=1, column=0, padx=14, pady=(0, 10), sticky="ew")

            # 2. Step-by-Step Instructions Panel
            steps_frame = ctk.CTkFrame(self, fg_color="#1C2026", corner_radius=8)
            steps_frame.grid(row=1, column=0, padx=16, pady=4, sticky="ew")
            steps_frame.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                steps_frame,
                text="Step-by-Step Resolution Instructions",
                font=ctk.CTkFont(size=13, weight="bold"),
                anchor="w",
            ).grid(row=0, column=0, padx=14, pady=(8, 2), sticky="ew")

            ctk.CTkLabel(
                steps_frame,
                text="\n".join(self._guide.recommended_steps),
                justify="left",
                anchor="w",
                wraplength=980,
                text_color="#B0BEC5",
                font=ctk.CTkFont(size=12),
            ).grid(row=1, column=0, padx=14, pady=(0, 8), sticky="ew")

            # 3. Generated LLM Prompt Box + Copy / Export TSV Controls
            prompt_outer = ctk.CTkFrame(self, corner_radius=8)
            prompt_outer.grid(row=2, column=0, padx=16, pady=6, sticky="nsew")
            prompt_outer.grid_columnconfigure(0, weight=1)
            prompt_outer.grid_rowconfigure(1, weight=1)

            prompt_hdr = ctk.CTkFrame(prompt_outer, fg_color="transparent")
            prompt_hdr.grid(row=0, column=0, padx=10, pady=(8, 4), sticky="ew")
            prompt_hdr.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                prompt_hdr,
                text="Ready-to-Use LLM Prompt (Includes v_old & v_target Schemas + Mod Rows):",
                font=ctk.CTkFont(size=13, weight="bold"),
                anchor="w",
            ).grid(row=0, column=0, sticky="w")

            self.copy_prompt_btn = ctk.CTkButton(
                prompt_hdr,
                text="Copy LLM Prompt to Clipboard",
                fg_color="#00695C",
                hover_color="#004D40",
                width=220,
                command=self._copy_prompt,
            )
            self.copy_prompt_btn.grid(row=0, column=1, padx=(8, 4))

            if self._guide.exported_tsv:
                ctk.CTkButton(
                    prompt_hdr,
                    text="Save Raw .tsv...",
                    width=130,
                    fg_color="#37474F",
                    command=self._export_tsv_file,
                ).grid(row=0, column=2, padx=(4, 0))

            self.prompt_box = ctk.CTkTextbox(
                prompt_outer, font=ctk.CTkFont(family="Consolas", size=11)
            )
            self.prompt_box.grid(row=1, column=0, padx=10, pady=(0, 8), sticky="nsew")
            self.prompt_box.insert("1.0", self._guide.llm_prompt)

            # 4. Paste LLM-Resolved TSV & Compile Directly Back Into Pack
            apply_outer = ctk.CTkFrame(self, corner_radius=8)
            apply_outer.grid(row=3, column=0, padx=16, pady=6, sticky="nsew")
            apply_outer.grid_columnconfigure(0, weight=1)
            apply_outer.grid_rowconfigure(1, weight=1)

            apply_hdr = ctk.CTkFrame(apply_outer, fg_color="transparent")
            apply_hdr.grid(row=0, column=0, padx=10, pady=(8, 4), sticky="ew")
            apply_hdr.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                apply_hdr,
                text="Apply LLM-Resolved RPFM TSV (Paste LLM TSV output or load .tsv file):",
                font=ctk.CTkFont(size=12, weight="bold"),
                anchor="w",
            ).grid(row=0, column=0, sticky="w")

            ctk.CTkButton(
                apply_hdr,
                text="Load .tsv File...",
                width=130,
                fg_color="#37474F",
                command=self._load_tsv_file,
            ).grid(row=0, column=1)

            self.tsv_input_box = ctk.CTkTextbox(
                apply_outer, height=110, font=ctk.CTkFont(family="Consolas", size=11)
            )
            self.tsv_input_box.grid(row=1, column=0, padx=10, pady=(0, 8), sticky="nsew")

            # 5. Footer
            footer = ctk.CTkFrame(self, fg_color="transparent")
            footer.grid(row=4, column=0, padx=16, pady=(4, 14), sticky="ew")
            footer.grid_columnconfigure(0, weight=1)

            ctk.CTkButton(
                footer, text="Back to Manual Review", fg_color="#455A64", width=175, command=self.destroy
            ).grid(row=0, column=1, padx=(0, 8))

            compile_btn = ctk.CTkButton(
                footer,
                text="Encode TSV, Commit to Git & Redeploy",
                fg_color="#2E7D32",
                hover_color="#1B5E20",
                width=270,
                state="normal" if self._guide.can_import_tsv else "disabled",
                command=self._apply_resolved_tsv,
            )
            compile_btn.grid(row=0, column=2)

        def _copy_prompt(self) -> None:
            text = self.prompt_box.get("1.0", "end-1c")
            self.clipboard_clear()
            self.clipboard_append(text)
            self.copy_prompt_btn.configure(text="Copied to Clipboard!")
            self.after(
                1800,
                lambda: self.copy_prompt_btn.configure(text="Copy LLM Prompt to Clipboard"),
            )

        def _export_tsv_file(self) -> None:
            default_name = f"{Path(self._note.internal_path).name}.tsv"
            chosen = filedialog.asksaveasfilename(
                parent=self,
                initialfile=default_name,
                defaultextension=".tsv",
                filetypes=[("RPFM TSV", "*.tsv"), ("All Files", "*.*")],
            )
            if chosen:
                Path(chosen).write_text(self._guide.exported_tsv, encoding="utf-8")

        def _load_tsv_file(self) -> None:
            chosen = filedialog.askopenfilename(
                parent=self,
                filetypes=[("RPFM TSV", "*.tsv"), ("Text Files", "*.txt"), ("All Files", "*.*")],
            )
            if chosen:
                content = Path(chosen).read_text(encoding="utf-8")
                self.tsv_input_box.delete("1.0", "end")
                self.tsv_input_box.insert("1.0", content)

        def _apply_resolved_tsv(self) -> None:
            tsv_text = self.tsv_input_box.get("1.0", "end-1c").strip()
            if not tsv_text:
                messagebox.showwarning(
                    "Empty TSV",
                    "Paste the corrected RPFM TSV output from the LLM first.",
                    parent=self,
                )
                return
            decisions = {self._note.internal_path: ResolutionAction.APPLY_TSV}
            tsv_map = {self._note.internal_path: tsv_text}
            self.destroy()
            if self._parent_dialog.winfo_exists():
                self._parent_dialog.destroy()
            self._app_ref.execute_manual_resolution(self._rec, decisions, tsv_map)

    # ------------------------------------------------------------------------
    # Dialog 4 (Feature 2.2 - Screen 1): Manual Review — Resolution Choices
    # ------------------------------------------------------------------------

    class ManualReviewResolverDialog(ctk.CTkToplevel):
        """
        Interactive Manual Review screen opened when clicking a `Manual Review` badge:
          - Presents concrete per-table resolution choices (`Auto-Unique Keys`, `Deduplicate Keys`,
            `Keep Custom Table & Approve`, `Prune Obsolete Table`).
          - Escalates complex tables to `ComplexReviewLLMDialog` (situation guide + LLM prompt).
        """

        def __init__(
            self,
            parent: "ModUpdaterApp",
            rec: ModMigrationRecord,
        ) -> None:
            super().__init__(parent)
            self.title(f"Manual Review Resolution — Mod {rec.workshop_mod_id} ({rec.pack_filename})")
            self.geometry("1000x680")
            self.minsize(840, 520)
            self.transient(parent)
            self.grab_set()

            self._app = parent
            self._rec = rec
            orch = parent._make_orchestrator()
            self._schema_db = orch.schema_migrator.schema_db

            self.grid_columnconfigure(0, weight=1)
            self.grid_rowconfigure(2, weight=1)

            # Header
            hdr = ctk.CTkFrame(self, corner_radius=8)
            hdr.grid(row=0, column=0, padx=16, pady=(14, 6), sticky="ew")
            hdr.grid_columnconfigure(0, weight=1)

            ctk.CTkLabel(
                hdr,
                text=f"Manual Review Resolution — {rec.pack_filename}  [Mod {rec.workshop_mod_id}]",
                font=ctk.CTkFont(size=16, weight="bold"),
                text_color="#FFE0B2",
                anchor="w",
            ).grid(row=0, column=0, padx=14, pady=(10, 2), sticky="ew")

            ctk.CTkLabel(
                hdr,
                text=(
                    "Choose how to resolve each flagged database table below, or click "
                    "'Complex Review & LLM Prompt →' for a full explanation, instructions, and an LLM prompt."
                ),
                text_color="#B0BEC5",
                anchor="w",
            ).grid(row=1, column=0, padx=14, pady=(0, 10), sticky="ew")

            # Missing schema banner if schema_wh3.ron wasn't loaded
            if self._schema_db is None:
                warn_bar = ctk.CTkFrame(self, fg_color="#4E342E", corner_radius=8)
                warn_bar.grid(row=1, column=0, padx=16, pady=4, sticky="ew")
                warn_bar.grid_columnconfigure(0, weight=1)
                ctk.CTkLabel(
                    warn_bar,
                    text="schema_wh3.ron is not loaded yet! Download the official schema first to migrate DB tables automatically.",
                    text_color="#FFCCBC",
                    anchor="w",
                ).grid(row=0, column=0, padx=12, pady=8, sticky="ew")
                ctk.CTkButton(
                    warn_bar,
                    text="Download Schema Now",
                    fg_color="#00695C",
                    width=175,
                    command=self._download_schema_and_close,
                ).grid(row=0, column=1, padx=12, pady=8)

            # Scrollable list of flagged tables + choice menus
            scroll = ctk.CTkScrollableFrame(self, corner_radius=8)
            scroll.grid(row=2, column=0, padx=16, pady=6, sticky="nsew")
            scroll.grid_columnconfigure(0, weight=1)

            review_tables = rec.manual_review_tables()
            self._choice_vars: Dict[str, Tuple[Any, Dict[str, ResolutionAction]]] = {}

            if not review_tables:
                ctk.CTkLabel(
                    scroll,
                    text=f"Diagnostic message: {rec.message or 'No individual DB tables listed.'}",
                    anchor="w",
                ).grid(row=0, column=0, padx=12, pady=12, sticky="ew")
            else:
                for idx_t, tnote in enumerate(review_tables):
                    spec = analyze_manual_review_table(tnote, self._schema_db)
                    card = ctk.CTkFrame(scroll, fg_color="#23272E", corner_radius=8)
                    card.grid(row=idx_t, column=0, padx=6, pady=6, sticky="ew")
                    card.grid_columnconfigure(0, weight=1)

                    top_row = ctk.CTkFrame(card, fg_color="transparent")
                    top_row.grid(row=0, column=0, padx=12, pady=(10, 2), sticky="ew")
                    top_row.grid_columnconfigure(0, weight=1)

                    ctk.CTkLabel(
                        top_row,
                        text=(
                            f"{tnote.internal_path}   "
                            f"[v{tnote.old_version} -> v{tnote.target_version}  |  {tnote.row_count} row(s)]"
                        ),
                        font=ctk.CTkFont(family="Consolas", size=12, weight="bold"),
                        anchor="w",
                    ).grid(row=0, column=0, sticky="w")

                    ctk.CTkButton(
                        top_row,
                        text="Complex Review & LLM Prompt →",
                        fg_color="#E65100",
                        hover_color="#BF360C",
                        width=235,
                        height=28,
                        command=lambda n=tnote: ComplexReviewLLMDialog(
                            self, self._app, self._rec, n
                        ),
                    ).grid(row=0, column=1, padx=(8, 0))

                    ctk.CTkLabel(
                        card,
                        text=f"Issue: {tnote.note}",
                        text_color="#FFCC80",
                        justify="left",
                        anchor="w",
                        wraplength=900,
                    ).grid(row=1, column=0, padx=12, pady=(2, 6), sticky="ew")

                    choice_row = ctk.CTkFrame(card, fg_color="transparent")
                    choice_row.grid(row=2, column=0, padx=12, pady=(0, 10), sticky="ew")
                    choice_row.grid_columnconfigure(1, weight=1)

                    ctk.CTkLabel(
                        choice_row, text="Resolution Choice:", width=130, anchor="w"
                    ).grid(row=0, column=0, padx=(0, 8), sticky="w")

                    labels: List[str] = []
                    label_to_action: Dict[str, ResolutionAction] = {}
                    default_label = ""
                    for act_enum, act_desc in spec.available_actions:
                        labels.append(act_desc)
                        label_to_action[act_desc] = act_enum
                        if act_enum == spec.recommended_action:
                            default_label = act_desc
                    if not default_label and labels:
                        default_label = labels[0]

                    var = ctk.StringVar(value=default_label)
                    ctk.CTkOptionMenu(
                        choice_row,
                        variable=var,
                        values=labels,
                        dynamic_resizing=False,
                        width=680,
                    ).grid(row=0, column=1, sticky="ew")

                    self._choice_vars[tnote.internal_path] = (var, label_to_action)

            # Footer Buttons
            footer = ctk.CTkFrame(self, fg_color="transparent")
            footer.grid(row=3, column=0, padx=16, pady=(6, 14), sticky="ew")
            footer.grid_columnconfigure(0, weight=1)

            ctk.CTkButton(
                footer, text="Cancel", fg_color="#455A64", width=110, command=self.destroy
            ).grid(row=0, column=1, padx=(0, 8))

            ctk.CTkButton(
                footer,
                text="Apply Choices, Commit to Git & Redeploy",
                fg_color="#2E7D32",
                hover_color="#1B5E20",
                width=280,
                state="normal" if self._choice_vars else "disabled",
                command=self._apply_choices,
            ).grid(row=0, column=2)

        def _download_schema_and_close(self) -> None:
            self.destroy()
            self._app.start_fetch_schema()

        def _apply_choices(self) -> None:
            decisions: Dict[str, ResolutionAction] = {}
            for path_k, (var, mapping) in self._choice_vars.items():
                chosen_lbl = var.get()
                if chosen_lbl in mapping:
                    decisions[path_k] = mapping[chosen_lbl]
            self.destroy()
            self._app.execute_manual_resolution(self._rec, decisions, None)

    # ------------------------------------------------------------------------
    # Main Application Window
    # ------------------------------------------------------------------------

    class ModUpdaterApp(ctk.CTk):
        """Main Desktop GUI window for TTW3 Mod Updater & Per-Mod Git Vault."""

        def __init__(self) -> None:
            super().__init__()
            self.title("TTW3 Mod Updater & Per-Mod Git Vault")
            self.geometry("1380x850")
            self.minsize(1140, 680)

            init_data_dir, _ = resolve_game_data_folder(
                preferred_path=args.game_data_dir,
                workshop_dir=args.workshop_dir,
                fallback_dir=DEFAULT_FALLBACK_DATA_DIR,
            )
            init_rpfm = find_rpfm_cli(args.rpfm_cli_path)
            init_schema = find_schema_wh3_ron(args.schema_path)

            self.workshop_var = ctk.StringVar(value=str(args.workshop_dir))
            self.gamedata_var = ctk.StringVar(value=str(init_data_dir))
            self.vault_var = ctk.StringVar(value=str(Path(args.vault_dir).resolve()))
            self.rpfm_var = ctk.StringVar(value=str(init_rpfm) if init_rpfm else "")
            self.schema_var = ctk.StringVar(value=str(init_schema) if init_schema else "")
            self.search_var = ctk.StringVar(value="")
            self.filter_var = ctk.StringVar(value="All Mods")
            self.deploy_var = ctk.BooleanVar(value=not args.no_deploy)
            self.only_changed_deploy_var = ctk.BooleanVar(value=not args.deploy_unchanged)

            # Feature 1: Active column sort state
            self._sort_col: str = "mod_id"
            self._sort_desc: bool = False
            self._header_buttons: Dict[str, Tuple[Any, str]] = {}

            self._ui_queue: "queue.Queue[Tuple[str, object]]" = queue.Queue()
            self._cancel_event = threading.Event()
            self._worker_running = False

            self._discovered: List[Tuple[PackInspectionResult, ModGitStatus]] = []
            self._records_by_key: Dict[Tuple[str, str], ModMigrationRecord] = {}
            self._row_widgets: Dict[Tuple[str, str], Dict[str, Any]] = {}
            self._visible_row_keys: set[Tuple[str, str]] = set()
            self._search_after_id: Optional[str] = None

            self._build_layout()
            self.after(100, self._poll_ui_queue)
            self.after(250, self.start_scan)

        def _build_layout(self) -> None:
            self.grid_columnconfigure(0, weight=1)
            self.grid_rowconfigure(2, weight=3)
            self.grid_rowconfigure(4, weight=1)

            # 1. Configuration Panel
            cfg_frame = ctk.CTkFrame(self, corner_radius=8)
            cfg_frame.grid(row=0, column=0, padx=14, pady=(12, 6), sticky="ew")
            cfg_frame.grid_columnconfigure(1, weight=1)
            cfg_frame.grid_columnconfigure(4, weight=1)

            self._add_path_field(
                cfg_frame, 0, 0, "Workshop Source:", self.workshop_var, dir_mode=True
            )
            self._add_path_field(
                cfg_frame, 0, 3, "TTW3 Data Folder:", self.gamedata_var, dir_mode=True
            )
            self._add_path_field(
                cfg_frame, 1, 0, "rpfm_cli.exe Path:", self.rpfm_var, dir_mode=False
            )
            self._add_path_field(
                cfg_frame, 1, 3, "schema_wh3.ron:", self.schema_var, dir_mode=False
            )

            ctk.CTkButton(
                cfg_frame,
                text="Download Official Schema",
                width=175,
                fg_color="#00695C",
                hover_color="#004D40",
                command=self.start_fetch_schema,
            ).grid(row=1, column=6, padx=(6, 10), pady=5)

            # 2. Action Toolbar & Summary Counters
            bar = ctk.CTkFrame(self, corner_radius=8)
            bar.grid(row=1, column=0, padx=14, pady=6, sticky="ew")
            bar.grid_columnconfigure(5, weight=1)

            self.scan_btn = ctk.CTkButton(
                bar, text="Scan Workshop", width=135, command=self.start_scan
            )
            self.scan_btn.grid(row=0, column=0, padx=(10, 6), pady=8)

            self.update_btn = ctk.CTkButton(
                bar,
                text="Batch Update Filtered",
                width=170,
                fg_color="#2E7D32",
                hover_color="#1B5E20",
                command=self.start_batch_update,
            )
            self.update_btn.grid(row=0, column=1, padx=6, pady=8)

            self.cancel_btn = ctk.CTkButton(
                bar,
                text="Stop",
                width=75,
                fg_color="#C62828",
                hover_color="#8E0000",
                state="disabled",
                command=self._request_cancel,
            )
            self.cancel_btn.grid(row=0, column=2, padx=6, pady=8)

            deploy_opts = ctk.CTkFrame(bar, fg_color="transparent")
            deploy_opts.grid(row=0, column=3, padx=8, pady=4)
            ctk.CTkCheckBox(
                deploy_opts, text="Deploy *_UPDATED.pack & Thumb", variable=self.deploy_var
            ).grid(row=0, column=0, sticky="w")
            ctk.CTkCheckBox(
                deploy_opts,
                text="Only deploy changed (skip No DB Changes)",
                variable=self.only_changed_deploy_var,
            ).grid(row=1, column=0, sticky="w")

            ctk.CTkOptionMenu(
                bar,
                variable=self.filter_var,
                values=FILTER_MODES,
                width=185,
                command=lambda _v: self._apply_table_view(reset_scroll=True),
            ).grid(row=0, column=4, padx=6, pady=8)

            search_entry = ctk.CTkEntry(
                bar,
                textvariable=self.search_var,
                placeholder_text="Filter by Mod ID or .pack filename...",
                width=240,
            )
            search_entry.grid(row=0, column=5, padx=6, pady=8, sticky="ew")
            search_entry.bind("<KeyRelease>", lambda _e: self._schedule_table_refresh())

            self.kpi_lbl = ctk.CTkLabel(
                bar,
                text="Mods: 0 | DB: 0 | Updated: 0 | Review: 0 | Errors: 0",
                font=ctk.CTkFont(size=12, weight="bold"),
            )
            self.kpi_lbl.grid(row=0, column=6, padx=(8, 12), pady=8)

            # 3. Mod Table (Clickable Spreadsheet Column Headers + Scrollable Body)
            table_outer = ctk.CTkFrame(self, corner_radius=8)
            table_outer.grid(row=2, column=0, padx=14, pady=6, sticky="nsew")
            table_outer.grid_columnconfigure(0, weight=1)
            table_outer.grid_rowconfigure(1, weight=1)

            hdr_row = ctk.CTkFrame(table_outer, fg_color="#1C2026", corner_radius=6, height=36)
            hdr_row.grid(row=0, column=0, padx=6, pady=(6, 2), sticky="ew")
            for col_i, (col_key, title, width) in enumerate(SORTABLE_COLUMNS):
                hdr_btn = ctk.CTkButton(
                    hdr_row,
                    text=title,
                    width=width,
                    height=28,
                    anchor="w",
                    fg_color="transparent",
                    hover_color="#2C333D",
                    text_color="#ECEFF1",
                    corner_radius=4,
                    cursor="hand2",
                    font=ctk.CTkFont(size=12, weight="bold"),
                    command=lambda ck=col_key: self._on_column_header_click(ck),
                )
                sticky_mode = "ew" if col_i == 1 else "w"
                hdr_btn.grid(row=0, column=col_i, padx=4, pady=4, sticky=sticky_mode)
                self._header_buttons[col_key] = (hdr_btn, title)
            hdr_row.grid_columnconfigure(1, weight=1)
            self._refresh_header_sort_indicators()

            self.table_scroll = ctk.CTkScrollableFrame(table_outer, corner_radius=6)
            self.table_scroll.grid(row=1, column=0, padx=6, pady=(0, 6), sticky="nsew")
            self.table_scroll.grid_columnconfigure(1, weight=1)

            # 4. Progress Bar
            prog_frame = ctk.CTkFrame(self, fg_color="transparent")
            prog_frame.grid(row=3, column=0, padx=14, pady=(2, 2), sticky="ew")
            prog_frame.grid_columnconfigure(0, weight=1)

            self.progress_bar = ctk.CTkProgressBar(prog_frame)
            self.progress_bar.grid(row=0, column=0, padx=(0, 10), sticky="ew")
            self.progress_bar.set(0.0)

            self.progress_lbl = ctk.CTkLabel(prog_frame, text="Idle", width=260, anchor="e")
            self.progress_lbl.grid(row=0, column=1)

            # 5. Live Execution Log Console
            self.log_box = ctk.CTkTextbox(
                self, height=135, font=ctk.CTkFont(family="Consolas", size=12)
            )
            self.log_box.grid(row=4, column=0, padx=14, pady=(4, 12), sticky="nsew")
            self._append_log(
                "TTW3 Mod Updater initialized. Tip: Click any column header to sort (▲/▼), "
                "or click an 'Updated' / 'Manual Review' status badge to inspect or resolve changes."
            )

        def _on_column_header_click(self, col_key: str) -> None:
            """Toggle Ascending ▲ / Descending ▼ sort on the clicked column header."""
            if self._sort_col == col_key:
                self._sort_desc = not self._sort_desc
            else:
                self._sort_col = col_key
                self._sort_desc = False
            self._refresh_header_sort_indicators()
            self._apply_table_view(reset_scroll=False)

        def _refresh_header_sort_indicators(self) -> None:
            arrow = " ▼" if self._sort_desc else " ▲"
            for ck, (btn, base_title) in self._header_buttons.items():
                if ck == self._sort_col:
                    btn.configure(
                        text=f"{base_title}{arrow}",
                        fg_color="#263238",
                        text_color="#80CBC4",
                    )
                else:
                    btn.configure(
                        text=base_title,
                        fg_color="transparent",
                        text_color="#ECEFF1",
                    )

        def _add_path_field(
            self,
            parent: Any,
            row: int,
            col_start: int,
            label_text: str,
            var: Any,
            dir_mode: bool,
        ) -> None:
            ctk.CTkLabel(parent, text=label_text, width=120, anchor="w").grid(
                row=row, column=col_start, padx=(10, 4), pady=5, sticky="w"
            )
            ctk.CTkEntry(parent, textvariable=var).grid(
                row=row, column=col_start + 1, padx=4, pady=5, sticky="ew"
            )

            def browse() -> None:
                chosen = (
                    filedialog.askdirectory(initialdir=var.get() or ".")
                    if dir_mode
                    else filedialog.askopenfilename(initialdir=".")
                )
                if chosen:
                    var.set(chosen)

            ctk.CTkButton(parent, text="...", width=36, command=browse).grid(
                row=row, column=col_start + 2, padx=(2, 8), pady=5
            )

        def _make_orchestrator(self, lazy_schema: bool = False) -> BatchUpdateOrchestrator:
            return BatchUpdateOrchestrator(
                workshop_dir=self.workshop_var.get().strip(),
                game_data_dir=self.gamedata_var.get().strip() or None,
                vault_dir=self.vault_var.get().strip() or "./mod_git_vault",
                schema_path=self.schema_var.get().strip() or None,
                rpfm_cli_path=self.rpfm_var.get().strip() or None,
                report_dir=".",
                auto_fetch_schema=False,
                lazy_schema=lazy_schema,
            )

        def _set_busy(self, busy: bool, status_text: str = "") -> None:
            self._worker_running = busy
            state_normal = "disabled" if busy else "normal"
            self.scan_btn.configure(state=state_normal)
            self.update_btn.configure(state=state_normal)
            self.cancel_btn.configure(state="normal" if busy else "disabled")
            if status_text:
                self.progress_lbl.configure(text=status_text)

        def _request_cancel(self) -> None:
            self._cancel_event.set()
            self._append_log("Cancellation requested — finishing active mod...")

        def _append_log(self, message: str) -> None:
            ts = dt.datetime.now().strftime("%H:%M:%S")
            self.log_box.insert("end", f"[{ts}] {message}\n")
            self.log_box.see("end")

        # --- Click Handler for Migration Status Badges (Feature 2.1 & 2.2) ---

        def on_status_badge_click(self, pack: PackInspectionResult, git_st: ModGitStatus) -> None:
            if self._worker_running:
                return
            key = (pack.workshop_mod_id, pack.pack_filename)
            rec = self._records_by_key.get(key)
            status_val = effective_row_status(pack, rec)

            if status_val == MigrationStatus.UPDATED.value and rec is not None:
                orch = self._make_orchestrator(lazy_schema=True)
                diff_txt = orch.git_manager.get_manifest_diff(pack.workshop_mod_id)
                UpdatedSummaryDialog(self, rec, diff_txt)
                return

            if status_val == MigrationStatus.MANUAL_REVIEW.value and rec is not None:
                ManualReviewResolverDialog(self, rec)
                return

            if status_val == MigrationStatus.NO_DB_CHANGES.value and rec is not None:
                orch = self._make_orchestrator(lazy_schema=True)
                diff_txt = orch.git_manager.get_manifest_diff(pack.workshop_mod_id)
                UpdatedSummaryDialog(self, rec, diff_txt)
                return

            if status_val == MigrationStatus.ERROR.value:
                detail = (
                    rec.message
                    if rec and rec.message
                    else (pack.error_message or "Corrupted or non-PFH5 packfile.")
                )
                messagebox.showerror(
                    f"Pack Error — {pack.pack_filename}",
                    f"Mod ID: {pack.workshop_mod_id}\nFile: {pack.pack_filename}\n\n{detail}",
                )
                return

            messagebox.showinfo(
                f"Status: {status_val}",
                f"Mod {pack.workshop_mod_id} ({pack.pack_filename}) is currently `{status_val}`.\n\n"
                "Run 'Batch Update Filtered' to migrate this mod and inspect its changes.",
            )

        def execute_manual_resolution(
            self,
            rec: ModMigrationRecord,
            decisions: Dict[str, ResolutionAction],
            tsv_overrides: Optional[Dict[str, str]],
        ) -> None:
            if self._worker_running:
                return
            self._set_busy(True, f"Resolving Manual Review for {rec.workshop_mod_id}...")

            def worker() -> None:
                try:
                    orch = self._make_orchestrator()
                    updated_rec, new_git_st = apply_manual_resolutions(
                        mod_id=rec.workshop_mod_id,
                        pack_filename=rec.pack_filename,
                        record=rec,
                        decisions=decisions,
                        tsv_overrides=tsv_overrides,
                        git_manager=orch.git_manager,
                        schema_db=orch.schema_migrator.schema_db,
                        game_data_dir=orch.game_data_dir,
                        workshop_dir=orch.workshop_dir,
                        deploy_to_game=self.deploy_var.get(),
                    )
                    # Persist updated record into migration_report.json & .md
                    saved_map = orch.reporter.load_records_map()
                    saved_map[(updated_rec.workshop_mod_id, updated_rec.pack_filename)] = (
                        updated_rec
                    )
                    orch.reporter.generate_reports(
                        records=list(saved_map.values()),
                        workshop_dir=orch.workshop_dir,
                        game_data_dir=orch.game_data_dir,
                        vault_dir=orch.vault_dir,
                        schema_path=orch.schema_migrator.schema_path,
                        rpfm_cli_path=orch.schema_migrator.rpfm_cli_path,
                    )
                    self._ui_queue.put(("manual_resolved", (updated_rec, new_git_st)))
                except Exception as exc:  # noqa: BLE001
                    self._ui_queue.put(("error_msg", f"Manual review resolution failed: {exc}"))

            threading.Thread(target=worker, daemon=True).start()

        # --- Background Actions ---

        def start_fetch_schema(self) -> None:
            if self._worker_running:
                return
            self._set_busy(True, "Downloading schema_wh3.ron...")

            def worker() -> None:
                try:
                    dest = (
                        Path(self.schema_var.get().strip())
                        if self.schema_var.get().strip()
                        else Path("./schemas/schema_wh3.ron")
                    )
                    saved = download_latest_wh3_schema(dest)
                    self._ui_queue.put(("schema_ok", str(saved)))
                except Exception as exc:  # noqa: BLE001
                    self._ui_queue.put(("error_msg", f"Schema download failed: {exc}"))

            threading.Thread(target=worker, daemon=True).start()

        def start_scan(self) -> None:
            if self._worker_running:
                return
            self._set_busy(True, "Scanning Workshop packs...")
            self.progress_bar.set(0.0)

            def worker() -> None:
                try:
                    orch = self._make_orchestrator(lazy_schema=True)
                    paired = orch.scan_mods(inspect_db_headers=False)
                    hydrated = orch.reporter.load_records_map()
                    self._ui_queue.put(("scan_done", (paired, hydrated)))
                except Exception as exc:  # noqa: BLE001
                    self._ui_queue.put(("error_msg", f"Scan error: {exc}"))

            threading.Thread(target=worker, daemon=True).start()

        def start_batch_update(self) -> None:
            if self._worker_running:
                return
            visible_packs = self._filtered_and_sorted_packs()
            if not visible_packs:
                messagebox.showinfo("No Mods Selected", "No .pack files match the current filter.")
                return

            self._cancel_event.clear()
            self._set_busy(True, f"Updating 0/{len(visible_packs)}...")
            self.progress_bar.set(0.0)
            packs_only = [p for p, _g in visible_packs]

            def worker() -> None:
                try:
                    orch = self._make_orchestrator()
                    records, json_p, md_p = orch.run_batch_update(
                        packs_to_process=packs_only,
                        deploy_to_game=self.deploy_var.get(),
                        skip_unchanged_deploy=self.only_changed_deploy_var.get(),
                        on_progress=lambda idx, tot, rec, msg: self._ui_queue.put(
                            ("row_progress", (idx, tot, rec))
                        ),
                        on_log=lambda line: self._ui_queue.put(("log", line)),
                        cancel_event=self._cancel_event,
                        max_workers=args.workers,
                    )
                    self._ui_queue.put(("batch_done", (records, json_p, md_p)))
                except Exception as exc:  # noqa: BLE001
                    self._ui_queue.put(("error_msg", f"Batch update failed: {exc}"))

            threading.Thread(target=worker, daemon=True).start()

        def open_rollback_dialog(self, mod_id: str, pack_filename: str) -> None:
            if self._worker_running:
                return
            orch = self._make_orchestrator(lazy_schema=True)
            commits = orch.git_manager.list_commits(mod_id)
            if not commits:
                messagebox.showwarning(
                    "Not Initialized",
                    f"Mod {mod_id} does not have a Git vault repository yet.",
                )
                return
            RollbackDialog(self, mod_id, pack_filename, commits, self._execute_rollback)

        def _execute_rollback(self, mod_id: str, target_ref: str) -> None:
            if self._worker_running:
                return
            self._set_busy(True, f"Rolling back {mod_id}...")

            def worker() -> None:
                try:
                    orch = self._make_orchestrator(lazy_schema=True)
                    st, deployed = orch.rollback_mod(
                        mod_id=mod_id,
                        commit_or_tag=target_ref,
                        deploy_to_game=self.deploy_var.get(),
                    )
                    self._ui_queue.put(("rollback_done", (mod_id, target_ref, st, deployed)))
                except Exception as exc:  # noqa: BLE001
                    self._ui_queue.put(("error_msg", f"Rollback failed for {mod_id}: {exc}"))

            threading.Thread(target=worker, daemon=True).start()

        # --- UI Queue & Table Rendering ---

        def _poll_ui_queue(self) -> None:
            try:
                while True:
                    kind, payload = self._ui_queue.get_nowait()
                    if kind == "log":
                        self._append_log(str(payload))
                    elif kind == "schema_ok":
                        self.schema_var.set(str(payload))
                        self._append_log(f"Loaded official TTW3 schema: {payload}")
                        self._set_busy(False, "Schema ready")
                    elif kind == "scan_done":
                        paired, hydrated = payload  # type: ignore[misc]
                        self._discovered = paired
                        self._records_by_key.clear()
                        # Keep hydrated records whose mod still has an active Git vault
                        for pk, gst in paired:
                            k = (pk.workshop_mod_id, pk.pack_filename)
                            if gst.initialized and k in hydrated:
                                self._records_by_key[k] = hydrated[k]
                        self._rebuild_table_rows()
                        self._update_kpis()
                        self._append_log(
                            f"Scan complete: {len(self._discovered)} .pack file(s) indexed."
                        )
                        self._set_busy(False, f"Discovered {len(self._discovered)} packs")
                    elif kind == "row_progress":
                        idx, tot, rec = payload  # type: ignore[misc]
                        key = (rec.workshop_mod_id, rec.pack_filename)
                        self._records_by_key[key] = rec
                        self._refresh_single_row(key, rec)
                        self._update_kpis()
                        frac = (idx / tot) if tot else 1.0
                        self.progress_bar.set(frac)
                        self.progress_lbl.configure(text=f"Processed {idx}/{tot}")
                    elif kind == "batch_done":
                        records, json_p, md_p = payload  # type: ignore[misc]
                        self.progress_bar.set(1.0)
                        if (
                            self._sort_col in {"status", "git_commit", "commits", "rollback"}
                            or self.filter_var.get() in {"Pending", "Updated", "Manual Review", "Errors / Category C", "No DB Changes"}
                        ):
                            self._apply_table_view(reset_scroll=False)
                        self._set_busy(False, f"Completed ({len(records)} packs)")
                        self._append_log(f"Saved reports -> {json_p.name} & {md_p.name}")
                    elif kind == "manual_resolved":
                        updated_rec, new_git_st = payload  # type: ignore[misc]
                        key = (updated_rec.workshop_mod_id, updated_rec.pack_filename)
                        self._records_by_key[key] = updated_rec
                        for idx_d, (pk, _old_st) in enumerate(self._discovered):
                            if pk.workshop_mod_id == updated_rec.workshop_mod_id:
                                self._discovered[idx_d] = (pk, new_git_st)
                        self._rebuild_table_rows()
                        self._update_kpis()
                        self._append_log(
                            f"[REVIEW] Mod {updated_rec.workshop_mod_id} ({updated_rec.pack_filename}) "
                            f"-> {updated_rec.migration_status.value} [{updated_rec.git_short_hash}]"
                        )
                        self._set_busy(False, f"Resolved {updated_rec.workshop_mod_id}")
                    elif kind == "rollback_done":
                        mod_id, ref, st, deployed = payload  # type: ignore[misc]
                        for idx_d, (pk, _old_st) in enumerate(self._discovered):
                            if pk.workshop_mod_id == mod_id:
                                self._discovered[idx_d] = (pk, st)
                                key = (mod_id, pk.pack_filename)
                                rec = ModMigrationRecord(
                                    workshop_mod_id=mod_id,
                                    pack_filename=pk.pack_filename,
                                    category=pk.category.value,
                                    pack_type=pk.header.pack_type_name if pk.header else "Mod",
                                    contents_summary=pk.contents_summary,
                                    db_count=pk.db_count,
                                    lua_count=pk.lua_count,
                                    asset_count=pk.ui_count + pk.asset_count,
                                    migration_status=MigrationStatus.ROLLED_BACK,
                                    git_commit_hash=st.current_commit,
                                    git_short_hash=st.short_commit,
                                    git_tag=st.latest_tag,
                                    git_total_commits=st.total_commits,
                                    message=f"Rolled back to {ref}",
                                )
                                self._records_by_key[key] = rec
                                self._refresh_single_row(key, rec)
                        dep_names = ", ".join(d.name for d in deployed) or "(vault only)"
                        self._append_log(
                            f"[ROLLBACK] Mod {mod_id} -> {st.short_commit} ({ref}); deployed: {dep_names}"
                        )
                        self._update_kpis()
                        self._set_busy(False, f"Rolled back {mod_id}")
                    elif kind == "error_msg":
                        self._append_log(f"[ERROR] {payload}")
                        self._set_busy(False, "Error")
                        messagebox.showerror("Operation Error", str(payload))
            except queue.Empty:
                pass
            self.after(80, self._poll_ui_queue)

        def _filtered_and_sorted_packs(self) -> List[Tuple[PackInspectionResult, ModGitStatus]]:
            filtered = filter_mod_rows(
                self._discovered,
                self._records_by_key,
                filter_mode=self.filter_var.get(),
                search_query=self.search_var.get(),
            )
            return sort_mod_rows(
                filtered,
                self._records_by_key,
                column_key=self._sort_col,
                descending=self._sort_desc,
            )

        def _schedule_table_refresh(self, delay_ms: int = 200) -> None:
            """Debounce search keystrokes so filtering runs once after the user pauses typing."""
            if self._search_after_id is not None:
                try:
                    self.after_cancel(self._search_after_id)
                except Exception:  # noqa: BLE001
                    pass
            self._search_after_id = self.after(
                delay_ms, lambda: self._apply_table_view(reset_scroll=True)
            )

        def _rebuild_table_rows(self) -> None:
            """Build the pooled row widgets once per scan, then display them in sorted/filtered order."""
            for child in self.table_scroll.winfo_children():
                child.destroy()
            self._row_widgets.clear()
            self._visible_row_keys.clear()

            for pack, git_st in self._discovered:
                key = (pack.workshop_mod_id, pack.pack_filename)
                rec = self._records_by_key.get(key)

                row_frame = ctk.CTkFrame(self.table_scroll, fg_color="#23272E", corner_radius=4)
                row_frame.grid_columnconfigure(1, weight=1)

                ctk.CTkLabel(row_frame, text=pack.workshop_mod_id, width=135, anchor="w").grid(
                    row=0, column=0, padx=6, pady=4, sticky="w"
                )
                ctk.CTkLabel(row_frame, text=pack.pack_filename, width=265, anchor="w").grid(
                    row=0, column=1, padx=6, pady=4, sticky="ew"
                )
                ctk.CTkLabel(row_frame, text=pack.category.value, width=105, anchor="w").grid(
                    row=0, column=2, padx=6, pady=4, sticky="w"
                )
                ctk.CTkLabel(row_frame, text=pack.contents_summary, width=195, anchor="w").grid(
                    row=0, column=3, padx=6, pady=4, sticky="w"
                )

                init_status = effective_row_status(pack, rec)
                pill_bg, pill_hover, pill_fg = STATUS_STYLES.get(
                    init_status, ("#3A3F4B", "#4B5262", "#FFFFFF")
                )
                status_btn = ctk.CTkButton(
                    row_frame,
                    text=status_button_label(init_status),
                    width=155,
                    height=26,
                    fg_color=pill_bg,
                    hover_color=pill_hover,
                    text_color=pill_fg,
                    corner_radius=6,
                    cursor="hand2",
                    command=lambda p_ref=pack, g_ref=git_st: self.on_status_badge_click(
                        p_ref, g_ref
                    ),
                )
                status_btn.grid(row=0, column=4, padx=6, pady=4, sticky="w")

                commit_short = rec.git_short_hash if rec else git_st.short_commit
                tag_txt = rec.git_tag if rec else git_st.latest_tag
                git_display = f"{commit_short} ({tag_txt})" if tag_txt else commit_short
                commit_lbl = ctk.CTkLabel(row_frame, text=git_display, width=185, anchor="w")
                commit_lbl.grid(row=0, column=5, padx=6, pady=4, sticky="w")

                total_c = rec.git_total_commits if rec else git_st.total_commits
                commits_lbl = ctk.CTkLabel(row_frame, text=str(total_c), width=85, anchor="w")
                commits_lbl.grid(row=0, column=6, padx=6, pady=4, sticky="w")

                rb_btn = ctk.CTkButton(
                    row_frame,
                    text="Rollback",
                    width=105,
                    height=26,
                    fg_color="#5E35B1" if total_c > 0 else "#37474F",
                    state="normal" if total_c > 0 else "disabled",
                    command=lambda m=pack.workshop_mod_id, fn=pack.pack_filename: (
                        self.open_rollback_dialog(m, fn)
                    ),
                )
                rb_btn.grid(row=0, column=7, padx=6, pady=4)

                self._row_widgets[key] = {
                    "frame": row_frame,
                    "bg": "#23272E",
                    "status_btn": status_btn,
                    "commit_lbl": commit_lbl,
                    "commits_lbl": commits_lbl,
                    "rb_btn": rb_btn,
                }

            self._apply_table_view(reset_scroll=True)

        def _apply_table_view(self, reset_scroll: bool = False) -> None:
            """Filter and reorder pooled row frames instantaneously via `grid_remove()` / `grid()`."""
            self._search_after_id = None
            if not self._row_widgets and self._discovered:
                self._rebuild_table_rows()
                return

            visible = self._filtered_and_sorted_packs()
            new_visible_keys: set[Tuple[str, str]] = set()

            for r_idx, (pack, git_st) in enumerate(visible):
                key = (pack.workshop_mod_id, pack.pack_filename)
                widgets = self._row_widgets.get(key)
                if widgets is None:
                    continue
                new_visible_keys.add(key)

                # Update row striping only when it actually changed
                desired_bg = "#23272E" if r_idx % 2 == 0 else "#1E2228"
                if widgets["bg"] != desired_bg:
                    widgets["frame"].configure(fg_color=desired_bg)
                    widgets["bg"] = desired_bg

                # Refresh mutable status/git cells in case a record changed
                rec = self._records_by_key.get(key)
                if rec is not None:
                    self._refresh_single_row(key, rec)

                widgets["frame"].grid(
                    row=r_idx, column=0, columnspan=8, padx=2, pady=1, sticky="ew"
                )

            # Hide rows that are no longer visible without destroying their widgets
            for old_key in self._visible_row_keys - new_visible_keys:
                old_w = self._row_widgets.get(old_key)
                if old_w is not None:
                    old_w["frame"].grid_remove()
            self._visible_row_keys = new_visible_keys

            if reset_scroll:
                try:
                    self.table_scroll._parent_canvas.yview_moveto(0.0)
                except Exception:  # noqa: BLE001
                    pass

        def _refresh_single_row(
            self, key: Tuple[str, str], rec: ModMigrationRecord
        ) -> None:
            widgets = self._row_widgets.get(key)
            if not widgets:
                return
            st_val = rec.migration_status.value
            pill_bg, pill_hover, pill_fg = STATUS_STYLES.get(
                st_val, ("#3A3F4B", "#4B5262", "#FFFFFF")
            )
            widgets["status_btn"].configure(
                text=status_button_label(st_val),
                fg_color=pill_bg,
                hover_color=pill_hover,
                text_color=pill_fg,
            )
            git_display = (
                f"{rec.git_short_hash} ({rec.git_tag})"
                if rec.git_tag
                else rec.git_short_hash
            )
            widgets["commit_lbl"].configure(text=git_display)
            widgets["commits_lbl"].configure(text=str(rec.git_total_commits))
            if rec.git_total_commits > 0:
                widgets["rb_btn"].configure(state="normal", fg_color="#5E35B1")

        def _update_kpis(self) -> None:
            total = len(self._discovered)
            db_n = sum(1 for p, _g in self._discovered if p.category == ModCategory.CATEGORY_B)
            upd = sum(
                1
                for r in self._records_by_key.values()
                if r.migration_status == MigrationStatus.UPDATED
            )
            rev = sum(
                1
                for r in self._records_by_key.values()
                if r.migration_status == MigrationStatus.MANUAL_REVIEW
            )
            err = sum(
                1
                for p, _g in self._discovered
                if p.category == ModCategory.CATEGORY_C
                or (
                    (p.workshop_mod_id, p.pack_filename) in self._records_by_key
                    and self._records_by_key[(p.workshop_mod_id, p.pack_filename)].migration_status
                    == MigrationStatus.ERROR
                )
            )
            self.kpi_lbl.configure(
                text=f"Mods: {total} | DB: {db_n} | Updated: {upd} | Review: {rev} | Errors: {err}"
            )

    app = ModUpdaterApp()
    app.mainloop()
    return 0


# ============================================================================
# CLI Argument Parser
# ============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ttw3-mod-updater",
        description=(
            "Batch-update legacy Total War: WARHAMMER III .pack mods using isolated "
            "per-mod Git repositories, RPFM schemas, and non-destructive @updated_ deployment."
        ),
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run in CLI mode without launching the CustomTkinter desktop GUI.",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="Scan and classify Workshop .pack files without modifying vault repos or deploying.",
    )
    parser.add_argument(
        "--sort-by",
        default="mod_id",
        choices=[c[0] for c in SORTABLE_COLUMNS],
        help="Sort column for --scan-only output (default: mod_id).",
    )
    parser.add_argument(
        "--desc",
        action="store_true",
        help="Sort descending when used with --sort-by.",
    )
    parser.add_argument(
        "--mod-id",
        nargs="+",
        metavar="WORKSHOP_ID",
        help="Process only the specified Steam Workshop Mod ID(s).",
    )
    parser.add_argument(
        "--rollback",
        metavar="WORKSHOP_ID",
        help="Rollback the specified Workshop Mod ID in its Git vault and redeploy.",
    )
    parser.add_argument(
        "--target",
        default="baseline",
        metavar="COMMIT_OR_TAG",
        help="Target commit hash, tag, 'baseline', or 'previous' for --rollback (default: baseline).",
    )
    parser.add_argument(
        "--list-commits",
        metavar="WORKSHOP_ID",
        help="Display Git commit and tag history for a Workshop Mod ID.",
    )
    parser.add_argument(
        "--fetch-schema",
        action="store_true",
        help="Download the latest official schema_wh3.ron from Frodo45127/rpfm-schemas before running.",
    )
    parser.add_argument(
        "--no-deploy",
        action="store_true",
        help="Update per-mod Git vault and audit reports without copying *_UPDATED.pack to game data.",
    )
    parser.add_argument(
        "--deploy-unchanged",
        action="store_true",
        help="Also deploy *_UPDATED.pack copies for 'No DB Changes' mods (disabled by default to avoid duplicates).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        metavar="N",
        help="Maximum parallel worker threads for batch updates (default: 4).",
    )
    parser.add_argument(
        "--workshop-dir",
        default=str(DEFAULT_WORKSHOP_DIR),
        help=f"Steam Workshop 1142710 path (default: {DEFAULT_WORKSHOP_DIR}).",
    )
    parser.add_argument(
        "--game-data-dir",
        default=None,
        help="Target TTW3 data folder (auto-detected if omitted; falls back to ./updated_packs).",
    )
    parser.add_argument(
        "--vault-dir",
        default=str(DEFAULT_VAULT_DIR),
        help="Directory housing isolated per-mod Git repositories (default: ./mod_git_vault).",
    )
    parser.add_argument(
        "--schema-path",
        default=None,
        help="Explicit path to RPFM schema_wh3.ron.",
    )
    parser.add_argument(
        "--rpfm-cli-path",
        default=None,
        help="Explicit path to rpfm_cli.exe.",
    )
    parser.add_argument(
        "--report-dir",
        default=".",
        help="Directory where migration_report.json and migration_report.md are written.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging output.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.headless or args.scan_only or args.rollback or args.list_commits:
        return run_headless_cli(args)
    return launch_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
