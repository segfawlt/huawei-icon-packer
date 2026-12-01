# Huawei Icon Packer

Convert any Android icon pack APK installed on a Huawei EMUI phone into a stock-launcher-compatible `.hwt` theme over ADB, without installing a third-party launcher.

## Prerequisites

- **Android Debug Bridge (`adb`)** with USB debugging enabled on the phone.
- **Python 3.10+** with **PyGObject** and **GdkPixbuf** (`python-gobject` + `gdk-pixbuf2` on Arch, `python3-gi` + `gir1.2-gdkpixbuf-2.0` on Debian/Ubuntu).
- An Android icon pack app installed on the phone (or its local `.apk` file).

## Quick Start

1. Find the package name of your installed icon pack:

   ```bash
   adb shell pm list packages -3
   ```

2. Build the `.hwt` theme for your phone's installed apps and push it to `/sdcard/Huawei/Themes/`:

   ```bash
   python3 pack_hwt.py --package com.example.iconpack --title "My Custom Icons" --push
   ```

   This automatically pulls the icon pack's `base.apk` and a stock `.hwt` wrapper from the connected phone, matches icons for your installed launcher apps via `appfilter.xml`, generates EMUI-compatible fallback masks and preview images, and pushes `<Title>.hwt` to the phone.

3. If **Huawei Themes** was previously disabled/debloated, enable it temporarily and relaunch it so it scans `/sdcard/Huawei/Themes/`:

   ```bash
   adb shell pm enable com.huawei.android.thememanager
   adb shell am force-stop com.huawei.android.thememanager
   adb shell monkey -p com.huawei.android.thememanager -c android.intent.category.LAUNCHER 1
   ```

4. Apply **only** the icons (leaving your wallpaper and lock screen untouched):

   - Open **Themes → Customise → Icons** (or **Me → Customise → Icons**).
   - Scroll to your theme at the bottom and tap **Apply**.

5. Optionally re-disable Huawei Themes once the icons appear on your home screen (applied icons remain active in `/data/themes/0/icons`):

   ```bash
   adb shell pm disable-user --user 0 com.huawei.android.thememanager
   ```

## Custom App Overrides

If an app's package name differs from what your icon pack's `appfilter.xml` lists, map it to a drawable name inside the APK or reuse another mapped package's icon:

```bash
python3 pack_hwt.py \
  --package com.example.iconpack \
  --title "My Custom Icons" \
  --override com.example.app=custom_icon_drawable \
  --override com.example.companion=com.example.main \
  --push
```

For multiple mappings, put them in a JSON file (`overrides.json`, ignored by git):

```json
{
  "com.example.app": "custom_icon_drawable",
  "com.example.companion": "com.example.main"
}
```

Then pass `--overrides-file overrides.json`.

## How EMUI `.hwt` Packaging Works (Technical Notes)

Huawei's stock launcher (`UniHomeLauncher`) and Themes app (`HwThemeManager`) enforce several non-obvious constraints discovered while testing on EMUI 10.1:

- **Zip-bomb file-count guard (`--mode installed` vs `--mode full`):** `HwThemeManager` rejects huge archives with tens of thousands of icons (`Too many icon to unzip` / `File name is invalid or too many files or too big`) and silently hides them from the UI. Packing only the apps installed on the phone (`--mode installed`, the default) keeps the `icons` archive small (~40–150 PNGs) so Themes caches and applies it immediately.
- **Required wrapper structure:** Minimal archives containing only `description.xml`, `icons`, and `preview/icon_small.jpg` fail `HwThemeManager`'s `checkAllThemes` validation (`themeInfo is null`) and never appear in **My themes** or **Customise → Icons**. Copying the stock theme's wrapper files (`unlock/`, `wallpaper/`, `preview/preview_unlock_0.jpg`, `preview/preview_widget_0.jpg`, `com.huawei.android.launcher`, and explicit directory entries) with `ZIP_DEFLATED` fixes discovery—and applying via **Customise → Icons** keeps your existing wallpaper and lock screen intact.
- **Inverted mask alpha:** Standard Android/Nova `mask.png` files use opaque alpha to *erase* corners, whereas EMUI `icon_mask.png` uses opaque alpha to *keep* the icon area. The script scales `iconback` (preserving its alpha) or inverts `iconmask` alpha into a `256x256` EMUI-compatible `icon_mask.png` and `icon_shortcut_mask.png`, plus a transparent `icon_border.png`.
- **Preview thumbnail icons:** `HwThemeManager` extracts four specific icons (`com.android.contacts.activities.DialtactsActivity.png`, `com.android.gallery3d.png`, `com.android.mms.png`, `com.huawei.camera.png`) to composite its cached `icon_thumbnail.png`. The script ensures these are populated whenever present in the icon pack.
- **Multi-activity system apps & static clock:** System packages like `com.android.contacts` expose separate launcher activities for Phone (`DialtactsActivity`) and Contacts (`PeopleActivity`), which EMUI matches by full activity class name (`<pkg.Class>.png`). Dynamic weather/clock folders (`dynamic_icons/`) are omitted so the icon pack's static clock icon renders cleanly.

## Troubleshooting

- **Theme does not show up in Themes:** Force-stop `com.huawei.android.thememanager` and reopen it, then check **Me → My themes** and **Customise → Icons** (scroll to the bottom past preset themes). If you used `--mode full`, switch back to `--mode installed`.
- **You installed new apps later:** Re-run `pack_hwt.py --package ... --push` and re-apply the updated theme. Unmatched new apps still receive the pack's `icon_mask.png` / `icon_background.png` shape automatically.

## Legal

Only extract and package icons from icon packs you are licensed to use on your own device. Do not redistribute generated `.hwt` themes, stock Huawei theme assets, or icon pack APKs.

## License

[MIT](LICENSE)
