"""
RPFM CLI (`rpfm_cli.exe`) Integration & TTW3 Database Schema Migrator (`core/schema_migrator.py`).

Capabilities:
  1. Auto-detects `rpfm_cli.exe` in PATH / standard RPFM install paths (or accepts user path)
     and auto-detects `schema_wh3.ron` across local `./schemas/`, `%APPDATA%\\FrodoWazEre\\rpfm`,
     and `%LOCALAPPDATA%\\FrodoWazEre\\rpfm` (with optional one-click download from
     `Frodo45127/rpfm-schemas` using Windows native TLS trust store).
  2. Recursive-descent RON (`Rusty Object Notation`) parser for `schema_wh3.ron` extracting
     all versioned table definitions, column types, key markers, references, and defaults.
  3. Dual-mode Category B (`db/*_tables/*`) schema migration:
       - `rpfm_cli` integration (TSV extract -> schema column & version alignment -> TSV pack)
         when `rpfm_cli.exe` is present.
       - Native PFH5 + RON binary `db` table decoder and re-serializer matching Creative
         Assembly / `rpfm_lib` binary specifications (populating new mandatory columns with
         safe schema defaults and flagging destructive key changes for Manual Review).
  4. Header & Launcher Flag Normalization:
       - Refreshes PFH5 header Unix timestamp so TTW3 Mod Manager no longer marks mods Outdated.
       - Enforces pack type `Mod` (`3`) unless explicitly `Movie` (`4`).
"""

from __future__ import annotations

import csv
import logging
import os
import pickle
import shutil
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.pack_parser import (
    DB_GUID_MARKER,
    DB_VERSION_MARKER,
    ModCategory,
    PackInspectionResult,
    PackType,
    normalize_pfh5_header_in_place,
    parse_pack_file,
    read_packed_file_bytes,
    rebuild_pfh5_pack,
)
from core.reporter import MigrationStatus, TableMigrationNote

logger = logging.getLogger(__name__)

OFFICIAL_WH3_SCHEMA_URL = (
    "https://raw.githubusercontent.com/Frodo45127/rpfm-schemas/master/schema_wh3.ron"
)
MIN_VALID_SCHEMA_BYTES = 256  # Ignore 2-byte `{}` table_patches stub files
SCHEMA_CACHE_FORMAT_VERSION = 1

_SCHEMA_MEM_CACHE_LOCK = threading.Lock()
_SCHEMA_MEM_CACHE: Dict[Tuple[str, int, int], "RonSchemaDatabase"] = {}
_VANILLA_INDEX_CACHE_LOCK = threading.Lock()
_VANILLA_INDEX_CACHE: Dict[Tuple[str, int, int], "VanillaGameDBIndex"] = {}


def clear_schema_caches() -> None:
    """Clear in-memory schema and vanilla db.pack caches (useful for tests or manual reloads)."""
    with _SCHEMA_MEM_CACHE_LOCK:
        _SCHEMA_MEM_CACHE.clear()
    with _VANILLA_INDEX_CACHE_LOCK:
        _VANILLA_INDEX_CACHE.clear()


# ============================================================================
# 1. RON (Rusty Object Notation) Recursive-Descent Parser for schema_wh3.ron
# ============================================================================


class _RonParser:
    """Fast recursive-descent parser for RPFM `.ron` schema files."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 0

    def parse(self) -> Any:
        self._skip_ws_and_comments()
        val = self._parse_value()
        return val

    def _skip_ws_and_comments(self) -> None:
        s = self.text
        n = self.n
        p = self.pos
        while p < n:
            ch = s[p]
            if ch in " \t\r\n":
                p += 1
            elif ch == "/" and p + 1 < n and s[p + 1] == "/":
                nl = s.find("\n", p + 2)
                p = n if nl == -1 else nl + 1
            elif ch == "/" and p + 1 < n and s[p + 1] == "*":
                end = s.find("*/", p + 2)
                p = n if end == -1 else end + 2
            elif ch == "#" and p == 0 and p + 1 < n and s[p + 1] == "!":
                # RON `#![enable(...)]` inner attribute header
                rb = s.find("]", p + 2)
                p = n if rb == -1 else rb + 1
            else:
                break
        self.pos = p

    def _parse_value(self) -> Any:
        self._skip_ws_and_comments()
        if self.pos >= self.n:
            raise ValueError("Unexpected EOF while parsing RON value")

        ch = self.text[self.pos]
        if ch == '"':
            return self._parse_string()
        if ch == "'":
            return self._parse_char()
        if ch == "[":
            return self._parse_list()
        if ch == "{":
            return self._parse_map()
        if ch == "(":
            return self._parse_paren_struct_or_tuple()
        if ch == "-" or ch.isdigit():
            return self._parse_number()
        if ch == "r" and self.pos + 1 < self.n and self.text[self.pos + 1] in ('"', "#"):
            return self._parse_raw_string()
        return self._parse_ident_or_enum()

    def _parse_string(self) -> str:
        s = self.text
        self.pos += 1  # skip opening '"'
        chunks: List[str] = []
        while self.pos < self.n:
            esc = s.find("\\", self.pos)
            quote = s.find('"', self.pos)
            if quote == -1:
                raise ValueError("Unterminated RON string literal")
            if esc == -1 or quote < esc:
                chunks.append(s[self.pos : quote])
                self.pos = quote + 1
                return "".join(chunks)
            chunks.append(s[self.pos : esc])
            if esc + 1 >= self.n:
                raise ValueError("Trailing backslash in RON string")
            nxt = s[esc + 1]
            escape_map = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "0": "\0", "'": "'"}
            if nxt in escape_map:
                chunks.append(escape_map[nxt])
                self.pos = esc + 2
            elif nxt == "x" and esc + 3 < self.n:
                chunks.append(chr(int(s[esc + 2 : esc + 4], 16)))
                self.pos = esc + 4
            elif nxt == "u" and esc + 3 < self.n and s[esc + 2] == "{":
                close = s.find("}", esc + 3)
                chunks.append(chr(int(s[esc + 3 : close], 16)))
                self.pos = close + 1
            else:
                chunks.append(nxt)
                self.pos = esc + 2
        raise ValueError("Unterminated RON string at EOF")

    def _parse_raw_string(self) -> str:
        s = self.text
        self.pos += 1  # skip 'r'
        hashes = 0
        while self.pos < self.n and s[self.pos] == "#":
            hashes += 1
            self.pos += 1
        if self.pos >= self.n or s[self.pos] != '"':
            raise ValueError("Invalid RON raw string")
        self.pos += 1
        closing = '"' + ("#" * hashes)
        end = s.find(closing, self.pos)
        if end == -1:
            raise ValueError("Unterminated RON raw string")
        out = s[self.pos : end]
        self.pos = end + len(closing)
        return out

    def _parse_char(self) -> str:
        self.pos += 1
        if self.text[self.pos] == "\\":
            self.pos += 1
        ch = self.text[self.pos]
        self.pos += 1
        if self.pos < self.n and self.text[self.pos] == "'":
            self.pos += 1
        return ch

    def _parse_number(self) -> int | float:
        start = self.pos
        s = self.text
        if s[self.pos] == "-":
            self.pos += 1
        if self.pos + 1 < self.n and s[self.pos : self.pos + 2] in ("0x", "0X"):
            self.pos += 2
            while self.pos < self.n and (s[self.pos].isdigit() or s[self.pos].lower() in "abcdef_"):
                self.pos += 1
            return int(s[start : self.pos].replace("_", ""), 16)
        is_float = False
        while self.pos < self.n and (s[self.pos].isdigit() or s[self.pos] in "._eE+-"):
            if s[self.pos] in ".eE":
                is_float = True
            elif s[self.pos] in "+-" and s[self.pos - 1] not in "eE":
                break
            self.pos += 1
        token = s[start : self.pos].replace("_", "")
        return float(token) if is_float else int(token)

    def _parse_list(self) -> List[Any]:
        self.pos += 1  # skip '['
        items: List[Any] = []
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.n:
                raise ValueError("Unterminated RON list")
            if self.text[self.pos] == "]":
                self.pos += 1
                return items
            items.append(self._parse_value())
            self._skip_ws_and_comments()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1

    def _parse_map(self) -> Dict[Any, Any]:
        self.pos += 1  # skip '{'
        out: Dict[Any, Any] = {}
        while True:
            self._skip_ws_and_comments()
            if self.pos >= self.n:
                raise ValueError("Unterminated RON map")
            if self.text[self.pos] == "}":
                self.pos += 1
                return out
            key = self._parse_value()
            self._skip_ws_and_comments()
            if self.pos >= self.n or self.text[self.pos] != ":":
                raise ValueError(f"Expected ':' in RON map at pos {self.pos}")
            self.pos += 1
            val = self._parse_value()
            out[key] = val
            self._skip_ws_and_comments()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1

    def _parse_paren_struct_or_tuple(self) -> Any:
        self.pos += 1  # skip '('
        self._skip_ws_and_comments()
        if self.pos < self.n and self.text[self.pos] == ")":
            self.pos += 1
            return {}

        # Peek ahead to determine whether this is a named struct `(ident: val, ...)` or tuple `(v1, v2)`
        saved_pos = self.pos
        first_ident = self._try_read_identifier()
        self._skip_ws_and_comments()
        if first_ident is not None and self.pos < self.n and self.text[self.pos] == ":":
            self.pos += 1  # consume ':'
            struct_dict: Dict[str, Any] = {first_ident: self._parse_value()}
            while True:
                self._skip_ws_and_comments()
                if self.pos < self.n and self.text[self.pos] == ",":
                    self.pos += 1
                    self._skip_ws_and_comments()
                if self.pos >= self.n:
                    raise ValueError("Unterminated RON struct")
                if self.text[self.pos] == ")":
                    self.pos += 1
                    return struct_dict
                field_name = self._try_read_identifier()
                if field_name is None:
                    raise ValueError(f"Expected field identifier in RON struct at pos {self.pos}")
                self._skip_ws_and_comments()
                if self.pos >= self.n or self.text[self.pos] != ":":
                    raise ValueError(f"Expected ':' after field {field_name!r}")
                self.pos += 1
                struct_dict[field_name] = self._parse_value()

        # Tuple
        self.pos = saved_pos
        items: List[Any] = []
        while True:
            self._skip_ws_and_comments()
            if self.pos < self.n and self.text[self.pos] == ")":
                self.pos += 1
                return tuple(items)
            items.append(self._parse_value())
            self._skip_ws_and_comments()
            if self.pos < self.n and self.text[self.pos] == ",":
                self.pos += 1

    def _try_read_identifier(self) -> Optional[str]:
        start = self.pos
        s = self.text
        if start >= self.n or not (s[start].isalpha() or s[start] == "_"):
            return None
        p = start + 1
        while p < self.n and (s[p].isalnum() or s[p] == "_"):
            p += 1
        self.pos = p
        return s[start:p]

    def _parse_ident_or_enum(self) -> Any:
        ident = self._try_read_identifier()
        if ident is None:
            raise ValueError(f"Unexpected character {self.text[self.pos]!r} at pos {self.pos}")
        if ident == "true":
            return True
        if ident == "false":
            return False
        if ident == "None":
            return None

        self._skip_ws_and_comments()
        if self.pos < self.n and self.text[self.pos] == "(":
            inner = self._parse_paren_struct_or_tuple()
            if ident == "Some":
                # In RON, `Some(x)` parses as 1-tuple `(x,)` unless `x` itself was a named struct `dict`
                if isinstance(inner, tuple) and len(inner) == 1:
                    return inner[0]
                return inner
            if isinstance(inner, dict):
                inner.setdefault("__type__", ident)
                return inner
            if isinstance(inner, tuple) and len(inner) == 1:
                return (ident, inner[0])
            return (ident, inner)
        return ident


# ============================================================================
# 2. Schema Data Models & Binary DB Table Codec
# ============================================================================


@dataclass
class SchemaField:
    """Single column definition within a versioned RPFM table schema."""

    name: str
    field_type: str  # e.g. "StringU8", "I32", "F32", "Boolean", "OptionalStringU8", "ColourRGB", "SequenceU32"
    is_key: bool = False
    default_value: Optional[str] = None
    is_reference: Optional[Tuple[str, str]] = None
    ca_order: int = -1
    sub_definition: Optional["TableDefinition"] = None

    def safe_default(self) -> Any:
        """Compute the safe Python value used to populate new mandatory columns."""
        ft = self.field_type
        dv = self.default_value

        if ft == "Boolean":
            if dv is not None:
                return str(dv).strip().lower() in {"true", "1", "yes"}
            return False

        if ft in {"I16", "I32", "I64"}:
            if dv is not None:
                try:
                    return int(float(str(dv).strip()))
                except ValueError:
                    return 0
            return 0

        if ft in {"F32", "F64"}:
            if dv is not None:
                try:
                    return float(str(dv).strip())
                except ValueError:
                    return 0.0
            return 0.0

        if ft == "ColourRGB":
            if dv is not None:
                cleaned = str(dv).strip().lstrip("#")
                try:
                    return int(cleaned, 16)
                except ValueError:
                    return 0
            return 0

        if ft in {"StringU8", "StringU16"}:
            return str(dv) if dv is not None else ""

        if ft in {"OptionalI16", "OptionalI32", "OptionalI64"}:
            if dv is not None and str(dv).strip() != "":
                try:
                    return int(float(str(dv).strip()))
                except ValueError:
                    return None
            return None

        if ft in {"OptionalStringU8", "OptionalStringU16"}:
            if dv is not None and str(dv) != "":
                return str(dv)
            return None

        if ft in {"SequenceU16", "SequenceU32"}:
            return []

        return ""


@dataclass
class TableDefinition:
    """Versioned schema layout for a specific Total War `*_tables` type."""

    table_type: str
    version: int
    fields: List[SchemaField] = field(default_factory=list)

    @property
    def field_map(self) -> Dict[str, SchemaField]:
        return {f.name: f for f in self.fields}

    @property
    def key_field_names(self) -> List[str]:
        return [f.name for f in self.fields if f.is_key]


class RonSchemaDatabase:
    """In-memory index of all table versions from `schema_wh3.ron`."""

    def __init__(
        self,
        schema_version: int = 0,
        definitions: Optional[Dict[str, Dict[int, TableDefinition]]] = None,
        source_path: Optional[Path] = None,
    ) -> None:
        self.schema_version = schema_version
        self.definitions: Dict[str, Dict[int, TableDefinition]] = definitions or {}
        self.source_path = source_path

    @classmethod
    def cache_path_for(cls, ron_path: Path | str) -> Path:
        p = Path(ron_path)
        return p.with_name(f"{p.name}.cache.pkl")

    @classmethod
    def from_ron_file(cls, path: Path | str, use_cache: bool = True) -> "RonSchemaDatabase":
        p = Path(path).resolve()
        st = p.stat()
        mem_key = (str(p), st.st_size, st.st_mtime_ns)

        if use_cache:
            with _SCHEMA_MEM_CACHE_LOCK:
                cached_mem = _SCHEMA_MEM_CACHE.get(mem_key)
                if cached_mem is not None:
                    return cached_mem

            cache_file = cls.cache_path_for(p)
            if cache_file.is_file():
                try:
                    with open(cache_file, "rb") as fh:
                        payload = pickle.load(fh)
                    if (
                        isinstance(payload, tuple)
                        and len(payload) == 4
                        and payload[0] == SCHEMA_CACHE_FORMAT_VERSION
                        and payload[1] == st.st_size
                        and payload[2] == st.st_mtime_ns
                        and isinstance(payload[3], RonSchemaDatabase)
                    ):
                        db_obj = payload[3]
                        db_obj.source_path = p
                        with _SCHEMA_MEM_CACHE_LOCK:
                            _SCHEMA_MEM_CACHE[mem_key] = db_obj
                        return db_obj
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Ignoring stale/corrupt schema cache %s: %s", cache_file, exc)

        raw_text = p.read_text(encoding="utf-8")
        db_obj = cls.from_ron_text(raw_text, source_path=p)

        if use_cache:
            with _SCHEMA_MEM_CACHE_LOCK:
                _SCHEMA_MEM_CACHE[mem_key] = db_obj
            cache_file = cls.cache_path_for(p)
            try:
                tmp_fd, tmp_name = tempfile.mkstemp(
                    prefix=".schema_cache_", suffix=".tmp", dir=str(p.parent)
                )
                os.close(tmp_fd)
                tmp_path = Path(tmp_name)
                try:
                    with open(tmp_path, "wb") as fh:
                        pickle.dump(
                            (SCHEMA_CACHE_FORMAT_VERSION, st.st_size, st.st_mtime_ns, db_obj),
                            fh,
                            protocol=pickle.HIGHEST_PROTOCOL,
                        )
                    os.replace(tmp_path, cache_file)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not write schema cache %s: %s", cache_file, exc)

        return db_obj

    @classmethod
    def from_ron_text(
        cls, raw_text: str, source_path: Optional[Path] = None
    ) -> "RonSchemaDatabase":
        parsed = _RonParser(raw_text).parse()
        if not isinstance(parsed, dict):
            raise ValueError("Root of schema_wh3.ron must be a RON struct")

        schema_ver = int(parsed.get("version", 0))
        raw_defs = parsed.get("definitions", {})
        if not isinstance(raw_defs, dict):
            raise ValueError("`definitions` in schema_wh3.ron must be a map")

        table_map: Dict[str, Dict[int, TableDefinition]] = {}
        for tbl_name, ver_list in raw_defs.items():
            if not isinstance(ver_list, list):
                continue
            versions_dict: Dict[int, TableDefinition] = {}
            for ver_entry in ver_list:
                if not isinstance(ver_entry, dict):
                    continue
                tdef = _build_table_definition(str(tbl_name), ver_entry)
                versions_dict[tdef.version] = tdef
            if versions_dict:
                table_map[str(tbl_name)] = versions_dict

        return cls(schema_version=schema_ver, definitions=table_map, source_path=source_path)

    def has_table(self, table_type: str) -> bool:
        return table_type in self.definitions and bool(self.definitions[table_type])

    def get_version(self, table_type: str, version: int) -> Optional[TableDefinition]:
        return self.definitions.get(table_type, {}).get(version)

    def get_latest(self, table_type: str) -> Optional[TableDefinition]:
        versions = self.definitions.get(table_type)
        if not versions:
            return None
        latest_ver = max(versions.keys())
        return versions[latest_ver]


def _build_table_definition(table_type: str, ver_entry: Dict[str, Any]) -> TableDefinition:
    ver = int(ver_entry.get("version", 0))
    raw_fields = ver_entry.get("fields", [])
    fields: List[SchemaField] = []
    for f_raw in raw_fields:
        if not isinstance(f_raw, dict):
            continue
        ft_raw = f_raw.get("field_type", "StringU8")
        sub_def: Optional[TableDefinition] = None
        if isinstance(ft_raw, tuple) and len(ft_raw) == 2 and ft_raw[0] in {"SequenceU16", "SequenceU32"}:
            ft_name = str(ft_raw[0])
            if isinstance(ft_raw[1], dict):
                sub_def = _build_table_definition(f"{table_type}__seq", ft_raw[1])
        elif isinstance(ft_raw, dict) and "__type__" in ft_raw:
            ft_name = str(ft_raw["__type__"])
            sub_def = _build_table_definition(f"{table_type}__seq", ft_raw)
        else:
            ft_name = str(ft_raw)

        ref_raw = f_raw.get("is_reference")
        ref_tuple: Optional[Tuple[str, str]] = None
        if isinstance(ref_raw, (tuple, list)) and len(ref_raw) >= 2:
            ref_tuple = (str(ref_raw[0]), str(ref_raw[1]))

        dv_raw = f_raw.get("default_value")
        dv_str = str(dv_raw) if dv_raw is not None else None

        fields.append(
            SchemaField(
                name=str(f_raw.get("name", "")),
                field_type=ft_name,
                is_key=bool(f_raw.get("is_key", False)),
                default_value=dv_str,
                is_reference=ref_tuple,
                ca_order=int(f_raw.get("ca_order", -1)),
                sub_definition=sub_def,
            )
        )
    return TableDefinition(table_type=table_type, version=ver, fields=fields)


# ============================================================================
# 3. Binary DB Table Reader / Column Migrator / Re-Serializer
# ============================================================================


@dataclass
class DecodedDBTable:
    """Decoded in-memory representation of a Total War binary `db/*_tables/*` file."""

    version: int
    guid: str
    mystery_byte: int
    rows: List[Dict[str, Any]]


def decode_binary_db_table(plain_bytes: bytes, definition: TableDefinition) -> DecodedDBTable:
    """Decode an uncompressed Total War DB table using `definition`."""
    total = len(plain_bytes)
    offset = 0
    guid = ""
    version = 0

    for _ in range(2):
        if offset + 4 <= total and plain_bytes[offset : offset + 4] == DB_GUID_MARKER:
            offset += 4
            chars = struct.unpack_from("<H", plain_bytes, offset)[0]
            offset += 2
            guid = plain_bytes[offset : offset + chars * 2].decode("utf-16-le")
            offset += chars * 2
        elif offset + 4 <= total and plain_bytes[offset : offset + 4] == DB_VERSION_MARKER:
            offset += 4
            version = struct.unpack_from("<i", plain_bytes, offset)[0]
            offset += 4

    if offset + 5 > total:
        raise ValueError("Truncated DB table header before entry_count")

    mystery_byte = plain_bytes[offset]
    row_count = struct.unpack_from("<I", plain_bytes, offset + 1)[0]
    offset += 5

    rows: List[Dict[str, Any]] = []
    for row_idx in range(row_count):
        row_dict, offset = _decode_row(plain_bytes, offset, definition.fields, row_idx)
        rows.append(row_dict)

    if offset != total:
        raise ValueError(
            f"Trailing/unparsed DB bytes ({total - offset} bytes left after {row_count} rows); "
            f"schema v{definition.version} mismatch"
        )

    return DecodedDBTable(
        version=version,
        guid=guid,
        mystery_byte=mystery_byte,
        rows=rows,
    )


def _decode_row(
    buf: bytes,
    offset: int,
    fields: List[SchemaField],
    row_idx: int,
) -> Tuple[Dict[str, Any], int]:
    row: Dict[str, Any] = {}
    total = len(buf)
    for f in fields:
        ft = f.field_type
        if ft == "Boolean":
            if offset + 1 > total:
                raise ValueError(f"EOF decoding Boolean {f.name} at row {row_idx}")
            row[f.name] = buf[offset] != 0
            offset += 1
        elif ft == "I16":
            row[f.name] = struct.unpack_from("<h", buf, offset)[0]
            offset += 2
        elif ft == "I32":
            row[f.name] = struct.unpack_from("<i", buf, offset)[0]
            offset += 4
        elif ft == "I64":
            row[f.name] = struct.unpack_from("<q", buf, offset)[0]
            offset += 8
        elif ft == "F32":
            row[f.name] = struct.unpack_from("<f", buf, offset)[0]
            offset += 4
        elif ft == "F64":
            row[f.name] = struct.unpack_from("<d", buf, offset)[0]
            offset += 8
        elif ft == "ColourRGB":
            row[f.name] = struct.unpack_from("<I", buf, offset)[0]
            offset += 4
        elif ft == "StringU8":
            slen = struct.unpack_from("<H", buf, offset)[0]
            offset += 2
            if offset + slen > total:
                raise ValueError(f"EOF decoding StringU8 {f.name} at row {row_idx}")
            row[f.name] = buf[offset : offset + slen].decode("utf-8", errors="surrogateescape")
            offset += slen
        elif ft == "StringU16":
            clen = struct.unpack_from("<H", buf, offset)[0]
            offset += 2
            blen = clen * 2
            if offset + blen > total:
                raise ValueError(f"EOF decoding StringU16 {f.name} at row {row_idx}")
            row[f.name] = buf[offset : offset + blen].decode("utf-16-le", errors="surrogatepatch" if False else "surrogatepass")
            offset += blen
        elif ft in {"OptionalI16", "OptionalI32", "OptionalI64"}:
            present = buf[offset] != 0
            offset += 1
            if not present:
                row[f.name] = None
            elif ft == "OptionalI16":
                row[f.name] = struct.unpack_from("<h", buf, offset)[0]
                offset += 2
            elif ft == "OptionalI32":
                row[f.name] = struct.unpack_from("<i", buf, offset)[0]
                offset += 4
            else:
                row[f.name] = struct.unpack_from("<q", buf, offset)[0]
                offset += 8
        elif ft == "OptionalStringU8":
            present = buf[offset] != 0
            offset += 1
            if not present:
                row[f.name] = None
            else:
                slen = struct.unpack_from("<H", buf, offset)[0]
                offset += 2
                if offset + slen > total:
                    raise ValueError(f"EOF decoding OptionalStringU8 {f.name} at row {row_idx}")
                row[f.name] = buf[offset : offset + slen].decode("utf-8", errors="surrogateescape")
                offset += slen
        elif ft == "OptionalStringU16":
            present = buf[offset] != 0
            offset += 1
            if not present:
                row[f.name] = None
            else:
                clen = struct.unpack_from("<H", buf, offset)[0]
                offset += 2
                blen = clen * 2
                if offset + blen > total:
                    raise ValueError(f"EOF decoding OptionalStringU16 {f.name} at row {row_idx}")
                row[f.name] = buf[offset : offset + blen].decode("utf-16-le", errors="surrogatepass")
                offset += blen
        elif ft in {"SequenceU16", "SequenceU32"}:
            if f.sub_definition is None:
                raise ValueError(f"Sequence field {f.name} missing nested sub_definition")
            if ft == "SequenceU16":
                seq_len = struct.unpack_from("<H", buf, offset)[0]
                offset += 2
            else:
                seq_len = struct.unpack_from("<I", buf, offset)[0]
                offset += 4
            sub_rows: List[Dict[str, Any]] = []
            for sub_i in range(seq_len):
                sr, offset = _decode_row(buf, offset, f.sub_definition.fields, sub_i)
                sub_rows.append(sr)
            row[f.name] = sub_rows
        else:
            raise ValueError(f"Unsupported RPFM FieldType {ft!r} on field {f.name!r}")
    return row, offset


def encode_binary_db_table(
    rows: List[Dict[str, Any]],
    target_def: TableDefinition,
    guid: Optional[str] = None,
    mystery_byte: int = 1,
) -> bytes:
    """Serialize rows into Creative Assembly's binary DB format for `target_def`."""
    chunks: List[bytes] = []
    use_guid = guid if guid else str(uuid.uuid4())
    guid_utf16 = use_guid.encode("utf-16-le")
    chunks.append(DB_GUID_MARKER)
    chunks.append(struct.pack("<H", len(use_guid)))
    chunks.append(guid_utf16)

    if target_def.version > 0:
        chunks.append(DB_VERSION_MARKER)
        chunks.append(struct.pack("<i", target_def.version))

    chunks.append(struct.pack("<BI", mystery_byte & 0xFF, len(rows)))
    for row in rows:
        _encode_row(chunks, row, target_def.fields)

    return b"".join(chunks)


def _encode_row(chunks: List[bytes], row: Dict[str, Any], fields: List[SchemaField]) -> None:
    for f in fields:
        val = row.get(f.name, f.safe_default())
        ft = f.field_type

        if ft == "Boolean":
            chunks.append(b"\x01" if _coerce_bool(val) else b"\x00")
        elif ft == "I16":
            chunks.append(struct.pack("<h", _coerce_int(val, -32768, 32767)))
        elif ft == "I32":
            chunks.append(struct.pack("<i", _coerce_int(val, -2147483648, 2147483647)))
        elif ft == "I64":
            chunks.append(struct.pack("<q", _coerce_int(val, -(1 << 63), (1 << 63) - 1)))
        elif ft == "F32":
            chunks.append(struct.pack("<f", _coerce_float(val)))
        elif ft == "F64":
            chunks.append(struct.pack("<d", _coerce_float(val)))
        elif ft == "ColourRGB":
            chunks.append(struct.pack("<I", _coerce_colour(val)))
        elif ft == "StringU8":
            s = "" if val is None else str(val)
            b = s.encode("utf-8", errors="surrogateescape")
            chunks.append(struct.pack("<H", len(b)))
            chunks.append(b)
        elif ft == "StringU16":
            s = "" if val is None else str(val)
            b = s.encode("utf-16-le", errors="surrogatepass")
            chunks.append(struct.pack("<H", len(b) // 2))
            chunks.append(b)
        elif ft in {"OptionalI16", "OptionalI32", "OptionalI64"}:
            if val is None or val == "":
                chunks.append(b"\x00")
            elif ft == "OptionalI16":
                chunks.append(b"\x01" + struct.pack("<h", _coerce_int(val, -32768, 32767)))
            elif ft == "OptionalI32":
                chunks.append(b"\x01" + struct.pack("<i", _coerce_int(val, -2147483648, 2147483647)))
            else:
                chunks.append(
                    b"\x01" + struct.pack("<q", _coerce_int(val, -(1 << 63), (1 << 63) - 1))
                )
        elif ft == "OptionalStringU8":
            if val is None:
                chunks.append(b"\x00")
            else:
                b = str(val).encode("utf-8", errors="surrogateescape")
                chunks.append(b"\x01" + struct.pack("<H", len(b)) + b)
        elif ft == "OptionalStringU16":
            if val is None:
                chunks.append(b"\x00")
            else:
                b = str(val).encode("utf-16-le", errors="surrogatepass")
                chunks.append(b"\x01" + struct.pack("<H", len(b) // 2) + b)
        elif ft in {"SequenceU16", "SequenceU32"}:
            sub_rows = val if isinstance(val, list) else []
            if ft == "SequenceU16":
                chunks.append(struct.pack("<H", len(sub_rows)))
            else:
                chunks.append(struct.pack("<I", len(sub_rows)))
            if f.sub_definition:
                for sr in sub_rows:
                    _encode_row(chunks, sr, f.sub_definition.fields)
        else:
            raise ValueError(f"Unsupported RPFM FieldType {ft!r} on encode")


def _coerce_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    return str(val).strip().lower() in {"true", "1", "yes"}


def _coerce_int(val: Any, lo: int, hi: int) -> int:
    try:
        num = int(val) if not isinstance(val, str) else int(float(val.strip() or "0"))
    except (ValueError, TypeError):
        num = 0
    return max(lo, min(hi, num))


def _coerce_float(val: Any) -> float:
    try:
        return float(val)
    except (ValueError, TypeError):
        return 0.0


def _coerce_colour(val: Any) -> int:
    if isinstance(val, int):
        return val & 0xFFFFFFFF
    s = str(val).strip().lstrip("#")
    try:
        return int(s, 16) & 0xFFFFFFFF
    except ValueError:
        return 0


def migrate_table_rows(
    rows: List[Dict[str, Any]],
    source_def: TableDefinition,
    target_def: TableDefinition,
) -> Tuple[List[Dict[str, Any]], List[str], List[str], Optional[str]]:
    """
    Transform decoded `rows` from `source_def` columns into `target_def` columns,
    populating any newly added columns with safe schema defaults.

    Returns `(migrated_rows, added_columns, removed_columns, manual_review_warning)`.
    """
    src_names = {f.name for f in source_def.fields}
    dst_names = {f.name for f in target_def.fields}

    added_cols = [f.name for f in target_def.fields if f.name not in src_names]
    removed_cols = [f.name for f in source_def.fields if f.name not in dst_names]

    migrated: List[Dict[str, Any]] = []
    for src_row in rows:
        new_row: Dict[str, Any] = {}
        for dst_field in target_def.fields:
            if dst_field.name in src_row:
                new_row[dst_field.name] = src_row[dst_field.name]
            else:
                new_row[dst_field.name] = dst_field.safe_default()
        migrated.append(new_row)

    # Flag destructive key transitions so modder knows to verify foreign keys / PK uniqueness
    manual_warning: Optional[str] = None
    removed_keys = [f.name for f in source_def.fields if f.is_key and f.name in removed_cols]
    added_keys_without_default = [
        f
        for f in target_def.fields
        if f.is_key and f.name in added_cols and f.default_value is None
    ]
    if removed_keys:
        manual_warning = (
            f"Primary key column(s) removed in v{target_def.version}: {', '.join(removed_keys)}"
        )
    elif added_keys_without_default and len(rows) > 1:
        pk_cols = target_def.key_field_names
        seen_pks = {tuple(r.get(k) for k in pk_cols) for r in migrated} if pk_cols else set()
        has_pk_collisions = bool(pk_cols) and len(seen_pks) < len(migrated)
        has_non_optional_new_pk = any(
            not f.field_type.startswith("Optional") for f in added_keys_without_default
        )
        if has_pk_collisions or has_non_optional_new_pk:
            col_names = ", ".join(f.name for f in added_keys_without_default)
            manual_warning = (
                f"New primary key column(s) added in v{target_def.version} with empty default: "
                f"{col_names}"
            )

    return migrated, added_cols, removed_cols, manual_warning


# ============================================================================
# 4. Tool & Schema Auto-Discovery + RPFM CLI & Native Migration Engine
# ============================================================================


def find_rpfm_cli(configured_path: Optional[Path | str] = None) -> Optional[Path]:
    """Locate `rpfm_cli` / `rpfm_cli.exe` via explicit config, PATH, or common Windows dirs."""
    candidates: List[Path] = []
    if configured_path and str(configured_path).strip():
        candidates.append(Path(configured_path))

    for exe_name in ("rpfm_cli.exe", "rpfm_cli"):
        which_hit = shutil.which(exe_name)
        if which_hit:
            candidates.append(Path(which_hit))

    local_dirs = [
        Path("./tools/rpfm_cli.exe"),
        Path("./rpfm_cli.exe"),
        Path(r"H:\Tools\RPFM\rpfm_cli.exe"),
        Path(r"C:\Program Files\RPFM\rpfm_cli.exe"),
    ]
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        local_dirs.append(Path(localappdata) / "Programs" / "RPFM" / "rpfm_cli.exe")

    candidates.extend(local_dirs)
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def find_schema_wh3_ron(configured_path: Optional[Path | str] = None) -> Optional[Path]:
    """
    Auto-detect a valid `schema_wh3.ron` (> 256 bytes, skipping 2-byte `{}` table_patches stubs).
    """
    candidates: List[Path] = []
    if configured_path and str(configured_path).strip():
        candidates.append(Path(configured_path))

    candidates.append(Path("./schemas/schema_wh3.ron"))

    for env_key in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            bp = Path(base)
            candidates.extend(
                [
                    bp / "FrodoWazEre" / "rpfm" / "schemas" / "schema_wh3.ron",
                    bp / "FrodoWazEre" / "rpfm" / "config" / "schemas" / "schema_wh3.ron",
                    bp / "rpfm" / "schemas" / "schema_wh3.ron",
                ]
            )

    for cand in candidates:
        if cand.is_file() and cand.stat().st_size >= MIN_VALID_SCHEMA_BYTES:
            return cand.resolve()
    return None


def download_latest_wh3_schema(
    dest_path: Path | str = "./schemas/schema_wh3.ron",
    url: str = OFFICIAL_WH3_SCHEMA_URL,
    timeout: int = 30,
) -> Path:
    """
    Download the latest official `schema_wh3.ron` from `Frodo45127/rpfm-schemas` using
    Python's system SSL trust store (compatible with Windows enterprise/AV root CAs).
    """
    target = Path(dest_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "TTW3-Mod-Updater/1.0 (+https://github.com/Frodo45127/rpfm-schemas)"},
    )
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
        data = resp.read()

    if len(data) < MIN_VALID_SCHEMA_BYTES or b"definitions" not in data:
        raise RuntimeError(
            f"Downloaded schema from {url} appears truncated or invalid ({len(data)} bytes)"
        )

    target.write_bytes(data)
    return target


VANILLA_KEY_PREFIXES = ("wh_", "wh2_", "wh3_")


class VanillaGameDBIndex:
    """
    Authoritative ground-truth index read directly from the installed game's `db.pack`
    (`Total War WARHAMMER III/data/db.pack`).

    Why this is essential:
      1. RPFM's `schema_wh3.ron` retains legacy historical table definitions (e.g. Rome II /
         Warhammer I exports like `main_units_tables v36` or `agent_subtypes_tables v19`) whose
         version numbers are numerically HIGHER than active Warhammer III versions (`v7`, `v3`,
         or `v0` where CA reset version numbers). Reading `db.pack` guarantees we ALWAYS migrate
         to the exact binary version expected by the installed game executable.
      2. Lazily caches primary/referenced column sets from `db.pack` to detect mod rows pointing
         at deleted vanilla CA records (`wh_*` / `wh2_*` / `wh3_*` keys removed by game patches).
    """

    def __init__(self, game_data_dir: Optional[Path | str] = None) -> None:
        self.db_pack_path: Optional[Path] = None
        self.table_versions: Dict[str, int] = {}
        self._inspected: Optional[PackInspectionResult] = None
        self._entry_by_path: Dict[str, Any] = {}
        self._tables_by_type: Dict[str, List[Any]] = {}
        self._column_cache: Dict[Tuple[str, str], Optional[set[str]]] = {}
        self._cache_lock = threading.Lock()

        if game_data_dir is not None:
            cand = Path(game_data_dir) / "db.pack"
            if cand.is_file():
                self.db_pack_path = cand
                try:
                    insp = parse_pack_file(cand, inspect_db_headers=True)
                    if insp.category != ModCategory.CATEGORY_C:
                        self._inspected = insp
                        self._entry_by_path = {
                            e.path: e for e in insp.entries if e.is_db_table
                        }
                        for d in insp.db_tables:
                            self.table_versions[d.table_type] = d.version
                            self._tables_by_type.setdefault(d.table_type, []).append(d)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to index vanilla db.pack (%s): %s", cand, exc)

    @classmethod
    def get_cached(cls, game_data_dir: Optional[Path | str] = None) -> "VanillaGameDBIndex":
        """Return a process-cached `VanillaGameDBIndex` keyed by `db.pack` path, size, and mtime."""
        if game_data_dir is None:
            return cls(None)
        cand = Path(game_data_dir) / "db.pack"
        if not cand.is_file():
            return cls(None)
        try:
            st = cand.stat()
            cache_key = (str(cand.resolve()), st.st_size, st.st_mtime_ns)
        except OSError:
            return cls(game_data_dir)

        with _VANILLA_INDEX_CACHE_LOCK:
            existing = _VANILLA_INDEX_CACHE.get(cache_key)
            if existing is not None:
                return existing
        built = cls(game_data_dir)
        with _VANILLA_INDEX_CACHE_LOCK:
            _VANILLA_INDEX_CACHE[cache_key] = built
        return built

    @property
    def is_loaded(self) -> bool:
        return bool(self.table_versions) and self.db_pack_path is not None

    def resolve_target_definition(
        self,
        table_type: str,
        mod_table_version: int,
        schema_db: RonSchemaDatabase,
    ) -> Optional[TableDefinition]:
        """
        Return the exact `TableDefinition` required by the installed game:
          - If `db.pack` is loaded and contains `table_type`: returns `db.pack`'s exact version.
          - If `db.pack` is loaded and `table_type` is an enum/lookup table absent from `db.pack`:
            keeps `mod_table_version` if valid in `schema_db`, else falls back to `get_latest`.
          - If `db.pack` is not present (offline / unit-test mode): uses `schema_db.get_latest`.
        """
        if self.is_loaded:
            if table_type in self.table_versions:
                return schema_db.get_version(table_type, self.table_versions[table_type])
            existing = schema_db.get_version(table_type, mod_table_version)
            if existing is not None:
                return existing
        return schema_db.get_latest(table_type)

    def get_vanilla_column_values(
        self,
        table_type: str,
        column_name: str,
        schema_db: RonSchemaDatabase,
    ) -> Optional[set[str]]:
        """
        Lazily decode and cache all stringified values of `(table_type, column_name)` inside
        vanilla `db.pack`. Returns `None` if `db.pack` is unavailable or `table_type` is absent.
        """
        if not self.is_loaded or self._inspected is None or self.db_pack_path is None:
            return None
        cache_key = (table_type, column_name)
        with self._cache_lock:
            if cache_key in self._column_cache:
                return self._column_cache[cache_key]

        if table_type not in self.table_versions:
            with self._cache_lock:
                self._column_cache[cache_key] = None
            return None

        values: set[str] = set()
        decoded_any = False
        for d in self._tables_by_type.get(table_type, ()):
            tdef = schema_db.get_version(table_type, d.version)
            ent = self._entry_by_path.get(d.internal_path)
            if tdef is None or ent is None:
                continue
            try:
                plain = read_packed_file_bytes(self.db_pack_path, ent, decompress=True)
                dec = decode_binary_db_table(plain, tdef)
                decoded_any = True
                for r in dec.rows:
                    val = r.get(column_name)
                    if val is not None:
                        values.add(str(val))
            except Exception:  # noqa: BLE001
                continue

        result = values if decoded_any else None
        with self._cache_lock:
            self._column_cache[cache_key] = result
        return result

    def find_dead_vanilla_foreign_keys(
        self,
        rows: List[Dict[str, Any]],
        target_def: TableDefinition,
        schema_db: RonSchemaDatabase,
        mod_defined_values: Dict[Tuple[str, str], set[str]],
    ) -> List[Tuple[int, str, str, str]]:
        """
        Inspect `rows` for foreign-key cells (`is_reference`) that reference a vanilla CA key
        (`wh_*`, `wh2_*`, `wh3_*`) which no longer exists in `db.pack` (or in the mod itself).

        Returns a list of `(row_index, field_name, invalid_key, "ref_table.ref_col")`.
        """
        if not self.is_loaded or not rows:
            return []

        dead_refs: List[Tuple[int, str, str, str]] = []
        for f in target_def.fields:
            if not f.is_reference:
                continue
            raw_tbl, ref_col = f.is_reference
            ref_tbl = raw_tbl if raw_tbl.endswith("_tables") else f"{raw_tbl}_tables"
            vanilla_vals = self.get_vanilla_column_values(ref_tbl, ref_col, schema_db)
            if vanilla_vals is None:
                continue
            local_vals = mod_defined_values.get((ref_tbl, ref_col), set())

            for r_idx, row in enumerate(rows):
                cell = row.get(f.name)
                if cell in (None, "", "*"):
                    continue
                s_val = str(cell)
                if not s_val.lower().startswith(VANILLA_KEY_PREFIXES):
                    continue
                if s_val not in vanilla_vals and s_val not in local_vals:
                    dead_refs.append((r_idx, f.name, s_val, f"{ref_tbl}.{ref_col}"))
        return dead_refs


def _try_recover_stealth_trailing_columns(
    plain_bytes: bytes,
    target_def: TableDefinition,
    max_trim: int = 3,
) -> Optional[Tuple[DecodedDBTable, TableDefinition, List[str]]]:
    """
    Recover from Creative Assembly "stealth column additions" (when CA appends 1..3 trailing
    Optional/defaulted columns to a table in a patch without bumping its version number).

    Only succeeds if:
      - Every omitted trailing column is safe to default (`Optional*` or explicit `default_value`,
        and never a non-Optional `is_key` column without a default).
      - `decode_binary_db_table` consumes 100% of `plain_bytes` (`offset == total`) on the prefix.
    """
    total_cols = len(target_def.fields)
    for trim_n in range(1, min(max_trim, total_cols) + 1):
        prefix_count = total_cols - trim_n
        if prefix_count <= 0:
            break
        omitted = target_def.fields[prefix_count:]
        if not all(
            (f.field_type.startswith("Optional") or f.default_value is not None)
            and not (f.is_key and not f.field_type.startswith("Optional") and f.default_value is None)
            for f in omitted
        ):
            continue

        prefix_def = TableDefinition(
            table_type=target_def.table_type,
            version=target_def.version,
            fields=target_def.fields[:prefix_count],
        )
        try:
            decoded_prefix = decode_binary_db_table(plain_bytes, prefix_def)
            return decoded_prefix, prefix_def, [f.name for f in omitted]
        except Exception:  # noqa: BLE001
            continue
    return None


def _prune_rows_with_dead_fks(
    rows: List[Dict[str, Any]],
    dead_fks: List[Tuple[int, str, str, str]],
    sample_limit: int = 3,
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Drop every row flagged by `find_dead_vanilla_foreign_keys` (automatic correction) and return
    `(kept_rows, short_description_of_removed_keys)` for the audit note.
    """
    bad_indices = {r_idx for (r_idx, _col, _val, _tgt) in dead_fks}
    kept = [r for i, r in enumerate(rows) if i not in bad_indices]
    sample = sorted({val for (_i, _col, val, _tgt) in dead_fks})
    desc = ", ".join(sample[:sample_limit]) + (
        f" (+{len(sample) - sample_limit} more)" if len(sample) > sample_limit else ""
    )
    return kept, desc


@dataclass
class PackMigrationOutcome:
    """Result returned by `SchemaMigrator.migrate_pack` for a single vault `.pack` file."""

    status: MigrationStatus
    engine_used: str
    old_timestamp: int
    new_timestamp: int
    pack_type_name: str
    db_tables_migrated: int = 0
    db_tables_unchanged: int = 0
    db_tables_manual_review: int = 0
    message: str = ""
    table_notes: List[TableMigrationNote] = field(default_factory=list)


class SchemaMigrator:
    """
    Coordinates `rpfm_cli.exe` and Native PFH5+RON schema migration + header normalization
    for Category A and Category B `.pack` archives inside `mod_git_vault`.
    """

    def __init__(
        self,
        schema_path: Optional[Path | str] = None,
        rpfm_cli_path: Optional[Path | str] = None,
        auto_fetch_schema: bool = False,
        game_data_dir: Optional[Path | str] = None,
    ) -> None:
        self.rpfm_cli_path = find_rpfm_cli(rpfm_cli_path)
        resolved_schema = find_schema_wh3_ron(schema_path)
        if resolved_schema is None and auto_fetch_schema:
            try:
                resolved_schema = download_latest_wh3_schema()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not auto-download schema_wh3.ron: %s", exc)

        self.schema_path = resolved_schema
        self.schema_db: Optional[RonSchemaDatabase] = None
        if self.schema_path is not None:
            self.schema_db = RonSchemaDatabase.from_ron_file(self.schema_path, use_cache=True)
        self.vanilla_index = VanillaGameDBIndex.get_cached(game_data_dir)

    def get_target_definition(
        self, table_type: str, mod_table_version: int = 0
    ) -> Optional[TableDefinition]:
        if self.schema_db is None:
            return None
        return self.vanilla_index.resolve_target_definition(
            table_type, mod_table_version, self.schema_db
        )

    def reload_schema(self, schema_path: Path | str) -> None:
        p = Path(schema_path).resolve()
        self.schema_db = RonSchemaDatabase.from_ron_file(p, use_cache=True)
        self.schema_path = p

    def needs_db_migration(self, pack_path: Path | str) -> Tuple[bool, str]:
        """
        Read-only pre-check to determine whether a `.pack` file requires DB migration,
        manual review, or pack-type normalization (never modifies the file).

        Returns `(needs_work, reason)`.
        """
        p = Path(pack_path)
        inspected = parse_pack_file(p, inspect_db_headers=False)
        if inspected.category == ModCategory.CATEGORY_C or inspected.header is None:
            return True, inspected.error_message or "Category C / invalid PFH5"

        # Category A (pure assets / Lua / movies): only needs work if pack type must be normalized
        if inspected.category == ModCategory.CATEGORY_A:
            cur_type = inspected.header.pack_type_id
            if cur_type not in (int(PackType.MOD), int(PackType.MOVIE)):
                return True, f"Pack type {PackType.label(cur_type)} needs normalization to Mod"
            return False, "No DB tables (header type already valid)"

        # Category B: inspect DB headers and check versions / dead vanilla FKs
        if self.schema_db is None:
            return True, "schema_wh3.ron not loaded (requires review)"

        inspected = parse_pack_file(p, inspect_db_headers=True)
        db_entry_by_path = {e.path: e for e in inspected.entries if e.is_db_table}

        # Check pack type first
        if inspected.header.pack_type_id not in (int(PackType.MOD), int(PackType.MOVIE)):
            return True, "Pack type needs normalization to Mod"

        # Pre-collect mod-defined keys for self-reference FK checks
        mod_defined_keys: Dict[Tuple[str, str], set[str]] = {}
        if self.vanilla_index.is_loaded:
            for d_pre in inspected.db_tables:
                ent_pre = db_entry_by_path.get(d_pre.internal_path)
                def_pre = self.schema_db.get_version(d_pre.table_type, d_pre.version)
                if ent_pre is None or def_pre is None or not d_pre.valid_binary_db:
                    continue
                try:
                    dec_pre = decode_binary_db_table(
                        read_packed_file_bytes(p, ent_pre, decompress=True), def_pre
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
                    return True, f"Pre-decode failed for {d_pre.table_type}"

        for db_info in inspected.db_tables:
            if not db_info.valid_binary_db:
                return True, f"Malformed binary DB header: {db_info.internal_path}"
            target_def = self.get_target_definition(db_info.table_type, db_info.version)
            if target_def is None:
                return True, f"Unknown table `{db_info.table_type}`"
            if db_info.version != target_def.version:
                return True, f"{db_info.table_type} v{db_info.version} -> v{target_def.version}"

            # Same version: verify binary decode + check for dead vanilla CA keys
            entry = db_entry_by_path.get(db_info.internal_path)
            if entry is None:
                continue
            try:
                plain = read_packed_file_bytes(p, entry, decompress=True)
                decoded = decode_binary_db_table(plain, target_def)
            except Exception as exc:  # noqa: BLE001
                return True, f"Decode check failed for {db_info.table_type}: {exc}"

            if self.vanilla_index.is_loaded:
                dead_fks = self.vanilla_index.find_dead_vanilla_foreign_keys(
                    decoded.rows, target_def, self.schema_db, mod_defined_keys
                )
                if dead_fks:
                    return True, f"{len(dead_fks)} dead vanilla FK(s) in {db_info.table_type}"

        return False, f"All {len(inspected.db_tables)} DB table(s) already at target version with valid FKs"

    def update_schemas_via_rpfm_cli(self) -> bool:
        """Attempt `rpfm_cli --game warhammer_3 schemas update` when `rpfm_cli.exe` is present."""
        if self.rpfm_cli_path is None:
            return False
        for args in (
            [str(self.rpfm_cli_path), "--game", "warhammer_3", "schemas", "--update"],
            [str(self.rpfm_cli_path), "-g", "warhammer_3", "schema", "-u"],
        ):
            res = subprocess.run(
                args,
                capture_output=True,
                text=True,
                creationflags=_win_no_window_flag(),
            )
            if res.returncode == 0:
                refreshed = find_schema_wh3_ron(self.schema_path)
                if refreshed:
                    self.reload_schema(refreshed)
                return True
        return False

    def migrate_pack(
        self,
        vault_pack_path: Path | str,
        target_timestamp: Optional[int] = None,
    ) -> PackMigrationOutcome:
        """
        Migrate a single `.pack` file located inside `./mod_git_vault/<WORKSHOP_MOD_ID>/`:
          - Category C -> returns `Error` safely without modifying the file.
          - Category A (Pure Assets / Lua / Movie) -> normalizes PFH5 header timestamp and
            pack type (`Mod` unless `Movie`) in-place; returns `No DB Changes` (or `Updated` if
            pack type changed from Boot/Release/Patch to Mod).
          - Category B (`db/` tables) -> validates/migrates every `db/*_tables/*` table against
            `schema_wh3.ron` (invoking `rpfm_cli` TSV round-trip if configured and supported,
            plus deterministic native RON binary table migration), rebuilds PFH5 pack with
            fresh timestamp and normalized pack type!
        """
        pack_path = Path(vault_pack_path)
        inspected = parse_pack_file(pack_path, inspect_db_headers=True)

        if inspected.category == ModCategory.CATEGORY_C or inspected.header is None:
            return PackMigrationOutcome(
                status=MigrationStatus.ERROR,
                engine_used="pfh5-validator",
                old_timestamp=0,
                new_timestamp=0,
                pack_type_name="Invalid",
                message=inspected.error_message or "Corrupted or non-PFH5 packfile",
            )

        old_ts = inspected.header.timestamp
        old_type = inspected.header.pack_type_id
        new_ts = int(time.time()) if target_timestamp is None else int(target_timestamp)

        # --- CATEGORY A: PURE ASSETS / LUA SCRIPTS / MOVIES ---
        if inspected.category == ModCategory.CATEGORY_A:
            new_type_id, written_ts = normalize_pfh5_header_in_place(
                pack_path, timestamp=new_ts, preserve_movie_type=True
            )
            type_label = PackType.label(new_type_id)
            type_was_fixed = old_type != new_type_id
            msg = (
                f"Header timestamp refreshed ({written_ts})"
                + (f"; normalized pack type -> {type_label}" if type_was_fixed else " (no DB tables)")
            )
            return PackMigrationOutcome(
                status=MigrationStatus.UPDATED if type_was_fixed else MigrationStatus.NO_DB_CHANGES,
                engine_used="pfh5-header-normalizer",
                old_timestamp=old_ts,
                new_timestamp=written_ts,
                pack_type_name=type_label,
                message=msg,
            )

        # --- CATEGORY B: DATABASE MODS (`db/*_tables/*`) ---
        if self.schema_db is None:
            # Even without schema_wh3.ron, normalize header safely and flag Manual Review
            new_type_id, written_ts = normalize_pfh5_header_in_place(
                pack_path, timestamp=new_ts, preserve_movie_type=True
            )
            notes = [
                TableMigrationNote(
                    internal_path=db.internal_path,
                    table_type=db.table_type,
                    old_version=db.version,
                    target_version=db.version,
                    row_count=db.row_count,
                    action="manual_review",
                    note="schema_wh3.ron not loaded; header normalized, DB schema not migrated",
                )
                for db in inspected.db_tables
            ]
            return PackMigrationOutcome(
                status=MigrationStatus.MANUAL_REVIEW,
                engine_used="pfh5-header-only (missing schema_wh3.ron)",
                old_timestamp=old_ts,
                new_timestamp=written_ts,
                pack_type_name=PackType.label(new_type_id),
                db_tables_manual_review=len(notes),
                message="schema_wh3.ron not found; normalized PFH5 header and flagged DB tables for review",
                table_notes=notes,
            )

        # Try rpfm_cli TSV migration first if rpfm_cli.exe is configured and supports TSV round-trip
        cli_used = False
        if self.rpfm_cli_path is not None:
            cli_used = self._try_rpfm_cli_tsv_migration(pack_path, inspected)
            if cli_used:
                inspected = parse_pack_file(pack_path, inspect_db_headers=True)

        replaced_payloads: Dict[str, bytes] = {}
        table_notes: List[TableMigrationNote] = []
        migrated_count = 0
        unchanged_count = 0
        review_count = 0

        db_entry_by_path = {e.path: e for e in inspected.entries if e.is_db_table}

        # Pre-collect primary-key values defined inside this mod so self-references pass FK checks
        mod_defined_keys: Dict[Tuple[str, str], set[str]] = {}
        if self.vanilla_index.is_loaded:
            for d_pre in inspected.db_tables:
                ent_pre = db_entry_by_path.get(d_pre.internal_path)
                def_pre = self.schema_db.get_version(d_pre.table_type, d_pre.version)
                if ent_pre is None or def_pre is None or not d_pre.valid_binary_db:
                    continue
                try:
                    dec_pre = decode_binary_db_table(
                        read_packed_file_bytes(pack_path, ent_pre, decompress=True), def_pre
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

        for db_info in inspected.db_tables:
            entry = db_entry_by_path.get(db_info.internal_path)
            if entry is None:
                continue

            if not db_info.valid_binary_db:
                review_count += 1
                table_notes.append(
                    TableMigrationNote(
                        internal_path=db_info.internal_path,
                        table_type=db_info.table_type,
                        old_version=db_info.version,
                        target_version=db_info.version,
                        row_count=db_info.row_count,
                        action="manual_review",
                        note=db_info.parse_note or "Malformed binary DB header",
                    )
                )
                continue

            target_def = self.get_target_definition(db_info.table_type, db_info.version)
            if target_def is None:
                review_count += 1
                table_notes.append(
                    TableMigrationNote(
                        internal_path=db_info.internal_path,
                        table_type=db_info.table_type,
                        old_version=db_info.version,
                        target_version=db_info.version,
                        row_count=db_info.row_count,
                        action="manual_review",
                        note=f"Table `{db_info.table_type}` not found in schema_wh3.ron (custom or deprecated table)",
                    )
                )
                continue

            if db_info.version == target_def.version:
                # Verify binary rows decode cleanly against target_def AND check for dead vanilla FKs
                plain_bytes = read_packed_file_bytes(pack_path, entry, decompress=True)
                try:
                    decoded_cur = decode_binary_db_table(plain_bytes, target_def)
                    dead_fks = self.vanilla_index.find_dead_vanilla_foreign_keys(
                        decoded_cur.rows, target_def, self.schema_db, mod_defined_keys
                    )
                    if dead_fks:
                        # AUTOMATIC CORRECTION: drop rows pointing at deleted vanilla CA keys
                        kept_rows, pruned_desc = _prune_rows_with_dead_fks(
                            decoded_cur.rows, dead_fks
                        )
                        replaced_payloads[db_info.internal_path] = encode_binary_db_table(
                            kept_rows,
                            target_def=target_def,
                            guid=decoded_cur.guid or None,
                            mystery_byte=decoded_cur.mystery_byte,
                        )
                        migrated_count += 1
                        table_notes.append(
                            TableMigrationNote(
                                internal_path=db_info.internal_path,
                                table_type=db_info.table_type,
                                old_version=db_info.version,
                                target_version=target_def.version,
                                row_count=len(kept_rows),
                                action="migrated",
                                note=(
                                    f"Auto-pruned {len(decoded_cur.rows) - len(kept_rows)} row(s) "
                                    f"referencing deleted vanilla CA keys: {pruned_desc}"
                                ),
                            )
                        )
                    else:
                        unchanged_count += 1
                        table_notes.append(
                            TableMigrationNote(
                                internal_path=db_info.internal_path,
                                table_type=db_info.table_type,
                                old_version=db_info.version,
                                target_version=target_def.version,
                                row_count=db_info.row_count,
                                action="up_to_date",
                                note=f"Already at installed game schema v{target_def.version}",
                            )
                        )
                except Exception as exc:  # noqa: BLE001
                    recovered = _try_recover_stealth_trailing_columns(plain_bytes, target_def)
                    if recovered is not None:
                        decoded_prefix, prefix_def, padded_cols = recovered
                        migrated_rows, added_cols, removed_cols, review_warn = migrate_table_rows(
                            decoded_prefix.rows, prefix_def, target_def
                        )
                        dead_fks = self.vanilla_index.find_dead_vanilla_foreign_keys(
                            migrated_rows, target_def, self.schema_db, mod_defined_keys
                        )
                        pruned_note = ""
                        if dead_fks:
                            total_before = len(migrated_rows)
                            migrated_rows, pruned_desc = _prune_rows_with_dead_fks(
                                migrated_rows, dead_fks
                            )
                            pruned_note = (
                                f"; auto-pruned {total_before - len(migrated_rows)} row(s) "
                                f"referencing deleted vanilla CA keys: {pruned_desc}"
                            )
                        replaced_payloads[db_info.internal_path] = encode_binary_db_table(
                            migrated_rows,
                            target_def=target_def,
                            guid=decoded_prefix.guid or None,
                            mystery_byte=decoded_prefix.mystery_byte,
                        )
                        migrated_count += 1
                        if review_warn:
                            review_count += 1
                            action = "manual_review"
                            note_msg = f"Stealth-padded v{target_def.version} ({review_warn}){pruned_note}"
                        else:
                            action = "migrated"
                            note_msg = (
                                f"Recovered stealth trailing column(s) at v{target_def.version} "
                                f"(+{len(padded_cols)}/-0 cols: {', '.join(padded_cols)}){pruned_note}"
                            )
                        table_notes.append(
                            TableMigrationNote(
                                internal_path=db_info.internal_path,
                                table_type=db_info.table_type,
                                old_version=db_info.version,
                                target_version=target_def.version,
                                row_count=len(migrated_rows),
                                action=action,
                                added_columns=added_cols,
                                removed_columns=removed_cols,
                                note=note_msg,
                            )
                        )
                    else:
                        review_count += 1
                        table_notes.append(
                            TableMigrationNote(
                                internal_path=db_info.internal_path,
                                table_type=db_info.table_type,
                                old_version=db_info.version,
                                target_version=target_def.version,
                                row_count=db_info.row_count,
                                action="manual_review",
                                note=f"Decode check failed at v{db_info.version}: {exc}",
                            )
                        )
                continue

            # Notice: with `db.pack` ground truth, a mod ported from an older Total War game or
            # corrupted tool might even have `db_info.version > target_def.version` (e.g. v19 vs v3).
            # If `source_def` exists in `schema_wh3.ron` AND `db.pack` is loaded, migrate it cleanly
            # to `target_def.version`; only block if `db.pack` is NOT loaded and version exceeds schema!
            if db_info.version > target_def.version and not self.vanilla_index.is_loaded:
                review_count += 1
                table_notes.append(
                    TableMigrationNote(
                        internal_path=db_info.internal_path,
                        table_type=db_info.table_type,
                        old_version=db_info.version,
                        target_version=target_def.version,
                        row_count=db_info.row_count,
                        action="manual_review",
                        note=(
                            f"Table version v{db_info.version} is newer than local schema_wh3.ron "
                            f"(max v{target_def.version}); update schema_wh3.ron"
                        ),
                    )
                )
                continue

            source_def = self.schema_db.get_version(db_info.table_type, db_info.version)
            if source_def is None:
                review_count += 1
                table_notes.append(
                    TableMigrationNote(
                        internal_path=db_info.internal_path,
                        table_type=db_info.table_type,
                        old_version=db_info.version,
                        target_version=target_def.version,
                        row_count=db_info.row_count,
                        action="manual_review",
                        note=(
                            f"Legacy schema definition v{db_info.version} for `{db_info.table_type}` "
                            f"missing in schema_wh3.ron"
                        ),
                    )
                )
                continue

            plain_bytes = read_packed_file_bytes(pack_path, entry, decompress=True)
            try:
                decoded = decode_binary_db_table(plain_bytes, source_def)
                migrated_rows, added_cols, removed_cols, review_warn = migrate_table_rows(
                    decoded.rows, source_def, target_def
                )
                dead_fks = self.vanilla_index.find_dead_vanilla_foreign_keys(
                    migrated_rows, target_def, self.schema_db, mod_defined_keys
                )
                pruned_note = ""
                if dead_fks:
                    # AUTOMATIC CORRECTION: drop rows pointing at deleted vanilla CA keys
                    total_before = len(migrated_rows)
                    migrated_rows, pruned_desc = _prune_rows_with_dead_fks(migrated_rows, dead_fks)
                    pruned_note = (
                        f"; auto-pruned {total_before - len(migrated_rows)} row(s) referencing "
                        f"deleted vanilla CA keys: {pruned_desc}"
                    )
                reencoded = encode_binary_db_table(
                    migrated_rows,
                    target_def=target_def,
                    guid=decoded.guid or None,
                    mystery_byte=decoded.mystery_byte,
                )
            except Exception as exc:  # noqa: BLE001
                review_count += 1
                table_notes.append(
                    TableMigrationNote(
                        internal_path=db_info.internal_path,
                        table_type=db_info.table_type,
                        old_version=db_info.version,
                        target_version=target_def.version,
                        row_count=db_info.row_count,
                        action="manual_review",
                        note=f"Binary decode/encode error (v{db_info.version} -> v{target_def.version}): {exc}",
                    )
                )
                continue

            replaced_payloads[db_info.internal_path] = reencoded
            migrated_count += 1
            if review_warn:
                review_count += 1
                action = "manual_review"
                note_msg = f"Migrated v{db_info.version} -> v{target_def.version} ({review_warn})"
            else:
                action = "migrated"
                col_summary = (
                    f"+{len(added_cols)}/-{len(removed_cols)} cols"
                    if (added_cols or removed_cols)
                    else "version bump"
                )
                note_msg = f"Migrated v{db_info.version} -> v{target_def.version} ({col_summary}){pruned_note}"

            table_notes.append(
                TableMigrationNote(
                    internal_path=db_info.internal_path,
                    table_type=db_info.table_type,
                    old_version=db_info.version,
                    target_version=target_def.version,
                    row_count=len(migrated_rows),
                    action=action,
                    added_columns=added_cols,
                    removed_columns=removed_cols,
                    note=note_msg,
                )
            )

        engine_label = (
            "rpfm_cli + pfh5-ron-migrator" if cli_used else "pfh5-ron-migrator"
        )

        if replaced_payloads:
            new_type_id, written_ts = rebuild_pfh5_pack(
                source_pack_path=pack_path,
                dest_pack_path=pack_path,
                replaced_payloads=replaced_payloads,
                timestamp=new_ts,
                preserve_movie_type=True,
            )
        else:
            new_type_id, written_ts = normalize_pfh5_header_in_place(
                pack_path, timestamp=new_ts, preserve_movie_type=True
            )

        if review_count > 0:
            final_status = MigrationStatus.MANUAL_REVIEW
        elif migrated_count > 0 or cli_used:
            final_status = MigrationStatus.UPDATED
        else:
            final_status = MigrationStatus.NO_DB_CHANGES

        summary_msg = (
            f"DB tables: {migrated_count} migrated, {unchanged_count} up-to-date"
            + (f", {review_count} need manual review" if review_count else "")
        )
        return PackMigrationOutcome(
            status=final_status,
            engine_used=engine_label,
            old_timestamp=old_ts,
            new_timestamp=written_ts,
            pack_type_name=PackType.label(new_type_id),
            db_tables_migrated=migrated_count,
            db_tables_unchanged=unchanged_count,
            db_tables_manual_review=review_count,
            message=summary_msg,
            table_notes=table_notes,
        )

    def _try_rpfm_cli_tsv_migration(
        self,
        pack_path: Path,
        inspected: PackInspectionResult,
    ) -> bool:
        """
        Invoke `rpfm_cli.exe` (`-g warhammer_3 -p <pack>`) to extract outdated DB tables as TSV,
        upgrade column headers & defaults to `target_def`, and re-pack via `rpfm_cli`.
        Returns True if `rpfm_cli` migrated at least one table, False if unsupported/skipped.
        """
        if self.rpfm_cli_path is None or self.schema_db is None:
            return False

        outdated = []
        for db in inspected.db_tables:
            latest = self.schema_db.get_latest(db.table_type)
            if latest and db.version < latest.version:
                outdated.append((db, latest))
        if not outdated:
            return False

        with tempfile.TemporaryDirectory(prefix="rpfm_cli_work_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            # RPFM v4 CLI syntax: rpfm_cli -g warhammer_3 -p <pack> packfile -E <internal_path> <dest_dir>
            extracted_any = False
            for db_info, target_def in outdated:
                ext_cmd = [
                    str(self.rpfm_cli_path),
                    "-g",
                    "warhammer_3",
                    "-p",
                    str(pack_path),
                    "packfile",
                    "-t",  # extract/import as TSV when supported by rpfm_cli v4
                    "-E",
                    db_info.internal_path,
                    str(tmp_root),
                ]
                res = subprocess.run(
                    ext_cmd,
                    capture_output=True,
                    text=True,
                    creationflags=_win_no_window_flag(),
                )
                if res.returncode != 0:
                    return False

                tsv_candidates = list(tmp_root.rglob(f"{Path(db_info.subtable_name).name}*.tsv"))
                if not tsv_candidates:
                    return False

                for tsv_file in tsv_candidates:
                    _upgrade_rpfm_tsv_file(tsv_file, db_info.table_type, target_def)
                    extracted_any = True

            if not extracted_any:
                return False

            add_cmd = [
                str(self.rpfm_cli_path),
                "-g",
                "warhammer_3",
                "-p",
                str(pack_path),
                "packfile",
                "-t",
                "-A",
                str(tmp_root),
            ]
            add_res = subprocess.run(
                add_cmd,
                capture_output=True,
                text=True,
                creationflags=_win_no_window_flag(),
            )
            return add_res.returncode == 0


def _upgrade_rpfm_tsv_file(
    tsv_path: Path, table_type: str, target_def: TableDefinition
) -> None:
    """
    Upgrade an RPFM-exported TSV file in place to `target_def`:
      RPFM TSV layout:
        Line 1: `#<table_type>;<version>;<internal_path>` (or metadata comment)
        Line 2: `<col_1>\t<col_2>\t...` (or Line 1 = col names, Line 2 = `#...` in older RPFM)
        Line 3+: tab-separated row values.
    """
    raw_lines = tsv_path.read_text(encoding="utf-8").splitlines()
    if len(raw_lines) < 2:
        return

    reader = list(csv.reader(raw_lines, delimiter="\t"))
    if reader[0] and reader[0][0].startswith("#"):
        meta_idx, header_idx = 0, 1
    elif len(reader) > 1 and reader[1] and reader[1][0].startswith("#"):
        header_idx, meta_idx = 0, 1
    else:
        return

    old_cols = reader[header_idx]
    col_pos = {name: idx for idx, name in enumerate(old_cols)}
    new_cols = [f.name for f in target_def.fields]

    # Update version inside metadata `#table_type;version;path`
    meta_parts = reader[meta_idx][0].split(";")
    if len(meta_parts) >= 2:
        meta_parts[0] = f"#{table_type}"
        meta_parts[1] = str(target_def.version)
        new_meta_row = [";".join(meta_parts)]
    else:
        new_meta_row = [f"#{table_type};{target_def.version}"]

    data_rows = reader[2:]
    upgraded_rows: List[List[str]] = []
    for row in data_rows:
        if not row:
            continue
        out_row: List[str] = []
        for f in target_def.fields:
            if f.name in col_pos and col_pos[f.name] < len(row):
                out_row.append(row[col_pos[f.name]])
            else:
                dv = f.safe_default()
                if isinstance(dv, bool):
                    out_row.append("true" if dv else "false")
                elif dv is None:
                    out_row.append("")
                else:
                    out_row.append(str(dv))
        upgraded_rows.append(out_row)

    with open(tsv_path, "w", encoding="utf-8", newline="\n") as fh:
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        if meta_idx == 0:
            writer.writerow(new_meta_row)
            writer.writerow(new_cols)
        else:
            writer.writerow(new_cols)
            writer.writerow(new_meta_row)
        writer.writerows(upgraded_rows)


def _win_no_window_flag() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
