#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Xenon-Zones (XZN) v1.2.1
========================
A lightweight media player in classic Winamp style.

Features
--------
- Plays audio and video (via PyAV)
- Playlist with drag & drop, reordering, and .m3u / .m3u8 import/export
- 10-band Winamp-style equalizer with presets
- Audio analyzer / spectrum display
- Video window with idle card (logo shown when no video frame)
- Tag editor for audio files (via mutagen)
- Accent color theming and alpha transparency
- Animated GIF / WebP backgrounds in the hero canvas
  (playback is tied to the player: the animation runs only while
  a track is actually playing and freezes on pause/stop)
- Auto-saves playlist and settings (crash-safe)
- Gapless playback, ReplayGain volume leveling, resume on start
- Type-to-search in the playlist, mini mode (click the XZN wordmark)
- Media keys (Windows: global hotkeys, Linux: MPRIS via jeepney)
- Writes a log file (xzn.log) to the app data directory
- Plays and rips audio CDs (CD button): MP3 / OGG / FLAC / WAV, titles
  from MusicBrainz, tags + ReplayGain - no external tools needed
- Ships with a built-in sample intro track (installed on first run)

Platform notes
--------------
- Fully cross-platform (Windows, Linux, macOS)
- macOS: shared menubar across all dialogs; label-based buttons
- Optional: drag & drop needs `tkinterdnd2`; tag editing needs `mutagen`

Copyright (c) 2026 Merecete
Released under the BSD 3-Clause License. See LICENSE.txt for details.
"""
import os
import sys
import fnmatch
import io
import json
import time
import queue
import random
import re
import shutil
import struct
import threading
import traceback
from collections import deque
import numpy as np
import av
import sounddevice as sd
from PIL import Image, ImageTk, ImageDraw, ImageFilter, ImageSequence
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox


# --- Log file ------------------------------------------------------------
# Everything XZN prints (status lines, warnings, tracebacks) is mirrored
# into xzn.log in the app data directory, so problems can be diagnosed
# even in the windowed release builds, where there is no console at all.
LOG_MAX_BYTES = 1_000_000
LOG_PATH = None
_LOG_LOCK = threading.Lock()


class _LogTee:
    """File-like object: writes to the original stream (if any) and to
    the log file, prefixing each new line with a timestamp."""

    def __init__(self, stream, fh):
        self._stream = stream
        self._fh = fh
        self._line_start = True
        self.encoding = "utf-8"

    def write(self, s):
        if not s:
            return 0
        if self._stream is not None:
            try:
                self._stream.write(s)
            except Exception:
                pass
        with _LOG_LOCK:
            try:
                out = []
                for part in s.splitlines(keepends=True):
                    if self._line_start:
                        out.append(time.strftime("%Y-%m-%d %H:%M:%S  "))
                    out.append(part)
                    self._line_start = part.endswith("\n")
                self._fh.write("".join(out))
                self._fh.flush()
            except Exception:
                pass
        return len(s)

    def flush(self):
        for f in (self._stream, self._fh):
            try:
                if f is not None:
                    f.flush()
            except Exception:
                pass

    def isatty(self):
        return False


def setup_logging(log_dir):
    """Mirror stdout/stderr into <log_dir>/xzn.log. The previous log is
    kept as xzn.log.1 once the file grows beyond LOG_MAX_BYTES."""
    global LOG_PATH
    if not log_dir:
        return None
    path = os.path.join(log_dir, "xzn.log")
    try:
        if os.path.isfile(path) and os.path.getsize(path) > LOG_MAX_BYTES:
            os.replace(path, path + ".1")
        fh = open(path, "a", encoding="utf-8", errors="replace")
    except Exception as e:
        print(f"[XZN] Could not open log file '{path}': {e}")
        return None
    fh.write("\n")
    sys.stdout = _LogTee(sys.stdout, fh)
    sys.stderr = _LogTee(sys.stderr, fh)
    LOG_PATH = path
    return path


_SWALLOWED_SEEN = set()


def _log_swallowed():
    """Called from 'except Exception:' blocks that deliberately ignore an
    error. Logs it once per code location, so the UI keeps running but
    the log still shows what went wrong."""
    et, ev, tb = sys.exc_info()
    if et is None or tb is None:
        return
    code = tb.tb_frame.f_code
    key = (code.co_filename, tb.tb_lineno, et.__name__)
    if key in _SWALLOWED_SEEN or len(_SWALLOWED_SEEN) > 500:
        return
    _SWALLOWED_SEEN.add(key)
    msg = str(ev).strip().replace("\n", " ")[:200]
    print(f"[XZN] (ignored) {et.__name__}: {msg} — in {code.co_name}(), line {tb.tb_lineno}")


def open_with_system(path):
    """Open a file or folder with the platform's default application."""
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", path])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", path])
    except Exception as e:
        print(f"[XZN] Could not open '{path}': {e}")


# --- Windows: taskbar icon ----------------------------------------------
if sys.platform == "win32":
    try:
        import ctypes
    except Exception:
        ctypes = None
else:
    ctypes = None

# --- Platform detection -------------------------------------------------
IS_MAC = (sys.platform == "darwin")
IS_WINDOWS = (sys.platform == "win32")

# --- Optional: Drag & Drop ----------------------------------------------
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES  # type: ignore
    _DND_AVAILABLE = True
except Exception:
    TkinterDnD = None  # type: ignore
    DND_FILES = None   # type: ignore
    _DND_AVAILABLE = False

# --- Optional: Tag editing ----------------------------------------------
try:
    from mutagen import File as MutagenFile  # type: ignore
    _MUTAGEN_AVAILABLE = True
except Exception:
    MutagenFile = None  # type: ignore
    _MUTAGEN_AVAILABLE = False

# --- Optional: fast EQ filtering ----------------------------------------
# scipy's sosfilt runs the biquad cascade in C. Without scipy the
# equalizer falls back to the (much slower) pure-Python loop.
# scipy takes a while to load (especially on Windows, where the virus
# scanner checks each of its files), so it is loaded in the background
# while the window is being built. Until it is ready the equalizer passes
# the sound through unchanged; that is only the first moment after start.
_sosfilt = None  # type: ignore
_SCIPY_AVAILABLE = False
_scipy_ready = threading.Event()


def _load_scipy():
    global _sosfilt, _SCIPY_AVAILABLE
    try:
        from scipy.signal import sosfilt  # type: ignore
        _sosfilt = sosfilt
        _SCIPY_AVAILABLE = True
    except Exception:
        pass
    finally:
        _scipy_ready.set()


def ensure_scipy():
    """Wait until the background load of scipy has finished."""
    _scipy_ready.wait()
    return _SCIPY_AVAILABLE


threading.Thread(target=_load_scipy, name="xzn-scipy", daemon=True).start()


APP_NAME = "Xenon-Zones"
VERSION = "1.2.1"
SAMPLE_RATE = 44100
VIDEO_W, VIDEO_H = 624, 351
ANALYZER_BARS = 32
# Visualizer styles, cycled by clicking the visualizer
ANALYZER_STYLES = ["Bars", "LED", "Mirror", "Peaks", "Wave"]

SETTINGS_PATH = os.path.join(os.path.expanduser("~"), ".xzn_settings.json")

# --- Icon / resource constants ------------------------------------------
ICON_FILENAME = "xzn.ico"                 # Windows icon
LINUX_ICON_FILENAME = "xzn.png"           # Linux / macOS icon
LOGO_FILENAME = "xzn-logo.png"
INTRO_FILENAME = "XZN Intro.mp3"
TASKBAR_APP_ID = "com.merecete.xzn.mediaplayer.1"

# --- Full license text (for the Info window button) ------------------
LICENSE_TEXT = """BSD 3-Clause License

Copyright (c) 2026, Merecete

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
"""

# --- Default palette (dark bluish purple) -------------------------------
DEFAULT_PALETTE = {
    "BG":        "#14121f",
    "PANEL":     "#1e1a30",
    "RAISED":    "#332c4d",
    "SUNKEN":    "#0a0812",
    "ACCENT":    "#b28dff",
    "ACCENT_HI": "#d9c4ff",
    "ACCENT_LO": "#5a4590",
    "CYAN":      "#8fd4ff",
    "GRAY":      "#9a94b0",
    "WHITE":     "#ece9f5",
    "ERR":       "#ff8fa3",
}

PRESET_COLORS = [
    ("Purple",  "#a066ff"),
    ("Blue",    "#7fb4ff"),
    ("Green",   "#7fe0a4"),
    ("Pink",    "#ff8fd0"),
    ("Amber",   "#ffb066"),
    ("Red",     "#ff8a8a"),
    ("Turquoise", "#6fe6d8"),
    ("Black",   "#101018"),
    ("White",   "#dfe3f0"),
]

FONT_UI   = ("Helvetica", 9)
FONT_UI_B = ("Helvetica", 9, "bold")
FONT_LCD  = ("Courier New", 13, "bold")
FONT_LG   = ("Courier New", 16, "bold")
FONT_BTN  = ("Courier New", 10, "bold")
FONT_TAGLINE = ("Helvetica", 11, "italic")

# Everything FFmpeg (inside PyAV) can play. All decoders used here are
# part of FFmpeg's LGPL build; no extra libraries needed.
MEDIA_EXTS = {
    # video
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".ogv",
    ".mpg", ".mpeg", ".ts", ".m2ts", ".mts", ".m4v", ".asf", ".3gp", ".3g2",
    ".vob", ".divx", ".ogm", ".rm", ".rmvb", ".f4v", ".mxf", ".dv",
    # audio
    ".mp3", ".mp2", ".ogg", ".oga", ".opus", ".spx", ".flac", ".wav", ".w64",
    ".wma", ".aac", ".m4a", ".m4b", ".aiff", ".aif", ".aifc", ".caf", ".alac",
    ".ape", ".wv", ".tta", ".mpc", ".dsf", ".dff", ".ac3", ".eac3", ".dts",
    ".mka", ".weba", ".amr", ".au",
}

# Formats whose tags XZN can read and write (see _open_tags)
TAGGABLE_AUDIO_EXTS = {
    ".mp3", ".mp2", ".ogg", ".oga", ".opus", ".spx", ".flac", ".wav", ".aac",
    ".m4a", ".m4b", ".aiff", ".aif", ".aifc", ".ape", ".wv", ".tta", ".mpc",
    ".dsf", ".wma",
}

PLAYLIST_EXTS = {".m3u", ".m3u8", ".pls", ".xspf"}

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# --- Equalizer ----------------------------------------------------------
EQ_BANDS = [60, 170, 310, 600, 1000, 3000, 6000, 12000, 14000, 16000]
EQ_BAND_LABELS = ["60", "170", "310", "600", "1k", "3k", "6k", "12k", "14k", "16k"]
EQ_PRESETS = {
    "Flat":      [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    "Rock":      [5, 4, 2, -1, -2, 1, 3, 5, 5, 5],
    "Pop":       [-1, 2, 4, 5, 4, 1, -1, -1, 1, 2],
    "Jazz":      [4, 3, 1, 2, -1, -1, 0, 2, 3, 4],
    "Classical": [4, 3, 2, 0, 0, 0, -2, -3, -3, -4],
    "Bass":      [8, 7, 5, 2, 0, 0, 0, 0, 0, 0],
    "Treble":    [0, 0, 0, 0, 0, 2, 4, 6, 7, 8],
    "Vocal":     [-2, -1, 2, 4, 5, 4, 2, 0, -1, -2],
}


# ------------------------------------------------------------------------
def resource_path(relative_name):
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS  # type: ignore[attr-defined]
    else:
        base = SCRIPT_DIR
    return os.path.join(base, relative_name)


def get_icon_path():
    """
    Return the platform-appropriate window-icon path, or None if the
    file is missing.

    - Windows uses the classic .ico (xzn.ico).
    - Linux and macOS use a PNG (xzn.png), because Tk on those
      platforms cannot load .ico files via iconbitmap().
    """
    name = ICON_FILENAME if IS_WINDOWS else LINUX_ICON_FILENAME
    p = resource_path(name)
    return p if os.path.isfile(p) else None


def set_taskbar_app_id():
    if sys.platform != "win32" or ctypes is None:
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            TASKBAR_APP_ID
        )
    except Exception as e:
        print(f"[XZN] Taskbar App-ID set failed: {e}")


def apply_window_icon(window):
    """
    Apply the window icon in a cross-platform way.

    - Windows: iconbitmap() with the .ico (native, crisp at all sizes).
    - Linux/macOS: iconphoto() with a PNG loaded via PhotoImage, because
      Tk on those platforms does not support iconbitmap() with .ico.

    The PhotoImage reference is stored on the window object so Tk does
    not garbage-collect it (otherwise the icon silently disappears).
    """
    if window is None:
        return

    icon_path = get_icon_path()
    if not icon_path:
        return

    # --- Windows: native .ico ------------------------------------------
    if IS_WINDOWS:
        try:
            window.iconbitmap(icon_path)
            return
        except Exception as e:
            print(f"[XZN] iconbitmap failed: {e}")

    # --- Linux / macOS (and Windows fallback): PNG via iconphoto -------
    try:
        img = tk.PhotoImage(file=icon_path)
        window.tk.call("wm", "iconphoto", window._w, img)
        # Keep a reference so Tk does not GC the image.
        window._icon_photo_ref = img
    except Exception as e:
        print(f"[XZN] iconphoto failed: {e}")


# ------------------------------------------------------------------------
def _get_app_data_dir():
    """
    Return the per-user application data directory for XZN, creating
    it if necessary. This is the *durable* location where the sample
    track is materialised on first run, so it survives across launches
    (unlike the ephemeral PyInstaller _MEIPASS directory).
    """
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif IS_MAC:
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    app_dir = os.path.join(base, "Xenon-Zones")
    try:
        os.makedirs(app_dir, exist_ok=True)
    except Exception as e:
        print(f"[XZN] Could not create app data dir '{app_dir}': {e}")
        return None
    return app_dir


def ensure_sample_track():
    """
    Materialise the bundled intro MP3 into a durable per-user location.

    The bundled file lives in resource_path(INTRO_FILENAME). On first
    run we copy it to the app data directory so the playlist entry
    keeps working across restarts (PyInstaller's _MEIPASS temp dir is
    wiped between launches).

    Returns the absolute path to the durable copy, or None if the
    source file is missing or the copy failed.
    """
    src = resource_path(INTRO_FILENAME)
    if not os.path.isfile(src):
        # Not fatal: the user may have a build without the intro.
        print(f"[XZN] No bundled intro track found at '{src}'")
        return None

    app_dir = _get_app_data_dir()
    if app_dir is None:
        # Fall back to using the bundled file directly (works while
        # the process is alive, but the path may vanish on restart).
        return src

    dst = os.path.join(app_dir, INTRO_FILENAME)

    # If the destination already exists and is non-empty, keep it.
    # (We don't overwrite so the user's file, if they edited tags
    # or replaced it, stays intact.)
    try:
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            return dst
    except Exception:
        _log_swallowed()

    try:
        shutil.copy2(src, dst)
        print(f"[XZN] Sample intro installed → {dst}")
        return dst
    except Exception as e:
        print(f"[XZN] Failed to copy sample intro: {e}")
        return src


# ------------------------------------------------------------------------
def fmt_time(t):
    if t is None or t < 0:
        t = 0.0
    t = int(t)
    h, r = divmod(t, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def is_media_file(path):
    return os.path.splitext(path)[1].lower() in MEDIA_EXTS


def is_taggable_audio(path):
    return os.path.splitext(path)[1].lower() in TAGGABLE_AUDIO_EXTS


def is_playlist_file(path):
    return os.path.splitext(path)[1].lower() in PLAYLIST_EXTS


def hex_to_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))


def rgb_to_hex(rgb):
    return "#{:02x}{:02x}{:02x}".format(*[max(0, min(255, int(c))) for c in rgb])


def mix(c1, c2, t):
    r1, g1, b1 = hex_to_rgb(c1)
    r2, g2, b2 = hex_to_rgb(c2)
    return rgb_to_hex((r1 + (r2 - r1) * t,
                       g1 + (g2 - g1) * t,
                       b1 + (b2 - b1) * t))


def darken(hex_color, factor=0.7):
    r, g, b = hex_to_rgb(hex_color)
    return rgb_to_hex((r * factor, g * factor, b * factor))


def lighten(hex_color, factor=0.4):
    r, g, b = hex_to_rgb(hex_color)
    return rgb_to_hex((r + (255 - r) * factor,
                       g + (255 - g) * factor,
                       b + (255 - b) * factor))


def luminance(hex_color):
    r, g, b = hex_to_rgb(hex_color)
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0


def build_palette(accent_hex):
    base_bg = DEFAULT_PALETTE["BG"]
    base_panel = DEFAULT_PALETTE["PANEL"]
    lum = luminance(accent_hex)
    # Only near-neutral colors switch the whole look: black-ish -> dark
    # theme with white accents, white-ish -> light theme. Saturated colors
    # (a bright yellow, a deep blue ...) stay accent colors.
    import colorsys
    r, g, b = (v / 255.0 for v in hex_to_rgb(accent_hex))
    _h, light, sat = colorsys.rgb_to_hls(r, g, b)
    neutral = sat < 0.5 or light < 0.08 or light > 0.95

    is_dark = lum < 0.15 and neutral
    is_light = lum > 0.85 and neutral

    if is_dark:
        bg_base      = base_bg
        panel_base   = base_panel
        raised_base  = DEFAULT_PALETTE["RAISED"]
        sunken_base  = DEFAULT_PALETTE["SUNKEN"]
        accent       = "#e8e6f0"
        accent_hi    = "#ffffff"
        accent_lo    = "#5c2b9c"
        tint         = "#5c2b9c"
    elif is_light:
        bg_base      = "#f2f1f6"
        panel_base   = "#e8e6ef"
        raised_base  = "#dcd9e6"
        sunken_base  = "#ffffff"
        accent       = "#3a2a6b"
        accent_hi    = "#1a1240"
        accent_lo    = "#a09bd4"
        tint         = "#a09bd4"
    else:
        tint = accent_hex
        bg_base      = mix(base_bg, tint, 0.06)
        panel_base   = mix(base_panel, tint, 0.10)
        raised_base  = mix(base_panel, tint, 0.26)
        sunken_base  = darken(mix(base_bg, tint, 0.03), 0.70)
        accent       = accent_hex
        # very dark accent colors would be unreadable on the dark panels:
        # brighten them just enough, keeping the hue
        for _ in range(12):
            if luminance(accent) >= 0.28:
                break
            accent = lighten(accent, 0.15)
        accent_hi    = lighten(accent, 0.45)
        accent_lo    = darken(accent, 0.62)

    return {
        "BG":        bg_base,
        "PANEL":     panel_base,
        "RAISED":    raised_base,
        "SUNKEN":    sunken_base,
        "ACCENT":    accent,
        "ACCENT_HI": accent_hi,
        "ACCENT_LO": accent_lo,
        "CYAN":      lighten(accent, 0.55) if not is_light else "#3a5a8a",
        "GRAY":      "#9a94b0" if not is_light else "#6a6478",
        "WHITE":     "#ece9f5" if not is_light else "#1a1a2a",
        "ERR":       "#ff8fa3",
    }


def load_settings():
    defaults = {
        "accent": DEFAULT_PALETTE["ACCENT"],
        "alpha": 100,
        "background": None,
        "playlist": [],
        "eq_gains": [0.0] * len(EQ_BANDS),
        "eq_enabled": True,
        "eq_preamp": 0.0,
        "sample_offered": False,
        "track_durations": {},
        "replaygain": True,
        "viz_style": 0,
        "playlist_hidden": False,
        "custom_frame": True,
        "button_style": "Classic",
        "volume": 85,
        "balance": 50,
        "resume": None,
        "cd": {},
        "dialog_dirs": {},
        "radio_stations": [dict(s) for s in DEFAULT_STATIONS],
    }
    try:
        if os.path.isfile(SETTINGS_PATH):
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return defaults
            accent = data.get("accent")
            if isinstance(accent, str) and accent.startswith("#"):
                defaults["accent"] = accent
            alpha = data.get("alpha")
            if isinstance(alpha, (int, float)) and 70 <= alpha <= 100:
                defaults["alpha"] = int(alpha)
            bg = data.get("background")
            if isinstance(bg, str) and bg:
                defaults["background"] = bg
            pl = data.get("playlist")
            if isinstance(pl, list):
                defaults["playlist"] = [p for p in pl if isinstance(p, str) and os.path.isfile(p)]
            eq = data.get("eq_gains")
            if isinstance(eq, list) and len(eq) == len(EQ_BANDS):
                defaults["eq_gains"] = [float(max(-12.0, min(12.0, x))) for x in eq]
            eq_en = data.get("eq_enabled")
            if isinstance(eq_en, bool):
                defaults["eq_enabled"] = eq_en
            pre = data.get("eq_preamp")
            if isinstance(pre, (int, float)):
                defaults["eq_preamp"] = float(max(-12.0, min(12.0, pre)))
            so = data.get("sample_offered")
            if isinstance(so, bool):
                defaults["sample_offered"] = so
            td = data.get("track_durations")
            if isinstance(td, dict):
                cleaned = {}
                for k, v in td.items():
                    if isinstance(k, str) and isinstance(v, (int, float)) and v > 0:
                        cleaned[k] = float(v)
                defaults["track_durations"] = cleaned
            rg = data.get("replaygain")
            if isinstance(rg, bool):
                defaults["replaygain"] = rg
            vs = data.get("viz_style")
            if isinstance(vs, int) and vs >= 0:
                defaults["viz_style"] = vs
            ph = data.get("playlist_hidden")
            if isinstance(ph, bool):
                defaults["playlist_hidden"] = ph
            cf = data.get("custom_frame")
            if isinstance(cf, bool):
                defaults["custom_frame"] = cf
            if data.get("button_style") in BUTTON_STYLES:
                defaults["button_style"] = data["button_style"]
            for key in ("volume", "balance"):
                v = data.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    defaults[key] = int(max(0, min(100, round(v))))
            cd = data.get("cd")
            if isinstance(cd, dict):
                defaults["cd"] = cd
            rs = data.get("radio_stations")
            if isinstance(rs, list):
                defaults["radio_stations"] = [
                    {"name": s["name"], "url": s["url"]} for s in rs
                    if isinstance(s, dict) and isinstance(s.get("name"), str)
                    and is_stream_url(s.get("url"))]
            dd = data.get("dialog_dirs")
            if isinstance(dd, dict):
                defaults["dialog_dirs"] = {k: v for k, v in dd.items()
                                           if isinstance(k, str) and isinstance(v, str)}
            res = data.get("resume")
            if isinstance(res, dict) and isinstance(res.get("path"), str) \
                    and isinstance(res.get("pos"), (int, float)):
                defaults["resume"] = {"path": res["path"], "pos": max(0.0, float(res["pos"]))}
    except Exception as e:
        print(f"[XZN] Failed to load settings: {e}")
    return defaults


def save_settings(state):
    try:
        payload = {
            "accent": state.get("accent") or DEFAULT_PALETTE["ACCENT"],
            "alpha": int(state.get("alpha") or 100),
            "background": state.get("background"),
            "playlist": list(state.get("playlist") or []),
            "eq_gains": list(state.get("eq_gains") or [0.0] * len(EQ_BANDS)),
            "eq_enabled": bool(state.get("eq_enabled", True)),
            "eq_preamp": float(state.get("eq_preamp") or 0.0),
            "sample_offered": bool(state.get("sample_offered", False)),
            "track_durations": dict(state.get("track_durations") or {}),
            "replaygain": bool(state.get("replaygain", True)),
            "viz_style": int(state.get("viz_style", 0)),
            "playlist_hidden": bool(state.get("playlist_hidden", False)),
            "volume": int(state.get("volume", 85)),
            "balance": int(state.get("balance", 50)),
            "custom_frame": bool(state.get("custom_frame", True)),
            "button_style": state.get("button_style", "Classic"),
            "resume": state.get("resume"),
            "cd": dict(state.get("cd") or {}),
            "dialog_dirs": dict(state.get("dialog_dirs") or {}),
            "radio_stations": list(state["radio_stations"]) if isinstance(state.get("radio_stations"), list)
                              else [dict(s) for s in DEFAULT_STATIONS],
        }
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except Exception as e:
        print(f"[XZN] Failed to save settings: {e}")


def clear_settings():
    try:
        if os.path.isfile(SETTINGS_PATH):
            os.remove(SETTINGS_PATH)
            print(f"[XZN] Settings deleted: {SETTINGS_PATH}")
    except Exception as e:
        print(f"[XZN] Failed to delete settings: {e}")


def _make_gradient_bg(w, h, palette):
    top = np.array(hex_to_rgb(mix(palette["BG"], palette["ACCENT"], 0.15)), dtype=np.float32)
    bot = np.array(hex_to_rgb(darken(palette["BG"], 0.6)), dtype=np.float32)
    y = np.linspace(0, 1, h, dtype=np.float32)[:, None, None]
    grad = (top[None, None, :] * (1 - y) + bot[None, None, :] * y)
    arr = np.repeat(grad, w, axis=1).astype(np.uint8)
    img = Image.fromarray(arr, mode="RGB")

    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(glow)
    cx, cy, r = int(w * 0.78), int(h * 0.18), int(min(w, h) * 0.55)
    acc = hex_to_rgb(palette["ACCENT"])
    d.ellipse((cx - r, cy - r, cx + r, cy + r),
              fill=(acc[0] // 2, acc[1] // 2, acc[2] // 2, 100))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(4, min(w, h) // 6)))

    glow2 = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d2 = ImageDraw.Draw(glow2)
    cx2, cy2, r2 = int(w * 0.18), int(h * 0.85), int(min(w, h) * 0.5)
    d2.ellipse((cx2 - r2, cy2 - r2, cx2 + r2, cy2 + r2),
               fill=(acc[0] // 3, acc[1] // 3, acc[2] // 3, 80))
    glow2 = glow2.filter(ImageFilter.GaussianBlur(radius=max(4, min(w, h) // 6)))

    img = img.convert("RGBA")
    img = Image.alpha_composite(img, glow)
    img = Image.alpha_composite(img, glow2)
    return img.convert("RGB")


def _prepare_rgb_frame(pil_frame, palette):
    """
    Convert any PIL image (static or animation frame) to flat RGB.

    GIF / PNG transparency is composited over the PANEL color, so
    transparent regions blend seamlessly into the hero canvas.
    """
    if pil_frame.mode == "RGB":
        return pil_frame
    if pil_frame.mode in ("RGBA", "LA", "P"):
        rgba = pil_frame.convert("RGBA")
        bg = Image.new("RGB", rgba.size, hex_to_rgb(palette["PANEL"]))
        bg.paste(rgba, (0, 0), rgba)
        return bg
    return pil_frame.convert("RGB")


def _process_bg_frame(img_rgb, w, h, palette):
    """
    Resize (cover), center-crop, and apply the hero fade to a single
    background frame. Returns a PIL.Image sized exactly (w, h).
    """
    iw, ih = img_rgb.size
    if iw <= 0 or ih <= 0:
        return Image.new("RGB", (w, h), hex_to_rgb(palette["PANEL"]))
    scale = max(w / iw, h / ih)
    nw = max(2, int(iw * scale))
    nh = max(2, int(ih * scale))
    img = img_rgb.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - w) // 2
    top_ = (nh - h) // 2
    img = img.crop((left, top_, left + w, top_ + h))
    return _apply_hero_fade(img, palette)


def load_background_frames(w, h, palette, custom_path=None):
    """
    Load a background image (static PNG/JPG/BMP or animated GIF/WebP)
    and return (frames, durations, is_animated).

    - frames      : list of PIL.Image (RGB, sized to w×h, fade applied)
    - durations   : list of per-frame durations in ms (only for animated)
    - is_animated : True if this file has more than one frame
    """
    candidates = []

    if custom_path:
        candidates.append(custom_path)

    for name in ("bg.png", "bg.jpg", "bg.jpeg", "bg.gif", "bg.webp",
                 "background.png", "background.jpg", "background.gif",
                 "background.webp"):
        # Bundled / source location (via sys._MEIPASS when frozen)
        candidates.append(resource_path(name))
        # Working directory, so users can drop a bg next to the exe
        candidates.append(os.path.join(os.getcwd(), name))
        # Original script dir (works when running from source)
        candidates.append(os.path.join(SCRIPT_DIR, name))

    seen = set()
    for p in candidates:
        if not p or p in seen:
            continue
        seen.add(p)
        if os.path.isfile(p):
            try:
                return _load_bg_file(p, w, h, palette)
            except Exception as e:
                print(f"[XZN] Failed to load BG ({p}): {e}")

    return ([_make_gradient_bg(w, h, palette)], [0], False)


def find_background_file(custom_path=None):
    """Path of the background image that would be used, or None."""
    names = ("bg.png", "bg.jpg", "bg.jpeg", "bg.gif", "bg.webp",
             "background.png", "background.jpg", "background.gif", "background.webp")
    candidates = [custom_path] if custom_path else []
    for name in names:
        candidates += [resource_path(name), os.path.join(os.getcwd(), name),
                       os.path.join(SCRIPT_DIR, name)]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def load_background_preview(path, w, h, palette):
    """Fast first look at a background: (first frame, is_animated).

    Only the first frame is decoded, so even a big animated GIF shows up
    at once; the other frames are loaded in the background."""
    with Image.open(path) as im:
        animated = (os.path.splitext(path)[1].lower() in (".gif", ".webp")
                    and getattr(im, "n_frames", 1) > 1)
        return _process_bg_frame(_prepare_rgb_frame(im, palette), w, h, palette), animated


def _load_bg_file(path, w, h, palette, cancelled=None):
    """Load one background file; returns (frames, durations, animated)."""
    ext = os.path.splitext(path)[1].lower()

    # Animated formats: extract all frames via ImageSequence so that
    # GIF disposal methods are handled correctly by PIL.
    if ext in (".gif", ".webp"):
        try:
            im = Image.open(path)
            n_frames = getattr(im, "n_frames", 1)
            if n_frames > 1:
                frames = []
                durations = []
                for frame in ImageSequence.Iterator(im):
                    if cancelled is not None and cancelled():
                        return None          # window size changed meanwhile
                    # Read the per-frame duration BEFORE moving on.
                    try:
                        dur = frame.info.get("duration", 100)
                        if not isinstance(dur, (int, float)) or dur <= 0:
                            dur = 100
                    except Exception:
                        dur = 100

                    rgb = _prepare_rgb_frame(frame, palette)
                    frames.append(_process_bg_frame(rgb, w, h, palette))
                    durations.append(int(dur))

                print(f"[XZN] Loaded animated BG: {path} "
                      f"({n_frames} frame(s))")
                return (frames, durations, True)
        except Exception as e:
            print(f"[XZN] Animated BG load failed ({path}): {e}")
            # Fall through to static handling

    # Static
    img = Image.open(path)
    rgb = _prepare_rgb_frame(img, palette)
    processed = _process_bg_frame(rgb, w, h, palette)
    print(f"[XZN] Loaded background: {path}")
    return ([processed], [0], False)


def load_background(w, h, palette, custom_path=None):
    """Backward-compatible helper: returns the first frame only."""
    frames, _durations, _animated = load_background_frames(
        w, h, palette, custom_path
    )
    return frames[0]


def _apply_hero_fade(img, palette):
    """
    Softly darken the bottom of the hero image.
    Replaces the Tk stipple rectangle, which does not work on macOS.
    """
    w, h = img.size
    fade_height = min(90, max(40, h // 3))

    is_light_theme = luminance(palette["BG"]) > 0.5
    if is_light_theme:
        fade_rgb = (255, 255, 255)
    else:
        fade_rgb = hex_to_rgb(palette["SUNKEN"])

    fade = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(fade)
    for y in range(fade_height):
        t = y / max(1, fade_height - 1)
        alpha = int(180 * (t ** 1.6))
        y_actual = h - fade_height + y
        draw.line([(0, y_actual), (w, y_actual)],
                  fill=fade_rgb + (alpha,))

    img_rgba = img.convert("RGBA")
    return Image.alpha_composite(img_rgba, fade).convert("RGB")


# ------------------------------------------------------------------------
# Button styles (chosen in the Color Scheme window)
# ------------------------------------------------------------------------
# Classic - slightly raised 3D buttons (the original look)
# Flat    - plain surfaces without edges
# Outline - dark buttons with a thin line in the accent color
# All three have the same outer size, so the layout never shifts.
BUTTON_STYLES = ("Classic", "Flat", "Outline")
BUTTON_STYLE = "Classic"


def button_bg(palette, bg=None, style=None):
    """Background of a button in the current style."""
    style = style or BUTTON_STYLE
    if style == "Outline" and bg in (None, palette["RAISED"]):
        return palette["PANEL"]
    return bg or palette["RAISED"]


def register_button(w, palette, bg=None):
    """Remember how a button was made, so a new style can be applied to
    it later (restyle_buttons). Hover reads the current colors."""
    w._xzn_btn = True
    w._xzn_explicit_bg = bg
    w._xzn_bg = button_bg(palette, bg)
    w.bind("<Enter>", lambda e: w.config(bg=lighten(w._xzn_bg, 0.15)), add="+")
    w.bind("<Leave>", lambda e: w.config(bg=w._xzn_bg), add="+")
    style_button(w, palette)


# Set by the app: new XZN windows get the own title row (Linux, Windows)
OWN_FRAMES = False


class XToplevel(tk.Toplevel):
    """Window of XZN (Info, CD, EQ, Video, ...). It stays hidden while it
    is being built and appears only once, complete: with its title row,
    without the system frame (XZN's own title bars) and at its final
    place. Otherwise it would show up at a default spot, jump to the
    middle, grow by the title row and lose its frame, all visibly."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._xzn_pending = True            # not shown yet
        self._xzn_place = None              # (x, y, w, h) asked for while hidden
        tk.Toplevel.withdraw(self)
        if OWN_FRAMES and not IS_MAC:
            try:
                if IS_WINDOWS:
                    self.overrideredirect(True)
                else:
                    self.update_idletasks()  # creates the window, still hidden
                    _x11_set_decorations(self, False)
            except Exception as e:
                print(f"[XZN] Window frame (new window): {e}")
        # Runs once the code that opens the window has finished.
        self.after(0, self._xzn_reveal)
        # A window without the system frame does not get the keyboard by
        # itself (Windows): take it on every click, so typing into a text
        # field (radio station, file name, tags ...) works.
        self.bind("<ButtonPress>", self._xzn_take_focus, add="+")

    def _xzn_take_focus(self, event=None):
        if not OWN_FRAMES or IS_MAC:
            return
        try:
            w = getattr(event, "widget", None)
            typing = w is not None and _wclass(w) in ("Entry", "Text", "Spinbox")
            if typing or self.focus_get() is None:
                self.focus_force()          # this window becomes the active one
            if typing:
                w.focus_set()               # and the clicked field gets the keys
        except Exception:
            _log_swallowed()

    def _xzn_win_fix(self):
        """Windows: frameless, but a normal window owned by its XZN window."""
        if not (IS_WINDOWS and OWN_FRAMES):
            return
        try:
            if self.winfo_exists() and self.overrideredirect():
                self.update_idletasks()
                _win_owned_window(self, self.master.winfo_toplevel() if self.master else None)
        except Exception as e:
            print(f"[XZN] Window owner: {e}")

    def overrideredirect(self, flag=None):
        result = tk.Toplevel.wm_overrideredirect(self, flag)
        # Tk builds a new window when this changes on a shown window
        # (video fullscreen and back): make it a normal one again.
        if flag and IS_WINDOWS and not getattr(self, "_xzn_pending", True):
            self.after(30, self._xzn_win_fix)
        return result

    wm_overrideredirect = overrideredirect

    def withdraw(self):
        self._xzn_pending = False           # the window keeps itself hidden
        return tk.Toplevel.withdraw(self)

    def deiconify(self):
        self._xzn_pending = False
        return tk.Toplevel.deiconify(self)

    def geometry(self, spec=None):
        if spec and self._xzn_pending:
            m = re.fullmatch(r"\+(-?\d+)\+(-?\d+)", str(spec))
            if m:
                try:
                    self._xzn_place = (int(m.group(1)), int(m.group(2)),
                                       self.winfo_reqwidth(), self.winfo_reqheight())
                except Exception:
                    self._xzn_place = None
        return tk.Toplevel.geometry(self, spec)

    wm_geometry = geometry

    def _xzn_reveal(self):
        try:
            if not self._xzn_pending or not self.winfo_exists():
                return
            self._xzn_pending = False
            self.update_idletasks()
            if self._xzn_place:
                # The window was centered before it got its title row:
                # keep it centered at its final size.
                x, y, w0, h0 = self._xzn_place
                dw = self.winfo_reqwidth() - w0
                dh = self.winfo_reqheight() - h0
                tk.Toplevel.geometry(self, f"+{max(0, x - dw // 2)}+{max(0, y - dh // 2)}")
            tk.Toplevel.deiconify(self)
            if OWN_FRAMES and IS_WINDOWS:
                self._xzn_win_fix()
                self.lift()
                self.focus_force()          # frameless windows get no focus by themselves
        except Exception as e:
            print(f"[XZN] Showing window: {e}")


def xzn_entry(parent, palette, textvariable=None, width=40):
    """Text field in XZN's look (as in the tag editor): a sunken dark
    field without a frame. Returns (outer_frame, entry)."""
    p = palette
    wrap = tk.Frame(parent, bg=p["SUNKEN"], bd=0, highlightthickness=0)
    entry = tk.Entry(wrap, width=width, textvariable=textvariable,
                     bg=p["SUNKEN"], fg=p["WHITE"], insertbackground=p["WHITE"],
                     relief="flat", bd=0, highlightthickness=0, font=FONT_UI)
    entry.pack(padx=6, pady=3, fill="x", expand=True)
    entry.bind("<<Paste>>", _entry_paste)
    entry.bind("<Button-3>", lambda e, pal=p: _entry_menu(e, pal))
    if IS_MAC:
        entry.bind("<Button-2>", lambda e, pal=p: _entry_menu(e, pal))
    return wrap, entry


def clean_pasted(text):
    """Copied text for a one-line field: line breaks, tabs and spaces
    at the ends (common when copying from a web page or an editor)
    removed, so the field shows exactly what will be used."""
    return " ".join(str(text or "").split())


def _entry_paste(event):
    e = event.widget
    try:
        text = clean_pasted(e.clipboard_get())
    except Exception:
        return "break"                  # nothing (or no text) to paste
    try:
        if e.selection_present():
            e.delete("sel.first", "sel.last")
    except Exception:
        pass
    try:
        e.insert("insert", text)
        e.xview(e.index("insert"))      # keep the cursor in view
    except Exception:
        _log_swallowed()
    return "break"


def _entry_menu(event, palette):
    """Right-click in a text field: cut / copy / paste / select all."""
    e = event.widget
    p = palette
    try:
        e.focus_force()
    except Exception:
        pass
    m = tk.Menu(e, tearoff=0, bg=p["PANEL"], fg=p["WHITE"], activebackground=p["ACCENT"],
                activeforeground=p["WHITE"], bd=1, relief="flat", font=FONT_UI)
    has_sel = False
    try:
        has_sel = e.selection_present()
    except Exception:
        pass
    def back():
        """The keyboard goes back to the field when the menu closes, however
        it closes (an item, a click elsewhere, Esc)."""
        try:
            if e.winfo_exists():
                e.focus_force()
        except Exception:
            pass

    def do(action):
        def run():
            back()
            action()
        return run
    m.add_command(label="Cut", state="normal" if has_sel else "disabled",
                  command=do(lambda: e.event_generate("<<Cut>>")))
    m.add_command(label="Copy", state="normal" if has_sel else "disabled",
                  command=do(lambda: e.event_generate("<<Copy>>")))
    m.add_command(label="Paste", command=do(lambda: e.event_generate("<<Paste>>")))
    m.add_separator()
    m.add_command(label="Select all",
                  command=do(lambda: (e.selection_range(0, "end"), e.icursor("end"))))
    m.bind("<Unmap>", lambda ev: e.after(10, back))
    try:
        m.tk_popup(event.x_root, event.y_root)
    finally:
        m.grab_release()
    return "break"


def _wclass(w):
    """Tk class of a widget ("Button", "Canvas", "Toplevel", ...)."""
    try:
        return str(w.winfo_class())
    except Exception:
        return ""


_COLOR_OPTIONS = ("bg", "fg", "activebackground", "activeforeground", "highlightbackground",
                  "highlightcolor", "selectbackground", "selectforeground", "insertbackground",
                  "troughcolor", "disabledforeground", "selectcolor", "readonlybackground")


def recolor_tree(top, old, new):
    """New color scheme for a window that stays open: every color of the
    old palette is replaced by the same color of the new one - widgets,
    canvas drawings and the drop-down lists (FlatOptionMenu)."""
    swap = {}
    for key, value in old.items():
        if isinstance(value, str) and value.startswith("#") and isinstance(new.get(key), str):
            swap.setdefault(value.lower(), new[key])
    stack = [top]
    while stack:
        w = stack.pop()
        try:
            stack.extend(w.winfo_children())
        except Exception:
            continue
        for opt in _COLOR_OPTIONS:
            try:
                v = str(w.cget(opt)).lower()
            except Exception:
                continue
            if v in swap:
                try:
                    w.config(**{opt: swap[v]})
                except Exception:
                    pass
        if _wclass(w) == "Canvas":
            try:
                for item in w.find_all():
                    for opt in ("fill", "outline"):
                        try:
                            v = str(w.itemcget(item, opt)).lower()
                        except Exception:
                            continue
                        if v in swap:
                            w.itemconfig(item, **{opt: swap[v]})
            except Exception:
                _log_swallowed()
        menu = getattr(w, "_xzn_menu", None)
        if menu is not None:
            menu.palette = new
        if getattr(w, "_xzn_palette", None) is not None:
            w._xzn_palette = new
    restyle_buttons(top, new)


def restyle_buttons(top, palette):
    """Apply the current button style to every registered button in a
    window and everything inside it (open tool windows included)."""
    stack = [top]
    while stack:
        w = stack.pop()
        try:
            stack.extend(w.winfo_children())
        except Exception:
            continue
        if not getattr(w, "_xzn_btn", False):
            continue
        try:
            w._xzn_bg = button_bg(palette, w._xzn_explicit_bg)
            kw = {"bg": w._xzn_bg}
            if _wclass(w) == "Button":
                kw["activebackground"] = lighten(w._xzn_bg, 0.15)
            w.config(**kw)
            style_button(w, palette, active=getattr(w, "_xzn_active", False))
        except Exception:
            _log_swallowed()


def style_button(w, palette, active=False, style=None):
    """Give a button the edge of the current style. active = switched on
    (REP, EQ on, shuffle ...): sunken (Classic) or an accent line."""
    style = style or BUTTON_STYLE
    w._xzn_active = active
    w._xzn_palette = palette
    if style == "Classic":
        w.config(relief="sunken" if active else "raised", bd=1, highlightthickness=0)
        return
    try:
        calm = w.master.cget("bg")      # invisible: same color as behind
    except Exception:
        calm = palette["PANEL"]
    if style == "Flat":
        ring = palette["ACCENT_LO"] if active else calm
    elif getattr(w, "_xzn_ring", False):
        ring = palette["ACCENT"] if active else palette["ACCENT_LO"]
    else:
        # Outline: plain text on the panel, no box (as Windows shows it);
        # only the small title buttons keep their fine line.
        ring = palette["ACCENT_LO"] if active else calm
    w.config(relief="flat", bd=0, highlightthickness=1,
             highlightbackground=ring, highlightcolor=ring)
    if style == "Outline" and not getattr(w, "_xzn_glow", False):
        w._xzn_glow = True               # the line lights up under the mouse

        def glow(on):
            if BUTTON_STYLE != "Outline" or getattr(w, "_xzn_own_style", None):
                return
            if not getattr(w, "_xzn_ring", False):
                return                  # no line, so nothing to light up
            pal = getattr(w, "_xzn_palette", palette)
            c = pal["ACCENT"] if (on or w._xzn_active) else pal["ACCENT_LO"]
            w.config(highlightbackground=c, highlightcolor=c)
        w.bind("<Enter>", lambda e: glow(True), add="+")
        w.bind("<Leave>", lambda e: glow(False), add="+")


def make_flat_button(parent, text, cmd, palette, width=None,
                     bg=None, fg=None, font=None, padx=14, pady=4):
    """
    Cross-platform button that respects bg/fg on macOS too.
    """
    bg_color = button_bg(palette, bg)
    fg_color = fg if fg is not None else palette["WHITE"]
    font_use = font if font is not None else FONT_UI_B

    if IS_MAC or not IS_WINDOWS:
        lbl = tk.Label(parent, text=text, bg=bg_color, fg=fg_color,
                       font=font_use, padx=padx, pady=pady,
                       relief="raised", bd=1, cursor="hand2")
        lbl.bind("<Button-1>", lambda e: cmd())
        register_button(lbl, palette, bg)
        return lbl
    else:
        kw = dict(text=text, command=cmd, bg=bg_color, fg=fg_color,
                  activebackground=lighten(bg_color, 0.15),
                  activeforeground=fg_color,
                  relief="raised", bd=1, font=font_use,
                  padx=padx, pady=pady, takefocus=0)
        if width is not None:
            kw["width"] = width
        b = tk.Button(parent, **kw)
        register_button(b, palette, bg)
        return b


# ------------------------------------------------------------------------
# M3U parsing / writing helpers
# ------------------------------------------------------------------------
def write_m3u(path, playlist):
    with open(path, "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")
        for p in playlist:
            f.write(p + "\n")


def _playlist_entries(path):
    """Raw entries of a playlist file: M3U/M3U8, PLS or XSPF."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".xspf":
        import xml.etree.ElementTree as ET
        from urllib.parse import unquote, urlparse
        from urllib.request import url2pathname
        out = []
        for el in ET.parse(path).getroot().iter():
            if el.tag.rsplit("}", 1)[-1] != "location" or not el.text:
                continue
            loc = el.text.strip()
            u = urlparse(loc)
            if u.scheme == "file":
                out.append(url2pathname(unquote(u.path)) if not u.netloc
                           else "//" + u.netloc + unquote(u.path))
            elif not u.scheme or len(u.scheme) == 1:       # plain / Windows path
                out.append(unquote(loc))
        return out
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        lines = [raw.strip() for raw in f]
    if ext == ".pls":
        # [playlist] / File1=path / Title1=... / NumberOfEntries=...
        return [ln.split("=", 1)[1].strip() for ln in lines
                if ln.lower().startswith("file") and "=" in ln
                and ln.split("=", 1)[0][4:].isdigit()]
    return [ln for ln in lines if ln and not ln.startswith("#")]


def read_m3u(path):
    """Read a playlist (M3U/M3U8, PLS or XSPF). Only existing local files
    are taken; web addresses and missing files are skipped.
    Returns (paths, number_skipped)."""
    base_dir = os.path.dirname(os.path.abspath(path))
    out = []
    missing = 0
    try:
        entries = _playlist_entries(path)
    except Exception as e:
        print(f"[XZN] Failed to read playlist '{path}': {e}")
        return [], 0
    for entry in entries:
        if "://" in entry:
            missing += 1
            continue
        p = entry.replace("\\", os.sep).replace("/", os.sep)
        if not os.path.isabs(p):
            p = os.path.join(base_dir, p)
        p = os.path.normpath(p)
        if os.path.isfile(p):
            out.append(p)
        else:
            missing += 1
    if missing:
        print(f"[XZN] Playlist import: {missing} entry(s) not found and skipped")
    return out, missing


# ------------------------------------------------------------------------
# Tag reading / writing (mutagen)
# ------------------------------------------------------------------------
# mutagen stores tags differently per format family. XZN uses one set of
# simple names (title, artist, ...) and translates them here:
#   easy  - MP3/MP2/TTA (EasyID3), M4A/M4B (EasyMP4), OGG/Opus/Speex/FLAC
#           (Vorbis comments): the simple names work directly
#   id3   - WAV, AIFF, DSF, and raw AAC (ADTS) files: ID3 frames
#   ape   - WavPack, Musepack, Monkey's Audio: APEv2 items
#   asf   - WMA: Windows Media attributes
TAG_FIELDS = ("title", "artist", "album", "genre", "date", "tracknumber")

_ID3_FRAMES = {"title": "TIT2", "artist": "TPE1", "album": "TALB", "albumartist": "TPE2",
               "genre": "TCON", "date": "TDRC", "tracknumber": "TRCK", "discnumber": "TPOS"}
_APE_KEYS = {"title": "Title", "artist": "Artist", "album": "Album", "albumartist": "Album Artist",
             "genre": "Genre", "date": "Year", "tracknumber": "Track", "discnumber": "Disc"}
_ASF_KEYS = {"title": "Title", "artist": "Author", "album": "WM/AlbumTitle",
             "albumartist": "WM/AlbumArtist", "genre": "WM/Genre", "date": "WM/Year",
             "tracknumber": "WM/TrackNumber", "discnumber": "WM/PartOfSet"}
_RG_KEYS = ("replaygain_track_gain", "replaygain_track_peak",
            "replaygain_album_gain", "replaygain_album_peak")


class _RawID3:
    """ID3 tag on a file mutagen has no tag support for (raw AAC)."""

    def __init__(self, path):
        from mutagen.id3 import ID3, ID3NoHeaderError
        self.path = path
        try:
            self.tags = ID3(path)
        except ID3NoHeaderError:
            self.tags = ID3()

    def save(self, **kw):
        self.tags.save(self.path, **kw)


def _save_tags(audio, kind):
    """Save; ID3 tags as version 2.3, which Windows Explorer shows too."""
    from mutagen.easyid3 import EasyID3
    if kind == "id3" or isinstance(audio.tags, EasyID3):
        try:
            audio.save(v2_version=3)
            return
        except TypeError:
            pass
    audio.save()


def _open_tags(path):
    """Open a file for tag access: (audio, kind) or (None, None)."""
    if not _MUTAGEN_AVAILABLE or MutagenFile is None:
        return None, None
    from mutagen.id3 import ID3
    from mutagen.apev2 import APEv2
    from mutagen.asf import ASFTags
    from mutagen.easymp4 import EasyMP4Tags
    from mutagen.easyid3 import EasyID3
    for key in _RG_KEYS:
        # ReplayGain as the TXXX frames / freeform atoms other players read
        # (EasyID3's own replaygain keys would write RVA2 frames instead)
        if not getattr(EasyID3, "_xzn_rg", False):
            EasyID3.RegisterTXXXKey(key, key.upper())
        if key not in EasyMP4Tags.Get:
            EasyMP4Tags.RegisterFreeformKey(key, key)
    EasyID3._xzn_rg = True
    raw_aac = os.path.splitext(path)[1].lower() == ".aac"
    try:
        audio = MutagenFile(path, easy=True)
    except Exception:
        if not raw_aac:          # an ID3 tag in front of AAC confuses detection
            raise
        audio = None
    if audio is not None and audio.tags is None:
        try:
            audio.add_tags()
        except Exception:
            audio = None if raw_aac else audio
    if audio is None or audio.tags is None:
        if raw_aac:
            return _RawID3(path), "id3"
        return None, None
    tags = audio.tags
    if isinstance(tags, ID3):
        return audio, "id3"
    if isinstance(tags, APEv2):
        return audio, "ape"
    if isinstance(tags, ASFTags):
        return audio, "asf"
    return audio, "easy"


def _get_tag(audio, kind, key):
    t = audio.tags
    try:
        if kind == "easy":
            v = t.get(key)
        elif kind == "id3":
            if key.startswith("replaygain_"):
                v = t.get("TXXX:" + key.upper()) or t.get("TXXX:" + key)
            else:
                v = t.get(_ID3_FRAMES.get(key, ""))
        elif kind == "ape":
            v = t.get(_APE_KEYS.get(key, key))
        else:
            v = t.get(_ASF_KEYS.get(key, key))
            if v:
                v = [getattr(x, "value", x) for x in v]
        if v is None:
            return ""
        if hasattr(v, "text"):
            v = v.text
        if isinstance(v, (list, tuple)):
            v = v[0] if v else ""
        return str(v).strip()
    except Exception:
        return ""


def _set_tag(audio, kind, key, value):
    """Set one tag; an empty value removes it."""
    t = audio.tags
    if kind == "easy":
        if value:
            t[key] = [value]
        elif key in t:
            del t[key]
        return
    if kind == "id3":
        from mutagen.id3 import Frames, TXXX
        if key.startswith("replaygain_"):
            fid = "TXXX:" + key.upper()
            frame = TXXX(encoding=3, desc=key.upper(), text=[value]) if value else None
        else:
            fid = _ID3_FRAMES[key]
            frame = Frames[fid](encoding=3, text=[value]) if value else None
        t.delall(fid)
        if frame is not None:
            t.add(frame)
        return
    name = (_APE_KEYS if kind == "ape" else _ASF_KEYS).get(key, key)
    if value:
        t[name] = value if kind == "ape" else [value]
    elif name in t:
        del t[name]


def read_tags(path):
    """
    Read the most common audio tags from a file.
    Returns a dict with keys: title, artist, album, genre, date, tracknumber.
    Missing values are empty strings.
    """
    result = {k: "" for k in TAG_FIELDS}
    try:
        audio, kind = _open_tags(path)
        if audio is not None:
            for key in TAG_FIELDS:
                result[key] = _get_tag(audio, kind, key)
    except Exception as e:
        print(f"[XZN] Failed to read tags from '{path}': {e}")
    return result


def write_tags(path, tags):
    """
    Write the given tags to a file.
    Empty values remove the corresponding tag.
    Returns (success: bool, error_message: str).
    """
    if not _MUTAGEN_AVAILABLE or MutagenFile is None:
        return False, "mutagen is not installed."
    try:
        audio, kind = _open_tags(path)
        if audio is None:
            return False, "This file type has no tags XZN can edit."
        for key, value in tags.items():
            _set_tag(audio, kind, key, str(value or "").strip())
        _save_tags(audio, kind)
        return True, ""
    except PermissionError:
        return False, "Permission denied — file may be read-only."
    except Exception as e:
        return False, f"Failed to save tags: {e}"


# ------------------------------------------------------------------------
# ReplayGain (volume leveling)
# ------------------------------------------------------------------------
_RG_NUM = re.compile(r"[-+]?\d+(?:[.,]\d+)?")


def _rg_float(value):
    m = _RG_NUM.search(str(value or ""))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", "."))
    except ValueError:
        return None


def _tag_first(v):
    """Reduce a tag value from any mutagen format (ID3 frame, Vorbis list,
    MP4 freeform bytes, APE value) to a plain string."""
    if hasattr(v, "text"):
        v = v.text
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    if isinstance(v, bytes):
        v = v.decode("utf-8", "ignore")
    return str(v)


def read_replaygain(path, *metadata_dicts):
    """
    Return (gain_db, peak) for a file, or None if it has no ReplayGain
    information. Looks at the FFmpeg metadata first (FLAC, Ogg, many
    MP3s), then at the tags via mutagen (ID3 TXXX, MP4 freeform, APE).
    Track gain is preferred, album gain is the fallback. Opus R128 gains
    are converted to the ReplayGain reference level.
    """
    tags = {}
    for md in metadata_dicts:
        try:
            for k, v in (md or {}).items():
                tags.setdefault(str(k).lower(), str(v))
        except Exception:
            _log_swallowed()

    if _MUTAGEN_AVAILABLE and "replaygain_track_gain" not in tags:
        try:
            mf = MutagenFile(path)
            if mf is not None and mf.tags is not None:
                for k, v in mf.tags.items():
                    # "TXXX:REPLAYGAIN_TRACK_GAIN", "----:com.apple.iTunes:
                    # replaygain_track_gain" → "replaygain_track_gain"
                    key = str(k).lower().rsplit(":", 1)[-1]
                    tags.setdefault(key, _tag_first(v))
        except Exception:
            _log_swallowed()

    for scope in ("track", "album"):
        gain = _rg_float(tags.get(f"replaygain_{scope}_gain"))
        if gain is not None:
            peak = _rg_float(tags.get(f"replaygain_{scope}_peak"))
            return gain, (peak if peak and peak > 0 else None)
        r128 = _rg_float(tags.get(f"r128_{scope}_gain"))
        if r128 is not None:
            # Q7.8 fixed point relative to -23 LUFS; ReplayGain uses -18.
            return r128 / 256.0 + 5.0, None
    return None


def replaygain_factor(rg, preamp_db=0.0):
    """Linear gain for a read_replaygain() result, limited so the track
    peak never exceeds full scale."""
    if not rg:
        return 1.0
    gain_db, peak = rg
    f = 10.0 ** ((gain_db + preamp_db) / 20.0)
    if peak:
        f = min(f, 1.0 / peak)
    return max(0.05, min(f, 8.0))


# ------------------------------------------------------------------------
class RingBuffer:
    def __init__(self, capacity_frames):
        self.buf = np.zeros((capacity_frames, 2), dtype=np.float32)
        self.r = 0
        self.w = 0
        self.lock = threading.Lock()

    def write(self, chunk):
        with self.lock:
            cap = self.buf.shape[0]
            m = len(chunk)
            if m >= cap:
                chunk = chunk[-cap:]
                m = cap
            end = self.w + m
            if end <= cap:
                self.buf[self.w:end] = chunk
            else:
                first = cap - self.w
                self.buf[self.w:] = chunk[:first]
                self.buf[:end - cap] = chunk[first:]
            self.w = end % cap

    def read(self, n):
        out = np.zeros((n, 2), dtype=np.float32)
        with self.lock:
            cap = self.buf.shape[0]
            avail = (self.w - self.r) % cap
            k = min(n, avail)
            if k:
                end = self.r + k
                if end <= cap:
                    out[:k] = self.buf[self.r:end]
                else:
                    first = cap - self.r
                    out[:first] = self.buf[self.r:]
                    out[first:k] = self.buf[:end - cap]
                self.r = end % cap
        return out

    def available(self):
        with self.lock:
            return (self.w - self.r) % self.buf.shape[0]

    def clear(self):
        with self.lock:
            self.r = self.w = 0


# ------------------------------------------------------------------------
class VideoFrameBuffer:
    def __init__(self, maxlen=64):
        self.dq = deque(maxlen=maxlen)
        self.lock = threading.Lock()
        self._last_shown = None

    def push(self, t, img):
        with self.lock:
            self.dq.append((t, img))

    def pop_due(self, t):
        chosen = None
        with self.lock:
            while self.dq and self.dq[0][0] <= t + 0.005:
                chosen = self.dq.popleft()
            while len(self.dq) > self.dq.maxlen - 4:
                self.dq.popleft()
        if chosen is not None:
            self._last_shown = chosen
        return chosen if chosen is not None else self._last_shown

    def size(self):
        with self.lock:
            return len(self.dq)

    def latest(self):
        with self.lock:
            if self.dq:
                return self.dq[-1]
        return None

    def clear(self):
        with self.lock:
            self.dq.clear()
            self._last_shown = None


# ------------------------------------------------------------------------
class Equalizer:
    def __init__(self, sample_rate, bands):
        self.fs = float(sample_rate)
        self.bands = list(bands)
        self.n = len(bands)
        self.gains = np.zeros(self.n, dtype=np.float64)
        self.enabled = True
        self.preamp = 0.0
        self.lock = threading.Lock()

        self.coeffs = np.tile(np.array([1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
                              (self.n, 1))
        self.z = np.zeros((2, self.n, 4), dtype=np.float64)
        # sosfilt layout: one row per section [b0, b1, b2, 1, a1, a2];
        # state shape (sections, 2, channels) for a (frames, channels) block.
        self.sos = np.zeros((self.n, 6), dtype=np.float64)
        self.zi = np.zeros((self.n, 2, 2), dtype=np.float64)
        self._recompute()

    def set_gains(self, gains_db):
        with self.lock:
            g = np.asarray(gains_db, dtype=np.float64)
            if g.shape[0] != self.n:
                return
            self.gains = np.clip(g, -12.0, 12.0)
            self._recompute()

    def set_enabled(self, en):
        with self.lock:
            self.enabled = bool(en)

    def set_preamp(self, db):
        with self.lock:
            self.preamp = float(max(-12.0, min(12.0, db)))

    def reset_state(self):
        with self.lock:
            self.z[:] = 0.0
            self.zi[:] = 0.0

    def _recompute(self):
        fs = self.fs
        for i, f0 in enumerate(self.bands):
            A = 10.0 ** (self.gains[i] / 40.0)
            w0 = 2.0 * np.pi * f0 / fs
            cw = np.cos(w0)
            sw = np.sin(w0)
            Q = 1.1
            alpha = sw / (2.0 * Q)
            b0 = 1.0 + alpha * A
            b1 = -2.0 * cw
            b2 = 1.0 - alpha * A
            a0 = 1.0 + alpha / A
            a1 = -2.0 * cw
            a2 = 1.0 - alpha / A
            self.coeffs[i, 0] = b0 / a0
            self.coeffs[i, 1] = b1 / a0
            self.coeffs[i, 2] = b2 / a0
            self.coeffs[i, 3] = a1 / a0
            self.coeffs[i, 4] = a2 / a0
        c = self.coeffs
        self.sos[:, 0:3] = c[:, 0:3]
        self.sos[:, 3] = 1.0
        self.sos[:, 4:6] = c[:, 3:5]

    def process(self, block):
        with self.lock:
            if not self.enabled:
                return
            if not _scipy_ready.is_set():
                return                       # still loading: sound unchanged
            pre = 10.0 ** (self.preamp / 20.0)
            if pre != 1.0:
                block *= pre
            if _SCIPY_AVAILABLE:
                y, self.zi = _sosfilt(self.sos, block.astype(np.float64),
                                      axis=0, zi=self.zi)
                block[:] = y
                np.clip(block, -1.0, 1.0, out=block)
                return
            coef = self.coeffs
            z = self.z
            n = self.n
            for ch in range(2):
                x = block[:, ch].astype(np.float64, copy=False)
                for i in range(n):
                    b0, b1, b2, a1, a2 = coef[i]
                    x1 = z[ch, i, 0]
                    x2 = z[ch, i, 1]
                    y1 = z[ch, i, 2]
                    y2 = z[ch, i, 3]
                    out = np.empty_like(x)
                    for k in range(len(x)):
                        xin = x[k]
                        y = b0 * xin + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
                        x2 = x1
                        x1 = xin
                        y2 = y1
                        y1 = y
                        out[k] = y
                    z[ch, i, 0] = x1
                    z[ch, i, 1] = x2
                    z[ch, i, 2] = y1
                    z[ch, i, 3] = y2
                    x = out
                block[:, ch] = x.astype(np.float32, copy=False)
            np.clip(block, -1.0, 1.0, out=block)


# ------------------------------------------------------------------------
class Player(threading.Thread):
    def __init__(self, events):
        super().__init__(daemon=True)
        self.events = events
        self.cmds = queue.Queue()
        self.ring = RingBuffer(SAMPLE_RATE * 8)
        self.vbuf = VideoFrameBuffer(maxlen=64)
        self.spec_buf = np.zeros(16384, dtype=np.float32)
        self.spec_pos = 0
        self.spec_lock = threading.Lock()
        self.state = "idle"
        self.duration = 0.0
        self.current_path = ""
        self.title_text = ""
        self.has_video = False
        self.video_size_native = (0, 0)
        # Set to False to skip video frames entirely (decode only). The app
        # keeps it True and drains the frame buffer itself, even while the
        # video window is hidden, so the picture is ready instantly.
        self.video_visible = True
        self._paused_pos = 0.0
        self._head_t = 0.0
        self._video_pts = 0.0
        self._t0_mono = time.monotonic()
        self._t0_media = 0.0
        self._clock_running = False
        self._gen = 0
        self._want_pause = False
        self._want_resume = False
        self._want_stop = False
        self._pending_seek = None
        self._skip_until = 0.0
        self._vol_t = 0.85
        self._bal_t = 0.0
        self._mute = False
        self._vol = 0.85
        self._bal = 0.0

        self._played_frames = 0
        self._audio_start_frame = None
        self._audio_start_media = 0.0
        self._clock_lock = threading.Lock()
        self._out_latency = 0.15

        self.eq = Equalizer(SAMPLE_RATE, EQ_BANDS)

        # Gapless playback: the app installs a callable that returns the
        # path of the track that should follow the current one (or None).
        # It is called from this thread shortly before a track ends.
        self.next_provider = None
        # Display name for a path (set by the app: playlist names, CD titles)
        self.name_for = os.path.basename
        self.gapless = True
        # ReplayGain: linear gain applied to the samples being decoded.
        self.replaygain_enabled = True
        self._dec_rg = None

        self.stream = None
        try:
            self.stream = sd.OutputStream(
                samplerate=SAMPLE_RATE,
                channels=2,
                dtype="float32",
                callback=self._audio_cb,
                blocksize=1024,
                latency="high"
            )
            self.stream.start()
            try:
                self._out_latency = float(self.stream.latency)
                if self._out_latency <= 0 or self._out_latency > 0.5:
                    self._out_latency = 0.15
            except Exception:
                self._out_latency = 0.15
            print(f"[XZN] Audio output started OK (latency={self._out_latency*1000:.0f}ms)")
        except Exception as e:
            print(f"[XZN] WARNING: no audio output → {e}")

    def open_file(self, path, start_pos=0.0):
        self.current_path = path
        self.title_text = self.name_for(path)
        self._gen += 1
        self._want_pause = False
        self._want_resume = False
        self._want_stop = False
        self._pending_seek = None
        self.cmds.put(("open", path, self._gen, float(start_pos or 0.0)))

    def set_replaygain(self, enabled):
        self.replaygain_enabled = bool(enabled)

    def pause(self):
        self._want_pause = True

    def resume(self):
        self._want_resume = True

    def stop(self):
        self._want_stop = True
        self.ring.clear()
        self.vbuf.clear()

    def seek(self, t):
        if not self.current_path or self.state == "idle" or self.duration <= 0:
            return                              # live radio: nothing to seek
        self._pending_seek = max(0.0, min(t, max(0.0, self.duration - 0.25)))

    def set_volume(self, v):
        self._vol_t = max(0.0, min(1.0, v))

    def set_balance(self, b):
        self._bal_t = max(-1.0, min(1.0, b))

    def set_mute(self, m):
        self._mute = bool(m)

    def set_eq_gains(self, gains_db):
        self.eq.set_gains(gains_db)

    def set_eq_enabled(self, en):
        self.eq.set_enabled(en)
        if en:
            self.eq.reset_state()

    def set_eq_preamp(self, db):
        self.eq.set_preamp(db)

    def position(self):
        if self.state == "playing":
            with self._clock_lock:
                if self._audio_start_frame is not None:
                    played = self._played_frames
                    start_frame = self._audio_start_frame
                    start_media = self._audio_start_media
                    p = start_media + (played - start_frame) / SAMPLE_RATE
                    return min(p, self.duration) if self.duration > 0 else p
            if not self._clock_running:
                return self._t0_media
            p = self._t0_media + (time.monotonic() - self._t0_mono)
            return min(p, self.duration) if self.duration > 0 else p
        if self.state == "paused":
            return self._paused_pos
        return 0.0

    def run(self):
        print("[XZN] Player thread started")
        while True:
            try:
                cmd = self.cmds.get(timeout=0.25)
            except queue.Empty:
                continue
            if cmd[0] == "open":
                try:
                    self._play_file(cmd[1], cmd[2], cmd[3])
                except Exception as e:
                    print(f"[XZN] Player thread crashed: {e}")
                    traceback.print_exc()
                    self.state = "idle"
                    self.events.put(("state", "idle"))
                    self.events.put(("error", str(e)))
            elif cmd[0] == "quit":
                break

    @staticmethod
    def _is_cover_art(s):
        """Album art embedded in audio files (MP3/M4A/FLAC) shows up as a
        one-frame 'video' stream; it must not open the video window."""
        try:
            disp = getattr(av.stream, "Disposition", None)
            if disp is not None and (s.disposition & disp.attached_pic):
                return True
        except Exception:
            _log_swallowed()
        try:
            name = (s.codec_context.name or "").lower()
            if name in ("mjpeg", "png", "bmp", "gif", "webp", "tiff") and (s.frames or 0) <= 1:
                return True
        except Exception:
            _log_swallowed()
        return False

    def _pick_streams(self, cont):
        vstreams, astreams = [], []
        for s in cont.streams:
            try:
                if s.type == "video" and s.codec_context is not None:
                    if (s.width or 0) * (s.height or 0) > 64 * 64 and not self._is_cover_art(s):
                        vstreams.append(s)
                elif s.type == "audio":
                    astreams.append(s)
            except Exception:
                _log_swallowed()
        v = max(vstreams, key=lambda s: (s.width or 0) * (s.height or 0)) if vstreams else None
        a = astreams[0] if astreams else None
        return v, a

    def _enable_hw_threads(self, cont):
        for s in cont.streams:
            try:
                cc = s.codec_context
                if cc is None:
                    continue
                if s.type == "video":
                    cc.thread_type = "AUTO"
                    cc.thread_count = 0
            except Exception as e:
                print(f"[XZN] thread setup failed for stream {s.index}: {e}")

    def _collect_meta(self, cont, vs, as_):
        md = cont.metadata or {}
        title = (md.get("title") or "").strip()
        artist = (md.get("artist") or md.get("album_artist") or "").strip()
        duration = 0.0
        for s in (vs, as_):
            if s is not None and getattr(s, "duration", None) and s.time_base:
                try:
                    d = float(s.duration * s.time_base)
                    if d > 0:
                        duration = max(duration, d)
                except Exception:
                    _log_swallowed()
        if not duration:
            try:
                duration = float(cont.duration) / 1_000_000
            except Exception:
                duration = 0.0
        vinfo = None
        if vs is not None:
            fps = None
            try:
                r = vs.average_rate or vs.base_rate
                if r and float(r) > 1:
                    fps = round(float(r), 2)
            except Exception:
                _log_swallowed()
            vinfo = (vs.codec_context.name, vs.width, vs.height, fps)
        ainfo = None
        if as_ is not None:
            rate = getattr(as_, "rate", None) or (as_.codec_context.sample_rate if as_.codec_context else 44100)
            ch = getattr(as_, "channels", None) or (as_.codec_context.channels if as_.codec_context else 2)
            ainfo = (as_.codec_context.name, int(rate), int(ch))
        return {
            "title": title, "artist": artist, "duration": duration,
            "video": vinfo, "audio": ainfo,
            "format": getattr(cont.format, "name", "") or ""
        }

    def _detect_pts_offset(self, cont, vstream, astream):
        v_start = None
        a_start = None
        try:
            pk_iter = cont.demux()
            for pk in pk_iter:
                try:
                    if pk.pts is None:
                        continue
                    st = pk.stream
                    tb = getattr(st, "time_base", None)
                    if tb is None:
                        continue
                    sec = float(pk.pts * tb)
                except Exception:
                    continue

                if vstream is not None and st.index == vstream.index and v_start is None:
                    v_start = sec
                if astream is not None and st.index == astream.index and a_start is None:
                    a_start = sec
                if (vstream is None or v_start is not None) and \
                   (astream is None or a_start is not None):
                    break
            del pk_iter
        except Exception as e:
            print(f"[XZN] PTS-Peek failed: {e}")

        try:
            cont.seek(0)
        except Exception as e:
            print(f"[XZN] cont.seek(0) failed: {e}")

        if a_start is not None:
            offset = a_start
        elif v_start is not None:
            offset = v_start
        else:
            offset = 0.0
        return offset

    def _drain_ring(self, timeout=8.0, poll=0.02):
        t0 = time.monotonic()
        while not self._want_stop:
            if self.ring.available() == 0:
                break
            if time.monotonic() - t0 > timeout:
                print(f"[XZN] drain timeout after {timeout:.1f}s "
                      f"({self.ring.available()} frames left)")
                return
            time.sleep(poll)
        if not self._want_stop:
            wait = max(0.0, self._out_latency) + 0.05
            slept = 0.0
            while slept < wait and not self._want_stop:
                chunk = min(0.02, wait - slept)
                time.sleep(chunk)
                slept += chunk

    # --- Track contexts ------------------------------------------------
    # A "track context" bundles everything needed to decode one file:
    # the container, its streams, the resampler and the demux iterator.
    # Normally one context is both played and decoded. For gapless
    # playback the next track is opened and decoded into the ring buffer
    # while the tail of the current one is still being heard; the switch
    # (title, duration, clock) happens when the first sample of the new
    # track actually reaches the speakers.

    def _new_resampler(self):
        try:
            return av.AudioResampler(format="fltp", layout="stereo",
                                     rate=SAMPLE_RATE)
        except Exception as e:
            print(f"[XZN] Resampler create failed: {e}")
            return None

    def _open_track(self, path):
        """Open a file and build its track context. Raises if the file
        can't be opened; returns None if it has no playable streams."""
        if is_stream_url(path):
            cont, media_file = open_stream(path, lambda t: self.events.put(("stream_title", t)))
        else:
            cont, media_file = open_media(path)
        try:
            self._enable_hw_threads(cont)
            vstream, astream = self._pick_streams(cont)
            if vstream is None and astream is None:
                cont.close()
                return None
            meta = self._collect_meta(cont, vstream, astream)
            if is_stream_url(path):
                md = cont.metadata or {}
                meta["live"] = True
                meta["duration"] = 0.0
                meta["station"] = getattr(media_file, "name", "") or md.get("icy-name", "")
                meta["stream_title"] = getattr(media_file, "title", "") or md.get("StreamTitle", "")
                time_offset = 0.0
            else:
                time_offset = self._detect_pts_offset(cont, vstream, astream)
            rg = None
            if astream is not None and not is_cdda(path) and not is_stream_url(path):
                try:
                    rg = read_replaygain(path, cont.metadata,
                                         getattr(astream, "metadata", None))
                except Exception:
                    _log_swallowed()
            if rg:
                print(f"[XZN] ReplayGain: {rg[0]:+.2f} dB"
                      + (f", peak {rg[1]:.3f}" if rg[1] else ""))
            return {
                "path": path, "cont": cont,
                "vstream": vstream, "astream": astream,
                "meta": meta, "time_offset": time_offset, "rg": rg,
                "resampler": self._new_resampler() if astream is not None else None,
                "demux": cont.demux(), "flushed": False, "file": media_file,
            }
        except Exception:
            try:
                cont.close()
                if media_file is not None:
                    media_file.close()
            except Exception:
                _log_swallowed()
            raise

    def _close_track(self, ctx):
        if ctx is None:
            return
        try:
            ctx["cont"].close()
            if ctx.get("file") is not None:
                ctx["file"].close()
        except Exception:
            _log_swallowed()

    def _flush_track(self, ctx):
        """Push the resampler's last samples into the ring buffer."""
        if ctx is None or ctx["flushed"] or ctx["resampler"] is None:
            return
        ctx["flushed"] = True
        try:
            for rf in ctx["resampler"].resample(None):
                self._write_audio_frame(rf)
        except Exception as e:
            print(f"[XZN] resampler flush failed: {e}")

    def _prepare_gapless(self, cur):
        """
        Called once the current track is fully decoded. Opens the next
        track and returns a pending switch, or None if playback should
        simply end (no next track, video involved, or an error).
        """
        if not self.gapless or cur["vstream"] is not None or self.next_provider is None:
            return None
        try:
            nxt_path = self.next_provider()
        except Exception as e:
            print(f"[XZN] next_provider failed: {e}")
            return None
        if not nxt_path or not (is_cdda(nxt_path) or os.path.isfile(nxt_path)):
            return None
        try:
            ctx = self._open_track(nxt_path)
        except Exception as e:
            print(f"[XZN] Gapless: could not open next track: {e}")
            return None
        if ctx is None:
            return None
        if ctx["vstream"] is not None or ctx["astream"] is None:
            # Videos get the normal start-up (window, sync, prebuffer).
            self._close_track(ctx)
            return None

        # The new track's first sample is heard once everything already
        # in the ring buffer and the output device has been played.
        with self._clock_lock:
            switch_frame = (self._played_frames + self.ring.available()
                            + int(self._out_latency * SAMPLE_RATE))
        self._head_t = 0.0
        self._skip_until = 0.0
        self._dec_rg = ctx["rg"]
        print(f"[XZN] Gapless: queued {os.path.basename(nxt_path)}")
        return {"ctx": ctx, "switch_frame": switch_frame}

    def _commit_gapless(self, pending):
        """The queued track has become audible: make it the current one."""
        ctx = pending["ctx"]
        meta = ctx["meta"]
        self.current_path = ctx["path"]
        self.title_text = self.name_for(ctx["path"])
        self.duration = meta["duration"]
        self.has_video = False
        self.video_size_native = (0, 0)
        self._paused_pos = 0.0
        with self._clock_lock:
            self._audio_start_frame = pending["switch_frame"]
            self._audio_start_media = 0.0
        self._t0_media = 0.0
        self._t0_mono = time.monotonic()
        self.events.put(("advanced", ctx["path"]))
        self.events.put(("meta", meta))
        print(f"[XZN] Gapless: now playing {self.title_text}")

    def _play_file(self, path, gen, start_pos=0.0):
        print(f"[XZN] Opening: {path}")
        try:
            cur = self._open_track(path)
        except Exception as e:
            print(f"[XZN] OPEN FAILED: {e}")
            traceback.print_exc()
            self.events.put(("error", f"Could not open file:\n{e}"))
            return
        if cur is None:
            self.events.put(("error", "No playable audio or video streams found."))
            return

        dec = cur          # the context whose packets are being decoded
        pending = None     # gapless: next track decoded, not yet audible
        dec_eof = False    # dec has no more packets
        draining = False   # last track decoded, ring buffer playing out

        def abandon_pending():
            # Pause/seek during a gapless hand-over: drop the prepared
            # next track and continue with the one still being heard.
            nonlocal pending, dec, dec_eof, draining
            if pending is not None:
                self._close_track(pending["ctx"])
                pending = None
                print("[XZN] Gapless: hand-over cancelled")
            dec = cur
            dec_eof = False
            draining = False
            self._dec_rg = cur["rg"]

        try:
            self.eq.reset_state()
            meta = cur["meta"]
            self.duration = meta["duration"]
            self.state = "playing"
            self._paused_pos = 0.0
            self._head_t = 0.0
            self._video_pts = 0.0
            self._skip_until = 0.0
            self._t0_media = 0.0
            self._t0_mono = time.monotonic()
            self._clock_running = False
            self._dec_rg = cur["rg"]
            self.ring.clear()
            self.vbuf.clear()

            with self._clock_lock:
                self._audio_start_frame = None
                self._audio_start_media = 0.0

            vstream = cur["vstream"]
            self.has_video = (vstream is not None)
            self.video_size_native = (vstream.width, vstream.height) if vstream is not None else (0, 0)
            self.events.put(("meta", meta))
            self.events.put(("state", "playing"))

            # Resume where the user left off last session.
            if start_pos and start_pos > 1.0 and (self.duration <= 0 or start_pos < self.duration - 1.0):
                self._pending_seek = start_pos

            packet_count = 0
            has_video = vstream is not None
            has_audio = cur["astream"] is not None
            prebuffer_done = False

            PREBUFFER  = int(SAMPLE_RATE * 0.5)
            HIGH_WATER = int(SAMPLE_RATE * 1.5)

            while not self._want_stop and self._gen == gen:

                # Gapless: has the queued track reached the speakers?
                if pending is not None:
                    with self._clock_lock:
                        reached = self._played_frames >= pending["switch_frame"]
                    if reached:
                        self._close_track(cur)
                        cur = pending["ctx"]
                        self._commit_gapless(pending)
                        pending = None
                        has_video = False
                        has_audio = True
                        continue

                if self._pending_seek is not None:
                    abandon_pending()
                    target = self._pending_seek
                    self._pending_seek = None
                    try:
                        cur["cont"].seek(int((target + cur["time_offset"]) * av.time_base),
                                         any_frame=False, backward=True)
                        if cur["astream"] is not None:
                            cur["resampler"] = self._new_resampler()
                            cur["flushed"] = False
                        self.ring.clear()
                        self.vbuf.clear()
                        self.eq.reset_state()
                        self._head_t = target
                        self._video_pts = target
                        self._t0_media = target
                        self._t0_mono = time.monotonic()
                        self._skip_until = target
                        self._clock_running = False
                        with self._clock_lock:
                            self._audio_start_frame = None
                            self._audio_start_media = target
                        prebuffer_done = False
                        cur["demux"] = cur["cont"].demux()
                        print(f"[XZN] Seek → {target:.2f}s")
                    except Exception as e:
                        print(f"[XZN] Seek failed: {e}")
                        traceback.print_exc()
                    continue

                if self._want_pause and self.state == "playing":
                    abandon_pending()
                    self._paused_pos = min(self.position(), self.duration) if self.duration > 0 else self.position()
                    self.ring.clear()
                    self.state = "paused"
                    self._want_pause = False
                    self._clock_running = False
                    self.events.put(("state", "paused"))
                    continue

                if self._want_resume and self.state == "paused":
                    self._t0_media = self._paused_pos
                    self._t0_mono = time.monotonic()
                    with self._clock_lock:
                        self._audio_start_frame = None
                        self._audio_start_media = self._paused_pos
                    self.state = "playing"
                    self._want_resume = False
                    self._clock_running = False
                    prebuffer_done = False
                    # Pausing discarded the decoded-but-unplayed audio
                    # (up to 1.5 s). Seek back to the exact pause point
                    # so nothing is skipped on resume.
                    self._pending_seek = self._paused_pos
                    self.events.put(("state", "playing"))
                    continue

                if self.state == "paused":
                    time.sleep(0.02)
                    continue

                if dec_eof:
                    if pending is not None:
                        # The queued track is already fully decoded (a very
                        # short file); wait until it becomes audible.
                        time.sleep(0.005)
                        continue
                    if not draining:
                        pending = self._prepare_gapless(cur)
                        if pending is not None:
                            dec = pending["ctx"]
                            dec_eof = False
                            continue
                        draining = True
                    # Nothing follows: let the buffered audio play out here
                    # (not in a blocking drain) so pause and seek still work
                    # during the last second of the track.
                    if self.ring.available() == 0:
                        break
                    time.sleep(0.01)
                    continue

                # Throttle on the video buffer only while frames are being
                # shown. With the window hidden nothing empties the buffer,
                # so waiting here would starve the audio until it cut out.
                if has_video and self.video_visible and self.vbuf.size() > 60:
                    time.sleep(0.003)
                    continue

                if has_audio:
                    avail = self.ring.available()
                    if avail > HIGH_WATER:
                        time.sleep(0.003)
                        continue

                if not prebuffer_done:
                    if has_audio:
                        if self.ring.available() >= PREBUFFER:
                            prebuffer_done = True
                            with self._clock_lock:
                                self._audio_start_frame = self._played_frames
                                buffered = self.ring.available() / SAMPLE_RATE
                                self._audio_start_media = max(
                                    0.0,
                                    self._head_t - buffered - self._out_latency
                                )
                                start_media = self._audio_start_media
                            self._t0_media = start_media
                            self._t0_mono = time.monotonic()
                            self._clock_running = True
                    else:
                        prebuffer_done = True
                        self._clock_running = True

                try:
                    packet = next(dec["demux"])
                except StopIteration:
                    self._flush_track(dec)
                    dec_eof = True
                    if not prebuffer_done:
                        # Track shorter than the prebuffer: start the clock.
                        prebuffer_done = True
                        with self._clock_lock:
                            self._audio_start_frame = self._played_frames
                            self._audio_start_media = 0.0
                        self._clock_running = True
                    continue
                except Exception as e:
                    print(f"[XZN] demux error: {e}")
                    if pending is not None:
                        abandon_pending()
                    break

                packet_count += 1

                try:
                    vs, as_ = dec["vstream"], dec["astream"]
                    if vs is not None and packet.stream.index == vs.index:
                        for vf in packet.decode():
                            self._on_video(vf, vs, dec["time_offset"])
                    elif as_ is not None and packet.stream.index == as_.index:
                        for af in packet.decode():
                            self._on_audio(af, as_, dec["resampler"], dec["time_offset"])
                except Exception as e:
                    print(f"[XZN] packet decode error: {e}")

            print(f"[XZN] Playback loop ended after {packet_count} packets")

        except Exception as e:
            print(f"[XZN] FATAL: {e}")
            traceback.print_exc()
            self.events.put(("error", str(e)))
        finally:
            if pending is not None:
                self._close_track(pending["ctx"])
                pending = None

            self._flush_track(cur)

            if not self._want_stop and self._gen == gen:
                try:
                    self._drain_ring(timeout=8.0)
                except Exception as e:
                    print(f"[XZN] drain failed: {e}")

            self._close_track(cur)

            self.ring.clear()
            self.vbuf.clear()
            user_stopped = self._want_stop
            self.state = "idle"
            self._clock_running = False
            with self._clock_lock:
                self._audio_start_frame = None
            self.events.put(("state", "idle"))
            if not user_stopped and self._gen == gen:
                self.events.put(("ended", cur["path"]))

    def _on_video(self, vf, vstream, time_offset):
        if self.state != "playing":
            return
        fps = 25.0
        try:
            r = vstream.average_rate or vstream.base_rate
            if r and float(r) > 1:
                fps = float(r)
        except Exception:
            _log_swallowed()

        tb = vstream.time_base
        if vf.pts is not None and tb is not None:
            t = float(vf.pts * tb) - time_offset
        else:
            t = self._video_pts + 1.0 / fps
        if t < -0.5 or t < self._skip_until - 0.4:
            return
        if not self.video_visible:
            self._video_pts = t
            return

        try:
            vw, vh = vf.width, vf.height
            max_w = 1280
            if vw > max_w:
                scale = max_w / vw
                vw = max_w
                vh = max(2, int(round(vf.height * scale)) // 2 * 2)
            vw = max(2, vw // 2 * 2)
            vh = max(2, vh // 2 * 2)
            rgb = vf.reformat(format="rgb24", width=vw, height=vh)
            arr = rgb.to_ndarray()
            img = Image.fromarray(arr)
        except Exception as e:
            print(f"[XZN] video reformat failed: {e}")
            try:
                img = vf.to_image()
            except Exception as e2:
                print(f"[XZN] video fallback failed: {e2}")
                return

        self.vbuf.push(t, img)
        self._video_pts = t

    def _write_audio_frame(self, rf):
        try:
            arr = rf.to_ndarray()
        except Exception:
            return

        if arr.ndim == 1:
            arr = np.stack([arr, arr], axis=0)
        elif arr.shape[0] == 1:
            arr = np.repeat(arr, 2, axis=0)
        elif arr.shape[0] > 2:
            arr = arr[:2]

        f = arr.T.astype(np.float32)

        if self.replaygain_enabled and self._dec_rg:
            f *= replaygain_factor(self._dec_rg)

        peak = np.max(np.abs(f)) if len(f) else 0.0
        if peak > 0.98:
            f *= 0.98 / peak

        if len(f):
            self.ring.write(f)
            mono = f.mean(axis=1)
            with self.spec_lock:
                buf, p = self.spec_buf, self.spec_pos
                m = len(mono)
                end = p + m
                if end <= buf.shape[0]:
                    buf[p:end] = mono
                else:
                    first = buf.shape[0] - p
                    buf[p:] = mono[:first]
                    buf[:end - buf.shape[0]] = mono[first:]
                self.spec_pos = end % buf.shape[0]

    def _on_audio(self, af, astream, resampler, time_offset):
        if self.state != "playing" or resampler is None or self._want_stop:
            return
        tb = astream.time_base
        if af.pts is not None and tb is not None:
            t = float(af.pts * tb) - time_offset
        else:
            t = self._head_t

        try:
            frames = resampler.resample(af)
        except Exception as e:
            print(f"[XZN] resample failed: {e}")
            return

        for rf in frames:
            if self._want_stop:
                return
            n = int(getattr(rf, "samples", 0) or rf.samples)
            dur = n / SAMPLE_RATE
            if t < self._skip_until:
                k = min(n, max(0, int(round((self._skip_until - t) * SAMPLE_RATE))))
                if k >= n:
                    t += dur
                    continue
                t += k / SAMPLE_RATE
            self._write_audio_frame(rf)
            t += dur

        if t > self._head_t:
            self._head_t = t

    def _audio_cb(self, outdata, frames, t, status):
        with self._clock_lock:
            self._played_frames += frames
        data = self.ring.read(frames)
        if data.shape[0] > 0:
            self.eq.process(data)
        target = 0.0 if self._mute else self._vol_t
        self._vol += (target - self._vol) * 0.12
        self._bal += (self._bal_t - self._bal) * 0.12
        gl = max(0.0, self._vol * (1.0 - self._bal))
        gr = max(0.0, self._vol * (1.0 + self._bal))
        outdata[:, 0] = data[:, 0] * gl
        outdata[:, 1] = data[:, 1] * gr


# ------------------------------------------------------------------------
class VideoWindow:
    def __init__(self, master, app=None):
        self.master = master
        self.app = app
        self.win = XToplevel(master)
        self.win.title("Video – XZN")
        self.win.configure(bg="#0a0812")
        self.win.geometry("960x540")
        self.win.minsize(240, 160)
        self.win.protocol("WM_DELETE_WINDOW", self._user_close)
        self.win.withdraw()

        apply_window_icon(self.win)

        # macOS: share the app's menubar with this Toplevel so the
        # default Tk menu (Python/File/Edit/Window/Help) does not appear.
        if app is not None:
            try:
                app._attach_macos_menu(self.win)
            except Exception:
                _log_swallowed()

        self.canvas = tk.Canvas(self.win, bg="#0a0812", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

        self._photo = None
        self._idle_logo_photo = None
        self._last_gen = -1
        self._fullscreen = False
        self._normal_geometry = "960x540"
        self._last_canvas_size = (0, 0)
        self._scaled_cache = None

        # Idle-card state (used so the resize handler can redraw it).
        self._showing_idle_card = False
        self._idle_primary = ""
        self._idle_secondary = ""

        # --- Positioning state ------------------------------------------
        # These track whether the window has ever been placed next to
        # the main window, and what its last known (x, y) was. The
        # position is preserved across hide/show cycles and across
        # fit_to_video() resizes, so switching between videos no
        # longer resets the window's location.
        self._has_been_positioned = False
        self._last_xy = None

        self.canvas.bind("<Double-Button-1>", self.toggle_fullscreen)
        self.win.bind("<Escape>", lambda e: self.exit_fullscreen())

        # --- Fullscreen controls (OSD) ----------------------------------
        # In fullscreen, moving the mouse to the bottom edge shows a mini
        # player (bottom left) inside the video window; it hides again after 5 s
        # without mouse movement. Built lazily, rebuilt on theme change.
        self._osd = None
        self._osd_visible = False
        self._osd_hide_job = None
        self._osd_seek_dragging = False
        self.win.bind("<Motion>", self._on_osd_motion, add="+")

        # Player keys also work while the video window has the focus
        # (in fullscreen the main window is out of reach).
        if app is not None:
            keys = {
                "<space>": app.toggle_play,
                "<Left>": lambda: app.seek_by(-5), "<Right>": lambda: app.seek_by(5),
                "<Up>": lambda: app.nudge_volume(+5), "<Down>": lambda: app.nudge_volume(-5),
                "m": app.toggle_mute, "M": app.toggle_mute,
                "n": app.next_track, "N": app.next_track,
                "p": app.prev_track, "P": app.prev_track,
                "f": self.toggle_fullscreen, "F": self.toggle_fullscreen,
            }
            for seq, fn in keys.items():
                self.win.bind(seq, lambda e, fn=fn: (fn(), "break")[1])

        # Redraw the idle card when the window is resized and no video
        # frame is currently shown. Otherwise the card stays tiny.
        self.canvas.bind("<Configure>", self._on_canvas_configure)

    # --- Position helpers ----------------------------------------------
    def _get_xy(self):
        """
        Return the window's current top-left (x, y), but only if the
        window is actually mapped ("normal"). Withdrawn windows report
        odd/offscreen coordinates on some platforms, so we ignore those.
        """
        try:
            if self.win.state() != "normal":
                return None
            x = self.win.winfo_x()
            y = self.win.winfo_y()
            if x < -10000 or y < -10000:
                return None
            return (x, y)
        except Exception:
            return None

    def _position_next_to_main(self):
        """
        Place the window next to the main window on first show.

        Preferred order:
            1. Right of the main window, top edge aligned.
            2. Left of the main window.
            3. Below the main window.
            4. Centered on the primary screen (fallback).

        Only runs once — after that, the user's manual position wins.
        """
        if self._has_been_positioned:
            return

        try:
            mx = self.master.winfo_rootx()
            my = self.master.winfo_rooty()
            mw = self.master.winfo_width()
            mh = self.master.winfo_height()
        except Exception:
            mx = my = mw = mh = 0

        try:
            sw = self.win.winfo_screenwidth()
            sh = self.win.winfo_screenheight()
        except Exception:
            sw, sh = 1920, 1080

        # Use current size if available, otherwise sensible defaults.
        try:
            vw = max(self.win.winfo_width(), 320)
            vh = max(self.win.winfo_height(), 200)
        except Exception:
            vw, vh = 960, 540

        gap = 16

        # 1) Right of the main window, top aligned.
        x = mx + mw + gap
        y = my

        # 2) Not enough room on the right? Try left.
        if x + vw > sw:
            x = mx - vw - gap
            if x < 0:
                # 3) Try below the main window.
                x = max(0, mx)
                y = my + mh + gap
                if y + vh > sh:
                    # 4) Fallback: center on the primary screen.
                    x = max(0, (sw - vw) // 2)
                    y = max(0, (sh - vh) // 2)

        # Keep at least the title bar reachable on screen.
        x = max(0, min(x, sw - 200))
        y = max(0, min(y, sh - 100))

        self._last_xy = (x, y)
        self._has_been_positioned = True
        print(f"[XZN] Video window positioned next to main: +{x}+{y}")

    def _restore_xy(self, xy):
        """Re-apply a saved (x, y), clamped to the current screen size."""
        if xy is None:
            return
        try:
            if not self.is_alive():
                return
            sw = self.win.winfo_screenwidth()
            sh = self.win.winfo_screenheight()
            x = max(0, min(xy[0], sw - 200))
            y = max(0, min(xy[1], sh - 100))
            self.win.geometry(f"+{x}+{y}")
        except Exception:
            _log_swallowed()

    def is_alive(self):
        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def _on_canvas_configure(self, event=None):
        """
        If the canvas is currently showing the idle card, redraw it at
        the new size. If a video frame is showing, do nothing.
        """
        try:
            if self._scaled_cache is not None:
                # Video is playing: let update_frame handle redraws.
                return
            if getattr(self, "_showing_idle_card", False):
                primary = getattr(self, "_idle_primary", "")
                secondary = getattr(self, "_idle_secondary", "")
                self._draw_idle_card(primary, secondary)
        except Exception:
            _log_swallowed()

    def apply_palette(self, palette):
        try:
            if not self.is_alive():
                return
            self.win.configure(bg=palette["SUNKEN"])
            self.canvas.configure(bg=palette["SUNKEN"])
        except Exception:
            _log_swallowed()
        # The fullscreen controls are rebuilt in the new colors on demand.
        self._destroy_osd()

    # --- Fullscreen controls (OSD) --------------------------------------
    OSD_EDGE_PX = 110      # distance from the bottom edge that shows it
    OSD_HIDE_MS = 5000     # hide after this long without mouse movement

    def _build_osd(self):
        """Mini-player style control bar, placed bottom-left over the
        video. Mirrors the main window's state via refresh_osd()."""
        app = self.app
        p = app.palette
        osd = tk.Frame(self.win, bg=p["PANEL"], bd=0,
                       highlightthickness=1, highlightbackground=p["ACCENT_LO"])

        mrow = tk.Frame(osd, bg=p["PANEL"])
        mrow.pack(fill="x", padx=8, pady=(8, 3))
        logo_font = tkfont.Font(family="Helvetica", size=16, weight="bold")
        logo = tk.Canvas(mrow, bg=p["PANEL"], highlightthickness=0, bd=0,
                         width=logo_font.measure("XZN") + 8,
                         height=logo_font.metrics("linespace") + 4, cursor="hand2")
        app._draw_wordmark(logo, 4, 2, logo_font, "logo")
        # XZN = leave fullscreen (same as the double-click)
        logo.bind("<Button-1>", lambda e: self.exit_fullscreen())
        logo.pack(side="left", padx=(0, 8))
        self._osd_state = tk.Label(mrow, text="■", font=("Courier New", 12, "bold"),
                                   bg=p["SUNKEN"], fg=p["ACCENT"], width=3)
        self._osd_state.pack(side="left", padx=(0, 6), ipady=2)
        self._osd_marquee = tk.Label(mrow, text="", font=FONT_LCD, bg=p["SUNKEN"],
                                     fg=p["CYAN"], anchor="w", width=1)
        self._osd_marquee.pack(side="left", fill="x", expand=True, ipady=3)

        trow = tk.Frame(osd, bg=p["PANEL"])
        trow.pack(fill="x", padx=8, pady=(0, 2))
        self._osd_cur = tk.Label(trow, text="00:00", font=FONT_LG, bg=p["SUNKEN"], fg=p["ACCENT"])
        self._osd_cur.pack(side="left")
        tk.Label(trow, text="/", font=FONT_LG, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self._osd_dur = tk.Label(trow, text="--:--", font=FONT_LG, bg=p["SUNKEN"], fg=p["ACCENT"])
        self._osd_dur.pack(side="left")
        vbox = tk.Frame(trow, bg=p["PANEL"])
        vbox.pack(side="right", padx=(0, 2))
        tk.Label(vbox, text="VOL", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self._osd_vol = tk.Scale(vbox, from_=0, to=100, orient="horizontal", length=130,
                                 showvalue=False, command=app._on_vol_cmd,
                                 bg=p["PANEL"], fg=p["ACCENT"], troughcolor=p["SUNKEN"],
                                 highlightthickness=0, sliderrelief="flat")
        self._osd_vol.set(app.vol_scale.get())
        self._osd_vol.pack(side="left", padx=(4, 0))
        _bind_scale_wheel(self._osd_vol, app._on_vol_cmd, lo=0, hi=100, step=5, round_to=1.0)

        brow = tk.Frame(osd, bg=p["PANEL"])
        brow.pack(fill="x", padx=8, pady=(0, 2))
        app._mkbtn(brow, "|◀", app.prev_track, icon="prev").pack(side="left")
        self._osd_play = app._mkbtn(brow, "▶", app.toggle_play, w=5, icon="play")
        self._osd_play.pack(side="left", padx=(2, 0))
        app._mkbtn(brow, "■", self._osd_stop, icon="stop").pack(side="left", padx=(2, 0))
        app._mkbtn(brow, "▶|", app.next_track, icon="next").pack(side="left", padx=(2, 0))
        self._osd_shuf = app._mkbtn(brow, "SHUF", app.toggle_shuffle, w=6, icon="shuffle")
        self._osd_shuf.pack(side="right")
        self._osd_rep = app._mkbtn(brow, "REP:OFF", app.cycle_repeat, w=9)
        self._osd_rep.pack(side="right", padx=(0, 2))

        self._osd_seek = tk.Scale(osd, from_=0, to=1000, orient="horizontal", length=120,
                                  showvalue=False, bg=p["PANEL"], fg=p["ACCENT"],
                                  troughcolor=p["SUNKEN"], highlightthickness=0,
                                  sliderrelief="flat")
        self._osd_seek.pack(fill="x", padx=8, pady=(2, 8))
        self._osd_seek.bind("<Button-1>", lambda e: setattr(self, "_osd_seek_dragging", True))
        self._osd_seek.bind("<ButtonRelease-1>", self._on_osd_seek_release)

        self._osd = osd
        self.refresh_osd()

    def _destroy_osd(self):
        self._cancel_osd_timer()
        if self._osd is not None:
            try:
                self._osd.destroy()
            except Exception:
                _log_swallowed()
        self._osd = None
        self._osd_visible = False

    def _osd_stop(self):
        # Stopping hides the video window; leave fullscreen first so the
        # window comes back in its normal size next time.
        self.exit_fullscreen()
        self.app.stop_play()

    def _on_osd_seek_release(self, event=None):
        self._osd_seek_dragging = False
        p = self.app.player
        if p.duration > 0:
            p.seek(self._osd_seek.get() / 1000.0 * p.duration)

    def refresh_osd(self):
        """Copy the main window's state into the fullscreen controls."""
        if self._osd is None:
            return
        app = self.app
        try:
            self._osd_state.config(text=app.state_lbl.cget("text"))
            self._osd_marquee.config(text=app.marquee.cget("text"))
            self._osd_cur.config(text=app.cur_lbl.cget("text"))
            self._osd_dur.config(text=app.dur_lbl.cget("text"))
            self._osd_rep.config(text=app.btn_rep.cget("text"), fg=app.btn_rep.cget("fg"),
                                 relief=app.btn_rep.cget("relief"))
            for src, dst in ((app.btn_play, self._osd_play), (app.btn_shuf, self._osd_shuf)):
                state = getattr(src, "_xzn_icon", None)
                if state and getattr(dst, "_xzn_icon", None) != state:
                    app._set_icon(dst, *state)
            if not self._osd_seek_dragging:
                self._osd_seek.set(app.seek.get())
        except Exception:
            _log_swallowed()

    def _show_osd(self):
        if self._osd is None:
            self._build_osd()
        if not self._osd_visible:
            self.refresh_osd()
            self._osd.place(relx=0.0, rely=1.0, anchor="sw", x=28, y=-28)
            self._osd.lift()
            self._osd_visible = True

    def _hide_osd(self):
        self._cancel_osd_timer()
        if self._osd is not None and self._osd_visible:
            self._osd.place_forget()
        self._osd_visible = False

    def _cancel_osd_timer(self):
        if self._osd_hide_job is not None:
            try:
                self.win.after_cancel(self._osd_hide_job)
            except Exception:
                _log_swallowed()
            self._osd_hide_job = None

    def _on_osd_motion(self, event=None):
        if not self._fullscreen or self.app is None:
            return
        try:
            y = self.win.winfo_pointery() - self.win.winfo_rooty()
            h = self.win.winfo_height()
        except Exception:
            return
        if not self._osd_visible:
            if y < h - self.OSD_EDGE_PX:
                return
            self._show_osd()
        # Every mouse movement while it is visible restarts the timer.
        self._cancel_osd_timer()
        self._osd_hide_job = self.win.after(self.OSD_HIDE_MS, self._hide_osd)

    def show(self):
        try:
            if not self.is_alive():
                return
            try:
                self.win.attributes("-alpha", 1.0)
            except Exception:
                _log_swallowed()

            # First show ever? Place next to the main window.
            self._position_next_to_main()
            if self._last_xy is not None:
                self._restore_xy(self._last_xy)     # place it before it appears

            self.win.deiconify()
            self.win.lift()

            # Restore the remembered position after deiconify, in case
            # the window manager reset it. Use after_idle so the WM has
            # already finished its own placement pass.
            if self._last_xy is not None:
                try:
                    self.win.after_idle(
                        lambda xy=self._last_xy: self._restore_xy(xy)
                    )
                except Exception:
                    self._restore_xy(self._last_xy)

            # If the canvas is empty (no frame shown yet), draw the idle
            # card so the user never sees a plain black rectangle.
            try:
                if not self.canvas.find_all():
                    title = ""
                    if self.app is not None:
                        try:
                            title = self.app.player.title_text or ""
                        except Exception:
                            title = ""
                    self._draw_idle_card("", title)
            except Exception:
                _log_swallowed()
        except Exception as e:
            print(f"[XZN] VideoWindow.show failed: {e}")

    def _user_close(self):
        """Closed via the window's X: stay hidden for the next videos too,
        until the user opens it again (VIDEO button or F)."""
        if self.app is not None:
            self.app._video_user_hidden = True
        self.hide()

    def hide(self):
        # Remember the position before withdrawing, so we can restore
        # it on the next show().
        if self._has_been_positioned:
            xy = self._get_xy()
            if xy is not None:
                self._last_xy = xy
        try:
            if self.is_alive():
                self.win.withdraw()
        except Exception:
            _log_swallowed()
        self._photo = None
        self._last_gen = -1
        self._scaled_cache = None

    def fit_to_video(self, native_w, native_h):
        """
        Resize the window for a video with the given native resolution.

        Crucially, the current (or remembered) window position is
        preserved, so switching between videos with different aspect
        ratios no longer causes the window to jump.
        """
        if native_w <= 0 or native_h <= 0:
            return
        try:
            sw = self.win.winfo_screenwidth()
            sh = self.win.winfo_screenheight()
        except Exception:
            return
        max_w = int(sw * 0.80)
        max_h = int(sh * 0.80)
        scale = min(max_w / native_w, max_h / native_h, 1.0)
        w = max(320, int(native_w * scale))
        h = max(200, int(native_h * scale))

        # Preserve position. Prefer the live position (window mapped),
        # fall back to the remembered one (window hidden).
        xy = self._get_xy()
        if xy is None:
            xy = self._last_xy

        if xy is not None:
            geom = f"{w}x{h}+{xy[0]}+{xy[1]}"
        else:
            # First ever call, before show() positions the window.
            geom = f"{w}x{h}"

        try:
            self.win.geometry(geom)
        except Exception:
            _log_swallowed()
        self._normal_geometry = geom

    def toggle_fullscreen(self, event=None):
        if self._fullscreen:
            self.exit_fullscreen()
        else:
            self.enter_fullscreen()

    def enter_fullscreen(self):
        if self._fullscreen:
            return
        try:
            self._normal_geometry = self.win.geometry()
            try:
                self.win.attributes("-alpha", 1.0)
            except Exception:
                _log_swallowed()
            if getattr(self, "frame", None) is not None:
                self.frame.suspend()
            self.win.attributes("-fullscreen", True)
            self._fullscreen = True
            # Keyboard focus to the video, so Space, arrows etc. work.
            self.win.focus_force()
        except Exception:
            _log_swallowed()

    def exit_fullscreen(self):
        if not self._fullscreen:
            return
        self._hide_osd()
        try:
            self.win.attributes("-fullscreen", False)
            if getattr(self, "frame", None) is not None:
                self.frame.resume()
            self.win.geometry(self._normal_geometry)
            try:
                self.win.attributes("-alpha", 1.0)
            except Exception:
                _log_swallowed()
        except Exception:
            _log_swallowed()
        self._fullscreen = False

    def show_placeholder(self, primary_text="", secondary_text=""):
        """
        Show the XZN idle card. Called when no video frame is available
        (start of playback, audio-only files, after stop).
        """
        self._photo = None
        self._last_gen = -1
        self._scaled_cache = None
        self._showing_idle_card = True
        self._idle_primary = primary_text
        self._idle_secondary = secondary_text
        self._draw_idle_card(primary_text, secondary_text)

    def _draw_idle_card(self, primary_text="", secondary_text=""):
        """
        Draw the placeholder card shown when no video frame is available
        (audio-only files, paused-at-start, or before the first frame).

        Layout:
            - Large centered XZN logo (xzn-logo.png). The logo already
              contains the "XZN" wordmark, so we do NOT print it again.
            - Fallback: if the logo file is missing, draw a simple "XZN"
              wordmark instead, so the window never looks broken.
            - Optional secondary line (track title / status) underneath,
              using the same font as the playlist (Courier New 9).
        """
        try:
            if not self.is_alive():
                return
            self.canvas.delete("all")
            w = max(self.canvas.winfo_width(), 10)
            h = max(self.canvas.winfo_height(), 10)
            cx, cy = w // 2, h // 2
        except Exception:
            return

        # Remember we're on the idle card, so the resize handler can
        # redraw it if the user resizes the window.
        self._showing_idle_card = True
        self._idle_primary = primary_text
        self._idle_secondary = secondary_text

        # --- Big centred logo (if the file exists) -----------------------
        logo_drawn = False
        logo_size = 0
        logo_path = resource_path(LOGO_FILENAME)
        if os.path.isfile(logo_path):
            try:
                logo_size = max(120, min(320, int(min(w, h) * 0.35)))
                logo_img = Image.open(logo_path).convert("RGBA")
                logo_img = logo_img.resize((logo_size, logo_size),
                                           Image.Resampling.LANCZOS)
                # PhotoImage must be kept alive on self, otherwise Tk
                # garbage-collects it and the canvas shows nothing.
                self._idle_logo_photo = ImageTk.PhotoImage(logo_img)
                self.canvas.create_image(
                    cx, cy - 25,
                    image=self._idle_logo_photo,
                    anchor="center",
                )
                logo_drawn = True
            except Exception as e:
                print(f"[XZN] VideoWindow idle logo failed: {e}")
                logo_drawn = False

        # --- Fallback wordmark, only if the logo is missing --------------
        # (The real logo already contains the "XZN" text, so we must not
        # draw the wordmark when the logo is present.)
        if not logo_drawn:
            wordmark_y = cy
            font_word = ("Helvetica", 32, "bold")
            shadow = "#000000"
            main = "#d9c4ff"
            for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2),
                           (-1, -1), (1, -1), (-1, 1), (1, 1)):
                self.canvas.create_text(
                    cx + dx, wordmark_y + dy,
                    text="XZN", font=font_word,
                    fill=shadow, anchor="center",
                )
            self.canvas.create_text(
                cx, wordmark_y,
                text="XZN", font=font_word,
                fill=main, anchor="center",
            )

        # --- Optional secondary line (track title / status) --------------
        # Uses the same font as the playlist (Courier New 9), placed
        # a bit further below the logo so it has room to breathe.
        if secondary_text:
            try:
                font_sec = ("Courier New", 9)
                max_chars = max(20, int(w / 8))
                text = secondary_text
                if len(text) > max_chars:
                    text = text[:max_chars - 1] + "…"

                if logo_drawn and logo_size > 0:
                    # Logo centre is cy - 15; add a generous gap below it
                    # so the text does not sit right against the artwork.
                    offset_y = cy - 15 + (logo_size // 2) + 60
                else:
                    offset_y = cy + 70

                self.canvas.create_text(
                    cx, offset_y,
                    text=text, font=font_sec,
                    fill="#9a94b0", anchor="center",
                )
            except Exception:
                _log_swallowed()

    def update_frame(self, img, gen):
        if img is None or not self.is_alive():
            return
        try:
            cw = max(self.canvas.winfo_width(), 10)
            ch = max(self.canvas.winfo_height(), 10)
        except Exception:
            return

        if self._scaled_cache is not None:
            cgen, csize, _cphoto = self._scaled_cache
            if cgen == gen and csize == (cw, ch):
                return

        iw, ih = img.size
        scale = min(cw / iw, ch / ih)
        nw = max(2, int(iw * scale))
        nh = max(2, int(ih * scale))

        try:
            photo = ImageTk.PhotoImage(img.resize((nw, nh), Image.Resampling.LANCZOS))
        except Exception as e:
            print(f"[XZN] Video frame PhotoImage failed: {e}")
            return

        self._photo = photo
        self._scaled_cache = (gen, (cw, ch), photo)
        self._last_gen = gen
        self._last_canvas_size = (cw, ch)
        # A real frame is now on the canvas — leave idle-card mode.
        self._showing_idle_card = False

        try:
            self.canvas.delete("all")
            self.canvas.create_image(cw // 2, ch // 2, image=self._photo, anchor="center")
        except Exception as e:
            print(f"[XZN] Video canvas draw failed: {e}")


# ------------------------------------------------------------------------
# License window (full license text)
# ------------------------------------------------------------------------
def license_window_text():
    """XZN's license followed by the third-party notices (if shipped)."""
    text = LICENSE_TEXT
    for p in (resource_path(os.path.join("licenses", "THIRD_PARTY_NOTICES.txt")),
              resource_path("THIRD_PARTY_NOTICES.txt")):
        try:
            with open(p, encoding="utf-8") as f:
                notices = f.read()
            folder = os.path.dirname(p) if os.path.basename(os.path.dirname(p)) == "licenses" \
                else os.path.join(os.path.dirname(p), "licenses")
            return (text + "\n\n" + "=" * 74 + "\n\n" + notices
                    + f"\nLicense texts: {folder}\n")
        except OSError:
            continue
    return text


def show_license_window(parent, palette, app=None):
    """
    Open a small window showing XZN's license and the third-party notices.
    Read-only, scrollable, matching the app's look.
    Registers itself with the app so the alpha slider affects it too.
    """
    # Only one license window: a second click on "License" closes it.
    if app is not None:
        old = getattr(app, "_license_win", None)
        try:
            if old is not None and old.winfo_exists():
                if old in app._extra_alpha_windows:
                    app._extra_alpha_windows.remove(old)
                old.destroy()
                app._license_win = None
                return None
        except Exception:
            _log_swallowed()
    p = palette
    win = XToplevel(parent)
    win.title("License – XZN")
    win.configure(bg=p["PANEL"])
    win.geometry("620x520")
    win.minsize(400, 300)
    win.transient(parent)
    apply_window_icon(win)

    # macOS: share the app's menubar with this Toplevel
    if app is not None:
        try:
            app._attach_macos_menu(win)
        except Exception:
            _log_swallowed()

    # --- Close handler that also unregisters the window -----------------
    def _close():
        if app is not None:
            try:
                if win in app._extra_alpha_windows:
                    app._extra_alpha_windows.remove(win)
            except Exception:
                _log_swallowed()
        try:
            win.destroy()
        except Exception:
            _log_swallowed()

    win.protocol("WM_DELETE_WINDOW", _close)

    # Footer FIRST, packed at the bottom, so it is always visible
    footer = tk.Frame(win, bg=p["PANEL"], padx=20, pady=14)
    footer.pack(side="bottom", fill="x")

    make_flat_button(footer, "Close", _close, palette=p,
                     padx=14, pady=4).pack(side="right")

    # Header (top)
    header = tk.Frame(win, bg=p["PANEL"], padx=20, pady=14)
    header.pack(side="top", fill="x")

    tk.Label(header, text="LICENSES",
             font=("Helvetica", 12, "bold"),
             bg=p["PANEL"], fg=p["ACCENT"]).pack(anchor="w")

    tk.Frame(win, bg=p["ACCENT_LO"], height=1).pack(
        side="top", fill="x", padx=20
    )

    # Body (fills the rest)
    body = tk.Frame(win, bg=p["PANEL"], padx=20, pady=14)
    body.pack(side="top", fill="both", expand=True)

    text_wrap = tk.Frame(body, bg=p["SUNKEN"], bd=0, highlightthickness=0)
    text_wrap.pack(fill="both", expand=True)

    txt = tk.Text(
        text_wrap,
        wrap="word",
        bg=p["SUNKEN"], fg=p["WHITE"],
        insertbackground=p["WHITE"],
        selectbackground=p["ACCENT"],
        selectforeground=p["WHITE"],
        relief="flat", bd=0, highlightthickness=0,
        font=("Courier New", 9),
        padx=14, pady=12,
    )
    txt.pack(side="left", fill="both", expand=True)

    sb = tk.Scrollbar(text_wrap, command=txt.yview,
                      bg=p["RAISED"], troughcolor=p["SUNKEN"],
                      activebackground=p["ACCENT"],
                      relief="flat", bd=0, highlightthickness=0,
                      width=12)
    sb.pack(side="right", fill="y")
    txt.config(yscrollcommand=sb.set)

    txt.insert("1.0", license_window_text())
    txt.config(state="disabled")

    win.bind("<Escape>", lambda e: _close())

    # Center on parent
    try:
        win.update_idletasks()
        mx = parent.winfo_rootx() + parent.winfo_width() // 2
        my = parent.winfo_rooty() + parent.winfo_height() // 2
        w = win.winfo_width()
        h = win.winfo_height()
        win.geometry(f"+{mx - w // 2}+{my - h // 2}")
    except Exception:
        _log_swallowed()

    # Register with the app so it participates in the alpha system,
    # then apply the current alpha immediately.
    if app is not None:
        try:
            app._extra_alpha_windows.append(win)
        except Exception:
            _log_swallowed()
        try:
            win.after(30, app._apply_alpha_to_windows)
        except Exception:
            _log_swallowed()
        app._license_win = win
        app._own_frame(win, "LICENSES", resizable=True)

    try:
        win.focus_set()
    except Exception:
        _log_swallowed()


# ------------------------------------------------------------------------
class InfoWindow:
    def __init__(self, master, palette, app):
        self.master = master
        self.app = app
        self.win = XToplevel(master)
        self.win.title("Info – XZN")
        self.win.configure(bg=palette["PANEL"])
        self.win.resizable(False, False)
        self.win.transient(master)
        apply_window_icon(self.win)

        # macOS: share the app's menubar with this Toplevel
        try:
            app._attach_macos_menu(self.win)
        except Exception:
            _log_swallowed()

        p = palette
        frame = tk.Frame(self.win, bg=p["PANEL"], padx=26, pady=22)
        frame.pack(fill="both", expand=True)

        # --- Logo + Title row ---
        title_row = tk.Frame(frame, bg=p["PANEL"])
        title_row.pack(anchor="w", fill="x")

        logo_path = resource_path(LOGO_FILENAME)
        if os.path.isfile(logo_path):
            try:
                logo_img = Image.open(logo_path).convert("RGBA")
                logo_img = logo_img.resize((64, 64), Image.Resampling.LANCZOS)
                logo_photo = ImageTk.PhotoImage(logo_img)
                logo_lbl = tk.Label(title_row, image=logo_photo,
                                    bg=p["PANEL"], bd=0,
                                    highlightthickness=0)
                logo_lbl.image = logo_photo  # keep reference
                logo_lbl.pack(side="left", padx=(0, 14))
            except Exception as e:
                print(f"[XZN] Info logo load failed: {e}")

        tk.Label(title_row, text="XENON-ZONES (XZN)",
                 font=("Helvetica", 15, "bold"),
                 bg=p["PANEL"], fg=p["ACCENT"]).pack(side="left", anchor="w")

        tk.Frame(frame, bg=p["ACCENT_LO"], height=1).pack(fill="x", pady=(8, 14))

        tk.Label(frame, text="Classic media player vibes and cyberpunk aesthetics.",
                 font=FONT_TAGLINE,
                 bg=p["PANEL"], fg=p["WHITE"],
                 justify="left", anchor="w",
                 wraplength=440).pack(anchor="w", pady=(0, 6))

        tk.Label(frame, text="No unnecessary clutter. Just music and videos.",
                 font=FONT_TAGLINE,
                 bg=p["PANEL"], fg=p["WHITE"],
                 justify="left", anchor="w",
                 wraplength=440).pack(anchor="w", pady=(0, 16))

        tk.Frame(frame, bg=p["ACCENT_LO"], height=1).pack(fill="x", pady=(0, 14))

        tk.Label(frame, text="Built with Python and a little help from AI.",
                 font=FONT_UI,
                 bg=p["PANEL"], fg=p["WHITE"],
                 justify="left", anchor="w",
                 wraplength=440).pack(anchor="w", pady=(0, 14))

        tk.Label(frame, text=f"Version {VERSION}",
                 font=FONT_UI,
                 bg=p["PANEL"], fg=p["GRAY"]).pack(anchor="w")

        tk.Label(frame, text="© 2026 Merecete",
                 font=FONT_UI,
                 bg=p["PANEL"], fg=p["GRAY"]).pack(anchor="w", pady=(2, 2))

        tk.Label(frame, text="Released under the BSD 3-Clause License.",
                 font=FONT_UI,
                 bg=p["PANEL"], fg=p["GRAY"]).pack(anchor="w", pady=(0, 16))

        # --- Button row: License + Close ---
        btn_row = tk.Frame(frame, bg=p["PANEL"])
        btn_row.pack(anchor="e", fill="x")

        make_flat_button(
            btn_row, "License",
            lambda: show_license_window(self.win, p, self.app),
            palette=p, padx=10, pady=4
        ).pack(side="left")

        # Opens xzn.log, e.g. to attach it to a bug report.
        if LOG_PATH:
            make_flat_button(
                btn_row, "Log",
                lambda: open_with_system(LOG_PATH),
                palette=p, padx=10, pady=4
            ).pack(side="left", padx=(6, 0))

        # --- Close handler that also unregisters ------------------------
        def _close_info():
            try:
                if self.win in self.app._extra_alpha_windows:
                    self.app._extra_alpha_windows.remove(self.win)
            except Exception:
                _log_swallowed()
            try:
                self.win.destroy()
            except Exception:
                _log_swallowed()

        make_flat_button(
            btn_row, "Close",
            _close_info,
            palette=p, padx=14, pady=4
        ).pack(side="right")

        self.win.protocol("WM_DELETE_WINDOW", _close_info)
        self.win.bind("<Escape>", lambda e: _close_info())

        self.win.update_idletasks()
        mx = master.winfo_rootx() + master.winfo_width() // 2
        my = master.winfo_rooty() + master.winfo_height() // 2
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        self.win.geometry(f"+{mx - w // 2}+{my - h // 2}")

        # Register with the app for alpha participation
        try:
            self.app._extra_alpha_windows.append(self.win)
        except Exception:
            _log_swallowed()


# ------------------------------------------------------------------------
# Keyboard & mouse reference (F1)
# ------------------------------------------------------------------------
SHORTCUTS = [
    ("PLAYBACK", [
        ("Space",       "Play / Pause"),
        ("← / →",       "Seek 5 s back / forward"),
        ("↑ / ↓",       "Volume up / down"),
        ("M",           "Mute"),
        ("N",           "Next track"),
        ("P",           "Previous track (or restart the current one)"),
        ("Media keys",  "Play/Pause, Next, Previous, Stop"),
    ]),
    ("WINDOWS", [
        ("E",           "Equalizer"),
        ("C",           "Color scheme"),
        ("F",           "Video fullscreen on / off"),
        ("Ctrl+W",      "Mini player on / off"),
        ("Ctrl+Shift+T", "XZN title bar / system title bar"),
        ("Esc",         "Close window / leave fullscreen"),
        ("F1",          "This overview"),
    ]),
    ("PLAYLIST", [
        ("Type",        "Search (mouse over the playlist)"),
        ("↑ / ↓",       "Previous / next search hit"),
        ("Enter",       "Play search hit"),
        ("Double-click", "Play track"),
        ("Right-click", "Edit tags (also Ctrl+click)" if IS_MAC else "Edit tags"),
        ("Shift+click", "Select a range"),
        ("Drag & drop", "Add files and folders"),
    ]),
    ("MOUSE", [
        ("Click XZN",   "Mini player on / off"),
        ("Wheel",       "Fine steps on sliders, 5 s on the timeline"),
        ("Double-click video", "Fullscreen"),
        ("Bottom edge", "Controls in video fullscreen"),
        ("Right-click BG", "Remove background image"),
    ]),
]


class ShortcutsWindow:
    """Reference of all keys and mouse actions. Opened and closed with
    F1 (or the Close button / Esc). Follows the color scheme and the
    window alpha like every other XZN window."""

    def __init__(self, master, app):
        self.app = app
        p = app.palette
        self.win = XToplevel(master)
        self.win.title("Shortcuts – XZN")
        self.win.configure(bg=p["PANEL"])
        self.win.resizable(False, False)
        self.win.transient(master)
        apply_window_icon(self.win)
        try:
            app._attach_macos_menu(self.win)
        except Exception:
            _log_swallowed()

        frame = tk.Frame(self.win, bg=p["PANEL"], padx=22, pady=18)
        frame.pack(fill="both", expand=True)

        tk.Label(frame, text="KEYS & MOUSE", font=("Helvetica", 15, "bold"),
                 bg=p["PANEL"], fg=p["ACCENT"]).pack(anchor="w")
        tk.Frame(frame, bg=p["ACCENT_LO"], height=1).pack(fill="x", pady=(8, 10))

        # Two columns of sections so the window stays compact.
        cols = tk.Frame(frame, bg=p["PANEL"])
        cols.pack(fill="both", expand=True)
        half = (len(SHORTCUTS) + 1) // 2
        for ci, sections in enumerate((SHORTCUTS[:half], SHORTCUTS[half:])):
            col = tk.Frame(cols, bg=p["PANEL"])
            col.grid(row=0, column=ci, sticky="nw", padx=(0, 22) if ci == 0 else 0)
            r = 0
            for title, rows in sections:
                tk.Label(col, text=title, font=("Courier New", 8, "bold"),
                         bg=p["PANEL"], fg=p["CYAN"]).grid(
                    row=r, column=0, columnspan=2, sticky="w", pady=(0 if r == 0 else 10, 3))
                r += 1
                for key, desc in rows:
                    tk.Label(col, text=key, font=("Courier New", 9, "bold"),
                             bg=p["SUNKEN"], fg=p["ACCENT"], padx=6, pady=1).grid(
                        row=r, column=0, sticky="w", pady=1)
                    tk.Label(col, text=desc, font=FONT_UI, bg=p["PANEL"],
                             fg=p["WHITE"], anchor="w").grid(
                        row=r, column=1, sticky="w", padx=(8, 0), pady=1)
                    r += 1

        tk.Frame(frame, bg=p["ACCENT_LO"], height=1).pack(fill="x", pady=(12, 10))
        btn_row = tk.Frame(frame, bg=p["PANEL"])
        btn_row.pack(fill="x")
        tk.Label(btn_row, text="F1 or Esc closes this window.", font=FONT_UI,
                 bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        make_flat_button(btn_row, "Close", self.close, palette=p,
                         padx=14, pady=4).pack(side="right")

        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", lambda e: self.close())

        self.win.update_idletasks()
        mx = master.winfo_rootx() + master.winfo_width() // 2
        my = master.winfo_rooty() + master.winfo_height() // 2
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        self.win.geometry(f"+{max(0, mx - w // 2)}+{max(0, my - h // 2)}")
        try:
            app._extra_alpha_windows.append(self.win)
        except Exception:
            _log_swallowed()
        # Take the keyboard focus right away, so Esc works without first
        # clicking into the window (F1 works from anywhere anyway).
        try:
            self.win.lift()
            self.win.focus_force()
        except Exception:
            _log_swallowed()

    def is_alive(self):
        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def close(self):
        try:
            if self.win in self.app._extra_alpha_windows:
                self.app._extra_alpha_windows.remove(self.win)
        except Exception:
            _log_swallowed()
        try:
            self.win.destroy()
        except Exception:
            _log_swallowed()


# ------------------------------------------------------------------------
class ThemeWindow:
    def __init__(self, master, app):
        self.app = app
        self.master = master
        self.win = XToplevel(master)
        self.win.title("Color Scheme")
        self.win.configure(bg=app.palette["PANEL"])
        self.win.resizable(False, False)
        self.win.transient(master)
        apply_window_icon(self.win)

        # macOS: share the app's menubar with this Toplevel
        try:
            app._attach_macos_menu(self.win)
        except Exception:
            _log_swallowed()

        p = app.palette
        frame = tk.Frame(self.win, bg=p["PANEL"], padx=18, pady=16)
        frame.pack(fill="both", expand=True)

        # Two columns so the window stays compact: presets on the left,
        # custom color and button style on the right.
        cols = tk.Frame(frame, bg=p["PANEL"])
        cols.pack(fill="x")
        left = tk.Frame(cols, bg=p["PANEL"])
        left.pack(side="left", anchor="n")
        right = tk.Frame(cols, bg=p["PANEL"])
        right.pack(side="left", anchor="n", padx=(24, 0))

        tk.Label(left, text="Accent Color",
                 font=("Helvetica", 12, "bold"),
                 bg=p["PANEL"], fg=p["ACCENT"]).pack(anchor="w", pady=(0, 4))

        grid = tk.Frame(left, bg=p["PANEL"])
        grid.pack(fill="x")

        self.swatches = []
        cols = 3
        for i, (name, color) in enumerate(PRESET_COLORS):
            row = i // cols
            col = i % cols
            cell = tk.Frame(grid, bg=p["PANEL"], padx=4, pady=4)
            cell.grid(row=row, column=col, sticky="nsew")

            border_color = p["ACCENT"] if color.lower() == app.accent.lower() else p["SUNKEN"]
            border = tk.Frame(cell, bg=border_color, padx=2, pady=2)
            border.pack()

            swatch = tk.Canvas(border, width=42, height=42, bg=color,
                               highlightthickness=0, bd=0)
            swatch.pack()
            swatch.bind("<Button-1>", lambda e, c=color: self._pick(c))
            self.swatches.append((color, border))

        # --- Custom color: hue strip + shade strip -------------------------
        import colorsys
        self._colorsys = colorsys
        tk.Label(right, text="Custom Color", font=("Helvetica", 12, "bold"),
                 bg=p["PANEL"], fg=p["ACCENT"]).pack(anchor="w", pady=(0, 4))
        r, g, b = (v / 255 for v in hex_to_rgb(app.accent))
        self._hue, self._light, _sat = colorsys.rgb_to_hls(r, g, b)
        self._light = min(0.94, max(0.06, self._light))
        self._strip_w, self._strip_h = 162, 16
        self.hue_canvas = tk.Canvas(right, width=self._strip_w, height=self._strip_h,
                                    highlightthickness=1, highlightbackground=p["SUNKEN"],
                                    bd=0, cursor="hand2")
        self.hue_canvas.pack(anchor="w")
        self.shade_canvas = tk.Canvas(right, width=self._strip_w, height=self._strip_h,
                                      highlightthickness=1, highlightbackground=p["SUNKEN"],
                                      bd=0, cursor="hand2")
        self.shade_canvas.pack(anchor="w", pady=(6, 0))
        for cv, fn in ((self.hue_canvas, self._on_hue), (self.shade_canvas, self._on_shade)):
            cv.bind("<Button-1>", fn)
            cv.bind("<B1-Motion>", fn)
        # mouse wheel moves the marker, like the other sliders
        for cv, which in ((self.hue_canvas, "hue"), (self.shade_canvas, "shade")):
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                cv.bind(seq, lambda e, w=which: self._on_strip_wheel(e, w))

        crow = tk.Frame(right, bg=p["PANEL"])
        crow.pack(fill="x", pady=(8, 0))
        is_custom = app.accent.lower() not in {c.lower() for _n, c in PRESET_COLORS}
        self.custom_border = tk.Frame(crow, bg=p["ACCENT"] if is_custom else p["SUNKEN"], padx=2, pady=2)
        self.custom_border.pack(side="left")
        self.preview = tk.Canvas(self.custom_border, width=42, height=24, highlightthickness=0, bd=0)
        self.preview.pack()
        self.hex_lbl = tk.Label(crow, text="", font=("Courier New", 10, "bold"),
                                bg=p["PANEL"], fg=p["GRAY"])
        self.hex_lbl.pack(side="left", padx=(8, 0))
        self._strip_images = {}
        self._draw_strips()

        # --- Button style: each choice shown in its own look -------------
        tk.Label(right, text="Button Style", font=("Helvetica", 12, "bold"),
                 bg=p["PANEL"], fg=p["ACCENT"]).pack(anchor="w", pady=(14, 4))
        srow = tk.Frame(right, bg=p["PANEL"])
        srow.pack(anchor="w")
        self.style_buttons = {}
        for name in BUTTON_STYLES:
            current = name == BUTTON_STYLE
            bg = button_bg(p, style=name)
            b = tk.Label(srow, text=name, font=FONT_UI_B, bg=bg,
                         fg=p["ACCENT"] if current else p["WHITE"],
                         padx=8, pady=3, cursor="hand2")
            style_button(b, p, active=current, style=name)
            b._xzn_own_style = name            # always shown in its own look
            b.pack(side="left", padx=(0, 6))
            b.bind("<Button-1>", lambda e, n=name: self._pick_style(n))
            b.bind("<Enter>", lambda e, w=b, c=bg: w.config(bg=lighten(c, 0.15)), add="+")
            b.bind("<Leave>", lambda e, w=b, c=bg: w.config(bg=c), add="+")
            self.style_buttons[name] = b

        btn_row = tk.Frame(frame, bg=p["PANEL"])
        btn_row.pack(fill="x", pady=(14, 0))

        # Apply sets the custom color; the default theme is the first preset.
        make_flat_button(btn_row, "Apply", lambda: self._pick(self._custom_color()),
                         palette=p, padx=10, pady=4).pack(side="left")
        make_flat_button(btn_row, "Close", self.win.destroy, palette=p,
                         padx=10, pady=4).pack(side="right")

        self.win.update_idletasks()
        mx = master.winfo_rootx() + master.winfo_width() // 2
        my = master.winfo_rooty() + master.winfo_height() // 2
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        self.win.geometry(f"+{mx - w // 2}+{my - h // 2}")
        self.win.bind("<Escape>", lambda e: self.win.destroy())

    # --- custom color helpers -------------------------------------------
    def _custom_color(self, hue=None, light=None):
        h = self._hue if hue is None else hue
        l = self._light if light is None else light
        r, g, b = self._colorsys.hls_to_rgb(h, l, 1.0)
        return rgb_to_hex((int(r * 255), int(g * 255), int(b * 255)))

    def _strip_photo(self, key, colors):
        img = Image.new("RGB", (self._strip_w, self._strip_h))
        d = ImageDraw.Draw(img)
        for x, c in enumerate(colors):
            d.line([(x, 0), (x, self._strip_h)], fill=c)
        photo = ImageTk.PhotoImage(img)
        self._strip_images[key] = photo          # keep a reference
        return photo

    def _marker(self, cv, frac):
        x = int(frac * (self._strip_w - 1))
        cv.create_rectangle(x - 2, 0, x + 2, self._strip_h, outline="#000000", width=1)
        cv.create_rectangle(x - 1, 1, x + 1, self._strip_h - 1, outline="#ffffff", width=1)

    def _draw_strips(self):
        w = self._strip_w
        hues = [self._custom_color(hue=x / (w - 1), light=0.6) for x in range(w)]
        shades = [self._custom_color(light=0.06 + 0.88 * x / (w - 1)) for x in range(w)]
        for cv, key, cols, frac in ((self.hue_canvas, "hue", hues, self._hue),
                                    (self.shade_canvas, "shade", shades, (self._light - 0.06) / 0.88)):
            cv.delete("all")
            cv.create_image(0, 0, anchor="nw", image=self._strip_photo(key, cols))
            self._marker(cv, frac)
        color = self._custom_color()
        self.preview.config(bg=color)
        self.hex_lbl.config(text=color.upper())

    def _frac(self, event):
        return min(1.0, max(0.0, event.x / float(self._strip_w - 1)))

    def _on_hue(self, event):
        self._hue = self._frac(event)
        self._draw_strips()

    def _on_shade(self, event):
        self._light = 0.06 + 0.88 * self._frac(event)
        self._draw_strips()

    WHEEL_STEP = 0.01          # one wheel notch = 1 % of the strip

    def _on_strip_wheel(self, event, which):
        """Wheel up/right = marker to the right. The hue strip wraps around
        (red is at both ends), the shade strip stops at its ends."""
        if getattr(event, "num", None) == 4:
            step = 1
        elif getattr(event, "num", None) == 5:
            step = -1
        else:
            step = 1 if getattr(event, "delta", 0) > 0 else -1
        if which == "hue":
            self._hue = (self._hue + step * self.WHEEL_STEP) % 1.0
        else:
            frac = (self._light - 0.06) / 0.88 + step * self.WHEEL_STEP
            self._light = 0.06 + 0.88 * min(1.0, max(0.0, frac))
        self._draw_strips()
        return "break"

    def _pick(self, color):
        try:
            self.win.destroy()
        except Exception:
            _log_swallowed()
        self.app.apply_accent(color, persist=True, rebuild=True)

    def _pick_style(self, name):
        """New button style for everything; the window opens again right
        away, so the styles can be compared."""
        if name == BUTTON_STYLE:
            return
        try:
            self.win.destroy()
        except Exception:
            _log_swallowed()
        self.app.set_button_style(name)
        self.app.root.after(50, self.app.show_theme)

# ------------------------------------------------------------------------
# ------------------------------------------------------------------------
# Button icons
# ------------------------------------------------------------------------
# Drawn with PIL instead of Unicode symbols: symbol glyphs look different
# (or are missing) depending on platform and font, drawn icons are crisp
# everywhere and take the theme colors. Drawn 4x larger, then scaled down
# for smooth edges. Coordinates below are on a 0..100 grid.

def draw_icon(name, size, color):
    """Return a size x size RGBA PIL image of the named icon."""
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rgb = hex_to_rgb(color) + (255,)

    def P(*pts):
        return [(x * s / 100.0, y * s / 100.0) for x, y in pts]

    def box(x0, y0, x1, y1):
        return [x0 * s / 100.0, y0 * s / 100.0, x1 * s / 100.0, y1 * s / 100.0]

    w = max(1, int(s * 0.09))          # stroke width

    def arrow_line(pts, head=True):
        d.line(P(*pts), fill=rgb, width=w, joint="curve")
        if head:
            (x0, y0), (x1, y1) = pts[-2], pts[-1]
            ang = np.arctan2(y1 - y0, x1 - x0)
            L, spread = 16, 0.55
            a = (x1 - L * np.cos(ang - spread), y1 - L * np.sin(ang - spread))
            b = (x1 - L * np.cos(ang + spread), y1 - L * np.sin(ang + spread))
            d.polygon(P((x1 + 4 * np.cos(ang), y1 + 4 * np.sin(ang)), a, b), fill=rgb)

    if name == "play":
        d.polygon(P((24, 14), (24, 86), (84, 50)), fill=rgb)
    elif name == "pause":
        d.rectangle(box(22, 14, 42, 86), fill=rgb)
        d.rectangle(box(58, 14, 78, 86), fill=rgb)
    elif name == "stop":
        d.rectangle(box(20, 20, 80, 80), fill=rgb)
    elif name == "prev":
        d.rectangle(box(16, 18, 28, 82), fill=rgb)
        d.polygon(P((84, 18), (84, 82), (32, 50)), fill=rgb)
    elif name == "next":
        d.rectangle(box(72, 18, 84, 82), fill=rgb)
        d.polygon(P((16, 18), (16, 82), (68, 50)), fill=rgb)
    elif name == "shuffle":
        arrow_line([(8, 28), (30, 28), (62, 72), (88, 72)])
        arrow_line([(8, 72), (30, 72), (62, 28), (88, 28)])
    elif name == "eq":
        for x, knob in ((22, 62), (50, 30), (78, 52)):
            d.line(P((x, 12), (x, 88)), fill=rgb, width=max(1, w // 2))
            d.rectangle(box(x - 11, knob - 7, x + 11, knob + 7), fill=rgb)
    elif name in ("volume", "mute"):
        d.polygon(P((10, 36), (28, 36), (50, 16), (50, 84), (28, 64), (10, 64)), fill=rgb)
        if name == "volume":
            d.arc(box(40, 30, 66, 70), start=-55, end=55, fill=rgb, width=w)
            d.arc(box(42, 14, 88, 86), start=-55, end=55, fill=rgb, width=w)
        else:
            d.line(P((62, 34), (90, 66)), fill=rgb, width=w)
            d.line(P((62, 66), (90, 34)), fill=rgb, width=w)
    elif name == "palette":
        # painter's palette: solid shape with paint wells and a thumb notch
        clear = (0, 0, 0, 0)
        d.ellipse(box(6, 10, 94, 90), fill=rgb)
        for cx, cy in ((30, 36), (50, 25), (71, 34), (27, 60)):
            d.ellipse(box(cx - 8, cy - 8, cx + 8, cy + 8), fill=clear)
        d.ellipse(box(58, 60, 100, 102), fill=clear)
        d.ellipse(box(50, 52, 66, 68), fill=clear)
    elif name == "minimize":
        d.rectangle(box(22, 58, 78, 66), fill=rgb)
    elif name == "close":
        d.line(P((24, 24), (76, 76)), fill=rgb, width=max(1, int(w * 0.8)))
        d.line(P((76, 24), (24, 76)), fill=rgb, width=max(1, int(w * 0.8)))
    elif name == "back":                 # file browser: previous folder
        d.polygon(P((16, 50), (50, 18), (50, 38), (84, 38), (84, 62), (50, 62), (50, 82)), fill=rgb)
    elif name == "up":                   # file browser: parent folder
        d.polygon(P((50, 14), (84, 50), (62, 50), (62, 86), (38, 86), (38, 50), (16, 50)), fill=rgb)
    return img.resize((size, size), Image.Resampling.LANCZOS)


class Tooltip:
    """Small explanation shown after hovering over a widget for a moment."""

    DELAY_MS = 600

    def __init__(self, widget, text, palette):
        self.widget, self.text, self.palette = widget, text, palette
        self._job = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, event=None):
        self._cancel()
        try:
            self._job = self.widget.after(self.DELAY_MS, self._show)
        except Exception:
            _log_swallowed()

    def _cancel(self):
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except Exception:
                _log_swallowed()
            self._job = None

    def _show(self):
        self._job = None
        if self._tip is not None:
            return
        text = self.text() if callable(self.text) else self.text
        if not text:
            return
        p = self.palette
        try:
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            try:
                tip.attributes("-topmost", True)
            except Exception:
                _log_swallowed()
            tk.Label(tip, text=text, font=FONT_UI, bg=p["SUNKEN"], fg=p["WHITE"],
                     padx=7, pady=3, bd=0, highlightthickness=1,
                     highlightbackground=p["ACCENT_LO"]).pack()
            x = self.widget.winfo_rootx()
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            tip.geometry(f"+{x}+{y}")
            self._tip = tip
        except Exception:
            _log_swallowed()

    def _hide(self, event=None):
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                _log_swallowed()
            self._tip = None


# ------------------------------------------------------------------------
CD_FORMAT_TIPS = {
    "MP3": "MP3: plays everywhere (lossy)",
    "OGG": "Ogg Vorbis: open format (lossy)",
    "OPUS": "Opus: best quality for its size (lossy)",
    "AAC": "AAC (.m4a): good for Apple devices (lossy)",
    "FLAC": "FLAC: lossless, compressed",
    "ALAC": "ALAC (.m4a): Apple Lossless",
    "WAV": "WAV: lossless, uncompressed",
    "AIFF": "AIFF: lossless, uncompressed (Apple)",
    "WV": "WavPack: lossless, compressed",
}


class FlatOptionMenu:
    """
    Cross-platform replacement for tk.OptionMenu.

    wheel=True: the mouse wheel also steps through the values without
    opening the list (down = next, up = previous). tip: tooltip text or
    a function returning it.
    """
    def __init__(self, parent, var, options, palette, width=10, on_change=None,
                 wheel=False, tip=None):
        self.palette = palette
        self.var = var
        self.options = list(options)
        self.on_change = on_change
        self._popup = None

        bg_color = button_bg(palette)
        fg_color = palette["WHITE"]

        self.btn = tk.Label(
            parent, text=var.get(),
            bg=bg_color, fg=fg_color,
            font=FONT_UI_B, padx=8, pady=3,
            relief="raised", bd=1, cursor="hand2",
            width=width, anchor="w",
        )
        self.btn.bind("<Button-1>", self._open)
        register_button(self.btn, palette)
        self.btn._xzn_menu = self
        if wheel:
            self.btn.bind("<MouseWheel>", lambda e: self.step(1 if e.delta < 0 else -1))
            self.btn.bind("<Button-4>", lambda e: self.step(-1))
            self.btn.bind("<Button-5>", lambda e: self.step(1))
        if tip:
            Tooltip(self.btn, tip, palette)

        try:
            self.var.trace_add("write", lambda *a: self._update_text())
        except Exception:
            try:
                self.var.trace("w", lambda *a: self._update_text())
            except Exception:
                _log_swallowed()

    def _update_text(self):
        try:
            self.btn.config(text=self.var.get())
        except Exception:
            _log_swallowed()

    def step(self, n):
        """Move n places through the values (wraps around)."""
        if not self.options or self._popup is not None:
            return "break"
        cur = self.var.get()
        i = self.options.index(cur) if cur in self.options else -n
        value = self.options[(i + n) % len(self.options)]
        self.var.set(value)
        self._update_text()
        if self.on_change is not None:
            try:
                self.on_change(value)
            except Exception:
                _log_swallowed()
        return "break"

    def set_enabled(self, on):
        """Gray text when the value does not apply (still changeable)."""
        try:
            self.btn.config(fg=self.palette["WHITE"] if on else self.palette["GRAY"])
        except Exception:
            _log_swallowed()

    def grid(self, **kwargs):
        self.btn.grid(**kwargs)
        return self

    def pack(self, **kwargs):
        self.btn.pack(**kwargs)
        return self

    def _open(self, event=None):
        if self._popup is not None:
            return
        p = self.palette

        self._popup = tk.Toplevel(self.btn)
        self._popup.overrideredirect(True)
        self._popup.configure(bg=p["ACCENT_LO"])
        try:
            self._popup.attributes("-topmost", True)
        except Exception:
            _log_swallowed()

        inner = tk.Frame(self._popup, bg=p["RAISED"], bd=0, highlightthickness=0)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        for opt in self.options:
            item = tk.Label(
                inner, text=opt, font=FONT_UI,
                bg=p["RAISED"], fg=p["WHITE"],
                anchor="w", padx=14, pady=4, cursor="hand2",
            )
            item.pack(fill="x")
            item.bind("<Enter>", lambda e, w=item: w.config(bg=p["ACCENT"], fg=p["WHITE"]))
            item.bind("<Leave>", lambda e, w=item: w.config(bg=p["RAISED"], fg=p["WHITE"]))
            item.bind("<Button-1>", lambda e, o=opt: self._select(o))

        x = self.btn.winfo_rootx()
        y = self.btn.winfo_rooty() + self.btn.winfo_height()
        self._popup.geometry(f"+{x}+{y}")

        try:
            self._popup.focus_set()
        except Exception:
            _log_swallowed()

        self._popup.bind("<FocusOut>", lambda e: self._close())
        self._popup.bind("<Escape>", lambda e: self._close())
        self.btn.bind_all("<Button-1>", self._on_global_click, add="+")

    def _on_global_click(self, event):
        if self._popup is None:
            return
        try:
            w = self.btn.winfo_containing(event.x_root, event.y_root)
        except Exception:
            w = None
        p = w
        while p is not None:
            if p is self._popup:
                return
            try:
                p = p.master
            except Exception:
                p = None
        self._close()

    def _select(self, value):
        try:
            self.var.set(value)
        except Exception:
            _log_swallowed()
        if self.on_change is not None:
            try:
                self.on_change(value)
            except Exception:
                _log_swallowed()
        self._close()

    def _close(self):
        if self._popup is None:
            return
        try:
            self.btn.unbind_all("<Button-1>")
        except Exception:
            _log_swallowed()
        try:
            self._popup.destroy()
        except Exception:
            _log_swallowed()
        self._popup = None


# ------------------------------------------------------------------------
def _bind_scale_wheel(scale, callback, lo=-12.0, hi=12.0, step=0.5, round_to=0.5):
    """
    Attach mouse-wheel control to a vertical tk.Scale.

    The wheel-up direction always means "increase the value" (i.e. more
    dB / louder), regardless of the scale's from_/to order. This matches
    the expected behaviour after the scale was set to from_=12, to=-12
    (so that the value at the top is +12 dB).

    round_to controls snapping precision:
        - 0.5 for dB sliders (EQ bands, preamp)  → half-dB steps
        - 1.0 for integer sliders (volume, balance, alpha) → whole steps
        - 0   disables snapping entirely

    Important: tk.Scale.set() does NOT fire the widget's `command`
    callback, so we call it manually. Without this, the value would
    change visually but neither the player nor the persistence layer
    would ever hear about it.
    """
    def _round_val(v):
        if round_to <= 0:
            return v
        return round(v / round_to) * round_to

    def _on_wheel(event):
        # Linux uses Button-4/5, Windows/macOS use event.delta
        if getattr(event, "num", None) == 4:
            delta = +1
        elif getattr(event, "num", None) == 5:
            delta = -1
        else:
            delta = +1 if getattr(event, "delta", 0) > 0 else -1

        try:
            current = float(scale.get())
        except Exception:
            return "break"

        new_val = _round_val(current + delta * step)
        new_val = max(lo, min(hi, new_val))

        if new_val == current:
            return "break"

        try:
            scale.set(new_val)
        except Exception:
            return "break"

        try:
            callback(new_val)
        except Exception as e:
            print(f"[XZN] wheel callback failed: {e}")

        return "break"

    scale.bind("<MouseWheel>", _on_wheel)   # Windows / macOS
    scale.bind("<Button-4>", _on_wheel)     # Linux scroll up
    scale.bind("<Button-5>", _on_wheel)     # Linux scroll down


# ------------------------------------------------------------------------
class EqualizerWindow:
    def __init__(self, master, app):
        self.app = app
        self.master = master
        self.palette = app.palette
        self.win = XToplevel(master)
        self.win.title("Equalizer – XZN")
        self.win.configure(bg=self.palette["PANEL"])
        self.win.resizable(False, False)
        self.win.transient(master)
        apply_window_icon(self.win)

        # macOS: share the app's menubar with this Toplevel
        try:
            app._attach_macos_menu(self.win)
        except Exception:
            _log_swallowed()

        self._syncing = False

        p = self.palette

        header = tk.Frame(self.win, bg=p["PANEL"])
        header.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(header, text="10-BAND EQUALIZER",
                 font=("Courier New", 11, "bold"),
                 bg=p["PANEL"], fg=p["ACCENT"]).pack(side="left")

        self.btn_on = make_flat_button(header, "ON", self._toggle_on,
                                       palette=p, width=4,
                                       padx=6, pady=3)
        self.btn_on.pack(side="right")

        tk.Label(header, text="Preamp",
                 font=FONT_UI, bg=p["PANEL"], fg=p["GRAY"]).pack(side="right", padx=(0, 6))

        body = tk.Frame(self.win, bg=p["PANEL"])
        body.pack(fill="both", expand=True, padx=10, pady=(0, 6))

        pre_box = tk.Frame(body, bg=p["PANEL"])
        pre_box.pack(side="left", padx=(0, 8))
        tk.Label(pre_box, text="PRE", font=("Courier New", 8, "bold"),
                 bg=p["PANEL"], fg=p["CYAN"]).pack()

        # NOTE: from_=12, to=-12 so that +12 dB is at the top and
        # -12 dB is at the bottom. Vertical tk.Scale puts from_ at
        # the top and to at the bottom; with from_ < to it would be
        # inverted (bug: pulling the slider down made it LOUDER).
        self.pre_scale = tk.Scale(pre_box, from_=12, to=-12, orient="vertical",
                                  length=200, resolution=0.5, showvalue=True,
                                  bg=p["PANEL"], fg=p["ACCENT"],
                                  troughcolor=p["SUNKEN"],
                                  highlightthickness=0, sliderrelief="flat",
                                  font=("Courier New", 7),
                                  takefocus=0,
                                  command=self._on_preamp)
        self.pre_scale.set(getattr(app, "_eq_preamp", 0.0))
        self.pre_scale.pack()

        # Mouse-wheel control for the preamp
        _bind_scale_wheel(self.pre_scale, self._on_preamp, -12.0, 12.0, 0.5)

        self.band_scales = []
        for i, (freq, label) in enumerate(zip(EQ_BANDS, EQ_BAND_LABELS)):
            col = tk.Frame(body, bg=p["PANEL"])
            col.pack(side="left", padx=1)
            tk.Label(col, text=label, font=("Courier New", 8, "bold"),
                     bg=p["PANEL"], fg=p["CYAN"]).pack()

            # Same from_/to flip as the preamp: +12 at top, -12 at bottom.
            sc = tk.Scale(col, from_=12, to=-12, orient="vertical",
                          length=180, resolution=0.5, showvalue=False,
                          bg=p["PANEL"], fg=p["ACCENT"],
                          troughcolor=p["SUNKEN"],
                          highlightthickness=0, sliderrelief="flat",
                          width=14,
                          takefocus=0,
                          command=lambda v, idx=i: self._on_band(idx, v))
            sc.set(getattr(app, "_eq_gains", [0.0]*len(EQ_BANDS))[i])
            sc.pack()
            self.band_scales.append(sc)

            # Mouse-wheel control for each band
            _bind_scale_wheel(
                sc,
                (lambda v, idx=i: self._on_band(idx, v)),
                -12.0, 12.0, 0.5,
            )

        preset_row = tk.Frame(self.win, bg=p["PANEL"])
        preset_row.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(preset_row, text="Preset:",
                 font=FONT_UI, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")

        self.preset_var = tk.StringVar(value="Flat")
        preset_menu = FlatOptionMenu(preset_row, self.preset_var,
                                     list(EQ_PRESETS.keys()),
                                     palette=p, width=12,
                                     on_change=self._apply_preset)
        preset_menu.pack(side="left", padx=(6, 0))

        footer = tk.Frame(self.win, bg=p["PANEL"])
        footer.pack(fill="x", padx=10, pady=(0, 10))
        make_flat_button(footer, "Reset", self._reset, palette=p,
                         padx=10, pady=3).pack(side="left")
        # Volume leveling via ReplayGain tags (see read_replaygain).
        self.btn_level = make_flat_button(footer, "", self._toggle_level,
                                          palette=p, padx=10, pady=3)
        self.btn_level.pack(side="left", padx=(6, 0))
        self._sync_level_button()
        make_flat_button(footer, "Close", self.win.destroy, palette=p,
                         padx=10, pady=3).pack(side="right")

        self._sync_on_button()

        self.win.update_idletasks()
        mx = master.winfo_rootx() + master.winfo_width() // 2
        my = master.winfo_rooty() + master.winfo_height() // 2
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        self.win.geometry(f"+{mx - w // 2}+{my - h // 2}")
        self.win.bind("<Escape>", lambda e: self.win.destroy())

    def _sync_on_button(self):
        en = bool(getattr(self.app, "_eq_enabled", True))
        self.btn_on.config(text="ON" if en else "OFF",
                           fg=self.palette["ACCENT"] if en else self.palette["GRAY"])
        style_button(self.btn_on, self.palette, active=en)

    def _toggle_on(self):
        en = not bool(getattr(self.app, "_eq_enabled", True))
        self.app.set_eq_enabled(en)
        self._sync_on_button()

    def _sync_level_button(self):
        en = bool(getattr(self.app, "_replaygain", True))
        self.btn_level.config(text="Level: ON" if en else "Level: OFF",
                              fg=self.palette["ACCENT"] if en else self.palette["GRAY"])

    def _toggle_level(self):
        self.app.set_replaygain(not bool(getattr(self.app, "_replaygain", True)))
        self._sync_level_button()

    def _on_preamp(self, v):
        if self._syncing:
            return
        try:
            db = float(v)
        except Exception:
            return
        self.app.set_eq_preamp(db)

    def _on_band(self, idx, v):
        if self._syncing:
            return
        try:
            db = float(v)
        except Exception:
            return
        self.app._eq_gains[idx] = db
        self.app.player.set_eq_gains(self.app._eq_gains)
        self.app._persist_settings()

    def _apply_preset(self, name):
        gains = EQ_PRESETS.get(name)
        if not gains:
            return
        self._syncing = True
        try:
            for sc, g in zip(self.band_scales, gains):
                sc.set(g)
            self.app._eq_gains = list(gains)
            self.app.player.set_eq_gains(self.app._eq_gains)
            self.app._persist_settings()
        finally:
            self._syncing = False

    def _reset(self):
        self._apply_preset("Flat")
        self._syncing = True
        try:
            self.pre_scale.set(0)
            self.app.set_eq_preamp(0.0)
        finally:
            self._syncing = False
        self.preset_var.set("Flat")


# ------------------------------------------------------------------------
class TagEditorWindow:
    """
    Small tag editor for a single audio file.
    Reads/writes common tags via mutagen's easy interface.
    """
    FIELDS = [
        ("title",       "Title"),
        ("artist",      "Artist"),
        ("album",       "Album"),
        ("genre",       "Genre"),
        ("date",        "Year"),
        ("tracknumber", "Track"),
    ]

    def __init__(self, master, app, path):
        self.app = app
        self.path = path
        self.palette = app.palette
        self._entries = {}

        p = self.palette
        self.win = XToplevel(master)
        self.win.title(f"Edit Tags – {os.path.basename(path)}")
        self.win.configure(bg=p["PANEL"])
        self.win.resizable(False, False)
        self.win.transient(master)
        apply_window_icon(self.win)

        # macOS: share the app's menubar with this Toplevel
        try:
            app._attach_macos_menu(self.win)
        except Exception:
            _log_swallowed()

        outer = tk.Frame(self.win, bg=p["PANEL"], padx=20, pady=18)
        outer.pack(fill="both", expand=True)

        tk.Label(outer, text="EDIT TAGS",
                 font=("Helvetica", 12, "bold"),
                 bg=p["PANEL"], fg=p["ACCENT"]).pack(anchor="w")

        tk.Label(outer, text=os.path.basename(path),
                 font=FONT_UI, bg=p["PANEL"], fg=p["GRAY"],
                 anchor="w", justify="left",
                 wraplength=420).pack(anchor="w", pady=(2, 12))

        tk.Frame(outer, bg=p["ACCENT_LO"], height=1).pack(fill="x", pady=(0, 14))

        # Read existing tags once
        current = read_tags(path)

        form = tk.Frame(outer, bg=p["PANEL"])
        form.pack(fill="x")

        for i, (key, label) in enumerate(self.FIELDS):
            tk.Label(form, text=label + ":",
                     font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"],
                     width=8, anchor="w"
                     ).grid(row=i, column=0, sticky="w", pady=3, padx=(0, 8))

            wrap = tk.Frame(form, bg=p["SUNKEN"], bd=0, highlightthickness=0)
            wrap.grid(row=i, column=1, sticky="ew", pady=3)

            entry = tk.Entry(
                wrap,
                width=40,
                bg=p["SUNKEN"], fg=p["WHITE"],
                insertbackground=p["WHITE"],
                relief="flat", bd=0, highlightthickness=0,
                font=FONT_UI,
            )
            entry.pack(padx=6, pady=3, fill="x", expand=True)
            entry.insert(0, current.get(key, ""))
            self._entries[key] = entry

        form.columnconfigure(1, weight=1)

        tk.Frame(outer, bg=p["ACCENT_LO"], height=1).pack(fill="x", pady=(14, 12))

        btn_row = tk.Frame(outer, bg=p["PANEL"])
        btn_row.pack(fill="x")

        make_flat_button(btn_row, "Save",   self._save,          palette=p,
                         padx=12, pady=4).pack(side="left")
        make_flat_button(btn_row, "Cancel", self.win.destroy,     palette=p,
                         padx=12, pady=4).pack(side="right")

        self.win.bind("<Escape>", lambda e: self.win.destroy())
        self.win.bind("<Return>", lambda e: self._save())

        # Center on parent
        self.win.update_idletasks()
        mx = master.winfo_rootx() + master.winfo_width() // 2
        my = master.winfo_rooty() + master.winfo_height() // 2
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        self.win.geometry(f"+{mx - w // 2}+{my - h // 2}")

        # Focus the title field
        try:
            self._entries["title"].focus_set()
            self._entries["title"].icursor("end")
        except Exception:
            _log_swallowed()

    def _save(self):
        new_tags = {}
        for key, entry in self._entries.items():
            try:
                new_tags[key] = entry.get().strip()
            except Exception:
                new_tags[key] = ""

        ok, err = write_tags(self.path, new_tags)
        if not ok:
            messagebox.showerror("Tag save failed", err, parent=self.win)
            return

        # Update playlist entry if this file is in the playlist
        try:
            self.app.refresh_playlist_entry_for(self.path)
        except Exception as e:
            print(f"[XZN] playlist refresh after tag save failed: {e}")

        self.win.destroy()


# ------------------------------------------------------------------------
# Global registry for borderless popups that close on outside click.
#
# Instead of each popup installing its own global binding (which leaks
# Tk bindings over time), we install ONE binding per Tk root, and keep
# a set of currently open popups. The handler walks that set and closes
# anything the click missed.
# ------------------------------------------------------------------------
_POPUP_REGISTRY = {}


def register_popup(root_widget, popup_win):
    """Track a borderless popup so the global click handler can close it."""
    reg = _POPUP_REGISTRY.setdefault(root_widget, set())
    reg.add(popup_win)


def unregister_popup(root_widget, popup_win):
    reg = _POPUP_REGISTRY.get(root_widget)
    if reg is not None:
        reg.discard(popup_win)
        if not reg:
            _POPUP_REGISTRY.pop(root_widget, None)


def _install_popup_click_handler(root_widget):
    """
    Install the single global click handler for a Tk root.
    Safe to call multiple times: Tk would add duplicate bindings, so we
    tag the root with a flag once we've installed it.
    """
    if getattr(root_widget, "_xzn_popup_handler_installed", False):
        return
    try:
        root_widget.bind_all(
            "<Button-1>",
            lambda e, r=root_widget: _on_any_click(r, e),
            add="+",
        )
        root_widget._xzn_popup_handler_installed = True
    except Exception as e:
        print(f"[XZN] popup handler install failed: {e}")


def _on_any_click(root_widget, event):
    reg = _POPUP_REGISTRY.get(root_widget)
    if not reg:
        return
    try:
        clicked = root_widget.winfo_containing(event.x_root, event.y_root)
    except Exception:
        clicked = None

    for popup in list(reg):
        # Always remove from the registry, even if it is already gone.
        try:
            if not popup.winfo_exists():
                reg.discard(popup)
                continue
        except Exception:
            reg.discard(popup)
            continue

        # Walk up the widget tree from the click target, looking for
        # the popup window itself.
        try:
            p = clicked
            inside = False
            while p is not None:
                if p is popup:
                    inside = True
                    break
                try:
                    p = p.master
                except Exception:
                    p = None
            if not inside:
                try:
                    popup.destroy()
                except Exception:
                    _log_swallowed()
                reg.discard(popup)
        except Exception:
            reg.discard(popup)


# ------------------------------------------------------------------------
class BgPopup:
    def __init__(self, app, x, y):
        self.app = app
        self._destroyed = False
        p = app.palette

        self.win = tk.Toplevel(app.root)
        self.win.overrideredirect(True)
        self.win.configure(bg=p["ACCENT_LO"])
        try:
            self.win.attributes("-topmost", True)
        except Exception:
            _log_swallowed()

        inner = tk.Frame(self.win, bg=p["RAISED"], bd=0, highlightthickness=0)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        has_bg = bool(app._bg_path and os.path.isfile(app._bg_path))

        self.item1 = tk.Label(inner, text="Choose image / GIF…",
                              font=FONT_UI, bg=p["RAISED"], fg=p["WHITE"],
                              anchor="w", padx=14, pady=6, cursor="hand2")
        self.item1.pack(fill="x")
        self.item1.bind("<Enter>", lambda e: self.item1.config(bg=p["ACCENT"], fg=p["WHITE"]))
        self.item1.bind("<Leave>", lambda e: self.item1.config(bg=p["RAISED"], fg=p["WHITE"]))
        self.item1.bind("<Button-1>", lambda e: self._choose())

        sep = tk.Frame(inner, bg=p["ACCENT_LO"], height=1)
        sep.pack(fill="x", padx=6, pady=2)

        if has_bg:
            self.item2 = tk.Label(inner, text="Remove background",
                                  font=FONT_UI, bg=p["RAISED"], fg=p["WHITE"],
                                  anchor="w", padx=14, pady=6, cursor="hand2")
            self.item2.pack(fill="x")
            self.item2.bind("<Enter>", lambda e: self.item2.config(bg=p["ACCENT"], fg=p["WHITE"]))
            self.item2.bind("<Leave>", lambda e: self.item2.config(bg=p["RAISED"], fg=p["WHITE"]))
            self.item2.bind("<Button-1>", lambda e: self._remove())
        else:
            self.item2 = tk.Label(inner, text="Remove background",
                                  font=FONT_UI, bg=p["RAISED"], fg=p["GRAY"],
                                  anchor="w", padx=14, pady=6)
            self.item2.pack(fill="x")

        self.win.geometry(f"+{x}+{y}")

        # Do NOT call focus_set() on the popup. If we take focus on
        # Windows, Tk may not deliver subsequent clicks to the BG
        # button after this popup is destroyed. Instead, we listen for
        # clicks on the root window and close ourselves when the click
        # lands outside of us.
        try:
            self._outside_bind_id = app.root.bind_all(
                "<Button-1>", self._on_root_click, add="+"
            )
        except Exception:
            self._outside_bind_id = None

        self.win.bind("<Escape>", lambda e: self.close())

    def _on_root_click(self, event):
        """
        Close the popup when the user clicks outside of it.
        Runs on every root click; if the click was inside the popup we
        ignore it, otherwise we close.
        """
        if self._destroyed:
            return
        try:
            clicked = self.app.root.winfo_containing(event.x_root, event.y_root)
        except Exception:
            clicked = None
        p = clicked
        while p is not None:
            if p is self.win:
                return
            try:
                p = p.master
            except Exception:
                p = None
        self.close()

    def _choose(self):
        # Clear the app's pointer *before* opening the file dialog so a
        # subsequent BG click can open a fresh popup immediately, even
        # while the dialog is still running.
        if getattr(self.app, "_bg_popup", None) is self:
            self.app._bg_popup = None
        self.close()
        self.app.choose_bg()

    def _remove(self):
        if getattr(self.app, "_bg_popup", None) is self:
            self.app._bg_popup = None
        self.close()
        self.app.remove_bg()

    def close(self):
        if self._destroyed:
            return
        self._destroyed = True
        # Remove our per-popup root binding
        bid = getattr(self, "_outside_bind_id", None)
        if bid is not None:
            try:
                self.app.root.unbind_all("<Button-1>")
            except Exception:
                _log_swallowed()
            self._outside_bind_id = None
        # Unregister from the global registry (safety net)
        try:
            unregister_popup(self.app.root, self.win)
        except Exception:
            _log_swallowed()
        try:
            self.win.destroy()
        except Exception:
            _log_swallowed()
        if getattr(self.app, "_bg_popup", None) is self:
            self.app._bg_popup = None


# ========================================================================
# Audio CD: play and rip (no external tools needed)
# ========================================================================
# CD access uses only what the operating system provides:
#   macOS   – audio CDs are mounted by the system (cddafs); the tracks
#             appear as AIFF files and the TOC is in .TOC.plist
#   Windows – DeviceIoControl (IOCTL_CDROM_READ_TOC / _RAW_READ) via ctypes
#   Linux   – ioctl (CDROMREADTOCENTRY / CDROMREADAUDIO) on /dev/sr*
# Encoding uses the FFmpeg libraries bundled with PyAV (lameenc as MP3
# fallback), tags are written with mutagen, ReplayGain is measured here.
#
# TOC format used throughout:
#   {"first": 1, "last": 12, "offsets": {1: 0, 2: 18055, ...},
#    "lengths": {1: 18055, ...}, "leadout": 225422}
# offsets/lengths in sectors (LSN, track 1 normally starts at 0),
# audio tracks only. 1 sector = 1/75 s = 2352 bytes of 16-bit stereo PCM.

CD_SECTOR_BYTES = 2352
CD_SECTORS_PER_SECOND = 75
CD_SESSION_GAP = 11400          # enhanced CDs: audio session → data session
# Rip formats: (encoder in FFmpeg, file extension). Bitrate applies to
# the lossy ones; FLAC, ALAC, WAV, AIFF and WavPack are lossless.
CD_FORMAT_INFO = {
    "MP3":  ("libmp3lame", ".mp3"),
    "OGG":  ("libvorbis", ".ogg"),
    "OPUS": ("libopus", ".opus"),
    "AAC":  ("aac", ".m4a"),
    "FLAC": ("flac", ".flac"),
    "ALAC": ("alac", ".m4a"),
    "WAV":  (None, ".wav"),
    "AIFF": ("pcm_s16be", ".aiff"),
    "WV":   ("wavpack", ".wv"),
}
CD_FORMATS = list(CD_FORMAT_INFO)
CD_LOSSY = {"MP3", "OGG", "OPUS", "AAC"}
CD_BITRATES = ["128", "192", "256", "320"]
CDDA_PREFIX = "cdda://"

MB_LEAD_IN = 150
MB_USER_AGENT = f"XZN/{VERSION} ( https://github.com/Merecete/XZN )"
MB_MAX_RESPONSE = 5 * 1024 * 1024
MB_URL = "https://musicbrainz.org/ws/2/discid/{disc_id}?toc={toc}&inc=recordings+artist-credits&fmt=json"


def musicbrainz_disc_id(toc: dict) -> str:
    """MusicBrainz disc ID (28 chars) for a TOC, per
    https://musicbrainz.org/doc/Disc_ID_Calculation"""
    import hashlib
    import base64
    first, last = toc["first"], toc["last"]
    s = "%02X%02X%08X" % (first, last, toc["leadout"] + MB_LEAD_IN)
    for n in range(1, 100):
        off = toc["offsets"].get(n)
        s += "%08X" % (off + MB_LEAD_IN if off is not None else 0)
    digest = hashlib.sha1(s.encode("ascii")).digest()
    return (base64.b64encode(digest).decode("ascii")
            .replace("+", ".").replace("/", "_").replace("=", "-"))


def musicbrainz_toc_param(toc: dict) -> str:
    """'first+last+leadout+offset1+…' — lets MusicBrainz find the disc
    by track lengths even when this exact disc ID isn't registered."""
    parts = [toc["first"], toc["last"], toc["leadout"] + MB_LEAD_IN]
    parts += [toc["offsets"][n] + MB_LEAD_IN
              for n in range(toc["first"], toc["last"] + 1) if n in toc["offsets"]]
    return "+".join(str(p) for p in parts)


def _artist_credit(ac) -> str:
    return "".join(f"{c.get('name', '')}{c.get('joinphrase', '')}"
                   for c in (ac or []) if isinstance(c, dict)).strip()


def _ssl_context():
    """Certificates for HTTPS. Frozen builds (especially on macOS) may not
    find the system store, so prefer certifi when it is bundled."""
    import ssl
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def parse_musicbrainz(data: dict, disc_id: str, n_tracks: int):
    """Turn a MusicBrainz discid response into
    {"artist", "album", "date", "disc", "tracks": {position: {"title", "artist"}}}."""
    if not isinstance(data, dict):
        return None

    # Unregistered discs sometimes exist as a simple "CD stub".
    if data.get("tracks") and data.get("title") and not data.get("releases"):
        album_artist = data.get("artist") or ""
        tracks = {}
        for i, t in enumerate(data["tracks"], start=1):
            tracks[i] = {"title": t.get("title") or "", "artist": t.get("artist") or album_artist}
        return {"artist": album_artist, "album": data.get("title") or "",
                "date": "", "disc": None, "tracks": tracks}

    best = None
    for rel in data.get("releases") or []:
        media = rel.get("media") or []
        for medium in media:
            discs = [d.get("id") for d in medium.get("discs") or []]
            score = 0
            if disc_id in discs:
                score += 2
            if (medium.get("track-count") or len(medium.get("tracks") or [])) == n_tracks:
                score += 1
            if medium.get("tracks"):
                score += 1
            if best is None or score > best[0]:
                best = (score, rel, medium, len(media))
    if best is None:
        return None
    _, rel, medium, n_media = best

    album_artist = _artist_credit(rel.get("artist-credit"))
    tracks = {}
    for t in medium.get("tracks") or []:
        pos = t.get("position")
        if not isinstance(pos, int):
            continue
        rec = t.get("recording") or {}
        tracks[pos] = {
            "title": t.get("title") or rec.get("title") or "",
            "artist": (_artist_credit(t.get("artist-credit"))
                       or _artist_credit(rec.get("artist-credit")) or album_artist),
        }
    disc = None
    if n_media > 1 and isinstance(medium.get("position"), int):
        disc = f"{medium['position']}/{n_media}"
    return {"artist": album_artist, "album": rel.get("title") or "",
            "date": (rel.get("date") or "")[:4], "disc": disc, "tracks": tracks}


def lookup_cd_info(toc: dict, timeout: float = 12.0):
    """Ask MusicBrainz about the disc. Returns parsed info, or None if the
    disc is unknown or the lookup failed (no internet, timeout, …)."""
    import urllib.request
    import urllib.error
    disc_id = musicbrainz_disc_id(toc)
    url = MB_URL.format(disc_id=disc_id, toc=musicbrainz_toc_param(toc))
    print(f"[XZN] MusicBrainz lookup: disc ID {disc_id}")
    req = urllib.request.Request(url, headers={"User-Agent": MB_USER_AGENT,
                                               "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            # a disc lookup is a few KB; never read more than 5 MB
            data = json.loads(resp.read(MB_MAX_RESPONSE).decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print("[XZN] MusicBrainz: disc not found")
        else:
            print(f"[XZN] MusicBrainz lookup failed: HTTP {e.code}")
        return None
    except Exception as e:
        print(f"[XZN] MusicBrainz lookup failed: {e}")
        return None
    n_tracks = len(toc["offsets"])
    try:
        info = parse_musicbrainz(data, disc_id, n_tracks)
    except Exception as e:                   # unexpected answer: just no titles
        print(f"[XZN] MusicBrainz answer not understood: {e}")
        return None
    if info:
        print(f"[XZN] MusicBrainz: {info['artist']} – {info['album']} "
              f"({len(info['tracks'])} titles)")
    return info


_BAD_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_filename(name: str, max_len: int = 120) -> str:
    """Make a string usable as a file/folder name on all platforms."""
    name = _BAD_FILENAME_CHARS.sub("_", name or "").strip().rstrip(". ")
    if len(name) > max_len:
        name = name[:max_len].rstrip(". ")
    return name or "_"



def _toc_from_entries(entries, leadout):
    """entries: [(track_no, lsn, is_data)], leadout: LSN of the lead-out.
    Returns the audio-only TOC (enhanced CDs handled like MusicBrainz)."""
    entries = sorted(entries, key=lambda e: e[1])
    audio = [(n, lsn) for n, lsn, data in entries if not data]
    if not audio:
        return None
    last_audio_lsn = audio[-1][1]
    data_after = [lsn for n, lsn, data in entries if data and lsn > last_audio_lsn]
    if data_after:
        leadout = data_after[0] - CD_SESSION_GAP
    offsets = {n: lsn for n, lsn in audio}
    lengths = {}
    for i, (n, lsn) in enumerate(audio):
        end = audio[i + 1][1] if i + 1 < len(audio) else leadout
        lengths[n] = max(0, end - lsn)
    return {"first": audio[0][0], "last": audio[-1][0], "offsets": offsets,
            "lengths": lengths, "leadout": leadout}


def _parse_full_toc(raw):
    """READ TOC format 0x02 ("full TOC") as stored by macOS. Returns
    (entries, leadout) of the first session, or None."""
    if not raw:
        return None
    body = raw[4:] if (len(raw) - 4) % 11 == 0 else (raw if len(raw) % 11 == 0 else None)
    if body is None:
        return None
    entries, leadout = [], None
    for i in range(0, len(body), 11):
        session, adr_ctrl, _tno, point, _m, _s, _f, _z, pm, ps, pf = body[i:i + 11]
        if session != 1:
            continue
        lba = (pm * 60 + ps) * 75 + pf - 150
        if 1 <= point <= 99:
            entries.append((point, lba, bool(adr_ctrl & 0x04)))
        elif point == 0xA2:
            leadout = lba
    # data tracks from later sessions matter for the enhanced-CD lead-out
    for i in range(0, len(body), 11):
        session, adr_ctrl, _tno, point, _m, _s, _f, _z, pm, ps, pf = body[i:i + 11]
        if session > 1 and 1 <= point <= 99:
            entries.append((point, (pm * 60 + ps) * 75 + pf - 150, True))
    if not entries or leadout is None:
        return None
    return entries, leadout


# --- macOS ---------------------------------------------------------------
class MacCdDrive:
    """An audio CD mounted by macOS (cddafs) under /Volumes."""
    kind = "mac"

    def __init__(self, volume):
        self.id = volume
        self.label = os.path.basename(volume) or volume
        self.lock = threading.Lock()

    def _track_files(self):
        files = {}
        for name in os.listdir(self.id):
            m = re.match(r"\D*(\d+)", name)
            if m and name.lower().endswith((".aiff", ".aif", ".cdda")):
                files.setdefault(int(m.group(1)), os.path.join(self.id, name))
        return files

    def read_toc(self):
        import plistlib
        with open(os.path.join(self.id, ".TOC.plist"), "rb") as f:
            pl = plistlib.load(f)
        parsed = _parse_full_toc(pl.get("Format 0x02 TOC Data"))
        if parsed:
            return _toc_from_entries(*parsed)
        # Fallback: the readable per-track keys
        sessions = pl.get("Sessions") or []
        entries, leadout = [], None
        for si, sess in enumerate(sessions):
            for t in sess.get("Track Array") or []:
                entries.append((int(t.get("Point", 0)), int(t.get("Start Block", 0)),
                                bool(t.get("Data", False)) or si > 0))
            if si == 0:
                leadout = int(sess.get("Leadout Block", 0))
        if not entries:
            raise RuntimeError("No tracks in the CD's table of contents.")
        # "Start Block" may include the 2-second lead-in (150 sectors)
        if min(e[1] for e in entries) >= 150:
            entries = [(n, lsn - 150, d) for n, lsn, d in entries]
            leadout -= 150
        return _toc_from_entries(entries, leadout)

    def play_path(self, track):
        return self._track_files().get(track)

    def iter_pcm(self, track, toc, cancel=None):
        """Yield 16-bit little-endian stereo PCM of one track."""
        path = self._track_files().get(track)
        if not path:
            raise RuntimeError(f"Track {track} not found on the CD.")
        with open(path, "rb") as f:
            if f.read(4) != b"FORM":
                raise RuntimeError("Unexpected CD track format.")
            f.read(8)
            while True:
                hdr = f.read(8)
                if len(hdr) < 8:
                    raise RuntimeError("No audio data in CD track.")
                cid, size = hdr[:4], int.from_bytes(hdr[4:], "big")
                if cid == b"SSND":
                    offset = int.from_bytes(f.read(4), "big")
                    f.read(4 + offset)
                    remaining = size - 8 - offset
                    break
                f.seek(size + (size & 1), 1)
            chunk = CD_SECTOR_BYTES * CD_SECTORS_PER_SECOND
            while remaining > 0:
                if cancel is not None and cancel.is_set():
                    return
                data = f.read(min(chunk, remaining))
                if not data:
                    break
                remaining -= len(data)
                data = data[:len(data) - (len(data) % 4)]
                yield np.frombuffer(data, ">i2").astype("<i2").tobytes()

    def eject(self):
        import subprocess
        subprocess.run(["diskutil", "eject", self.id], capture_output=True, timeout=30)


def _list_mac_drives():
    out = []
    try:
        for name in sorted(os.listdir("/Volumes")):
            vol = os.path.join("/Volumes", name)
            if os.path.isfile(os.path.join(vol, ".TOC.plist")):
                out.append(MacCdDrive(vol))
    except Exception:
        _log_swallowed()
    return out


# --- Windows / Linux: raw sector access ----------------------------------
class _RawCdDrive:
    """Base for drives read sector by sector (Windows, Linux)."""
    READ_CHUNK = 24          # sectors per request (drives cap ~64 KB)

    def __init__(self):
        self.lock = threading.Lock()
        self._toc = None

    def toc(self):
        if self._toc is None:
            self._toc = self.read_toc()
        return self._toc

    def play_path(self, track):
        return f"{CDDA_PREFIX}{self.id}/{track}"

    # Errors meaning "the connection to the drive is no longer valid"
    # (Windows re-mounted the drive, it spun down, another program
    # accessed it ...). The cure is to reopen the drive, not to give up.
    LOST_ERRORS = set()

    def _is_lost(self, err):
        return getattr(err, "errno", None) in self.LOST_ERRORS

    def read_sectors(self, lsn, count):
        """Read count audio sectors starting at lsn (thread-safe).

        - Lost connection: the drive is reopened and the read retried
          for a few seconds (spin-up); if it never comes back, an error
          is raised instead of producing endless silence.
        - Real read error on a block (scratch): retried twice, then
          replaced by silence so playback/ripping continues."""
        out = bytearray()
        pos, end = lsn, lsn + count
        with self.lock:
            while pos < end:
                n = min(self.READ_CHUNK, end - pos)
                data, err, lost_tries, bad_tries = None, None, 0, 0
                while data is None:
                    try:
                        self._open()
                        data = self._read_raw(pos, n)
                    except OSError as e:
                        err = e
                        if self._is_lost(e):
                            self._close()
                            lost_tries += 1
                            if lost_tries > 6:
                                raise RuntimeError(f"CD drive {self.id} is not responding ({e})")
                            if lost_tries == 1:
                                print(f"[XZN] CD drive {self.id}: connection lost ({e}), reopening")
                            time.sleep(0.25 * lost_tries)
                        else:
                            bad_tries += 1
                            if bad_tries >= 3:
                                print(f"[XZN] CD read error at sector {pos}: {err}")
                                data = bytes(n * CD_SECTOR_BYTES)
                out += data
                pos += n
        return bytes(out)

    def iter_pcm(self, track, toc, cancel=None):
        start, length = toc["offsets"][track], toc["lengths"][track]
        pos, end = start, start + length
        step = CD_SECTORS_PER_SECOND
        while pos < end:
            if cancel is not None and cancel.is_set():
                return
            n = min(step, end - pos)
            yield self.read_sectors(pos, n)
            pos += n


class WinCdDrive(_RawCdDrive):
    kind = "windows"
    # ERROR_INVALID_HANDLE, NOT_READY, DEV_NOT_EXIST, FILE_INVALID,
    # DEVICE_NOT_CONNECTED, MEDIA_CHANGED
    LOST_ERRORS = {6, 21, 55, 1006, 1167, 1110}
    IOCTL_CDROM_READ_TOC = 0x00024000
    IOCTL_CDROM_RAW_READ = 0x0002403E
    IOCTL_STORAGE_EJECT_MEDIA = 0x002D4808

    def __init__(self, letter):
        super().__init__()
        self.id = letter.rstrip(":\\/").upper() + ":"
        self.label = self.id
        self._h = None

    @staticmethod
    def _k32():
        """kernel32 with explicit signatures (64-bit handles, unsigned flags)."""
        k32 = ctypes.windll.kernel32
        if not getattr(k32, "_xzn_typed", False):
            from ctypes import wintypes as wt
            k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                        wt.DWORD, wt.DWORD, wt.HANDLE]
            k32.CreateFileW.restype = wt.HANDLE
            k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                            ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                            ctypes.c_void_p]
            k32.DeviceIoControl.restype = wt.BOOL
            k32.CloseHandle.argtypes = [wt.HANDLE]
            k32._xzn_typed = True
        return k32

    def _open(self):
        if self._h is not None:
            return
        k32 = self._k32()
        h = k32.CreateFileW(f"\\\\.\\{self.id}", 0x80000000, 0x1 | 0x2, None, 3, 0, None)
        if not h or h == ctypes.c_void_p(-1).value:
            raise OSError(k32.GetLastError() or 2, f"Cannot open drive {self.id}")
        self._h = h

    def _ioctl(self, code, inbuf, outsize):
        from ctypes import wintypes as wt
        k32 = self._k32()
        out = ctypes.create_string_buffer(max(outsize, 1))
        got = wt.DWORD(0)
        inb = ctypes.create_string_buffer(bytes(inbuf), len(inbuf)) if inbuf else None
        ok = k32.DeviceIoControl(self._h, code, inb, len(inbuf) if inbuf else 0,
                                 out, outsize, ctypes.byref(got), None)
        if not ok:
            raise OSError(k32.GetLastError(), "DeviceIoControl failed")
        return out.raw[:got.value]

    def _close(self):
        if self._h is not None:
            try:
                self._k32().CloseHandle(self._h)
            except Exception:
                _log_swallowed()
            self._h = None

    def read_toc(self):
        # Always with a fresh handle: after a disc change or a re-mount
        # the old one is invalid (error 1006 / 55).
        with self.lock:
            for attempt in range(4):
                self._close()
                try:
                    self._open()
                    raw = self._ioctl(self.IOCTL_CDROM_READ_TOC, None, 4 + 100 * 8)
                    break
                except OSError as e:
                    if not self._is_lost(e) or attempt == 3:
                        raise
                    time.sleep(0.5)
        return self.parse_toc(raw)

    @staticmethod
    def parse_toc(raw):
        """CDROM_TOC (MSF addresses) → TOC."""
        first, last = raw[2], raw[3]
        entries, leadout = [], None
        for i in range(last - first + 2):
            d = raw[4 + i * 8: 12 + i * 8]
            if len(d) < 8:
                break
            ctrl, number = d[1] >> 4, d[2]
            lba = (d[5] * 60 + d[6]) * 75 + d[7] - 150
            if number == 0xAA:
                leadout = lba
            else:
                entries.append((number, lba, bool(ctrl & 0x04)))
        if leadout is None or not entries:
            raise RuntimeError("No audio CD in the drive.")
        return _toc_from_entries(entries, leadout)

    def _read_raw(self, lsn, n):
        info = struct.pack("<qII", lsn * 2048, n, 2)   # TrackMode CDDA = 2
        data = self._ioctl(self.IOCTL_CDROM_RAW_READ, info, n * CD_SECTOR_BYTES)
        if len(data) < n * CD_SECTOR_BYTES:
            raise OSError(0, "short read")
        return data

    def eject(self):
        with self.lock:
            self._open()
            try:
                self._ioctl(self.IOCTL_STORAGE_EJECT_MEDIA, None, 0)
            finally:
                self._close()
        self._toc = None


def _list_windows_drives():
    out = []
    try:
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                letter = chr(65 + i) + ":"
                if k32.GetDriveTypeW(letter + "\\") == 5:      # DRIVE_CDROM
                    out.append(WinCdDrive(letter))
    except Exception:
        _log_swallowed()
    return out


class LinuxCdDrive(_RawCdDrive):
    kind = "linux"
    # EBADF, ENODEV, ENXIO, ENOMEDIUM
    LOST_ERRORS = {9, 19, 6, 123}
    CDROMREADTOCHDR = 0x5305
    CDROMREADTOCENTRY = 0x5306
    CDROMREADAUDIO = 0x530E
    CDROMEJECT = 0x5309
    CDROM_LBA = 0x01
    CDROM_LEADOUT = 0xAA

    def __init__(self, dev):
        super().__init__()
        self.id = dev
        self.label = dev
        self._fd = None
        self.READ_CHUNK = 24

    def _open(self):
        if self._fd is None:
            self._fd = os.open(self.id, os.O_RDONLY | os.O_NONBLOCK)

    def _close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                _log_swallowed()
            self._fd = None

    def read_toc(self):
        import fcntl
        with self.lock:
            self._close()          # fresh handle after a disc change
            self._open()
            hdr = bytearray(2)
            fcntl.ioctl(self._fd, self.CDROMREADTOCHDR, hdr, True)
            first, last = hdr[0], hdr[1]
            entries, leadout = [], None
            for n in list(range(first, last + 1)) + [self.CDROM_LEADOUT]:
                # struct cdrom_tocentry: track, adr:4|ctrl:4, format, pad,
                # union addr (int lba), datamode, pad[3]  -> 12 bytes
                buf = bytearray(struct.pack("=BBBxiB3x", n, 0, self.CDROM_LBA, 0, 0))
                fcntl.ioctl(self._fd, self.CDROMREADTOCENTRY, buf, True)
                _t, adr_ctrl, _fmt, lba, _dm = struct.unpack("=BBBxiB3x", bytes(buf))
                if n == self.CDROM_LEADOUT:
                    leadout = lba
                else:
                    entries.append((n, lba, bool((adr_ctrl >> 4) & 0x04)))
        return _toc_from_entries(entries, leadout)

    def _read_raw(self, lsn, n):
        import fcntl
        import ctypes as _ct      # (module-level ctypes is Windows-only)
        buf = _ct.create_string_buffer(n * CD_SECTOR_BYTES)
        # struct cdrom_read_audio: union addr (int), u8 format, int nframes,
        # u8 *buf  (native alignment)
        req = bytearray(struct.pack("@iBiP", lsn, self.CDROM_LBA, n, _ct.addressof(buf)))
        fcntl.ioctl(self._fd, self.CDROMREADAUDIO, req, True)
        return buf.raw

    def eject(self):
        import fcntl
        with self.lock:
            self._open()
            try:
                fcntl.ioctl(self._fd, self.CDROMEJECT, 0)
            finally:
                self._close()
        self._toc = None


def _list_linux_drives():
    out, seen = [], set()
    for dev in [f"/dev/sr{i}" for i in range(4)] + ["/dev/cdrom"]:
        try:
            real = os.path.realpath(dev)
            if os.path.exists(dev) and real not in seen:
                seen.add(real)
                out.append(LinuxCdDrive(dev))
        except Exception:
            _log_swallowed()
    return out


_CD_DRIVES = {}


def list_cd_drives():
    """All CD drives (macOS: mounted audio CDs). Drive objects are reused
    so playback and ripping share one lock and TOC cache per drive."""
    if IS_MAC:
        found = _list_mac_drives()
    elif IS_WINDOWS:
        found = _list_windows_drives()
    elif sys.platform.startswith("linux"):
        found = _list_linux_drives()
    else:
        found = []
    result = []
    for d in found:
        result.append(_CD_DRIVES.setdefault(d.id, d))
    return result


def _cd_no_disc(err):
    """True if an error just means 'no disc in the drive' (shown as a
    normal hint, not as an error)."""
    # Linux ENOMEDIUM; Windows ERROR_NOT_READY, ERROR_NO_MEDIA_IN_DRIVE
    if getattr(err, "errno", None) in (123, 21, 1112):
        return True
    return "No audio CD" in str(err)


def is_cdda(path):
    return isinstance(path, str) and path.startswith(CDDA_PREFIX)


def _cdda_lookup(path):
    drive_id, track = path[len(CDDA_PREFIX):].rsplit("/", 1)
    drive = _CD_DRIVES.get(drive_id)
    if drive is None:
        drive = WinCdDrive(drive_id) if IS_WINDOWS else LinuxCdDrive(drive_id)
        _CD_DRIVES[drive_id] = drive
    return drive, int(track)


class CdTrackFile:
    """A CD track presented as a seekable WAV file, read from the disc on
    demand, so the player (PyAV) can play and seek it like any file."""

    HEADER = 44
    CACHE_SECTORS = CD_SECTORS_PER_SECOND        # read ahead 1 s

    def __init__(self, drive, start, sectors):
        self.drive, self.start, self.sectors = drive, start, sectors
        data_len = sectors * CD_SECTOR_BYTES
        self.size = self.HEADER + data_len
        self.header = (b"RIFF" + struct.pack("<I", 36 + data_len) + b"WAVEfmt "
                       + struct.pack("<IHHIIHH", 16, 1, 2, 44100, 44100 * 4, 4, 16)
                       + b"data" + struct.pack("<I", data_len))
        self.pos = 0
        self._cache_start, self._cache = -1, b""

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self.pos
        n = max(0, min(n, self.size - self.pos))
        out = bytearray()
        if self.pos < self.HEADER and n:
            part = self.header[self.pos:self.pos + n]
            out += part
            self.pos += len(part)
            n -= len(part)
        while n > 0:
            off = self.pos - self.HEADER
            sec = off // CD_SECTOR_BYTES
            if not (self._cache_start <= sec < self._cache_start + len(self._cache) // CD_SECTOR_BYTES):
                cnt = min(self.CACHE_SECTORS, self.sectors - sec)
                self._cache = self.drive.read_sectors(self.start + sec, cnt)
                self._cache_start = sec
            i = off - self._cache_start * CD_SECTOR_BYTES
            part = self._cache[i:i + n]
            if not part:
                break
            out += part
            self.pos += len(part)
            n -= len(part)
        return bytes(out)

    def seek(self, offset, whence=0):
        base = {0: 0, 1: self.pos, 2: self.size}[whence]
        self.pos = max(0, min(self.size, base + offset))
        return self.pos

    def tell(self):
        return self.pos

    def seekable(self):
        return True

    def readable(self):
        return True

    def close(self):
        self._cache = b""


def open_media(path):
    """av.open() that also understands cdda:// CD tracks.
    Returns (container, file_object_to_close_or_None)."""
    if is_cdda(path):
        drive, track = _cdda_lookup(path)
        toc = drive.toc()
        f = CdTrackFile(drive, toc["offsets"][track], toc["lengths"][track])
        return av.open(f, format="wav"), f
    return av.open(path), None


# --- Internet radio ----------------------------------------------------------
# Stations XZN starts with (SomaFM: listener-supported, no ads). The user
# can add, change and remove stations in the RADIO window.
DEFAULT_STATIONS = [
    {"name": "SomaFM: Groove Salad", "url": "http://ice1.somafm.com/groovesalad-128-mp3"},
    {"name": "SomaFM: Vaporwaves", "url": "http://ice1.somafm.com/vaporwaves-128-mp3"},
    {"name": "SomaFM: DEF CON Radio", "url": "http://ice1.somafm.com/defcon-128-mp3"},
    {"name": "SomaFM: Space Station Soma", "url": "http://ice1.somafm.com/spacestation-128-mp3"},
    {"name": "SomaFM: Drone Zone", "url": "http://ice1.somafm.com/dronezone-128-mp3"},
    {"name": "SomaFM: Secret Agent", "url": "http://ice1.somafm.com/secretagent-128-mp3"},
]

_STREAM_FORMATS = {
    "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mpeg3": "mp3",
    "audio/aac": "aac", "audio/aacp": "aac", "audio/x-aac": "aac",
    "audio/ogg": "ogg", "application/ogg": "ogg", "audio/opus": "ogg",
    "audio/flac": "flac", "audio/x-flac": "flac",
}
_STATION_LIST_TYPES = ("audio/x-scpls", "audio/scpls", "application/pls+xml", "application/x-scpls",
                       "audio/x-mpegurl", "audio/mpegurl", "application/x-mpegurl",
                       "application/vnd.apple.mpegurl")


def is_stream_url(path):
    return isinstance(path, str) and path[:8].lower().startswith(("http://", "https://"))


def stream_urls_in(text):
    """Stream addresses in a station's .pls / .m3u file."""
    urls = []
    for line in (text or "").splitlines():
        line = line.strip()
        m = re.match(r"(?i)file\d+\s*=\s*(.+)", line)
        if m:
            line = m.group(1).strip()
        if is_stream_url(line) and line not in urls:
            urls.append(line)
    return urls


class RadioStream(io.RawIOBase):
    """An internet radio stream as a file for PyAV. Reads the station
    itself so it can take the song titles out of the stream (ICY
    metadata, used by nearly every station) and report each new one.
    Station links to .pls / .m3u files are followed."""

    def __init__(self, url, on_title=None, timeout=12):
        super().__init__()
        self.on_title = on_title
        self.title = ""
        self.name = ""
        self.fmt = None
        self.hls_url = None          # HLS (.m3u8): FFmpeg plays it itself
        self.resp = None
        self.metaint = 0
        self.left = 0
        self._open(url, timeout, 0)

    def _open(self, url, timeout, depth):
        import urllib.request
        import urllib.parse
        req = urllib.request.Request(url, headers={
            "Icy-MetaData": "1", "User-Agent": f"XZN/{VERSION}", "Accept": "*/*"})
        ctx = _ssl_context() if url.lower().startswith("https") else None
        resp = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        path = urllib.parse.urlparse(resp.geturl()).path.lower()
        if ctype in _STATION_LIST_TYPES or path.endswith((".pls", ".m3u", ".m3u8")):
            try:
                body = resp.read(65536).decode("utf-8", "replace")
            finally:
                resp.close()
            if "#EXT-X-" in body:
                self.hls_url = resp.geturl()
                return
            urls = stream_urls_in(body)
            if not urls or depth >= 3:
                raise IOError("the station's playlist holds no stream address")
            last = None
            for u in urls[:3]:
                try:
                    return self._open(u, timeout, depth + 1)
                except Exception as e:
                    last = e
            raise last
        self.resp = resp
        try:
            self.metaint = int(resp.headers.get("icy-metaint") or 0)
        except ValueError:
            self.metaint = 0
        self.left = self.metaint
        self.name = (resp.headers.get("icy-name") or "").strip()
        self.fmt = _STREAM_FORMATS.get(ctype)

    def readable(self):
        return True

    def seekable(self):
        return False

    def _read_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.resp.read(n - len(buf))
            if not chunk:
                break
            buf += chunk
        return buf

    def _read_title(self):
        size = self._read_exact(1)
        if not size or not size[0]:
            return
        raw = self._read_exact(size[0] * 16).rstrip(b"\0")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("latin-1", "replace")
        m = re.search(r"StreamTitle='(.*?)';", text, re.S)
        if m:
            title = m.group(1).strip()
            if title != self.title:
                self.title = title
                if self.on_title is not None:
                    try:
                        self.on_title(title)
                    except Exception:
                        _log_swallowed()

    def readinto(self, b):
        if self.resp is None:
            return 0
        try:
            n = len(b)
            if self.metaint:
                if self.left <= 0:
                    self._read_title()
                    self.left = self.metaint
                n = min(n, self.left)
            data = self.resp.read1(n) if hasattr(self.resp, "read1") else self.resp.read(n)
        except Exception as e:
            print(f"[XZN] Radio: connection lost ({e})")
            return 0
        if self.metaint:
            self.left -= len(data)
        b[:len(data)] = data
        return len(data)

    def close(self):
        try:
            if self.resp is not None:
                self.resp.close()
        except Exception:
            pass
        self.resp = None
        super().close()


def open_stream(url, on_title=None):
    """Open an internet radio station. Returns (container, stream_or_None)."""
    import http.client
    try:
        rs = RadioStream(url, on_title)
    except http.client.BadStatusLine:
        # very old SHOUTcast servers answer "ICY 200 OK": FFmpeg knows them
        return av.open(url, timeout=12), None
    if rs.hls_url:
        return av.open(rs.hls_url, timeout=12), None
    try:
        return av.open(rs, format=rs.fmt), rs
    except Exception:
        rs.close()
        raise


# --- Encoding --------------------------------------------------------------
def cd_encoders():
    """Formats that can be written on this system."""
    ok = {"WAV"}
    try:
        names = set(av.codecs_available)
    except Exception:
        names = set()
    for fmt, (codec, _ext) in CD_FORMAT_INFO.items():
        if codec and codec in names:
            ok.add(fmt)
    if "MP3" not in ok:
        try:
            import lameenc  # noqa: F401
            ok.add("MP3")
        except Exception:
            print("[XZN] MP3 encoding unavailable (no libmp3lame in PyAV, no lameenc)")
    if "OGG" not in ok:
        # Current PyAV wheels no longer include libvorbis; soundfile
        # (libsndfile) brings the real Vorbis encoder instead.
        if _soundfile_vorbis():
            ok.add("OGG")
        else:
            print("[XZN] OGG encoding unavailable (no libvorbis in PyAV, no soundfile)")
    return ok


def _soundfile_vorbis():
    """True if soundfile can write Ogg Vorbis."""
    try:
        import soundfile
        subtypes = soundfile.available_subtypes("OGG")
        if "VORBIS" not in subtypes:
            print(f"[XZN] soundfile {soundfile.__version__} has no Vorbis encoder "
                  f"(libsndfile {soundfile.__libsndfile_version__}, OGG: {sorted(subtypes)})")
        return "VORBIS" in subtypes
    except Exception as e:
        print(f"[XZN] soundfile not usable for OGG: {type(e).__name__}: {e}")
        return False


# Vorbis quality (0..1) per bitrate at 44.1 kHz stereo, used with soundfile
# (libsndfile sets quality = 1 - compression_level).
_VORBIS_QUALITY = {"128": 0.4, "192": 0.6, "256": 0.8, "320": 0.9}


class TrackEncoder:
    """Writes 16-bit stereo 44.1 kHz PCM in one of the CD_FORMATS.
    Opus only works at 48 kHz; PyAV converts the sample rate (and the
    sample format each encoder wants) on the fly."""

    def __init__(self, path, fmt, bitrate="320"):
        self.path, self.fmt = path, fmt
        self._wav = self._lame = self._out = self._file = self._sf = None
        self._samples = 0
        if fmt == "WAV":
            import wave
            self._wav = wave.open(path, "wb")
            self._wav.setnchannels(2)
            self._wav.setsampwidth(2)
            self._wav.setframerate(44100)
            return
        if fmt == "MP3" and "libmp3lame" not in set(av.codecs_available):
            import lameenc
            self._lame = lameenc.Encoder()
            self._lame.set_bit_rate(int(bitrate))
            self._lame.set_in_sample_rate(44100)
            self._lame.set_channels(2)
            self._lame.set_quality(2)
            self._file = open(path, "wb")
            return
        if fmt == "OGG" and "libvorbis" not in set(av.codecs_available):
            import soundfile
            q = _VORBIS_QUALITY.get(str(bitrate), 0.6)
            self._sf = soundfile.SoundFile(path, "w", samplerate=44100, channels=2,
                                           format="OGG", subtype="VORBIS",
                                           compression_level=1.0 - q)
            return
        codec = CD_FORMAT_INFO[fmt][0]
        self._out = av.open(path, "w")
        st = self._out.add_stream(codec, rate=48000 if fmt == "OPUS" else 44100)
        cc = getattr(st, "codec_context", st)
        for target in (cc, st):
            try:
                target.layout = "stereo"
                break
            except Exception:
                continue
        if fmt in CD_LOSSY:
            try:
                cc.bit_rate = int(bitrate) * 1000
            except Exception:
                st.bit_rate = int(bitrate) * 1000
        self._stream = st
        from fractions import Fraction
        self._tb = Fraction(1, 44100)

    def write(self, pcm):
        if not pcm:
            return
        if self._wav is not None:
            self._wav.writeframes(pcm)
            return
        if self._lame is not None:
            self._file.write(self._lame.encode(pcm))
            return
        if self._sf is not None:
            self._sf.write(np.frombuffer(pcm, "<i2").reshape(-1, 2))
            return
        arr = np.frombuffer(pcm, "<i2").reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="stereo")
        frame.sample_rate = 44100
        frame.time_base = self._tb
        frame.pts = self._samples
        self._samples += arr.shape[1] // 2
        for pkt in self._stream.encode(frame):
            self._out.mux(pkt)

    def close(self):
        if self._wav is not None:
            self._wav.close()
        elif self._lame is not None:
            self._file.write(self._lame.flush())
            self._file.close()
        elif self._sf is not None:
            self._sf.close()
        elif self._out is not None:
            for pkt in self._stream.encode(None):
                self._out.mux(pkt)
            self._out.close()


class LoudnessMeter:
    """ReplayGain 2.0 (EBU R128 integrated loudness, -18 LUFS reference)
    measured on the PCM stream while ripping."""

    def __init__(self, fs=44100):
        self.fs = fs
        self.sos = self._k_weighting(fs)
        self.zi = np.zeros((self.sos.shape[0], 2, 2))
        self.sub = int(fs * 0.1)          # 100 ms sub-blocks
        self.rest = np.zeros((0, 2))
        self.energy = []                  # per sub-block: mean square per channel
        self.peak = 0

    @staticmethod
    def _k_weighting(fs):
        """ITU-R BS.1770 K-weighting for any sample rate (same derivation
        as libebur128 / ffmpeg's ebur128 filter)."""
        f0, g, q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
        k = np.tan(np.pi * f0 / fs)
        vh = 10 ** (g / 20)
        vb = vh ** 0.4996667741545416
        a0 = 1 + k / q + k * k
        shelf = [(vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0,
                 (vh - vb * k / q + k * k) / a0, 1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]
        f0, q = 38.13547087602444, 0.5003270373238773
        k = np.tan(np.pi * f0 / fs)
        a0 = 1 + k / q + k * k
        highpass = [1.0, -2.0, 1.0, 1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]
        return np.array([shelf, highpass])

    def add(self, pcm):
        if not pcm or not ensure_scipy():
            return
        from scipy.signal import sosfilt
        x = np.frombuffer(pcm, "<i2").reshape(-1, 2)
        self.peak = max(self.peak, int(np.abs(x.astype(np.int32)).max()))
        y, self.zi = sosfilt(self.sos, x / 32768.0, axis=0, zi=self.zi)
        y = np.concatenate([self.rest, y])
        n = len(y) // self.sub
        if n:
            blocks = y[:n * self.sub].reshape(n, self.sub, 2)
            self.energy.extend((blocks ** 2).mean(axis=1))
        self.rest = y[n * self.sub:]

    def result(self):
        """(gain_db, peak) or None."""
        if len(self.energy) < 4:
            return None
        e = np.array(self.energy)
        z = np.array([e[i:i + 4].mean(axis=0) for i in range(len(e) - 3)])   # 400 ms, 75 % overlap
        power = z.sum(axis=1)
        with np.errstate(divide="ignore"):
            loud = -0.691 + 10 * np.log10(power)
        gated = power[loud > -70.0]
        if not len(gated):
            return None
        rel = -0.691 + 10 * np.log10(gated.mean()) - 10.0
        final = power[(loud > -70.0) & (loud > rel)]
        lufs = -0.691 + 10 * np.log10(final.mean())
        return -18.0 - lufs, self.peak / 32768.0


def write_cd_tags(path, fmt, tags):
    """Write tags + ReplayGain to a ripped file, in the tag format that
    belongs to it (see _open_tags). Opus files get the R128 gain their
    standard asks for instead of ReplayGain tags. Never raises."""
    if not _MUTAGEN_AVAILABLE:
        return
    tags = {k: str(v) for k, v in tags.items() if v not in (None, "")}
    if fmt == "OPUS" and "replaygain_track_gain" in tags:
        # R128_TRACK_GAIN: Q7.8 fixed point relative to -23 LUFS
        # (ReplayGain is relative to -18 LUFS, hence the 5 dB).
        gain = _rg_float(tags.pop("replaygain_track_gain")) or 0.0
        tags.pop("replaygain_track_peak", None)
        tags["r128_track_gain"] = str(int(round((gain - 5.0) * 256)))
    try:
        audio, kind = _open_tags(path)
        if audio is None:
            return
        for k, v in tags.items():
            if kind != "easy" and k.startswith("r128_"):
                continue
            _set_tag(audio, kind, k, v)
        _save_tags(audio, kind)
    except Exception as e:
        print(f"[XZN] Tagging failed for {os.path.basename(path)}: {e}")


def rip_cd(drive, toc, tracks, outdir, fmt, bitrate, info, report, cancel):
    """Rip tracks (list of track numbers). report(kind, *args) is called
    from this worker thread: ("progress", pct, label), ("file", path),
    ("done", n), ("stopped", n), ("error", msg)."""
    if info and (info.get("artist") or info.get("album")):
        outdir = os.path.join(outdir, safe_filename(
            f"{info.get('artist') or 'Unknown Artist'} - {info.get('album') or 'Unknown Album'}"))
    os.makedirs(outdir, exist_ok=True)
    ext = CD_FORMAT_INFO[fmt][1]
    n_disc = len(toc["offsets"])
    done = 0
    for idx, track in enumerate(tracks, start=1):
        meta = ((info or {}).get("tracks") or {}).get(track - toc["first"] + 1) or {}
        name = (f"{track:02d} - {safe_filename(meta['title'])}" if meta.get("title")
                else f"track_{track:02d}")
        path = os.path.join(outdir, name + ext)
        label = f"Track {track:02d} ({idx}/{len(tracks)})"
        total = max(1, toc["lengths"][track] * CD_SECTOR_BYTES)
        written = 0
        enc = meter = None
        try:
            enc = TrackEncoder(path, fmt, bitrate)
            meter = LoudnessMeter()
            for pcm in drive.iter_pcm(track, toc, cancel):
                enc.write(pcm)
                meter.add(pcm)
                written += len(pcm)
                report("progress", min(99, int(written * 100 / total)), label)
            enc.close()
            enc = None
            if cancel.is_set():
                try:
                    os.remove(path)
                except OSError:
                    _log_swallowed()
                report("stopped", done)
                return
            tags = {"tracknumber": f"{track}/{n_disc}"}
            if info:
                tags.update({"title": meta.get("title"),
                             "artist": meta.get("artist") or info.get("artist"),
                             "album": info.get("album"), "albumartist": info.get("artist"),
                             "date": info.get("date"), "discnumber": info.get("disc")})
            rg = meter.result()
            if rg:
                tags["replaygain_track_gain"] = f"{rg[0]:+.2f} dB"
                tags["replaygain_track_peak"] = f"{rg[1]:.6f}"
            write_cd_tags(path, fmt, tags)
            done += 1
            report("file", path)
        except Exception as e:
            traceback.print_exc()
            if enc is not None:
                try:
                    enc.close()
                except Exception:
                    _log_swallowed()
            report("error", f"Track {track}: {e}")
            return
    report("done", done)


# ------------------------------------------------------------------------
class CdWindow:
    """Audio CD window: play the CD in XZN or rip it (MP3, OGG, Opus, AAC,
    FLAC, ALAC, WAV, AIFF, WavPack;
    titles from MusicBrainz, tags + ReplayGain). Opened with the CD
    button; a second click closes it like the other tool windows."""

    def __init__(self, master, app):
        self.app = app
        p = app.palette
        self.palette = p
        self.win = XToplevel(master)
        self.win.title("CD – XZN")
        self.win.configure(bg=p["PANEL"])
        self.win.resizable(True, True)
        self.win.transient(master)
        apply_window_icon(self.win)
        try:
            app._attach_macos_menu(self.win)
        except Exception:
            _log_swallowed()

        self.drives = []
        self.drive = None
        self.toc = None
        self.info = None
        self.ripping = False
        self._cancel = None
        self._token = 0
        self._queue = queue.Queue()
        self._encoders = cd_encoders()
        cfg = app._cd_settings
        self.format_var = tk.StringVar(value=cfg.get("format") if cfg.get("format") in self._encoders
                                       else ("MP3" if "MP3" in self._encoders else "FLAC" if "FLAC" in self._encoders else "WAV"))
        self.bitrate_var = tk.StringVar(value=cfg.get("bitrate") or "320")
        self.eject_var = tk.BooleanVar(value=bool(cfg.get("eject", True)))
        self.outdir = cfg.get("outdir") or os.path.join(os.path.expanduser("~"), "Music", "XZN-Rips")
        self.drive_var = tk.StringVar(value="")

        frame = tk.Frame(self.win, bg=p["PANEL"], padx=12, pady=10)
        frame.pack(fill="both", expand=True)

        # --- Drive row --------------------------------------------------
        top = tk.Frame(frame, bg=p["PANEL"])
        top.pack(fill="x")
        tk.Label(top, text="DRIVE", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self.drive_menu_box = tk.Frame(top, bg=p["PANEL"])
        self.drive_menu_box.pack(side="left", padx=(6, 6))
        app._mkbtn(top, "SCAN", self.scan, w=6).pack(side="left")
        self.btn_eject = app._mkbtn(top, "EJECT", self.eject, w=6)
        self.btn_eject.pack(side="left", padx=(4, 0))

        self.album_lbl = tk.Label(frame, text="", font=FONT_UI_B, width=1,
                                  bg=p["PANEL"], fg=p["ACCENT"], anchor="w")
        self.album_lbl.pack(fill="x", pady=(8, 2))

        # --- Track list -------------------------------------------------
        lrow = tk.Frame(frame, bg=p["SUNKEN"])
        lrow.pack(fill="both", expand=True)
        list_bg = darken(p["BG"], 0.65) if luminance(p["BG"]) < 0.5 else "#ffffff"
        self.listbox = tk.Listbox(lrow, height=12, width=56, selectmode="extended", bd=0,
                                  highlightthickness=0, exportselection=False,
                                  bg=list_bg, fg=p["WHITE"], font=("Courier New", 9),
                                  selectbackground=mix(p["PANEL"], p["ACCENT"], 0.35),
                                  selectforeground=p["WHITE"], activestyle="none")
        self.listbox.pack(fill="both", expand=True, padx=1, pady=1)
        self.listbox.bind("<Double-Button-1>", lambda e: self.play())
        for seq in ("<Control-a>", "<Control-A>", "<Command-a>"):
            try:
                self.listbox.bind(seq, lambda e: (self.listbox.selection_set(0, "end"), "break")[1])
            except tk.TclError:
                _log_swallowed()

        # --- Options ----------------------------------------------------
        opt = tk.Frame(frame, bg=p["PANEL"])
        opt.pack(fill="x", pady=(8, 0))
        tk.Label(opt, text="FORMAT", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        formats = [f for f in CD_FORMATS if f in self._encoders]
        # Click opens the list, the mouse wheel switches directly.
        hint = "\nClick: list · Wheel: change"
        self.format_btn = FlatOptionMenu(
            opt, self.format_var, formats, palette=p, width=5, wheel=True,
            on_change=lambda v: (self._update_bitrate_state(), self._save()),
            tip=lambda: CD_FORMAT_TIPS.get(self.format_var.get(), "") + hint)
        self.format_btn.pack(side="left", padx=(6, 12))
        tk.Label(opt, text="BITRATE", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self.bitrate_btn = FlatOptionMenu(
            opt, self.bitrate_var, CD_BITRATES, palette=p, width=4, wheel=True,
            on_change=lambda v: self._save(),
            tip=lambda: ("Bitrate in kbit/s" if self.format_var.get() in CD_LOSSY
                         else "Not used: " + self.format_var.get() + " is lossless") + hint)
        self.bitrate_btn.pack(side="left", padx=(6, 12))
        self._update_bitrate_state()
        tk.Checkbutton(opt, text="Eject when done", variable=self.eject_var,
                       command=self._save, bg=p["PANEL"], fg=p["WHITE"],
                       activebackground=p["PANEL"], activeforeground=p["ACCENT"],
                       selectcolor=p["SUNKEN"], font=FONT_UI, bd=0,
                       highlightthickness=0).pack(side="left")

        od = tk.Frame(frame, bg=p["PANEL"])
        od.pack(fill="x", pady=(6, 0))
        tk.Label(od, text="OUTPUT", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self.outdir_lbl = tk.Label(od, text=self.outdir, font=FONT_UI, width=1, anchor="w",
                                   bg=p["SUNKEN"], fg=p["WHITE"], padx=6)
        self.outdir_lbl.pack(side="left", fill="x", expand=True, padx=(6, 4), ipady=2)
        app._mkbtn(od, "…", self.pick_outdir, w=3).pack(side="left")

        self.progress = tk.Canvas(frame, height=12, bg=p["SUNKEN"], highlightthickness=0)
        self.progress.pack(fill="x", pady=(8, 4))

        brow = tk.Frame(frame, bg=p["PANEL"])
        brow.pack(fill="x")
        app._mkbtn(brow, "▶ PLAY", self.play, w=8).pack(side="left")
        app._mkbtn(brow, "RIP ALL", lambda: self.rip(selected_only=False), w=8).pack(side="left", padx=(4, 0))
        app._mkbtn(brow, "RIP SELECTED", lambda: self.rip(selected_only=True), w=13).pack(side="left", padx=(4, 0))
        app._mkbtn(brow, "STOP", self.stop_rip, w=6).pack(side="left", padx=(4, 0))
        app._mkbtn(brow, "OPEN FOLDER", self.open_folder, w=12).pack(side="right")

        self.status = tk.Label(frame, text="", font=FONT_UI, width=1, anchor="w",
                               bg=p["PANEL"], fg=p["GRAY"])
        self.status.pack(fill="x", pady=(6, 0))

        # Close button like in the other XZN windows
        tk.Frame(frame, bg=p["ACCENT_LO"], height=1).pack(fill="x", pady=(8, 8))
        footer = tk.Frame(frame, bg=p["PANEL"])
        footer.pack(fill="x")
        make_flat_button(footer, "Close", self.close, palette=p,
                         padx=14, pady=4).pack(side="right")

        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", lambda e: self.close())

        self.win.update_idletasks()
        mx = master.winfo_rootx() + master.winfo_width() // 2
        my = master.winfo_rooty() + master.winfo_height() // 2
        w, h = self.win.winfo_width(), self.win.winfo_height()
        self.win.geometry(f"+{max(0, mx - w // 2)}+{max(0, my - h // 2)}")
        try:
            app._extra_alpha_windows.append(self.win)
        except Exception:
            _log_swallowed()
        self._poll()
        self.win.after(50, self.scan)

    # --- helpers ---------------------------------------------------------
    def _set_status(self, text, error=False):
        try:
            self.status.config(text=text, fg=self.palette["ERR"] if error else self.palette["GRAY"])
        except Exception:
            _log_swallowed()

    def _update_bitrate_state(self):
        """Bitrate only matters for lossy formats: gray it out otherwise."""
        try:
            self.bitrate_btn.set_enabled(self.format_var.get() in CD_LOSSY)
        except Exception:
            _log_swallowed()

    def _save(self):
        self.app._cd_settings = {"format": self.format_var.get(), "bitrate": self.bitrate_var.get(),
                                 "eject": bool(self.eject_var.get()), "outdir": self.outdir}
        self.app._persist_settings()

    def _draw_progress(self, pct, label=""):
        c = self.progress
        try:
            c.delete("all")
            w = max(c.winfo_width(), 10)
            c.create_rectangle(0, 0, int(w * pct / 100), 12, fill=self.palette["ACCENT"], width=0)
            if label:
                c.create_text(6, 6, text=f"{label}  {pct}%", anchor="w",
                              fill=self.palette["WHITE"], font=("Helvetica", 8))
        except Exception:
            _log_swallowed()

    def _track_label(self, n):
        sec = self.toc["lengths"][n] / CD_SECTORS_PER_SECOND
        title, artist = self.track_title(n)
        name = title or "Audio Track"
        if title and artist and self.info and artist != self.info.get("artist"):
            name += f"  ·  {artist}"
        return f"{n:02d}  {fmt_time(sec):>6}  {name}"

    def track_title(self, n):
        if not self.info or not self.toc:
            return "", ""
        t = (self.info.get("tracks") or {}).get(n - self.toc["first"] + 1) or {}
        return t.get("title") or "", t.get("artist") or ""

    def _render(self):
        self.listbox.delete(0, "end")
        if not self.toc:
            return
        for n in sorted(self.toc["offsets"]):
            self.listbox.insert("end", self._track_label(n))
        info = self.info
        if info and (info.get("artist") or info.get("album")):
            txt = f"{info.get('artist') or '?'} – {info.get('album') or '?'}"
            if info.get("date"):
                txt += f" ({info['date']})"
            if info.get("disc"):
                txt += f"  [CD {info['disc']}]"
            self.album_lbl.config(text=txt)
        else:
            self.album_lbl.config(text="")

    def _selected_tracks(self):
        tracks = sorted(self.toc["offsets"]) if self.toc else []
        return [tracks[i] for i in self.listbox.curselection() if i < len(tracks)]

    # --- scan / lookup ---------------------------------------------------
    def scan(self):
        self.drives = list_cd_drives()
        for w in self.drive_menu_box.winfo_children():
            w.destroy()
        if not self.drives:
            self.drive = self.toc = self.info = None
            self._render()
            self._set_status("No audio CD found." if IS_MAC else "No CD drive found.")
            return
        labels = [d.label for d in self.drives]
        if self.drive_var.get() not in labels:
            self.drive_var.set(labels[0])
        FlatOptionMenu(self.drive_menu_box, self.drive_var, labels, palette=self.palette,
                       width=14, on_change=lambda v: self._read_disc()).pack()
        self._read_disc()

    def _read_disc(self):
        self.drive = next((d for d in self.drives if d.label == self.drive_var.get()), None)
        self.toc = self.info = None
        self._render()
        if self.drive is None:
            return
        self._set_status("Reading CD …")
        self._token += 1
        token, drive = self._token, self.drive

        def work():
            try:
                if hasattr(drive, "_toc"):
                    drive._toc = None
                toc = drive.read_toc() if not hasattr(drive, "toc") else drive.toc()
            except Exception as e:
                if _cd_no_disc(e):
                    self._queue.put(("no_disc", token, drive.label))
                else:
                    self._queue.put(("toc_error", token, str(e)))
                return
            if not toc:                      # data CD / DVD without audio tracks
                self._queue.put(("no_audio", token, drive.label))
                return
            self._queue.put(("toc", token, toc))
            self._queue.put(("info", token, lookup_cd_info(toc)))

        threading.Thread(target=work, daemon=True).start()

    # --- actions ---------------------------------------------------------
    def play(self):
        if not self.toc or self.drive is None:
            return
        tracks = sorted(self.toc["offsets"])
        sel = self.listbox.curselection()
        start = tracks[sel[0]] if sel else tracks[0]
        items = []
        for n in tracks:
            path = self.drive.play_path(n)
            if not path:
                continue
            title, artist = self.track_title(n)
            if title and artist:
                name = f"{artist} - {title}"
            else:
                name = title or f"CD Track {n:02d}"
            items.append((path, name, self.toc["lengths"][n] / CD_SECTORS_PER_SECOND, n == start))
        self.app.play_cd_tracks(items)
        self._set_status(f"Playing the CD in XZN ({len(items)} tracks).")

    def rip(self, selected_only=False):
        if self.ripping or not self.toc or self.drive is None:
            return
        tracks = self._selected_tracks() if selected_only else sorted(self.toc["offsets"])
        if not tracks:
            mod = "Cmd" if IS_MAC else "Ctrl"
            self._set_status(f"Select the tracks to rip first ({mod}/Shift + click, {mod}+A for all).",
                             error=True)
            return
        fmt, br = self.format_var.get(), self.bitrate_var.get()
        if fmt not in self._encoders:
            self._set_status(f"{fmt} encoding is not available on this system.", error=True)
            return
        # Reading the disc for playback and ripping at the same time
        # makes both stutter: stop CD playback first.
        self.app.stop_cd_playback(self.drive)
        self.ripping = True
        self._cancel = threading.Event()
        self._save()
        drive, toc, info, outdir, cancel = self.drive, self.toc, self.info, self.outdir, self._cancel

        def report(kind, *args):
            self._queue.put(("rip_" + kind,) + args)

        threading.Thread(target=rip_cd, args=(drive, toc, tracks, outdir, fmt, br, info,
                                              report, cancel), daemon=True).start()
        self._set_status(f"Ripping {len(tracks)} track(s) …")

    def stop_rip(self):
        if self.ripping and self._cancel is not None:
            self._cancel.set()
            self._set_status("Stopping after the current read …")

    def eject(self):
        if self.ripping or self.drive is None:
            return
        drive = self.drive
        self.app.stop_cd_playback(drive)
        self.toc = self.info = None
        self._render()

        def work():
            try:
                drive.eject()
                self._queue.put(("ejected",))
            except Exception as e:
                self._queue.put(("eject_error", str(e)))

        threading.Thread(target=work, daemon=True).start()

    def pick_outdir(self):
        d = self.app.ask_file("dir", "rip", "Rip CDs to", initialdir=self.outdir, parent=self.win)
        if d:
            self.outdir = d
            self.outdir_lbl.config(text=d)
            self._save()

    def open_folder(self):
        try:
            os.makedirs(self.outdir, exist_ok=True)
        except Exception:
            _log_swallowed()
        open_with_system(self.outdir)

    # --- worker messages -------------------------------------------------
    def _poll(self):
        try:
            while True:
                msg = self._queue.get_nowait()
                kind = msg[0]
                if kind in ("toc", "info", "toc_error", "no_disc", "no_audio") and msg[1] != self._token:
                    continue
                if kind == "toc":
                    self.toc = msg[2]
                    self._render()
                    total = sum(self.toc["lengths"].values()) / CD_SECTORS_PER_SECOND
                    self._set_status(f"{len(self.toc['offsets'])} tracks — {fmt_time(total)}. "
                                     "Looking up CD info …")
                elif kind == "toc_error":
                    self._set_status(f"Could not read the CD: {msg[2]}", error=True)
                elif kind == "no_disc":
                    self._set_status(f"No CD in drive {msg[2]}.")
                elif kind == "no_audio":
                    self._set_status(f"The disc in {msg[2]} has no audio tracks.")
                elif kind == "info":
                    self.info = msg[2]
                    sel = self.listbox.curselection()
                    self._render()
                    if sel:
                        self.listbox.selection_clear(0, "end")
                        for i in sel:
                            self.listbox.selection_set(i)
                    if self.toc:
                        n = len(self.toc["offsets"])
                        self._set_status((f"{n} tracks — CD info from MusicBrainz." if self.info
                                          else f"{n} tracks — no CD info found (files: track_XX).")
                                         + (" Cmd" if IS_MAC else " Ctrl") + "/Shift + click selects tracks.")
                elif kind == "rip_progress":
                    self._draw_progress(msg[1], msg[2])
                elif kind == "rip_file":
                    print(f"[XZN] Ripped: {msg[1]}")
                elif kind in ("rip_done", "rip_stopped", "rip_error"):
                    self.ripping = False
                    self._draw_progress(0)
                    if kind == "rip_done":
                        self._set_status(f"Done — {msg[1]} track(s) ripped.")
                        if self.eject_var.get():
                            self.eject()
                    elif kind == "rip_stopped":
                        self._set_status(f"Stopped after {msg[1]} track(s).")
                    else:
                        self._set_status(f"Rip failed: {msg[1]}", error=True)
                elif kind == "ejected":
                    self._set_status("CD ejected.")
                    if IS_MAC:
                        self.win.after(1500, self.scan)
                elif kind == "eject_error":
                    self._set_status(f"Eject failed: {msg[1]}", error=True)
        except queue.Empty:
            pass
        except Exception:
            _log_swallowed()
        try:
            if self.win.winfo_exists():
                self.win.after(100, self._poll)
        except Exception:
            _log_swallowed()

    def close(self):
        """Close the window. While ripping it is only hidden, so the rip
        continues; the CD button brings it back."""
        if self.ripping:
            try:
                self.win.withdraw()
            except Exception:
                _log_swallowed()
            return
        try:
            if self.win in self.app._extra_alpha_windows:
                self.app._extra_alpha_windows.remove(self.win)
        except Exception:
            _log_swallowed()
        try:
            self.win.destroy()
        except Exception:
            _log_swallowed()


# ------------------------------------------------------------------------
# Media keys
# ------------------------------------------------------------------------
# Both backends run in their own daemon thread and only ever put
# ("mediakey", action) tuples into the app's event queue, which the Tk
# thread polls. Actions: playpause, play, pause, stop, next, prev.

class WindowsMediaKeys:
    """Global hotkeys for the keyboard media keys (Windows, ctypes only).
    If another program already owns a key, that key is skipped."""

    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    MOD_NOREPEAT = 0x4000
    KEYS = {1: (0xB3, "playpause"), 2: (0xB0, "next"),
            3: (0xB1, "prev"), 4: (0xB2, "stop")}

    def __init__(self, events):
        self.events = events
        self._tid = None
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="xzn-mediakeys")

    def start(self):
        self._thread.start()

    def update(self, **status):
        pass  # nothing to publish on Windows

    def _run(self):
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        self._tid = ctypes.windll.kernel32.GetCurrentThreadId()
        registered = []
        for hk_id, (vk, name) in self.KEYS.items():
            if user32.RegisterHotKey(None, hk_id, self.MOD_NOREPEAT, vk):
                registered.append(hk_id)
            else:
                print(f"[XZN] Media key '{name}' is in use by another program")
        if not registered:
            return
        print(f"[XZN] Media keys active ({len(registered)} keys)")
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY and msg.wParam in self.KEYS:
                    self.events.put(("mediakey", self.KEYS[msg.wParam][1]))
        finally:
            for hk_id in registered:
                user32.UnregisterHotKey(None, hk_id)

    def stop(self):
        if self._tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)
            except Exception:
                _log_swallowed()


class MprisMediaKeys:
    """
    Linux: registers XZN as an MPRIS media player on the session D-Bus
    (org.mpris.MediaPlayer2.xzn). Desktop environments route the media
    keys to MPRIS players and show title/status in their media widgets.
    Uses 'jeepney' (pure Python); without it this backend is skipped.
    """

    BUS_NAME = "org.mpris.MediaPlayer2.xzn"
    PATH = "/org/mpris/MediaPlayer2"
    ROOT_IF = "org.mpris.MediaPlayer2"
    PLAYER_IF = "org.mpris.MediaPlayer2.Player"
    PROPS_IF = "org.freedesktop.DBus.Properties"

    INTROSPECT = """<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
 <interface name="org.freedesktop.DBus.Introspectable">
  <method name="Introspect"><arg type="s" direction="out"/></method>
 </interface>
 <interface name="org.freedesktop.DBus.Properties">
  <method name="Get"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
  <method name="GetAll"><arg type="s" direction="in"/><arg type="a{sv}" direction="out"/></method>
  <method name="Set"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/></method>
  <signal name="PropertiesChanged"><arg type="s"/><arg type="a{sv}"/><arg type="as"/></signal>
 </interface>
 <interface name="org.mpris.MediaPlayer2">
  <method name="Raise"/><method name="Quit"/>
  <property name="CanQuit" type="b" access="read"/>
  <property name="CanRaise" type="b" access="read"/>
  <property name="HasTrackList" type="b" access="read"/>
  <property name="Identity" type="s" access="read"/>
  <property name="SupportedUriSchemes" type="as" access="read"/>
  <property name="SupportedMimeTypes" type="as" access="read"/>
 </interface>
 <interface name="org.mpris.MediaPlayer2.Player">
  <method name="Next"/><method name="Previous"/><method name="Pause"/>
  <method name="PlayPause"/><method name="Stop"/><method name="Play"/>
  <method name="Seek"><arg type="x" direction="in"/></method>
  <method name="SetPosition"><arg type="o" direction="in"/><arg type="x" direction="in"/></method>
  <method name="OpenUri"><arg type="s" direction="in"/></method>
  <signal name="Seeked"><arg type="x"/></signal>
  <property name="PlaybackStatus" type="s" access="read"/>
  <property name="Rate" type="d" access="read"/>
  <property name="Metadata" type="a{sv}" access="read"/>
  <property name="Volume" type="d" access="read"/>
  <property name="Position" type="x" access="read"/>
  <property name="MinimumRate" type="d" access="read"/>
  <property name="MaximumRate" type="d" access="read"/>
  <property name="CanGoNext" type="b" access="read"/>
  <property name="CanGoPrevious" type="b" access="read"/>
  <property name="CanPlay" type="b" access="read"/>
  <property name="CanPause" type="b" access="read"/>
  <property name="CanSeek" type="b" access="read"/>
  <property name="CanControl" type="b" access="read"/>
 </interface>
</node>"""

    ACTIONS = {"PlayPause": "playpause", "Play": "play", "Pause": "pause",
               "Stop": "stop", "Next": "next", "Previous": "prev"}

    def __init__(self, events, position_fn=None):
        self.events = events
        self.position_fn = position_fn
        self._lock = threading.Lock()
        self._status = "Stopped"
        self._title = ""
        self._artist = ""
        self._length = 0.0
        self._track_no = 0
        self._outbox = queue.Queue()
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="xzn-mpris")

    @staticmethod
    def available():
        try:
            import jeepney  # noqa: F401
            return bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
        except Exception:
            return False

    def start(self):
        self._thread.start()

    def stop(self):
        self._running = False

    # --- state published to the desktop ---------------------------------
    def update(self, status=None, title=None, artist=None, length=None, new_track=False):
        changed = {}
        with self._lock:
            if status is not None and status != self._status:
                self._status = status
                changed["PlaybackStatus"] = ("s", status)
            meta_changed = new_track
            for attr, val in (("_title", title), ("_artist", artist), ("_length", length)):
                if val is not None and val != getattr(self, attr):
                    setattr(self, attr, val)
                    meta_changed = True
            if new_track:
                self._track_no += 1
            if meta_changed:
                changed["Metadata"] = ("a{sv}", self._metadata())
        if changed:
            self._outbox.put(changed)

    def _metadata(self):
        md = {"mpris:trackid": ("o", f"/org/xzn/track/{self._track_no}")}
        if self._title:
            md["xesam:title"] = ("s", self._title)
        if self._artist:
            md["xesam:artist"] = ("as", [self._artist])
        if self._length > 0:
            md["mpris:length"] = ("x", int(self._length * 1_000_000))
        return md

    def _props(self, iface):
        if iface == self.ROOT_IF:
            return {
                "CanQuit": ("b", False), "CanRaise": ("b", False),
                "HasTrackList": ("b", False), "Identity": ("s", "XZN"),
                "SupportedUriSchemes": ("as", []), "SupportedMimeTypes": ("as", []),
            }
        if iface == self.PLAYER_IF:
            pos = 0
            try:
                if self.position_fn is not None:
                    pos = int(float(self.position_fn()) * 1_000_000)
            except Exception:
                _log_swallowed()
            with self._lock:
                return {
                    "PlaybackStatus": ("s", self._status),
                    "Rate": ("d", 1.0), "MinimumRate": ("d", 1.0), "MaximumRate": ("d", 1.0),
                    "Metadata": ("a{sv}", self._metadata()),
                    "Volume": ("d", 1.0), "Position": ("x", pos),
                    "CanGoNext": ("b", True), "CanGoPrevious": ("b", True),
                    "CanPlay": ("b", True), "CanPause": ("b", True),
                    "CanSeek": ("b", False), "CanControl": ("b", True),
                }
        return None

    # --- D-Bus loop -----------------------------------------------------
    def _run(self):
        try:
            from jeepney import MessageType, HeaderFields, DBusAddress, \
                new_method_return, new_error, new_signal
            from jeepney.bus_messages import message_bus
            from jeepney.io.blocking import open_dbus_connection
        except Exception as e:
            print(f"[XZN] MPRIS disabled (jeepney missing): {e}")
            return
        try:
            conn = open_dbus_connection(bus="SESSION")
            reply = conn.send_and_get_reply(message_bus.RequestName(self.BUS_NAME), timeout=5)
            if reply.body[0] not in (1, 4):   # primary owner / already owner
                print(f"[XZN] MPRIS name {self.BUS_NAME} is taken (another XZN running?)")
                conn.close()
                return
        except Exception as e:
            print(f"[XZN] MPRIS disabled (no session bus): {e}")
            return
        print("[XZN] Media keys active (MPRIS)")
        emitter = DBusAddress(self.PATH, interface=self.PROPS_IF)

        while self._running:
            try:
                while True:
                    changed = self._outbox.get_nowait()
                    conn.send(new_signal(emitter, "PropertiesChanged", "sa{sv}as",
                                         (self.PLAYER_IF, changed, [])))
            except queue.Empty:
                pass
            except Exception as e:
                print(f"[XZN] MPRIS signal failed: {e}")
            try:
                msg = conn.receive(timeout=0.25)
            except TimeoutError:
                continue
            except Exception as e:
                print(f"[XZN] MPRIS connection lost: {e}")
                break
            hdr = msg.header
            if hdr.message_type != MessageType.method_call:
                continue
            f = hdr.fields
            iface = f.get(HeaderFields.interface, "")
            member = f.get(HeaderFields.member, "")
            try:
                if f.get(HeaderFields.path) != self.PATH:
                    resp = new_error(msg, "org.freedesktop.DBus.Error.UnknownObject")
                elif member == "Introspect":
                    resp = new_method_return(msg, "s", (self.INTROSPECT,))
                elif iface == self.PROPS_IF and member == "GetAll":
                    props = self._props(msg.body[0])
                    resp = (new_method_return(msg, "a{sv}", (props,)) if props is not None
                            else new_error(msg, "org.freedesktop.DBus.Error.UnknownInterface"))
                elif iface == self.PROPS_IF and member == "Get":
                    props = self._props(msg.body[0]) or {}
                    if msg.body[1] in props:
                        resp = new_method_return(msg, "v", (props[msg.body[1]],))
                    else:
                        resp = new_error(msg, "org.freedesktop.DBus.Error.UnknownProperty")
                elif iface == self.PROPS_IF and member == "Set":
                    resp = new_error(msg, "org.freedesktop.DBus.Error.PropertyReadOnly")
                elif member in self.ACTIONS:
                    self.events.put(("mediakey", self.ACTIONS[member]))
                    resp = new_method_return(msg)
                elif member in ("Raise", "Quit", "Seek", "SetPosition", "OpenUri"):
                    resp = new_method_return(msg)   # accepted, not supported
                else:
                    resp = new_error(msg, "org.freedesktop.DBus.Error.UnknownMethod")
                conn.send(resp)
            except Exception as e:
                print(f"[XZN] MPRIS request {iface}.{member} failed: {e}")
        try:
            conn.close()
        except Exception:
            _log_swallowed()


# ------------------------------------------------------------------------
# ------------------------------------------------------------------------
# Single instance
# ------------------------------------------------------------------------
# Opening a file with XZN while XZN is already running must not start a
# second player (two players would fight over the sound card and the
# settings file). The first XZN listens on a fixed local port (only on
# 127.0.0.1, per user); a second start sends its files there and quits.
# A random key in the user's own settings folder makes sure only this
# user's XZN is talked to.

def _instance_port():
    import getpass
    import zlib
    try:
        user = getpass.getuser()
    except Exception:
        user = os.path.expanduser("~")
    return 49152 + zlib.crc32(f"XZN:{user}".encode("utf-8")) % 16000


def _instance_key_path():
    return os.path.join(_get_app_data_dir(), "instance.key")


class InstanceServer:
    MAX_MESSAGE = 1024 * 1024

    def __init__(self, sock, key):
        self._sock, self._key = sock, key
        self._lock = threading.Lock()
        self._pending = None            # None = nothing; list = files (may be empty)
        threading.Thread(target=self._serve, name="xzn-instance", daemon=True).start()

    @classmethod
    def start(cls):
        """Listen for other XZN starts. Returns the server, False if the
        port is taken (another XZN runs), or None if this is not possible."""
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if IS_WINDOWS:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", _instance_port()))
            s.listen(8)
        except OSError:
            s.close()
            return False
        key = os.urandom(16).hex()
        try:
            path = _instance_key_path()
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(key)
        except Exception as e:
            print(f"[XZN] Single instance disabled: {e}")
            s.close()
            return None
        return cls(s, key)

    def _serve(self):
        while True:
            try:
                conn, _addr = self._sock.accept()
            except OSError:
                return
            try:
                conn.settimeout(3.0)
                data = b""
                while len(data) <= self.MAX_MESSAGE:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                head, _, body = data.partition(b"\n")
                if head.decode("ascii", "replace") != "XZN1 " + self._key:
                    continue
                files = [p for p in json.loads(body.decode("utf-8")) if isinstance(p, str)]
                with self._lock:
                    self._pending = (self._pending or []) + files
                conn.sendall(b"OK")
            except Exception:
                _log_swallowed()
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def take(self):
        """Files received since the last call (list), or None."""
        with self._lock:
            files, self._pending = self._pending, None
        return files


def send_to_running_instance(files, wait=3.0):
    """Give the files to the XZN that is already running. True if it
    took them; False if there is none (then this one starts normally)."""
    import socket
    try:
        with open(_instance_key_path(), "r") as f:
            key = f.read().strip()
    except Exception:
        return False
    if IS_WINDOWS:
        try:   # let the running XZN come to the front
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(-1)
        except Exception:
            pass
    msg = ("XZN1 " + key + "\n").encode("ascii") + json.dumps(list(files)).encode("utf-8")
    deadline = time.monotonic() + wait
    while True:
        try:
            with socket.create_connection(("127.0.0.1", _instance_port()), timeout=2.0) as c:
                c.sendall(msg)
                c.shutdown(socket.SHUT_WR)
                return c.recv(2) == b"OK"
        except OSError:
            # The port is taken but nobody answered yet: the other XZN may
            # still be starting (several files opened at once).
            if time.monotonic() > deadline:
                return False
            time.sleep(0.2)


# ------------------------------------------------------------------------
# Own title bar (window frame) - system specific parts
# ------------------------------------------------------------------------
# XZN draws its own title bar in the theme colors. Each system needs its
# own way to drop the standard frame while keeping the window a normal
# app window (taskbar, Alt+Tab, keyboard):
#   Windows - frameless Tk window, then marked as a normal app window again
#             (otherwise it would vanish from the taskbar and Alt+Tab)
#   Linux   - the window manager is asked to draw no frame (Motif hint);
#             the window stays managed, so focus, taskbar and minimize work
#   macOS   - frameless windows get no keyboard there, so the native title
#             bar stays: made transparent, without title, in the theme
#             color, with the usual red/yellow/green buttons
# Ctrl+Shift+T (or right-click on the bar) switches back to the system frame.

def small_button(parent, palette, icon, cmd, tip):
    """Half-height button in the XZN button style (title rows)."""
    p = palette
    bg = button_bg(p)
    img = ImageTk.PhotoImage(draw_icon(icon, 9, p["WHITE"]))
    b = tk.Label(parent, image=img, bg=bg, relief="raised", bd=1,
                 width=28, height=11, cursor="hand2")
    b._xzn_img = img
    b._xzn_ring = True                  # keeps its fine line in Outline
    register_button(b, p)

    def press(down):
        if BUTTON_STYLE == "Classic":       # pressed look only for Classic
            b.config(relief="sunken" if down else "raised")
    b.bind("<Leave>", lambda e: press(False), add="+")
    b.bind("<ButtonPress-1>", lambda e: (press(True), "break")[1])
    b.bind("<ButtonRelease-1>", lambda e: (press(False),
           cmd() if 0 <= e.x < b.winfo_width() and 0 <= e.y < b.winfo_height() else None))
    Tooltip(b, tip, p)
    return b


def title_label(parent, palette, text):
    """Window name, always centered in its title row."""
    lbl = tk.Label(parent, text=text, font=FONT_UI_B, bg=parent.cget("bg"),
                   fg=palette["WHITE"], bd=0, padx=0, pady=0)
    lbl.place(relx=0.5, rely=0.5, anchor="center")
    return lbl


class OwnFrame:
    """XZN's own title row for a tool window (Info, CD, Video, Color
    Scheme, Equalizer): XZN icon left, the window's name centered, a
    small close button right - the same look as the main window. The
    system frame is switched off like there; macOS keeps its native bar
    (title centered anyway), colored like the window.
    """
    GRIP = 5

    def __init__(self, win, palette, title, resizable=False, grip_color=None):
        self.win, self.p, self.title = win, palette, title
        self.resizable = resizable
        self.grip_color = grip_color
        self.row = None
        self.grips = []
        self.frameless = False
        self.enabled = False
        cmd = ""
        try:
            cmd = win.protocol("WM_DELETE_WINDOW")
        except Exception:
            _log_swallowed()
        self._close = (lambda: win.tk.call(cmd)) if cmd else win.destroy

    # --- switching ------------------------------------------------------
    def enable(self, on):
        if on == self.enabled:
            return
        self.enabled = on
        try:
            if IS_MAC:
                self.win.after(60, self._mac)
                return
            if on:
                self._frame_off()
            else:
                self._frame_on()
        except Exception as e:
            print(f"[XZN] Own window frame ({self.title}): {e}")

    def _mac(self):
        try:
            ok = _mac_fullsize(self.win, self.enabled)
        except Exception as e:
            print(f"[XZN] macOS title bar ({self.title}): {e}")
            ok = False
        if self.enabled and ok:
            if self.row is None:
                self._build_row()
        elif self.row is not None:
            self.row.destroy()
            self.row = None

    def _frame_off(self):
        if self.win.grid_slaves():
            return                      # packed title row not possible here
        if IS_WINDOWS:
            self.win.overrideredirect(True)
            self.win.after(60, self._win_look)
            ok = True
        else:
            ok = _x11_set_decorations(self.win, False)
            if ok and not getattr(self, "_watching", False):
                self._watching = True
                _x11_watch_map(self.win, lambda: self.frameless)
        if not ok:
            self.enabled = False
            return
        self.frameless = True
        self._build_row()
        if not IS_WINDOWS:
            self.win.config(highlightthickness=1, highlightbackground=self.p["ACCENT_LO"],
                            highlightcolor=self.p["ACCENT_LO"])
        if self.resizable:
            self._make_grips()

    def _frame_on(self):
        if self.row is not None:
            self.row.destroy()
            self.row = None
        for g in self.grips:
            g.destroy()
        self.grips = []
        if not self.frameless:
            return
        self.frameless = False
        if IS_WINDOWS:
            self.win.overrideredirect(False)
        else:
            _x11_set_decorations(self.win, True)
            self.win.config(highlightthickness=0)

    def _win_look(self):
        try:
            _win_frame_look(self.win, self.p["ACCENT_LO"])
        except Exception as e:
            print(f"[XZN] Window border ({self.title}): {e}")

    def recolor(self, palette):
        """New color scheme: rebuild the title row in the new colors."""
        self.p = palette
        if IS_MAC:
            if self.row is not None:
                self.row.destroy()
                self._build_row()
            return
        if not self.frameless:
            return
        if self.row is not None:
            self.row.destroy()
        self._build_row()
        if not IS_WINDOWS:
            self.win.config(highlightbackground=palette["ACCENT_LO"], highlightcolor=palette["ACCENT_LO"])
        else:
            self._win_look()
        for g in self.grips:
            g.config(bg=self.grip_color or self.win.cget("bg"))
        self._place_grips()

    # --- full screen (video): the system frame comes back meanwhile ----
    def suspend(self):
        if self.frameless:
            if self.row is not None:
                self.row.pack_forget()
            for g in self.grips:
                g.place_forget()
            if IS_WINDOWS:
                self.win.overrideredirect(False)

    def resume(self):
        if self.frameless:
            if IS_WINDOWS:
                self.win.overrideredirect(True)
                self.win.after(60, self._win_look)
            first = [w for w in self.win.pack_slaves() if w is not self.row]
            if self.row is not None:
                self.row.pack(side="top", fill="x", **({"before": first[0]} if first else {}))
            self._place_grips()

    # --- title row ----------------------------------------------------
    def _build_row(self):
        p = self.p
        first = self.win.pack_slaves()
        # macOS: as high as its title bar, which now lies over this row
        row = tk.Frame(self.win, bg=p["PANEL"], height=28 if IS_MAC else 24)
        row.pack(side="top", fill="x", **({"before": first[0]} if first else {}))
        row.pack_propagate(False)
        self.row = row
        parts = [row]
        if IS_MAC:                     # the window's own buttons sit on the left
            parts.append(title_label(row, p, self.title))
            for w in parts:
                w.bind("<ButtonPress-1>", self._press)
                w.bind("<B1-Motion>", self._drag)
            return
        img = titlebar_icon(14)
        if img is not None:
            self._icon = ImageTk.PhotoImage(img)
            ic = tk.Label(row, image=self._icon, bg=p["PANEL"], bd=0)
            ic.pack(side="left", padx=(8, 0))
            parts.append(ic)
        parts.append(title_label(row, p, self.title))
        small_button(row, p, "close", self._close, "Close").pack(side="right", padx=(0, 6))
        for w in parts:
            w.bind("<ButtonPress-1>", self._press)
            w.bind("<B1-Motion>", self._drag)

    def _press(self, event):
        self._off = (event.x_root - self.win.winfo_x(), event.y_root - self.win.winfo_y())

    def _drag(self, event):
        off = getattr(self, "_off", None)
        if off:
            self.win.geometry(f"+{event.x_root - off[0]}+{event.y_root - off[1]}")

    # --- resizing at the edges ------------------------------------------
    def _make_grips(self):
        G = self.GRIP
        h, v = "sb_h_double_arrow", "sb_v_double_arrow"
        se = "size_nw_se" if IS_WINDOWS else "bottom_right_corner"
        sw = "size_ne_sw" if IS_WINDOWS else "bottom_left_corner"
        self._spots = []
        for cursor, sides, spot in (
                (h, "w", dict(x=0, y=0, width=G, relheight=1)),
                (h, "e", dict(relx=1, x=-G, y=0, width=G, relheight=1)),
                (v, "s", dict(x=0, rely=1, y=-G, relwidth=1, height=G)),
                (se, "se", dict(relx=1, rely=1, x=-4 * G, y=-G, width=4 * G, height=G)),
                (se, "se", dict(relx=1, rely=1, x=-G, y=-4 * G, width=G, height=4 * G)),
                (sw, "sw", dict(x=0, rely=1, y=-G, width=4 * G, height=G)),
                (sw, "sw", dict(x=0, rely=1, y=-4 * G, width=G, height=4 * G))):
            g = tk.Frame(self.win, cursor=cursor, bd=0, highlightthickness=0,
                         bg=self.grip_color or self.win.cget("bg"))
            g.bind("<ButtonPress-1>", lambda e, s=sides: self._grip_press(e, s))
            g.bind("<B1-Motion>", self._grip_drag)
            self.grips.append(g)
            self._spots.append(spot)
        self._place_grips()

    def _place_grips(self):
        for g, spot in zip(self.grips, getattr(self, "_spots", [])):
            g.place(**spot)
            g.lift()

    def _grip_press(self, event, sides):
        w = self.win
        self._resize = (sides, event.x_root, event.y_root,
                        w.winfo_x(), w.winfo_y(), w.winfo_width(), w.winfo_height())

    def _grip_drag(self, event):
        sides, x0, y0, wx, wy, ww, wh = getattr(self, "_resize", (None,) * 7)
        if sides is None:
            return
        try:
            min_w, min_h = self.win.minsize()
        except Exception:
            min_w, min_h = 200, 150
        dx, dy = event.x_root - x0, event.y_root - y0
        w, h, x = ww, wh, wx
        if "e" in sides:
            w = max(min_w, ww + dx)
        if "w" in sides:
            w = max(min_w, ww - dx)
            x = wx + (ww - w)
        if "s" in sides:
            h = max(min_h, wh + dy)
        self.win.geometry(f"{w}x{h}+{x}+{wy}")


def _alive(win):
    try:
        return bool(win.winfo_exists())
    except Exception:
        return False


def titlebar_icon(size):
    """The XZN icon for the own title bar: the matching size from the
    .ico (drawn for small sizes, so it stays crisp), else the PNG."""
    for name in (ICON_FILENAME, LINUX_ICON_FILENAME, LOGO_FILENAME):
        path = resource_path(name)
        if not os.path.isfile(path):
            continue
        try:
            im = Image.open(path)
            if name.endswith(".ico"):
                sizes = sorted(im.info.get("sizes") or [], key=lambda s: s[0])
                best = next((s for s in sizes if s[0] >= size), None)
                if best:
                    im = im.ico.getimage(best)
            return im.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        except Exception as e:
            print(f"[XZN] Title bar icon {name}: {e}")
    return None


def _win_hwnd(root):
    import ctypes
    root.update_idletasks()
    return ctypes.windll.user32.GetParent(root.winfo_id())


def _win_make_app_window(root):
    """Frameless windows are tool windows on Windows: no taskbar button,
    no Alt+Tab. Turn it back into a normal app window."""
    import ctypes
    user32 = ctypes.windll.user32
    GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = -20, 0x00000080, 0x00040000
    hwnd = _win_hwnd(root)
    get = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
    put = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    get.restype = put.restype = ctypes.c_ssize_t
    get.argtypes = [ctypes.c_void_p, ctypes.c_int]
    put.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    style = get(hwnd, GWL_EXSTYLE)
    put(hwnd, GWL_EXSTYLE, (style & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW)
    # the taskbar only notices the change when the window is shown again
    user32.ShowWindow(hwnd, 0)       # SW_HIDE
    user32.ShowWindow(hwnd, 5)       # SW_SHOW


def _win_owned_window(win, owner):
    """Windows: a window without the system frame is made a tool window
    hanging on the desktop by Tk. Windows then hands it the keyboard
    only by chance (typing, Ctrl+C / Ctrl+V fail). Make it a normal
    window owned by the XZN window it belongs to: it takes the keyboard
    like any window, stays above its owner, minimizes with it and still
    gets no taskbar button of its own."""
    import ctypes
    user32 = ctypes.windll.user32
    GWL_EXSTYLE, GWLP_HWNDPARENT, WS_EX_TOOLWINDOW = -20, -8, 0x00000080
    hwnd = _win_hwnd(win)
    owner_hwnd = _win_hwnd(owner) if owner is not None else 0
    if not hwnd:
        return False
    get = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
    put = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    get.restype = put.restype = ctypes.c_ssize_t
    get.argtypes = [ctypes.c_void_p, ctypes.c_int]
    put.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    if owner_hwnd:
        put(hwnd, GWLP_HWNDPARENT, owner_hwnd)
    style = get(hwnd, GWL_EXSTYLE)
    if style & WS_EX_TOOLWINDOW:
        put(hwnd, GWL_EXSTYLE, style & ~WS_EX_TOOLWINDOW)
    # SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED
    user32.SetWindowPos(ctypes.c_void_p(hwnd), None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
    return True


def _win_frame_look(root, border_color):
    """Windows 11: rounded corners and a thin border in the theme color,
    like other windows have (older Windows ignores this)."""
    import ctypes
    hwnd = ctypes.c_void_p(_win_hwnd(root))
    dwm = ctypes.windll.dwmapi
    pref = ctypes.c_int(2)                                   # DWMWCP_ROUND
    dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
    r, g, b = hex_to_rgb(border_color)
    ref = ctypes.c_uint(r | (g << 8) | (b << 16))            # COLORREF
    dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(ref), ctypes.sizeof(ref))


def _win_minimize(root):
    import ctypes
    ctypes.windll.user32.ShowWindow(_win_hwnd(root), 6)    # SW_MINIMIZE


_X11_FRAME_IGNORED = False     # the window manager drew its frame anyway


def _x11_frame_top(root):
    """Height of the window manager's title bar above the window
    (_NET_FRAME_EXTENTS), or None if unknown."""
    import ctypes
    import ctypes.util
    x = ctypes.CDLL(ctypes.util.find_library("X11"))
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XInternAtom.restype = ctypes.c_ulong
    x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    x.XGetWindowProperty.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long, ctypes.c_int,
        ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p)]
    x.XFree.argtypes = x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    dpy = x.XOpenDisplay(None)
    if not dpy:
        return None
    try:
        win = _x11_wrapper(x, dpy, root)
        if not win:
            return None
        atom = x.XInternAtom(dpy, b"_NET_FRAME_EXTENTS", 1)
        if not atom:
            return None
        t, fmt, n, after, data = (ctypes.c_ulong(), ctypes.c_int(), ctypes.c_ulong(),
                                  ctypes.c_ulong(), ctypes.c_void_p())
        x.XGetWindowProperty(dpy, win, atom, 0, 4, 0, 0, ctypes.byref(t), ctypes.byref(fmt),
                             ctypes.byref(n), ctypes.byref(after), ctypes.byref(data))
        if not data.value or n.value < 4:
            return None
        top = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))[2]
        x.XFree(data)
        return int(top)
    finally:
        x.XCloseDisplay(dpy)


def _x11_wrapper(x, dpy, root):
    """Tk's outer (wrapper) window: the parent of the window Tk draws in.
    ("wm frame" would name the window manager's own frame once the window
    is shown, where the hint does nothing - that was the problem under
    GNOME.)"""
    import ctypes
    x.XQueryTree.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
                             ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p),
                             ctypes.POINTER(ctypes.c_uint)]
    x.XFree.argtypes = [ctypes.c_void_p]
    root.update_idletasks()
    inner = root.winfo_id()
    r_, parent, kids, n = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p(), ctypes.c_uint()
    if inner and x.XQueryTree(dpy, inner, ctypes.byref(r_), ctypes.byref(parent),
                              ctypes.byref(kids), ctypes.byref(n)):
        if kids.value:
            x.XFree(kids)
        if parent.value and parent.value != r_.value:
            return parent.value
    return int(root.wm_frame(), 16)


def _x11_hints(x, dpy, win, atom):
    """The window's current _MOTIF_WM_HINTS as a list, or None."""
    import ctypes
    try:
        x.XGetWindowProperty.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
            ctypes.c_int, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p)]
        x.XFree.argtypes = [ctypes.c_void_p]
        t, fmt, n, after = ctypes.c_ulong(), ctypes.c_int(), ctypes.c_ulong(), ctypes.c_ulong()
        data = ctypes.c_void_p()
        if x.XGetWindowProperty(dpy, win, atom, 0, 5, 0, 0, ctypes.byref(t), ctypes.byref(fmt),
                                ctypes.byref(n), ctypes.byref(after), ctypes.byref(data)) != 0:
            return None
        if not data.value:
            return None
        try:
            if fmt.value != 32 or not n.value:
                return None
            arr = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))
            return [arr[i] for i in range(n.value)]
        finally:
            x.XFree(data)
    except Exception:
        return None


def _x11_set_decorations(root, on):
    """Ask the window manager to draw (on=True) or hide its frame.
    Returns False if that is not possible here."""
    if not on and _X11_FRAME_IGNORED:
        return False
    import ctypes
    import ctypes.util
    lib = ctypes.util.find_library("X11")
    if not lib:
        return False
    x = ctypes.CDLL(lib)
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XInternAtom.restype = ctypes.c_ulong
    x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    x.XChangeProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    x.XFlush.argtypes = x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    dpy = x.XOpenDisplay(None)
    if not dpy:
        return False
    try:
        win = _x11_wrapper(x, dpy, root)
        if not win:
            return False
        atom = x.XInternAtom(dpy, b"_MOTIF_WM_HINTS", 0)
        # flags = MWM_HINTS_DECORATIONS; decorations = 1 (all) or 0 (none)
        want = [2, 0, 1 if on else 0, 0, 0]
        if _x11_hints(x, dpy, win, atom) == want:
            return True                 # already so: don't make the WM look again
        hints = (ctypes.c_ulong * 5)(*want)
        x.XChangeProperty(dpy, win, atom, atom, 32, 0, hints, 5)
        x.XFlush(dpy)
    finally:
        x.XCloseDisplay(dpy)
    return True


def _x11_watch_map(win, is_frameless):
    """Repeat the no-frame hint whenever the window is shown: some window
    managers (GNOME) only look at it then."""
    def on_map(event):
        if event.widget is win and is_frameless():
            win.after(30, lambda: _x11_try(win))
    win.bind("<Map>", on_map, add="+")


def _x11_try(win):
    try:
        _x11_set_decorations(win, False)
    except Exception as e:
        print(f"[XZN] Window frame: {e}")


def _mac_fullsize(win, on):
    """macOS: the window content reaches up under a transparent title bar
    (the red / yellow / green buttons stay where they are), so XZN can
    draw its own title row there. on=False: normal title bar again.
    Uses Tk's own option where it has one (newer Tk), the macOS window
    functions otherwise. Returns False if the window was not found."""
    import ctypes
    import ctypes.util
    objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
    ctypes.cdll.LoadLibrary(ctypes.util.find_library("AppKit"))
    objc.objc_getClass.restype = objc.sel_registerName.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [ctypes.c_char_p]
    send = objc.objc_msgSend

    def msg(obj, sel, *args, restype=ctypes.c_void_p, argtypes=()):
        send.restype = restype
        send.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + list(argtypes)
        return send(obj, objc.sel_registerName(sel), *args)

    def text(ns):
        p = msg(ns, b"UTF8String", restype=ctypes.c_char_p) if ns else None
        return p.decode("utf-8", "replace") if p else ""

    win.update_idletasks()
    app = msg(objc.objc_getClass(b"NSApplication"), b"sharedApplication")
    windows = msg(app, b"windows")
    title = win.title()
    target = None
    for i in range(msg(windows, b"count", restype=ctypes.c_ulong)):
        w = msg(windows, b"objectAtIndex:", i, argtypes=[ctypes.c_ulong])
        if text(msg(w, b"title")) == title:
            target = w
            break
    if not target:
        return False
    FULLSIZE = 1 << 15                       # NSWindowStyleMaskFullSizeContentView
    try:                                     # Tk 8.7 / 9: Tk knows about it
        bits = ["titled", "closable", "miniaturizable"]
        if any(win.resizable()):
            bits.append("resizable")
        if on:
            bits.append("fullsizecontentview")
        win.wm_attributes("-stylemask", " ".join(bits))
    except Exception:                        # Tk 8.6: set the style directly
        mask = msg(target, b"styleMask", restype=ctypes.c_ulong)
        mask = (mask | FULLSIZE) if on else (mask & ~FULLSIZE)
        msg(target, b"setStyleMask:", mask, restype=None, argtypes=[ctypes.c_ulong])
    msg(target, b"setTitlebarAppearsTransparent:", on, restype=None, argtypes=[ctypes.c_bool])
    msg(target, b"setTitleVisibility:", 1 if on else 0, restype=None, argtypes=[ctypes.c_long])
    return True


# ------------------------------------------------------------------------
# XZN's own file browser (instead of the system's file dialogs)
# ------------------------------------------------------------------------
def _win_known_folder(guid):
    """Windows: path of a known folder (follows OneDrive / moved folders)."""
    import ctypes
    import uuid
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16),
                    ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]
    u = uuid.UUID(guid)
    g = GUID(u.fields[0], u.fields[1], u.fields[2],
             (ctypes.c_ubyte * 8).from_buffer_copy(u.bytes[8:]))
    out = ctypes.c_wchar_p()
    shell = ctypes.windll.shell32
    shell.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD,
                                           wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
    if shell.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) != 0:
        return None
    try:
        return out.value
    finally:
        ctypes.windll.ole32.CoTaskMemFree(out)


def _xdg_user_dirs():
    """Linux: the user's folders from ~/.config/user-dirs.dirs
    (they have local names, e.g. ~/Musik)."""
    found = {}
    cfg = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                       "user-dirs.dirs")
    try:
        with open(cfg, "r", encoding="utf-8") as f:
            for line in f:
                m = re.match(r'\s*XDG_([A-Z]+)_DIR="(.*)"', line)
                if m:
                    found[m.group(1)] = m.group(2).replace("$HOME", os.path.expanduser("~"))
    except Exception:
        pass
    return found


def file_places():
    """Folders for the left side of the file browser: [(label, path)]."""
    home = os.path.expanduser("~")
    names = [("Desktop", "DESKTOP"), ("Documents", "DOCUMENTS"), ("Downloads", "DOWNLOAD"),
             ("Music", "MUSIC"), ("Pictures", "PICTURES"), ("Videos", "VIDEOS")]
    paths = {}
    if IS_WINDOWS:
        guids = {"DESKTOP": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
                 "DOCUMENTS": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
                 "DOWNLOAD": "374DE290-123F-4565-9164-39C4925E467B",
                 "MUSIC": "4BD8D571-6D19-48D3-BE97-422220080E43",
                 "PICTURES": "33E28130-4E1E-4676-835A-98395C3BC3BB",
                 "VIDEOS": "18989B1D-99B5-455B-841C-AB7C74E4DDFC"}
        for key, guid in guids.items():
            try:
                paths[key] = _win_known_folder(guid)
            except Exception:
                paths[key] = None
    elif not IS_MAC:
        paths = _xdg_user_dirs()
    defaults = {"DESKTOP": "Desktop", "DOCUMENTS": "Documents", "DOWNLOAD": "Downloads",
                "MUSIC": "Music", "PICTURES": "Pictures",
                "VIDEOS": "Movies" if IS_MAC else "Videos"}
    out = [("Home", home)]
    for label, key in names:
        p = paths.get(key) or os.path.join(home, defaults[key])
        if p and os.path.isdir(p) and os.path.normpath(p) != os.path.normpath(home):
            out.append((label, p))
    return out


def file_drives():
    """Drives / mounted media: [(label, path)]."""
    out = []
    if IS_WINDOWS:
        try:
            import ctypes
            k = ctypes.windll.kernel32
            old = k.SetErrorMode(1)              # no "insert a disk" pop-ups
            try:
                mask = k.GetLogicalDrives()
                for i in range(26):
                    if not mask & (1 << i):
                        continue
                    root = f"{chr(65 + i)}:\\"
                    label = ""
                    if k.GetDriveTypeW(root) == 3:      # fixed disk: show its name
                        buf = ctypes.create_unicode_buffer(261)
                        if k.GetVolumeInformationW(root, buf, 261, None, None, None, None, 0):
                            label = buf.value
                    out.append((f"{label} ({root[:2]})" if label else root[:2], root))
            finally:
                k.SetErrorMode(old)
        except Exception:
            out = [("C:", "C:\\")]
        return out
    if IS_MAC:
        try:
            for n in sorted(os.listdir("/Volumes")):
                p = os.path.join("/Volumes", n)
                if os.path.isdir(p) and not n.startswith("."):
                    out.append((n, p))
        except Exception:
            pass
        return out or [("/", "/")]
    out.append(("File system", "/"))
    user = os.environ.get("USER") or os.path.basename(os.path.expanduser("~"))
    for base in (f"/media/{user}", f"/run/media/{user}", "/mnt"):
        try:
            for n in sorted(os.listdir(base)):
                p = os.path.join(base, n)
                if os.path.isdir(p) and not n.startswith("."):
                    out.append((n, p))
        except Exception:
            pass
    return out


def _fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return ""


def _patterns_match(name, patterns):
    low = name.lower()
    for pat in patterns:
        if pat in ("*", "*.*"):
            return True
        if fnmatch.fnmatch(low, pat.lower()):
            return True
    return False


class FileBrowser:
    """XZN's own window for choosing files and folders, in the player's
    colors and with its title bar. mode: "open", "save" or "dir".
    show() returns what tkinter's file dialogs return: a path, a tuple
    of paths (multiple=True) or "" / () when cancelled."""

    DATE_W = 16
    SIZE_W = 9

    def __init__(self, app, mode="open", title="Open", filetypes=None, initialdir=None,
                 multiple=False, defaultextension="", initialfile="", preview=False,
                 parent=None, ok_text=None):
        self.app = app
        self.p = p = app.palette
        self.mode = mode
        self.multiple = multiple and mode == "open"
        self.defaultextension = defaultextension
        self.filetypes = [(n, pat.split()) for n, pat in (filetypes or [("All files", "*")])]
        self.result = () if self.multiple else ""
        self.show_hidden = False
        self.sort_key, self.sort_rev = "name", False
        self.entries = []                 # [(name, is_dir, size, mtime)]
        self.history = []
        self._find, self._find_t = "", 0.0
        self._confirm = None              # file to overwrite, after one warning
        self._preview_job = None
        self._preview_img = None
        self._last_cols = 0
        parent = parent or app.root

        win = self.win = XToplevel(parent)
        win.title(title)
        win.configure(bg=p["BG"])
        win.transient(parent)
        win.minsize(560, 340)
        win.protocol("WM_DELETE_WINDOW", self.cancel)
        try:
            apply_window_icon(win)
        except Exception:
            pass

        self.list_bg = darken(p["BG"], 0.65) if luminance(p["BG"]) < 0.5 else "#ffffff"
        self.sel_bg = mix(p["PANEL"], p["ACCENT"], 0.35)
        body = tk.Frame(win, bg=p["BG"])
        body.pack(fill="both", expand=True, padx=8, pady=(6, 8))

        # --- path row --------------------------------------------------
        top = tk.Frame(body, bg=p["PANEL"])
        top.pack(fill="x", pady=(0, 6))
        self._small(top, "", self.back, "Back (Alt+Left)", icon="back").pack(side="left", padx=(6, 2), pady=6)
        self._small(top, "", self.up, "Up one folder (Backspace)", icon="up").pack(side="left", padx=2, pady=6)
        self.path_var = tk.StringVar()
        pwrap, self.path_entry = xzn_entry(top, p, self.path_var)
        pwrap.pack(side="left", fill="x", expand=True, padx=(6, 6), pady=6)
        self.path_entry.bind("<Return>", lambda e: self.go(self.path_var.get()))
        self.hidden_btn = self._small(top, "HIDDEN", self.toggle_hidden, "Show hidden files (Ctrl+H)")
        self.hidden_btn.pack(side="right", padx=(2, 6), pady=6)

        # --- places | list | preview ------------------------------------
        mid = tk.Frame(body, bg=p["BG"])
        mid.pack(fill="both", expand=True)

        side = tk.Frame(mid, bg=p["PANEL"])
        side.pack(side="left", fill="y", padx=(0, 6))
        self.places = []
        self.place_list = tk.Listbox(side, width=18, bd=0, highlightthickness=0, activestyle="none",
                                     exportselection=False, bg=p["PANEL"], fg=p["WHITE"],
                                     font=FONT_UI, selectbackground=self.sel_bg,
                                     selectforeground=p["WHITE"], cursor="hand2")
        self.place_list.pack(fill="both", expand=True, padx=4, pady=4)
        self._fill_places()
        self.place_list.bind("<<ListboxSelect>>", self._on_place)

        if preview:
            pv = tk.Frame(mid, bg=p["PANEL"], width=190)
            pv.pack(side="right", fill="y", padx=(6, 0))
            pv.pack_propagate(False)
            tk.Label(pv, text="PREVIEW", bg=p["PANEL"], fg=p["GRAY"], font=FONT_UI_B).pack(pady=(8, 4))
            self.preview_lbl = tk.Label(pv, bg=self.list_bg, width=170, height=130,
                                        text="", fg=p["GRAY"], font=FONT_UI)
            self.preview_lbl.pack(padx=10)
            self.preview_info = tk.Label(pv, text="", bg=p["PANEL"], fg=p["GRAY"], font=FONT_UI,
                                         wraplength=170, justify="center")
            self.preview_info.pack(pady=6, padx=6)
        else:
            self.preview_lbl = None

        lst = tk.Frame(mid, bg=p["PANEL"])
        lst.pack(side="left", fill="both", expand=True)
        lrow = tk.Frame(lst, bg=p["PANEL"])
        lrow.pack(fill="both", expand=True, padx=4, pady=4)
        lrow.grid_columnconfigure(0, weight=1)
        lrow.grid_rowconfigure(1, weight=1)
        self.font = tkfont.Font(family="Courier New", size=9)
        # Column titles in the list's own font, so they sit right above
        # their columns; click one to sort by it.
        self.head = tk.Label(lrow, text="", bg=p["PANEL"], fg=p["GRAY"], font=self.font,
                             anchor="w", padx=0, pady=2, cursor="hand2")
        self.head.grid(row=0, column=0, sticky="ew")
        self.head.bind("<Button-1>", self._on_head_click)
        self.listbox = tk.Listbox(lrow, selectmode="extended" if self.multiple else "browse",
                                  bd=0, highlightthickness=0, exportselection=False,
                                  bg=self.list_bg, fg=p["WHITE"], font=self.font,
                                  selectbackground=self.sel_bg, selectforeground=p["WHITE"],
                                  activestyle="none")
        self.scale = tk.Scale(lrow, from_=0, to=1, orient="vertical", showvalue=False,
                              resolution=0.001, bg=p["PANEL"], fg=p["ACCENT"],
                              troughcolor=p["SUNKEN"], highlightthickness=0, sliderrelief="flat",
                              width=14, command=lambda v: self.listbox.yview_moveto(float(v)))
        self.listbox.configure(yscrollcommand=self._sync_scale)
        self.listbox.grid(row=1, column=0, sticky="nsew")
        self.scale.grid(row=1, column=1, sticky="ns", padx=(2, 0))
        lb = self.listbox
        lb.bind("<Double-Button-1>", lambda e: self.activate())
        lb.bind("<Return>", lambda e: self.activate())
        lb.bind("<BackSpace>", lambda e: self.up())
        lb.bind("<<ListboxSelect>>", lambda e: self._on_select())
        lb.bind("<Configure>", lambda e: self._render(only_if_width_changed=True))
        lb.bind("<Key>", self._type_find)
        if self.multiple:
            for k in ("<Control-a>", "<Command-a>"):
                try:
                    lb.bind(k, lambda e: (lb.selection_set(0, "end"), self._on_select(), "break")[2])
                except tk.TclError:
                    pass

        # --- bottom row: name, type, buttons -----------------------------
        bot = tk.Frame(body, bg=p["PANEL"])
        bot.pack(fill="x", pady=(6, 0))
        r1 = tk.Frame(bot, bg=p["PANEL"])
        r1.pack(fill="x", padx=6, pady=(6, 3))
        tk.Label(r1, text="Folder:" if mode == "dir" else "File name:", bg=p["PANEL"],
                 fg=p["GRAY"], font=FONT_UI_B, width=9, anchor="w").pack(side="left")
        self.name_var = tk.StringVar(value=initialfile)
        nwrap, self.name_entry = xzn_entry(r1, p, self.name_var)
        nwrap.pack(side="left", fill="x", expand=True, padx=(4, 6))
        self.name_entry.bind("<Return>", lambda e: self.accept())
        if mode != "dir" and len(self.filetypes) > 1:
            self.type_var = tk.StringVar(value=self.filetypes[0][0])
            longest = max(len(n) for n, _ in self.filetypes)
            self.type_menu = FlatOptionMenu(r1, self.type_var, [n for n, _ in self.filetypes], p,
                                            width=min(28, longest), on_change=lambda v: self.refresh())
            self.type_menu.btn.pack(side="right")
        else:
            self.type_var = tk.StringVar(value=self.filetypes[0][0])
        r2 = tk.Frame(bot, bg=p["PANEL"])
        r2.pack(fill="x", padx=6, pady=(3, 6))
        self.status = tk.Label(r2, text="", bg=p["PANEL"], fg=p["GRAY"], font=FONT_UI, anchor="w")
        self.status.pack(side="left", fill="x", expand=True)
        ok = ok_text or {"open": "OPEN", "save": "SAVE", "dir": "SELECT FOLDER"}[mode]
        make_flat_button(r2, "CANCEL", self.cancel, p, font=FONT_BTN, padx=10).pack(side="right")
        make_flat_button(r2, ok, self.accept, p, font=FONT_BTN, padx=10).pack(side="right", padx=(0, 6))

        win.bind("<Escape>", lambda e: self.cancel())
        win.bind("<Alt-Left>", lambda e: self.back())
        win.bind("<Alt-Up>", lambda e: self.up())
        for k in ("<Control-h>", "<Command-h>"):
            try:
                win.bind(k, lambda e: (self.toggle_hidden(), "break")[1])
            except tk.TclError:
                pass
        for k in ("<Control-l>", "<Command-l>"):
            try:
                win.bind(k, lambda e: (self.path_entry.focus_set(),
                                       self.path_entry.select_range(0, "end"), "break")[2])
            except tk.TclError:
                pass

        start = initialdir if initialdir and os.path.isdir(initialdir) else os.path.expanduser("~")
        self.cwd = None
        self.go(start, remember=False)

        # Size and place: over the window it was opened from
        w, h = (900 if preview else 760), 480
        try:
            parent.update_idletasks()
            px = parent.winfo_rootx() + parent.winfo_width() // 2
            py = parent.winfo_rooty() + parent.winfo_height() // 2
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            x = max(0, min(px - w // 2, sw - w))
            y = max(0, min(py - h // 2, sh - h - 40))
            win.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            win.geometry(f"{w}x{h}")
        app._own_frame(win, title.upper(), resizable=True)
        try:
            app._apply_alpha_to_windows()
        except Exception:
            pass

    # --- small helpers -------------------------------------------------
    def _small(self, parent, text, cmd, tip, icon=None):
        b = tk.Label(parent, text=text, bg=button_bg(self.p), fg=self.p["WHITE"], font=FONT_UI_B,
                     padx=8, pady=1, relief="raised", bd=1, cursor="hand2")
        if icon:
            b._xzn_img = ImageTk.PhotoImage(draw_icon(icon, 12, self.p["WHITE"]))
            b.config(image=b._xzn_img, padx=10, pady=3)
        b.bind("<Button-1>", lambda e: cmd())
        register_button(b, self.p)
        try:
            Tooltip(b, tip, self.p)
        except Exception:
            pass
        return b

    def _sync_scale(self, first, last):
        try:
            first, last = float(first), float(last)
            self.scale.set(0 if last - first >= 1.0 else first)
        except Exception:
            pass

    def _fill_places(self):
        lb, p = self.place_list, self.p
        lb.delete(0, "end")
        self.places = []
        for head, items in (("PLACES", file_places()), ("DRIVES", file_drives())):
            if self.places:
                lb.insert("end", "")
                self.places.append(None)
            lb.insert("end", head)
            lb.itemconfig("end", fg=p["GRAY"], selectbackground=p["PANEL"], selectforeground=p["GRAY"])
            self.places.append(None)
            for label, path in items:
                lb.insert("end", "  " + label)
                self.places.append(path)

    def _on_place(self, event=None):
        sel = self.place_list.curselection()
        if not sel:
            return
        path = self.places[sel[0]]
        if path:
            self.go(path)
        self.place_list.selection_clear(0, "end")

    # --- moving around -------------------------------------------------
    def go(self, path, remember=True):
        path = os.path.expanduser((path or "").strip().strip('"'))
        if not path:
            return
        if os.path.isfile(path):
            folder, name = os.path.split(path)
            if self.mode != "dir":
                self.go(folder, remember)
                self.name_var.set(name)
                return
            path = folder
        if IS_WINDOWS and re.fullmatch(r"[A-Za-z]:", path):
            path += "\\"
        try:
            names = os.listdir(path)
        except Exception as e:
            self._say(f"Can't open: {getattr(e, 'strerror', None) or e}", err=True)
            if self.cwd:
                self.path_var.set(self.cwd)
            return
        if remember and self.cwd and os.path.normpath(path) != os.path.normpath(self.cwd):
            self.history.append(self.cwd)
        self.cwd = os.path.abspath(path)
        self.path_var.set(self.cwd)
        self.entries = []
        for n in names:
            full = os.path.join(self.cwd, n)
            try:
                st = os.stat(full)
                is_dir = os.path.isdir(full)
            except Exception:
                continue
            self.entries.append((n, is_dir, 0 if is_dir else st.st_size, st.st_mtime,
                                 self._hidden(n, full)))
        self._confirm = None
        self.refresh()

    @staticmethod
    def _hidden(name, full):
        if name.startswith("."):
            return True
        if IS_WINDOWS:
            try:
                return bool(os.stat(full).st_file_attributes & 2)
            except Exception:
                return False
        return False

    def up(self):
        if not self.cwd:
            return
        parent = os.path.dirname(self.cwd.rstrip("\\/")) or self.cwd
        if IS_WINDOWS and re.fullmatch(r"[A-Za-z]:", parent):
            parent += "\\"
        if os.path.normpath(parent) != os.path.normpath(self.cwd):
            child = os.path.basename(self.cwd.rstrip("\\/"))
            self.go(parent)
            self._select_name(child)

    def back(self):
        if self.history:
            path = self.history.pop()
            self.go(path, remember=False)

    def toggle_hidden(self):
        self.show_hidden = not self.show_hidden
        try:
            style_button(self.hidden_btn, self.p, active=self.show_hidden)
            self.hidden_btn._xzn_bg = button_bg(self.p) if not self.show_hidden else self.sel_bg
            self.hidden_btn.config(bg=self.hidden_btn._xzn_bg)
        except Exception:
            pass
        self.refresh()

    def sort_by(self, key):
        if self.sort_key == key:
            self.sort_rev = not self.sort_rev
        else:
            self.sort_key, self.sort_rev = key, key != "name"
        self.refresh()

    # --- the list ------------------------------------------------------
    def _patterns(self):
        for n, pats in self.filetypes:
            if n == self.type_var.get():
                return pats
        return ["*"]

    def refresh(self):
        pats = self._patterns()
        rows = []
        for e in self.entries:
            name, is_dir, size, mtime, hidden = e
            if hidden and not self.show_hidden:
                continue
            if not is_dir and (self.mode == "dir" or not _patterns_match(name, pats)):
                continue
            rows.append(e)
        idx = {"name": 0, "size": 2, "mtime": 3}[self.sort_key]
        dirs = [r for r in rows if r[1]]
        files = [r for r in rows if not r[1]]
        if self.sort_key == "name":
            keyf = lambda r: r[0].lower()
        else:
            keyf = lambda r: (r[idx], r[0].lower())
        dirs.sort(key=keyf if self.sort_key != "size" else (lambda r: r[0].lower()),
                  reverse=self.sort_rev if self.sort_key != "size" else False)
        files.sort(key=keyf, reverse=self.sort_rev)
        self.rows = dirs + files
        self._render()
        n_dirs, n_files = len(dirs), len(files)
        parts = []
        if n_dirs:
            parts.append(f"{n_dirs} folder{'s' if n_dirs != 1 else ''}")
        if self.mode != "dir":
            parts.append(f"{n_files} file{'s' if n_files != 1 else ''}")
        self._say(", ".join(parts) if parts else "Empty folder")

    def _render(self, only_if_width_changed=False):
        lb = self.listbox
        try:
            cw = max(1, self.font.measure("0"))
            cols = max(30, (lb.winfo_width() - 6) // cw)
        except Exception:
            cols = 80
        if only_if_width_changed and cols == self._last_cols:
            return
        self._last_cols = cols
        keep = [self.rows[i][0] for i in lb.curselection() if i < len(self.rows)] \
            if hasattr(self, "rows") and lb.size() == len(self.rows) else []
        name_w = max(10, cols - self.SIZE_W - self.DATE_W - 4)
        self._name_w = name_w
        mark = lambda k: ("▼" if self.sort_rev else "▲") if k == self.sort_key else " "
        titles = (f"{' NAME ' + mark('name'):<{name_w}}  {'SIZE ' + mark('size'):>{self.SIZE_W}}"
                  f"  {'MODIFIED ' + mark('mtime'):>{self.DATE_W}}")
        self.head.config(text=titles)
        lines = []
        for name, is_dir, size, mtime, _h in self.rows:
            label = " " + name + ("/" if is_dir else "")
            if len(label) > name_w:
                label = label[:name_w - 1] + "…"
            sz = "" if is_dir else _fmt_size(size)
            try:
                dt = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
            except Exception:
                dt = ""
            lines.append(f"{label:<{name_w}}  {sz:>{self.SIZE_W}}  {dt:>{self.DATE_W}}")
        lb.delete(0, "end")
        if lines:
            lb.insert("end", *lines)
        for i, r in enumerate(self.rows):
            if r[1]:
                lb.itemconfig(i, fg=self.p["ACCENT_HI"] if luminance(self.list_bg) < 0.5
                              else self.p["ACCENT_LO"])
        for n in keep:
            self._select_name(n, see=False, add=True)

    def _on_head_click(self, event):
        """Which column title was clicked: sort by that column."""
        try:
            col = event.x // max(1, self.font.measure("0"))
        except Exception:
            return
        name_w = getattr(self, "_name_w", 40)
        if col < name_w:
            self.sort_by("name")
        elif col < name_w + 2 + self.SIZE_W + 1:
            self.sort_by("size")
        else:
            self.sort_by("mtime")

    def _select_name(self, name, see=True, add=False):
        for i, r in enumerate(getattr(self, "rows", [])):
            if r[0] == name:
                if not add:
                    self.listbox.selection_clear(0, "end")
                self.listbox.selection_set(i)
                self.listbox.activate(i)
                if see:
                    self.listbox.see(i)
                return True
        return False

    def _type_find(self, event):
        ch = event.char
        if not ch or not ch.isprintable() or event.state & 0x4:
            return None
        now = time.monotonic()
        self._find = (self._find if now - self._find_t < 1.0 else "") + ch.lower()
        self._find_t = now
        for i, r in enumerate(self.rows):
            if r[0].lower().startswith(self._find):
                self.listbox.selection_clear(0, "end")
                self.listbox.selection_set(i)
                self.listbox.activate(i)
                self.listbox.see(i)
                self._on_select()
                break
        return "break"

    def _selected(self):
        return [self.rows[i] for i in self.listbox.curselection() if i < len(self.rows)]

    def _on_select(self):
        sel = self._selected()
        files = [r for r in sel if not r[1]]
        if self.mode == "dir":
            dirs = [r for r in sel if r[1]]
            self.name_var.set(dirs[0][0] if dirs else "")
        elif files:
            if len(files) == 1:
                self.name_var.set(files[0][0])
            else:
                self.name_var.set(" ".join(f'"{r[0]}"' for r in files))
        self._confirm = None
        if self.preview_lbl is not None:
            if self._preview_job:
                try:
                    self.win.after_cancel(self._preview_job)
                except Exception:
                    pass
            path = os.path.join(self.cwd, files[0][0]) if len(files) == 1 else None
            self._preview_job = self.win.after(120, lambda: self._show_preview(path))

    def _show_preview(self, path):
        self._preview_job = None
        if self.preview_lbl is None:
            return
        if not path:
            self._preview_img = None
            self.preview_lbl.config(image="", text="")
            self.preview_info.config(text="")
            return
        try:
            with Image.open(path) as im:
                size = im.size
                frames = getattr(im, "n_frames", 1)
                im.seek(0)
                th = im.convert("RGBA")
            th.thumbnail((170, 130))
            self._preview_img = ImageTk.PhotoImage(th)
            self.preview_lbl.config(image=self._preview_img, text="", width=170, height=130)
            info = f"{size[0]} × {size[1]}"
            if frames > 1:
                info += f"\nanimated, {frames} frames"
            self.preview_info.config(text=info)
        except Exception:
            self._preview_img = None
            self.preview_lbl.config(image="", text="No preview")
            self.preview_info.config(text="")

    def _say(self, text, err=False):
        try:
            self.status.config(text=text, fg=self.p["ERR"] if err else self.p["GRAY"])
        except Exception:
            pass

    # --- finishing -----------------------------------------------------
    def activate(self):
        """Double-click / Enter in the list."""
        sel = self._selected()
        if len(sel) == 1 and sel[0][1]:
            self.go(os.path.join(self.cwd, sel[0][0]))
            return
        if self.mode != "dir" and sel:
            self.accept()

    def _typed_names(self):
        text = self.name_var.get().strip()
        if not text:
            return []
        quoted = re.findall(r'"([^"]+)"', text)
        return quoted if quoted else [text]

    def accept(self):
        if self.mode == "dir":
            sel = [r for r in self._selected() if r[1]]
            typed = self.name_var.get().strip()
            if sel:
                path = os.path.join(self.cwd, sel[0][0])
            elif typed:
                path = typed if os.path.isabs(typed) else os.path.join(self.cwd, typed)
            else:
                path = self.cwd
            if not os.path.isdir(path):
                self._say("That folder does not exist.", err=True)
                return
            self._finish(os.path.normpath(path))
            return

        names = self._typed_names()
        if not names:
            sel = self._selected()
            if len(sel) == 1 and sel[0][1]:
                self.go(os.path.join(self.cwd, sel[0][0]))
            else:
                self._say("Choose a file first." if self.mode == "open" else "Type a file name.",
                          err=True)
            return
        paths = [n if os.path.isabs(os.path.expanduser(n)) else os.path.join(self.cwd, n)
                 for n in names]
        paths = [os.path.expanduser(x) for x in paths]
        if len(paths) == 1 and os.path.isdir(paths[0]):
            self.go(paths[0])
            self.name_var.set("")
            return
        if self.mode == "save":
            path = paths[0]
            if self.defaultextension and not os.path.splitext(path)[1]:
                path += self.defaultextension
            if not os.path.isdir(os.path.dirname(path) or "."):
                self._say("That folder does not exist.", err=True)
                return
            if os.path.exists(path) and self._confirm != path:
                self._confirm = path
                self._say(f"{os.path.basename(path)} already exists. Click SAVE again to replace it.",
                          err=True)
                return
            self._finish(os.path.normpath(path))
            return
        missing = [x for x in paths if not os.path.isfile(x)]
        if missing:
            self._say(f"Not found: {os.path.basename(missing[0])}", err=True)
            return
        paths = [os.path.normpath(x) for x in paths]
        self._finish(tuple(paths) if self.multiple else paths[0])

    def _finish(self, result):
        self.result = result
        self._close()

    def cancel(self):
        self.result = () if self.multiple else ""
        self._close()

    def _close(self):
        try:
            self.win.grab_release()
        except Exception:
            pass
        try:
            self.win.destroy()
        except Exception:
            pass

    def show(self):
        """Wait until the window is closed (modal), then return the choice."""
        def grab():
            try:
                if self.win.winfo_exists() and self.win.winfo_viewable():
                    self.win.grab_set()
                    self.listbox.focus_set()
                elif self.win.winfo_exists():
                    self.win.after(30, grab)
            except Exception:
                pass
        self.win.after(30, grab)
        try:
            self.win.wait_window()
        except Exception:
            pass
        return self.result


class RadioWindow:
    """Internet radio: a list of stations to play, add, change and
    remove. Stations play outside the playlist (like a CD); next /
    previous switch between them. Opened with the RADIO button."""

    def __init__(self, master, app):
        self.app = app
        p = self.palette = app.palette
        self.win = XToplevel(master)
        self.win.title("Radio – XZN")
        self.win.configure(bg=p["PANEL"])
        self.win.resizable(True, True)
        self.win.minsize(360, 300)
        self.win.transient(master)
        apply_window_icon(self.win)
        try:
            app._attach_macos_menu(self.win)
        except Exception:
            _log_swallowed()
        self._editing = None              # index being changed, -1 = new station

        frame = tk.Frame(self.win, bg=p["PANEL"], padx=12, pady=10)
        frame.pack(fill="both", expand=True)

        # --- what is on now ----------------------------------------------
        self.station_lbl = tk.Label(frame, text="", font=FONT_UI_B, width=1,
                                    bg=p["PANEL"], fg=p["ACCENT"], anchor="w")
        self.station_lbl.pack(fill="x")
        self.song_lbl = tk.Label(frame, text="", font=FONT_UI, width=1,
                                 bg=p["PANEL"], fg=p["WHITE"], anchor="w")
        self.song_lbl.pack(fill="x", pady=(0, 6))

        # --- station list --------------------------------------------------
        lrow = tk.Frame(frame, bg=p["SUNKEN"])
        lrow.pack(fill="both", expand=True)
        list_bg = darken(p["BG"], 0.65) if luminance(p["BG"]) < 0.5 else "#ffffff"
        self.listbox = tk.Listbox(lrow, height=10, width=44, selectmode="browse", bd=0,
                                  highlightthickness=0, exportselection=False,
                                  bg=list_bg, fg=p["WHITE"], font=("Courier New", 9),
                                  selectbackground=mix(p["PANEL"], p["ACCENT"], 0.35),
                                  selectforeground=p["WHITE"], activestyle="none")
        self.listbox.pack(fill="both", expand=True, padx=1, pady=1)
        self.listbox.bind("<Double-Button-1>", lambda e: self.play())
        self.listbox.bind("<Return>", lambda e: self.play())
        self.listbox.bind("<Delete>", lambda e: self.remove())

        # --- buttons -------------------------------------------------------
        brow = tk.Frame(frame, bg=p["PANEL"])
        brow.pack(fill="x", pady=(8, 0))
        app._mkbtn(brow, "PLAY", self.play, w=6).pack(side="left")
        app._mkbtn(brow, "STOP", app.stop_play, w=6).pack(side="left", padx=(4, 0))
        app._mkbtn(brow, "REMOVE", self.remove, w=8).pack(side="right")
        app._mkbtn(brow, "EDIT", self.edit, w=6).pack(side="right", padx=(0, 4))
        app._mkbtn(brow, "ADD", self.add, w=5).pack(side="right", padx=(0, 4))

        # --- add / change a station (shown when needed) --------------------
        self.form = tk.Frame(frame, bg=p["PANEL"])
        self.name_var, self.url_var = tk.StringVar(), tk.StringVar()
        for label, var in (("Name", self.name_var), ("Address", self.url_var)):
            r = tk.Frame(self.form, bg=p["PANEL"])
            r.pack(fill="x", pady=(6, 0))
            tk.Label(r, text=label + ":", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"],
                     width=8, anchor="w").pack(side="left", padx=(0, 8))
            wrap, e = xzn_entry(r, p, var)
            wrap.pack(side="left", fill="x", expand=True)
            e.bind("<Return>", lambda ev: self.save())
            e.bind("<Escape>", lambda ev: (self.hide_form(), "break")[1])
            if var is self.name_var:
                self.name_entry = e
            else:
                self.url_entry = e
        r = tk.Frame(self.form, bg=p["PANEL"])
        r.pack(fill="x", pady=(6, 0))
        self.form_hint = tk.Label(r, text="http(s) stream or a .pls / .m3u link",
                                  font=FONT_UI, bg=p["PANEL"], fg=p["GRAY"], anchor="w")
        self.form_hint.pack(side="left", fill="x", expand=True)
        app._mkbtn(r, "CANCEL", self.hide_form, w=7).pack(side="right")
        app._mkbtn(r, "SAVE", self.save, w=5).pack(side="right", padx=(0, 4))

        self.win.bind("<Escape>", lambda e: self.close())
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()
        self.sync_now()

        self.win.update_idletasks()
        w, h = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        mx = master.winfo_rootx() + master.winfo_width() // 2
        my = master.winfo_rooty() + master.winfo_height() // 2
        self.win.geometry(f"+{max(0, mx - w // 2)}+{max(0, my - h // 2)}")

    # --- list --------------------------------------------------------------
    def refresh(self):
        lb = self.listbox
        keep = lb.curselection()
        lb.delete(0, "end")
        playing = self.app.radio_playing_index()
        for i, st in enumerate(self.app._radio_stations):
            mark = "▶ " if i == playing else "  "
            lb.insert("end", mark + st["name"])
            if i == playing:
                lb.itemconfig(i, fg=self.palette["ACCENT"])
        if keep and keep[0] < lb.size():
            lb.selection_set(keep[0])
        elif playing >= 0:
            lb.selection_set(playing)
            lb.see(playing)

    def sync_now(self):
        """Show the station on air and its current song."""
        app = self.app
        i = app.radio_playing_index()
        if i < 0:
            self.station_lbl.config(text="INTERNET RADIO")
            self.song_lbl.config(text="Double-click a station to listen.", fg=self.palette["GRAY"])
        else:
            self.station_lbl.config(text=app._radio_stations[i]["name"])
            if app._radio_title:
                song = app._radio_title
            elif getattr(app, "_radio_connecting", False):
                song = "Connecting …"
            else:
                song = "Stopped" if app.player.state == "idle" else ""
            self.song_lbl.config(text=song, fg=self.palette["WHITE"])
        self.refresh()

    def _selected(self):
        sel = self.listbox.curselection()
        return sel[0] if sel else -1

    # --- actions -----------------------------------------------------------
    def play(self):
        i = self._selected()
        if i < 0 and self.app._radio_stations:
            i = 0
        if i >= 0:
            self.app.play_radio(i)

    def add(self):
        self._editing = -1
        self.name_var.set("")
        self.url_var.set("")
        self._show_form()
        self.name_entry.focus_force()

    def edit(self):
        i = self._selected()
        if i < 0:
            return
        st = self.app._radio_stations[i]
        self._editing = i
        self.name_var.set(st["name"])
        self.url_var.set(st["url"])
        self._show_form()
        self.name_entry.focus_force()

    def _show_form(self):
        self.form_hint.config(text="http(s) stream or a .pls / .m3u link",
                              fg=self.palette["GRAY"])
        if not self.form.winfo_ismapped():
            self.form.pack(fill="x", pady=(6, 0))

    def hide_form(self):
        self._editing = None
        self.form.pack_forget()

    def save(self):
        url = clean_pasted(self.url_var.get()).replace(" ", "")
        name = clean_pasted(self.name_var.get())
        if not is_stream_url(url):
            self.form_hint.config(text="The address has to start with http:// or https://",
                                  fg=self.palette["ERR"])
            self.url_entry.focus_set()
            return
        if not name:
            import urllib.parse
            name = urllib.parse.urlparse(url).netloc or url
        stations = self.app._radio_stations
        if self._editing is None or self._editing < 0:
            stations.append({"name": name, "url": url})
            i = len(stations) - 1
        else:
            i = self._editing
            stations[i] = {"name": name, "url": url}
        self.hide_form()
        self.app.radio_stations_changed()
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(i)
        self.listbox.see(i)

    def remove(self):
        i = self._selected()
        if i < 0:
            return
        if i == self.app.radio_playing_index():
            self.app.stop_play()
        del self.app._radio_stations[i]
        self.hide_form()
        self.app.radio_stations_changed()
        if self.listbox.size():
            self.listbox.selection_set(min(i, self.listbox.size() - 1))

    def is_alive(self):
        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def close(self):
        try:
            if self.win in self.app._extra_alpha_windows:
                self.app._extra_alpha_windows.remove(self.win)
        except Exception:
            _log_swallowed()
        try:
            self.win.destroy()
        except Exception:
            _log_swallowed()
        if self.app._radio_win is self:
            self.app._radio_win = None


class App:
    def __init__(self):
        set_taskbar_app_id()

        if _DND_AVAILABLE and TkinterDnD is not None:
            try:
                self.root = TkinterDnD.Tk()
                print("[XZN] Drag & Drop enabled (tkinterdnd2)")
            except Exception as e:
                print(f"[XZN] TkinterDnD.Tk() failed, fallback: {e}")
                self.root = tk.Tk()
        else:
            self.root = tk.Tk()
            if not _DND_AVAILABLE:
                print("[XZN] Drag & Drop disabled (pip install tkinterdnd2)")

        # Keep the window hidden while it is being built. Otherwise it can
        # flash up empty at Tk's default size (a small square) - on Windows
        # setting the icon alone makes it appear. Shown at the end of
        # __init__, already at its final size.
        self.root.withdraw()

        apply_window_icon(self.root)
        self._setup_macos_menu()

        self.root.title("XZN")
        self.root.configure(bg=DEFAULT_PALETTE["BG"])
        # Start at the smallest size; _fit_full_window() refines it once
        # the widgets exist.
        self._full_minsize = (640, 700)
        self.root.minsize(*self._full_minsize)
        self.root.geometry("640x700")

        # Font used by the playlist for measuring dynamic column widths.
        # Created once so we don't recreate it on every resize.
        self._pl_font = tkfont.Font(family="Courier New", size=9, weight="normal")
        self._pl_resize_job = None

        settings = load_settings()
        self.accent = settings["accent"]
        self._initial_alpha = settings["alpha"]
        self._bg_path = settings["background"]
        self._saved_playlist = settings["playlist"]
        self._eq_gains = list(settings.get("eq_gains") or [0.0] * len(EQ_BANDS))
        self._eq_enabled = bool(settings.get("eq_enabled", True))
        self._eq_preamp = float(settings.get("eq_preamp") or 0.0)
        self._sample_offered = bool(settings.get("sample_offered", False))
        self._replaygain = bool(settings.get("replaygain", True))
        self._viz_style = int(settings.get("viz_style", 0)) % len(ANALYZER_STYLES)
        self._pl_hidden = bool(settings.get("playlist_hidden", False))
        # A playing CD has its own track list (not the playlist); None = playlist
        self._cd_queue = None
        self._queue_kind = None               # "cd" or "files" (opened from outside)
        self._cd_pos = -1
        # Volume and balance as they were when XZN was closed
        self._start_volume = int(settings.get("volume", 85))
        self._start_balance = int(settings.get("balance", 50))
        # XZN's own title bar instead of the system one (see _apply_frame)
        self._custom_frame = bool(settings.get("custom_frame", True))
        # Last folder used per file window (add files, background, export ...)
        self._dialog_dirs = dict(settings.get("dialog_dirs") or {})
        # Internet radio: the user's stations, the RADIO window, the song on air
        self._radio_stations = [dict(s) for s in settings.get("radio_stations", DEFAULT_STATIONS)]
        self._radio_win = None
        self._radio_title = ""
        self._radio_connecting = False
        self._radio_retry = 0
        global BUTTON_STYLE
        BUTTON_STYLE = settings.get("button_style", "Classic")
        if BUTTON_STYLE not in BUTTON_STYLES:
            BUTTON_STYLE = "Classic"
        self._frameless = False
        self._ui_tbar = None
        self._grips = {}
        self._level_save_job = None
        self._pl_open_height = None      # window height before hiding the playlist
        self._saved_resume = settings.get("resume")
        self._cd_settings = dict(settings.get("cd") or {})
        self._cd_win = None
        self.palette = build_palette(self.accent)

        # Runtime cache of track durations (path → seconds). Persisted
        # in the settings file so each file is only probed once.
        self._track_durations = dict(settings.get("track_durations") or {})
        # Custom display names for playlist rows (e.g. "♪ XZN Intro").
        self._display_names = {}

        print(f"[XZN] Accent color: {self.accent}")
        if _MUTAGEN_AVAILABLE:
            print("[XZN] Tag editing enabled (mutagen)")
        else:
            print("[XZN] Tag editing disabled (pip install mutagen)")

        self.events = queue.Queue()
        self.player = Player(self.events)
        self.player.start()

        self.player.set_eq_gains(self._eq_gains)
        self.player.set_eq_preamp(self._eq_preamp)
        self.player.set_eq_enabled(self._eq_enabled)
        self.player.set_replaygain(self._replaygain)
        self.player.next_provider = self._provide_next
        self.player.name_for = lambda p: (self._display_names.get(p) or os.path.basename(p))

        self.playlist = []
        self.current_index = -1
        self.shuffle = False
        self.repeat_mode = 0
        self._marquee_offset = 0
        self._seek_dragging = False
        # While a wheel-seek burst is in progress, _tick_mid must not
        # overwrite the seek slider with the real playback position.
        self._seek_wheel_active = False
        self._seek_wheel_timer = None
        self._auto_gain = 1.0
        self._wave_gain = 0.05
        self._viz_peaks = np.zeros(ANALYZER_BARS, dtype=np.float32)
        self._viz_label_until = 0.0
        self._bg_photo = None
        self._hero_size = (0, 0)
        self._hero_resize_job = None
        self._video_win = None
        # True after the user closed/hid the video window: following
        # videos then play audio-only until VIDEO (or F) shows it again.
        self._video_user_hidden = False
        self._eq_win = None
        self._info_win = None
        self._theme_win = None
        self._license_win = None
        self._tag_win = None
        self._main_frame = None
        self._frame_counter = 0
        self._dnd_widgets = []
        self._bg_popup = None
        # Registry for toplevels that should follow the main window's alpha
        # (used for nested windows like the License window)
        self._extra_alpha_windows = []

        # --- Animated background state ---------------------------------
        # These are populated by _render_bg() when the background file
        # is an animated GIF or WebP.
        self._bg_anim_job = None
        self._bg_frames_photo = None       # list of ImageTk.PhotoImage
        self._bg_frame_durations = None    # list of ints (ms per frame)
        self._bg_frame_index = 0
        # When True, the animation timer is not scheduled and the GIF
        # stays frozen on its current frame. Toggled by the player's
        # state events so the animation only runs while a track is
        # actually playing.
        self._bg_anim_paused = True

        # Gapless: index of the track handed to the player as "next".
        self._queued_next = None
        # Resume: position to continue from when ▶ is pressed after start.
        self._resume_pos = 0.0
        # Playlist type-to-search overlay (created on demand).
        self._search_entry = None
        self._search_var = None
        self._search_timer = None
        # Mini mode
        self._mini = False
        self._full_geometry = None
        self._ui_pack_order = []
        # Media keys (set up after the UI exists)
        self._media_keys = None
        # Key reference window (F1)
        self._help_win = None

        self._build_ui()
        self._fit_full_window()
        self._video_win = VideoWindow(self.root, self)
        self._video_win.frame = self._own_frame(self._video_win.win, "VIDEO", True, "#0a0812")
        self._video_win.apply_palette(self.palette)
        self._setup_dnd()

        try:
            self.root.attributes("-alpha", self._initial_alpha / 100.0)
        except Exception:
            _log_swallowed()
        self.root.after(120, self._apply_alpha_to_windows)

        if self._saved_playlist:
            for p in self._saved_playlist:
                if os.path.isfile(p) and p not in self.playlist:
                    self.playlist.append(p)
                    self.listbox.insert("end", self._format_pl_line(p))
            self._update_pl_count()
            self.status_left.config(
                text=f"{len(self.playlist)} tracks loaded from last session.",
                fg=self.palette["GRAY"])
            # Fill in any missing durations in the background (e.g.
            # after the settings cache has been pruned or cleared).
            self._probe_durations_async(self.playlist)

        # Re-apply the friendly display name for the bundled intro,
        # if it's still in the playlist. This restores the "♪ XZN
        # Intro (Sample)" label without needing to persist custom names.
        app_dir = _get_app_data_dir()
        if app_dir:
            intro_path = os.path.join(app_dir, INTRO_FILENAME)
            if intro_path in self.playlist:
                self._display_names[intro_path] = "♪ XZN Intro (Sample)"
                self._refresh_line_for(intro_path)

        # --- Sample intro track -----------------------------------------
        # Offer the bundled sample intro once, on first run. The MP3 is
        # copied to a durable per-user location so the playlist entry
        # survives restarts (PyInstaller's _MEIPASS is wiped between
        # launches). If the user deletes the entry, it stays gone.
        if not self._sample_offered:
            try:
                intro_path = ensure_sample_track()
                if intro_path and intro_path not in self.playlist:
                    self._display_names[intro_path] = "♪ XZN Intro (Sample)"
                    self.playlist.insert(0, intro_path)
                    self.listbox.insert(0, self._format_pl_line(intro_path))
                    self._update_pl_count()
                    self._refresh_selection()
                    self._probe_durations_async([intro_path])
                    print(f"[XZN] Sample intro offered: {intro_path}")
            except Exception as e:
                print(f"[XZN] Sample intro setup failed: {e}")
            self._sample_offered = True
            self._persist_settings()

        self._restore_resume_point()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<space>", lambda e: self.toggle_play())
        self.root.bind("<Left>",  lambda e: self.seek_by(-5))
        self.root.bind("<Right>", lambda e: self.seek_by(5))
        self.root.bind("<Up>",    lambda e: self.nudge_volume(+5))
        self.root.bind("<Down>",  lambda e: self.nudge_volume(-5))
        # Letter shortcuts. While the mouse is over the playlist, typing
        # starts the playlist search instead (see _shortcut).
        for k in ("m", "M"):
            self.root.bind(k, self._shortcut(self.toggle_mute))
        for k in ("n", "N"):
            self.root.bind(k, self._shortcut(self.next_track))
        for k in ("p", "P"):
            self.root.bind(k, self._shortcut(self.prev_track))
        for k in ("f", "F"):
            self.root.bind(k, self._shortcut(self._toggle_video_fullscreen))
        for k in ("c", "C"):
            self.root.bind(k, self._shortcut(self.show_theme))
        for k in ("e", "E"):
            self.root.bind(k, self._shortcut(self.show_equalizer))
        self.root.bind("<Key>", self._on_root_key)
        # Mini player, Winamp-style "windowshade" key. With Ctrl it also
        # works while the mouse is over the playlist (no search there).
        for k in ("<Control-w>", "<Control-W>"):
            self.root.bind(k, lambda e: (self.toggle_mini(), "break")[1])
        # F1 works from every XZN window (main, EQ, the help itself …).
        self.root.bind_all("<F1>", self.toggle_shortcuts)
        # Esc in the main window closes an open key overview too, so both
        # keys named in its footer work no matter which window has focus.
        self.root.bind("<Escape>", self._close_shortcuts)

        self.root.after(80, self._initial_bg)
        self.root.after(500, self._start_media_keys)

        for k in ("<Control-Shift-T>", "<Control-Shift-t>", "<Command-Shift-T>", "<Command-Shift-t>"):
            try:
                self.root.bind(k, lambda e: (self.toggle_custom_frame(), "break")[1])
            except tk.TclError:
                pass                  # no Command key outside macOS
        self.root.bind("<Alt-F4>", lambda e: self.on_close())

        # Everything is in place: show the finished window.
        try:
            self._apply_frame(starting=True)
            self.root.update_idletasks()
            self.root.deiconify()
            if self._frameless and IS_WINDOWS:
                self.root.after(30, self._win_app_window)
            if IS_MAC and self._custom_frame:
                self.root.after(30, self._apply_frame)
            if not IS_MAC and not IS_WINDOWS:
                _x11_watch_map(self.root, lambda: self._frameless)
                if self._frameless:
                    self.root.after(80, lambda: _x11_try(self.root))
                    self.root.after(900, self._x11_check_frame)
        except Exception:
            _log_swallowed()

    # --- Playlist row formatting ----------------------------------------
    def _get_max_pl_chars(self):
        """
        Determine how many characters of the playlist font fit into
        the current listbox width. Used to right-align the duration
        column against the actual right edge of the widget.
        """
        try:
            w = self.listbox.winfo_width()
            if w <= 1:
                return 60
            cw = self._pl_font.measure("0")
            if cw <= 0:
                return 60
            # Subtract a couple of characters for scrollbar overlap/safety.
            return max(30, (w // cw) - 2)
        except Exception:
            return 60

    def _format_pl_line(self, path):
        """
        Format a playlist entry as "name<pad>  dur" with the duration
        right-aligned against the actual right edge of the listbox.
        Uses the custom display name when one is registered (e.g. the
        intro track), otherwise the file's basename.
        """
        name = self._display_names.get(path) or os.path.basename(path)
        dur = self._track_durations.get(path)
        dur_str = fmt_time(dur) if dur and dur > 0 else "--:--"
        # Reserve exactly 7 characters for the duration (e.g. "1:23:45"
        # or "  05:07") so all durations line up vertically.
        dur_str = f"{dur_str:>7}"
        
        total_chars = self._get_max_pl_chars()
        max_name_len = total_chars - 9  # 7 for dur_str + 2 spaces
        
        if max_name_len < 10:
            max_name_len = 10
            
        if len(name) > max_name_len:
            name = name[:max_name_len - 1] + "…"
            
        pad = " " * max(0, total_chars - len(name) - len(dur_str))
        return f"{name}{pad}{dur_str}"

    def _on_listbox_resize(self, event=None):
        """
        Debounced handler for listbox resizes. Rebuilds the playlist
        strings so the duration padding matches the new width.
        """
        if self._pl_resize_job is not None:
            try:
                self.root.after_cancel(self._pl_resize_job)
            except Exception:
                _log_swallowed()
        self._pl_resize_job = self.root.after(150, self._refresh_all_pl_lines)

    def _refresh_all_pl_lines(self):
        """
        Redraw every playlist entry (e.g. after a window resize) while
        preserving the current selection.
        """
        self._pl_resize_job = None
        try:
            sel = self.listbox.curselection()
            self.listbox.delete(0, "end")
            for p in self.playlist:
                self.listbox.insert("end", self._format_pl_line(p))
            for i in sel:
                self.listbox.selection_set(i)
        except Exception as e:
            print(f"[XZN] Playlist refresh failed: {e}")

    def _refresh_line_for(self, path):
        """Update a single listbox line (e.g. after a duration probe)."""
        try:
            idx = self.playlist.index(path)
        except ValueError:
            return
        try:
            was_selected = idx in self.listbox.curselection()
            self.listbox.delete(idx)
            self.listbox.insert(idx, self._format_pl_line(path))
            if was_selected:
                self.listbox.selection_set(idx)
        except Exception:
            _log_swallowed()

    def _probe_durations_async(self, paths):
        """
        Probe durations for any new paths in the background and fill
        in the durations in the playlist as they become available.

        Runs in a worker thread. UI updates go through `after(0, …)`
        because tkinter is not thread-safe.
        """
        pending = [p for p in paths if p not in self._track_durations and not is_cdda(p)]
        if not pending:
            return

        def worker():
            new_any = False
            for p in pending:
                try:
                    with av.open(p) as cont:
                        dur = float(cont.duration) / 1_000_000 if cont.duration else 0.0
                        if dur > 0:
                            self._track_durations[p] = dur
                            new_any = True
                            try:
                                self.root.after(0, self._refresh_line_for, p)
                            except Exception:
                                _log_swallowed()
                except Exception as e:
                    print(f"[XZN] Duration probe failed for {p}: {e}")
            if new_any:
                # Persist the new durations so subsequent launches
                # don't have to re-probe. Runs on the main thread.
                try:
                    self.root.after(0, self._persist_settings)
                except Exception:
                    _log_swallowed()

        threading.Thread(target=worker, daemon=True).start()

    # --- macOS menu ------------------------------------------------------
    def _setup_macos_menu(self):
        """
        On macOS, hide Tk's default menu entries (Python / File / Edit /
        Window / Help) by giving the app an empty menubar. We also keep
        a reference to it so every Toplevel can share the same menubar
        — otherwise, focusing a dialog would make macOS switch back to
        the default Tk menu set.
        """
        if not IS_MAC:
            return
        try:
            self._mac_menubar = tk.Menu(self.root)
            self.root.config(menu=self._mac_menubar)
            # "About Xenon-Zones" in the macOS app menu → our own Info
            # window. Tk calls tkAboutDialog for that entry (older Tk
            # versions use ::tk::mac::ShowAbout); overriding the built-in
            # standardAboutPanel is not enough, so register both names.
            for name in ("tkAboutDialog", "::tk::mac::ShowAbout"):
                try:
                    self.root.createcommand(name, self._show_mac_about)
                except tk.TclError:
                    _log_swallowed()
            # Files opened from Finder ("Open with XZN", drag onto the Dock
            # icon) arrive as an Apple Event, not as command-line arguments.
            try:
                self.root.createcommand("::tk::mac::OpenDocument", self._mac_open_documents)
            except tk.TclError:
                _log_swallowed()
            print("[XZN] macOS menu customized.")
        except Exception as e:
            self._mac_menubar = None
            print(f"[XZN] macOS menu setup failed: {e}")

    def _attach_macos_menu(self, win):
        """
        macOS only: share the app's menubar with a Toplevel, so that
        focusing it does not switch the system menu to the default
        Tk 'Python / File / Edit / Window / Help' entries.
        """
        if not IS_MAC:
            return
        mb = getattr(self, "_mac_menubar", None)
        if mb is None:
            return
        try:
            win.config(menu=mb)
        except Exception as e:
            print(f"[XZN] _attach_macos_menu failed: {e}")

    def _mac_open_documents(self, *paths):
        files = [p for p in paths if os.path.isfile(p)]
        if files:
            self.root.after(100, lambda: self.open_files(files))

    def _show_mac_about(self):
        try:
            self.show_info()
        except Exception as e:
            print(f"[XZN] macOS About failed: {e}")

    def _persist_settings(self):
        try:
            alpha = int(self.alpha_scale.get())
        except Exception:
            alpha = 100
        save_settings({
            "accent": self.accent,
            "alpha": alpha,
            "background": self._bg_path,
            "playlist": list(self.playlist),
            "eq_gains": list(self._eq_gains),
            "eq_enabled": bool(self._eq_enabled),
            "eq_preamp": float(self._eq_preamp),
            "sample_offered": bool(getattr(self, "_sample_offered", False)),
            "track_durations": {k: v for k, v in (getattr(self, "_track_durations", {}) or {}).items()
                                if not is_cdda(k)},
            "replaygain": bool(getattr(self, "_replaygain", True)),
            "viz_style": int(getattr(self, "_viz_style", 0)),
            "playlist_hidden": bool(getattr(self, "_pl_hidden", False)),
            "volume": int(round(float(self.vol_scale.get()))) if hasattr(self, "vol_scale")
                      else getattr(self, "_start_volume", 85),
            "custom_frame": bool(getattr(self, "_custom_frame", True)),
            "button_style": BUTTON_STYLE,
            "balance": int(round(float(self.bal_scale.get()))) if hasattr(self, "bal_scale")
                       else getattr(self, "_start_balance", 50),
            "resume": self._resume_state(),
            "cd": dict(getattr(self, "_cd_settings", {}) or {}),
            "dialog_dirs": dict(getattr(self, "_dialog_dirs", {}) or {}),
            "radio_stations": list(getattr(self, "_radio_stations", DEFAULT_STATIONS)),
        })

    def set_replaygain(self, en):
        self._replaygain = bool(en)
        self.player.set_replaygain(self._replaygain)
        self._persist_settings()

    def set_eq_enabled(self, en):
        self._eq_enabled = bool(en)
        self.player.set_eq_enabled(self._eq_enabled)
        self._persist_settings()

    def set_eq_preamp(self, db):
        self._eq_preamp = float(db)
        self.player.set_eq_preamp(self._eq_preamp)
        self._persist_settings()

    def _apply_alpha_to_windows(self):
        try:
            a = float(self.alpha_scale.get()) / 100.0
        except Exception:
            a = 1.0
        a = max(0.0, min(1.0, a))

        try:
            self.root.attributes("-alpha", a)
        except Exception:
            _log_swallowed()

        # Video window must always stay fully opaque
        video_win = None
        try:
            if self._video_win is not None and self._video_win.is_alive():
                video_win = self._video_win.win
        except Exception:
            video_win = None

        bg_popup_win = None
        try:
            if self._bg_popup is not None:
                bg_popup_win = self._bg_popup.win
        except Exception:
            bg_popup_win = None

        # --- Collect ALL Toplevels recursively --------------------------
        # This is the key fix: nested windows (e.g. License inside Info)
        # are no longer missed.
        all_toplevels = []

        def _collect(widget):
            try:
                for child in widget.winfo_children():
                    if isinstance(child, tk.Toplevel):
                        all_toplevels.append(child)
                    # Recurse regardless, so nested toplevels are found
                    _collect(child)
            except Exception:
                _log_swallowed()

        _collect(self.root)

        # Also include explicitly registered extras (belt & suspenders)
        for w in list(getattr(self, "_extra_alpha_windows", [])):
            try:
                if w.winfo_exists() and w not in all_toplevels:
                    all_toplevels.append(w)
            except Exception:
                _log_swallowed()

        for w in all_toplevels:
            if video_win is not None and w is video_win:
                continue
            if bg_popup_win is not None and w is bg_popup_win:
                continue
            try:
                if w.winfo_exists():
                    w.attributes("-alpha", a)
            except Exception:
                _log_swallowed()

        # Video window always fully opaque
        if video_win is not None:
            try:
                video_win.attributes("-alpha", 1.0)
            except Exception:
                _log_swallowed()

        if bg_popup_win is not None:
            try:
                bg_popup_win.attributes("-alpha", 1.0)
            except Exception:
                _log_swallowed()

    def _setup_dnd(self):
        if not _DND_AVAILABLE or DND_FILES is None:
            return
        try:
            targets = [self.listbox]
            for w in (self.listbox.master, self.listbox.master.master):
                if isinstance(w, tk.Widget):
                    targets.append(w)
            for w in targets:
                try:
                    w.drop_target_register(DND_FILES)
                    w.dnd_bind("<<Drop>>", self._on_drop)
                    self._dnd_widgets.append(w)
                except Exception as e:
                    print(f"[XZN] DnD registration failed: {e}")
            print("[XZN] Playlist drop active.")
        except Exception as e:
            print(f"[XZN] _setup_dnd failed: {e}")

    def _on_drop(self, event):
        try:
            raw = event.data
            paths = self._parse_dnd_paths(raw)
        except Exception as e:
            print(f"[XZN] Drop parsing failed: {e}")
            return

        media = []
        dirs = []
        playlists = []
        for p in paths:
            if is_media_file(p):
                media.append(p)
            elif is_playlist_file(p):
                playlists.append(p)
            elif os.path.isdir(p):
                dirs.append(p)

        for d in dirs:
            for root, _dirs, files in os.walk(d):
                for f in sorted(files):
                    p = os.path.join(root, f)
                    if is_media_file(p):
                        media.append(p)

        for pl_path in playlists:
            entries, _missing = read_m3u(pl_path)
            media.extend(entries)

        if not media:
            self.status_left.config(text="Drop: no media files found.",
                                    fg=self.palette["GRAY"])
            return
        self.add_paths(media)
        self.status_left.config(text=f"{len(media)} file(s) added via drop.",
                                fg=self.palette["GRAY"])

    @staticmethod
    def _parse_dnd_paths(data):
        paths = []
        if not data:
            return paths
        s = str(data).strip()
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "{":
                j = s.find("}", i + 1)
                if j == -1:
                    paths.append(s[i + 1:].strip())
                    break
                paths.append(s[i + 1:j].strip())
                i = j + 1
            elif ch.isspace():
                i += 1
            else:
                j = i
                while j < n and not s[j].isspace():
                    j += 1
                paths.append(s[i:j].strip())
                i = j
        return [p for p in paths if p]

    def set_button_style(self, style):
        """Classic / Flat / Outline for every button (Color Scheme window)."""
        global BUTTON_STYLE
        if style not in BUTTON_STYLES:
            return
        BUTTON_STYLE = style
        self._persist_settings()
        try:
            self._rebuild_ui()
        finally:
            self._restyle_open_windows()

    def apply_accent(self, accent_hex, persist=False, rebuild=True):
        old = self.palette
        self.accent = accent_hex
        self.palette = build_palette(accent_hex)
        if persist:
            self._persist_settings()
        if rebuild:
            try:
                self._rebuild_ui()
            finally:
                # always, even if rebuilding the main window hit a problem
                self._restyle_open_windows(old)

    def _restyle_open_windows(self, old_palette=None):
        """Open tool windows (EQ, CD, video, tags, ...) take on the new
        colors and button style right away, without being closed - so
        nothing typed or running gets lost."""
        try:
            # windows that keep the colors for later drawing (progress bar,
            # status text, ...) get the new palette too
            for name in ("_cd_win", "_eq_win", "_video_win", "_tag_win", "_help_win", "_radio_win"):
                obj = getattr(self, name, None)
                if obj is not None and hasattr(obj, "palette") and hasattr(obj, "win"):
                    obj.palette = self.palette
        except Exception:
            _log_swallowed()
        done = 0
        for top in list(self.root.winfo_children()):
            try:                              # one window failing must not stop the others
                if _wclass(top) != "Toplevel":
                    continue
                if old_palette is not None and old_palette is not self.palette:
                    recolor_tree(top, old_palette, self.palette)
                else:
                    restyle_buttons(top, self.palette)
                done += 1
            except Exception as e:
                print(f"[XZN] Restyling window {top}: {type(e).__name__}: {e}")
        print(f"[XZN] Open windows updated to the new look: {done}")

    def _rebuild_ui(self):
        state_keep = {
            "playlist": list(self.playlist),
            "current_index": self.current_index,
            "shuffle": self.shuffle,
            "repeat_mode": self.repeat_mode,
            "vol": int(self.vol_scale.get()) if hasattr(self, "vol_scale") else 85,
            "bal": int(self.bal_scale.get()) if hasattr(self, "bal_scale") else 50,
            "bg_path": self._bg_path,
            "status_text": self.status_left.cget("text") if hasattr(self, "status_left") else "",
            "alpha": int(self.alpha_scale.get()) if hasattr(self, "alpha_scale") else 100,
        }
        # the rebuilt sliders start at the current values (no volume jump)
        self._start_volume, self._start_balance = state_keep["vol"], state_keep["bal"]

        if self._main_frame is not None:
            try:
                self._main_frame.destroy()
            except Exception:
                _log_swallowed()
            self._main_frame = None
            self._dnd_widgets = []

        self._build_ui()
        self._setup_dnd()

        self.playlist = state_keep["playlist"]
        self.current_index = state_keep["current_index"]
        self.shuffle = state_keep["shuffle"]
        self.repeat_mode = state_keep["repeat_mode"]
        self._bg_path = state_keep["bg_path"]

        for p in self.playlist:
            self.listbox.insert("end", self._format_pl_line(p))
        self._update_pl_count()
        self._refresh_selection()

        try:
            self.vol_scale.set(state_keep["vol"])
            self.bal_scale.set(state_keep["bal"])
            self.alpha_scale.set(state_keep["alpha"])
        except Exception:
            _log_swallowed()

        if self.shuffle:
            self._set_icon(self.btn_shuf, "shuffle", True)
        if self.player._mute:
            self._set_icon(self.btn_mute, "mute", True)
        if self.player.state == "playing":
            self._set_icon(self.btn_play, "pause")
        if self.repeat_mode != 0:
            label = {1: "REP:ONE", 2: "REP:ALL"}[self.repeat_mode]
            self.btn_rep.config(text=label, fg=self.palette["ACCENT"])
            style_button(self.btn_rep, self.palette, active=True)

        if state_keep["status_text"]:
            self.status_left.config(text=state_keep["status_text"], fg=self.palette["GRAY"])

        if self._video_win is not None and self._video_win.is_alive():
            self._video_win.apply_palette(self.palette)

        if self._mini:
            self._set_mini(True, resize=False)

        # An open key reference follows the new color scheme.
        if self._help_win is not None and self._help_win.is_alive():
            self._help_win.close()
            self._help_win = ShortcutsWindow(self.root, self)
            self._own_frame(self._help_win.win, "SHORTCUTS")

        self._hero_size = (0, 0)
        self.root.after(40, self._render_bg)
        self.root.after(80, self._apply_alpha_to_windows)
        self._apply_frame()
        for frame in getattr(self, "_own_frames", []):
            try:
                if _alive(frame.win):
                    frame.recolor(self.palette)
            except Exception as e:
                print(f"[XZN] Title row recolor ({frame.title}): {e}")

    def _icon(self, name, active=False):
        """Theme-colored PhotoImage for a button icon (cached)."""
        if not hasattr(self, "_icon_cache"):
            self._icon_cache = {}
            try:
                line = int(tkfont.Font(font=FONT_BTN).metrics("linespace"))
            except Exception:
                line = 16
            # Inner height of a text button (line + 2 x pady 3); icons fill
            # most of it, leaving a small margin.
            self._btn_inner_h = line + 6
            # (Windows keeps the size it already looked right with)
            self._icon_size = max(12, min(24, line - 2)) if IS_WINDOWS else max(14, min(26, line))
        color = self.palette["ACCENT"] if active else self.palette["WHITE"]
        key = (name, color, self._icon_size)
        if key not in self._icon_cache:
            self._icon_cache[key] = ImageTk.PhotoImage(draw_icon(name, self._icon_size, color))
        return self._icon_cache[key]

    def _set_icon(self, btn, name, active=False):
        """Switch a button's icon; active = highlighted (accent color)."""
        try:
            img = self._icon(name, active)
            btn.config(image=img)
            style_button(btn, self.palette, active=active)
            btn._xzn_icon = (name, active)
            btn._xzn_img = img
        except Exception:
            _log_swallowed()

    def _mkbtn(self, parent, text, cmd, w=4, bg=None, icon=None, tip=None):
        """Flat button. icon: name of a drawn icon (see draw_icon), shown
        instead of the text; tip: hover explanation (str or callable)."""
        p = self.palette
        bg_color = button_bg(p, bg)
        fg_color = p["WHITE"]
        hover_bg = lighten(bg_color, 0.15)
        # An icon button keeps a single space as text with compound="center"
        # so Tk sizes it exactly like the text buttons next to it.
        extra = {}
        if icon:
            img = self._icon(icon)
            if IS_MAC or not IS_WINDOWS:
                # Label: image only (no text). Tk ignores padx/pady for image
                # labels, so the size is set in pixels: same height as the
                # text buttons, some room left and right of the icon.
                extra = {"image": img, "width": self._icon_size + 20,
                         "height": self._btn_inner_h}
                text = ""
            else:
                # tk.Button: a space as text with compound="center" makes
                # Tk size it exactly like the text buttons.
                extra = {"image": img, "compound": "center"}
                text = " "

        if IS_MAC or not IS_WINDOWS:
            btn = tk.Label(parent, text=text, bg=bg_color, fg=fg_color,
                           font=FONT_BTN, padx=0 if icon else 8, pady=0 if icon else 3,
                           relief="raised", bd=1, cursor="hand2", **extra)
            btn.bind("<Button-1>", lambda e: cmd())
        else:
            if icon:
                extra.update(padx=10)
            else:
                extra.update(width=w)
            btn = tk.Button(parent, text=text, command=cmd,
                            bg=bg_color, fg=fg_color,
                            activebackground=hover_bg,
                            activeforeground=fg_color,
                            relief="raised", bd=1, font=FONT_BTN, takefocus=0, **extra)
        register_button(btn, p, bg)
        if icon:
            btn._xzn_icon = (icon, False)
            btn._xzn_img = extra["image"]        # keep the image alive
            # macOS: make sure the image is drawn once the button is mapped
            btn.bind("<Map>", lambda e, b=btn: b.after_idle(
                lambda: b.winfo_exists() and b.config(image=b._xzn_img)), add="+")
        if tip:
            Tooltip(btn, tip, p)
        return btn

    def _mk_pl_scale(self, parent):
        p = self.palette
        return tk.Scale(parent, from_=0, to=1, orient="vertical",
                        showvalue=False, resolution=0.001,
                        bg=p["PANEL"], fg=p["ACCENT"],
                        troughcolor=p["SUNKEN"],
                        highlightthickness=0, sliderrelief="flat",
                        width=14,
                        command=self._on_pl_scroll)

    def _on_pl_scroll(self, v):
        try:
            self.listbox.yview_moveto(float(v))
        except Exception:
            _log_swallowed()

    def _sync_pl_scrollbar(self, *args):
        try:
            first, last = self.listbox.yview()
            if last - first >= 1.0:
                self.pl_scale.set(0)
            else:
                self.pl_scale.set(first)
        except Exception:
            _log_swallowed()

    def _build_ui(self):
        p = self.palette
        self.root.configure(bg=p["BG"])

        self._main_frame = tk.Frame(self.root, bg=p["BG"])
        self._main_frame.pack(fill="both", expand=True)

        # Top panel: with XZN's own title bar it holds a slim title row
        # (icon, minimize, close) right above the INFO / BG row.
        top = tk.Frame(self._main_frame, bg=p["PANEL"])
        top.pack(fill="x", padx=8, pady=(0 if (IS_MAC and self._custom_frame) else 8, 4))
        self._ui_top = top
        self._ui_tbar = None
        if self._custom_frame:
            self._build_titlebar(top, p)

        hdr = tk.Frame(top, bg=p["PANEL"], height=44 if self._ui_tbar is None else 38)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        self._ui_hdr = hdr
        if self._ui_tbar is not None:
            hdr.bind("<ButtonPress-1>", self._tbar_press)
            hdr.bind("<B1-Motion>", self._tbar_drag)

        self._mkbtn(hdr, "INFO", self.show_info, w=6,
                    tip="About XZN").pack(side="left", padx=(10, 0))
        self._mkbtn(hdr, "C", self.show_theme, w=3, icon="palette",
                    tip="Color scheme  (C)").pack(side="left", padx=(4, 0))

        self.btn_bg = self._mkbtn(hdr, "BG", self._bg_menu, w=4,
                                  tip="Background image  (right-click: remove)")
        self.btn_bg.pack(side="right", padx=(0, 6))
        self.btn_bg.bind("<Button-3>", lambda e: self.remove_bg())
        self.btn_bg.bind("<Button-2>", lambda e: self.remove_bg())

        alpha_box = tk.Frame(hdr, bg=p["PANEL"])
        alpha_box.pack(side="right", padx=(0, 10))
        tk.Label(alpha_box, text="Alpha", font=FONT_UI, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self.alpha_scale = tk.Scale(alpha_box, from_=70, to=100, orient="horizontal",
                                    length=110, showvalue=False,
                                    command=self._on_alpha_cmd,
                                    bg=p["PANEL"], fg=p["ACCENT"], troughcolor=p["SUNKEN"],
                                    highlightthickness=0, sliderrelief="flat")
        self.alpha_scale.set(getattr(self, "_initial_alpha", 100))
        self.alpha_scale.pack(side="left", padx=(4, 0))
        # --- Mouse-wheel control for the window Alpha slider (5% steps) ---
        _bind_scale_wheel(self.alpha_scale, self._on_alpha_cmd,
                          lo=70, hi=100, step=5, round_to=1.0)

        self.hero = tk.Canvas(self._main_frame, height=200, bg=p["PANEL"], highlightthickness=0)
        self.hero.pack(fill="both", expand=False, padx=8, pady=(0, 6))
        self.hero.bind("<Configure>", self._on_hero_configure)
        # Clicking the XZN wordmark switches to the mini player.
        self.hero.bind("<Button-1>", self._on_hero_click)
        self.hero.bind("<Motion>", self._on_hero_motion)

        mrow = tk.Frame(self._main_frame, bg=p["PANEL"])
        mrow.pack(fill="x", padx=8, pady=(0, 3))
        # Wordmark shown only in mini mode; clicking it restores the
        # full player (the hero canvas with the big wordmark is hidden).
        # Drawn exactly like the big wordmark (white with dark outline,
        # dark with light outline on light themes), just smaller.
        mini_font = tkfont.Font(family="Helvetica", size=16, weight="bold")
        self.mini_logo = tk.Canvas(mrow, bg=p["PANEL"], highlightthickness=0, bd=0,
                                   width=mini_font.measure("XZN") + 8,
                                   height=mini_font.metrics("linespace") + 4,
                                   cursor="hand2")
        self._draw_wordmark(self.mini_logo, 4, 2, mini_font, "logo")
        self.mini_logo.bind("<Button-1>", lambda e: self.toggle_mini())
        self.state_lbl = tk.Label(mrow, text="■", font=("Courier New", 12, "bold"),
                                  bg=p["SUNKEN"], fg=p["ACCENT"], width=3)
        self.state_lbl.pack(side="left", padx=(0, 6), ipady=2)
        # width=1: the scrolling text must never widen the window; the
        # label simply fills whatever space the row has.
        self.marquee = tk.Label(mrow, text="", font=FONT_LCD, bg=p["SUNKEN"],
                                fg=p["CYAN"], anchor="w", width=1)
        self.marquee.pack(side="left", fill="x", expand=True, ipady=3)

        trow = tk.Frame(self._main_frame, bg=p["PANEL"])
        trow.pack(fill="x", padx=8, pady=(0, 2))
        self._ui_mrow = mrow
        self._ui_trow = trow
        self.cur_lbl = tk.Label(trow, text="00:00", font=FONT_LG, bg=p["SUNKEN"], fg=p["ACCENT"])
        self.cur_lbl.pack(side="left")
        tk.Label(trow, text="/", font=FONT_LG, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self.dur_lbl = tk.Label(trow, text="--:--", font=FONT_LG, bg=p["SUNKEN"], fg=p["ACCENT"])
        self.dur_lbl.pack(side="left")

        # Volume slider for mini mode (the VOL row is hidden there).
        # Same look as the big one; both stay in sync via _on_vol_cmd.
        self._mini_vol_box = tk.Frame(trow, bg=p["PANEL"])
        tk.Label(self._mini_vol_box, text="VOL", font=FONT_UI_B,
                 bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self.mini_vol_scale = tk.Scale(self._mini_vol_box, from_=0, to=100, orient="horizontal",
                                       length=130, showvalue=False, command=self._on_vol_cmd,
                                       bg=p["PANEL"], fg=p["ACCENT"], troughcolor=p["SUNKEN"],
                                       highlightthickness=0, sliderrelief="flat")
        self.mini_vol_scale.set(85)
        self.mini_vol_scale.pack(side="left", padx=(4, 0))
        _bind_scale_wheel(self.mini_vol_scale, self._on_vol_cmd,
                          lo=0, hi=100, step=5, round_to=1.0)

        brow = tk.Frame(self._main_frame, bg=p["PANEL"])
        brow.pack(fill="x", padx=8, pady=(0, 2))
        self._ui_brow = brow
        self.btn_prev = self._mkbtn(brow, "|◀", self.prev_track, icon="prev",
                                    tip="Previous track  (P)")
        self.btn_prev.pack(side="left")
        self.btn_play = self._mkbtn(brow, "▶", self.toggle_play, w=5, icon="play",
                                    tip="Play / Pause  (Space)")
        self.btn_play.pack(side="left", padx=(2, 0))
        self.btn_stop = self._mkbtn(brow, "■", self.stop_play, icon="stop", tip="Stop")
        self.btn_stop.pack(side="left", padx=(2, 0))
        self.btn_next = self._mkbtn(brow, "▶|", self.next_track, icon="next",
                                    tip="Next track  (N)")
        self.btn_next.pack(side="left", padx=(2, 0))
        self.btn_shuf = self._mkbtn(brow, "SHUF", self.toggle_shuffle, w=6, icon="shuffle",
                                    tip="Shuffle (random order)")
        self.btn_shuf.pack(side="right")
        self.btn_rep = self._mkbtn(brow, "REP:OFF", self.cycle_repeat, w=9,
                                   tip="Repeat: off / one track / whole playlist")
        self.btn_rep.pack(side="right", padx=(0, 2))
        self._mkbtn(brow, "VIDEO", self._toggle_video_window, w=6,
                    tip="Video window  (F: fullscreen)").pack(side="right", padx=(0, 6))
        self._mkbtn(brow, "CD", self.show_cd, w=3,
                    tip="Play or rip an audio CD").pack(side="right", padx=(0, 2))
        self._mkbtn(brow, "RADIO", self.show_radio, w=6,
                    tip="Internet radio").pack(side="right", padx=(0, 2))

        self.seek = tk.Scale(self._main_frame, from_=0, to=1000, orient="horizontal",
                             length=120, command=self._on_seek_cmd, bg=p["PANEL"],
                             fg=p["ACCENT"], troughcolor=p["SUNKEN"], highlightthickness=0,
                             sliderrelief="flat", showvalue=False)
        # Small requested length: the bar stretches with the window anyway
        # (fill="x"), and a large value would keep the mini player wide.
        self.seek.pack(fill="x", padx=8, pady=(2, 2))
        self.seek.bind("<Button-1>", lambda e: setattr(self, "_seek_dragging", True))
        self.seek.bind("<ButtonRelease-1>", self._on_seek_release)
        # Mouse-wheel scrolling on the timeline (5 s per notch)
        self.seek.bind("<MouseWheel>", self._on_seek_wheel)
        self.seek.bind("<Button-4>", self._on_seek_wheel)
        self.seek.bind("<Button-5>", self._on_seek_wheel)

        vrow = tk.Frame(self._main_frame, bg=p["PANEL"])
        vrow.pack(fill="x", padx=8, pady=(0, 4))
        self._ui_vrow = vrow
        tk.Label(vrow, text="VOL", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self.vol_scale = tk.Scale(vrow, from_=0, to=100, orient="horizontal", length=130,
                                  showvalue=False, command=self._on_vol_cmd, bg=p["PANEL"],
                                  fg=p["ACCENT"], troughcolor=p["SUNKEN"], highlightthickness=0,
                                  sliderrelief="flat")
        self.vol_scale.set(self._start_volume)
        self.player.set_volume(self._start_volume / 100.0)
        self.vol_scale.pack(side="left", padx=(4, 10))
        # Mouse-wheel control for Volume (5% steps)
        _bind_scale_wheel(self.vol_scale, self._on_vol_cmd,
                          lo=0, hi=100, step=5, round_to=1.0)

        tk.Label(vrow, text="BAL", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"]).pack(side="left")
        self.bal_scale = tk.Scale(vrow, from_=0, to=100, orient="horizontal", length=130,
                                  showvalue=False, command=self._on_bal_cmd, bg=p["PANEL"],
                                  fg=p["ACCENT"], troughcolor=p["SUNKEN"], highlightthickness=0,
                                  sliderrelief="flat")
        self.bal_scale.set(self._start_balance)
        self.player.set_balance((self._start_balance - 50.0) / 50.0)
        self.bal_scale.pack(side="left", padx=(4, 10))
        # Mouse-wheel control for Balance (5-unit steps)
        _bind_scale_wheel(self.bal_scale, self._on_bal_cmd,
                          lo=0, hi=100, step=5, round_to=1.0)

        self.btn_eq = self._mkbtn(vrow, "EQ", self.show_equalizer, w=4, icon="eq",
                                  tip="Equalizer  (E)")
        self.btn_eq.pack(side="right", padx=(0, 4))
        self.btn_mute = self._mkbtn(vrow, "MUTE", self.toggle_mute, w=6, icon="volume",
                                    tip="Mute  (M)")
        self.btn_mute.pack(side="right")

        self.anal = tk.Canvas(self._main_frame, height=44, bg=p["SUNKEN"], highlightthickness=0,
                              cursor="hand2")
        self.anal.pack(fill="x", padx=8, pady=(0, 4))
        self.anal.bind("<Button-1>", self._next_viz)
        Tooltip(self.anal, "Click: next visualizer style", p)

        plf = tk.Frame(self._main_frame, bg=p["PANEL"])
        plf.pack(fill="both", expand=True, padx=8, pady=(0, 4))
        self._ui_plf = plf
        # Header: click it to hide / show the playlist.
        top = tk.Frame(plf, bg=p["PANEL"], cursor="hand2")
        top.pack(fill="x")
        self.pl_title = tk.Label(top, text="", font=FONT_UI_B, bg=p["PANEL"], fg=p["GRAY"],
                                 cursor="hand2")
        self.pl_title.pack(side="left")
        self.pl_count = tk.Label(top, text="", font=FONT_UI, bg=p["PANEL"], fg=p["ACCENT_LO"],
                                 cursor="hand2")
        self.pl_count.pack(side="right")
        for w in (top, self.pl_title, self.pl_count):
            w.bind("<Button-1>", lambda e: self.toggle_playlist())
        Tooltip(top, lambda: "Click: show playlist" if self._pl_hidden else "Click: hide playlist", p)

        lrow = tk.Frame(plf, bg=p["SUNKEN"])
        lrow.pack(fill="both", expand=True, pady=(2, 4))
        self._ui_lrow = lrow
        self._search_entry = None   # old one died with the old UI
        list_bg = darken(p["BG"], 0.65) if luminance(p["BG"]) < 0.5 else "#ffffff"
        select_bg = mix(p["PANEL"], p["ACCENT"], 0.35)

        # selectmode="extended" enables Shift-click range selection and
        # Ctrl/Cmd-click toggle for multi-selection in the playlist.
        self.listbox = tk.Listbox(lrow, height=8, selectmode="extended", bd=0,
                                  highlightthickness=0, exportselection=False,
                                  bg=list_bg, fg=p["WHITE"], font=("Courier New", 9),
                                  selectbackground=select_bg, selectforeground=p["WHITE"],
                                  activestyle="none")
        self.pl_scale = self._mk_pl_scale(lrow)
        self.listbox.configure(yscrollcommand=self._sync_pl_scrollbar)
        self.listbox.pack(side="left", fill="both", expand=True)
        self.pl_scale.pack(side="right", fill="y", padx=(2, 0))
        self.listbox.bind("<Double-Button-1>", lambda e: self._play_selected())
        # drag rows with the mouse to reorder them
        self._pl_drag = None
        self.listbox.bind("<ButtonPress-1>", self._pl_drag_press)
        self.listbox.bind("<B1-Motion>", self._pl_drag_motion)
        self.listbox.bind("<ButtonRelease-1>", self._pl_drag_release)
        self.listbox.bind("<Button-3>", self._on_playlist_right_click)
        self.listbox.bind("<Button-2>", self._on_playlist_right_click)
        self.listbox.bind("<Control-Button-1>", self._on_playlist_right_click)
        self.listbox.bind("<MouseWheel>", self._on_list_mousewheel)
        self.listbox.bind("<Button-4>", self._on_list_mousewheel)
        self.listbox.bind("<Button-5>", self._on_list_mousewheel)
        
        # Rebuild strings dynamically to keep durations right-aligned.
        self.listbox.bind("<Configure>", self._on_listbox_resize)

        pbtns = tk.Frame(plf, bg=p["PANEL"])
        pbtns.pack(fill="x")
        self._mkbtn(pbtns, "ADD FILES",  self.add_files_dialog,  w=10).pack(side="left")
        self._mkbtn(pbtns, "ADD FOLDER", self.add_folder_dialog, w=12).pack(side="left", padx=(4, 0))
        self._mkbtn(pbtns, "IMPORT",     self.import_playlist,   w=8).pack(side="left", padx=(4, 0))
        self._mkbtn(pbtns, "EXPORT",     self.export_playlist_m3u, w=8).pack(side="left", padx=(4, 0))
        self._mkbtn(pbtns, "REMOVE",     self.remove_selected,   w=8).pack(side="right")
        self._mkbtn(pbtns, "CLEAR",      self.clear_playlist,    w=6).pack(side="right", padx=(0, 4))

        self._mkbtn(pbtns, "▲", self.move_up,   w=3).pack(side="left", padx=(6, 0))
        self._mkbtn(pbtns, "▼", self.move_down, w=3).pack(side="left", padx=(2, 4))
        self._ui_pbtns = pbtns

        srow = tk.Frame(self._main_frame, bg=p["PANEL"])
        srow.pack(fill="x", side="bottom")
        # width=1: a long status text must not make the window wider; the
        # label just shows as much as fits.
        self.status_left = tk.Label(srow, text="Ready — add files to begin.", width=1,
                                    font=FONT_UI, bg=p["PANEL"], fg=p["GRAY"], anchor="w")
        self.status_left.pack(side="left", fill="x", expand=True, padx=(8, 0), pady=4)
        self._ui_srow = srow

        self._apply_playlist_hidden()

        # Remember the full layout so mini mode can restore it exactly.
        self._ui_pack_order = []
        for w in self._main_frame.pack_slaves():
            info = dict(w.pack_info())
            info.pop("in", None)
            self._ui_pack_order.append((w, info))

    # --- Mini mode -------------------------------------------------------
    def _wordmark_hit(self, event):
        try:
            bb = self.hero.bbox("fg")
        except Exception:
            return False
        return bool(bb) and bb[0] - 4 <= event.x <= bb[2] + 4 and bb[1] - 4 <= event.y <= bb[3] + 4

    def _on_hero_click(self, event):
        if self._wordmark_hit(event):
            self.toggle_mini()

    def _on_hero_motion(self, event):
        try:
            self.hero.config(cursor="hand2" if self._wordmark_hit(event) else "")
        except Exception:
            _log_swallowed()

    def _fit_full_window(self, width=None, height=None):
        """Size the full player. Without `width` it opens at the smallest
        width where every control still fits (the playlist arrows right
        next to CLEAR); with `width` the window keeps exactly that width.
        With the playlist hidden the window is exactly as high as the
        controls and can only be resized sideways."""
        try:
            self.root.update_idletasks()
            e = self._edge()
            min_w = self._main_frame.winfo_reqwidth() + 2 * e
            if width:
                if self._pl_hidden:
                    # hidden playlist: the window may stay narrower than
                    # the playlist buttons need (never pushed wider)
                    min_w = min(min_w, width)
                else:
                    # playlist shown: at least as wide as its buttons need,
                    # otherwise unchanged
                    width = max(width, min_w)
            req_h = self._main_frame.winfo_reqheight() + e
            min_h = req_h if self._pl_hidden else max(700, req_h)
            self._full_minsize = (min_w, min_h)
            self.root.minsize(min_w, min_h)
            self.root.resizable(True, not self._pl_hidden)
            self._place_grips()
            w = width or min_w
            h = min_h if self._pl_hidden else max(min_h, height or 0)
            self.root.geometry(f"{w}x{h}")
        except Exception:
            _log_swallowed()

    def _apply_playlist_hidden(self):
        """Show or hide the list and its buttons; the header stays."""
        hidden = self._pl_hidden
        self.pl_title.config(text=("▸ " if hidden else "▾ ") + "PLAYLIST")
        if hidden:
            self._ui_lrow.pack_forget()
            self._ui_pbtns.pack_forget()
            self._ui_plf.pack_configure(fill="x", expand=False)
        else:
            self._ui_lrow.pack(fill="both", expand=True, pady=(2, 4))
            self._ui_pbtns.pack(fill="x")
            self._ui_plf.pack_configure(fill="both", expand=True)
        # keep mini mode's saved layout in step
        for i, (w, info) in enumerate(getattr(self, "_ui_pack_order", [])):
            if w is self._ui_plf:
                info = dict(info, fill="x" if hidden else "both", expand=not hidden)
                self._ui_pack_order[i] = (w, info)

    def toggle_playlist(self):
        if self._mini:
            return
        # Read the size before the layout changes: the width stays exactly
        # as the user set it, only the height follows the playlist.
        try:
            width = self.root.winfo_width()
            width = width if width > 50 else None
            if not self._pl_hidden:
                self._pl_open_height = self.root.winfo_height()
        except Exception:
            width = None
        self._pl_hidden = not self._pl_hidden
        self._apply_playlist_hidden()
        self._fit_full_window(width=width, height=self._pl_open_height)
        self._persist_settings()

    # --- Own title bar ---------------------------------------------------
    def _build_titlebar(self, top, p):
        """Slim title row: XZN icon left, small minimize / close buttons
        right. Drag it (or the free space next to INFO / BG) to move the
        window; right-click it for the system title bar."""
        bar = tk.Frame(top, bg=p["PANEL"])
        bar.pack(fill="x", pady=(5, 0))
        self._ui_tbar = bar
        parts = [bar, top]
        if IS_MAC:
            # macOS: the window's red / yellow / green buttons sit at the
            # top left over this row; only the centered name is ours
            tk.Frame(bar, bg=p["PANEL"], width=1, height=18).pack(side="left")
            parts.append(title_label(bar, p, "XZN"))
            for w in parts:
                w.bind("<ButtonPress-1>", self._tbar_press)
                w.bind("<B1-Motion>", self._tbar_drag)
                w.bind("<Button-2>", self._tbar_menu)
                w.bind("<Control-Button-1>", self._tbar_menu)
            return
        img = titlebar_icon(16)
        if img is not None:
            self._tbar_icon = ImageTk.PhotoImage(img)
            ic = tk.Label(bar, image=self._tbar_icon, bg=p["PANEL"], bd=0)
            ic.pack(side="left", padx=(10, 0))
            parts.append(ic)
        small_button(bar, p, "close", self.on_close, "Close").pack(side="right", padx=(0, 6))
        small_button(bar, p, "minimize", self.minimize_window, "Minimize").pack(side="right", padx=(0, 4))
        parts.append(title_label(bar, p, "XZN"))
        for w in parts:
            w.bind("<ButtonPress-1>", self._tbar_press)
            w.bind("<B1-Motion>", self._tbar_drag)
            w.bind("<Button-3>", self._tbar_menu)

    def _tbar_press(self, event):
        self._drag_off = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _tbar_drag(self, event):
        off = getattr(self, "_drag_off", None)
        if off:
            self.root.geometry(f"+{event.x_root - off[0]}+{event.y_root - off[1]}")

    def _tbar_menu(self, event):
        p = self.palette
        m = tk.Menu(self.root, tearoff=0, bg=p["PANEL"], fg=p["WHITE"],
                    activebackground=p["RAISED"], activeforeground=p["WHITE"])
        m.add_command(label="Minimize", command=self.minimize_window)
        m.add_command(label="Use system title bar    Ctrl+Shift+T", command=self.toggle_custom_frame)
        m.add_separator()
        m.add_command(label="Close", command=self.on_close)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def minimize_window(self):
        try:
            if self._frameless and IS_WINDOWS:
                _win_minimize(self.root)
            else:
                self.root.iconify()
        except Exception:
            _log_swallowed()

    def _x11_check_frame(self):
        """Linux: if the window manager still draws its own title bar,
        two bars would sit on top of each other. Then switch to the system
        title bar (and remember that; Ctrl+Shift+T tries again)."""
        global _X11_FRAME_IGNORED
        try:
            top = _x11_frame_top(self.root)
        except Exception as e:
            print(f"[XZN] Window frame check: {e}")
            return
        if self._frameless and top:
            print(f"[XZN] The window manager keeps its title bar ({top} px): "
                  f"using the system title bar")
            _X11_FRAME_IGNORED = True
            global OWN_FRAMES
            OWN_FRAMES = False
            self._custom_frame = False
            self._persist_settings()
            for frame in getattr(self, "_own_frames", []):
                if _alive(frame.win):
                    frame.enable(False)
            self._rebuild_ui()
            self._fit_full_window(width=self.root.winfo_width() or None)

    def _win_app_window(self):
        try:
            _win_make_app_window(self.root)
        except Exception as e:
            print(f"[XZN] Taskbar fix for the own title bar failed: {e}")
        self._win_frame_look()

    def _win_frame_look(self):
        try:
            _win_frame_look(self.root, self.palette["ACCENT_LO"])
        except Exception as e:
            print(f"[XZN] Window border: {e}")

    def _edge(self):
        """Width of the resize margin around a frameless window."""
        return self.GRIP if self._frameless else 0

    def toggle_custom_frame(self):
        """Ctrl+Shift+T: XZN title bar <-> system title bar."""
        global _X11_FRAME_IGNORED
        self._custom_frame = not self._custom_frame
        if self._custom_frame:
            _X11_FRAME_IGNORED = False         # try again when asked to
            if not IS_MAC and not IS_WINDOWS:
                self.root.after(900, self._x11_check_frame)
        self._persist_settings()
        for frame in getattr(self, "_own_frames", []):
            if _alive(frame.win):
                frame.enable(self._custom_frame)
        self._rebuild_ui()          # adds / removes the bar, calls _apply_frame

    def _apply_frame(self, starting=False):
        """Switch the system frame off (own bar) or on, as the setting says."""
        p = self.palette
        on = self._custom_frame
        if IS_MAC:
            try:
                ok = _mac_fullsize(self.root, on)
            except Exception as e:
                print(f"[XZN] macOS title bar: {e}")
                ok = False
            if on and not ok and not starting and self._ui_tbar is not None:
                # not possible here: system title bar, no second row
                self._custom_frame = False
                self._rebuild_ui()
            return
        frameless = False
        if IS_WINDOWS:
            was = bool(self.root.overrideredirect())
            if on != was:
                self.root.overrideredirect(on)
                if on and not starting:
                    self.root.after(30, self._win_app_window)
            frameless = on
        else:
            try:
                frameless = _x11_set_decorations(self.root, not on) and on
            except Exception as e:
                print(f"[XZN] Window frame: {e}")
            if on and not frameless and self._ui_tbar is not None:
                # not possible here: keep the system frame, drop our bar
                self._custom_frame = False
                self._rebuild_ui()
                return
        changed = frameless != self._frameless
        self._frameless = frameless
        global OWN_FRAMES
        OWN_FRAMES = frameless              # new windows start without frame
        try:
            # a thin border in the theme color: drawn by Windows itself
            # (fits the rounded corners), by Tk elsewhere
            border = 1 if frameless and not IS_WINDOWS else 0
            self.root.config(bg=p["BG"], highlightthickness=border,
                             highlightbackground=p["ACCENT_LO"], highlightcolor=p["ACCENT_LO"])
            # a narrow margin all around for the resize grips, so they
            # never cover buttons or the status line
            e = self._edge()
            self._main_frame.pack_configure(padx=e, pady=(0, e))
        except Exception:
            _log_swallowed()
        if frameless and IS_WINDOWS and not starting:
            self.root.after(60, self._win_frame_look)
        if starting or changed:
            self._fit_full_window(width=None if starting else (self.root.winfo_width() or None))
        if frameless and starting:
            self._center_window()
        self._place_grips()

    def _center_window(self):
        """A frameless window gets no position from the system: center it."""
        try:
            self.root.update_idletasks()
            w = self.root.winfo_reqwidth()
            m = re.match(r"(\d+)x(\d+)", self.root.geometry())
            if m and int(m.group(1)) > 50:
                w, h = int(m.group(1)), int(m.group(2))
            else:
                h = self.root.winfo_reqheight()
            x = max(0, (self.root.winfo_screenwidth() - w) // 2)
            y = max(0, (self.root.winfo_screenheight() - h) // 3)
            self.root.geometry(f"+{x}+{y}")
        except Exception:
            _log_swallowed()

    # Resizing at the window edges (the system frame normally does it).
    # The grips sit in a margin of their own around the content.
    GRIP = 5

    def _place_grips(self):
        G = self.GRIP
        if not self._grips:
            if not self._frameless:
                return
            h, v = "sb_h_double_arrow", "sb_v_double_arrow"
            se = "size_nw_se" if IS_WINDOWS else "bottom_right_corner"
            sw = "size_ne_sw" if IS_WINDOWS else "bottom_left_corner"
            # name: (cursor, resize sides, place())
            spec = {
                "w":   (h, "w", dict(x=0, y=0, width=G, relheight=1)),
                "e":   (h, "e", dict(relx=1, x=-G, y=0, width=G, relheight=1)),
                "s":   (v, "s", dict(x=0, rely=1, y=-G, relwidth=1, height=G)),
                "se1": (se, "se", dict(relx=1, rely=1, x=-4 * G, y=-G, width=4 * G, height=G)),
                "se2": (se, "se", dict(relx=1, rely=1, x=-G, y=-4 * G, width=G, height=4 * G)),
                "sw1": (sw, "sw", dict(x=0, rely=1, y=-G, width=4 * G, height=G)),
                "sw2": (sw, "sw", dict(x=0, rely=1, y=-4 * G, width=G, height=4 * G)),
            }
            for name, (cursor, sides, spot) in spec.items():
                g = tk.Frame(self.root, cursor=cursor, bd=0, highlightthickness=0)
                g.bind("<ButtonPress-1>", lambda e, s=sides: self._grip_press(e, s))
                g.bind("<B1-Motion>", self._grip_drag)
                self._grips[name] = (g, sides, spot)
        tall = self._can_resize_height()
        for name, (g, sides, spot) in self._grips.items():
            if not self._frameless or ("s" in sides and not tall):
                g.place_forget()
                continue
            g.config(bg=self.palette["BG"])
            g.place(**spot)
            g.lift()

    def _can_resize_height(self):
        """Mini player and hidden playlist: the height is fixed."""
        return not (self._mini or self._pl_hidden)

    def _grip_press(self, event, side):
        r = self.root
        self._resize = (side, event.x_root, event.y_root,
                        r.winfo_x(), r.winfo_y(), r.winfo_width(), r.winfo_height())

    def _grip_drag(self, event):
        side, x0, y0, wx, wy, ww, wh = getattr(self, "_resize", (None,) * 7)
        if side is None:
            return
        try:
            min_w, min_h = self.root.minsize()
        except Exception:
            min_w, min_h = 200, 200
        tall = self._can_resize_height()
        dx, dy = event.x_root - x0, event.y_root - y0
        w, h, x = ww, wh, wx
        if "e" in side:
            w = max(min_w, ww + dx)
        if "w" in side:
            w = max(min_w, ww - dx)
            x = wx + (ww - w)
        if "s" in side and tall:
            h = max(min_h, wh + dy)
        self.root.geometry(f"{w}x{h}+{x}+{wy}")

    def toggle_mini(self):
        self._set_mini(not self._mini)

    def _set_mini(self, on, resize=True):
        """
        Mini mode keeps only title, time, transport buttons and the seek
        bar. Clicking the small XZN wordmark brings the full player back.
        """
        keep = {self._ui_mrow, self._ui_trow, self._ui_brow, self.seek}
        if self._ui_tbar is not None:
            keep.add(self._ui_top)          # title row stays, INFO / BG row goes
            if on:
                self._ui_hdr.pack_forget()
                self._ui_tbar.pack_configure(pady=(5, 5))
            else:
                self._ui_tbar.pack_configure(pady=(5, 0))
                self._ui_hdr.pack(fill="x")
        if on:
            if resize and not self._mini:
                self._full_geometry = self.root.geometry()
            for w, _ in self._ui_pack_order:
                if w not in keep:
                    w.pack_forget()
            self.mini_logo.pack(side="left", padx=(0, 8), before=self.state_lbl)
            self.mini_vol_scale.set(self.vol_scale.get())
            self._mini_vol_box.pack(side="right", padx=(0, 2))
            self._mini = True
            # Smallest size that still shows every control in full.
            self.root.update_idletasks()
            w = self._main_frame.winfo_reqwidth() + 2 * self._edge()
            h = self._main_frame.winfo_reqheight() + self._edge()
            self.root.minsize(w, h)
            if resize:
                self.root.geometry(f"{w}x{h}")
            self.root.resizable(True, False)
            self._place_grips()
        else:
            self.mini_logo.pack_forget()
            self._mini_vol_box.pack_forget()
            for w, _ in self._ui_pack_order:
                w.pack_forget()
            for w, info in self._ui_pack_order:
                w.pack(**info)
            self._mini = False
            self.root.resizable(True, not self._pl_hidden)
            self.root.minsize(*self._full_minsize)
            self._place_grips()
            if resize and self._full_geometry:
                self.root.geometry(self._full_geometry)
            self._hero_size = (0, 0)
            self.root.after(40, self._render_bg)

    # --- Playlist type-to-search -----------------------------------------
    def _pointer_over_playlist(self):
        try:
            x, y = self.root.winfo_pointerxy()
            w = self.root.winfo_containing(x, y)
        except Exception:
            return False
        return w is not None and w in (self.listbox, getattr(self, "pl_scale", None))

    def _shortcut(self, fn):
        """Wrap a letter shortcut: over the playlist the key starts a
        search instead of triggering the shortcut."""
        def handler(event):
            if not self._mini and self._pointer_over_playlist() and event.char:
                self._open_search(event.char)
                return "break"
            fn()
        return handler

    def _on_root_key(self, event):
        ch = event.char
        if not ch or len(ch) != 1 or not ch.isprintable() or ch == " ":
            return None
        if event.state & 0x4:      # Control held: leave it alone
            return None
        if self._mini or not self._pointer_over_playlist():
            return None
        self._open_search(ch)
        return "break"

    def _open_search(self, first_char=""):
        if not self.playlist:
            return
        p = self.palette
        if self._search_entry is None or not self._search_entry.winfo_exists():
            self._search_var = tk.StringVar()
            e = tk.Entry(self._ui_lrow, textvariable=self._search_var,
                         font=("Courier New", 10), bd=0, relief="flat",
                         bg=p["RAISED"], fg=p["WHITE"], insertbackground=p["ACCENT"],
                         highlightthickness=1, highlightbackground=p["ACCENT"],
                         highlightcolor=p["ACCENT"])
            # Without the toplevel tag, typed letters don't fire the
            # root shortcuts (m = mute, n = next …).
            e.bindtags((str(e), "Entry", "all"))
            e.bind("<KeyRelease>", self._on_search_key)
            e.bind("<Return>", self._search_play)
            e.bind("<KP_Enter>", self._search_play)
            e.bind("<Escape>", lambda ev: self._close_search())
            e.bind("<Down>", lambda ev: self._search_step(+1))
            e.bind("<Up>", lambda ev: self._search_step(-1))
            e.bind("<FocusOut>", lambda ev: self._close_search())
            self._search_entry = e
        e = self._search_entry
        e.place(relx=1.0, rely=1.0, anchor="se", x=-6, y=-6, width=240)
        e.lift()
        self._search_var.set(first_char)
        e.icursor("end")
        e.focus_set()
        self._search_update(start=0)

    def _search_matches(self):
        q = (self._search_var.get() if self._search_var else "").lower().split()
        if not q:
            return []
        out = []
        for i, path in enumerate(self.playlist):
            name = (self._display_names.get(path) or os.path.basename(path)).lower()
            if all(t in name for t in q):
                out.append(i)
        return out

    def _search_update(self, start=0, step=1):
        matches = self._search_matches()
        e = self._search_entry
        if not matches:
            e.config(fg=self.palette["ERR"])
        else:
            e.config(fg=self.palette["WHITE"])
            n = len(self.playlist)
            # First match at/after 'start' in the chosen direction.
            order = [(start + k * step) % n for k in range(n)]
            mset = set(matches)
            hit = next(i for i in order if i in mset)
            self.listbox.selection_clear(0, "end")
            self.listbox.selection_set(hit)
            self.listbox.see(hit)
        self._restart_search_timer()

    def _on_search_key(self, event):
        if event.keysym in ("Return", "KP_Enter", "Escape", "Up", "Down"):
            return
        self._search_update(start=0)

    def _search_step(self, step):
        sel = self.listbox.curselection()
        cur = sel[0] if sel else 0
        self._search_update(start=cur + step, step=step)
        return "break"

    def _search_play(self, event=None):
        sel = self.listbox.curselection()
        self._close_search()
        if sel:
            self.play_index(sel[0])
        return "break"

    def _restart_search_timer(self):
        if self._search_timer is not None:
            try:
                self.root.after_cancel(self._search_timer)
            except Exception:
                _log_swallowed()
        self._search_timer = self.root.after(8000, self._close_search)

    def _close_search(self):
        if self._search_timer is not None:
            try:
                self.root.after_cancel(self._search_timer)
            except Exception:
                _log_swallowed()
            self._search_timer = None
        e = self._search_entry
        if e is not None and e.winfo_exists():
            had_focus = (self.root.focus_get() is e)
            e.place_forget()
            if had_focus:
                self.root.focus_set()

    def _on_list_mousewheel(self, event):
        try:
            delta = 0
            if getattr(event, "num", None) == 4:
                delta = -1
            elif getattr(event, "num", None) == 5:
                delta = 1
            else:
                delta = -1 if event.delta > 0 else 1
            self.listbox.yview_scroll(delta, "units")
        except Exception:
            _log_swallowed()
        return "break"

    # --- Playlist right-click (tag editor) ------------------------------
    def _on_playlist_right_click(self, event):
        """Show a small popup with 'Edit tags…' for the clicked entry."""
        try:
            index = self.listbox.nearest(event.y)
        except Exception:
            return

        if not (0 <= index < len(self.playlist)):
            return

        # Preserve an existing multi-selection if the user right-clicked
        # on an already-selected row (file-manager behaviour). Only
        # collapse the selection when clicking on an unselected row.
        try:
            current_sel = set(self.listbox.curselection())
        except Exception:
            current_sel = set()

        if index not in current_sel:
            try:
                self.listbox.selection_clear(0, "end")
                self.listbox.selection_set(index)
            except Exception:
                _log_swallowed()

        path = self.playlist[index]
        can_edit = is_taggable_audio(path) and _MUTAGEN_AVAILABLE

        # Build a small borderless popup (matches the app style)
        popup = tk.Toplevel(self.root)
        popup.overrideredirect(True)
        p = self.palette
        popup.configure(bg=p["ACCENT_LO"])
        try:
            popup.attributes("-topmost", True)
        except Exception:
            _log_swallowed()

        inner = tk.Frame(popup, bg=p["RAISED"], bd=0, highlightthickness=0)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        item = tk.Label(
            inner,
            text="Edit tags…",
            font=FONT_UI,
            bg=p["RAISED"],
            fg=p["WHITE"] if can_edit else p["GRAY"],
            anchor="w", padx=14, pady=6,
            cursor="hand2" if can_edit else "arrow",
        )
        item.pack(fill="x")

        if can_edit:
            item.bind("<Enter>", lambda e: item.config(bg=p["ACCENT"], fg=p["WHITE"]))
            item.bind("<Leave>", lambda e: item.config(bg=p["RAISED"], fg=p["WHITE"]))

            def _open_editor(_e=None, _p=path, _popup=popup):
                unregister_popup(self.root, _popup)
                try:
                    _popup.destroy()
                except Exception:
                    _log_swallowed()
                self.open_tag_editor(_p)

            item.bind("<Button-1>", _open_editor)
        else:
            # Explain why it's greyed out
            if not _MUTAGEN_AVAILABLE:
                item.config(text="Edit tags… (mutagen missing)")
            elif not is_taggable_audio(path):
                item.config(text="Edit tags… (format not supported)")

        x = event.x_root
        y = event.y_root
        popup.geometry(f"+{x}+{y}")

        def _close_popup(_e=None):
            unregister_popup(self.root, popup)
            try:
                popup.destroy()
            except Exception:
                _log_swallowed()

        popup.bind("<FocusOut>", _close_popup)
        popup.bind("<Escape>", _close_popup)
        register_popup(self.root, popup)
        _install_popup_click_handler(self.root)

        try:
            popup.focus_set()
        except Exception:
            _log_swallowed()

    def open_tag_editor(self, path):
        """Open the tag editor for the given file path."""
        try:
            if self._tag_win is not None and self._tag_win.win.winfo_exists():
                # Bring existing one to front and close it first
                try:
                    self._tag_win.win.destroy()
                except Exception:
                    _log_swallowed()
        except Exception:
            _log_swallowed()
        try:
            self._tag_win = TagEditorWindow(self.root, self, path)
            self._own_frame(self._tag_win.win, "EDIT TAGS")
        except Exception as e:
            print(f"[XZN] Tag editor failed: {e}")
            messagebox.showerror("Tag editor",
                                 f"Could not open tag editor:\n{e}")

    def refresh_playlist_entry_for(self, path):
        """
        After tags have been changed, re-read the file's meta and update
        the playlist line (title/artist) for the given path.
        """
        try:
            idx = self.playlist.index(path)
        except ValueError:
            return

        new_name = os.path.basename(path)
        try:
            tags = read_tags(path)
            t = tags.get("title", "")
            a = tags.get("artist", "")
            if t and a:
                new_name = f"{a} - {t}"
            elif t:
                new_name = t
        except Exception:
            _log_swallowed()

        self._display_names[path] = new_name
        try:
            self.listbox.delete(idx)
            self.listbox.insert(idx, self._format_pl_line(path))
            self.listbox.selection_set(idx)
        except Exception:
            _log_swallowed()

        # If this is the currently playing file, update the title text too
        if self.current_index == idx:
            try:
                if self.player.current_path == path:
                    self.player.title_text = new_name
            except Exception:
                _log_swallowed()

    # --- Playlist reorder -----------------------------------------------
    def move_up(self):
        self._move_block(-1)

    def move_down(self):
        self._move_block(+1)

    # ---- drag & drop inside the playlist --------------------------------
    # Press on a row and drag it up or down: the row (or all selected rows
    # together) moves along. Shift / Ctrl (Cmd) clicks select as before.

    def _pl_drag_press(self, event):
        self._pl_drag = None
        mods = 0x0001 | 0x0004 | (0x0008 if IS_MAC else 0)   # Shift, Ctrl, Cmd
        if event.state & mods or not self.playlist:
            return None
        row = self.listbox.nearest(event.y)
        if row < 0 or row >= len(self.playlist):
            return None
        sel = self.listbox.curselection()
        self._pl_drag = {"row": row, "moved": False, "y": event.y,
                         "keep": row in sel and len(sel) > 1}
        if self._pl_drag["keep"]:
            # keep a multi-row selection so the whole block can be dragged;
            # a click without dragging selects just this row (on release)
            return "break"
        return None

    def _pl_drag_motion(self, event):
        drag = self._pl_drag
        if drag is None:
            return None
        if not drag["moved"] and abs(event.y - drag["y"]) < 4:
            return "break"
        drag["moved"] = True
        try:
            self.listbox.config(cursor="sb_v_double_arrow")
            h = self.listbox.winfo_height()
            if event.y < 0:                       # scroll while dragging
                self.listbox.yview_scroll(-1, "units")
            elif event.y > h:
                self.listbox.yview_scroll(1, "units")
            target = self.listbox.nearest(event.y)
            while drag["row"] != target:
                step = -1 if target < drag["row"] else 1
                sel = sorted(self.listbox.curselection())
                if not sel or (step < 0 and sel[0] == 0) or \
                        (step > 0 and sel[-1] == len(self.playlist) - 1):
                    break
                self._move_block(step, persist=False)
                drag["row"] += step
        except Exception:
            _log_swallowed()
        return "break"

    def _pl_drag_release(self, event):
        drag, self._pl_drag = self._pl_drag, None
        if drag is None:
            return None
        try:
            self.listbox.config(cursor="")
        except Exception:
            _log_swallowed()
        if drag["moved"]:
            self._persist_settings()
            return "break"
        if drag["keep"]:
            # plain click on a row of a multi-selection: select only it
            self.listbox.selection_clear(0, "end")
            self.listbox.selection_set(drag["row"])
            self.listbox.activate(drag["row"])
        return None

    def _move_block(self, direction, persist=True):
        """
        Move every selected playlist row as a contiguous block by one
        position. `direction` is -1 for up and +1 for down.

        Multi-row selection is supported (shift-range and ctrl/cmd-click
        toggle both work, thanks to selectmode="extended"). The block
        can only move if it isn't already touching the corresponding
        edge of the playlist.
        """
        try:
            sel = sorted(self.listbox.curselection())
        except Exception:
            return
        if not sel:
            return

        n = len(self.playlist)
        if n <= 1:
            return

        if direction < 0:
            # Moving up: iterate top→bottom so we don't clobber ourselves.
            if sel[0] == 0:
                return
            for i in sel:
                j = i - 1
                self.playlist[i], self.playlist[j] = \
                    self.playlist[j], self.playlist[i]
        else:
            # Moving down: iterate bottom→top.
            if sel[-1] == n - 1:
                return
            for i in reversed(sel):
                j = i + 1
                self.playlist[i], self.playlist[j] = \
                    self.playlist[j], self.playlist[i]

        # Keep current_index pointing at the same file
        if self.current_index in sel:
            self.current_index += direction

        # Update only the rows that changed (keeps the scroll position, so
        # dragging rows with the mouse stays smooth), restore the selection.
        lo = sel[0] + min(direction, 0)
        hi = sel[-1] + max(direction, 0)
        for k in range(lo, hi + 1):
            self.listbox.delete(k)
            self.listbox.insert(k, self._format_pl_line(self.playlist[k]))

        new_sel = [i + direction for i in sel]
        self.listbox.selection_clear(0, "end")
        for i in new_sel:
            self.listbox.selection_set(i)
        # Keep the leading/trailing edge of the block in view.
        try:
            self.listbox.see(new_sel[0] if direction < 0 else new_sel[-1])
        except Exception:
            _log_swallowed()

        if persist:
            self._persist_settings()

    def _swap_items(self, i, j):
        """(Kept for potential external callers; move_up/down use _move_block.)"""
        if not (0 <= i < len(self.playlist) and 0 <= j < len(self.playlist)):
            return
        if i == j:
            return

        self.playlist[i], self.playlist[j] = self.playlist[j], self.playlist[i]

        self.listbox.delete(0, "end")
        for p in self.playlist:
            self.listbox.insert("end", self._format_pl_line(p))

        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(j)
        self.listbox.see(j)

        if self.current_index == i:
            self.current_index = j
        elif self.current_index == j:
            self.current_index = i

        self._persist_settings()

    # --- Background ------------------------------------------------------
    def _initial_bg(self):
        self._render_bg()
        self._draw_hero_overlay()

    def _on_hero_configure(self, event=None):
        w = event.width if event is not None else self.hero.winfo_width()
        h = event.height if event is not None else self.hero.winfo_height()
        if (w, h) == self._hero_size:
            return
        self._hero_size = (w, h)
        if self._hero_resize_job is not None:
            try:
                self.root.after_cancel(self._hero_resize_job)
            except Exception:
                _log_swallowed()
        self._hero_resize_job = self.root.after(60, self._render_bg)

    def _render_bg(self):
        """
        Render the hero background.

        The first frame is shown at once. For an animated GIF/WebP the
        remaining frames are decoded and scaled in a background thread,
        so a big animation no longer delays the start of the player; the
        animation begins as soon as they are ready. Frames become Tk
        images only when they are first shown. The animation only runs
        while a track is actually playing.
        """
        self._hero_resize_job = None

        # Always stop the previous animation before starting fresh.
        self._stop_bg_animation()
        self._bg_gen = getattr(self, "_bg_gen", 0) + 1
        gen = self._bg_gen

        try:
            w = max(self.hero.winfo_width(), 40)
            h = max(self.hero.winfo_height(), 40)
            path = find_background_file(self._bg_path)
            animated = False
            first = None
            if path:
                try:
                    first, animated = load_background_preview(path, w, h, self.palette)
                except Exception as e:
                    print(f"[XZN] Failed to load BG ({path}): {e}")
            if first is None:
                first = _make_gradient_bg(w, h, self.palette)
            elif not animated:
                print(f"[XZN] Loaded background: {path}")
            self._show_bg_photo(ImageTk.PhotoImage(first))
            if animated:
                threading.Thread(target=self._load_bg_frames_thread,
                                 args=(gen, path, w, h, self.palette), daemon=True).start()
                self.root.after(50, self._bg_check_frames, gen)
        except Exception as e:
            print(f"[XZN] _render_bg failed: {e}")

    def _show_bg_photo(self, photo):
        self._bg_photo = photo
        self.hero.delete("bg")
        self.hero.create_image(0, 0, image=photo, anchor="nw", tags="bg")
        self.hero.tag_lower("bg")
        self._draw_hero_overlay()

    def _load_bg_frames_thread(self, gen, path, w, h, palette):
        """Decode all frames off the UI thread (PIL work only, no Tk)."""
        try:
            res = _load_bg_file(path, w, h, palette,
                                cancelled=lambda: self._bg_gen != gen)
        except Exception as e:
            print(f"[XZN] Animated BG load failed ({path}): {e}")
            res = None
        self._bg_loaded = (gen, res)

    def _bg_check_frames(self, gen):
        """Wait for the frame thread, then start the animation."""
        if self._bg_gen != gen:
            return                            # a newer render took over
        loaded = getattr(self, "_bg_loaded", None)
        if not loaded or loaded[0] != gen:
            self.root.after(50, self._bg_check_frames, gen)
            return
        self._bg_loaded = None
        res = loaded[1]
        if not res or not res[2] or len(res[0]) < 2:
            return                            # keep showing the first frame
        frames, durations, _ = res
        self._bg_frames_pil = frames
        self._bg_frames_photo = [self._bg_photo] + [None] * (len(frames) - 1)
        self._bg_frame_durations = durations
        self._bg_frame_index = 0
        # Sync the paused flag with the player's current state so that
        # resizing or changing the background while a track is playing
        # keeps the animation running, and while paused keeps it frozen.
        try:
            is_playing = (self.player.state == "playing")
        except Exception:
            is_playing = False
        self._bg_anim_paused = not is_playing
        if not self._bg_anim_paused:
            self._schedule_next_bg_frame()

    def _bg_frame_photo(self, i):
        """Tk image of frame i, created the first time it is needed."""
        photo = self._bg_frames_photo[i]
        if photo is None:
            photo = ImageTk.PhotoImage(self._bg_frames_pil[i])
            self._bg_frames_photo[i] = photo
        return photo

    def _schedule_next_bg_frame(self):
        """Arm the timer for the next background animation frame."""
        if self._bg_anim_paused:
            return
        if not self._bg_frames_photo or not self._bg_frame_durations:
            return
        try:
            if not self.root.winfo_exists():
                return
        except Exception:
            return
        try:
            delay = self._bg_frame_durations[self._bg_frame_index]
            if delay <= 0:
                delay = 100
            # Clamp to a sane range so a broken GIF can't freeze/hog.
            delay = max(20, min(1000, int(delay)))
        except Exception:
            delay = 100
        try:
            self._bg_anim_job = self.root.after(delay, self._bg_anim_tick)
        except Exception:
            self._bg_anim_job = None

    def _bg_anim_tick(self):
        """Show the next frame of the animated background."""
        self._bg_anim_job = None
        if self._bg_anim_paused:
            return
        if not self._bg_frames_photo:
            return
        try:
            self._bg_frame_index = (
                self._bg_frame_index + 1
            ) % len(self._bg_frames_photo)
            self._bg_photo = self._bg_frame_photo(self._bg_frame_index)
            try:
                self.hero.itemconfigure("bg", image=self._bg_photo)
            except Exception:
                # Fallback: recreate the image item entirely.
                self.hero.delete("bg")
                self.hero.create_image(
                    0, 0, image=self._bg_photo, anchor="nw", tags="bg"
                )
                self.hero.tag_lower("bg")
        except Exception as e:
            print(f"[XZN] BG anim tick failed: {e}")
        finally:
            self._schedule_next_bg_frame()

    def _stop_bg_animation(self):
        """Cancel the animation timer and drop PhotoImage references.

        NOTE: this does NOT touch self._bg_anim_paused. That flag is
        driven by the player's state and represents the *intent*
        ("should the animation run right now?"), while this method only
        clears the *mechanics* (pending timer, cached frames).
        """
        if self._bg_anim_job is not None:
            try:
                self.root.after_cancel(self._bg_anim_job)
            except Exception:
                _log_swallowed()
            self._bg_anim_job = None
        self._bg_frames_photo = None
        self._bg_frames_pil = None
        self._bg_frame_durations = None
        self._bg_frame_index = 0

    def _pause_bg_animation(self):
        """Freeze the animation on its current frame."""
        self._bg_anim_paused = True
        if self._bg_anim_job is not None:
            try:
                self.root.after_cancel(self._bg_anim_job)
            except Exception:
                _log_swallowed()
            self._bg_anim_job = None

    def _resume_bg_animation(self):
        """Start (or continue) the animation if frames are loaded."""
        if not self._bg_frames_photo:
            # Not animated, or frames not loaded yet. The next call to
            # _render_bg() will sync with the player state anyway.
            self._bg_anim_paused = False
            return
        self._bg_anim_paused = False
        if self._bg_anim_job is None:
            self._schedule_next_bg_frame()

    def _draw_hero_overlay(self):
        c = self.hero
        try:
            if not c.winfo_exists():
                return
        except Exception:
            return
        c.delete("fg")
        self._draw_wordmark(c, 20, 22, ("Helvetica", 22, "bold"), "fg")

    def _draw_wordmark(self, c, x, y, font, tags):
        """The XZN wordmark: white with a dark outline, or dark with a
        light outline on light themes. Used by the hero and mini mode."""
        is_light_theme = luminance(self.palette["BG"]) > 0.5
        shadow = "#000000" if not is_light_theme else "#ffffff"
        main = "#ffffff" if not is_light_theme else "#1a1240"
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-2, 0), (2, 0), (0, -2), (0, 2)):
            c.create_text(x + dx, y + dy, text="XZN", font=font, fill=shadow, anchor="nw", tags=tags)
        c.create_text(x, y, text="XZN", font=font, fill=main, anchor="nw", tags=tags)

    # --- BG popup --------------------------------------------------------
    def _bg_menu(self):
        """
        Toggle the BG popup. If one is already open, close it.
        Otherwise open a fresh one.
        """
        if self._bg_popup is not None:
            try:
                self._bg_popup.close()
            except Exception:
                _log_swallowed()
            self._bg_popup = None
            return
        try:
            x = self.btn_bg.winfo_rootx()
            y = self.btn_bg.winfo_rooty() + self.btn_bg.winfo_height()
        except Exception:
            x = self.root.winfo_rootx() + 100
            y = self.root.winfo_rooty() + 100
        self._bg_popup = BgPopup(self, x, y)

    def _close_bg_popup(self):
        """
        Force-close the current BG popup if any.
        Clear the app-side reference *first* so nothing can leave a
        stale pointer behind, even if popup.close() raises.
        """
        popup = getattr(self, "_bg_popup", None)
        self._bg_popup = None
        if popup is not None:
            try:
                popup.close()
            except Exception:
                _log_swallowed()

    def remove_bg(self):
        self._stop_bg_animation()
        had_bg = bool(self._bg_path)
        self._bg_path = None
        self._bg_photo = None
        try:
            self.hero.delete("all")
        except Exception:
            _log_swallowed()
        self._render_bg()
        self._persist_settings()
        msg = "Background removed." if had_bg else "No background set."
        self.status_left.config(text=msg, fg=self.palette["GRAY"])

    # --- choosing files: XZN's own browser (system one with the system frame)
    def ask_file(self, mode, key, title, filetypes=None, multiple=False, preview=False,
                 defaultextension="", parent=None, initialdir=None):
        """mode "open" / "save" / "dir". Returns a path, a tuple of paths
        (multiple) or "" / () when cancelled, like tkinter's file dialogs.
        key: which folder to start in next time (remembered per key)."""
        dirs = getattr(self, "_dialog_dirs", None)
        if dirs is None:
            dirs = self._dialog_dirs = {}
        start = initialdir or dirs.get(key)
        if start and not os.path.isdir(start):
            start = None
        result = None
        if getattr(self, "_custom_frame", False):
            try:
                result = FileBrowser(self, mode, title, filetypes, start, multiple,
                                     defaultextension, preview=preview, parent=parent).show()
            except Exception as e:
                print(f"[XZN] XZN file browser failed, using the system one: {e}")
                traceback.print_exc()
                result = None
        if result is None:
            kw = {"title": title, "parent": parent or self.root}
            if start:
                kw["initialdir"] = start
            if mode == "dir":
                result = filedialog.askdirectory(**kw)
            elif mode == "save":
                result = filedialog.asksaveasfilename(defaultextension=defaultextension,
                                                      filetypes=filetypes or [], **kw)
            elif multiple:
                result = filedialog.askopenfilenames(filetypes=filetypes or [], **kw)
            else:
                result = filedialog.askopenfilename(filetypes=filetypes or [], **kw)
        first = result[0] if isinstance(result, (tuple, list)) and result else result
        if first and isinstance(first, str):
            dirs[key] = first if mode == "dir" else os.path.dirname(first)
            try:
                self._persist_settings()
            except Exception:
                _log_swallowed()
        return result

    def choose_bg(self):
        p = self.ask_file(
            "open", "background", "Choose background image",
            filetypes=[
                ("Images / animations",
                 "*.png *.jpg *.jpeg *.bmp *.gif *.webp"),
                ("All files", "*.*"),
            ], preview=True)
        if p:
            self._bg_path = p
            self._render_bg()
            self._persist_settings()
            self.status_left.config(
                text=f"Background: {os.path.basename(p)}",
                fg=self.palette["GRAY"])

    def _on_alpha_cmd(self, v):
        self._apply_alpha_to_windows()
        self._persist_settings()

    def _framed(self, win, title):
        self._own_frame(win, title)
        return win

    def _own_frame(self, win, title, resizable=False, grip_color=None):
        """Give a tool window XZN's own title row (when switched on)."""
        try:
            frame = OwnFrame(win, self.palette, title, resizable, grip_color)
            frame.enable(self._custom_frame)
            self._own_frames = [f for f in getattr(self, "_own_frames", [])
                                if f.win is not win and _alive(f.win)] + [frame]
            return frame
        except Exception as e:
            print(f"[XZN] Own window frame ({title}): {e}")
            return None

    def _toggle_window(self, attr, opener):
        """Open a tool window, or close it when it is already open
        (same behaviour as the VIDEO button). Prevents duplicates."""
        win = getattr(self, attr, None)
        try:
            if win is not None and win.winfo_exists():
                try:
                    if win in self._extra_alpha_windows:
                        self._extra_alpha_windows.remove(win)
                except Exception:
                    _log_swallowed()
                win.destroy()
                setattr(self, attr, None)
                return
        except Exception:
            _log_swallowed()
        setattr(self, attr, opener())
        self._apply_alpha_to_windows()

    def show_info(self):
        self._toggle_window("_info_win", lambda: self._framed(InfoWindow(self.root, self.palette, self).win, "INFO"))

    def _close_shortcuts(self, event=None):
        if self._help_win is not None and self._help_win.is_alive():
            self._help_win.close()
            self._help_win = None
            return "break"
        return None

    def toggle_shortcuts(self, event=None):
        """F1: open the key reference, or close it if it is open."""
        if self._help_win is not None and self._help_win.is_alive():
            self._help_win.close()
            self._help_win = None
        else:
            self._help_win = ShortcutsWindow(self.root, self)
            self._own_frame(self._help_win.win, "SHORTCUTS")
            self._apply_alpha_to_windows()
        return "break"

    def show_theme(self):
        self._toggle_window("_theme_win", lambda: self._framed(ThemeWindow(self.root, self).win, "COLOR SCHEME"))

    def show_cd(self):
        """CD button: open the CD window, or close it if it is open."""
        w = self._cd_win
        try:
            if w is not None and w.win.winfo_exists():
                if w.win.state() == "withdrawn":       # hidden while ripping
                    w.win.deiconify()
                    w.win.lift()
                else:
                    w.close()
                return
        except Exception:
            _log_swallowed()
        self._cd_win = CdWindow(self.root, self)
        self._own_frame(self._cd_win.win, "CD", resizable=True)
        self._apply_alpha_to_windows()

    def play_cd_tracks(self, items):
        """items: [(path, display_name, seconds, is_start)] from the CD
        window. Plays the CD from its own track list; nothing is added
        to the playlist (the tracks would be dead entries once the disc
        is out). Next / previous / shuffle / repeat work on the CD until
        something from the playlist is played again."""
        queue_, start = [], 0
        for path, name, secs, is_start in items:
            self._display_names[path] = name
            if secs > 0:
                self._track_durations[path] = secs
            if is_start:
                start = len(queue_)
            queue_.append(path)
        if not queue_:
            return
        self._cd_queue = queue_
        self._queue_kind = "cd"
        self.current_index = -1               # nothing in the playlist is playing
        self._refresh_selection()
        self._play_cd_pos(start)

    # --- Internet radio -------------------------------------------------
    def show_radio(self):
        """RADIO button: open the radio window, or close it if it is open."""
        w = self._radio_win
        if w is not None and w.is_alive():
            w.close()
            return
        self._radio_win = RadioWindow(self.root, self)
        self._own_frame(self._radio_win.win, "RADIO", resizable=True)
        self._apply_alpha_to_windows()

    def play_radio(self, i):
        """Play station i. Stations play outside the playlist; next and
        previous switch between them."""
        st = self._radio_stations
        if not (0 <= i < len(st)):
            return
        if getattr(self, "_queue_kind", None) not in ("files", "radio"):
            self._resume_before_files = self._resume_state()
        for s in st:
            self._display_names[s["url"]] = s["name"]
        self._cd_queue = [s["url"] for s in st]
        self._queue_kind = "radio"
        self.current_index = -1               # nothing in the playlist is playing
        self._refresh_selection()
        self._radio_retry = 0
        self._play_cd_pos(i)

    def radio_playing_index(self):
        if getattr(self, "_queue_kind", None) == "radio" and self._cd_queue is not None:
            return self._cd_pos
        return -1

    def radio_stations_changed(self):
        """Stations added / changed / removed in the RADIO window."""
        if self.radio_playing_index() >= 0:
            cur = self._cd_queue[self._cd_pos] if 0 <= self._cd_pos < len(self._cd_queue) else None
            self._cd_queue = [s["url"] for s in self._radio_stations]
            for s in self._radio_stations:
                self._display_names[s["url"]] = s["name"]
            self._cd_pos = self._cd_queue.index(cur) if cur in self._cd_queue else -1
            if self._cd_pos < 0:
                self._cd_queue = None
                self._queue_kind = None
        self._persist_settings()
        self._radio_sync()

    def _radio_sync(self):
        w = getattr(self, "_radio_win", None)
        if w is not None and w.is_alive():
            try:
                w.sync_now()
            except Exception:
                _log_swallowed()

    def _station_name(self):
        return self._display_names.get(self.player.current_path or "") or "Radio"

    def _on_live_meta(self, m):
        """A station is on air."""
        self._radio_retry = 0
        self._radio_connecting = False
        self.dur_lbl.config(text="LIVE")
        if self._queue_kind != "radio" and m.get("station"):
            self._display_names[self.player.current_path] = m["station"]
        self._on_stream_title(m.get("stream_title") or "")
        parts = ["LIVE", m.get("format") or "stream"]
        a = m.get("audio")
        if a:
            parts.append(f"{a[0]} {a[1]/1000:.1f}kHz")
        self.status_left.config(text=" · ".join(parts), fg=self.palette["GRAY"])

    def _on_stream_title(self, title):
        """The station sent the song now playing."""
        self._radio_title = title or ""
        station = self._station_name()
        self.player.title_text = f"{station} — {title}" if title else station
        self._media_update(title=title or station, artist=station if title else "")
        self._radio_sync()

    def _on_radio_error(self, msg):
        text = str(msg).replace("Could not open file:\n", "").strip()
        self.status_left.config(text=f"Station not reachable: {text}", fg=self.palette["ERR"])
        self._radio_title = ""
        self._radio_connecting = False
        self._radio_sync()

    def _radio_reconnect(self):
        """The stream stopped by itself (connection lost): try again."""
        if self._radio_retry >= 5:
            self.status_left.config(text="Station lost. Press ▶ to try again.",
                                    fg=self.palette["ERR"])
            return
        self._radio_retry += 1
        pos = self._cd_pos
        self.status_left.config(text=f"Connection lost, reconnecting ({self._radio_retry}/5) …",
                                fg=self.palette["GRAY"])

        def again():
            if self._queue_kind == "radio" and self._cd_pos == pos and self.player.state == "idle":
                self._play_cd_pos(pos)
        self.root.after(2000 * self._radio_retry, again)

    def _play_cd_pos(self, i):
        if self._cd_queue is None or not (0 <= i < len(self._cd_queue)):
            return
        self._cd_pos = i
        self._resume_pos = 0.0
        path = self._cd_queue[i]
        if getattr(self, "_queue_kind", None) == "radio":
            self._radio_title = ""
            self._radio_connecting = True
            self.root.after(0, self._radio_sync)
        self.player.open_file(path)
        name = self._display_names.get(path) or (
            "CD track" if getattr(self, "_queue_kind", "cd") == "cd" else os.path.basename(path))
        self.status_left.config(text=f"Opening {name} …",
                                fg=self.palette["GRAY"])

    def _active(self):
        """(tracks, index) being played: the CD's track list or the playlist."""
        if self._cd_queue is not None:
            return self._cd_queue, self._cd_pos
        return self.playlist, self.current_index

    def _play_at(self, i):
        if self._cd_queue is not None:
            self._play_cd_pos(i)
        else:
            self.play_index(i)

    def stop_cd_playback(self, drive):
        """Stop playback if it is reading from the given CD drive."""
        cur = self.player.current_path or ""
        if self.player.state != "idle" and (cur.startswith(f"{CDDA_PREFIX}{drive.id}/")
                                             or cur.startswith(drive.id + os.sep)):
            self.stop_play()

    def show_equalizer(self):
        """EQ button / E key: open the equalizer, or close it if open."""
        try:
            if self._eq_win is not None and self._eq_win.win.winfo_exists():
                self._eq_win.win.destroy()
                self._eq_win = None
                return
        except Exception:
            _log_swallowed()
        self._eq_win = EqualizerWindow(self.root, self)
        self._own_frame(self._eq_win.win, "EQUALIZER")
        self._apply_alpha_to_windows()

    # --- Playlist --------------------------------------------------------
    def _update_pl_count(self):
        n = len(self.playlist)
        self.pl_count.config(text=f"{n} item{'s' if n != 1 else ''}")

    def _refresh_selection(self):
        self.listbox.selection_clear(0, "end")
        if 0 <= self.current_index < len(self.playlist):
            self.listbox.selection_set(self.current_index)
            self.listbox.see(self.current_index)

    def add_files_dialog(self):
        exts = " ".join(f"*{e}" for e in sorted(MEDIA_EXTS))
        pl_exts = " ".join(f"*{e}" for e in sorted(PLAYLIST_EXTS))
        paths = self.ask_file(
            "open", "media", "Add files", multiple=True,
            filetypes=[
                ("Media files", exts),
                ("Playlists (M3U / PLS / XSPF)", pl_exts),
                ("All files", "*.*"),
            ])
        if not paths:
            return

        media = []
        playlists = []
        for p in paths:
            if is_playlist_file(p):
                playlists.append(p)
            elif is_media_file(p):
                media.append(p)

        if media:
            self.add_paths(media)

        total_from_pl = 0
        missing_total = 0
        for pl in playlists:
            entries, missing = read_m3u(pl)
            if entries:
                self.add_paths(entries)
                total_from_pl += len(entries)
            missing_total += missing

        if playlists and total_from_pl == 0 and missing_total == 0:
            self.status_left.config(
                text="Playlist(s) contained no usable entries.",
                fg=self.palette["GRAY"])
        elif playlists:
            msg = f"Imported {total_from_pl} track(s) from {len(playlists)} playlist(s)."
            if missing_total:
                msg += f" {missing_total} path(s) missing."
            self.status_left.config(text=msg, fg=self.palette["GRAY"])

    def add_folder_dialog(self):
        d = self.ask_file("dir", "media", "Add folder")
        if not d:
            return
        found = []
        for root, _dirs, files in os.walk(d):
            for f in sorted(files):
                p = os.path.join(root, f)
                if is_media_file(p):
                    found.append(p)
        self.add_paths(found)

    @staticmethod
    def _expand_paths(paths):
        """Media files from the given paths (playlists are read)."""
        expanded = []
        for p in paths:
            ap = os.path.abspath(p)
            if is_playlist_file(ap):
                entries, _missing = read_m3u(ap)
                expanded.extend(entries)
            else:
                expanded.append(ap)
        return [p for p in expanded if is_media_file(p) and os.path.isfile(p)]

    def open_files(self, paths):
        """Files opened from the file manager (double-click, "Open with
        XZN") or passed on the command line: they are played right away
        but NOT added to the playlist, like a CD. Next / previous work
        on them until something from the playlist is played again.
        A single file that is already in the playlist plays from there."""
        files = self._expand_paths(paths)
        if not files:
            return
        if len(files) == 1:
            index = {os.path.normcase(p): i for i, p in enumerate(self.playlist)}
            i = index.get(os.path.normcase(files[0]))
            if i is not None:
                self.play_index(i)
                try:
                    self.listbox.see(i)
                except Exception:
                    _log_swallowed()
                return
        if getattr(self, "_queue_kind", None) != "files":
            # keep "continue where I left off" pointing at the playlist
            self._resume_before_files = self._resume_state()
        self._cd_queue = list(files)
        self._queue_kind = "files"
        self.current_index = -1               # nothing in the playlist is playing
        self._refresh_selection()
        self._play_cd_pos(0)

    def queue_files(self, paths):
        """More files opened from outside while some already play (several
        files opened at once): they join the list, the playlist stays."""
        files = self._expand_paths(paths)
        if not files:
            return
        if getattr(self, "_queue_kind", None) == "files" and self._cd_queue is not None:
            known = {os.path.normcase(p) for p in self._cd_queue}
            self._cd_queue.extend(p for p in files if os.path.normcase(p) not in known)
        else:
            self.open_files(files)

    def _bring_to_front(self):
        try:
            if self.root.state() in ("iconic", "withdrawn"):
                self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(300, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
        except Exception:
            _log_swallowed()

    def attach_instance_server(self, server):
        """Take files from XZN started a second time (see InstanceServer)."""
        self._instance_server = server
        self._last_remote_open = 0.0
        if server is not None:
            self.root.after(250, self._poll_instance_server)

    def _poll_instance_server(self):
        try:
            files = self._instance_server.take()
            if files is not None:
                self._bring_to_front()
                if files:
                    now = time.monotonic()
                    if now - self._last_remote_open < 1.5:
                        # several files opened at once start one XZN each:
                        # play the first, queue the rest
                        self.queue_files(files)
                    else:
                        self.open_files(files)
                    self._last_remote_open = now
        except Exception:
            _log_swallowed()
        self.root.after(250, self._poll_instance_server)

    def add_paths(self, paths):
        expanded = self._expand_paths(paths)

        added = 0
        for p in expanded:
            if p not in self.playlist:
                self.playlist.append(p)
                self.listbox.insert("end", self._format_pl_line(p))
                added += 1
        self._update_pl_count()
        if added:
            self._persist_settings()
            # Kick off a background probe so the durations appear
            # shortly after the rows do.
            self._probe_durations_async(self.playlist)
        if added and self.current_index < 0:
            self.play_index(0)

    def play_index(self, i, start_pos=0.0):
        if not (0 <= i < len(self.playlist)):
            return
        self._cd_queue = None                 # back from the CD to the playlist
        self._queue_kind = None
        self.current_index = i
        self._resume_pos = 0.0
        path = self.playlist[i]
        self._refresh_selection()
        self.player.open_file(path, start_pos)
        self.status_left.config(text=f"Opening {os.path.basename(path)} …", fg=self.palette["GRAY"])

    def _play_selected(self):
        sel = self.listbox.curselection()
        if sel:
            self.play_index(sel[0])

    def remove_selected(self):
        sel = self.listbox.curselection()
        if not sel:
            return

        # Did we remove the file that's currently playing?
        playing_removed = self.current_index in sel

        for i in sorted(sel, reverse=True):
            del self.playlist[i]
            self.listbox.delete(i)
            if i < self.current_index:
                self.current_index -= 1
            elif i == self.current_index:
                self.current_index = -1

        # If the playing track was among the removed rows, stop playback
        # so the player isn't left in a weird "playing but not in the
        # playlist" state.
        if playing_removed:
            try:
                self.player.stop()
            except Exception:
                _log_swallowed()

        self._update_pl_count()
        self._persist_settings()

    def clear_playlist(self):
        self.playlist.clear()
        self.listbox.delete(0, "end")
        self.current_index = -1
        self.player.stop()
        self._update_pl_count()
        self._persist_settings()

    # --- Playlist import / export ---------------------------------------
    def export_playlist_m3u(self):
        if not self.playlist:
            self.status_left.config(text="Nothing to export — playlist is empty.",
                                    fg=self.palette["GRAY"])
            return
        p = self.ask_file(
            "save", "playlist", "Export playlist",
            defaultextension=".m3u",
            filetypes=[("M3U playlist", "*.m3u"), ("All files", "*.*")])
        if not p:
            return
        try:
            write_m3u(p, self.playlist)
            self.status_left.config(
                text=f"Exported {len(self.playlist)} track(s) → {os.path.basename(p)}",
                fg=self.palette["GRAY"])
        except Exception as e:
            print(f"[XZN] M3U export failed: {e}")
            self.status_left.config(text=f"Export failed: {e}", fg=self.palette["ERR"])

    def import_playlist(self):
        pl_exts = " ".join(f"*{e}" for e in sorted(PLAYLIST_EXTS))
        paths = self.ask_file(
            "open", "playlist", "Import playlist", multiple=True,
            filetypes=[
                ("Playlists (M3U / PLS / XSPF)", pl_exts),
                ("All files", "*.*"),
            ])
        if not paths:
            return

        total_added = 0
        total_missing = 0
        for pl in paths:
            entries, missing = read_m3u(pl)
            total_missing += missing
            if entries:
                before = len(self.playlist)
                self.add_paths(entries)
                total_added += len(self.playlist) - before

        if total_added == 0 and total_missing == 0:
            self.status_left.config(
                text="Import: no usable tracks found in selected playlist(s).",
                fg=self.palette["GRAY"])
        else:
            msg = f"Imported {total_added} track(s) from {len(paths)} playlist(s)."
            if total_missing:
                msg += f" {total_missing} path(s) missing."
            self.status_left.config(text=msg, fg=self.palette["GRAY"])

    # --- Playback control ------------------------------------------------
    def toggle_play(self):
        p = self.player
        if p.state == "playing" and self._queue_kind == "radio":
            self.stop_play()                  # live radio: play again = back to live
        elif p.state == "playing":
            p.pause()
        elif p.state == "paused":
            p.resume()
        elif self._cd_queue is not None:
            self._play_cd_pos(self._cd_pos)
        elif 0 <= self.current_index < len(self.playlist):
            self.play_index(self.current_index, self._resume_pos)

    def stop_play(self):
        self.player.stop()
        self._radio_connecting = False
        self._radio_title = ""
        if getattr(self, "_radio_win", None) is not None:
            self.root.after(50, self._radio_sync)
        self.state_lbl.config(text="■")
        self._set_icon(self.btn_play, "play")
        self.cur_lbl.config(text="00:00")
        self.seek.set(0)
        try:
            if self._video_win is not None and self._video_win.is_alive():
                self._video_win.hide()
        except Exception:
            _log_swallowed()

    # --- Gapless / resume --------------------------------------------------
    def _provide_next(self):
        """
        Called from the player thread shortly before the current track
        ends. Returns the path of the track to append without a gap, or
        None to end playback normally. Only reads app state; the actual
        switch is reported back through the "advanced" event.
        """
        try:
            if getattr(self, "_queue_kind", None) == "radio":
                return None                   # a station never runs into the next one
            tracks, cur = self._active()
            if not tracks:
                return None
            if self.repeat_mode == 1 and 0 <= cur < len(tracks):
                i = cur
            else:
                i = self._step_index(len(tracks), cur, 1)
            if i is None or not (0 <= i < len(tracks)):
                self._queued_next = None
                return None
            self._queued_next = i
            return tracks[i]
        except Exception as e:
            print(f"[XZN] _provide_next failed: {e}")
            return None

    def _on_advanced(self, path):
        """The player moved on to the next track without a gap."""
        tracks, _cur = self._active()
        i = self._queued_next
        if not (i is not None and 0 <= i < len(tracks) and tracks[i] == path):
            i = tracks.index(path) if path in tracks else -1
        self._queued_next = None
        if self._cd_queue is not None:
            self._cd_pos = i
            return
        self.current_index = i
        self._refresh_selection()

    def _resume_state(self):
        """What to save so the next start can continue here."""
        p = self.player
        if getattr(self, "_queue_kind", None) in ("files", "radio") and self._cd_queue is not None:
            return getattr(self, "_resume_before_files", None)   # files from outside: not kept
        if self._cd_queue is not None or is_cdda(p.current_path or ""):
            return None                       # a CD may be gone next time
        if p.state in ("playing", "paused") and p.current_path:
            return {"path": p.current_path, "pos": round(float(p.position()), 1)}
        if 0 <= self.current_index < len(self.playlist):
            return {"path": self.playlist[self.current_index],
                    "pos": round(float(self._resume_pos), 1)}
        return None

    def _restore_resume_point(self):
        """Select last session's track; ▶ continues at the saved position."""
        res = self._saved_resume
        if not res or res.get("path") not in self.playlist:
            return
        i = self.playlist.index(res["path"])
        pos = float(res.get("pos") or 0.0)
        dur = self._track_durations.get(res["path"]) or 0.0
        if pos < 3.0 or (dur and pos > dur - 3.0):
            pos = 0.0
        self.current_index = i
        self._resume_pos = pos
        self._refresh_selection()
        name = self._display_names.get(res["path"]) or os.path.basename(res["path"])
        self.player.title_text = name
        if dur:
            self.dur_lbl.config(text=fmt_time(dur))
        if pos > 0:
            self.status_left.config(
                text=f"Press ▶ to continue \"{name}\" at {fmt_time(pos)}.",
                fg=self.palette["GRAY"])

    def _step_index(self, n, cur, step):
        """Next (step=1) or previous (step=-1) position in a list of n
        tracks, following shuffle and repeat-all. None = no more."""
        if n == 0:
            return None
        if cur < 0:
            return 0 if step > 0 else None
        if self.shuffle and n > 1:
            while True:
                j = random.randrange(n)
                if j != cur:
                    return j
        j = cur + step
        if not (0 <= j < n):
            return (j % n) if self.repeat_mode == 2 else None
        return j

    def _next_index(self):
        return self._step_index(len(self.playlist), self.current_index, 1)

    def _prev_index(self):
        return self._step_index(len(self.playlist), self.current_index, -1)

    def _radio_step(self, step):
        """Radio: next / previous station, round and round."""
        n = len(self._cd_queue or [])
        if n:
            self._play_at((max(self._cd_pos, 0) + step) % n if self._cd_pos >= 0 else 0)

    def next_track(self):
        if self.radio_playing_index() >= 0:
            self._radio_step(1)
            return
        tracks, cur = self._active()
        i = self._step_index(len(tracks), cur, 1)
        if i is not None:
            self._play_at(i)

    def prev_track(self):
        if self.radio_playing_index() >= 0:
            self._radio_step(-1)
            return
        p = self.player
        if p.position() > 4 and p.current_path:
            p.seek(0)
            return
        tracks, cur = self._active()
        i = self._step_index(len(tracks), cur, -1)
        if i is not None:
            self._play_at(i)

    def seek_by(self, dt):
        p = self.player
        if p.state in ("playing", "paused") and p.duration > 0:
            p.seek(p.position() + dt)

    def nudge_volume(self, dv):
        # Clamp before calling set_volume so the player never receives
        # an out-of-range float (matches the value the slider shows).
        v = max(0, min(100, int(self.vol_scale.get()) + dv))
        self.vol_scale.set(v)
        self.player.set_volume(v / 100.0)

    def toggle_mute(self):
        m = not self.player._mute
        self.player.set_mute(m)
        self._set_icon(self.btn_mute, "mute" if m else "volume", m)

    def toggle_shuffle(self):
        self.shuffle = not self.shuffle
        self._set_icon(self.btn_shuf, "shuffle", self.shuffle)

    def cycle_repeat(self):
        self.repeat_mode = (self.repeat_mode + 1) % 3
        label = {0: "REP:OFF", 1: "REP:ONE", 2: "REP:ALL"}[self.repeat_mode]
        on = self.repeat_mode != 0
        self.btn_rep.config(text=label, fg=self.palette["ACCENT"] if on else self.palette["WHITE"])
        style_button(self.btn_rep, self.palette, active=on)

    def _toggle_video_window(self):
        try:
            if self._video_win is None or not self._video_win.is_alive():
                self._video_win = VideoWindow(self.root, self)
                self._video_win.frame = self._own_frame(self._video_win.win, "VIDEO", True, "#0a0812")
                self._video_win.apply_palette(self.palette)
            if self._video_win.win.state() == "normal":
                self._video_user_hidden = True
                self._video_win.hide()
            else:
                self._video_user_hidden = False
                self._video_win.show()
                # Make sure we show the idle card when there's no video
                # to draw yet (e.g. audio-only track).
                try:
                    if not self.player.has_video:
                        self._video_win.show_placeholder(
                            "", self.player.title_text or ""
                        )
                except Exception:
                    _log_swallowed()
            self._apply_alpha_to_windows()
        except Exception as e:
            print(f"[XZN] _toggle_video_window failed: {e}")

    def _toggle_video_fullscreen(self):
        try:
            if self._video_win is None or not self._video_win.is_alive():
                self._video_win = VideoWindow(self.root, self)
                self._video_win.frame = self._own_frame(self._video_win.win, "VIDEO", True, "#0a0812")
                self._video_win.apply_palette(self.palette)
            self._video_user_hidden = False
            self._video_win.show()
            self._video_win.toggle_fullscreen()
            self._apply_alpha_to_windows()
        except Exception as e:
            print(f"[XZN] _toggle_video_fullscreen failed: {e}")

    def _on_seek_cmd(self, v):
        # Also show the scrubbed time while a mouse-wheel seek burst is
        # in progress (not just during a drag).
        if self._seek_dragging or self._seek_wheel_active:
            dur = self.player.duration or 0.0
            self.cur_lbl.config(text=fmt_time(dur * float(v) / 1000.0))

    def _on_seek_release(self, e=None):
        self._seek_dragging = False
        p = self.player
        if p.state in ("playing", "paused") and p.duration > 0:
            p.seek(p.duration * float(self.seek.get()) / 1000.0)

    # --- Mouse-wheel seek on the timeline --------------------------------
    def _on_seek_wheel(self, event):
        """
        Mouse-wheel scrolling on the seek slider jumps 5 seconds per
        notch. A short timer (`_seek_wheel_timer`) keeps
        `_seek_wheel_active` true during rapid bursts, so `_tick_mid`
        doesn't immediately overwrite the slider with the real playback
        position between wheel events.
        """
        p = self.player
        if p.state not in ("playing", "paused") or p.duration <= 0:
            return "break"

        # Linux uses Button-4/5, Windows/macOS use event.delta
        if getattr(event, "num", None) == 4:
            delta = +1
        elif getattr(event, "num", None) == 5:
            delta = -1
        else:
            delta = +1 if getattr(event, "delta", 0) > 0 else -1

        # The seek Scale runs 0..1000 (permille of duration).
        # Convert our 5-second step into permille for the current track.
        step_permille = 5000.0 / p.duration

        try:
            current = float(self.seek.get())
        except Exception:
            return "break"

        new_val = max(0.0, min(1000.0, current + delta * step_permille))
        if new_val == current:
            return "break"

        self._seek_wheel_active = True
        try:
            # Scale.set() fires _on_seek_cmd (updates the time label).
            self.seek.set(new_val)
        except Exception:
            self._seek_wheel_active = False
            return "break"

        p.seek(p.duration * new_val / 1000.0)

        # Debounce: keep _seek_wheel_active true for a short moment so
        # rapid wheel events accumulate without _tick_mid fighting back.
        if self._seek_wheel_timer is not None:
            try:
                self.root.after_cancel(self._seek_wheel_timer)
            except Exception:
                _log_swallowed()
        self._seek_wheel_timer = self.root.after(250, self._reset_seek_wheel_state)

        return "break"

    def _reset_seek_wheel_state(self):
        self._seek_wheel_active = False
        self._seek_wheel_timer = None

    def _save_levels_soon(self):
        """Remember volume / balance shortly after the slider stops, so
        they survive even a crash (and dragging doesn't save each step)."""
        try:
            if self._level_save_job is not None:
                self.root.after_cancel(self._level_save_job)
            self._level_save_job = self.root.after(1000, self._save_levels_now)
        except Exception:
            _log_swallowed()

    def _save_levels_now(self):
        self._level_save_job = None
        self._persist_settings()

    def _on_vol_cmd(self, v):
        self.player.set_volume(float(v) / 100.0)
        self._save_levels_soon()
        # Keep the big and the mini volume slider showing the same value.
        try:
            iv = int(round(float(v)))
            osd_vol = None
            vw = getattr(self, "_video_win", None)
            if vw is not None and getattr(vw, "_osd", None) is not None:
                osd_vol = vw._osd_vol
            for sc in (getattr(self, "vol_scale", None), getattr(self, "mini_vol_scale", None),
                       osd_vol):
                if sc is not None and int(round(float(sc.get()))) != iv:
                    sc.set(iv)
        except Exception:
            _log_swallowed()

    def _on_bal_cmd(self, v):
        self.player.set_balance((float(v) - 50.0) / 50.0)
        self._save_levels_soon()

    # --- Event loop ------------------------------------------------------
    def _poll_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "meta":
                    self._on_meta(payload)
                elif kind == "state":
                    self._on_state(payload)
                elif kind == "ended":
                    self._on_ended()
                elif kind == "advanced":
                    self._on_advanced(payload)
                elif kind == "mediakey":
                    self._on_media_key(payload)
                elif kind == "stream_title":
                    self._on_stream_title(payload)
                elif kind == "error":
                    if self._queue_kind == "radio":
                        self._on_radio_error(payload)
                    else:
                        self.status_left.config(text=f"Error: {payload}", fg=self.palette["ERR"])
        except queue.Empty:
            pass

    def _marquee_text(self):
        base = self.player.title_text or "XZN — ready"
        if self._cd_queue is not None:
            if getattr(self, "_queue_kind", "cd") == "radio":
                return f"[RADIO] {base}"
            if getattr(self, "_queue_kind", "cd") == "files":
                n = len(self._cd_queue)
                return f"[{self._cd_pos + 1}/{n}] {base}" if n > 1 else base
            return f"[CD {self._cd_pos + 1}/{len(self._cd_queue)}] {base}"
        if 0 <= self.current_index < len(self.playlist) and len(self.playlist) > 1:
            base = f"[{self.current_index + 1}/{len(self.playlist)}] {base}"
        return base

    def _on_meta(self, m):
        p = self.palette
        dur = m.get("duration") or 0.0
        cur_path = self.player.current_path
        self._media_update(
            title=m.get("title") or (self._display_names.get(cur_path)
                                     or os.path.basename(cur_path or "")),
            artist=m.get("artist") or "", length=dur, new_track=True)
        self.dur_lbl.config(text=fmt_time(dur))
        title = m.get("title")
        artist = m.get("artist")

        # Update the playlist row: display name from tags, plus the
        # real duration from the container metadata (which is more
        # precise than our background probe).
        if 0 <= self.current_index < len(self.playlist):
            path = self.playlist[self.current_index]
            updated = False
            if title and artist:
                self.player.title_text = f"{artist} — {title}"
                self._display_names[path] = f"{artist} - {title}"
                updated = True
            elif title:
                self.player.title_text = title
                self._display_names[path] = title
                updated = True
            if dur and dur > 0:
                self._track_durations[path] = dur
                updated = True
            if updated:
                try:
                    self.listbox.delete(self.current_index)
                    self.listbox.insert(self.current_index, self._format_pl_line(path))
                    self.listbox.selection_set(self.current_index)
                except Exception:
                    _log_swallowed()

        parts = [m.get("format") or "media"]
        v, a = m.get("video"), m.get("audio")
        if v:
            fps = f" @ {v[3]:g}fps" if v[3] else ""
            parts.append(f"{v[0]} {v[1]}x{v[2]}{fps}")
        if a:
            ch = "stereo" if a[2] == 2 else f"{a[2]}ch"
            parts.append(f"{a[0]} {a[1]/1000:.1f}kHz {ch}")
        self.status_left.config(text=" · ".join(parts), fg=p["GRAY"])

        if m.get("live"):
            self._on_live_meta(m)
        else:
            self._radio_sync()                # back from the radio: window shows it

        if v is not None and self._video_win is not None:
            if not self._video_win.is_alive():
                self._video_win = VideoWindow(self.root, self)
                self._video_win.frame = self._own_frame(self._video_win.win, "VIDEO", True, "#0a0812")
                self._video_win.apply_palette(self.palette)
            try:
                minimized = self._video_win.win.state() == "iconic"
            except Exception:
                minimized = False
            if self._video_user_hidden or minimized:
                # The user put the video away: keep listening without it.
                return
            try:
                self._video_win.fit_to_video(v[1], v[2])
            except Exception as e:
                print(f"[XZN] fit_to_video failed: {e}")
            self._video_win.show()
            # Show the idle card with the track title while we wait for
            # the first real video frame (or forever, for audio-only).
            try:
                self._video_win.show_placeholder(
                    "", self.player.title_text or ""
                )
            except Exception:
                _log_swallowed()
            self._apply_alpha_to_windows()

    def _on_state(self, s):
        self._media_update(status={"playing": "Playing", "paused": "Paused"}.get(s, "Stopped"))
        glyph = {"playing": "▶", "paused": "II"}.get(s, "■")
        self.state_lbl.config(text=glyph)
        self._set_icon(self.btn_play, "pause" if s == "playing" else "play")

        # Tie the animated background to the playback state:
        #   playing   → animate
        #   paused    → freeze on current frame
        #   idle/stop → freeze on current frame
        try:
            if s == "playing":
                self._resume_bg_animation()
            else:
                self._pause_bg_animation()
        except Exception as e:
            print(f"[XZN] BG state sync failed: {e}")

        if s == "idle":
            self.cur_lbl.config(text="00:00")
            self.seek.set(0)
            try:
                # A minimized video window stays minimized (instead of being
                # withdrawn and popping up again with the next video).
                if self._video_win is not None and self._video_win.is_alive() \
                        and self._video_win.win.state() != "iconic":
                    self._video_win.hide()
            except Exception:
                _log_swallowed()

    def _on_ended(self):
        if self._queue_kind == "radio" and self._cd_queue is not None:
            self._radio_reconnect()
            return
        tracks, cur = self._active()
        if self.repeat_mode == 1 and cur >= 0:
            self._play_at(cur)
            return
        i = self._step_index(len(tracks), cur, 1)
        if i is not None:
            self._play_at(i)
        else:
            kind = getattr(self, "_queue_kind", None) if self._cd_queue is not None else None
            end = {"cd": "End of CD.", "files": "Done."}.get(kind, "End of playlist.")
            self.status_left.config(text=end, fg=self.palette["GRAY"])

    # --- Media keys ------------------------------------------------------
    def _start_media_keys(self):
        try:
            if IS_WINDOWS and ctypes is not None:
                self._media_keys = WindowsMediaKeys(self.events)
            elif sys.platform.startswith("linux") and MprisMediaKeys.available():
                self._media_keys = MprisMediaKeys(self.events, self.player.position)
            else:
                print("[XZN] Media keys not available on this system")
                return
            self._media_keys.start()
        except Exception as e:
            print(f"[XZN] Media keys setup failed: {e}")
            self._media_keys = None

    def _media_update(self, **kw):
        if self._media_keys is not None:
            try:
                self._media_keys.update(**kw)
            except Exception:
                _log_swallowed()

    def _on_media_key(self, action):
        state = self.player.state
        if action == "playpause":
            self.toggle_play()
        elif action == "play":
            if state != "playing":
                self.toggle_play()
        elif action == "pause":
            if state == "playing":
                self.player.pause()
        elif action == "stop":
            self.stop_play()
        elif action == "next":
            self.next_track()
        elif action == "prev":
            self.prev_track()

    def _tick_fast(self):
        try:
            self._update_video()
            self._update_analyzer()
        except Exception as e:
            print(f"[XZN] tick_fast error: {e}")
            traceback.print_exc()
        self.root.after(16, self._tick_fast)

    def _tick_mid(self):
        try:
            s = self._marquee_text() + "      "
            n = max(len(s), 1)
            self._marquee_offset = (self._marquee_offset + 1) % n
            out = "".join(s[(self._marquee_offset + i) % n] for i in range(46))
            self.marquee.config(text=out.rstrip())
            p = self.player
            pos = p.position()
            dur = p.duration or 0.0
            if p.state == "idle" and self._resume_pos > 0 \
                    and 0 <= self.current_index < len(self.playlist):
                # Not started yet: show where ▶ will continue.
                pos = self._resume_pos
                dur = self._track_durations.get(self.playlist[self.current_index]) or 0.0
            # Don't fight the slider while the user is dragging it or
            # while a mouse-wheel seek burst is still active.
            if not self._seek_dragging and not self._seek_wheel_active:
                self.cur_lbl.config(text=fmt_time(pos))
                self.seek.set(int(1000 * (pos / dur)) if dur > 0 else 0)
            self._poll_events()
            vw = self._video_win
            if vw is not None and vw._osd_visible:
                vw.refresh_osd()
        except Exception as e:
            print(f"[XZN] tick_mid error: {e}")
            traceback.print_exc()
        self.root.after(100, self._tick_mid)

    def _update_video(self):
        p = self.player
        if p.state not in ("playing", "paused") or not p.has_video:
            return
        visible = False
        try:
            visible = (self._video_win is not None and self._video_win.is_alive()
                       and self._video_win.win.state() == "normal")
        except Exception:
            visible = False

        now = p.position()
        if not visible:
            # Window closed, minimized or still opening: keep the frame
            # buffer flowing (drop what is due) instead of discarding
            # everything. The upcoming frames stay ready, so the picture
            # appears the moment the window is (re)opened, and the
            # decoder never stalls the audio.
            p.vbuf.pop_due(now)
            return

        buf_size = p.vbuf.size()
        item = p.vbuf.pop_due(now + 0.050) if buf_size >= 3 else p.vbuf.pop_due(now)

        if item is None:
            return
        ft, img = item
        try:
            self._frame_counter += 1
            self._video_win.update_frame(img, self._frame_counter)
        except Exception as e:
            print(f"[XZN] _update_video error: {e}")

    def _next_viz(self, event=None):
        """Click on the visualizer: switch to the next style (saved)."""
        self._viz_style = (self._viz_style + 1) % len(ANALYZER_STYLES)
        self._viz_peaks[:] = 0
        self._viz_label_until = time.monotonic() + 1.2
        self._persist_settings()

    def _update_analyzer(self):
        p = self.player
        with p.spec_lock:
            buf = p.spec_buf.copy()
            pos = p.spec_pos
        n = len(buf)
        m = min(4096, n)
        start = (pos - m) % n
        if start + m <= n:
            seg = buf[start:start + m]
        else:
            seg = np.concatenate([buf[start:], buf[:(start + m) % n]])
        c = self.anal
        pal = self.palette
        style = ANALYZER_STYLES[self._viz_style % len(ANALYZER_STYLES)]
        playing = p.state == "playing" and len(seg)
        h = np.zeros(ANALYZER_BARS, dtype=np.float32)
        if playing and style != "Wave":
            try:
                spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
                freqs = np.fft.rfftfreq(len(seg), 1 / SAMPLE_RATE)
                overall = float(spec.max()) + 1e-9
                self._auto_gain = max(overall, self._auto_gain * 0.95)
                edges = np.geomspace(40, 16000, ANALYZER_BARS + 1)
                for i in range(ANALYZER_BARS):
                    band = spec[(freqs >= edges[i]) & (freqs < edges[i + 1])]
                    v = float(band.max()) if len(band) else 0.0
                    h[i] = min(1.0, (v / self._auto_gain) ** 0.8)
            except Exception:
                _log_swallowed()
        c.delete("all")
        try:
            w = max(c.winfo_width(), 10)
        except Exception:
            w = VIDEO_W
        hh = 44
        bw = max(1, w // ANALYZER_BARS)
        hi, lo = pal["ACCENT"], pal["ACCENT_LO"]

        if style == "Bars":
            for i in range(ANALYZER_BARS):
                hpx = max(1, int(h[i] * (hh - 4)))
                x0 = i * bw + 1
                c.create_rectangle(x0, hh - 2 - hpx, x0 + bw - 3, hh - 2,
                                   fill=hi if h[i] > 0.5 else lo, width=0)

        elif style == "LED":
            # retro VU meter: stacked segments, the top ones light up brighter
            seg_h, gap = 4, 1
            rows = (hh - 4) // (seg_h + gap)
            for i in range(ANALYZER_BARS):
                lit = int(round(h[i] * rows))
                x0 = i * bw + 1
                for r in range(max(1, lit)):
                    y1 = hh - 2 - r * (seg_h + gap)
                    c.create_rectangle(x0, y1 - seg_h, x0 + bw - 3, y1,
                                       fill=hi if r >= rows * 0.6 else lo, width=0)

        elif style == "Mirror":
            mid = hh / 2
            for i in range(ANALYZER_BARS):
                half = max(1, int(h[i] * (mid - 2)))
                x0 = i * bw + 1
                c.create_rectangle(x0, mid - half, x0 + bw - 3, mid + half,
                                   fill=hi if h[i] > 0.5 else lo, width=0)

        elif style == "Peaks":
            # bars with caps that hold the peak and slowly fall back
            self._viz_peaks = np.maximum(h, self._viz_peaks - 0.015)
            for i in range(ANALYZER_BARS):
                hpx = max(1, int(h[i] * (hh - 6)))
                x0 = i * bw + 1
                c.create_rectangle(x0, hh - 2 - hpx, x0 + bw - 3, hh - 2, fill=lo, width=0)
                py = hh - 2 - int(self._viz_peaks[i] * (hh - 6)) - 3
                c.create_rectangle(x0, py, x0 + bw - 3, py + 2, fill=hi, width=0)

        else:   # "Wave": oscilloscope of the last few milliseconds
            mid = hh / 2
            pts = []
            if playing:
                wave = seg[-1024:]
                peak = float(np.abs(wave).max()) + 1e-6
                self._wave_gain = max(peak, self._wave_gain * 0.97)
                step = max(1, len(wave) // max(2, w // 2))
                ys = wave[::step] / self._wave_gain
                xs = np.linspace(0, w, len(ys))
                for x, y in zip(xs, ys):
                    pts += [float(x), float(mid - y * (mid - 3))]
            if len(pts) < 4:
                pts = [0, mid, w, mid]
            c.create_line(*pts, fill=hi, width=2)

        if time.monotonic() < self._viz_label_until:
            c.create_text(w - 6, 4, anchor="ne", text=style.upper(), fill=pal["WHITE"],
                          font=("Courier New", 9, "bold"))

    # --- Shutdown --------------------------------------------------------
    def on_close(self):
        try:
            if self._cd_win is not None and self._cd_win.ripping:
                if not messagebox.askyesno("Ripping in progress",
                                           "A CD is being ripped. Quit anyway?\n"
                                           "The current track will be incomplete."):
                    return
                self._cd_win._cancel.set()
        except Exception:
            _log_swallowed()
        if self._media_keys is not None:
            try:
                self._media_keys.stop()
            except Exception:
                _log_swallowed()
        # Stop the background animation first — its after() callbacks
        # must not fire against a destroyed root.
        try:
            self._stop_bg_animation()
        except Exception:
            _log_swallowed()
        try:
            self._close_bg_popup()
        except Exception:
            _log_swallowed()
        try:
            self._persist_settings()
        except Exception as e:
            print(f"[XZN] on_close persist failed: {e}")
        try:
            self.player.cmds.put(("quit",))
            if self.player.stream is not None:
                self.player.stream.stop()
                self.player.stream.close()
        except Exception:
            _log_swallowed()
        try:
            if self._video_win is not None and self._video_win.is_alive():
                self._video_win.win.destroy()
        except Exception:
            _log_swallowed()
        try:
            if self._eq_win is not None and self._eq_win.win.winfo_exists():
                self._eq_win.win.destroy()
        except Exception:
            _log_swallowed()
        try:
            if self._tag_win is not None and self._tag_win.win.winfo_exists():
                self._tag_win.win.destroy()
        except Exception:
            _log_swallowed()
        self.root.destroy()

    def run(self):
        self._tick_fast()
        self._tick_mid()
        self.root.mainloop()


def main():
    argv_files = [os.path.abspath(a) for a in sys.argv[1:] if os.path.isfile(a)]
    # Only one XZN at a time: if one is already running, hand the files
    # over to it (it plays them and comes to the front) and quit.
    server = InstanceServer.start()
    if server is False:
        if send_to_running_instance(argv_files):
            return
        server = None          # port used by something else: run on our own
    setup_logging(_get_app_data_dir())
    print(f"[XZN] Starting {APP_NAME} {VERSION}")
    if LOG_PATH:
        print(f"[XZN] Log file: {LOG_PATH}")
    print(f"[XZN] Python {sys.version}")
    print(f"[XZN] av={av.__version__}  numpy={np.__version__}")
    print(f"[XZN] Settings: {SETTINGS_PATH}")
    icon = get_icon_path()
    if icon:
        print(f"[XZN] Icon: {icon}")
    else:
        print(f"[XZN] Icon: NOT FOUND "
              f"({ICON_FILENAME if IS_WINDOWS else LINUX_ICON_FILENAME} missing)")
    if server is None:
        print("[XZN] Single instance not available (port in use)")
    app = App()
    app.attach_instance_server(server)
    if argv_files:
        app.root.after(260, lambda: app.open_files(argv_files))
    app.run()


if __name__ == "__main__":
    main()

