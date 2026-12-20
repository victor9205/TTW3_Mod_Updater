"""
Binary PFH5 PackFile reader, classifier, DB header inspector, and streaming writer
for Total War: Warhammer III (.pack) archives.

Implements Creative Assembly's PFH5 specification as used by RPFM (rpfm_lib):
  Offset 0x00..0x04 : Magic ("PFH5")
  Offset 0x04..0x08 : byte_mask (u32 LE) -> lower 4 bits = PackType, upper bits = flags
  Offset 0x08..0x0C : ref_file_count (u32 LE)
  Offset 0x0C..0x10 : pack_file_index_size (u32 LE)
  Offset 0x10..0x14 : packed_file_count (u32 LE)
  Offset 0x14..0x18 : packed_file_index_size (u32 LE)
  Offset 0x18..0x1C : header_timestamp (u32 LE, Unix epoch)
  [Optional +24B if HAS_BIG_HEADER (0x10) bit is set]
"""

from __future__ import annotations

import enum
import hashlib
import logging
import lzma
import os
import shutil
import struct
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Dict, Iterable, List, Optional, Tuple

try:
    import zstandard as zstd
except ImportError:  # pragma: no cover
    zstd = None

try:
    import lz4.frame as lz4_frame
except ImportError:  # pragma: no cover
    lz4_frame = None

logger = logging.getLogger(__name__)

PFH5_MAGIC = b"PFH5"
PFH_BASE_HEADER_SIZE = 28
PFH_BIG_HEADER_EXTRA_SIZE = 24

# Bitmask flags in PFH5 byte_mask (upper bits above 0x0F)
PFH_TYPE_MASK = 0x0F
PFH_FLAG_HAS_BIG_HEADER = 0x10
PFH_FLAG_HAS_ENCRYPTED_INDEX = 0x20
PFH_FLAG_HAS_INDEX_TIMESTAMPS = 0x40
PFH_FLAG_HAS_ENCRYPTED_DATA = 0x80

# Binary DB Table Header Markers (Little-Endian byte sequences)
DB_GUID_MARKER = b"\xfd\xfe\xfc\xff"
DB_VERSION_MARKER = b"\xfc\xfd\xfe\xff"

# Zstandard & LZ4 frame magic numbers
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
LZ4_MAGIC = b"\x04\x22\x4d\x18"

STREAM_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB streaming chunks for large asset packs


class PackType(enum.IntEnum):
    """PFH5 PackFile type encoded in (byte_mask & 0x0F)."""

    BOOT = 0
    RELEASE = 1
    PATCH = 2
    MOD = 3
    MOVIE = 4

    @classmethod
    def label(cls, value: int) -> str:
        try:
            return cls(value).name.capitalize()
        except ValueError:
            return f"Unknown({value})"


class ModCategory(str, enum.Enum):
    """Classification categories for discovered .pack files."""

    CATEGORY_A = "Category A"  # Pure Assets / Lua Scripts / Movies (No db/ tables)
    CATEGORY_B = "Category B"  # Database Mods (Contains binary db/*_tables/*)
    CATEGORY_C = "Category C"  # Corrupted / Non-PFH5 / Encrypted / Truncated


@dataclass
class DBHeaderInfo:
    """Metadata parsed from the binary header of a Total War db/*_tables/* subfile."""

    table_type: str
    subtable_name: str
    internal_path: str
    version: int = 0
    guid: str = ""
    row_count: int = 0
    header_size: int = 0
    uncompressed_size: int = 0
    sha256: str = ""
    valid_binary_db: bool = True
    parse_note: str = ""


@dataclass
class PackedFileEntry:
    """Single file entry indexed inside a PFH5 archive."""

    raw_path: str  # Original path inside index (typically backslash-separated)
    path: str  # Normalized forward-slash path (e.g. "db/units_tables/my_units")
    size: int  # Stored byte length in payload section
    data_offset: int  # Absolute byte offset in the .pack file
    is_compressed: bool = False
    entry_timestamp: Optional[int] = None

    @property
    def is_db_table(self) -> bool:
        parts = self.path.split("/")
        if len(parts) < 3 or parts[0].lower() != "db":
            return False
        table_dir = parts[1].lower()
        leaf = parts[-1].lower()
        if not table_dir.endswith("_tables"):
            return False
        # Exclude accidental text/xml/tsv/image artifacts placed under db/
        if leaf.endswith((".xml", ".tsv", ".csv", ".txt", ".lua", ".png", ".dds", ".md")):
            return False
        return True

    @property
    def is_lua_script(self) -> bool:
        lower = self.path.lower()
        return lower.startswith("script/") or lower.endswith(".lua")

    @property
    def is_loc_file(self) -> bool:
        lower = self.path.lower()
        return lower.startswith("text/") or lower.endswith(".loc")

    @property
    def is_ui_file(self) -> bool:
        return self.path.lower().startswith("ui/")

    @property
    def table_type(self) -> str:
        parts = self.path.split("/")
        return parts[1] if len(parts) >= 3 else ""

    @property
    def subtable_name(self) -> str:
        parts = self.path.split("/")
        return "/".join(parts[2:]) if len(parts) >= 3 else ""


@dataclass
class PackHeader:
    """Parsed PFH5 binary header."""

    magic: bytes
    byte_mask: int
    ref_file_count: int
    pack_file_index_size: int
    packed_file_count: int
    packed_file_index_size: int
    timestamp: int
    extended_header: bytes = b""
    dependent_packs: List[str] = field(default_factory=list)

    @property
    def pack_type_id(self) -> int:
        return self.byte_mask & PFH_TYPE_MASK

    @property
    def pack_type_name(self) -> str:
        return PackType.label(self.pack_type_id)

    @property
    def bit_flags(self) -> int:
        return self.byte_mask & ~PFH_TYPE_MASK

    @property
    def has_big_header(self) -> bool:
        return bool(self.byte_mask & PFH_FLAG_HAS_BIG_HEADER)

    @property
    def has_encrypted_index(self) -> bool:
        return bool(self.byte_mask & PFH_FLAG_HAS_ENCRYPTED_INDEX)

    @property
    def has_index_timestamps(self) -> bool:
        return bool(self.byte_mask & PFH_FLAG_HAS_INDEX_TIMESTAMPS)

    @property
    def has_encrypted_data(self) -> bool:
        return bool(self.byte_mask & PFH_FLAG_HAS_ENCRYPTED_DATA)

    @property
    def header_byte_length(self) -> int:
        return PFH_BASE_HEADER_SIZE + (PFH_BIG_HEADER_EXTRA_SIZE if self.has_big_header else 0)

    @property
    def data_start_offset(self) -> int:
        return self.header_byte_length + self.pack_file_index_size + self.packed_file_index_size


@dataclass
class PackInspectionResult:
    """Full classification and index metadata for a discovered Workshop .pack file."""

    workshop_mod_id: str
    pack_path: Path
    pack_filename: str
    file_size: int
    category: ModCategory
    header: Optional[PackHeader] = None
    entries: List[PackedFileEntry] = field(default_factory=list)
    db_tables: List[DBHeaderInfo] = field(default_factory=list)
    db_count: int = 0
    lua_count: int = 0
    loc_count: int = 0
    ui_count: int = 0
    asset_count: int = 0
    error_message: str = ""
    sha256: str = ""

    @property
    def contents_summary(self) -> str:
        if self.category == ModCategory.CATEGORY_C:
            return f"Invalid ({self.error_message or 'Corrupted'})"
        parts: List[str] = []
        if self.db_count:
            parts.append(f"DB:{self.db_count}")
        if self.lua_count:
            parts.append(f"Lua:{self.lua_count}")
        if self.loc_count:
            parts.append(f"Loc:{self.loc_count}")
        total_assets = self.ui_count + self.asset_count
        if total_assets:
            parts.append(f"Assets:{total_assets}")
        return ", ".join(parts) if parts else "Empty Pack"

    def to_manifest_dict(self) -> Dict[str, object]:
        """Produce a deterministic, Git-diffable JSON dictionary for manifest.json."""
        return {
            "workshop_mod_id": self.workshop_mod_id,
            "pack_filename": self.pack_filename,
            "file_size": self.file_size,
            "pack_sha256": self.sha256,
            "category": self.category.value,
            "header": {
                "magic": self.header.magic.decode("ascii", errors="replace") if self.header else "",
                "pack_type_id": self.header.pack_type_id if self.header else None,
                "pack_type": self.header.pack_type_name if self.header else "Invalid",
                "bit_flags": self.header.bit_flags if self.header else 0,
                "timestamp": self.header.timestamp if self.header else 0,
                "packed_file_count": self.header.packed_file_count if self.header else 0,
                "dependent_packs": list(self.header.dependent_packs) if self.header else [],
            },
            "counts": {
                "db_tables": self.db_count,
                "lua_scripts": self.lua_count,
                "loc_files": self.loc_count,
                "ui_files": self.ui_count,
                "assets": self.asset_count,
            },
            "db_tables": [
                {
                    "path": db.internal_path,
                    "table_type": db.table_type,
                    "subtable_name": db.subtable_name,
                    "schema_version": db.version,
                    "row_count": db.row_count,
                    "guid": db.guid,
                    "uncompressed_size": db.uncompressed_size,
                    "sha256": db.sha256,
                }
                for db in sorted(self.db_tables, key=lambda item: item.internal_path)
            ],
        }


def compute_file_sha256(file_path: Path | str) -> str:
    """Stream-compute the SHA-256 hex digest of a file without loading it all into RAM."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def decompress_pfh5_payload(raw_bytes: bytes, is_compressed: bool) -> bytes:
    """
    Decompress a PFH5 packed file payload.

    In Total War PFH5 archives (RPFM / Creative Assembly):
      - Uncompressed payloads are stored verbatim.
      - Compressed payloads start with u32 LE `uncompressed_size` followed by:
          * Zstandard frame (magic 28 B5 2F FD) — standard in Warhammer III
          * LZ4 frame (magic 04 22 4D 18)
          * Legacy LZMA1 stream (5-byte properties + raw stream, padded with 8-byte size in header)
    """
    if not is_compressed or not raw_bytes:
        return raw_bytes

    if len(raw_bytes) < 5:
        raise ValueError(f"Compressed PFH5 payload too short ({len(raw_bytes)} bytes)")

    expected_size = struct.unpack_from("<I", raw_bytes, 0)[0]
    if expected_size == 0:
        return b""

    body = raw_bytes[4:]

    # 1. Zstandard frame (WH3 default compression)
    if body.startswith(ZSTD_MAGIC):
        if zstd is None:
            raise RuntimeError("zstandard package is required to decompress Zstd PFH5 payloads")
        dctx = zstd.ZstdDecompressor()
        with dctx.stream_reader(body) as reader:
            out = reader.read()
        return out

    # 2. LZ4 frame
    if body.startswith(LZ4_MAGIC):
        if lz4_frame is None:
            raise RuntimeError("lz4 package is required to decompress LZ4 PFH5 payloads")
        return lz4_frame.decompress(body)

    # 3. Legacy CA LZMA1 format: [u32 uncompressed_size][5B lzma props][compressed stream]
    if len(body) >= 5:
        # Reconstruct standard 13-byte LZMA_ALONE header: [5B props][u64 LE uncompressed_size]
        lzma_alone = body[:5] + struct.pack("<Q", expected_size) + body[5:]
        return lzma.decompress(lzma_alone, format=lzma.FORMAT_ALONE)

    raise ValueError("Unrecognized PFH5 payload compression format")


def compress_pfh5_payload(plain_bytes: bytes, level: int = 3) -> bytes:
    """
    Compress a payload using Total War: Warhammer III's standard PFH5 Zstandard container:
    [u32 LE uncompressed_size] + [Zstandard frame with content size].
    """
    if zstd is None:
        raise RuntimeError("zstandard package is required to compress PFH5 payloads")
    cctx = zstd.ZstdCompressor(level=level, write_content_size=True)
    compressed_frame = cctx.compress(plain_bytes)
    return struct.pack("<I", len(plain_bytes)) + compressed_frame


def inspect_db_table_bytes(
    plain_bytes: bytes,
    internal_path: str,
    table_type: str = "",
    subtable_name: str = "",
) -> DBHeaderInfo:
    """
    Parse the binary header of an uncompressed Total War database table (`db/*_tables/*`).

    Binary layout:
      [Optional] FD FE FC FF + u16 char_len + UTF-16LE GUID string
      [Optional] FC FD FE FF + i32 schema_version  (if omitted, version == 0)
      u8 mystery_byte (typically 0x01)
      u32 LE row_count
      <packed row records...>
    """
    if not table_type or not subtable_name:
        parts = internal_path.split("/")
        table_type = table_type or (parts[1] if len(parts) >= 3 else "")
        subtable_name = subtable_name or ("/".join(parts[2:]) if len(parts) >= 3 else "")

    sha = hashlib.sha256(plain_bytes).hexdigest()
    info = DBHeaderInfo(
        table_type=table_type,
        subtable_name=subtable_name,
        internal_path=internal_path,
        uncompressed_size=len(plain_bytes),
        sha256=sha,
    )

    offset = 0
    total = len(plain_bytes)
    if total < 5:
        info.valid_binary_db = False
        info.parse_note = f"Payload too small for DB header ({total} bytes)"
        return info

    # Optional GUID marker (FD FE FC FF) and Version marker (FC FD FE FF) can appear in order
    for _ in range(2):
        if offset + 4 <= total and plain_bytes[offset : offset + 4] == DB_GUID_MARKER:
            offset += 4
            if offset + 2 > total:
                info.valid_binary_db = False
                info.parse_note = "Truncated DB GUID length"
                return info
            guid_chars = struct.unpack_from("<H", plain_bytes, offset)[0]
            offset += 2
            byte_len = guid_chars * 2
            if offset + byte_len > total:
                info.valid_binary_db = False
                info.parse_note = "Truncated DB GUID string"
                return info
            info.guid = plain_bytes[offset : offset + byte_len].decode("utf-16-le", errors="replace")
            offset += byte_len
        elif offset + 4 <= total and plain_bytes[offset : offset + 4] == DB_VERSION_MARKER:
            offset += 4
            if offset + 4 > total:
                info.valid_binary_db = False
                info.parse_note = "Truncated DB version integer"
                return info
            info.version = struct.unpack_from("<i", plain_bytes, offset)[0]
            offset += 4

    if offset + 5 > total:
        info.valid_binary_db = False
        info.parse_note = "Truncated DB entry_count header"
        return info

    # 1-byte marker (usually 0x01 or 0x00) + u32 LE row_count
    info.row_count = struct.unpack_from("<I", plain_bytes, offset + 1)[0]
    info.header_size = offset + 5
    return info


def _parse_null_terminated_strings(buf: bytes, expected_count: int) -> List[str]:
    """Parse `expected_count` null-terminated UTF-8 strings from `buf`."""
    if expected_count == 0 or not buf:
        return []
    parts = buf.split(b"\x00")
    result: List[str] = []
    for raw in parts:
        if len(result) >= expected_count:
            break
        if raw:
            result.append(raw.decode("utf-8", errors="replace"))
    return result


def parse_pack_file(
    pack_path: Path | str,
    workshop_mod_id: Optional[str] = None,
    compute_pack_hash: bool = False,
    inspect_db_headers: bool = True,
) -> PackInspectionResult:
    """
    Parse a `.pack` file's PFH5 header, directory index, and (if present) binary DB headers,
    classifying it into Category A (Assets/Lua/Movie), Category B (DB Tables), or Category C (Corrupted).
    """
    path = Path(pack_path)
    mod_id = workshop_mod_id or path.parent.name

    try:
        stat = path.stat()
        file_size = stat.st_size
    except OSError as exc:
        return PackInspectionResult(
            workshop_mod_id=mod_id,
            pack_path=path,
            pack_filename=path.name,
            file_size=0,
            category=ModCategory.CATEGORY_C,
            error_message=f"OS read error: {exc}",
        )

    pack_sha = compute_file_sha256(path) if compute_pack_hash and file_size > 0 else ""

    if file_size < PFH_BASE_HEADER_SIZE:
        return PackInspectionResult(
            workshop_mod_id=mod_id,
            pack_path=path,
            pack_filename=path.name,
            file_size=file_size,
            category=ModCategory.CATEGORY_C,
            error_message=f"File smaller than 28-byte PFH5 header ({file_size} bytes)",
            sha256=pack_sha,
        )

    try:
        with open(path, "rb") as fh:
            raw_hdr = fh.read(PFH_BASE_HEADER_SIZE)
            magic = raw_hdr[:4]
            if magic != PFH5_MAGIC:
                magic_label = magic.decode("ascii", errors="replace")
                return PackInspectionResult(
                    workshop_mod_id=mod_id,
                    pack_path=path,
                    pack_filename=path.name,
                    file_size=file_size,
                    category=ModCategory.CATEGORY_C,
                    error_message=f"Non-PFH5 magic signature: {magic_label!r}",
                    sha256=pack_sha,
                )

            (
                byte_mask,
                ref_file_count,
                pack_file_index_size,
                packed_file_count,
                packed_file_index_size,
                timestamp,
            ) = struct.unpack("<6I", raw_hdr[4:28])

            ext_hdr = b""
            if byte_mask & PFH_FLAG_HAS_BIG_HEADER:
                ext_hdr = fh.read(PFH_BIG_HEADER_EXTRA_SIZE)
                if len(ext_hdr) < PFH_BIG_HEADER_EXTRA_SIZE:
                    return PackInspectionResult(
                        workshop_mod_id=mod_id,
                        pack_path=path,
                        pack_filename=path.name,
                        file_size=file_size,
                        category=ModCategory.CATEGORY_C,
                        error_message="Truncated PFH5 extended header",
                        sha256=pack_sha,
                    )

            header = PackHeader(
                magic=magic,
                byte_mask=byte_mask,
                ref_file_count=ref_file_count,
                pack_file_index_size=pack_file_index_size,
                packed_file_count=packed_file_count,
                packed_file_index_size=packed_file_index_size,
                timestamp=timestamp,
                extended_header=ext_hdr,
            )

            if header.pack_type_id > PackType.MOVIE:
                return PackInspectionResult(
                    workshop_mod_id=mod_id,
                    pack_path=path,
                    pack_filename=path.name,
                    file_size=file_size,
                    category=ModCategory.CATEGORY_C,
                    header=header,
                    error_message=f"Invalid PFH5 pack type ID: {header.pack_type_id}",
                    sha256=pack_sha,
                )

            if header.has_encrypted_index or header.has_encrypted_data:
                return PackInspectionResult(
                    workshop_mod_id=mod_id,
                    pack_path=path,
                    pack_filename=path.name,
                    file_size=file_size,
                    category=ModCategory.CATEGORY_C,
                    header=header,
                    error_message="Encrypted PFH5 packfile cannot be modified safely",
                    sha256=pack_sha,
                )

            if header.data_start_offset > file_size:
                return PackInspectionResult(
                    workshop_mod_id=mod_id,
                    pack_path=path,
                    pack_filename=path.name,
                    file_size=file_size,
                    category=ModCategory.CATEGORY_C,
                    header=header,
                    error_message=(
                        f"PFH5 index exceeds file size ({header.data_start_offset} > {file_size})"
                    ),
                    sha256=pack_sha,
                )

            ref_buf = fh.read(pack_file_index_size) if pack_file_index_size else b""
            header.dependent_packs = _parse_null_terminated_strings(ref_buf, ref_file_count)

            idx_buf = fh.read(packed_file_index_size) if packed_file_index_size else b""
            if len(idx_buf) != packed_file_index_size:
                return PackInspectionResult(
                    workshop_mod_id=mod_id,
                    pack_path=path,
                    pack_filename=path.name,
                    file_size=file_size,
                    category=ModCategory.CATEGORY_C,
                    header=header,
                    error_message="Truncated PFH5 packed file index buffer",
                    sha256=pack_sha,
                )

            entries: List[PackedFileEntry] = []
            cursor = 0
            idx_len = len(idx_buf)
            has_ts = header.has_index_timestamps
            running_data_offset = header.data_start_offset

            for entry_idx in range(packed_file_count):
                min_needed = 4 + (4 if has_ts else 0) + 1 + 1
                if cursor + min_needed > idx_len:
                    return PackInspectionResult(
                        workshop_mod_id=mod_id,
                        pack_path=path,
                        pack_filename=path.name,
                        file_size=file_size,
                        category=ModCategory.CATEGORY_C,
                        header=header,
                        error_message=f"Corrupted index at entry {entry_idx}/{packed_file_count}",
                        sha256=pack_sha,
                    )

                item_size = struct.unpack_from("<I", idx_buf, cursor)[0]
                cursor += 4

                item_ts: Optional[int] = None
                if has_ts:
                    item_ts = struct.unpack_from("<I", idx_buf, cursor)[0]
                    cursor += 4

                is_compressed = idx_buf[cursor] != 0
                cursor += 1

                nul_pos = idx_buf.find(b"\x00", cursor)
                if nul_pos == -1:
                    return PackInspectionResult(
                        workshop_mod_id=mod_id,
                        pack_path=path,
                        pack_filename=path.name,
                        file_size=file_size,
                        category=ModCategory.CATEGORY_C,
                        header=header,
                        error_message=f"Unterminated path string at entry {entry_idx}",
                        sha256=pack_sha,
                    )

                raw_path = idx_buf[cursor:nul_pos].decode("utf-8", errors="replace")
                norm_path = raw_path.replace("\\", "/").lstrip("/")
                cursor = nul_pos + 1

                entries.append(
                    PackedFileEntry(
                        raw_path=raw_path,
                        path=norm_path,
                        size=item_size,
                        data_offset=running_data_offset,
                        is_compressed=is_compressed,
                        entry_timestamp=item_ts,
                    )
                )
                running_data_offset += item_size

            if running_data_offset > file_size:
                return PackInspectionResult(
                    workshop_mod_id=mod_id,
                    pack_path=path,
                    pack_filename=path.name,
                    file_size=file_size,
                    category=ModCategory.CATEGORY_C,
                    header=header,
                    error_message=(
                        f"Truncated PFH5 payload data (expected >= {running_data_offset} bytes, "
                        f"got {file_size})"
                    ),
                    sha256=pack_sha,
                )

            db_entries: List[PackedFileEntry] = []
            lua_count = 0
            loc_count = 0
            ui_count = 0
            asset_count = 0

            for entry in entries:
                if entry.is_db_table:
                    db_entries.append(entry)
                elif entry.is_lua_script:
                    lua_count += 1
                elif entry.is_loc_file:
                    loc_count += 1
                elif entry.is_ui_file:
                    ui_count += 1
                else:
                    asset_count += 1

            db_headers: List[DBHeaderInfo] = []
            if inspect_db_headers and db_entries:
                for db_entry in db_entries:
                    fh.seek(db_entry.data_offset)
                    raw_payload = fh.read(db_entry.size)
                    plain_payload = decompress_pfh5_payload(raw_payload, db_entry.is_compressed)
                    db_info = inspect_db_table_bytes(
                        plain_payload,
                        internal_path=db_entry.path,
                        table_type=db_entry.table_type,
                        subtable_name=db_entry.subtable_name,
                    )
                    db_headers.append(db_info)

            category = ModCategory.CATEGORY_B if db_entries else ModCategory.CATEGORY_A
            return PackInspectionResult(
                workshop_mod_id=mod_id,
                pack_path=path,
                pack_filename=path.name,
                file_size=file_size,
                category=category,
                header=header,
                entries=entries,
                db_tables=db_headers,
                db_count=len(db_entries),
                lua_count=lua_count,
                loc_count=loc_count,
                ui_count=ui_count,
                asset_count=asset_count,
                sha256=pack_sha,
            )

    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to parse pack %s: %s", path, exc)
        return PackInspectionResult(
            workshop_mod_id=mod_id,
            pack_path=path,
            pack_filename=path.name,
            file_size=file_size,
            category=ModCategory.CATEGORY_C,
            error_message=str(exc),
            sha256=pack_sha,
        )


def read_packed_file_bytes(
    pack_path: Path | str,
    entry: PackedFileEntry,
    decompress: bool = True,
) -> bytes:
    """Read (and optionally decompress) a single PackedFileEntry's payload from disk."""
    with open(pack_path, "rb") as fh:
        fh.seek(entry.data_offset)
        raw = fh.read(entry.size)
    if len(raw) != entry.size:
        raise IOError(f"Short read for {entry.path} in {pack_path}")
    return decompress_pfh5_payload(raw, entry.is_compressed) if decompress else raw


def normalize_pfh5_header_in_place(
    pack_path: Path | str,
    timestamp: Optional[int] = None,
    preserve_movie_type: bool = True,
) -> Tuple[int, int]:
    """
    Update a PFH5 file's 28-byte header in place (O(1) I/O, safe for multi-GB asset packs):
      - Ensures pack type is Mod (3) unless explicitly Movie (4) (when preserve_movie_type=True).
      - Updates header timestamp at 0x18..0x1C so TTW3 Mod Manager does not flag it as Outdated.

    Returns `(new_pack_type_id, new_timestamp)`.
    """
    path = Path(pack_path)
    new_ts = int(time.time()) if timestamp is None else int(timestamp) & 0xFFFFFFFF

    with open(path, "r+b") as fh:
        hdr = fh.read(PFH_BASE_HEADER_SIZE)
        if len(hdr) < PFH_BASE_HEADER_SIZE or hdr[:4] != PFH5_MAGIC:
            raise ValueError(f"Cannot normalize non-PFH5 header: {path}")

        byte_mask = struct.unpack_from("<I", hdr, 4)[0]
        current_type = byte_mask & PFH_TYPE_MASK
        flags = byte_mask & ~PFH_TYPE_MASK

        if preserve_movie_type and current_type == int(PackType.MOVIE):
            target_type = int(PackType.MOVIE)
        else:
            target_type = int(PackType.MOD)

        new_byte_mask = flags | target_type
        fh.seek(4)
        fh.write(struct.pack("<I", new_byte_mask))
        fh.seek(24)
        fh.write(struct.pack("<I", new_ts))
        fh.flush()

    return target_type, new_ts


def rebuild_pfh5_pack(
    source_pack_path: Path | str,
    dest_pack_path: Path | str,
    replaced_payloads: Optional[Dict[str, bytes]] = None,
    removed_paths: Optional[Iterable[str]] = None,
    timestamp: Optional[int] = None,
    preserve_movie_type: bool = True,
) -> Tuple[int, int]:
    """
    Stream-rebuild a PFH5 `.pack` file, replacing any internal normalized paths present in
    `replaced_payloads` (values are UNCOMPRESSED bytes) and omitting any paths in
    `removed_paths`, while streaming untouched assets directly from `source_pack_path`
    in 4 MiB chunks.

    Safe when `source_pack_path == dest_pack_path` (writes to a temporary sibling file and
    atomically replaces `dest_pack_path`).
    """
    src_path = Path(source_pack_path)
    dst_path = Path(dest_pack_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    replacements = {
        k.replace("\\", "/").lstrip("/"): v for k, v in (replaced_payloads or {}).items()
    }
    removals = {
        p.replace("\\", "/").lstrip("/") for p in (removed_paths or ())
    }

    parsed = parse_pack_file(src_path, inspect_db_headers=False)
    if parsed.category == ModCategory.CATEGORY_C or parsed.header is None:
        raise ValueError(f"Cannot rebuild invalid PFH5 pack {src_path}: {parsed.error_message}")

    hdr = parsed.header
    new_ts = int(time.time()) if timestamp is None else int(timestamp) & 0xFFFFFFFF
    current_type = hdr.pack_type_id
    target_type = (
        int(PackType.MOVIE)
        if (preserve_movie_type and current_type == int(PackType.MOVIE))
        else int(PackType.MOD)
    )
    new_byte_mask = hdr.bit_flags | target_type

    kept_entries: List[PackedFileEntry] = [
        e for e in parsed.entries if e.path not in removals
    ]

    # Pre-encode replacement payloads (preserving compression flag if original was compressed)
    encoded_replacements: Dict[int, Tuple[bytes, bool]] = {}
    for idx, entry in enumerate(kept_entries):
        if entry.path in replacements:
            plain = replacements[entry.path]
            if entry.is_compressed and zstd is not None:
                encoded_replacements[idx] = (compress_pfh5_payload(plain), True)
            else:
                encoded_replacements[idx] = (plain, False)

    # Read original dependent pack index verbatim so exact bytes are preserved
    with open(src_path, "rb") as src_fh:
        src_fh.seek(hdr.header_byte_length)
        dep_index_bytes = src_fh.read(hdr.pack_file_index_size)

        # Build updated PackedFile index buffer
        idx_chunks: List[bytes] = []
        has_ts = hdr.has_index_timestamps
        for idx, entry in enumerate(kept_entries):
            if idx in encoded_replacements:
                payload_bytes, comp_flag = encoded_replacements[idx]
                item_size = len(payload_bytes)
            else:
                item_size = entry.size
                comp_flag = entry.is_compressed

            raw_path_bytes = entry.raw_path.encode("utf-8") + b"\x00"
            if has_ts:
                entry_ts = entry.entry_timestamp if entry.entry_timestamp is not None else new_ts
                idx_chunks.append(
                    struct.pack("<IIB", item_size, entry_ts, 1 if comp_flag else 0) + raw_path_bytes
                )
            else:
                idx_chunks.append(
                    struct.pack("<IB", item_size, 1 if comp_flag else 0) + raw_path_bytes
                )

        new_index_bytes = b"".join(idx_chunks)

        fd, tmp_name = tempfile.mkstemp(
            prefix=".pfh5_tmp_", suffix=".pack", dir=str(dst_path.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out_fh:
                out_fh.write(PFH5_MAGIC)
                out_fh.write(
                    struct.pack(
                        "<6I",
                        new_byte_mask,
                        hdr.ref_file_count,
                        len(dep_index_bytes),
                        len(kept_entries),
                        len(new_index_bytes),
                        new_ts,
                    )
                )
                if hdr.has_big_header:
                    out_fh.write(hdr.extended_header)
                if dep_index_bytes:
                    out_fh.write(dep_index_bytes)
                if new_index_bytes:
                    out_fh.write(new_index_bytes)

                # Stream payloads sequentially
                for idx, entry in enumerate(kept_entries):
                    if idx in encoded_replacements:
                        out_fh.write(encoded_replacements[idx][0])
                    else:
                        _copy_file_range(src_fh, out_fh, entry.data_offset, entry.size)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    os.replace(tmp_path, dst_path)
    return target_type, new_ts


def _copy_file_range(src_fh: BinaryIO, dst_fh: BinaryIO, offset: int, size: int) -> None:
    """Copy `size` bytes from `src_fh` at `offset` into `dst_fh` using fixed memory chunks."""
    src_fh.seek(offset)
    remaining = size
    while remaining > 0:
        to_read = min(STREAM_CHUNK_SIZE, remaining)
        chunk = src_fh.read(to_read)
        if not chunk:
            raise IOError(f"Unexpected EOF while streaming pack payload ({remaining} bytes left)")
        dst_fh.write(chunk)
        remaining -= len(chunk)


def discover_workshop_packs(
    workshop_dir: Path | str,
    compute_hashes: bool = False,
    inspect_db_headers: bool = True,
    max_workers: int = 8,
) -> List[PackInspectionResult]:
    """
    Recursively scan `workshop_dir` (e.g. `H:\\SteamLibrary\\steamapps\\workshop\\content\\1142710`)
    for all `*.pack` files, extracting `<WORKSHOP_MOD_ID>` from the top-level subdirectory under
    `workshop_dir` and classifying every pack.
    """
    root = Path(workshop_dir)
    if not root.exists():
        logger.warning("Workshop directory does not exist: %s", root)
        return []

    discovered: List[Tuple[str, Path]] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in sorted(filenames):
            if fname.lower().endswith(".pack"):
                full_path = Path(dirpath) / fname
                try:
                    rel = full_path.relative_to(root)
                    mod_id = rel.parts[0] if len(rel.parts) > 1 else root.name
                except ValueError:
                    mod_id = full_path.parent.name
                discovered.append((mod_id, full_path))

    discovered.sort(key=lambda item: (item[0], item[1].name.lower()))
    if not discovered:
        return []

    def _inspect_one(item: Tuple[str, Path]) -> PackInspectionResult:
        mod_id, p_path = item
        return parse_pack_file(
            p_path,
            workshop_mod_id=mod_id,
            compute_pack_hash=compute_hashes,
            inspect_db_headers=inspect_db_headers,
        )

    workers = max(1, min(int(max_workers), len(discovered)))
    if workers == 1 or len(discovered) <= 4:
        return [_inspect_one(item) for item in discovered]

    # ThreadPoolExecutor.map preserves the deterministic sorted order of `discovered`
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(_inspect_one, discovered))


def resolve_game_data_folder(
    preferred_path: Optional[Path | str] = None,
    workshop_dir: Optional[Path | str] = None,
    fallback_dir: Path | str = "./updated_packs",
) -> Tuple[Path, bool]:
    """
    Auto-detect Total War: Warhammer III `data` folder relative to the Workshop path,
    standard Steam library paths, or RPFM's `settings.json`.
    Falls back to `./updated_packs` if no installation directory is found.

    Returns `(resolved_path, is_actual_game_data_dir)`.
    """
    if preferred_path is not None and str(preferred_path).strip() != "":
        explicit = Path(preferred_path)
        if explicit.name.lower() != "data" and (explicit / "data").is_dir():
            return (explicit / "data").resolve(), True
        explicit.mkdir(parents=True, exist_ok=True)
        return explicit.resolve(), True

    candidates: List[Path] = []

    # 1. Derive relative to Workshop path: .../steamapps/workshop/content/1142710 -> .../steamapps/common/Total War WARHAMMER III/data
    if workshop_dir:
        ws = Path(workshop_dir).resolve()
        for parent in ws.parents:
            if parent.name.lower() == "steamapps":
                candidates.append(parent / "common" / "Total War WARHAMMER III" / "data")
                break

    # 2. Default requested SteamLibrary path on H: and common drives
    candidates.append(Path(r"H:\SteamLibrary\steamapps\common\Total War WARHAMMER III\data"))
    for drive in ("C", "D", "E", "F", "G"):
        candidates.append(
            Path(rf"{drive}:\Program Files (x86)\Steam\steamapps\common\Total War WARHAMMER III\data")
        )
        candidates.append(
            Path(rf"{drive}:\SteamLibrary\steamapps\common\Total War WARHAMMER III\data")
        )

    # 3. Check RPFM settings.json if available on Windows
    appdata = os.environ.get("APPDATA")
    if appdata:
        rpfm_settings = Path(appdata) / "FrodoWazEre" / "rpfm" / "config" / "settings.json"
        if rpfm_settings.is_file():
            try:
                import json

                cfg = json.loads(rpfm_settings.read_text(encoding="utf-8"))
                wh3_root = cfg.get("string", {}).get("warhammer_3", "")
                if wh3_root:
                    candidates.append(Path(wh3_root) / "data")
            except Exception:  # noqa: BLE001
                pass

    for candidate in candidates:
        if candidate.is_dir():
            return candidate, True

    fb = Path(fallback_dir).resolve()
    fb.mkdir(parents=True, exist_ok=True)
    return fb, False


def deployed_pack_filename(original_pack_filename: str) -> str:
    """
    Return `<original_stem>_UPDATED.pack`, preserving the original mod name and
    preventing duplicate `_UPDATED` suffixes (or legacy `@updated_` prefixes).
    """
    from core.mod_identity import format_updated_pack_filename

    return format_updated_pack_filename(original_pack_filename)


def deploy_pack_to_game_data(
    vault_pack_path: Path | str,
    game_data_dir: Path | str,
    workshop_dir: Optional[Path | str] = None,
) -> Path:
    """
    Non-destructively deploy a committed `.pack` from `mod_git_vault/<WORKSHOP_MOD_ID>/`
    into the TTW3 `data` folder named `<original_stem>_UPDATED.pack`.

    Enforces a strict safety guardrail: NEVER writes inside the Steam Workshop folder!
    """
    src = Path(vault_pack_path).resolve()
    target_dir = Path(game_data_dir).resolve()

    if workshop_dir:
        ws_resolved = Path(workshop_dir).resolve()
        try:
            target_dir.relative_to(ws_resolved)
            raise PermissionError(
                f"SAFETY VIOLATION: Refusing to deploy inside Steam Workshop folder ({ws_resolved})"
            )
        except ValueError:
            pass

    # Secondary path check against any /workshop/content/1142710 path component
    norm_target = str(target_dir).replace("\\", "/").lower()
    if "/workshop/content/1142710" in norm_target:
        raise PermissionError(
            f"SAFETY VIOLATION: Target directory points inside Workshop 1142710 ({target_dir})"
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    dest_name = deployed_pack_filename(src.name)
    dest_path = target_dir / dest_name

    # Atomic copy via sibling temp file so the game launcher never sees a half-copied pack
    fd, tmp_name = tempfile.mkstemp(prefix=".deploy_tmp_", suffix=".pack", dir=str(target_dir))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dest_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return dest_path
