"""
Comprehensive unit and end-to-end integration test suite for TTW3 Mod Updater.

All tests execute inside isolated pytest `tmp_path` directories and NEVER write to
real Steam Workshop or Total War: WARHAMMER III directories.
"""

from __future__ import annotations

import json
import struct
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from core.git_manager import MAIN_BRANCH, UPSTREAM_BRANCH, ModGitManager
from core.pack_parser import (
    ModCategory,
    PackType,
    compress_pfh5_payload,
    deploy_pack_to_game_data,
    discover_workshop_packs,
    normalize_pfh5_header_in_place,
    parse_pack_file,
    read_packed_file_bytes,
)
from core.reporter import MigrationStatus
from core.schema_migrator import (
    RonSchemaDatabase,
    SchemaMigrator,
    decode_binary_db_table,
    encode_binary_db_table,
)
from main import BatchUpdateOrchestrator, main as cli_main


SAMPLE_SCHEMA_RON = """
(
    version: 5,
    definitions: {
        "units_custom_tables": [
            (
                version: 1,
                fields: [
                    (
                        name: "unit_key",
                        field_type: StringU8,
                        is_key: true,
                        default_value: None,
                        is_reference: None,
                        ca_order: 0,
                    ),
                    (
                        name: "hit_points",
                        field_type: I32,
                        is_key: false,
                        default_value: Some("100"),
                        is_reference: None,
                        ca_order: 1,
                    ),
                    (
                        name: "deprecated_flag",
                        field_type: Boolean,
                        is_key: false,
                        default_value: Some("false"),
                        is_reference: None,
                        ca_order: 2,
                    ),
                ],
                localised_fields: [],
            ),
            (
                version: 3,
                fields: [
                    (
                        name: "unit_key",
                        field_type: StringU8,
                        is_key: true,
                        default_value: None,
                        is_reference: None,
                        ca_order: 0,
                    ),
                    (
                        name: "hit_points",
                        field_type: I32,
                        is_key: false,
                        default_value: Some("100"),
                        is_reference: None,
                        ca_order: 1,
                    ),
                    (
                        name: "armour_scalar",
                        field_type: F32,
                        is_key: false,
                        default_value: Some("1.25"),
                        is_reference: None,
                        ca_order: 2,
                    ),
                    (
                        name: "is_magical",
                        field_type: Boolean,
                        is_key: false,
                        default_value: Some("true"),
                        is_reference: None,
                        ca_order: 3,
                    ),
                    (
                        name: "optional_tag",
                        field_type: OptionalStringU8,
                        is_key: false,
                        default_value: None,
                        is_reference: None,
                        ca_order: 4,
                    ),
                    (
                        name: "banner_colour",
                        field_type: ColourRGB,
                        is_key: false,
                        default_value: Some("FFAA00"),
                        is_reference: None,
                        ca_order: 5,
                    ),
                ],
                localised_fields: [],
            ),
        ],
        "destructive_key_tables": [
            (
                version: 1,
                fields: [
                    (
                        name: "old_primary_key",
                        field_type: StringU8,
                        is_key: true,
                        default_value: None,
                    ),
                ],
            ),
            (
                version: 2,
                fields: [
                    (
                        name: "new_primary_key",
                        field_type: StringU8,
                        is_key: true,
                        default_value: None,
                    ),
                ],
            ),
        ],
    },
)
"""


def build_pfh5_bytes(
    files: List[Tuple[str, bytes, bool]],
    pack_type_id: int = int(PackType.MOD),
    timestamp: int = 1600000000,
) -> bytes:
    """Helper to synthesize a valid PFH5 binary `.pack` archive in memory."""
    idx_chunks: List[bytes] = []
    data_chunks: List[bytes] = []

    for internal_path, plain_bytes, compress in files:
        raw_path = internal_path.replace("/", "\\").encode("utf-8") + b"\x00"
        payload = compress_pfh5_payload(plain_bytes) if compress else plain_bytes
        idx_chunks.append(struct.pack("<IB", len(payload), 1 if compress else 0) + raw_path)
        data_chunks.append(payload)

    idx_buf = b"".join(idx_chunks)
    header = b"PFH5" + struct.pack(
        "<6I",
        pack_type_id,
        0,
        0,
        len(files),
        len(idx_buf),
        timestamp,
    )
    return header + idx_buf + b"".join(data_chunks)


def test_pfh5_classification_and_header_normalization(tmp_path: Path) -> None:
    ws = tmp_path / "workshop" / "content" / "1142710"

    # 1. Category A (Lua + UI asset, legacy Boot pack type 0)
    mod_a_dir = ws / "100001"
    mod_a_dir.mkdir(parents=True)
    pack_a = mod_a_dir / "pure_script.pack"
    pack_a.write_bytes(
        build_pfh5_bytes(
            [
                ("script/campaign/mod/init.lua", b"out('hello')", False),
                ("ui/skins/default/icon.png", b"\x89PNG\r\n", True),
            ],
            pack_type_id=int(PackType.BOOT),
            timestamp=1500000000,
        )
    )

    # 2. Category A Movie pack (type 4 must be preserved!)
    mod_m_dir = ws / "100002"
    mod_m_dir.mkdir(parents=True)
    pack_m = mod_m_dir / "intro_movie.pack"
    pack_m.write_bytes(
        build_pfh5_bytes(
            [("movies/startup.ca_vp8", b"VP80DATA", False)],
            pack_type_id=int(PackType.MOVIE),
            timestamp=1500000000,
        )
    )

    # 3. Category C (Non-PFH5 magic)
    mod_c_dir = ws / "100003"
    mod_c_dir.mkdir(parents=True)
    pack_c = mod_c_dir / "legacy_pfh4.pack"
    pack_c.write_bytes(b"PFH4" + b"\x00" * 64)

    discovered = {r.workshop_mod_id: r for r in discover_workshop_packs(ws)}
    assert discovered["100001"].category == ModCategory.CATEGORY_A
    assert discovered["100001"].lua_count == 1
    assert discovered["100001"].ui_count == 1
    assert discovered["100002"].category == ModCategory.CATEGORY_A
    assert discovered["100002"].header is not None
    assert discovered["100002"].header.pack_type_id == int(PackType.MOVIE)
    assert discovered["100003"].category == ModCategory.CATEGORY_C

    # Normalize Boot -> Mod (3), while Movie stays Movie (4)
    new_type_a, new_ts_a = normalize_pfh5_header_in_place(pack_a, timestamp=1799999999)
    assert new_type_a == int(PackType.MOD)
    assert new_ts_a == 1799999999

    new_type_m, _ = normalize_pfh5_header_in_place(pack_m, timestamp=1799999999)
    assert new_type_m == int(PackType.MOVIE)


def test_workshop_deployment_guardrail(tmp_path: Path) -> None:
    ws = tmp_path / "steamapps" / "workshop" / "content" / "1142710"
    ws_mod = ws / "999"
    ws_mod.mkdir(parents=True)
    vault_pack = tmp_path / "vault" / "999" / "my_mod.pack"
    vault_pack.parent.mkdir(parents=True)
    vault_pack.write_bytes(build_pfh5_bytes([("script/a.lua", b"-- lua", False)]))

    # Must strictly refuse writing inside Steam Workshop directory
    with pytest.raises(PermissionError):
        deploy_pack_to_game_data(vault_pack, game_data_dir=ws_mod, workshop_dir=ws)

    # Deploying to game data dir must append `_UPDATED` suffix
    game_data = tmp_path / "game" / "data"
    deployed = deploy_pack_to_game_data(vault_pack, game_data_dir=game_data, workshop_dir=ws)
    assert deployed.name == "my_mod_UPDATED.pack"
    assert deployed.is_file()


def test_category_b_schema_migration_git_upstream_and_rollback(tmp_path: Path) -> None:
    schema_file = tmp_path / "schema_wh3.ron"
    schema_file.write_text(SAMPLE_SCHEMA_RON, encoding="utf-8")
    schema_db = RonSchemaDatabase.from_ron_file(schema_file)

    v1_def = schema_db.get_version("units_custom_tables", 1)
    v3_def = schema_db.get_latest("units_custom_tables")
    assert v1_def is not None and v3_def is not None and v3_def.version == 3

    ws_dir = tmp_path / "workshop_source"
    mod_ws_dir = ws_dir / "555001"
    mod_ws_dir.mkdir(parents=True)

    # Encode a legacy v1 binary DB table (compressed with Zstandard inside PFH5!)
    legacy_rows = [
        {"unit_key": "wh3_main_cth_inf_jade_warriors_0", "hit_points": 140, "deprecated_flag": True},
        {"unit_key": "wh3_main_cth_inf_dragon_guard_0", "hit_points": 195, "deprecated_flag": False},
    ]
    legacy_db_bytes = encode_binary_db_table(
        legacy_rows, target_def=v1_def, guid="11111111-2222-3333-4444-555555555555"
    )
    orig_pack_bytes = build_pfh5_bytes(
        [
            ("db/units_custom_tables/cathay_rebalance", legacy_db_bytes, True),
            ("script/campaign/mod/helper.lua", b"-- untouched lua payload", False),
        ],
        pack_type_id=int(PackType.BOOT),  # Should normalize to Mod (3)
        timestamp=1610000000,
    )
    ws_pack = mod_ws_dir / "cathay_rebalance.pack"
    ws_pack.write_bytes(orig_pack_bytes)

    # Also add a Category C corrupted mod to ensure it's skipped without breaking the batch
    bad_dir = ws_dir / "555999"
    bad_dir.mkdir(parents=True)
    (bad_dir / "corrupt.pack").write_bytes(b"NOT_A_PACK")

    vault_dir = tmp_path / "mod_git_vault"
    data_dir = tmp_path / "ttw3_data"
    report_dir = tmp_path / "reports"

    orch = BatchUpdateOrchestrator(
        workshop_dir=ws_dir,
        game_data_dir=data_dir,
        vault_dir=vault_dir,
        schema_path=schema_file,
        report_dir=report_dir,
    )
    records, json_report, md_report = orch.run_batch_update()

    # Verify records & audit reports
    rec_map = {r.workshop_mod_id: r for r in records}
    assert rec_map["555001"].migration_status == MigrationStatus.UPDATED
    assert rec_map["555001"].git_total_commits == 2  # baseline + feat(migrate)
    assert rec_map["555001"].git_tag.startswith("v")
    assert rec_map["555999"].migration_status == MigrationStatus.ERROR
    assert not (vault_dir / "555999" / ".git").exists()
    assert json_report.is_file() and md_report.is_file()

    # Verify original Steam Workshop file was NEVER modified
    assert ws_pack.read_bytes() == orig_pack_bytes

    # Verify deployed `cathay_rebalance_UPDATED.pack` has v3 DB table with populated defaults!
    deployed_pack = data_dir / "cathay_rebalance_UPDATED.pack"
    assert deployed_pack.is_file()
    parsed_deployed = parse_pack_file(deployed_pack, inspect_db_headers=True)
    assert parsed_deployed.header is not None
    assert parsed_deployed.header.pack_type_id == int(PackType.MOD)
    assert parsed_deployed.header.timestamp > 1610000000
    assert parsed_deployed.db_tables[0].version == 3

    db_entry = next(e for e in parsed_deployed.entries if e.is_db_table)
    migrated_plain = read_packed_file_bytes(deployed_pack, db_entry, decompress=True)
    decoded_v3 = decode_binary_db_table(migrated_plain, v3_def)
    assert len(decoded_v3.rows) == 2
    assert decoded_v3.rows[0]["unit_key"] == "wh3_main_cth_inf_jade_warriors_0"
    assert decoded_v3.rows[0]["hit_points"] == 140
    assert pytest.approx(decoded_v3.rows[0]["armour_scalar"]) == 1.25
    assert decoded_v3.rows[0]["is_magical"] is True
    assert decoded_v3.rows[0]["optional_tag"] is None
    assert decoded_v3.rows[0]["banner_colour"] == 0xFFAA00
    assert "deprecated_flag" not in decoded_v3.rows[0]

    # Verify manifest.json Git diff shows version 1 -> 3
    mod_repo = vault_dir / "555001"
    diff_out = subprocess.check_output(
        ["git", "diff", "HEAD~1", "HEAD", "--", "manifest.json"],
        cwd=str(mod_repo),
        text=True,
    )
    assert '"schema_version": 1' in diff_out
    assert '"schema_version": 3' in diff_out

    # --- Simulate upstream Steam Workshop author update ---
    updated_upstream_rows = [
        {"unit_key": "wh3_main_cth_inf_jade_warriors_0", "hit_points": 160, "deprecated_flag": False}
    ]
    new_ws_bytes = build_pfh5_bytes(
        [
            (
                "db/units_custom_tables/cathay_rebalance",
                encode_binary_db_table(updated_upstream_rows, v1_def),
                False,
            )
        ],
        timestamp=1650000000,
    )
    ws_pack.write_bytes(new_ws_bytes)

    records2, _, _ = orch.run_batch_update(filter_mod_ids=["555001"])
    assert records2[0].upstream_updated is True
    assert records2[0].migration_status == MigrationStatus.UPDATED
    # Tree must be cleanly recreated at strictly 2 usable commits (baseline + updated)
    assert records2[0].git_total_commits == 2

    # Re-running Batch Update again with no upstream change must STILL stay at 2 commits (no bloat!)
    records3, _, _ = orch.run_batch_update(filter_mod_ids=["555001"])
    assert records3[0].upstream_updated is False
    assert records3[0].git_total_commits == 2

    # Verify `workshop-upstream` and `main` branches exist
    branches = subprocess.check_output(
        ["git", "branch", "--list"], cwd=str(mod_repo), text=True
    )
    assert UPSTREAM_BRANCH in branches
    assert MAIN_BRANCH in branches

    # --- Test One-Click Rollback via CLI (`--headless --rollback 555001 --target baseline`) ---
    exit_code = cli_main(
        [
            "--headless",
            "--rollback",
            "555001",
            "--target",
            "baseline",
            "--workshop-dir",
            str(ws_dir),
            "--game-data-dir",
            str(data_dir),
            "--vault-dir",
            str(vault_dir),
        ]
    )
    assert exit_code == 0
    # Restored `cathay_rebalance_UPDATED.pack` must match current upstream baseline byte-for-byte!
    assert deployed_pack.read_bytes() == new_ws_bytes


def test_manual_review_flagged_on_destructive_primary_key_change(tmp_path: Path) -> None:
    schema_file = tmp_path / "schema_wh3.ron"
    schema_file.write_text(SAMPLE_SCHEMA_RON, encoding="utf-8")
    schema_db = RonSchemaDatabase.from_ron_file(schema_file)
    v1_pk = schema_db.get_version("destructive_key_tables", 1)
    assert v1_pk is not None

    pack_path = tmp_path / "pk_change.pack"
    pack_path.write_bytes(
        build_pfh5_bytes(
            [
                (
                    "db/destructive_key_tables/sub",
                    encode_binary_db_table([{"old_primary_key": "k1"}], v1_pk),
                    False,
                )
            ]
        )
    )

    migrator = SchemaMigrator(schema_path=schema_file)
    outcome = migrator.migrate_pack(pack_path)
    assert outcome.status == MigrationStatus.MANUAL_REVIEW
    assert outcome.db_tables_manual_review == 1
    assert "Primary key column(s) removed" in outcome.table_notes[0].note


def test_rpfm_cli_tsv_upgrade_helper(tmp_path: Path) -> None:
    from core.schema_migrator import _upgrade_rpfm_tsv_file

    schema_file = tmp_path / "schema_wh3.ron"
    schema_file.write_text(SAMPLE_SCHEMA_RON, encoding="utf-8")
    schema_db = RonSchemaDatabase.from_ron_file(schema_file)
    v3_def = schema_db.get_latest("units_custom_tables")
    assert v3_def is not None

    tsv_file = tmp_path / "cathay_rebalance.tsv"
    tsv_file.write_text(
        "#units_custom_tables;1;db/units_custom_tables/cathay_rebalance\n"
        "unit_key\thit_points\tdeprecated_flag\n"
        "wh3_main_cth_inf_peasant_spearmen_1\t90\ttrue\n",
        encoding="utf-8",
    )

    _upgrade_rpfm_tsv_file(tsv_file, "units_custom_tables", v3_def)
    lines = tsv_file.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#units_custom_tables;3;db/units_custom_tables/cathay_rebalance"
    assert lines[1] == "unit_key\thit_points\tarmour_scalar\tis_magical\toptional_tag\tbanner_colour"
    assert lines[2] == "wh3_main_cth_inf_peasant_spearmen_1\t90\t1.25\ttrue\t\t16755200"


def test_spreadsheet_column_sorting_and_blank_last() -> None:
    from core.git_manager import ModGitStatus
    from core.pack_parser import PackInspectionResult
    from core.reporter import ModMigrationRecord
    from main import sort_mod_rows

    rows = [
        (
            PackInspectionResult(
                workshop_mod_id="1000",
                pack_path=Path("z_pack.pack"),
                pack_filename="z_pack.pack",
                file_size=100,
                category=ModCategory.CATEGORY_A,
                db_count=0,
                asset_count=5,
            ),
            ModGitStatus(
                mod_id="1000",
                repo_dir=Path("."),
                initialized=False,
                short_commit="—",
                total_commits=0,
            ),
        ),
        (
            PackInspectionResult(
                workshop_mod_id="99",
                pack_path=Path("a_pack.pack"),
                pack_filename="a_pack.pack",
                file_size=200,
                category=ModCategory.CATEGORY_B,
                db_count=50,
                asset_count=2,
            ),
            ModGitStatus(
                mod_id="99",
                repo_dir=Path("."),
                initialized=True,
                short_commit="abc1234",
                latest_tag="v20261128-100000",
                total_commits=12,
            ),
        ),
        (
            PackInspectionResult(
                workshop_mod_id="250",
                pack_path=Path("m_pack.pack"),
                pack_filename="m_pack.pack",
                file_size=150,
                category=ModCategory.CATEGORY_B,
                db_count=8,
                asset_count=10,
            ),
            ModGitStatus(
                mod_id="250",
                repo_dir=Path("."),
                initialized=True,
                short_commit="def5678",
                latest_tag="v20261128-120000",
                total_commits=2,
            ),
        ),
    ]
    rec_map: Dict[Tuple[str, str], ModMigrationRecord] = {}

    # 1. Numeric Mod ID sort: 99 < 250 < 1000 (not lexicographical "1000" < "250" < "99")
    by_id_asc = sort_mod_rows(rows, rec_map, column_key="mod_id", descending=False)
    assert [r[0].workshop_mod_id for r in by_id_asc] == ["99", "250", "1000"]

    by_id_desc = sort_mod_rows(rows, rec_map, column_key="mod_id", descending=True)
    assert [r[0].workshop_mod_id for r in by_id_desc] == ["1000", "250", "99"]

    # 2. Numeric Commits sort: 0 < 2 < 12
    by_commits_desc = sort_mod_rows(rows, rec_map, column_key="commits", descending=True)
    assert [r[1].total_commits for r in by_commits_desc] == [12, 2, 0]

    # 3. Internal Contents sort (by DB count first): 50 > 8 > 0
    by_contents_desc = sort_mod_rows(rows, rec_map, column_key="contents", descending=True)
    assert [r[0].db_count for r in by_contents_desc] == [50, 8, 0]

    # 4. Git Commit / Tag sort: blank "—" must stay at the bottom in BOTH ▲ and ▼!
    by_git_asc = sort_mod_rows(rows, rec_map, column_key="git_commit", descending=False)
    assert by_git_asc[-1][0].workshop_mod_id == "1000"
    by_git_desc = sort_mod_rows(rows, rec_map, column_key="git_commit", descending=True)
    assert by_git_desc[-1][0].workshop_mod_id == "1000"
    assert by_git_desc[0][0].workshop_mod_id == "250"


def test_manual_review_choices_llm_prompt_and_tsv_resolution(tmp_path: Path) -> None:
    from core.manual_resolver import (
        ResolutionAction,
        analyze_manual_review_table,
        apply_manual_resolutions,
        build_complex_situation_guide,
    )

    schema_file = tmp_path / "schema_wh3.ron"
    schema_file.write_text(SAMPLE_SCHEMA_RON, encoding="utf-8")
    schema_db = RonSchemaDatabase.from_ron_file(schema_file)
    v1_pk = schema_db.get_version("destructive_key_tables", 1)
    v2_pk = schema_db.get_latest("destructive_key_tables")
    assert v1_pk is not None and v2_pk is not None

    ws_dir = tmp_path / "ws"
    mod_dir = ws_dir / "777001"
    mod_dir.mkdir(parents=True)
    ws_pack = mod_dir / "complex_mod.pack"
    ws_pack.write_bytes(
        build_pfh5_bytes(
            [
                (
                    "db/destructive_key_tables/main_tbl",
                    encode_binary_db_table(
                        [{"old_primary_key": "emp_sword"}, {"old_primary_key": "emp_spear"}],
                        v1_pk,
                    ),
                    False,
                ),
                (
                    "db/obsolete_removed_tables/dead_tbl",
                    encode_binary_db_table([{"old_primary_key": "x"}], v1_pk),
                    False,
                ),
            ]
        )
    )

    vault_dir = tmp_path / "vault"
    data_dir = tmp_path / "data"
    report_dir = tmp_path / "reports"

    orch = BatchUpdateOrchestrator(
        workshop_dir=ws_dir,
        game_data_dir=data_dir,
        vault_dir=vault_dir,
        schema_path=schema_file,
        report_dir=report_dir,
    )
    records, _, _ = orch.run_batch_update(skip_unchanged_deploy=False)
    assert len(records) == 1
    assert records[0].migration_status == MigrationStatus.MANUAL_REVIEW

    # Verify report hydration preserves table_notes across GUI sessions
    hydrated = orch.reporter.load_records_map()
    rec = hydrated[("777001", "complex_mod.pack")]
    assert len(rec.manual_review_tables()) == 2

    pk_note = next(
        n for n in rec.manual_review_tables() if n.table_type == "destructive_key_tables"
    )
    spec = analyze_manual_review_table(pk_note, schema_db)
    assert spec.is_complex is True
    assert spec.recommended_action == ResolutionAction.DEDUPLICATE_KEYS

    # Verify Complex Review & LLM Prompt generation
    vault_pack = orch.git_manager.mod_repo_dir("777001") / "complex_mod.pack"
    guide = build_complex_situation_guide(
        mod_id="777001",
        pack_filename="complex_mod.pack",
        vault_pack_path=vault_pack,
        note=pk_note,
        schema_db=schema_db,
    )
    assert "Primary Key Redesign" in guide.headline
    assert "old_primary_key" in guide.llm_prompt
    assert "new_primary_key" in guide.llm_prompt
    assert "#destructive_key_tables;2;db/destructive_key_tables/main_tbl" in guide.llm_prompt

    # Simulate pasting back an LLM-resolved TSV block (with markdown code fences!) + pruning dead_tbl
    llm_tsv_response = (
        "```tsv\n"
        "#destructive_key_tables;2;db/destructive_key_tables/main_tbl\n"
        "new_primary_key\n"
        "wh3_main_emp_inf_swordsmen_0\n"
        "wh3_main_emp_inf_spearmen_0\n"
        "```"
    )
    decisions = {
        "db/destructive_key_tables/main_tbl": ResolutionAction.APPLY_TSV,
        "db/obsolete_removed_tables/dead_tbl": ResolutionAction.PRUNE_TABLE,
    }
    updated_rec, new_git_st = apply_manual_resolutions(
        mod_id="777001",
        pack_filename="complex_mod.pack",
        record=rec,
        decisions=decisions,
        tsv_overrides={"db/destructive_key_tables/main_tbl": llm_tsv_response},
        git_manager=orch.git_manager,
        schema_db=schema_db,
        game_data_dir=data_dir,
        workshop_dir=ws_dir,
        deploy_to_game=True,
    )
    assert updated_rec.migration_status == MigrationStatus.UPDATED
    assert new_git_st.total_commits == 3  # baseline + migrate + manual-review fix

    # Verify deployed pack has pruned dead_tbl and compiled LLM's 2 rows at v2!
    deployed_pack = data_dir / "complex_mod_UPDATED.pack"
    parsed_final = parse_pack_file(deployed_pack, inspect_db_headers=True)
    assert [e.path for e in parsed_final.entries] == ["db/destructive_key_tables/main_tbl"]
    decoded_final = decode_binary_db_table(
        read_packed_file_bytes(deployed_pack, parsed_final.entries[0]), v2_pk
    )
    assert [r["new_primary_key"] for r in decoded_final.rows] == [
        "wh3_main_emp_inf_swordsmen_0",
        "wh3_main_emp_inf_spearmen_0",
    ]

    # Verify manifest diff helper for Updated Summary screen
    manifest_diff = orch.git_manager.get_manifest_diff("777001")
    assert "dead_tbl" in manifest_diff


def test_vanilla_db_pack_version_anchor_and_dead_fk_pruning(tmp_path: Path) -> None:
    """
    Regression test for Bug 1:
      1. When `schema_wh3.ron` contains legacy higher-numbered table versions (e.g. v19 from
         older Total War / Assembly Kit exports) while the installed game's `db.pack` uses v3,
         `SchemaMigrator` MUST target `db.pack`'s v3 (never v19!).
      2. When a mod table references a deleted vanilla `wh2_*` foreign key missing from `db.pack`,
         `SchemaMigrator` flags it as `Manual Review`, and `PRUNE_DEAD_FOREIGN_KEYS` cleanly
         removes only the broken row(s).
    """
    from core.manual_resolver import ResolutionAction, apply_manual_resolutions

    ron_with_legacy_high_version = """
    (
        version: 5,
        definitions: {
            "skill_nodes_tables": [
                (
                    version: 0,
                    fields: [
                        (name: "key", field_type: StringU8, is_key: true, default_value: None, is_reference: None),
                    ],
                ),
            ],
            "agent_subtypes_mock_tables": [
                (
                    version: 19,
                    fields: [
                        (name: "key", field_type: StringU8, is_key: true, default_value: None, is_reference: None),
                        (name: "rome2_legacy_naval_col", field_type: I32, is_key: false, default_value: Some("0"), is_reference: None),
                    ],
                ),
                (
                    version: 3,
                    fields: [
                        (name: "key", field_type: StringU8, is_key: true, default_value: None, is_reference: None),
                        (name: "wh3_contextual_vo", field_type: Boolean, is_key: false, default_value: Some("false"), is_reference: None),
                    ],
                ),
                (
                    version: 2,
                    fields: [
                        (name: "key", field_type: StringU8, is_key: true, default_value: None, is_reference: None),
                    ],
                ),
            ],
            "skill_set_items_mock_tables": [
                (
                    version: 0,
                    fields: [
                        (name: "set_key", field_type: StringU8, is_key: true, default_value: None, is_reference: None),
                        (name: "item", field_type: StringU8, is_key: true, default_value: None, is_reference: Some(("skill_nodes", "key"))),
                    ],
                ),
            ],
        },
    )
    """
    schema_file = tmp_path / "schema_wh3.ron"
    schema_file.write_text(ron_with_legacy_high_version, encoding="utf-8")
    schema_db = RonSchemaDatabase.from_ron_file(schema_file)

    # Synthesize installed game `data/db.pack` using v3 (NOT v19!) and only 1 live vanilla skill node
    game_data = tmp_path / "game_data"
    game_data.mkdir(parents=True)
    vanilla_db_pack = game_data / "db.pack"
    vanilla_db_pack.write_bytes(
        build_pfh5_bytes(
            [
                (
                    "db/agent_subtypes_mock_tables/data__",
                    encode_binary_db_table(
                        [{"key": "wh3_main_vmp_lord", "wh3_contextual_vo": False}],
                        schema_db.get_version("agent_subtypes_mock_tables", 3),
                    ),
                    False,
                ),
                (
                    "db/skill_nodes_tables/data__",
                    encode_binary_db_table(
                        [{"key": "wh2_main_skill_node_alive"}],
                        schema_db.get_version("skill_nodes_tables", 0),
                    ),
                    False,
                ),
                (
                    "db/skill_set_items_mock_tables/data__",
                    encode_binary_db_table(
                        [{"set_key": "vanilla_set", "item": "wh2_main_skill_node_alive"}],
                        schema_db.get_version("skill_set_items_mock_tables", 0),
                    ),
                    False,
                ),
            ],
            pack_type_id=int(PackType.RELEASE),
        )
    )

    ws_dir = tmp_path / "workshop"
    mod_dir = ws_dir / "3052191996"
    mod_dir.mkdir(parents=True)
    mod_pack = mod_dir / "lycans.pack"
    mod_pack.write_bytes(
        build_pfh5_bytes(
            [
                (
                    "db/agent_subtypes_mock_tables/lycans",
                    encode_binary_db_table(
                        [{"key": "lycan_lord"}],
                        schema_db.get_version("agent_subtypes_mock_tables", 2),
                    ),
                    False,
                ),
                (
                    "db/skill_set_items_mock_tables/lycans",
                    encode_binary_db_table(
                        [
                            {"set_key": "lycan_set", "item": "wh2_main_skill_node_alive"},
                            {"set_key": "lycan_set", "item": "wh2_main_skill_node_deleted_by_ca"},
                        ],
                        schema_db.get_version("skill_set_items_mock_tables", 0),
                    ),
                    False,
                ),
            ]
        )
    )

    orch = BatchUpdateOrchestrator(
        workshop_dir=ws_dir,
        game_data_dir=game_data,
        vault_dir=tmp_path / "vault",
        schema_path=schema_file,
        report_dir=tmp_path / "reports",
    )
    records, _, _ = orch.run_batch_update(skip_unchanged_deploy=False)
    rec = records[0]

    # 1. Verify agent_subtypes_mock_tables migrated v2 -> v3 (matching db.pack, NOT v19!)
    notes_by_tbl = {n.table_type: n for n in rec.table_notes}
    assert notes_by_tbl["agent_subtypes_mock_tables"].target_version == 3
    assert notes_by_tbl["agent_subtypes_mock_tables"].action == "migrated"

    # 2. Verify the deleted vanilla FK row was AUTOMATICALLY pruned (no Manual Review needed)
    assert rec.migration_status == MigrationStatus.UPDATED
    items_note = notes_by_tbl["skill_set_items_mock_tables"]
    assert items_note.action == "migrated"
    assert "Auto-pruned 1 row(s)" in items_note.note
    assert "wh2_main_skill_node_deleted_by_ca" in items_note.note
    assert items_note.row_count == 1

    # 3. Verify the deployed pack contains only the valid row and db.pack-matching versions
    deployed = game_data / "lycans_UPDATED.pack"
    parsed_dep = parse_pack_file(deployed, inspect_db_headers=True)
    dep_vers = {d.table_type: d.version for d in parsed_dep.db_tables}
    assert dep_vers["agent_subtypes_mock_tables"] == 3
    ent_items = next(e for e in parsed_dep.entries if "skill_set_items_mock_tables" in e.path)
    dec_items = decode_binary_db_table(
        read_packed_file_bytes(deployed, ent_items),
        schema_db.get_version("skill_set_items_mock_tables", 0),
    )
    assert dec_items.rows == [{"set_key": "lycan_set", "item": "wh2_main_skill_node_alive"}]


def test_stale_git_index_lock_recovery_and_plumbing_upstream_merge(tmp_path: Path) -> None:
    """
    Regression test for Bug 3 & Bug 4:
      - Orphaned 0-byte `.git/index.lock` files left by an interrupted Git process must be
        cleaned automatically so subsequent runs do not fail permanently.
      - Upstream Workshop updates must merge onto `main` via Git plumbing (`write-tree` +
        `commit-tree`) without invoking 3-way binary `git merge`, creating a proper 2-parent
        merge commit with clean `git status`.
    """
    ws_dir = tmp_path / "ws" / "2789903784"
    ws_dir.mkdir(parents=True)
    ws_pack = ws_dir / "big_mod.pack"
    ws_pack.write_bytes(build_pfh5_bytes([("script/v1.lua", b"-- v1", False)], timestamp=1600000001))

    vault_dir = tmp_path / "vault"
    gm = ModGitManager(vault_dir)

    repo_dir, st1, up1 = gm.ensure_baseline_or_sync_upstream("2789903784", ws_pack)
    assert up1 is False
    assert st1.total_commits == 1

    # Simulate a previous migration commit on `main`
    normalize_pfh5_header_in_place(repo_dir / "big_mod.pack", timestamp=1700000000)
    st2, _tag, committed = gm.commit_migrated_mod("2789903784")
    assert committed is True
    assert st2.total_commits == 2

    # Simulate an orphaned 0-byte `.git/index.lock` left by a crashed Git process + upstream update
    stale_lock = repo_dir / ".git" / "index.lock"
    stale_lock.write_bytes(b"")
    assert stale_lock.exists()

    ws_pack.write_bytes(build_pfh5_bytes([("script/v2.lua", b"-- v2", False)], timestamp=1750000002))

    repo_dir2, st3, up3 = gm.ensure_baseline_or_sync_upstream("2789903784", ws_pack)
    assert up3 is True
    assert not stale_lock.exists()
    # Tree cleanly recreated with 1 fresh baseline commit (2 commits total after migration)
    assert st3.total_commits == 1
    assert (
        subprocess.check_output(["git", "status", "--porcelain"], cwd=str(repo_dir2), text=True).strip()
        == ""
    )


def test_pending_status_filter() -> None:
    from core.git_manager import ModGitStatus
    from core.pack_parser import PackInspectionResult
    from core.reporter import ModMigrationRecord
    from main import filter_mod_rows

    def _mk(mod_id: str, fname: str, cat: ModCategory) -> Tuple[PackInspectionResult, ModGitStatus]:
        return (
            PackInspectionResult(
                workshop_mod_id=mod_id,
                pack_path=Path(fname),
                pack_filename=fname,
                file_size=100,
                category=cat,
            ),
            ModGitStatus(mod_id=mod_id, repo_dir=Path("."), initialized=False),
        )

    rows = [
        _mk("101", "new_pending_mod.pack", ModCategory.CATEGORY_B),
        _mk("102", "already_updated.pack", ModCategory.CATEGORY_B),
        _mk("103", "manual_review_mod.pack", ModCategory.CATEGORY_B),
        _mk("104", "corrupt_mod.pack", ModCategory.CATEGORY_C),
    ]
    records_map: Dict[Tuple[str, str], ModMigrationRecord] = {
        ("102", "already_updated.pack"): ModMigrationRecord(
            workshop_mod_id="102",
            pack_filename="already_updated.pack",
            category=ModCategory.CATEGORY_B.value,
            pack_type="Mod",
            contents_summary="DB:1",
            db_count=1,
            lua_count=0,
            asset_count=0,
            migration_status=MigrationStatus.UPDATED,
        ),
        ("103", "manual_review_mod.pack"): ModMigrationRecord(
            workshop_mod_id="103",
            pack_filename="manual_review_mod.pack",
            category=ModCategory.CATEGORY_B.value,
            pack_type="Mod",
            contents_summary="DB:1",
            db_count=1,
            lua_count=0,
            asset_count=0,
            migration_status=MigrationStatus.MANUAL_REVIEW,
        ),
    }

    pending_only = filter_mod_rows(rows, records_map, filter_mode="Pending")
    assert [r[0].workshop_mod_id for r in pending_only] == ["101"]


def test_updated_mod_naming_idempotency_and_thumbnail_banner(tmp_path: Path) -> None:
    """
    Verify Updated Mod Identification:
      - Preserves original mod name with `_UPDATED` suffix, preventing duplicate suffixes.
      - Reuses original thumbnail preserving dimensions/aspect ratio/quality, overlays a bottom
        yellow banner with bold black centered `UPDATED_<GAME_VERSION>` text, and prevents
        duplicate banners when run repeatedly.
      - Integrates end-to-end with `BatchUpdateOrchestrator` without touching Workshop originals.
    """
    from PIL import Image
    from core.mod_identity import (
        BANNER_META_KEY,
        BANNER_YELLOW_RGB,
        format_updated_mod_name,
        format_updated_pack_filename,
        generate_updated_thumbnail,
        resolve_target_game_version,
    )

    # 1. Idempotent naming
    assert format_updated_mod_name("BetterCombat") == "BetterCombat_UPDATED"
    assert format_updated_mod_name("BetterCombat_UPDATED") == "BetterCombat_UPDATED"
    assert format_updated_mod_name("BetterCombat_UPDATED_UPDATED") == "BetterCombat_UPDATED"
    assert format_updated_mod_name("@updated_BetterCombat") == "BetterCombat_UPDATED"
    assert format_updated_pack_filename("BetterCombat.pack") == "BetterCombat_UPDATED.pack"
    assert format_updated_pack_filename("BetterCombat_UPDATED.pack") == "BetterCombat_UPDATED.pack"

    # 2. Thumbnail generation preserves dimensions, draws yellow bottom banner, and is idempotent
    ws_dir = tmp_path / "workshop" / "content" / "1142710"
    mod_dir = ws_dir / "888001"
    mod_dir.mkdir(parents=True)

    orig_pack = mod_dir / "BetterCombat.pack"
    orig_pack.write_bytes(build_pfh5_bytes([("script/combat.lua", b"-- combat", False)]))

    orig_thumb = mod_dir / "BetterCombat.png"
    # Solid dark-blue 320x240 artwork
    Image.new("RGB", (320, 240), color=(20, 40, 120)).save(orig_thumb, format="PNG")
    orig_thumb_bytes = orig_thumb.read_bytes()

    game_data = tmp_path / "game" / "data"
    orch = BatchUpdateOrchestrator(
        workshop_dir=ws_dir,
        game_data_dir=game_data,
        vault_dir=tmp_path / "vault",
        report_dir=tmp_path / "reports",
        target_game_version="1.5.2",
    )
    records, _, _ = orch.run_batch_update(skip_unchanged_deploy=False)
    assert len(records) == 1

    deployed_pack = game_data / "BetterCombat_UPDATED.pack"
    deployed_thumb = game_data / "BetterCombat_UPDATED.png"
    assert deployed_pack.is_file()
    assert deployed_thumb.is_file()

    # Original Workshop thumbnail must remain completely untouched
    assert orig_thumb.read_bytes() == orig_thumb_bytes

    with Image.open(deployed_thumb) as img:
        assert img.size == (320, 240)
        assert img.info.get(BANNER_META_KEY) == "UPDATED_1.5.2"
        # Top artwork area preserved (dark blue)
        assert img.getpixel((10, 10)) == (20, 40, 120)
        # Bottom-left corner inside banner is yellow
        assert img.getpixel((4, 235)) == BANNER_YELLOW_RGB
        # Banner contains dark/black text pixels in the middle band
        banner_pixels = [
            img.getpixel((x, y))
            for y in range(200, 238)
            for x in range(40, 280)
        ]
        assert any(r < 40 and g < 40 and b < 40 for (r, g, b) in banner_pixels)

    # Re-running generate_updated_thumbnail directly on an already-bannered PNG must NOT re-draw
    second_out = tmp_path / "reprocessed.png"
    generate_updated_thumbnail(deployed_thumb, second_out, game_version="9.9.9")
    with Image.open(second_out) as img2:
        assert img2.info.get(BANNER_META_KEY) == "UPDATED_1.5.2"

    # Dynamic version resolver works with real installed game or fallback
    assert resolve_target_game_version(game_data, explicit_version="1.5.2") == "1.5.2"
    assert resolve_target_game_version(tmp_path / "nonexistent", schema_version=5) == "v5"


def test_optional_composite_pk_uniqueness_and_stealth_trailing_column_recovery(tmp_path: Path) -> None:
    """
    Verify both automatic improvements:
      1. Adding an `OptionalStringU8` primary-key column does NOT trigger Manual Review when
         all rows already have unique composite primary keys (e.g. `alexx_ror.pack`),
         but DOES trigger Manual Review if leaving it `None` would cause duplicate PKs.
      2. Same-version tables missing 1 trailing `Optional*` column due to a CA stealth
         column addition (e.g. `culture_settlement_occupation_options_tables` v7) decode via
         prefix matching, pad the default `None`, and re-encode cleanly to `Updated`.
    """
    from core.schema_migrator import TableDefinition

    ron_text = """
    (
        version: 5,
        definitions: {
            "mp_caps_mock_tables": [
                (
                    version: 1,
                    fields: [
                        (name: "cap", field_type: I32, is_key: false, default_value: None),
                        (name: "unit_set", field_type: StringU8, is_key: true, default_value: None),
                        (name: "subculture", field_type: OptionalStringU8, is_key: true, default_value: None),
                    ],
                ),
                (
                    version: 4,
                    fields: [
                        (name: "cap", field_type: I32, is_key: false, default_value: None),
                        (name: "unit_set", field_type: StringU8, is_key: true, default_value: None),
                        (name: "subculture", field_type: OptionalStringU8, is_key: true, default_value: None),
                        (name: "character_name", field_type: OptionalStringU8, is_key: true, default_value: None),
                    ],
                ),
            ],
            "occupation_mock_tables": [
                (
                    version: 7,
                    fields: [
                        (name: "id", field_type: I64, is_key: true, default_value: None),
                        (name: "option_name", field_type: StringU8, is_key: false, default_value: None),
                        (name: "override_settlement_type", field_type: OptionalStringU8, is_key: false, default_value: None),
                    ],
                ),
            ],
        },
    )
    """
    schema_file = tmp_path / "schema_wh3.ron"
    schema_file.write_text(ron_text, encoding="utf-8")
    schema_db = RonSchemaDatabase.from_ron_file(schema_file)

    mp_v1 = schema_db.get_version("mp_caps_mock_tables", 1)
    mp_v4 = schema_db.get_version("mp_caps_mock_tables", 4)
    occ_v7 = schema_db.get_version("occupation_mock_tables", 7)
    occ_v7_stealth_old = TableDefinition("occupation_mock_tables", 7, occ_v7.fields[:2])

    ws_dir = tmp_path / "ws"
    # Mod A: unique composite PKs + stealth-padded v7 occupation table -> must auto-resolve to Updated!
    mod_a = ws_dir / "1001"
    mod_a.mkdir(parents=True)
    (mod_a / "clean_mod.pack").write_bytes(
        build_pfh5_bytes(
            [
                (
                    "db/mp_caps_mock_tables/mod_a",
                    encode_binary_db_table(
                        [
                            {"cap": 1, "unit_set": "ror_1", "subculture": None},
                            {"cap": 1, "unit_set": "ror_2", "subculture": None},
                        ],
                        mp_v1,
                    ),
                    False,
                ),
                (
                    "db/occupation_mock_tables/mod_a",
                    encode_binary_db_table(
                        [
                            {"id": 9991, "option_name": "occupy"},
                            {"id": 9992, "option_name": "raze"},
                        ],
                        occ_v7_stealth_old,
                    ),
                    False,
                ),
            ]
        )
    )

    # Mod B: duplicate composite PKs when character_name=None -> must STILL trigger Manual Review!
    mod_b = ws_dir / "1002"
    mod_b.mkdir(parents=True)
    (mod_b / "colliding_pk.pack").write_bytes(
        build_pfh5_bytes(
            [
                (
                    "db/mp_caps_mock_tables/mod_b",
                    encode_binary_db_table(
                        [
                            {"cap": 1, "unit_set": "same_ror", "subculture": None},
                            {"cap": 2, "unit_set": "same_ror", "subculture": None},
                        ],
                        mp_v1,
                    ),
                    False,
                ),
            ]
        )
    )

    data_dir = tmp_path / "data"
    orch = BatchUpdateOrchestrator(
        workshop_dir=ws_dir,
        game_data_dir=data_dir,
        vault_dir=tmp_path / "vault",
        schema_path=schema_file,
        report_dir=tmp_path / "reports",
    )
    records, _, _ = orch.run_batch_update(skip_unchanged_deploy=False)
    by_id = {r.workshop_mod_id: r for r in records}

    assert by_id["1001"].migration_status == MigrationStatus.UPDATED
    notes_a = {n.table_type: n for n in by_id["1001"].table_notes}
    assert notes_a["mp_caps_mock_tables"].action == "migrated"
    assert notes_a["occupation_mock_tables"].action == "migrated"
    assert "override_settlement_type" in notes_a["occupation_mock_tables"].note

    # Verify Mod A's deployed occupation table decodes cleanly with full 3-col v7 schema!
    dep_a = data_dir / "clean_mod_UPDATED.pack"
    insp_a = parse_pack_file(dep_a, inspect_db_headers=True)
    ent_occ = next(e for e in insp_a.entries if "occupation_mock_tables" in e.path)
    dec_occ = decode_binary_db_table(read_packed_file_bytes(dep_a, ent_occ), occ_v7)
    assert dec_occ.rows == [
        {"id": 9991, "option_name": "occupy", "override_settlement_type": None},
        {"id": 9992, "option_name": "raze", "override_settlement_type": None},
    ]

    # Mod B must still be flagged as Manual Review because of duplicate PKs
    assert by_id["1002"].migration_status == MigrationStatus.MANUAL_REVIEW


def test_wh3mm_mod_title_and_author_sync(tmp_path: Path) -> None:
    """
    Verify `sync_wh3mm_mod_metadata` copies `humanName` (with idempotent `_UPDATED` suffix)
    and `author` from the original Workshop mod entry in `wh3mm/config.json` onto the
    `<original>_UPDATED.pack` entry without losing existing categories.
    """
    from core.mod_identity import sync_wh3mm_mod_metadata

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "configVersion": 1,
                "games": {
                    "wh3": {
                        "modUserData": {
                            "carstein6.pack": {
                                "humanName": "Bloodlines: von Carstein Lord reskin (8 variants)",
                                "author": "[unknown]",
                                "reqModIdToName": [["2888171970", "Variant Selector"]],
                            },
                            "carstein6Alt.pack": {
                                "humanName": "von Carstein Reskin, alternative",
                                "author": "ModAuthor42",
                            },
                            "carstein6Alt_UPDATED.pack": {
                                "categories": ["Reskins"],
                            },
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    changed = sync_wh3mm_mod_metadata(
        {
            "carstein6.pack": "carstein6_UPDATED.pack",
            "carstein6Alt.pack": "carstein6Alt_UPDATED.pack",
        },
        wh3mm_config_path=cfg_path,
    )
    assert changed == 2

    # Second run must be idempotent (0 changes, no duplicate `_UPDATED_UPDATED`)
    changed_again = sync_wh3mm_mod_metadata(
        {"carstein6.pack": "carstein6_UPDATED.pack"},
        wh3mm_config_path=cfg_path,
    )
    assert changed_again == 0

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    mud = saved["games"]["wh3"]["modUserData"]
    assert mud["carstein6_UPDATED.pack"] == {
        "humanName": "Bloodlines: von Carstein Lord reskin (8 variants)_UPDATED",
        "author": "[unknown]",
        "reqModIdToName": [["2888171970", "Variant Selector"]],
    }
    assert mud["carstein6Alt_UPDATED.pack"] == {
        "categories": ["Reskins"],
        "humanName": "von Carstein Reskin, alternative_UPDATED",
        "author": "ModAuthor42",
    }


def test_skip_deploy_for_no_db_changes_and_toggle(tmp_path: Path) -> None:
    """
    Verify default `skip_unchanged_deploy=True` does NOT create duplicate `*_UPDATED.pack`
    files in game `data` for `No DB Changes` mods (and cleans up any stale duplicates),
    while `skip_unchanged_deploy=False` deploys them when explicitly requested.
    """
    ws_dir = tmp_path / "ws" / "3843141414"
    ws_dir.mkdir(parents=True)
    (ws_dir / "VladGlamour.pack").write_bytes(
        build_pfh5_bytes([("script/glamour.lua", b"-- compatible", False)])
    )

    game_data = tmp_path / "game" / "data"
    game_data.mkdir(parents=True)
    # Seed a stale *_UPDATED.pack and *_UPDATED.png from an earlier run
    stale_pack = game_data / "VladGlamour_UPDATED.pack"
    stale_thumb = game_data / "VladGlamour_UPDATED.png"
    stale_pack.write_bytes(b"stale")
    stale_thumb.write_bytes(b"stale")

    orch = BatchUpdateOrchestrator(
        workshop_dir=tmp_path / "ws",
        game_data_dir=game_data,
        vault_dir=tmp_path / "vault",
        report_dir=tmp_path / "reports",
    )

    # 1. Default (`skip_unchanged_deploy=True`): skips deploy and removes stale duplicate
    records, _, _ = orch.run_batch_update()
    assert len(records) == 1
    assert records[0].migration_status == MigrationStatus.NO_DB_CHANGES
    assert records[0].deployed_path == ""
    assert not stale_pack.exists()
    assert not stale_thumb.exists()

    # 2. Explicit toggle (`skip_unchanged_deploy=False`): deploys *_UPDATED.pack
    records2, _, _ = orch.run_batch_update(skip_unchanged_deploy=False)
    assert records2[0].deployed_path.endswith("VladGlamour_UPDATED.pack")
    assert stale_pack.is_file()


def test_fast_git_status_matches_subprocess_git(tmp_path: Path) -> None:
    """Pure-Python `.git` status reader must match subprocess `git` across all lifecycle states."""
    ws_dir = tmp_path / "ws" / "900001"
    ws_dir.mkdir(parents=True)
    ws_pack = ws_dir / "fast_status_mod.pack"
    ws_pack.write_bytes(build_pfh5_bytes([("script/a.lua", b"-- a", False)], timestamp=1600000000))

    gm = ModGitManager(tmp_path / "vault")

    # 1. Uninitialized
    st0 = gm.get_status("900001")
    assert st0.initialized is False
    assert st0.total_commits == 0

    # 2. Baseline (1 commit)
    repo_dir, st1, _ = gm.ensure_baseline_or_sync_upstream("900001", ws_pack)
    assert st1.initialized is True
    assert st1.total_commits == 1
    assert st1.current_commit == st1.baseline_commit

    # Verify local config written directly without `git config` subprocesses
    cfg_user = subprocess.check_output(
        ["git", "config", "user.name"], cwd=str(repo_dir), text=True
    ).strip()
    cfg_comp = subprocess.check_output(
        ["git", "config", "core.compression"], cwd=str(repo_dir), text=True
    ).strip()
    assert cfg_user == "TTW3 Mod Updater"
    assert cfg_comp == "0"

    # 3. Migrated (2 commits + tag)
    normalize_pfh5_header_in_place(repo_dir / "fast_status_mod.pack", timestamp=1700000000)
    st2, tag, committed = gm.commit_migrated_mod("900001")
    assert committed is True
    fast2 = gm._get_status_fast(repo_dir, "900001")
    assert fast2 is not None
    assert fast2.current_commit == st2.current_commit
    assert fast2.total_commits == 2
    assert fast2.baseline_commit == st1.current_commit
    assert fast2.latest_tag == tag
    assert fast2.current_branch == "main"

    # 4. Detached HEAD after rollback
    st_rb, _ = gm.rollback_mod("900001", "baseline")
    fast_rb = gm._get_status_fast(repo_dir, "900001")
    assert fast_rb is not None
    assert fast_rb.current_commit == st1.current_commit
    assert fast_rb.current_branch == "HEAD"
    assert fast_rb.total_commits == 2
    assert st_rb.current_commit == st1.current_commit


def test_schema_pickle_cache_and_invalidation(tmp_path: Path) -> None:
    """`RonSchemaDatabase.from_ron_file` writes `.cache.pkl` and invalidates when source changes."""
    from core.schema_migrator import clear_schema_caches

    clear_schema_caches()
    ron_v1 = """
(
    version: 1,
    definitions: {
        "cache_test_tables": [
            (
                version: 0,
                fields: [
                    (name: "key", field_type: StringU8, is_key: true, ca_order: 0),
                ],
            ),
        ],
    },
)
"""
    schema_p = tmp_path / "schema_wh3.ron"
    schema_p.write_text(ron_v1, encoding="utf-8")

    db1 = RonSchemaDatabase.from_ron_file(schema_p, use_cache=True)
    cache_p = RonSchemaDatabase.cache_path_for(schema_p)
    assert cache_p.is_file()
    assert db1.has_table("cache_test_tables")

    # Warm disk load (after clearing in-memory cache)
    clear_schema_caches()
    db2 = RonSchemaDatabase.from_ron_file(schema_p, use_cache=True)
    assert db2.has_table("cache_test_tables")
    assert db2.get_latest("cache_test_tables").version == 0

    # Mutate file content & size -> cache must invalidate cleanly
    ron_v2 = ron_v1.replace("version: 0,", "version: 1,") + "\n// updated schema\n"
    schema_p.write_text(ron_v2, encoding="utf-8")
    clear_schema_caches()
    db3 = RonSchemaDatabase.from_ron_file(schema_p, use_cache=True)
    assert db3.get_latest("cache_test_tables").version == 1


def test_needs_db_migration_precheck_skips_unchanged_vault_rebuild(tmp_path: Path) -> None:
    """When `skip_unchanged_deploy=True`, Category A mods must skip creating a Git vault."""
    ws_dir = tmp_path / "ws"
    mod_a = ws_dir / "700001"
    mod_a.mkdir(parents=True)
    (mod_a / "pure_lua.pack").write_bytes(
        build_pfh5_bytes([("script/hello.lua", b"-- hi", False)])
    )

    vault_dir = tmp_path / "vault"
    game_data = tmp_path / "game" / "data"
    game_data.mkdir(parents=True)

    orch = BatchUpdateOrchestrator(
        workshop_dir=ws_dir,
        game_data_dir=game_data,
        vault_dir=vault_dir,
        report_dir=tmp_path / "reports",
    )
    records, _, _ = orch.run_batch_update(skip_unchanged_deploy=True)
    assert len(records) == 1
    assert records[0].migration_status == MigrationStatus.NO_DB_CHANGES
    assert records[0].engine_used == "precheck-unchanged"
    assert not (vault_dir / "700001" / ".git").exists()


def test_parallel_batch_update_matches_sequential(tmp_path: Path) -> None:
    """Parallel `run_batch_update(max_workers=4)` yields identical deterministic records."""
    ws_dir = tmp_path / "ws"
    for mid in ("1001", "1002", "1003", "1004"):
        d = ws_dir / mid
        d.mkdir(parents=True)
        (d / f"mod_{mid}.pack").write_bytes(
            build_pfh5_bytes([(f"script/m_{mid}.lua", b"-- test", False)])
        )

    orch_seq = BatchUpdateOrchestrator(
        workshop_dir=ws_dir,
        game_data_dir=tmp_path / "data_seq",
        vault_dir=tmp_path / "vault_seq",
        report_dir=tmp_path / "rep_seq",
    )
    recs_seq, _, _ = orch_seq.run_batch_update(
        skip_unchanged_deploy=False, max_workers=1
    )

    orch_par = BatchUpdateOrchestrator(
        workshop_dir=ws_dir,
        game_data_dir=tmp_path / "data_par",
        vault_dir=tmp_path / "vault_par",
        report_dir=tmp_path / "rep_par",
    )
    recs_par, _, _ = orch_par.run_batch_update(
        skip_unchanged_deploy=False, max_workers=4
    )

    assert [(r.workshop_mod_id, r.pack_filename, r.migration_status, r.git_total_commits) for r in recs_seq] == [
        (r.workshop_mod_id, r.pack_filename, r.migration_status, r.git_total_commits) for r in recs_par
    ]










