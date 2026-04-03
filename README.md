# Image Name Change To Date

Python tool to rename photos using the capture datetime from metadata and convert to a chosen output format.

The output filename format is:

`yyyy_mm_dd_hh_mm_ss`

If multiple photos share the same second, the tool appends:

`_1`, `_2`, `_3`, ...

Examples:

- `2025_04_13_14_32_58.jpg`
- `2025_04_13_14_32_58_1.jpg`

## Features

- Reads photo capture date from metadata (EXIF/XMP/HEIF metadata)
- Converts images to `.jpg`, `.png`, or `.heic`
- Handles some iPhone "corrupt JPG" cases where the file is actually a QuickTime/Live Photo video by extracting the first frame
- GUI with:
  - Input folder picker
  - Output folder picker (default: `<input>/renamed`)
  - Output format dropdown
  - Progress bar and status updates
- CLI mode for scripting/automation

## Requirements

- Python 3.13+ (tested on Windows)
- Dependencies from `requirements.txt`

Install dependencies:

```bash
python -m pip install -r requirements.txt
```

## Run (GUI)

Start GUI (no arguments):

```bash
python photo_name_change.py
```

## Run (CLI)

Basic usage:

```bash
python photo_name_change.py <input_dir>
```

Choose output folder and format:

```bash
python photo_name_change.py <input_dir> --output-dir <output_dir> --format <jpg|png|heic>
```

Examples:

```bash
python photo_name_change.py pics --format jpg --output-dir pics/renamed
python photo_name_change.py pics --format png --output-dir pics/renamed_png
python photo_name_change.py pics --format heic --output-dir pics/renamed_heic
```

## Notes

- If metadata datetime is missing, the tool falls back to file modified time.
- Output folder must be different from input folder.
- HEIC support is provided via `pillow-heif`.
- For mislabeled video files (for example `.JPG` files that are actually QuickTime), `ffprobe`/`ffmpeg` are used when available to read date and extract a still frame.

## Files

- `photo_name_change.py` - main app (GUI + CLI)
- `requirements.txt` - Python dependencies
- `.gitignore` - excludes pictures and local cache files
