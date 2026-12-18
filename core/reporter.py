"""
Audit Report Generator (`core/reporter.py`).

Generates structured `migration_report.json` and human-readable `migration_report.md`
summarizing updated mods, Git commit hashes/tags, load-order deployment paths, and any
database (`db/*_tables/*`) subfiles flagged for manual review or errors.
"""

from __future__ import annotations

import datetime as dt
import enum
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


class MigrationStatus(str, enum.Enum):
    """Canonical execution status values displayed in the UI table and audit reports."""

    PENDING = "Pending"
    UPDATED = "Updated"
    NO_DB_CHANGES = "No DB Changes"
    MANUAL_REVIEW = "Manual Review"
    ROLLED_BACK = "Rolled Back"
    ERROR = "Error"


@dataclass
class TableMigrationNote:
    """Per-DB-table audit note recorded during schema validation/migration."""

    internal_path: str
    table_type: str
    old_version: int
    target_version: int
    row_count: int
    action: str  # e.g. "migrated", "up_to_date", "manual_review", "error"
    added_columns: List[str] = field(default_factory=list)
    removed_columns: List[str] = field(default_factory=list)
    note: str = ""


@dataclass
class ModMigrationRecord:
    """Audit record for a single `.pack` file processed during a batch run."""

    workshop_mod_id: str
    pack_filename: str
    category: str
    pack_type: str
    contents_summary: str
    db_count: int
    lua_count: int
    asset_count: int
    migration_status: MigrationStatus
    engine_used: str = ""
    git_commit_hash: str = ""
    git_short_hash: str = "—"
    git_tag: str = ""
    git_total_commits: int = 0
    upstream_updated: bool = False
    deployed_path: str = ""
    old_timestamp: int = 0
    new_timestamp: int = 0
    message: str = ""
    table_notes: List[TableMigrationNote] = field(default_factory=list)

    def manual_review_tables(self) -> List[TableMigrationNote]:
        return [t for t in self.table_notes if t.action in {"manual_review", "error"}]


class MigrationReporter:
    """Writes `migration_report.json` and `migration_report.md` audit summaries."""

    def __init__(self, output_dir: Path | str = ".") -> None:
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def generate_reports(
        self,
        records: List[ModMigrationRecord],
        workshop_dir: Path | str,
        game_data_dir: Path | str,
        vault_dir: Path | str,
        schema_path: Optional[Path | str] = None,
        rpfm_cli_path: Optional[Path | str] = None,
        generated_at: Optional[dt.datetime] = None,
    ) -> Tuple_Paths:
        ts = generated_at or dt.datetime.now(dt.timezone.utc).astimezone()
        ts_iso = ts.isoformat(timespec="seconds")

        counts = {
            "total_packs": len(records),
            "updated": sum(1 for r in records if r.migration_status == MigrationStatus.UPDATED),
            "no_db_changes": sum(
                1 for r in records if r.migration_status == MigrationStatus.NO_DB_CHANGES
            ),
            "manual_review": sum(
                1 for r in records if r.migration_status == MigrationStatus.MANUAL_REVIEW
            ),
            "rolled_back": sum(
                1 for r in records if r.migration_status == MigrationStatus.ROLLED_BACK
            ),
            "errors": sum(1 for r in records if r.migration_status == MigrationStatus.ERROR),
            "category_a": sum(1 for r in records if r.category == "Category A"),
            "category_b": sum(1 for r in records if r.category == "Category B"),
            "category_c": sum(1 for r in records if r.category == "Category C"),
        }

        manual_review_items: List[Dict[str, object]] = []
        for rec in records:
            for tnote in rec.manual_review_tables():
                manual_review_items.append(
                    {
                        "workshop_mod_id": rec.workshop_mod_id,
                        "pack_filename": rec.pack_filename,
                        "internal_path": tnote.internal_path,
                        "table_type": tnote.table_type,
                        "old_version": tnote.old_version,
                        "target_version": tnote.target_version,
                        "row_count": tnote.row_count,
                        "reason": tnote.note,
                    }
                )

        payload = {
            "generated_at": ts_iso,
            "environment": {
                "workshop_dir": str(workshop_dir),
                "game_data_dir": str(game_data_dir),
                "vault_dir": str(vault_dir),
                "schema_path": str(schema_path) if schema_path else None,
                "rpfm_cli_path": str(rpfm_cli_path) if rpfm_cli_path else None,
            },
            "summary": counts,
            "tables_needing_manual_review": manual_review_items,
            "mods": [self._record_to_dict(r) for r in records],
        }

        json_path = self.output_dir / "migration_report.json"
        md_path = self.output_dir / "migration_report.md"

        json_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        md_path.write_text(
            self._render_markdown(payload, records, manual_review_items),
            encoding="utf-8",
        )
        return json_path, md_path

    @staticmethod
    def _record_to_dict(rec: ModMigrationRecord) -> Dict[str, object]:
        d = asdict(rec)
        d["migration_status"] = rec.migration_status.value
        return d

    def load_records_map(self) -> Dict[tuple[str, str], ModMigrationRecord]:
        """
        Hydrate previously saved `ModMigrationRecord` entries from `migration_report.json`
        so status badges (`Updated`, `Manual Review`, etc.) and change summaries remain
        clickable across GUI restarts.
        """
        json_path = self.output_dir / "migration_report.json"
        if not json_path.is_file():
            return {}
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
            mods_list = raw.get("mods", [])
            out: Dict[tuple[str, str], ModMigrationRecord] = {}
            for item in mods_list:
                if not isinstance(item, dict):
                    continue
                raw_notes = item.get("table_notes", []) or []
                notes = [
                    TableMigrationNote(
                        internal_path=str(n.get("internal_path", "")),
                        table_type=str(n.get("table_type", "")),
                        old_version=int(n.get("old_version", 0)),
                        target_version=int(n.get("target_version", 0)),
                        row_count=int(n.get("row_count", 0)),
                        action=str(n.get("action", "")),
                        added_columns=list(n.get("added_columns", []) or []),
                        removed_columns=list(n.get("removed_columns", []) or []),
                        note=str(n.get("note", "")),
                    )
                    for n in raw_notes
                    if isinstance(n, dict)
                ]
                status_str = str(item.get("migration_status", MigrationStatus.PENDING.value))
                try:
                    st_enum = MigrationStatus(status_str)
                except ValueError:
                    st_enum = MigrationStatus.PENDING

                rec = ModMigrationRecord(
                    workshop_mod_id=str(item.get("workshop_mod_id", "")),
                    pack_filename=str(item.get("pack_filename", "")),
                    category=str(item.get("category", "")),
                    pack_type=str(item.get("pack_type", "Mod")),
                    contents_summary=str(item.get("contents_summary", "")),
                    db_count=int(item.get("db_count", 0)),
                    lua_count=int(item.get("lua_count", 0)),
                    asset_count=int(item.get("asset_count", 0)),
                    migration_status=st_enum,
                    engine_used=str(item.get("engine_used", "")),
                    git_commit_hash=str(item.get("git_commit_hash", "")),
                    git_short_hash=str(item.get("git_short_hash", "—")),
                    git_tag=str(item.get("git_tag", "")),
                    git_total_commits=int(item.get("git_total_commits", 0)),
                    upstream_updated=bool(item.get("upstream_updated", False)),
                    deployed_path=str(item.get("deployed_path", "")),
                    old_timestamp=int(item.get("old_timestamp", 0)),
                    new_timestamp=int(item.get("new_timestamp", 0)),
                    message=str(item.get("message", "")),
                    table_notes=notes,
                )
                out[(rec.workshop_mod_id, rec.pack_filename)] = rec
            return out
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def _render_markdown(
        payload: Dict[str, object],
        records: List[ModMigrationRecord],
        manual_review_items: List[Dict[str, object]],
    ) -> str:
        env = payload["environment"]
        summary = payload["summary"]
        lines: List[str] = [
            "# Total War: WARHAMMER III — Batch Mod Migration Report",
            "",
            f"- **Generated At:** `{payload['generated_at']}`",
            f"- **Source Workshop Folder:** `{env['workshop_dir']}`",
            f"- **Target Game Data Folder:** `{env['game_data_dir']}`",
            f"- **Per-Mod Git Vault:** `{env['vault_dir']}`",
            f"- **RPFM Schema:** `{env['schema_path'] or 'Not loaded'}`",
            f"- **RPFM CLI Binary:** `{env['rpfm_cli_path'] or 'Native PFH5/RON Engine'}`",
            "",
            "## Summary",
            "",
            "| Metric | Count |",
            "| :--- | ---: |",
            f"| Total `.pack` Files Processed | **{summary['total_packs']}** |",
            f"| Updated (`Updated`) | **{summary['updated']}** |",
            f"| Header Refreshed / Up-to-Date (`No DB Changes`) | **{summary['no_db_changes']}** |",
            f"| Flagged (`Manual Review`) | **{summary['manual_review']}** |",
            f"| Skipped / Failed (`Error`) | **{summary['errors']}** |",
            f"| Category A (Assets / Scripts / Movies) | {summary['category_a']} |",
            f"| Category B (Database Tables `db/*`) | {summary['category_b']} |",
            f"| Category C (Corrupted / Non-PFH5) | {summary['category_c']} |",
            "",
            "## Mod Migration Results",
            "",
            "| Workshop ID | `.pack` Filename | Category | Contents | Migration Status | Git Commit | Tag | Commits | Deployed As |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- |",
        ]

        for rec in records:
            deployed_name = Path(rec.deployed_path).name if rec.deployed_path else "—"
            commit_cell = f"`{rec.git_short_hash}`" if rec.git_commit_hash else "—"
            tag_cell = f"`{rec.git_tag}`" if rec.git_tag else "—"
            lines.append(
                f"| `{rec.workshop_mod_id}` | `{rec.pack_filename}` | {rec.category} | "
                f"{rec.contents_summary} | **{rec.migration_status.value}** | "
                f"{commit_cell} | {tag_cell} | {rec.git_total_commits} | `{deployed_name}` |"
            )

        lines.append("")
        lines.append("## Database Tables Requiring Manual Review")
        lines.append("")
        if not manual_review_items:
            lines.append("_None — all discovered database tables validated cleanly._")
        else:
            lines.append(
                "| Workshop ID | `.pack` | Internal DB Path | Version (Old -> Target) | Rows | Reason |"
            )
            lines.append("| :--- | :--- | :--- | :--- | ---: | :--- |")
            for item in manual_review_items:
                lines.append(
                    f"| `{item['workshop_mod_id']}` | `{item['pack_filename']}` | "
                    f"`{item['internal_path']}` | `v{item['old_version']} -> v{item['target_version']}` | "
                    f"{item['row_count']} | {item['reason']} |"
                )

        error_records = [r for r in records if r.migration_status == MigrationStatus.ERROR]
        lines.append("")
        lines.append("## Errors & Skipped Packs")
        lines.append("")
        if not error_records:
            lines.append("_No pack errors encountered._")
        else:
            for err in error_records:
                lines.append(
                    f"- **`{err.workshop_mod_id}` / `{err.pack_filename}`** ({err.category}): {err.message}"
                )

        lines.append("")
        return "\n".join(lines)


Tuple_Paths = tuple[Path, Path]
