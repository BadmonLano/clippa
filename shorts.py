"""Make a full-frame 1080x1920 (9:16) Short from a clip with ffmpeg.
Scale-to-fill then centre-crop, so there are never black bars."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import debuglog

BASE_DIR = Path(__file__).resolve().parent
SHORTS_DIR = BASE_DIR / "shorts"
SHORTS_MAX_S = 180
DEFAULT_TIMEOUT = 1800
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

VF = ("scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
      "crop=1080:1920,setsar=1")


class FFmpegMissing(Exception):
    pass


def find_ffmpeg(explicit: str | None = None) -> str | None:
    """Look in: --ffmpeg, FFMPEG env var, PATH, ./ffmpeg/, a sibling software
    folder, then the imageio-ffmpeg Python package."""
    cands = [explicit, os.environ.get("FFMPEG")]
    which = shutil.which("ffmpeg")
    cands.append(which)
    exe = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    cands += [str(BASE_DIR / "ffmpeg" / exe), str(BASE_DIR / "ffmpeg" / "bin" / exe)]
    for parent in BASE_DIR.parents:  # e.g. a shared software/ffmpeg/bin folder
        cands.append(str(parent / "software" / "ffmpeg" / "bin" / exe))
    for c in cands:
        if c and Path(c).is_file():
            return c
    try:
        import imageio_ffmpeg  # type: ignore
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and Path(p).is_file():
            return p
    except Exception as e:
        debuglog.app_debug("imageio_ffmpeg lookup skipped: %s", type(e).__name__)
    return None


def probe_duration(ffmpeg: str, src: Path) -> float | None:
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           creationflags=NO_WINDOW, timeout=60)
    except Exception as e:
        debuglog.app_debug("probe_duration failed: %s", type(e).__name__)
        return None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not m:
        return None
    h, mi, s = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(s)


def _unique_short_path(out_dir: Path, base_stem: str) -> Path:
    out = out_dir / f"{base_stem}.mp4"
    n = 2
    while out.exists():
        out = out_dir / f"{base_stem}_{n}.mp4"
        n += 1
    return out


def make_short(src: Path, start: float | None = None, length: float | None = None,
               out_dir: Path | None = None, ffmpeg: str | None = None,
               progress=None, on_proc=None, timeout: float = DEFAULT_TIMEOUT) -> Path:
    src = Path(src)
    if not src.is_file():
        raise FileNotFoundError(f"Clip not found: {src}")
    ff = find_ffmpeg(ffmpeg)
    if not ff:
        raise FFmpegMissing(
            "ffmpeg wasn't found, so I can't make the 9:16 Short. Pulling clips still works.\n"
            "Fix: install it (winget install Gyan.FFmpeg), or put ffmpeg.exe in this tool's "
            "ffmpeg\\ folder, or set the FFMPEG environment variable to its full path.")
    out_dir = out_dir or SHORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = ""
    if start:
        tag += f"_from{int(start)}s"
    if length:
        tag += f"_{int(length)}s"
    out = _unique_short_path(out_dir, f"{src.stem}{tag}_9x16")
    part = out.with_name(f"{out.stem}.{os.getpid()}.part.mp4")

    total_s: float | None = None
    if progress:
        if length and length > 0:
            total_s = float(length)
        else:
            dur = probe_duration(ff, src)
            if dur and dur > 0:
                total_s = max(0.1, dur - float(start or 0))

    cmd = [ff, "-hide_banner", "-loglevel", "error", "-y"]
    if progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if length:
        cmd += ["-t", f"{length:.3f}"]
    cmd += ["-vf", VF, "-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(part)]

    proc = None
    try:
        if not progress and not on_proc:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", creationflags=NO_WINDOW, timeout=timeout)
            rc, err_text = r.returncode, r.stderr or ""
        else:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace",
                                    creationflags=NO_WINDOW)
            if on_proc:
                on_proc(proc)
            deadline = time.monotonic() + float(timeout)
            if progress and proc.stdout:
                for line in proc.stdout:
                    if time.monotonic() > deadline:
                        proc.kill()
                        raise RuntimeError("ffmpeg timed out while rendering the Short.")
                    line = line.strip()
                    if line.startswith("out_time_us=") and total_s:
                        try:
                            us = int(line.split("=", 1)[1])
                            pct = max(0.0, min(99.0, (us / 1_000_000.0) / total_s * 100.0))
                            progress(pct)
                        except ValueError:
                            debuglog.app_debug("unparsed ffmpeg out_time_us: %s", line)
                    elif line == "progress=end":
                        progress(100.0)
            left = max(1.0, deadline - time.monotonic())
            try:
                _, err_text = proc.communicate(timeout=left)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise RuntimeError("ffmpeg timed out while rendering the Short.") from None
            rc = proc.returncode
        if rc != 0 or not part.exists() or part.stat().st_size == 0:
            raise RuntimeError("ffmpeg failed: " + err_text.strip()[-800:])
        os.replace(part, out)
        return out
    finally:
        if on_proc and proc is not None:
            on_proc(None)
        try:
            part.unlink(missing_ok=True)
        except OSError as e:
            debuglog.app_debug("couldn't remove temp Short part file: %s", type(e).__name__)
