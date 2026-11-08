# LiteGallery

LiteGallery is a Windows-first local photo manager focused on reducing storage
use while keeping a fast catalog for RAW, JPG, TIFF, and PSD files.

## Features

- Opening a folder automatically loads its photos and direct subfolders without calculating folder statistics. Cached summaries are shown when available; otherwise folders are marked as unscanned.
- Scan the current folder only and report separate photo and video counts plus total size; child folders show recursively aggregated counts and size, and double-click navigates into them.
- **统计数量与大小** recursively calculates and caches every folder in the current tree, with a progress bar showing the folder being traversed.
- Navigating to another folder cancels in-flight scans, statistics, thumbnails, similarity analysis, and exports before loading the next folder.
- Leaving a folder with pending-delete photos asks whether to restore them, delete them, or keep them staged.
- Browse pictures in an Explorer-style thumbnail grid with capture date and time.
- Selecting exactly one work-area photo shows a large preview: landscape photos use the lower half of the work area, portrait photos are centered to the right while both work and pending areas narrow, and no preview is shown for zero or multiple selections. Clicking empty space or a folder clears the selection.
- Select multiple photos with Ctrl or Shift in any area; rating, staging,
  restoring, exporting, Lightroom, and Photoshop actions apply only to the
  current selection.
- Choose one of four thumbnail sizes from the **查看** menu; larger levels grow the square image area faster than the text area and scale the font up.
- Double-click a photo to open the viewer; use the left/right arrow keys to move through the current folder.
- The photo viewer, similarity dialog, and retained preview show a fixed 300×200 RGB histogram overlay in the preview's upper-right corner, computed asynchronously from cached previews.
- Rate photos from 1 to 5, with per-rating JPEG long-edge limits.
- Keep work, pending-delete, and pending-processing areas; Delete stages,
  Backspace restores, and purging waits for Lightroom removal acknowledgement.
- Analyze the work area for visually similar bursts using capture times,
  filename sequences, and cached thumbnail fingerprints; review each group and
  compare its photos pair-by-pair with keep-left, keep-right, keep-both, and
  delete-both choices. Chosen photos are staged for deletion, not immediately
  removed from disk.
- Zoom either comparison image with the mouse wheel, pan by dragging, and
  double-click to reset; a higher-resolution preview loads automatically.
- The main work-area preview pane and full-screen photo viewer use the same
  wheel-zoom, drag-to-pan, and double-click-to-reset controls.
- Configure the minimum visual similarity and the maximum capture-time span for
  a group (120 seconds by default); photos without a readable capture time can
  still be compared.
- Read NEF capture times from rawpy's current or legacy metadata API and fall
  back to embedded JPEG EXIF; do not group visually similar RAW frames whose
  recorded exposure values differ by at least 0.25 EV.
- Apply a luminance-histogram exposure gate to rating-4 exports; use Lightroom
  Classic to render an edited TIFF for preview and final export.
- Press E on any selected photo to stage it for processing; the rendered TIFF is
  previewed in the arrow-key viewer before the user starts final export.
- Store the catalog, ratings, states, and export limits in SQLite without modifying
  source files.
- Export CR2, CR3, NEF, DNG, TIFF, PSD, and oversized JPG sources to rating-sized
  JPEGs; verify output before recycling source RAW/JPG files for ratings 1–4.
- Preserve RAW files for rating 5 and export at native dimensions by default.
- Preview PSD composites and manage PSD files alongside other photos.
- Open the selected original in a configured Photoshop executable from **外部编辑 → 在 Photoshop 打开**.
- Explicitly send selected photos to the active Lightroom Classic Catalog and
  synchronize app-initiated removals through the companion plug-in.
- Request a temporary 16-bit TIFF rendered from Lightroom edits, preview it,
  and use it as the final rating-sized JPG export source.

## Requirements

- Windows 10 or 11
- Python 3.14 (project runtime: `S:\Python314\python.exe`)
- Lightroom Classic for Catalog synchronization
- Photoshop for editing handoff
- ExifTool is optional and can be selected in Settings to copy metadata to JPG

## Run from source

```powershell
cd W:\Development\LiteGallery
$python = "S:\Python314\python.exe"
$env:TEMP = "S:\Python314\Temp"
$env:TMP = $env:TEMP
$env:PIP_CACHE_DIR = "S:\Python314\Cache\pip"
$env:PYINSTALLER_CONFIG_DIR = "S:\Python314\Cache\pyinstaller"
& $python -m pip install -e ".[dev,build]"
& $python main.py
```

The installer is stored at `S:\Python314\python-3.14.8-amd64.exe`. Runtime,
test, and build packages are installed in the main interpreter's global
`S:\Python314\Lib\site-packages`. LiteGallery does not create or use a virtual
environment. Temporary files, pip cache, and PyInstaller cache are redirected
to S: as well.

Run core tests with:

```powershell
& $python -m pytest -q
```

## Lightroom Classic setup

1. In LiteGallery, choose **外部编辑 → 准备 Lightroom 插件**.
2. In Lightroom Classic, open **File → Plug-in Manager → Add**.
3. Select `%LOCALAPPDATA%\LiteGallery\LightroomPlugin\PhotoManager.lrplugin`.
4. Keep Lightroom Classic running while sending or removing cataloged photos.

Only photos explicitly sent from LiteGallery are added. Lightroom-side changes
are not imported back. Requests wait in a durable local queue while Lightroom
is closed. For pending-processing photos, LiteGallery asks the plug-in to render
the active Catalog version to a temporary 16-bit TIFF, previews that render,
and uses it as the final JPEG export source. The TIFF is removed after export
or canceling the processing stage. Synced source files are moved to the Recycle
Bin only after Lightroom confirms Catalog removal.

The plug-in uses Lightroom Classic SDK catalog and export calls. Verify them
against the installed Lightroom Classic version before relying on destructive
operations. If rendering or removal fails, LiteGallery retains the source and
reports the failed operation; it does not automate Lightroom's UI.

## RAW conversion and metadata

Default maximum long edges are 1280, 1920, 2560, and 3840 pixels for ratings
1–4; rating 5 keeps native pixel dimensions and its RAW. These limits and the
global JPEG quality can be changed in Settings. Rating-4 exposure checks flag
an endpoint histogram bin when the 0 or 255 bin is at least twice its adjacent
1 or 254 bin. ExifTool is optional; without it, source metadata is not copied.

LibRaw camera support varies by camera model and version. Validate CR2, CR3,
NEF, and DNG using actual files from each target camera before batch use.
Manufacturer naming is typically Canon CR2/CR3, Nikon NEF, and DJI DNG.

## Validation status

Core unit tests cover current-folder scanning, capture dates, SQLite ratings
and states, histogram checks, JPEG sizing, and the Lightroom request queue.
Lightroom SDK integration, actual camera RAW compatibility, Photoshop launch
behavior, PSD samples, and packaged Windows deployment require validation with
the corresponding Adobe applications and representative files.

## Build a Windows folder distribution

```powershell
$python = "S:\Python314\python.exe"
$env:TEMP = "S:\Python314\Temp"
$env:TMP = $env:TEMP
$env:PIP_CACHE_DIR = "S:\Python314\Cache\pip"
$env:PYINSTALLER_CONFIG_DIR = "S:\Python314\Cache\pyinstaller"
& $python -m pip install -e ".[dev,build]"
& $python -m PyInstaller --noconfirm --clean --windowed --name LiteGallery `
  --add-data "lightroom_plugin;lightroom_plugin" `
  --collect-all rawpy --collect-all psd_tools main.py
```

The command collects the Lightroom plug-in and RAW libraries. ExifTool remains
an optional external executable and must be configured in Settings. Validate
the generated `dist\LiteGallery` folder on a clean Windows machine.
