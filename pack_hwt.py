#!/usr/bin/env python3
"""Pack an Android icon pack APK into a Huawei EMUI .hwt theme."""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from collections import defaultdict
from html import escape as xml_escape
from pathlib import Path

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib  # noqa: E402

ITEM_RE = re.compile(
    r'<item\s+[^>]*?component="ComponentInfo\{([^/]+)/([^}]+)\}"[^>]*?drawable="([^"]+)"'
)
CALENDAR_RE = re.compile(
    r'<calendar\s+[^>]*?component="ComponentInfo\{([^/]+)/([^}]+)\}"[^>]*?prefix="([^"]+)"'
)
ICONBACK_RE = re.compile(r'<iconback\b[^>]*\bimg1?="([^"]+)"')
ICONMASK_RE = re.compile(r'<iconmask\b[^>]*\bimg1?="([^"]+)"')
PRIMARY_CLASS_RE = re.compile(r"(main|launch|home|splash)", re.IGNORECASE)

DENSITY_PRIORITY = {
    "nodpi": 7,
    "xxxhdpi": 6,
    "xxhdpi": 5,
    "xhdpi": 4,
    "hdpi": 3,
    "mdpi": 2,
    "ldpi": 1,
}

FALLBACK_DESCRIPTION = (
    "\ufeff<?xml version=\"1.0\" encoding=\"UTF-8\"?>\r\n"
    "<HwTheme>\r\n"
    "    <title>{title}</title>\r\n"
    "    <title-cn>{title}</title-cn>\r\n"
    "    <author>{author}</author>\r\n"
    "    <designer>{author}</designer>\r\n"
    "    <screen>FHD</screen>\r\n"
    "    <version>11.0.1</version>\r\n"
    "    <font>Default</font>\r\n"
    "    <font-cn>默认</font-cn>\r\n"
    "</HwTheme>\r\n"
)


def normalize_class(pkg: str, cls: str) -> str:
    return pkg + cls if cls.startswith(".") else cls


def drawable_priority(zip_path: str) -> tuple[int, int]:
    """Rank drawable resource paths by density preference and PNG over WebP."""
    folder = zip_path.rsplit("/", 2)[-2] if "/" in zip_path else ""
    density_score = 0
    for key, score in DENSITY_PRIORITY.items():
        if key in folder:
            density_score = score
            break
    ext_score = 1 if zip_path.endswith(".png") else 0
    return (density_score, ext_score)


def index_apk_drawables(apk_zip: zipfile.ZipFile) -> dict[str, str]:
    """Map drawable stem -> best APK resource path across res/drawable*."""
    by_stem: dict[str, str] = {}
    best_rank: dict[str, tuple[int, int]] = {}
    for name in apk_zip.namelist():
        if not name.startswith("res/drawable"):
            continue
        if not (name.endswith(".png") or name.endswith(".webp")) or name.endswith(".9.png"):
            continue
        stem = name.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        rank = drawable_priority(name)
        if stem not in by_stem or rank > best_rank[stem]:
            by_stem[stem] = name
            best_rank[stem] = rank
    return by_stem


def parse_appfilter(
    apk_zip: zipfile.ZipFile, by_stem: dict[str, str]
) -> tuple[dict[tuple[str, str], str], dict[str, str], str | None, str | None]:
    """Parse assets/appfilter.xml (or res/xml/appfilter.xml) into component and mask maps."""
    af_candidates = [
        n
        for n in apk_zip.namelist()
        if n in ("assets/appfilter.xml", "res/xml/appfilter.xml")
    ]
    if not af_candidates:
        raise FileNotFoundError("Could not find appfilter.xml inside icon pack APK")

    af = apk_zip.read(af_candidates[0]).decode("utf-8", "replace")
    comp_map: dict[tuple[str, str], str] = {}
    pkg_best: dict[str, str] = {}
    pkg_best_is_primary: dict[str, bool] = {}

    for match in ITEM_RE.finditer(af):
        pkg, raw_cls, drw = match.group(1), match.group(2), match.group(3)
        entry = by_stem.get(drw)
        if not entry:
            continue
        full_cls = normalize_class(pkg, raw_cls)
        comp_map[(pkg, full_cls)] = entry
        is_primary = bool(PRIMARY_CLASS_RE.search(full_cls))
        if pkg not in pkg_best or (is_primary and not pkg_best_is_primary[pkg]):
            pkg_best[pkg] = entry
            pkg_best_is_primary[pkg] = is_primary

    for match in CALENDAR_RE.finditer(af):
        pkg, raw_cls, pref = match.group(1), match.group(2), match.group(3)
        entry = None
        for day in ("31", "15", "1"):
            entry = by_stem.get(pref + day)
            if entry:
                break
        if not entry:
            continue
        full_cls = normalize_class(pkg, raw_cls)
        comp_map.setdefault((pkg, full_cls), entry)
        if pkg not in pkg_best:
            pkg_best[pkg] = entry
            pkg_best_is_primary[pkg] = True

    iconback_stem = (ICONBACK_RE.search(af).group(1) if ICONBACK_RE.search(af) else None)
    iconmask_stem = (ICONMASK_RE.search(af).group(1) if ICONMASK_RE.search(af) else None)

    iconback_entry = None
    for candidate in (iconback_stem, "maskback", "iconback"):
        if candidate and candidate in by_stem:
            iconback_entry = by_stem[candidate]
            break

    iconmask_entry = None
    for candidate in (iconmask_stem, "mask", "iconmask"):
        if candidate and candidate in by_stem:
            iconmask_entry = by_stem[candidate]
            break

    return comp_map, pkg_best, iconback_entry, iconmask_entry


def query_phone_activities() -> dict[str, list[str]]:
    """Query installed launcher activities from the connected ADB device."""
    out = subprocess.check_output(
        [
            "adb",
            "shell",
            "cmd",
            "package",
            "query-activities",
            "--brief",
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.LAUNCHER",
        ],
        text=True,
    )
    by_pkg: dict[str, list[str]] = defaultdict(list)
    for raw in out.splitlines():
        line = raw.strip()
        if "/" not in line or line.startswith("Activity "):
            continue
        pkg, cls = line.split("/", 1)
        full_cls = normalize_class(pkg, cls)
        if full_cls not in by_pkg[pkg]:
            by_pkg[pkg].append(full_cls)
    return by_pkg


def pull_apk_from_phone(package: str, work_dir: Path) -> Path:
    """Locate and pull base.apk for an installed icon pack package via ADB."""
    out = subprocess.check_output(["adb", "shell", "pm", "path", package], text=True)
    apk_paths = [
        line.split(":", 1)[1].strip()
        for line in out.splitlines()
        if line.startswith("package:")
    ]
    if not apk_paths:
        raise FileNotFoundError(f"Package '{package}' not found on connected device")
    base_remote = next((p for p in apk_paths if p.endswith("/base.apk")), apk_paths[0])
    local_apk = work_dir / f"{package}.apk"
    subprocess.check_call(["adb", "pull", base_remote, str(local_apk)])
    return local_apk


def is_full_stock_theme(hwt_path: Path) -> bool:
    """Return True if the .hwt archive contains required EMUI wrapper entries."""
    try:
        with zipfile.ZipFile(hwt_path, "r") as z:
            names = set(z.namelist())
            return (
                "description.xml" in names
                and "icons" in names
                and "unlock/theme.xml" in names
                and any(n.startswith("wallpaper/") and not n.endswith("/") for n in names)
            )
    except zipfile.BadZipFile:
        return False


def pull_stock_ref_from_phone(work_dir: Path) -> Path:
    """Auto-discover and pull a valid stock .hwt theme from the connected device."""
    out = subprocess.check_output(
        [
            "adb",
            "shell",
            "find /hw_product /system /product /cust -name '*.hwt' 2>/dev/null || true",
        ],
        text=True,
    )
    candidates = [line.strip() for line in out.splitlines() if line.strip().endswith(".hwt")]
    if not candidates:
        raise FileNotFoundError(
            "No stock .hwt found on device; pass --ref <path-to-stock.hwt> manually"
        )
    for idx, remote in enumerate(candidates):
        if remote.endswith("HWFont.hwt") or "Font" in remote.rsplit("/", 1)[-1]:
            continue
        local_ref = work_dir / f"stock_ref_{idx}.hwt"
        subprocess.check_call(["adb", "pull", remote, str(local_ref)])
        if is_full_stock_theme(local_ref):
            return local_ref
    raise FileNotFoundError(
        "No full stock .hwt theme (with wallpaper/unlock/icons) found on device; pass --ref"
    )


def load_overrides(cli_overrides: list[str], overrides_file: Path | None) -> dict[str, str]:
    """Load optional package -> drawable_or_pkg overrides."""
    merged: dict[str, str] = {}
    if overrides_file:
        data = json.loads(overrides_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("--overrides-file must contain a JSON object {pkg: target}")
        for k, v in data.items():
            merged[str(k).strip()] = str(v).strip()
    for item in cli_overrides:
        if "=" not in item:
            raise ValueError(f"Invalid --override '{item}'; expected pkg=drawable_or_pkg")
        k, v = item.split("=", 1)
        merged[k.strip()] = v.strip()
    return merged


def build_icon_mapping(
    mode: str,
    comp_map: dict[tuple[str, str], str],
    pkg_best: dict[str, str],
    phone_activities: dict[str, list[str]],
    by_stem: dict[str, str],
    overrides: dict[str, str],
) -> tuple[dict[str, str], list[str]]:
    """Build target_filename -> source_apk_entry mapping and preview icon entries."""
    mapping: dict[str, str] = {}

    if mode == "full":
        for pkg, entry in pkg_best.items():
            mapping[f"{pkg}.png"] = entry

        dialer = comp_map.get(
            ("com.android.contacts", "com.android.contacts.activities.DialtactsActivity")
        )
        people = comp_map.get(
            ("com.android.contacts", "com.android.contacts.activities.PeopleActivity")
        )
        if dialer:
            mapping["com.android.contacts.activities.DialtactsActivity.png"] = dialer
        if people:
            mapping["com.android.contacts.activities.PeopleActivity.png"] = people
            mapping["com.android.contacts.png"] = people

        for stk_cls in (
            "com.android.stk.StkLauncherActivity",
            "com.android.stk.StkLauncherActivity2",
        ):
            stk_entry = comp_map.get(("com.android.stk", stk_cls))
            if stk_entry:
                mapping[f"{stk_cls}.png"] = stk_entry

    preview_entries: list[str] = []
    seen_preview: set[str] = set()

    for pkg, classes in phone_activities.items():
        multi = len(classes) > 1
        for full_cls in classes:
            entry = comp_map.get((pkg, full_cls)) or pkg_best.get(pkg)
            if not entry:
                continue
            if multi:
                mapping[f"{full_cls}.png"] = entry
                if "Dialtacts" not in full_cls and f"{pkg}.png" not in mapping:
                    mapping[f"{pkg}.png"] = entry
            else:
                mapping[f"{pkg}.png"] = entry
            if entry not in seen_preview:
                seen_preview.add(entry)
                preview_entries.append(entry)

    # Apply explicit user overrides (either drawable stem or another package name).
    for pkg, target in overrides.items():
        entry = by_stem.get(target)
        if not entry:
            entry = mapping.get(f"{target}.png") or pkg_best.get(target)
        if entry:
            mapping[f"{pkg}.png"] = entry
            if entry not in seen_preview:
                seen_preview.add(entry)
                preview_entries.append(entry)
        else:
            print(f"Warning: override '{pkg}={target}' matched no drawable or package", file=sys.stderr)

    if "com.android.deskclock.png" in mapping and "com.huawei.deskclock.png" not in mapping:
        mapping["com.huawei.deskclock.png"] = mapping["com.android.deskclock.png"]

    # Ensure EMUI's icon_thumbnail preview icons are always present.
    emui_preview_targets = (
        (
            "com.android.contacts.activities.DialtactsActivity.png",
            comp_map.get(
                (
                    "com.android.contacts",
                    "com.android.contacts.activities.DialtactsActivity",
                )
            )
            or pkg_best.get("com.android.contacts"),
        ),
        ("com.android.gallery3d.png", pkg_best.get("com.android.gallery3d")),
        ("com.android.mms.png", pkg_best.get("com.android.mms")),
        (
            "com.huawei.camera.png",
            comp_map.get(("com.huawei.camera", "com.huawei.camera"))
            or pkg_best.get("com.huawei.camera"),
        ),
        (
            "com.huawei.android.thememanager.png",
            pkg_best.get("com.huawei.android.thememanager"),
        ),
    )
    for target_name, entry in emui_preview_targets:
        if entry and target_name not in mapping:
            mapping[target_name] = entry

    return mapping, preview_entries


def pixbuf_from_bytes(data: bytes) -> GdkPixbuf.Pixbuf:
    loader = GdkPixbuf.PixbufLoader()
    loader.write(data)
    loader.close()
    pb = loader.get_pixbuf()
    if not pb.get_has_alpha():
        pb = pb.add_alpha(False, 0, 0, 0)
    return pb


def pixbuf_to_bytes(pb: GdkPixbuf.Pixbuf, fmt: str) -> bytes:
    if fmt == "jpeg":
        if pb.get_has_alpha():
            bg = GdkPixbuf.Pixbuf.new(
                GdkPixbuf.Colorspace.RGB, False, 8, pb.get_width(), pb.get_height()
            )
            bg.fill(0x121212FF)
            pb.composite(
                bg,
                0,
                0,
                pb.get_width(),
                pb.get_height(),
                0,
                0,
                1.0,
                1.0,
                GdkPixbuf.InterpType.BILINEAR,
                255,
            )
            pb = bg
        ok, buf = pb.save_to_bufferv("jpeg", ["quality"], ["90"])
    else:
        ok, buf = pb.save_to_bufferv("png", [], [])
    if not ok:
        raise RuntimeError(f"Failed to encode {fmt}")
    return bytes(buf)


def build_alpha_mask_png(source_pb: GdkPixbuf.Pixbuf, invert: bool) -> bytes:
    """Create a 256x256 EMUI icon_mask.png from a scaled RGBA pixbuf."""
    scaled = source_pb.scale_simple(256, 256, GdkPixbuf.InterpType.BILINEAR)
    rs = scaled.get_rowstride()
    nc = scaled.get_n_channels()
    src = scaled.get_pixels()
    mask_buf = bytearray(256 * 256 * 4)
    for y in range(256):
        row_src = y * rs
        row_dst = y * 256 * 4
        for x in range(256):
            alpha = src[row_src + x * nc + 3]
            mask_buf[row_dst + x * 4 + 3] = 255 - alpha if invert else alpha
    mask_pb = GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(bytes(mask_buf)),
        GdkPixbuf.Colorspace.RGB,
        True,
        8,
        256,
        256,
        256 * 4,
    )
    return pixbuf_to_bytes(mask_pb, "png")


def build_mask_assets(
    apk_zip: zipfile.ZipFile,
    ref_hwt: zipfile.ZipFile,
    iconback_entry: str | None,
    iconmask_entry: str | None,
) -> dict[str, bytes]:
    """Generate EMUI-compatible 256x256 icon mask/background/border PNGs."""
    border_pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 256, 256)
    border_pb.fill(0x00000000)
    assets: dict[str, bytes] = {"icon_border.png": pixbuf_to_bytes(border_pb, "png")}

    mask_png: bytes | None = None
    if iconback_entry:
        back_pb = pixbuf_from_bytes(apk_zip.read(iconback_entry))
        scaled_back = back_pb.scale_simple(256, 256, GdkPixbuf.InterpType.BILINEAR)
        assets["icon_background.png"] = pixbuf_to_bytes(scaled_back, "png")
        mask_png = build_alpha_mask_png(back_pb, invert=False)
    elif iconmask_entry:
        # Nova/Android icon masks use opaque=erase; EMUI uses opaque=keep.
        mask_pb = pixbuf_from_bytes(apk_zip.read(iconmask_entry))
        mask_png = build_alpha_mask_png(mask_pb, invert=True)

    if "icons" in ref_hwt.namelist():
        with zipfile.ZipFile(io.BytesIO(ref_hwt.read("icons"))) as ref_icons:
            ref_icon_names = set(ref_icons.namelist())
            if mask_png is None and "icon_mask.png" in ref_icon_names:
                mask_png = ref_icons.read("icon_mask.png")
            if "icon_shortcut_arrow.png" in ref_icon_names:
                assets["icon_shortcut_arrow.png"] = ref_icons.read("icon_shortcut_arrow.png")

    if mask_png is not None:
        assets["icon_mask.png"] = mask_png
        assets["icon_shortcut_mask.png"] = mask_png

    return assets


def render_grid_jpeg(
    apk_zip: zipfile.ZipFile,
    entries: list[str],
    width: int,
    height: int,
    cols: int,
    rows: int,
    icon_size: int,
    pad_x: int,
    pad_y: int,
) -> bytes:
    """Render a dark #121212 preview grid JPEG from icon entries."""
    canvas = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, width, height)
    canvas.fill(0x121212FF)

    grid_w = cols * icon_size + (cols - 1) * pad_x
    grid_h = rows * icon_size + (rows - 1) * pad_y
    start_x = (width - grid_w) // 2
    start_y = (height - grid_h) // 2

    max_icons = cols * rows
    for idx, entry in enumerate(entries[:max_icons]):
        r, c = divmod(idx, cols)
        x = start_x + c * (icon_size + pad_x)
        y = start_y + r * (icon_size + pad_y)
        icon_pb = pixbuf_from_bytes(apk_zip.read(entry))
        scale = icon_size / icon_pb.get_width()
        icon_pb.composite(
            canvas,
            x,
            y,
            icon_size,
            icon_size,
            x,
            y,
            scale,
            scale,
            GdkPixbuf.InterpType.BILINEAR,
            255,
        )
    return pixbuf_to_bytes(canvas, "jpeg")


def patch_description_xml(ref_hwt: zipfile.ZipFile, title: str, author: str) -> bytes:
    """Replace title/author metadata in stock description.xml while preserving tags."""
    safe_title = xml_escape(title)
    safe_author = xml_escape(author)
    if "description.xml" not in ref_hwt.namelist():
        return FALLBACK_DESCRIPTION.format(title=safe_title, author=safe_author).encode("utf-8")

    xml_text = ref_hwt.read("description.xml").decode("utf-8", "replace")
    replacements = {
        "title": safe_title,
        "title-cn": safe_title,
        "author": safe_author,
        "designer": safe_author,
    }
    for tag, value in replacements.items():
        pattern = re.compile(rf"(<{tag}>)[^<]*(</{tag}>)")
        if pattern.search(xml_text):
            xml_text = pattern.sub(lambda m, v=value: f"{m.group(1)}{v}{m.group(2)}", xml_text)
    return xml_text.encode("utf-8")


def read_icon_as_png(apk_zip: zipfile.ZipFile, src_entry: str) -> bytes:
    """Read an APK icon entry, converting WebP to PNG when necessary."""
    raw = apk_zip.read(src_entry)
    if src_entry.endswith(".png"):
        return raw
    return pixbuf_to_bytes(pixbuf_from_bytes(raw), "png")


def build_hwt(
    apk_path: Path,
    ref_path: Path,
    mode: str,
    out_path: Path,
    title: str,
    author: str,
    overrides: dict[str, str],
) -> dict[str, int]:
    """Assemble and write the .hwt theme file."""
    phone_activities = query_phone_activities()

    with zipfile.ZipFile(apk_path, "r") as apk_zip, zipfile.ZipFile(
        ref_path, "r"
    ) as ref_hwt:
        by_stem = index_apk_drawables(apk_zip)
        comp_map, pkg_best, iconback_entry, iconmask_entry = parse_appfilter(apk_zip, by_stem)
        mapping, preview_entries = build_icon_mapping(
            mode, comp_map, pkg_best, phone_activities, by_stem, overrides
        )
        mask_assets = build_mask_assets(apk_zip, ref_hwt, iconback_entry, iconmask_entry)

        icons_buf = io.BytesIO()
        with zipfile.ZipFile(icons_buf, "w", compression=zipfile.ZIP_DEFLATED) as iz:
            for target_name, src_entry in sorted(mapping.items()):
                iz.writestr(target_name, read_icon_as_png(apk_zip, src_entry))
            for asset_name, data in sorted(mask_assets.items()):
                iz.writestr(asset_name, data)

        preview_small = render_grid_jpeg(
            apk_zip, preview_entries, 256, 256, cols=2, rows=2, icon_size=96, pad_x=20, pad_y=20
        )
        preview_large = render_grid_jpeg(
            apk_zip, preview_entries, 540, 960, cols=4, rows=4, icon_size=96, pad_x=24, pad_y=40
        )
        desc_xml = patch_description_xml(ref_hwt, title, author)

        wrapper_entries: dict[str, bytes] = {}
        for entry_name in ref_hwt.namelist():
            if entry_name.endswith("/"):
                continue
            if (
                entry_name.startswith("unlock/")
                or entry_name.startswith("wallpaper/")
                or entry_name in (
                    "preview/preview_unlock_0.jpg",
                    "preview/preview_widget_0.jpg",
                    "com.huawei.android.launcher",
                )
            ):
                wrapper_entries[entry_name] = ref_hwt.read(entry_name)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as hwt:
        for dir_name in ("preview/", "unlock/", "wallpaper/"):
            zi = zipfile.ZipInfo(dir_name)
            zi.external_attr = (0o40755 << 16) | 0x10
            hwt.writestr(zi, b"", compress_type=zipfile.ZIP_STORED)
        hwt.writestr("preview/cover.jpg", preview_large)
        hwt.writestr("preview/icon_small.jpg", preview_small)
        hwt.writestr("preview/preview_icons_0.jpg", preview_large)
        for entry_name, data in sorted(wrapper_entries.items()):
            hwt.writestr(entry_name, data)
        hwt.writestr("description.xml", desc_xml)
        hwt.writestr("icons", icons_buf.getvalue())

    return {
        "mapped_icons": len(mapping),
        "mask_assets": len(mask_assets),
        "phone_packages": len(phone_activities),
    }


def push_to_phone(hwt_path: Path) -> str:
    """Push .hwt into /sdcard/Huawei/Themes/ and trigger media scan."""
    remote_path = f"/sdcard/Huawei/Themes/{hwt_path.name}"
    subprocess.check_call(["adb", "push", str(hwt_path), remote_path])
    subprocess.check_call(
        [
            "adb",
            "shell",
            "am",
            "broadcast",
            "-a",
            "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
            "-d",
            f"file://{remote_path}",
        ]
    )
    return remote_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Pack an Android icon pack APK into a Huawei EMUI .hwt theme over ADB."
        )
    )
    parser.add_argument(
        "--package",
        help="Installed icon pack Android package name to pull via ADB (e.g. com.example.icons).",
    )
    parser.add_argument(
        "--apk",
        type=Path,
        help="Local path to an icon pack APK (used instead of --package).",
    )
    parser.add_argument(
        "--ref",
        type=Path,
        help="Local stock .hwt theme for wrapper assets (auto-pulled from phone if omitted).",
    )
    parser.add_argument(
        "--mode",
        default="installed",
        choices=("installed", "full"),
        help=(
            "Icon scope: 'installed' (default, recommended; packs only apps on the phone) "
            "or 'full' (all pack icons; may exceed Huawei Themes' zip-bomb file-count limit)."
        ),
    )
    parser.add_argument("--title", default="Custom Icons", help="Theme title shown in Huawei Themes.")
    parser.add_argument("--author", default="Custom", help="Theme author/designer metadata.")
    parser.add_argument(
        "--out",
        type=Path,
        help="Output .hwt file path (default: <TitleNoSpaces>.hwt in current directory).",
    )
    parser.add_argument(
        "--override",
        action="append",
        default=[],
        metavar="PKG=TARGET",
        help="Map an unmatched package to a drawable stem or another package (repeatable).",
    )
    parser.add_argument(
        "--overrides-file",
        type=Path,
        help="Optional JSON file mapping package names to drawable stems or package names.",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="Push the generated .hwt to /sdcard/Huawei/Themes/ on the connected phone.",
    )
    args = parser.parse_args()

    if not args.package and not args.apk:
        parser.error("Provide either --package <android.pkg> or --apk <path/to/pack.apk>.")

    out_path = args.out
    if out_path is None:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "", args.title) or "CustomIcons"
        out_path = Path(f"{slug}.hwt")

    overrides = load_overrides(args.override, args.overrides_file)

    with tempfile.TemporaryDirectory(prefix="hwt_packer_") as tmp:
        work_dir = Path(tmp)
        apk_path = args.apk or pull_apk_from_phone(args.package, work_dir)
        ref_path = args.ref or pull_stock_ref_from_phone(work_dir)
        stats = build_hwt(
            apk_path, ref_path, args.mode, out_path, args.title, args.author, overrides
        )

    print(
        f"Built {out_path} ({out_path.stat().st_size / 1048576:.2f} MB): "
        f"{stats['mapped_icons']} icons + {stats['mask_assets']} masks "
        f"(phone packages: {stats['phone_packages']})"
    )

    if args.push:
        remote = push_to_phone(out_path)
        print(f"Pushed to {remote}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
