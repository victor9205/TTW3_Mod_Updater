"""
Updated Mod Identification Engine (`core/mod_identity.py`).

Handles:
  1. Idempotent `_UPDATED` mod naming (`BetterCombat` -> `BetterCombat_UPDATED`, never duplicating).
  2. Dynamic target Total War: WARHAMMER III game version detection directly from the installed
     `Warhammer3.exe` PE version resource (Windows `version.dll`), falling back to Steam's
     `appmanifest_1142710.acf` build ID or schema version when offline.
  3. Non-destructive thumbnail generation: reuses the original Workshop thumbnail preserving its
     exact dimensions, aspect ratio, and quality, overlays a high-contrast bottom yellow banner
     with bold centered black `UPDATED_<GAME_VERSION>` text, embeds PNG metadata to prevent
     duplicate banners, and writes atomically beside `<original_stem>_UPDATED.pack`.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import tempfile
from ctypes import wintypes
from pathlib import Path
from typing import Dict, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont, PngImagePlugin

logger = logging.getLogger(__name__)

UPDATED_SUFFIX = "_UPDATED"
BANNER_META_KEY = "TTW3_MOD_UPDATER_BANNER"
BANNER_YELLOW_RGB = (255, 212, 0)
BANNER_BORDER_RGB = (20, 20, 20)
BANNER_TEXT_RGB = (0, 0, 0)
THUMBNAIL_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


# ============================================================================
# 1. Idempotent Mod Naming
# ============================================================================


def format_updated_mod_name(original_name: str) -> str:
    """
    Append `_UPDATED` to a mod display name or pack stem while preventing duplicate
    `_UPDATED` suffixes (and stripping legacy `@updated_` prefixes if present).

    Examples:
      - `BetterCombat` -> `BetterCombat_UPDATED`
      - `BetterCombat_UPDATED` -> `BetterCombat_UPDATED`
      - `@updated_BetterCombat` -> `BetterCombat_UPDATED`
    """
    name = str(original_name).strip()
    if name.lower().startswith("@updated_"):
        name = name[len("@updated_") :]
    while name.lower().endswith(UPDATED_SUFFIX.lower()):
        name = name[: -len(UPDATED_SUFFIX)]
    return f"{name}{UPDATED_SUFFIX}"


def format_updated_pack_filename(original_pack_filename: str) -> str:
    """
    Return `<original_stem>_UPDATED.pack`, preserving the original mod name and
    preventing duplicate `_UPDATED` suffixes on repeated updates.
    """
    p = Path(original_pack_filename)
    ext = p.suffix or ".pack"
    return f"{format_updated_mod_name(p.stem)}{ext}"


# ============================================================================
# 2. Dynamic Target Game Version Resolution
# ============================================================================


def read_pe_file_version(exe_path: Path | str) -> Optional[str]:
    """
    Read the Windows PE `VS_FIXEDFILEINFO` version string from `Warhammer3.exe`
    using native `version.dll` (zero subprocess overhead).

    Formats `9.0.6.0` -> `"9.0.6"` (dropping trailing `.0` revision if zero).
    """
    path = Path(exe_path)
    if os.name != "nt" or not path.is_file():
        return None

    try:
        version_dll = ctypes.WinDLL("version.dll")
        get_size = version_dll.GetFileVersionInfoSizeW
        get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        get_size.restype = wintypes.DWORD

        get_info = version_dll.GetFileVersionInfoW
        get_info.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
        get_info.restype = wintypes.BOOL

        ver_query = version_dll.VerQueryValueW
        ver_query.argtypes = [
            wintypes.LPCVOID,
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.UINT),
        ]
        ver_query.restype = wintypes.BOOL

        dummy = wintypes.DWORD(0)
        size = get_size(str(path), ctypes.byref(dummy))
        if not size:
            return None

        buf = ctypes.create_string_buffer(size)
        if not get_info(str(path), 0, size, buf):
            return None

        class _VSFixedFileInfo(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
            ]

        ptr = ctypes.c_void_p()
        length = wintypes.UINT(0)
        if not ver_query(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)) or not ptr.value:
            return None

        ffi = ctypes.cast(ptr, ctypes.POINTER(_VSFixedFileInfo)).contents
        ms = ffi.dwProductVersionMS or ffi.dwFileVersionMS
        ls = ffi.dwProductVersionLS or ffi.dwFileVersionLS
        major = (ms >> 16) & 0xFFFF
        minor = ms & 0xFFFF
        build = (ls >> 16) & 0xFFFF
        revision = ls & 0xFFFF
        if major == 0 and minor == 0 and build == 0:
            return None
        if revision == 0:
            return f"{major}.{minor}.{build}"
        return f"{major}.{minor}.{build}.{revision}"
    except Exception as exc:  # noqa: BLE001
        logger.debug("PE version lookup failed for %s: %s", path, exc)
        return None


def resolve_target_game_version(
    game_data_dir: Optional[Path | str] = None,
    explicit_version: Optional[str] = None,
    schema_version: Optional[int] = None,
) -> str:
    """
    Dynamically determine the target Total War: WARHAMMER III game version:
      1. Explicit caller override (if provided).
      2. `Warhammer3.exe` PE ProductVersion in the parent of `game_data_dir`.
      3. Steam `appmanifest_1142710.acf` `buildid` in `.../steamapps/`.
      4. Loaded `schema_wh3.ron` version (e.g. `schema_v5`) or `"latest"`.
    """
    if explicit_version and str(explicit_version).strip():
        return str(explicit_version).strip()

    if game_data_dir is not None:
        data_p = Path(game_data_dir).resolve()
        game_root = data_p.parent if data_p.name.lower() == "data" else data_p

        # 1. Installed Warhammer3.exe version resource
        exe_ver = read_pe_file_version(game_root / "Warhammer3.exe")
        if exe_ver:
            return exe_ver

        # 2. Steam appmanifest_1142710.acf buildid fallback
        for ancestor in game_root.parents:
            if ancestor.name.lower() == "steamapps":
                acf = ancestor / "appmanifest_1142710.acf"
                if acf.is_file():
                    try:
                        txt = acf.read_text(encoding="utf-8", errors="replace")
                        m = re.search(r'"buildid"\s+"([^"]+)"', txt)
                        if m:
                            return m.group(1).strip()
                    except OSError:
                        pass
                break

    if schema_version:
        return f"v{schema_version}"
    return "latest"


# ============================================================================
# 3. Original Thumbnail Discovery & Yellow Banner Overlay
# ============================================================================


def find_original_thumbnail(workshop_pack_path: Path | str) -> Optional[Path]:
    """
    Locate the original mod thumbnail inside the Steam Workshop mod folder next to
    `workshop_pack_path` (matching `<pack_stem>.png` first, then any image in that folder).
    """
    pack_p = Path(workshop_pack_path)
    folder = pack_p.parent
    if not folder.is_dir():
        return None

    stem = pack_p.stem
    # 1. Exact stem match (Creative Assembly / Steam Workshop standard: `<pack_stem>.png`)
    for ext in THUMBNAIL_EXTENSIONS:
        cand = folder / f"{stem}{ext}"
        if cand.is_file():
            return cand

    # 2. Common fallback filenames (`thumbnail.png`, `preview.png`, or first image in folder)
    for fallback_name in ("thumbnail.png", "preview.png", "thumbnail.jpg", "preview.jpg"):
        cand = folder / fallback_name
        if cand.is_file():
            return cand

    for child in sorted(folder.iterdir()):
        if child.is_file() and child.suffix.lower() in THUMBNAIL_EXTENSIONS:
            return child

    return None


def _load_bold_font(pixel_size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a bold TrueType font available on Windows/Linux, falling back to Pillow default."""
    size = max(8, int(pixel_size))
    candidates = [
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\calibrib.ttf",
        r"C:\Windows\Fonts\tahomabd.ttf",
        "arialbd.ttf",
        "DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for font_path in candidates:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _fit_font_to_banner(
    draw: ImageDraw.ImageDraw,
    text: str,
    banner_width: int,
    banner_height: int,
) -> Tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, Tuple[int, int, int, int]]:
    """Binary-search the largest bold font size that fits cleanly inside the yellow banner."""
    max_w = max(16, int(banner_width * 0.88))
    max_h = max(10, int(banner_height * 0.72))

    lo, hi = 8, max(12, max_h)
    best_font = _load_bold_font(lo)
    best_bbox = draw.textbbox((0, 0), text, font=best_font)

    while lo <= hi:
        mid = (lo + hi) // 2
        fnt = _load_bold_font(mid)
        bbox = draw.textbbox((0, 0), text, font=fnt)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        if tw <= max_w and th <= max_h:
            best_font = fnt
            best_bbox = bbox
            lo = mid + 1
        else:
            hi = mid - 1

    return best_font, best_bbox


def generate_updated_thumbnail(
    source_thumbnail: Path | str,
    dest_thumbnail: Path | str,
    game_version: str,
) -> Path:
    """
    Create an updated mod thumbnail at `dest_thumbnail` from `source_thumbnail`:
      - Preserves the original artwork, exact dimensions, aspect ratio, and quality.
      - Overlays a full-width yellow banner across the bottom edge with bold, black,
        horizontally & vertically centered `UPDATED_<GAME_VERSION>` text.
      - Prevents duplicate banners if `source_thumbnail` already carries our banner metadata.
      - Writes atomically via a sibling temp file so the mod manager never sees a partial PNG.
    """
    src = Path(source_thumbnail)
    dst = Path(dest_thumbnail)
    dst.parent.mkdir(parents=True, exist_ok=True)

    banner_text = f"UPDATED_{str(game_version).strip() or 'latest'}"

    with Image.open(src) as orig_img:
        existing_marker = orig_img.info.get(BANNER_META_KEY)
        if existing_marker:
            # Source image already has an UPDATED banner -> avoid stacking a second banner!
            if src.resolve() != dst.resolve():
                _atomic_copy_file(src, dst)
            return dst

        has_alpha = orig_img.mode in ("RGBA", "LA") or (
            orig_img.mode == "P" and "transparency" in orig_img.info
        )
        canvas = orig_img.convert("RGBA" if has_alpha else "RGB")
        width, height = canvas.size

    # Bottom banner occupies ~17% of height (clamped cleanly for readability without hiding artwork)
    banner_h = max(20, min(int(round(height * 0.175)), max(24, height // 3)))
    banner_top = max(0, height - banner_h)
    border_h = max(1, min(3, height // 180))

    draw = ImageDraw.Draw(canvas)
    fill_yellow = (*BANNER_YELLOW_RGB, 255) if canvas.mode == "RGBA" else BANNER_YELLOW_RGB
    fill_border = (*BANNER_BORDER_RGB, 255) if canvas.mode == "RGBA" else BANNER_BORDER_RGB
    fill_text = (*BANNER_TEXT_RGB, 255) if canvas.mode == "RGBA" else BANNER_TEXT_RGB

    # Draw subtle dark top separator + solid yellow bottom banner
    draw.rectangle([0, max(0, banner_top - border_h), width - 1, banner_top], fill=fill_border)
    draw.rectangle([0, banner_top, width - 1, height - 1], fill=fill_yellow)

    # Render bold, black, centered `UPDATED_<GAME_VERSION>` text
    font, bbox = _fit_font_to_banner(draw, banner_text, width, banner_h)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    text_x = (width - text_w) / 2.0 - bbox[0]
    text_y = banner_top + (banner_h - text_h) / 2.0 - bbox[1]
    draw.text((text_x, text_y), banner_text, fill=fill_text, font=font)

    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text(BANNER_META_KEY, banner_text)

    fd, tmp_name = tempfile.mkstemp(prefix=".thumb_tmp_", suffix=".png", dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        canvas.save(tmp_path, format="PNG", pnginfo=pnginfo, optimize=True)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return dst


def deploy_updated_thumbnail(
    workshop_pack_path: Path | str,
    deployed_pack_path: Path | str,
    game_version: str,
    workshop_dir: Optional[Path | str] = None,
) -> Optional[Path]:
    """
    Find the original Workshop thumbnail for `workshop_pack_path` and deploy the bannered
    `<deployed_pack_stem>.png` beside `deployed_pack_path` in the game `data` directory.

    Enforces the same Steam Workshop write-protection guardrail as `.pack` deployment.
    Returns the deployed `.png` path, or `None` if the original mod had no thumbnail.
    """
    deployed_p = Path(deployed_pack_path).resolve()
    target_dir = deployed_p.parent

    if workshop_dir:
        ws_resolved = Path(workshop_dir).resolve()
        try:
            target_dir.relative_to(ws_resolved)
            raise PermissionError(
                f"SAFETY VIOLATION: Refusing to write thumbnail inside Workshop folder ({ws_resolved})"
            )
        except ValueError:
            pass

    if "/workshop/content/1142710" in str(target_dir).replace("\\", "/").lower():
        raise PermissionError(
            f"SAFETY VIOLATION: Thumbnail target points inside Workshop 1142710 ({target_dir})"
        )

    orig_thumb = find_original_thumbnail(workshop_pack_path)
    if orig_thumb is None:
        return None

    dest_thumb = target_dir / f"{deployed_p.stem}.png"
    return generate_updated_thumbnail(
        source_thumbnail=orig_thumb,
        dest_thumbnail=dest_thumb,
        game_version=game_version,
    )


def _atomic_copy_file(src: Path, dst: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".thumb_tmp_", suffix=".png", dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


# ============================================================================
# 4. WH3-Mod-Manager (`wh3mm`) Title & Author Metadata Sync
# ============================================================================


def find_wh3mm_config_path(configured_path: Optional[Path | str] = None) -> Optional[Path]:
    """Locate `%APPDATA%\\wh3mm\\config.json` when WH3-Mod-Manager is installed."""
    if configured_path is not None:
        p = Path(configured_path)
        return p if p.is_file() else None
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    cand = Path(appdata) / "wh3mm" / "config.json"
    return cand if cand.is_file() else None


def sync_wh3mm_mod_metadata(
    pack_pairs: Dict[str, str],
    wh3mm_config_path: Optional[Path | str] = None,
) -> int:
    """
    Sync original mod titles (`humanName`) and `author` from `wh3mm` (`config.json`)
    onto each `<original>_UPDATED.pack` entry inside `games.wh3.modUserData`, appending
    `_UPDATED` idempotently to `humanName` so WH3-Mod-Manager displays the full mod title
    (e.g. `Bloodlines: von Carstein Lord reskin (8 variants)_UPDATED`) instead of only
    the raw pack filename.

    `pack_pairs` maps `original_pack_filename -> updated_pack_filename`.
    Returns the number of `modUserData` entries updated.
    """
    cfg_path = find_wh3mm_config_path(wh3mm_config_path)
    if cfg_path is None or not pack_pairs:
        return 0

    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read wh3mm config.json (%s): %s", cfg_path, exc)
        return 0

    wh3_section = data.get("games", {}).get("wh3")
    if not isinstance(wh3_section, dict):
        return 0

    mod_user_data = wh3_section.setdefault("modUserData", {})
    if not isinstance(mod_user_data, dict):
        return 0

    updated_count = 0
    for orig_name, upd_name in pack_pairs.items():
        orig_key = Path(orig_name).name
        upd_key = Path(upd_name).name
        orig_entry = mod_user_data.get(orig_key)
        if not isinstance(orig_entry, dict):
            continue

        orig_title = str(orig_entry.get("humanName") or "").strip()
        orig_author = str(orig_entry.get("author") or "").strip()
        orig_reqs = orig_entry.get("reqModIdToName")
        if not orig_title and not orig_author and not orig_reqs:
            continue

        target_entry = dict(mod_user_data.get(upd_key) or {})
        changed = False

        if orig_title:
            new_title = format_updated_mod_name(orig_title)
            if target_entry.get("humanName") != new_title:
                target_entry["humanName"] = new_title
                changed = True

        if orig_author and target_entry.get("author") != orig_author:
            target_entry["author"] = orig_author
            changed = True

        if isinstance(orig_reqs, list) and orig_reqs and target_entry.get("reqModIdToName") != orig_reqs:
            target_entry["reqModIdToName"] = orig_reqs
            changed = True

        if changed:
            mod_user_data[upd_key] = target_entry
            updated_count += 1

    if updated_count == 0:
        return 0

    fd, tmp_name = tempfile.mkstemp(prefix=".wh3mm_cfg_", suffix=".json", dir=str(cfg_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_path, cfg_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return updated_count
