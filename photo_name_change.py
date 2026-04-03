#!/usr/bin/env python3
"""Rename photos by capture date, convert format, and optionally use a GUI."""

from __future__ import annotations

import argparse
import io
import json
import queue
import re
import shutil
import subprocess
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

try:
    from PIL import Image, ImageOps
except ImportError as exc:  # pragma: no cover - runtime dependency guard
    raise SystemExit(
        "Missing dependency: Pillow. Install with: pip install Pillow pillow-heif"
    ) from exc

try:
    from pillow_heif import open_heif, register_heif_opener
except ImportError as exc:  # pragma: no cover - runtime dependency guard
    raise SystemExit(
        "Missing dependency: pillow-heif. Install with: pip install Pillow pillow-heif"
    ) from exc

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # pragma: no cover - runtime dependency guard
    tk = None
    filedialog = None
    messagebox = None
    ttk = None


register_heif_opener()

SUPPORTED_EXTENSIONS = {
    ".heic",
    ".heif",
    ".jpg",
    ".jpeg",
    ".png",
    ".tif",
    ".tiff",
    ".bmp",
    ".webp",
}

DATE_FORMAT = "%Y_%m_%d_%H_%M_%S"
DATETIME_PATTERN = re.compile(
    r"(\d{4})[:\-](\d{2})[:\-](\d{2})[Tt\s](\d{2}):(\d{2}):(\d{2})"
)

OUTPUT_FORMAT_LABELS = [".jpg", ".png", ".heic"]


@dataclass(frozen=True)
class FormatConfig:
    extension: str
    pil_format: str
    save_kwargs: dict[str, int]


@dataclass(frozen=True)
class ProcessStats:
    converted: int
    skipped: int
    total: int


OUTPUT_FORMATS: dict[str, FormatConfig] = {
    "jpg": FormatConfig(extension=".jpg", pil_format="JPEG", save_kwargs={"quality": 95}),
    "png": FormatConfig(extension=".png", pil_format="PNG", save_kwargs={"compress_level": 6}),
    "heic": FormatConfig(extension=".heic", pil_format="HEIF", save_kwargs={"quality": 90}),
}

ProgressCallback = Callable[[int, int, str], None]
LogCallback = Callable[[str], None]


def normalize_output_format(value: str) -> str:
    normalized = value.strip().lower().lstrip(".")
    if normalized not in OUTPUT_FORMATS:
        choices = ", ".join(OUTPUT_FORMAT_LABELS)
        raise ValueError(f"Invalid output format '{value}'. Choose one of: {choices}")
    return normalized


def parse_datetime_from_text(text: str) -> datetime | None:
    match = DATETIME_PATTERN.search(text)
    if not match:
        return None

    year, month, day, hour, minute, second = (int(part) for part in match.groups())
    try:
        return datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def extract_datetime_from_image(path: Path) -> datetime | None:
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            for tag_id in (36867, 36868, 306):  # DateTimeOriginal, DateTimeDigitized, DateTime
                value = exif.get(tag_id)
                if not value:
                    continue
                parsed = parse_datetime_from_text(str(value))
                if parsed:
                    return parsed

            for info_key in ("xmp", "xml", "exif"):
                value = image.info.get(info_key)
                if not value:
                    continue
                if isinstance(value, bytes):
                    value = value.decode("utf-8", errors="ignore")
                parsed = parse_datetime_from_text(str(value))
                if parsed:
                    return parsed
    except Exception:
        return None

    return None


def extract_datetime_from_heif_metadata(path: Path) -> datetime | None:
    try:
        heif_file = open_heif(path)
    except Exception:
        return None

    for block in heif_file.metadata or []:
        raw = block.get("data")
        if not raw:
            continue
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        parsed = parse_datetime_from_text(str(raw))
        if parsed:
            return parsed

    return None


def extract_datetime_from_video_metadata(path: Path) -> datetime | None:
    if shutil.which("ffprobe") is None:
        return None

    command = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_entries",
        "format_tags:stream_tags",
        str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except Exception:
        return None

    if result.returncode != 0 or not result.stdout:
        return None

    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return parse_datetime_from_text(result.stdout)

    tag_values: list[str] = []
    format_tags = payload.get("format", {}).get("tags", {})
    for key in (
        "com.apple.quicktime.creationdate",
        "creation_time",
        "date",
    ):
        value = format_tags.get(key)
        if value:
            tag_values.append(str(value))

    for stream in payload.get("streams", []):
        tags = stream.get("tags", {})
        for key in ("creation_time", "date"):
            value = tags.get(key)
            if value:
                tag_values.append(str(value))

    for value in tag_values:
        parsed = parse_datetime_from_text(value)
        if parsed:
            return parsed

    return parse_datetime_from_text(result.stdout)


def get_capture_datetime(path: Path) -> datetime:
    dt = extract_datetime_from_image(path)
    if dt:
        return dt

    if path.suffix.lower() in {".heic", ".heif"}:
        dt = extract_datetime_from_heif_metadata(path)
        if dt:
            return dt

    dt = extract_datetime_from_video_metadata(path)
    if dt:
        return dt

    # Fallback when metadata is missing.
    return datetime.fromtimestamp(path.stat().st_mtime)


def list_input_photos(input_dir: Path) -> Iterable[Path]:
    photos = [
        path
        for path in input_dir.iterdir()
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    return sorted(photos, key=lambda item: item.name.lower())


def build_unique_output_path(stem: str, output_dir: Path, extension: str) -> Path:
    candidate = output_dir / f"{stem}{extension}"
    if not candidate.exists():
        return candidate

    extra = 1
    while True:
        candidate = output_dir / f"{stem}_{extra}{extension}"
        if not candidate.exists():
            return candidate
        extra += 1


def extract_video_frame_with_ffmpeg(path: Path) -> Image.Image | None:
    if shutil.which("ffmpeg") is None:
        return None

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(path),
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
    ]
    try:
        result = subprocess.run(command, capture_output=True, check=False)
    except Exception:
        return None

    if result.returncode != 0 or not result.stdout:
        return None

    try:
        with Image.open(io.BytesIO(result.stdout)) as frame:
            return frame.copy()
    except Exception:
        return None


def convert_image(input_path: Path, output_path: Path, output_format: str) -> None:
    format_config = OUTPUT_FORMATS[output_format]
    image: Image.Image
    exif_bytes = None

    try:
        with Image.open(input_path) as source:
            exif_bytes = source.info.get("exif")
            prepared = ImageOps.exif_transpose(source)
            image = prepared.copy()
    except Exception as image_error:
        recovered = extract_video_frame_with_ffmpeg(input_path)
        if recovered is None:
            raise image_error
        image = recovered

    if format_config.pil_format in {"JPEG", "HEIF"} and image.mode != "RGB":
        image = image.convert("RGB")

    save_kwargs = dict(format_config.save_kwargs)
    if exif_bytes:
        save_kwargs["exif"] = exif_bytes

    image.save(output_path, format=format_config.pil_format, **save_kwargs)


def process_directory(
    input_dir: Path,
    output_dir: Path,
    output_format: str = "jpg",
    progress_callback: ProgressCallback | None = None,
    log_callback: LogCallback | None = None,
) -> ProcessStats:
    output_format = normalize_output_format(output_format)
    output_config = OUTPUT_FORMATS[output_format]
    output_dir.mkdir(parents=True, exist_ok=True)

    photos = list(list_input_photos(input_dir))
    total = len(photos)
    if total == 0:
        if progress_callback:
            progress_callback(1, 1, "No supported photos found.")
        return ProcessStats(converted=0, skipped=0, total=0)

    total_steps = total * 2
    step = 0
    converted = 0
    skipped = 0
    prepared: list[tuple[Path, str]] = []

    for photo_path in photos:
        try:
            capture_dt = get_capture_datetime(photo_path)
            base_name = capture_dt.strftime(DATE_FORMAT)
            prepared.append((photo_path, base_name))
            if log_callback:
                log_callback(f"Read metadata: {photo_path.name}")
        except Exception as exc:
            skipped += 1
            if log_callback:
                log_callback(f"Skipped: {photo_path.name} ({exc})")
        finally:
            step += 1
            if progress_callback:
                progress_callback(step, total_steps, f"Reading metadata ({step}/{total})")

    duplicate_totals = Counter(base_name for _, base_name in prepared)
    duplicate_index: dict[str, int] = defaultdict(int)

    for index, (photo_path, base_name) in enumerate(prepared, start=1):
        try:
            if duplicate_totals[base_name] > 1:
                duplicate_index[base_name] += 1
                stem = f"{base_name}_{duplicate_index[base_name]}"
            else:
                stem = base_name

            output_path = build_unique_output_path(stem, output_dir, output_config.extension)
            convert_image(photo_path, output_path, output_format)
            converted += 1
            if log_callback:
                log_callback(f"Converted: {photo_path.name} -> {output_path.name}")
        except Exception as exc:
            skipped += 1
            if log_callback:
                log_callback(f"Skipped: {photo_path.name} ({exc})")
        finally:
            step += 1
            if progress_callback:
                progress_callback(
                    step,
                    total_steps,
                    f"Converting photos ({index}/{len(prepared)})",
                )

    if progress_callback:
        progress_callback(total_steps, total_steps, "Finished.")

    return ProcessStats(converted=converted, skipped=skipped, total=total)


class PhotoRenameApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Photo Name Change")
        self.root.geometry("760x260")
        self.root.minsize(700, 240)

        default_input = (Path.cwd() / "pics").resolve()
        if not default_input.exists():
            default_input = Path.cwd().resolve()

        self.input_dir_var = tk.StringVar(value=str(default_input))
        self.output_dir_var = tk.StringVar()
        self.format_var = tk.StringVar(value=".jpg")
        self.status_var = tk.StringVar(value="Ready")
        self.progress_var = tk.DoubleVar(value=0.0)

        self.event_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.worker: threading.Thread | None = None

        self._last_auto_output = ""
        self._set_default_output_for_input()
        self.input_dir_var.trace_add("write", self._on_input_changed)

        self._build_ui()

    def _build_ui(self) -> None:
        assert ttk is not None
        frame = ttk.Frame(self.root, padding=14)
        frame.grid(row=0, column=0, sticky="nsew")

        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Input folder").grid(row=0, column=0, sticky="w", pady=4)
        self.input_entry = ttk.Entry(frame, textvariable=self.input_dir_var, width=72)
        self.input_entry.grid(row=0, column=1, sticky="ew", pady=4, padx=6)
        self.input_button = ttk.Button(frame, text="Browse", command=self._browse_input)
        self.input_button.grid(row=0, column=2, sticky="ew", pady=4)

        ttk.Label(frame, text="Output folder").grid(row=1, column=0, sticky="w", pady=4)
        self.output_entry = ttk.Entry(frame, textvariable=self.output_dir_var, width=72)
        self.output_entry.grid(row=1, column=1, sticky="ew", pady=4, padx=6)
        self.output_button = ttk.Button(frame, text="Browse", command=self._browse_output)
        self.output_button.grid(row=1, column=2, sticky="ew", pady=4)

        ttk.Label(frame, text="Output format").grid(row=2, column=0, sticky="w", pady=4)
        self.format_combo = ttk.Combobox(
            frame,
            textvariable=self.format_var,
            values=OUTPUT_FORMAT_LABELS,
            width=12,
            state="readonly",
        )
        self.format_combo.grid(row=2, column=1, sticky="w", pady=4, padx=6)

        self.start_button = ttk.Button(frame, text="Start", command=self._start_processing)
        self.start_button.grid(row=2, column=2, sticky="ew", pady=4)

        self.progress_bar = ttk.Progressbar(
            frame,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            variable=self.progress_var,
        )
        self.progress_bar.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(14, 4))

        self.status_label = ttk.Label(frame, textvariable=self.status_var)
        self.status_label.grid(row=4, column=0, columnspan=3, sticky="w")

    def _set_default_output_for_input(self) -> None:
        raw_input = self.input_dir_var.get().strip()
        if not raw_input:
            return
        candidate = Path(raw_input).expanduser()
        auto_output = str((candidate / "renamed").resolve())
        self.output_dir_var.set(auto_output)
        self._last_auto_output = auto_output

    def _on_input_changed(self, *_: object) -> None:
        raw_input = self.input_dir_var.get().strip()
        if not raw_input:
            return
        candidate = Path(raw_input).expanduser()
        new_auto = str((candidate / "renamed").resolve())
        current_output = self.output_dir_var.get().strip()
        if not current_output or current_output == self._last_auto_output:
            self.output_dir_var.set(new_auto)
        self._last_auto_output = new_auto

    def _browse_input(self) -> None:
        assert filedialog is not None
        selected = filedialog.askdirectory(
            title="Choose input folder",
            initialdir=self.input_dir_var.get() or str(Path.cwd()),
        )
        if selected:
            self.input_dir_var.set(selected)

    def _browse_output(self) -> None:
        assert filedialog is not None
        selected = filedialog.askdirectory(
            title="Choose output folder",
            initialdir=self.output_dir_var.get() or self.input_dir_var.get() or str(Path.cwd()),
        )
        if selected:
            self.output_dir_var.set(selected)

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        combo_state = "readonly" if enabled else "disabled"

        self.input_entry.configure(state=state)
        self.output_entry.configure(state=state)
        self.input_button.configure(state=state)
        self.output_button.configure(state=state)
        self.start_button.configure(state=state)
        self.format_combo.configure(state=combo_state)

    def _start_processing(self) -> None:
        assert messagebox is not None
        if self.worker and self.worker.is_alive():
            return

        input_dir = Path(self.input_dir_var.get().strip()).expanduser()
        output_dir = Path(self.output_dir_var.get().strip()).expanduser()

        if not input_dir.exists() or not input_dir.is_dir():
            messagebox.showerror("Invalid Input", "Please choose a valid input folder.")
            return

        if input_dir.resolve() == output_dir.resolve():
            messagebox.showerror(
                "Invalid Output",
                "Output folder must be different from input folder.",
            )
            return

        try:
            output_format = normalize_output_format(self.format_var.get())
        except ValueError as exc:
            messagebox.showerror("Invalid Format", str(exc))
            return

        self.progress_var.set(0.0)
        self.status_var.set("Starting...")
        self._set_controls_enabled(False)

        self.worker = threading.Thread(
            target=self._run_conversion,
            args=(input_dir.resolve(), output_dir.resolve(), output_format),
            daemon=True,
        )
        self.worker.start()
        self.root.after(100, self._poll_events)

    def _run_conversion(self, input_dir: Path, output_dir: Path, output_format: str) -> None:
        try:
            stats = process_directory(
                input_dir=input_dir,
                output_dir=output_dir,
                output_format=output_format,
                progress_callback=self._queue_progress,
            )
            self.event_queue.put(("done", {"stats": stats, "output_dir": output_dir}))
        except Exception as exc:
            self.event_queue.put(("error", str(exc)))

    def _queue_progress(self, step: int, total: int, message: str) -> None:
        self.event_queue.put(("progress", {"step": step, "total": total, "message": message}))

    def _poll_events(self) -> None:
        assert messagebox is not None
        while True:
            try:
                kind, payload = self.event_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "progress":
                data = payload
                assert isinstance(data, dict)
                step = int(data["step"])
                total = max(1, int(data["total"]))
                message = str(data["message"])
                percent = (step / total) * 100
                self.progress_var.set(min(percent, 100))
                self.status_var.set(message)
            elif kind == "done":
                data = payload
                assert isinstance(data, dict)
                stats = data["stats"]
                output_dir = data["output_dir"]
                assert isinstance(stats, ProcessStats)
                assert isinstance(output_dir, Path)
                self.progress_var.set(100)
                self.status_var.set(
                    f"Done. Converted: {stats.converted}, Skipped: {stats.skipped}."
                )
                self._set_controls_enabled(True)
                messagebox.showinfo(
                    "Finished",
                    (
                        f"Converted: {stats.converted}\n"
                        f"Skipped: {stats.skipped}\n"
                        f"Output folder: {output_dir}"
                    ),
                )
                return
            elif kind == "error":
                self._set_controls_enabled(True)
                self.status_var.set("Failed.")
                messagebox.showerror("Error", str(payload))
                return

        if self.worker and self.worker.is_alive():
            self.root.after(100, self._poll_events)
        else:
            self._set_controls_enabled(True)


def run_gui() -> None:
    if tk is None or ttk is None:
        raise SystemExit("Tkinter is not available in this Python installation.")

    root = tk.Tk()
    PhotoRenameApp(root)
    root.mainloop()


def run_cli(input_dir: Path, output_dir: Path, output_format: str) -> None:
    stats = process_directory(
        input_dir=input_dir,
        output_dir=output_dir,
        output_format=output_format,
        log_callback=print,
    )

    print()
    print(
        "Done. Converted: "
        f"{stats.converted}, Skipped: {stats.skipped}, Total: {stats.total}"
    )
    print(f"Output folder: {output_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Rename photos by metadata date (yyyy_mm_dd_hh_mm_ss), convert to a chosen "
            "format, and save to an output directory."
        )
    )
    parser.add_argument(
        "input_dir",
        nargs="?",
        help="Input directory. If omitted, the GUI opens.",
    )
    parser.add_argument(
        "--output-dir",
        help="Output directory. Default: <input_dir>/renamed",
    )
    parser.add_argument(
        "--format",
        default="jpg",
        help="Output format: .jpg, .png, .heic (default: .jpg)",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Open the GUI even when input_dir is provided.",
    )
    args = parser.parse_args()

    if args.gui or not args.input_dir:
        run_gui()
        return

    input_dir = Path(args.input_dir).expanduser().resolve()
    if not input_dir.exists() or not input_dir.is_dir():
        raise SystemExit(f"Input directory not found or not a directory: {input_dir}")

    output_dir = (
        Path(args.output_dir).expanduser().resolve()
        if args.output_dir
        else (input_dir / "renamed")
    )
    if input_dir == output_dir:
        raise SystemExit("Output directory must be different from input directory.")

    output_format = normalize_output_format(args.format)
    run_cli(input_dir, output_dir, output_format)


if __name__ == "__main__":
    main()
