# LiteGallery

LiteGallery is a Windows-first local photo manager focused on reducing storage
use while keeping a fast catalog for RAW, JPG, TIFF, and PSD files.

## Features

- The resizable **文件管理器** (file manager) on the left shows a folder tree.
  Click a folder to open it in the gallery, or click its arrow to expand or
  collapse it. The tree highlights the active folder and can be hidden from **查看**.
- Opening a folder automatically loads its media and direct subfolders and shows the size of all files directly in that folder, without scanning subfolders. Subfolder cards show cached summaries when available; otherwise they are marked as unscanned.
- **文件管理器 → 统计数量与大小** manually scans the entire current folder tree, refreshes subfolder summaries, and shows the total including subfolders in the work-area header. Both size totals include non-media files and are independent of gallery filters.
- Navigating to another folder cancels in-flight scans, statistics, thumbnails, similarity analysis, and exports before loading the next folder.
- Leaving a folder with pending-delete photos asks whether to restore them, delete them, or keep them staged.
- Browse pictures in an Explorer-style thumbnail grid with capture date and time.
- Use **排序** in the work area to sort by name, file size, extension, or capture
  date (oldest or newest first, unknown dates last). Folder cards stay at the top.
  The startup order is the **默认工作区排序方式** setting, by default capture date
  from earliest to latest.
- Catalog videos next to photos: MP4, MOV, MKV, AVI, WEBM, MTS and M2TS clips are
  indexed as video records, their thumbnails come from a decoded frame, and cards
  show duration and resolution. Videos can be rated, moved to the pending-delete
  area, restored, searched and deleted like photos.
- Play the selected video in the overlay panel that temporarily replaces the
  pending-processing zone (so browsing videos never adds an extra preview pane),
  and in the arrow-key viewer (Space plays or pauses); `←`/`→` still move through
  the current folder. The pending-processing zone returns as soon as the
  selection changes.
- The segment editor adds one flush row of compact square buttons next to the
  play button — **« / »** jump 10 seconds and **< / >** step one frame — plus a
  playback-speed selector (**0.5x / 1x / 2x / 4x**). Keyboard in the editor:
  `←`/`→` jump 10 seconds, `↑`/`↓` change the playback speed, `,`/`.` step one
  frame, and `S`/`E` mark the excerpt start/end. The main preview pane and the
  viewer keep a plain seek bar. The frame size comes from the source metadata or
  the probed frame rate.
- While a video is still loading the player shows **视频正在加载中…**; pressing
  play (or Space) at that moment is queued and starts playback as soon as the
  media is ready instead of failing silently.
- `↑`/`↓` always change the playback speed inside the editor — even when the
  segment table or a spin box has focus, so the table never moves the selection
  with the keyboard.
- Click **照片** or **视频** in a zone header to show only that media type, and
  click it again or click **全部** to show everything again. While a media type
  is selected, folder cards are hidden; the header keeps showing per-type totals.
- Mark multiple highlight segments per video in the segment editor
  (**预览区 → 剪辑**, also **视频 → 提取精彩片段…**): seek with the
  playhead, set each start and end from
  the current position, name and reorder segments, preview a single segment, and
  export them later.
- Export every marked segment as its own clip file at a chosen resolution
  (original, 4K, 2K, 1080p, 720p or 480p), bitrate tier and container. The
  quality selector shows the concrete target bitrate; **原视频码率** (the default)
  matches the source bitrate, and every other tier (85% / 65% / 45%) is a
  compression of it — no tier can ever exceed the source bitrate. Downscaling
  also reduces the target bitrate. The source info row shows duration,
  resolution and bitrate (the filename is already in the title). Clips are
  written atomically and verified for duration and size before being reported as
  exported.
- **预览画质** renders a ~2-second sample around the current playhead (one
  second before and after) with the current settings in the background and plays
  it in a large preview window, showing the exported resolution, bitrate and
  file size so the quality can be judged before a full export.
- The frame rate can be lowered during export (for example 60 fps → 30, 25, 24
  or 15 fps); the selector only offers rates below the source rate and
  "保持原帧率" keeps the original timing. Lowering the frame rate also scales the
  target bitrate (and therefore the estimated/actual output size) by the same
  ratio, so the estimate visibly shrinks.
- Encodes with the GPU when one is available (NVIDIA NVENC, Intel Quick Sync or
  AMD AMF, with hardware decoding); on an RTX 2060 a 15-second 4K segment takes
  about 8 s instead of ~56 s on the CPU. It falls back to libx264 automatically
  if a driver or format is unsupported.
- Re-encoding keeps the source metadata: capture time (`creation_time`), global
  and per-stream tags and chapters are copied, and MP4/MOV files use
  `use_metadata_tags` so custom keys survive.
- Starting an export no longer blocks the main window: the editor is modeless and
  you can close it while the job keeps running. A task bar under the toolbar
  shows progress and offers Cancel; the folder is rescanned when the job ends.
- A whole-video export is rendered to a hidden staging file first. After the
  original is deleted it is renamed to the original's own name (for example
  `DJI_....mp4`); if you keep the original, a free numbered name such as
  `DJI_..._2.mp4` is used instead. Segment clips keep their `_片段NN_...` names.
- Hovering the seek bar shows a thumbnail of the frame under the cursor
  (YouTube-style). The editor pre-generates them when it opens — one frame per
  second, 240 pixels wide — using hardware-decoded keyframes when available
  (about 2–9 s for a 1-minute 4K clip on a NAS) with a progress line and a
  software/seek fallback for videos with long keyframe intervals. The frames are
  cached on disk per source file, so hovering is then instant; there is no manual
  regeneration step and a changed file simply gets a fresh cache entry.
  Hover thumbnails are only shown in the segment editor's player — the main
  preview, viewer and export-sample window keep an unobstructed seek bar.
- The player is outlined in **red** while a start has been marked and the end is
  still pending, and in **yellow** once the excerpt is complete and the playhead
  sits inside it, making it obvious that the current frame would be kept.
- Marking the start adds a highlighted table row immediately (status
  **待定终点**) and marking the end completes that row. Marking an end before
  any start creates a clip from the video start (or from the previous clip's
  end); marking a start runs to the next clip's start (or the video end) until
  the end marker is set. Start/end times are shown compactly as `1m34s` and can
  be edited directly in the table (accepts `1m34s`, `94.5` or `1:34`); dragging
  a start/end cell up or down scrubs the time while the preview follows the
  frame. There is no separate "add segment" step.
- Exported clips are indexed as new videos in the current folder after the
  export finishes, together with their own thumbnails.
- Extract a single frame from a video as a JPEG still with
  **视频 → 导出当前画面…**.
- Selecting exactly one work-area photo shows a large preview: landscape photos use the lower half of the work area, portrait photos are centered to the right while both work and pending areas narrow, and no preview is shown for zero or multiple selections. Clicking empty space or a folder clears the selection.
- The preview header button follows the selection: it reads **编辑** for a
  single photo and **剪辑** for a single video, and is disabled for empty or
  multiple selections. **编辑** opens a non-destructive adjustment window:
  - Drag the crop rectangle or its eight handles, constrain it to free,
    original, 1:1, 4:3, 3:2 or 16:9 ratios, and reset it with a double-click.
  - Rotate left/right by 90°, flip horizontally or vertically; the crop
    rectangle rotates and mirrors together with the picture.
  - Adjust **色温** (cool to warm) and **色调** (green to magenta) with live
    previews, then **保存**.
- Photo adjustments live in the catalog (`photo_edits`), never in the source
  file. The main preview, gallery thumbnails, viewer, histogram and rating
  exports all render the same crop, rotation and white balance; the editor
  reopens with the saved values. Because the recipe belongs to the original,
  exporting an edited photo keeps the original instead of moving it to the
  Recycle Bin.
- Select multiple photos with Ctrl or Shift in any area; rating, staging,
  restoring, exporting, Lightroom, and Photoshop actions apply only to the
  current selection.
- Choose one of four thumbnail sizes from the **查看** menu; larger levels grow the square image area faster than the text area and scale the font up.
- Double-click a photo to open the viewer; use the left/right arrow keys to move
  through the current folder. Videos start playing automatically when the
  viewer opens (Space pauses and resumes).
- The photo viewer, similarity dialog, and retained preview show a fixed 300×200 RGB histogram overlay in the preview's upper-right corner, computed asynchronously from cached previews.
- Rate photos from 1 to 5, with per-rating JPEG long-edge and file-size limits;
  quality is lowered when a file-size cap still binds after resizing.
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
- Export CR2, CR3, NEF, DNG, TIFF, PSD, and oversized JPG sources to
  rating-limited JPEGs; verify output before recycling source RAW/JPG files for
  ratings 1–4.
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
- ffmpeg for video thumbnails, clip export and frame extraction. The
  `imageio-ffmpeg` dependency ships a Windows build, so no separate install is
  required; an explicit `ffmpeg.exe` can be chosen in **设置 → 视频剪辑** and
  `LITEGALLERY_FFMPEG` overrides the auto-detection.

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
1–4; rating 5 keeps native pixel dimensions and its RAW. Each rating can
independently enable a long-edge limit and a file-size limit. Ratings 1–4 must
enable at least one of the two; for rating 5 both can stay off to preserve the
original. These limits and the global JPEG quality can be changed in Settings.
When the long edge is satisfied but the file still exceeds its size cap, the
encoder lowers JPEG quality from the configured value down to 1 until the file
fits; if it cannot fit, the export fails instead of writing an oversized file.
Rating-4 exposure checks flag an endpoint histogram bin when the 0 or 255 bin
is at least twice its adjacent 1 or 254 bin. ExifTool is optional; without it,
source metadata is not copied.

The application settings dialog groups its options into **常规**, **照片预览**,
**照片导出** and **视频剪辑** tabs. The general tab holds the tools and the
default work-area sort mode, the preview tab the histogram overlay options, the
photo tab the rating export limits and JPEG quality, and the video tab the video
defaults (resolution, quality, container, delete method) plus the export chime
switch.

LibRaw camera support varies by camera model and version. Validate CR2, CR3,
NEF, and DNG using actual files from each target camera before batch use.
Manufacturer naming is typically Canon CR2/CR3, Nikon NEF, and DJI DNG.

## Video clips and highlight export

Videos are cataloged as first-class records next to photos. Their thumbnail is a
decoded frame, and duration, resolution and creation time are read lazily with
ffmpeg and cached in SQLite, so folder scans stay fast. Videos are not sent to
Lightroom or Photoshop, are not exported as rating-sized JPGs, and are skipped by
the similar-photo analysis.

**剪辑** in the preview header (or **视频 → 提取精彩片段…**) opens the
segment editor for the video selected in the work area:

1. Play or seek the video and use **标记片段起始** (`S`) /
   **标记片段末尾** (`E`) to capture a highlight excerpt: marking the start adds
   a row at once and turns the player frame red until the end is marked, then it
   turns yellow. Each excerpt keeps an optional name and can be replayed alone,
   reordered or deleted. Added excerpts are painted in yellow on the seek bar
   (blue stays the playback position), so the chosen highlights are visible at a
   glance.
2. Choose the clip resolution (original or 4K–480p, aspect ratio and orientation
   preserved, never upscaled), quality, container and whether to keep audio, plus
   an output folder (the source folder by default).
   The editor shows the original video size and a live estimate of the total
   rendered size for the current excerpts and settings, updating as the
   resolution, quality or audio options change.
3. **开始导出** renders every segment as an independent file named
   `<video>_片段01_00-00-01.000_00-00-04.500.mp4`. Each output is written to a
   temporary file,
   probed back for duration and resolution, and only then moved into place.
4. When every segment exports and verifies, the editor asks to delete the
   original video; the export settings choose **移入回收站** or
   **彻底删除（不可恢复）**, and the choice is remembered. It never deletes on a
   failed, skipped or cancelled export. Exported clips are persisted in
   `video_exports` and become catalog videos on the next scan. Network sources
   (UNC paths and mapped drives) have no Recycle Bin, so they are deleted
   permanently after an explicit warning instead of failing with a shell error.
   The completion dialog also reports the actual exported size compared with the
   source, including the saved percentage.

A short two-note chime plays when an export finishes, so a long batch can be
watched from another window. It is switched in **设置 → 打开设置… → 视频剪辑 →
导出完成时播放提示音**; cancelled exports and outright failures stay silent,
while a finished export that skipped or failed some segments still chimes. The
sound is synthesized on first use and cached under the app data folder, so the
build carries no audio assets.

Segments are stored in the `video_segments` table, so a video's highlights
survive navigation and restarts until they are exported.

With no excerpts marked, the same dialog switches to whole-video compression: the
button becomes **压缩整个视频**, the estimate covers the full duration at the
current resolution/quality/audio settings, and starting the export transcodes the
whole clip into `<video>_压缩.mp4` (verified like any other clip; the original is
deleted only after that single output verifies, using the chosen Recycle Bin or
permanent method).

## Validation status

Core unit tests cover current-folder scanning, capture dates, SQLite ratings
and states, histogram checks, JPEG sizing and size fitting, the Lightroom
request queue, video metadata parsing, clip command construction and
verification, video catalog
records, highlight segment persistence, and the segment editor's export and
deletion guards (ffmpeg encoding is mocked there; the engine tests encode real
clips with the bundled ffmpeg when it is available).
They also cover the photo edit recipe (rotation, crop, white balance),
catalog persistence, adjusted previews and exports, and the adjustment
dialog's controls.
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
  --collect-all rawpy --collect-all psd_tools --collect-all imageio_ffmpeg main.py
```

The command collects the Lightroom plug-in, the RAW libraries and the bundled
ffmpeg executable. ExifTool remains an optional external executable and must be
configured in Settings. Validate the generated `dist\LiteGallery` folder on a
clean Windows machine.
