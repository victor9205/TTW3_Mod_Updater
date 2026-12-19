"""
Interactive Manual Review Resolution & LLM Prompt Generation Engine (`core/manual_resolver.py`).

Provides:
  1. Diagnostic classification of `Manual Review` situations into `Simple / Choice-Resolvable`
     vs `Complex / Semantic Review Needed`, with plain-language explanations and step-by-step
     resolution instructions.
  2. Concrete automated resolution strategies executable directly on a mod's Git vault `.pack`:
       - `keep_as_is`          : Approve custom/mod-framework table as-is and mark Updated.
       - `auto_unique_keys`    : Populate newly added primary-key columns with unique row suffixes.
       - `deduplicate_keys`    : Migrate rows and deduplicate collisions when an old PK was dropped.
       - `prune_table`         : Remove an obsolete/broken `db/*_tables/*` subfile from the `.pack`.
       - `apply_tsv`           : Parse an RPFM/LLM-resolved TSV table, encode to binary `target_def`,
                                 and rebuild the `.pack`.
  3. Context-rich LLM Prompt Builder generating a ready-to-paste prompt with:
       - Mod & table context, exact failure diagnosis,
       - Full source (`v_old`) and target (`v_latest`) `schema_wh3.ron` column definitions
         (types, primary keys, defaults, and foreign-key references),
       - Decoded rows serialized as RPFM TSV (or raw header diagnostics if undecodable),
       - Strict output formatting rules so the user can paste the LLM's TSV answer straight back!
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.git_manager import ModGitManager, ModGitStatus
from core.mod_identity import (
    deploy_updated_thumbnail,
    resolve_target_game_version,
    sync_wh3mm_mod_metadata,
)
from core.pack_parser import (
    deploy_pack_to_game_data,
    normalize_pfh5_header_in_place,
    parse_pack_file,
    read_packed_file_bytes,
    rebuild_pfh5_pack,
)
from core.reporter import MigrationStatus, ModMigrationRecord, TableMigrationNote
from core.schema_migrator import (
    RonSchemaDatabase,
    SchemaField,
    TableDefinition,
    VanillaGameDBIndex,
    decode_binary_db_table,
    encode_binary_db_table,
    migrate_table_rows,
)


class ResolutionAction(str, Enum):
    """User-selectable resolution strategies for a table flagged as Manual Review."""

    KEEP_AS_IS = "keep_as_is"
    PRUNE_DEAD_FOREIGN_KEYS = "prune_dead_foreign_keys"
    AUTO_UNIQUE_KEYS = "auto_unique_keys"
    DEDUPLICATE_KEYS = "deduplicate_keys"
    PRUNE_TABLE = "prune_table"
    APPLY_TSV = "apply_tsv"


def _resolve_note_target_def(
    note: TableMigrationNote,
    schema_db: Optional[RonSchemaDatabase],
    vanilla_index: Optional[VanillaGameDBIndex] = None,
) -> Optional[TableDefinition]:
    if schema_db is None:
        return None
    if vanilla_index is not None and vanilla_index.is_loaded:
        return vanilla_index.resolve_target_definition(
            note.table_type, note.old_version, schema_db
        )
    explicit = schema_db.get_version(note.table_type, note.target_version)
    if explicit is not None:
        return explicit
    return schema_db.get_latest(note.table_type)


@dataclass
class ComplexSituationGuide:
    """Didactic explanation, step-by-step instructions, and ready-to-use LLM prompt."""

    headline: str
    complexity_level: str  # "Moderate" | "Complex (Semantic / Key Redesign)" | "Critical (Binary/Version)"
    what_happened: str
    why_auto_stopped: str
    recommended_steps: List[str]
    llm_prompt: str
    exported_tsv: str = ""
    can_import_tsv: bool = True


@dataclass
class TableChoiceSpec:
    """Available resolution choices and default recommendation for one Manual Review table."""

    note: TableMigrationNote
    is_complex: bool
    recommended_action: ResolutionAction
    available_actions: List[Tuple[ResolutionAction, str]] = field(default_factory=list)


def analyze_manual_review_table(
    note: TableMigrationNote,
    schema_db: Optional[RonSchemaDatabase],
) -> TableChoiceSpec:
    """Determine which direct resolution choices apply to `note` and whether it is complex."""
    reason = (note.note or "").lower()
    has_target = _resolve_note_target_def(note, schema_db) is not None
    has_source = (
        schema_db is not None
        and schema_db.get_version(note.table_type, note.old_version) is not None
    )

    choices: List[Tuple[ResolutionAction, str]] = []
    is_complex = False
    rec_action = ResolutionAction.KEEP_AS_IS

    if "foreign-key reference" in reason and has_target:
        choices = [
            (
                ResolutionAction.PRUNE_DEAD_FOREIGN_KEYS,
                "Remove row(s) referencing deleted vanilla CA keys (Recommended — prevents startup DB crash)",
            ),
            (
                ResolutionAction.KEEP_AS_IS,
                "Keep all rows untouched (only if provided by another enabled dependency mod)",
            ),
            (
                ResolutionAction.PRUNE_TABLE,
                "Remove this entire DB subtable from the .pack archive",
            ),
        ]
        rec_action = ResolutionAction.PRUNE_DEAD_FOREIGN_KEYS
        is_complex = True

    elif "new primary key column" in reason and has_source and has_target:
        choices = [
            (
                ResolutionAction.AUTO_UNIQUE_KEYS,
                "Auto-generate unique sequential IDs for new primary key column(s) (Recommended)",
            ),
            (
                ResolutionAction.KEEP_AS_IS,
                "Keep current table bytes as-is and mark approved",
            ),
            (
                ResolutionAction.PRUNE_TABLE,
                "Remove this DB subtable from the .pack archive",
            ),
        ]
        rec_action = ResolutionAction.AUTO_UNIQUE_KEYS
        is_complex = True  # Semantic foreign-key meaning may still benefit from LLM review

    elif "primary key column(s) removed" in reason and has_source and has_target:
        choices = [
            (
                ResolutionAction.DEDUPLICATE_KEYS,
                "Migrate to latest schema & deduplicate rows with colliding remaining keys",
            ),
            (
                ResolutionAction.KEEP_AS_IS,
                "Keep table untouched and mark approved",
            ),
            (
                ResolutionAction.PRUNE_TABLE,
                "Remove this obsolete DB subtable from the .pack archive",
            ),
        ]
        rec_action = ResolutionAction.DEDUPLICATE_KEYS
        is_complex = True

    elif "not found in schema_wh3.ron" in reason:
        choices = [
            (
                ResolutionAction.KEEP_AS_IS,
                "Keep custom / mod-framework table intact & mark approved (Recommended for MCT/framework tables)",
            ),
            (
                ResolutionAction.PRUNE_TABLE,
                "Prune deprecated table from .pack (Recommended if CA deleted this vanilla table)",
            ),
        ]
        rec_action = ResolutionAction.KEEP_AS_IS
        is_complex = True

    else:
        # Missing legacy version, newer table than local schema, or malformed binary
        choices = [
            (
                ResolutionAction.KEEP_AS_IS,
                "Keep binary table untouched & mark reviewed",
            ),
            (
                ResolutionAction.PRUNE_TABLE,
                "Remove problematic DB subtable from .pack so rest of mod loads",
            ),
        ]
        rec_action = ResolutionAction.KEEP_AS_IS
        is_complex = True

    return TableChoiceSpec(
        note=note,
        is_complex=is_complex,
        recommended_action=rec_action,
        available_actions=choices,
    )


def build_complex_situation_guide(
    mod_id: str,
    pack_filename: str,
    vault_pack_path: Path | str,
    note: TableMigrationNote,
    schema_db: Optional[RonSchemaDatabase],
) -> ComplexSituationGuide:
    """
    Build a didactic situation breakdown, step-by-step instructions, exported TSV preview,
    and a schema-grounded LLM prompt for resolving complex `Manual Review` tables.
    """
    pack_path = Path(vault_pack_path)
    reason = note.note or "Unspecified manual review condition"
    lower_reason = reason.lower()

    source_def = (
        schema_db.get_version(note.table_type, note.old_version) if schema_db else None
    )
    target_def = _resolve_note_target_def(note, schema_db)

    # Attempt to extract & decode existing rows for TSV preview + LLM prompt grounding
    decoded_rows: Optional[List[Dict[str, Any]]] = None
    active_row_def: Optional[TableDefinition] = source_def
    decode_err: Optional[str] = None
    if pack_path.is_file():
        try:
            inspected = parse_pack_file(pack_path, inspect_db_headers=False)
            entry = next(
                (e for e in inspected.entries if e.path == note.internal_path), None
            )
            if entry is not None:
                plain = read_packed_file_bytes(pack_path, entry, decompress=True)
                for cand in (target_def, source_def):
                    if cand is None:
                        continue
                    try:
                        decoded = decode_binary_db_table(plain, cand)
                        decoded_rows = decoded.rows
                        active_row_def = cand
                        decode_err = None
                        break
                    except Exception as inner_exc:  # noqa: BLE001
                        decode_err = str(inner_exc)
        except Exception as exc:  # noqa: BLE001
            decode_err = str(exc)

    exported_tsv = (
        rows_to_rpfm_tsv(decoded_rows, active_row_def, note.internal_path)
        if (decoded_rows is not None and active_row_def is not None)
        else ""
    )

    # Craft didactic explanation tailored to the exact failure class
    if "foreign-key reference" in lower_reason:
        headline = f"Deleted Vanilla CA Foreign-Key Reference in `{note.table_type}`"
        complexity = "Moderate (Obsolete Vanilla Key Reference)"
        what_happened = (
            f"One or more rows in `{note.internal_path}` reference a vanilla Creative Assembly key "
            f"(`wh_*` / `wh2_*` / `wh3_*`) that Creative Assembly deleted or renamed in a recent "
            f"Total War: WARHAMMER III patch ({reason})."
        )
        why_auto_stopped = (
            "Total War: WARHAMMER III validates foreign-key references across database tables on startup "
            "and terminates with 'The first invalid database record is ...' if a row points to a deleted "
            "vanilla key. You can either prune the broken row(s) in 1 click on the Manual Review screen, "
            "or ask an LLM to remap the old key(s) to their new Warhammer III equivalents."
        )
    elif "primary key column(s) removed" in lower_reason:
        headline = f"Primary Key Redesign in `{note.table_type}` (v{note.old_version} -> v{note.target_version})"
        complexity = "Complex (Semantic / Key Redesign)"
        what_happened = (
            f"Creative Assembly restructured `{note.table_type}` between schema v{note.old_version} "
            f"and v{note.target_version} by removing one or more columns that previously acted as "
            f"the table's unique Primary Key ({reason})."
        )
        why_auto_stopped = (
            "In Total War: WARHAMMER III, primary keys uniquely identify each database record and link "
            "foreign-key references across related tables. Simply deleting a primary key column can "
            "cause two previously distinct rows to collapse onto the exact same key—or require remapping "
            "values into a newly named key column."
        )
    elif "new primary key column" in lower_reason:
        headline = f"New Mandatory Primary Key Added to `{note.table_type}` (v{note.target_version})"
        complexity = "Complex (Semantic / Key Redesign)"
        what_happened = (
            f"In schema v{note.target_version}, Creative Assembly introduced a new Primary Key column "
            f"on `{note.table_type}` with no default value in `schema_wh3.ron`, and this mod table "
            f"contains {note.row_count} rows."
        )
        why_auto_stopped = (
            "If every row were filled with an empty string `\"\"`, multiple rows could end up with "
            "identical composite primary keys or invalid foreign-key references (causing TTW3 to reject "
            "the table or crash during campaign initialization)."
        )
    elif "not found in schema_wh3.ron" in lower_reason:
        headline = f"Unregistered or Deprecated Table `{note.table_type}`"
        complexity = "Moderate"
        what_happened = (
            f"The pack contains `{note.internal_path}`, whose table folder `{note.table_type}` does "
            f"not exist anywhere in the current official Warhammer III schema (`schema_wh3.ron`)."
        )
        why_auto_stopped = (
            "Because Total War binary DB files contain no embedded column names or field types, "
            "modifying bytes without a matching schema definition would corrupt the file. Either: "
            "(1) this is a harmless custom mod-framework table, OR (2) Creative Assembly completely "
            "deleted this table in a recent Warhammer III patch and its data moved to a replacement table."
        )
    elif "schema_wh3.ron not loaded" in lower_reason or "not found" in lower_reason:
        headline = "Missing or Outdated `schema_wh3.ron` Definition"
        complexity = "Critical (Schema Sync Required)"
        what_happened = f"The schema definition needed to decode `{note.internal_path}` was unavailable ({reason})."
        why_auto_stopped = (
            "Without both the legacy table version (`v"
            f"{note.old_version}`) and the latest target version in `schema_wh3.ron`, binary rows cannot "
            "be safely decoded."
        )
    else:
        headline = f"Binary / Schema Mismatch in `{note.table_type}`"
        complexity = "Critical (Binary / Version Inspection)"
        what_happened = f"Validation of `{note.internal_path}` reported: {reason}"
        why_auto_stopped = (
            "The binary byte stream did not match the expected field widths for its declared version. "
            "Rather than risking silent byte-shift corruption, the updater preserved the original table."
        )

    steps = [
        "1. Click 'Copy LLM Prompt to Clipboard' below and paste it into your preferred LLM (Gemini, Claude, or ChatGPT).",
        "2. Review the LLM's explanation and copy ONLY the corrected RPFM TSV code block it generates.",
        (
            "3. Paste the corrected TSV into the 'Apply LLM-Resolved TSV' box at the bottom of this window "
            "and click 'Encode TSV, Commit & Redeploy' (this automatically compiles it to binary v"
            f"{target_def.version if target_def else note.target_version}, commits to Git, and updates @updated_{pack_filename}!)."
            if target_def is not None
            else "3. Follow the LLM's instructions in RPFM Desktop (or use the Manual Review screen to Keep or Prune the table)."
        ),
        "4. If the game behaves unexpectedly after applying an edit, click the purple 'Rollback' button on the main sheet to revert instantly.",
    ]

    llm_prompt = _format_llm_prompt(
        mod_id=mod_id,
        pack_filename=pack_filename,
        note=note,
        source_def=source_def,
        target_def=target_def,
        decoded_rows=decoded_rows,
        decode_err=decode_err,
    )

    return ComplexSituationGuide(
        headline=headline,
        complexity_level=complexity,
        what_happened=what_happened,
        why_auto_stopped=why_auto_stopped,
        recommended_steps=steps,
        llm_prompt=llm_prompt,
        exported_tsv=exported_tsv,
        can_import_tsv=target_def is not None,
    )


def _format_schema_fields_markdown(tdef: Optional[TableDefinition]) -> str:
    if tdef is None:
        return "_Schema definition unavailable in local `schema_wh3.ron`._"
    lines = [
        f"Schema `{tdef.table_type}` — **Version {tdef.version}** ({len(tdef.fields)} columns):",
        "| # | Column Name | FieldType | Primary Key | Default Value | Foreign Key Reference |",
        "|---:|:---|:---|:---:|:---|:---|",
    ]
    for idx, f in enumerate(tdef.fields):
        pk = "YES" if f.is_key else "no"
        dv = repr(f.default_value) if f.default_value is not None else "None"
        ref = f"`{f.is_reference[0]}.{f.is_reference[1]}`" if f.is_reference else "—"
        lines.append(f"| {idx} | `{f.name}` | `{f.field_type}` | {pk} | {dv} | {ref} |")
    return "\n".join(lines)


def _format_llm_prompt(
    mod_id: str,
    pack_filename: str,
    note: TableMigrationNote,
    source_def: Optional[TableDefinition],
    target_def: Optional[TableDefinition],
    decoded_rows: Optional[List[Dict[str, Any]]],
    decode_err: Optional[str],
) -> str:
    """Construct a structured, self-contained prompt for an LLM to resolve the DB migration."""
    sample_limit = 60
    if decoded_rows is not None and source_def is not None:
        truncated_note = (
            f"\n*(Showing first {sample_limit} of {len(decoded_rows)} rows)*"
            if len(decoded_rows) > sample_limit
            else f"\n*(All {len(decoded_rows)} row(s) shown below)*"
        )
        tsv_preview = rows_to_rpfm_tsv(
            decoded_rows[:sample_limit], source_def, note.internal_path
        )
        data_section = f"```tsv\n{tsv_preview}```{truncated_note}"
    else:
        err_detail = f" ({decode_err})" if decode_err else ""
        data_section = (
            f"_Binary rows could not be decoded automatically{err_detail}. "
            f"Declared version: v{note.old_version}, row_count: {note.row_count}._"
        )

    target_ver_num = target_def.version if target_def is not None else note.target_version
    target_cols_header = (
        "\t".join(f.name for f in target_def.fields)
        if target_def is not None
        else "<target_col_1>\t<target_col_2>..."
    )

    return f"""You are a Senior Total War: WARHAMMER III Modding & RPFM Database Specialist.
Help me migrate a legacy database table inside a Warhammer III `.pack` mod that was flagged for **Manual Review** during automated schema migration.

## 1. Mod & Table Context
- **Steam Workshop Mod ID:** `{mod_id}`
- **Pack Filename:** `{pack_filename}`
- **Internal DB Path:** `{note.internal_path}`
- **Table Type:** `{note.table_type}`
- **Legacy Schema Version:** `v{note.old_version}`
- **Target TTW3 Schema Version:** `v{target_ver_num}`
- **Row Count:** `{note.row_count}`
- **Automated Migrator Diagnostic:** `{note.note}`

## 2. Legacy Schema Definition (`v{note.old_version}`)
{_format_schema_fields_markdown(source_def)}

## 3. Latest Target TTW3 Schema Definition (`v{target_ver_num}`)
{_format_schema_fields_markdown(target_def)}

## 4. Current Mod Table Rows (RPFM TSV Format at `v{note.old_version}`)
{data_section}

## 5. Your Task
1. **Explain Briefly:** In 3-5 bullet points, explain what Creative Assembly changed between `v{note.old_version}` and `v{target_ver_num}` (including any primary-key or foreign-key implications) and whether this table should be migrated, remapped to another table, or pruned.
2. **Produce Valid RPFM Target TSV:** Output a complete, ready-to-import RPFM `.tsv` block upgraded to **`v{target_ver_num}`** that preserves the mod's gameplay intent, ensures all `Primary Key = YES` columns have valid unique non-colliding values, and populates new columns with valid Total War: WARHAMMER III values.
   - Line 1 MUST be the exact RPFM metadata header: `#{note.table_type};{target_ver_num};{note.internal_path}`
   - Line 2 MUST be the exact tab-separated column names in target schema order:
     `{target_cols_header}`
   - Line 3+ MUST be tab-separated data rows (`true`/`false` for Booleans, hex RGB for `ColourRGB`, empty cell for `Optional* = None`).
"""


def rows_to_rpfm_tsv(
    rows: List[Dict[str, Any]],
    definition: TableDefinition,
    internal_path: str,
) -> str:
    """Serialize decoded DB `rows` into an RPFM-compatible `.tsv` text string."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t", lineterminator="\n")
    writer.writerow([f"#{definition.table_type};{definition.version};{internal_path}"])
    writer.writerow([f.name for f in definition.fields])
    for row in rows:
        out_cells: List[str] = []
        for f in definition.fields:
            val = row.get(f.name)
            if val is None:
                out_cells.append("")
            elif f.field_type == "Boolean":
                out_cells.append("true" if val else "false")
            elif f.field_type == "ColourRGB" and isinstance(val, int):
                out_cells.append(f"{val & 0xFFFFFF:06X}")
            else:
                out_cells.append(str(val))
        writer.writerow(out_cells)
    return buf.getvalue()


def parse_rpfm_tsv_to_rows(
    tsv_text: str,
    target_def: TableDefinition,
) -> List[Dict[str, Any]]:
    """
    Parse an RPFM-formatted TSV string (either pasted from an LLM or loaded from disk,
    automatically stripping surrounding ```tsv markdown fences if present) into typed row dicts
    ready for `encode_binary_db_table(rows, target_def)`.
    """
    cleaned_lines: List[str] = []
    for raw_line in tsv_text.strip().splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            continue
        if raw_line != "":
            cleaned_lines.append(raw_line)

    if len(cleaned_lines) < 2:
        raise ValueError(
            "TSV input must include at least the metadata line (#table;version;path) and column header row."
        )

    parsed_rows = list(csv.reader(cleaned_lines, delimiter="\t"))
    # Locate column header line (skip `#...` metadata row whether on line 1 or line 2)
    if parsed_rows[0] and parsed_rows[0][0].startswith("#"):
        col_row = parsed_rows[1]
        data_start = 2
    elif len(parsed_rows) > 1 and parsed_rows[1] and parsed_rows[1][0].startswith("#"):
        col_row = parsed_rows[0]
        data_start = 2
    else:
        col_row = parsed_rows[0]
        data_start = 1

    col_index = {c.strip(): idx for idx, c in enumerate(col_row)}
    expected_names = {f.name for f in target_def.fields}
    matched = expected_names.intersection(col_index.keys())
    if not matched:
        raise ValueError(
            f"TSV column headers {col_row!r} do not match any columns of `{target_def.table_type}` v{target_def.version}."
        )

    rows_out: List[Dict[str, Any]] = []
    for raw_r in parsed_rows[data_start:]:
        if not raw_r or all(cell.strip() == "" for cell in raw_r):
            continue
        row_dict: Dict[str, Any] = {}
        for f in target_def.fields:
            if f.name in col_index and col_index[f.name] < len(raw_r):
                cell = raw_r[col_index[f.name]]
                row_dict[f.name] = _parse_tsv_cell(cell, f)
            else:
                row_dict[f.name] = f.safe_default()
        rows_out.append(row_dict)

    return rows_out


def _parse_tsv_cell(cell: str, field_spec: SchemaField) -> Any:
    ft = field_spec.field_type
    if ft == "Boolean":
        return cell.strip().lower() in {"true", "1", "yes"}
    if ft in {"I16", "I32", "I64"}:
        s = cell.strip()
        return int(float(s)) if s else 0
    if ft in {"F32", "F64"}:
        s = cell.strip()
        return float(s) if s else 0.0
    if ft == "ColourRGB":
        s = cell.strip().lstrip("#")
        if not s:
            return 0
        try:
            return int(s, 16)
        except ValueError:
            return int(s)
    if ft in {"OptionalI16", "OptionalI32", "OptionalI64"}:
        s = cell.strip()
        return int(float(s)) if s else None
    if ft in {"OptionalStringU8", "OptionalStringU16"}:
        return cell if cell != "" else None
    return cell


def apply_manual_resolutions(
    mod_id: str,
    pack_filename: str,
    record: ModMigrationRecord,
    decisions: Dict[str, ResolutionAction],
    tsv_overrides: Optional[Dict[str, str]],
    git_manager: ModGitManager,
    schema_db: Optional[RonSchemaDatabase],
    game_data_dir: Optional[Path | str] = None,
    workshop_dir: Optional[Path | str] = None,
    deploy_to_game: bool = True,
    key_prefix: str = "id",
) -> Tuple[ModMigrationRecord, ModGitStatus]:
    """
    Execute user-selected Manual Review resolutions on `./mod_git_vault/<mod_id>/<pack_filename>`,
    commit & tag the resolved pack in Git, and optionally deploy `@updated_<pack_filename>`
    to the TTW3 `data` folder.
    """
    repo_dir = git_manager.mod_repo_dir(mod_id)
    vault_pack = repo_dir / pack_filename
    if not vault_pack.is_file():
        raise FileNotFoundError(f"Vault packfile not found: {vault_pack}")

    inspected = parse_pack_file(vault_pack, inspect_db_headers=True)
    entry_map = {e.path: e for e in inspected.entries}
    tsv_map = tsv_overrides or {}

    replaced_payloads: Dict[str, bytes] = {}
    removed_paths: List[str] = []
    updated_notes: List[TableMigrationNote] = []

    notes_by_path = {n.internal_path: n for n in record.table_notes}
    # Ensure even if table_notes was empty, decisions still process
    for path_key, action in decisions.items():
        if path_key not in notes_by_path:
            parts = path_key.split("/")
            t_type = parts[1] if len(parts) >= 3 else ""
            notes_by_path[path_key] = TableMigrationNote(
                internal_path=path_key,
                table_type=t_type,
                old_version=0,
                target_version=0,
                row_count=0,
                action="manual_review",
            )

    for tnote in notes_by_path.values():
        p = tnote.internal_path
        chosen = decisions.get(p)
        if chosen is None:
            updated_notes.append(tnote)
            continue

        if chosen == ResolutionAction.KEEP_AS_IS:
            updated_notes.append(
                TableMigrationNote(
                    internal_path=p,
                    table_type=tnote.table_type,
                    old_version=tnote.old_version,
                    target_version=tnote.target_version,
                    row_count=tnote.row_count,
                    action="approved_as_is",
                    added_columns=tnote.added_columns,
                    removed_columns=tnote.removed_columns,
                    note="Approved as-is during Manual Review",
                )
            )

        elif chosen == ResolutionAction.PRUNE_TABLE:
            removed_paths.append(p)
            updated_notes.append(
                TableMigrationNote(
                    internal_path=p,
                    table_type=tnote.table_type,
                    old_version=tnote.old_version,
                    target_version=tnote.target_version,
                    row_count=0,
                    action="pruned",
                    note="Pruned obsolete/broken table during Manual Review",
                )
            )

        elif chosen == ResolutionAction.APPLY_TSV:
            if schema_db is None:
                raise ValueError("schema_wh3.ron must be loaded to compile resolved TSV")
            v_idx = VanillaGameDBIndex(game_data_dir)
            target_def = _resolve_note_target_def(tnote, schema_db, v_idx)
            if target_def is None:
                raise ValueError(f"Table `{tnote.table_type}` is not defined in schema_wh3.ron")
            raw_tsv = tsv_map.get(p, "")
            rows = parse_rpfm_tsv_to_rows(raw_tsv, target_def)
            encoded = encode_binary_db_table(rows, target_def)
            replaced_payloads[p] = encoded
            updated_notes.append(
                TableMigrationNote(
                    internal_path=p,
                    table_type=tnote.table_type,
                    old_version=tnote.old_version,
                    target_version=target_def.version,
                    row_count=len(rows),
                    action="migrated",
                    note=f"Compiled {len(rows)} row(s) from resolved TSV -> v{target_def.version}",
                )
            )

        elif chosen == ResolutionAction.PRUNE_DEAD_FOREIGN_KEYS:
            if schema_db is None:
                raise ValueError("schema_wh3.ron must be loaded to prune dead foreign-key rows")
            v_idx = VanillaGameDBIndex(game_data_dir)
            entry = entry_map.get(p)
            if entry is None:
                raise ValueError(f"Entry `{p}` not found in {vault_pack.name}")
            active_target = _resolve_note_target_def(tnote, schema_db, v_idx)
            if active_target is None:
                raise ValueError(f"Target definition missing for `{tnote.table_type}`")

            # Collect mod-defined keys so self-referenced keys inside the mod are preserved
            mod_defined_keys: Dict[Tuple[str, str], set[str]] = {}
            for d_pre in inspected.db_tables:
                ent_pre = entry_map.get(d_pre.internal_path)
                def_pre = schema_db.get_version(d_pre.table_type, d_pre.version)
                if ent_pre is None or def_pre is None or not d_pre.valid_binary_db:
                    continue
                try:
                    dec_pre = decode_binary_db_table(
                        read_packed_file_bytes(vault_pack, ent_pre, decompress=True), def_pre
                    )
                    for f_pre in def_pre.fields:
                        if f_pre.is_key:
                            bucket = mod_defined_keys.setdefault(
                                (d_pre.table_type, f_pre.name), set()
                            )
                            for r_pre in dec_pre.rows:
                                v_pre = r_pre.get(f_pre.name)
                                if v_pre is not None:
                                    bucket.add(str(v_pre))
                except Exception:  # noqa: BLE001
                    continue

            plain = read_packed_file_bytes(vault_pack, entry, decompress=True)
            cur_ver_def = schema_db.get_version(tnote.table_type, tnote.old_version)
            decoded = None
            migrated_rows: List[Dict[str, Any]] = []
            for cand_def in (active_target, cur_ver_def):
                if cand_def is None:
                    continue
                try:
                    decoded = decode_binary_db_table(plain, cand_def)
                    if cand_def.version != active_target.version:
                        migrated_rows, _, _, _ = migrate_table_rows(
                            decoded.rows, cand_def, active_target
                        )
                    else:
                        migrated_rows = decoded.rows
                    break
                except Exception:  # noqa: BLE001
                    decoded = None

            if decoded is None:
                raise ValueError(f"Unable to decode `{p}` for foreign-key cleanup")

            dead_fks = v_idx.find_dead_vanilla_foreign_keys(
                migrated_rows, active_target, schema_db, mod_defined_keys
            )
            bad_indices = {r_idx for (r_idx, _col, _val, _tgt) in dead_fks}
            kept_rows = [
                r for idx_r, r in enumerate(migrated_rows) if idx_r not in bad_indices
            ]
            encoded = encode_binary_db_table(
                kept_rows,
                target_def=active_target,
                guid=decoded.guid or None,
                mystery_byte=decoded.mystery_byte,
            )
            replaced_payloads[p] = encoded
            updated_notes.append(
                TableMigrationNote(
                    internal_path=p,
                    table_type=tnote.table_type,
                    old_version=tnote.old_version,
                    target_version=active_target.version,
                    row_count=len(kept_rows),
                    action="migrated",
                    added_columns=tnote.added_columns,
                    removed_columns=tnote.removed_columns,
                    note=(
                        f"Pruned {len(bad_indices)} dead vanilla foreign-key row(s); "
                        f"{len(kept_rows)} valid row(s) retained at v{active_target.version}"
                    ),
                )
            )

        elif chosen in {ResolutionAction.AUTO_UNIQUE_KEYS, ResolutionAction.DEDUPLICATE_KEYS}:
            if schema_db is None:
                raise ValueError("schema_wh3.ron must be loaded to re-encode DB rows")
            entry = entry_map.get(p)
            if entry is None:
                raise ValueError(f"Entry `{p}` not found in {vault_pack.name}")
            v_idx = VanillaGameDBIndex(game_data_dir)
            target_def = _resolve_note_target_def(tnote, schema_db, v_idx)
            # Note: pack in vault may already have been migrated to target_version or still at old_version
            plain = read_packed_file_bytes(vault_pack, entry, decompress=True)
            cur_ver_def = schema_db.get_version(tnote.table_type, tnote.old_version)
            active_target = target_def
            if active_target is None:
                raise ValueError(f"Target definition missing for `{tnote.table_type}`")

            # Decode using whichever version currently matches the bytes in vault_pack
            decoded = None
            for cand_def in (active_target, cur_ver_def):
                if cand_def is None:
                    continue
                try:
                    decoded = decode_binary_db_table(plain, cand_def)
                    if cand_def.version != active_target.version:
                        migrated_rows, add_c, rem_c, _ = migrate_table_rows(
                            decoded.rows, cand_def, active_target
                        )
                    else:
                        migrated_rows = decoded.rows
                        add_c, rem_c = tnote.added_columns, tnote.removed_columns
                    break
                except Exception:  # noqa: BLE001
                    decoded = None

            if decoded is None:
                raise ValueError(f"Unable to decode `{p}` for automatic key resolution")

            if chosen == ResolutionAction.AUTO_UNIQUE_KEYS:
                new_key_cols = [
                    f.name
                    for f in active_target.fields
                    if f.is_key and (not cur_ver_def or f.name not in cur_ver_def.field_map)
                ]
                if not new_key_cols:
                    new_key_cols = active_target.key_field_names[:1]
                for idx_r, row in enumerate(migrated_rows, start=1):
                    for kc in new_key_cols:
                        cur_val = row.get(kc)
                        if cur_val in ("", None, 0):
                            f_obj = active_target.field_map[kc]
                            if f_obj.field_type in {"I16", "I32", "I64"}:
                                row[kc] = idx_r
                            else:
                                row[kc] = f"{key_prefix}_{idx_r}"
                note_desc = (
                    f"Populated unique primary keys ({', '.join(new_key_cols)}) across {len(migrated_rows)} rows"
                )
            else:
                # DEDUPLICATE_KEYS
                pk_cols = active_target.key_field_names
                seen_keys = set()
                deduped: List[Dict[str, Any]] = []
                for row in migrated_rows:
                    composite = tuple(row.get(k) for k in pk_cols) if pk_cols else (id(row),)
                    if composite not in seen_keys:
                        seen_keys.add(composite)
                        deduped.append(row)
                dropped_n = len(migrated_rows) - len(deduped)
                migrated_rows = deduped
                note_desc = (
                    f"Deduplicated primary keys at v{active_target.version} "
                    f"({len(migrated_rows)} kept, {dropped_n} duplicate(s) merged)"
                )

            encoded = encode_binary_db_table(
                migrated_rows,
                target_def=active_target,
                guid=decoded.guid or None,
                mystery_byte=decoded.mystery_byte,
            )
            replaced_payloads[p] = encoded
            updated_notes.append(
                TableMigrationNote(
                    internal_path=p,
                    table_type=tnote.table_type,
                    old_version=tnote.old_version,
                    target_version=active_target.version,
                    row_count=len(migrated_rows),
                    action="migrated",
                    added_columns=add_c,
                    removed_columns=rem_c,
                    note=note_desc,
                )
            )

    new_ts = int(time.time())
    if replaced_payloads or removed_paths:
        rebuild_pfh5_pack(
            source_pack_path=vault_pack,
            dest_pack_path=vault_pack,
            replaced_payloads=replaced_payloads,
            removed_paths=removed_paths,
            timestamp=new_ts,
            preserve_movie_type=True,
        )
    else:
        normalize_pfh5_header_in_place(vault_pack, timestamp=new_ts, preserve_movie_type=True)

    git_status, created_tag, _committed = git_manager.commit_migrated_mod(mod_id=mod_id)

    deployed_str = record.deployed_path
    if deploy_to_game and game_data_dir is not None:
        deployed_file = deploy_pack_to_game_data(
            vault_pack_path=vault_pack,
            game_data_dir=game_data_dir,
            workshop_dir=workshop_dir,
        )
        deployed_str = str(deployed_file)
        try:
            sync_wh3mm_mod_metadata({pack_filename: deployed_file.name})
        except Exception:  # noqa: BLE001
            pass
        if workshop_dir is not None:
            orig_ws_pack = Path(workshop_dir) / mod_id / pack_filename
            if orig_ws_pack.is_file():
                game_ver = resolve_target_game_version(
                    game_data_dir=game_data_dir,
                    schema_version=schema_db.schema_version if schema_db else None,
                )
                try:
                    deploy_updated_thumbnail(
                        workshop_pack_path=orig_ws_pack,
                        deployed_pack_path=deployed_file,
                        game_version=game_ver,
                        workshop_dir=workshop_dir,
                    )
                except Exception:  # noqa: BLE001
                    pass

    still_needs_review = any(
        n.action in {"manual_review", "error"} for n in updated_notes
    )
    new_status = (
        MigrationStatus.MANUAL_REVIEW if still_needs_review else MigrationStatus.UPDATED
    )

    refreshed_insp = parse_pack_file(vault_pack, inspect_db_headers=False)
    updated_record = ModMigrationRecord(
        workshop_mod_id=mod_id,
        pack_filename=pack_filename,
        category=refreshed_insp.category.value,
        pack_type=record.pack_type,
        contents_summary=refreshed_insp.contents_summary,
        db_count=refreshed_insp.db_count,
        lua_count=refreshed_insp.lua_count,
        asset_count=refreshed_insp.ui_count + refreshed_insp.asset_count,
        migration_status=new_status,
        engine_used="manual-review-resolver",
        git_commit_hash=git_status.current_commit,
        git_short_hash=git_status.short_commit,
        git_tag=created_tag or git_status.latest_tag,
        git_total_commits=git_status.total_commits,
        upstream_updated=record.upstream_updated,
        deployed_path=deployed_str,
        old_timestamp=record.old_timestamp,
        new_timestamp=new_ts,
        message=f"Manual review resolved ({len(decisions)} table decision(s) applied)",
        table_notes=updated_notes,
    )
    return updated_record, git_status
