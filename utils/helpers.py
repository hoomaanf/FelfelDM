# utils/helpers.py

import subprocess

from PyQt6.QtGui import QIcon
import sys
import os
import shutil


def format_size(b):
    """
    Format a byte count into a human-readable string.

    Handles:
      - None / invalid input
      - Negative values (treats as unsigned 64-bit)
      - Very large values (>2 GiB) without 32-bit overflow
    """
    if b is None:
        return "0 B"

    try:
        b = int(b)
    except (ValueError, TypeError):
        return "0 B"

    # Convert negative to unsigned 64-bit (handles any accidental overflow)
    if b < 0:
        b = b & 0xFFFFFFFFFFFFFFFF

    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    idx = 0
    value = float(b)

    while value >= 1024 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1

    # Bytes: no decimal. Larger units: 2 decimal places.
    if idx == 0:
        return f"{int(value)} {units[idx]}"
    return f"{value:.2f} {units[idx]}"


def format_speed(b):
    return f"{format_size(b)}/s"


def format_eta(total, completed, speed):
    speed = int(speed)
    if speed <= 0:
        return "—"
    remaining = int(total) - int(completed)
    if remaining <= 0:
        return "0s"
    secs = remaining // speed
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs//60}m {secs%60}s"
    return f"{secs//3600}h {(secs%3600)//60}m"


def get_file_extension(filename: str) -> str:
    if not filename:
        return ""
    filename = filename.split("?")[0]
    filename = filename.split("#")[0]
    filename = os.path.basename(filename)
    ext = os.path.splitext(filename)[1]
    if ext.startswith("."):
        ext = ext[1:]
    return ext.lower()


def get_category_from_extension(ext: str) -> str:
    categories = {
        "🎬 Video": [
            "mp4",
            "mkv",
            "avi",
            "mov",
            "wmv",
            "flv",
            "webm",
            "m4v",
            "3gp",
            "mpg",
            "mpeg",
            "ts",
            "m2ts",
        ],
        "🎵 Audio": [
            "mp3",
            "wav",
            "flac",
            "aac",
            "ogg",
            "m4a",
            "wma",
            "opus",
            "alac",
            "dsd",
        ],
        "📦 Archive": [
            "zip",
            "rar",
            "7z",
            "tar",
            "gz",
            "bz2",
            "xz",
            "iso",
            "img",
            "dmg",
            "cab",
            "arj",
            "lzh",
            "tgz",
            "zst",
        ],
        "📄 Document": [
            "pdf",
            "doc",
            "docx",
            "xls",
            "xlsx",
            "ppt",
            "pptx",
            "odt",
            "ods",
            "odp",
            "txt",
            "rtf",
            "md",
            "csv",
            "tsv",
        ],
        "🖼️ Image": [
            "jpg",
            "jpeg",
            "png",
            "gif",
            "bmp",
            "svg",
            "webp",
            "ico",
            "tiff",
            "tif",
            "raw",
            "psd",
            "ai",
            "eps",
            "heic",
            "heif",
        ],
        "⚙️ Program": [
            "exe",
            "msi",
            "deb",
            "rpm",
            "apk",
            "app",
            "pkg",
            "sh",
            "bat",
            "cmd",
            "py",
            "jar",
            "war",
            "dmg",
            "flatpak",
        ],
        "💻 Code": [
            "py",
            "js",
            "html",
            "css",
            "php",
            "java",
            "c",
            "cpp",
            "h",
            "go",
            "rs",
            "ts",
            "json",
            "xml",
            "yaml",
            "toml",
            "sql",
            "sh",
            "rb",
            "pl",
            "lua",
            "r",
            "swift",
            "kt",
            "dart",
        ],
        "📚 Ebook": ["epub", "mobi", "azw", "azw3", "fb2", "lit", "lrf", "pdf"],
        "🔤 Font": ["ttf", "otf", "woff", "woff2", "eot", "pfb", "pfm", "fnt"],
        "🗄️ Database": [
            "db",
            "sqlite",
            "sqlite3",
            "mdb",
            "accdb",
            "sql",
            "dump",
            "bak",
        ],
        "💿 Disk": ["iso", "img", "dmg", "vhd", "vmdk", "qcow2", "raw"],
        "🧲 Torrent": ["torrent"],
        "📝 Subtitle": ["srt", "ass", "ssa", "sub", "vtt", "sbv"],
        "📋 Playlist": ["m3u", "m3u8", "pls", "xspf", "wpl"],
    }

    for category, extensions in categories.items():
        if ext in extensions:
            return category

    return "📁 Other"


def get_category_from_filename(filename: str) -> str:
    ext = get_file_extension(filename)
    return get_category_from_extension(ext)


def get_category_icon(category: str) -> str:
    icons = {
        "🎬 Video": "🎬",
        "🎵 Audio": "🎵",
        "📦 Archive": "📦",
        "📄 Document": "📄",
        "🖼️ Image": "🖼️",
        "⚙️ Program": "⚙️",
        "💻 Code": "💻",
        "📚 Ebook": "📚",
        "🔤 Font": "🔤",
        "🗄️ Database": "🗄️",
        "💿 Disk": "💿",
        "🧲 Torrent": "🧲",
        "📝 Subtitle": "📝",
        "📋 Playlist": "📋",
    }
    return icons.get(category, "📁")


def get_category(filename):
    ext = get_file_extension(filename)
    return get_category_from_extension(ext)


def get_icon(name, fallback=None):
    icon = QIcon.fromTheme(name)
    if icon.isNull() and fallback:
        icon = QIcon.fromTheme(fallback)
    if icon.isNull():
        icon = QIcon()
    return icon


def is_compiled_app() -> bool:
    """True when running from a built bundle (PyInstaller or Nuitka)."""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def get_application_dir() -> str:
    """Directory holding the bundled resources (logo, helper scripts, ...).

    - PyInstaller: sys._MEIPASS
    - Nuitka standalone: the directory of the compiled executable, resolved
      through symlinks such as /usr/local/bin/FelfelDM -> /opt/felfeldm/FelfelDM
    - Source checkout: the repository root
    """
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    if is_compiled_app():
        candidates = [sys.executable]
        if sys.argv and sys.argv[0]:
            candidates.append(sys.argv[0])
        for candidate in candidates:
            if not candidate:
                continue
            resolved = shutil.which(candidate) or candidate
            resolved = os.path.realpath(resolved)
            if os.path.isfile(resolved):
                return os.path.dirname(resolved)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_resource_path(relative_path):
    return os.path.join(get_application_dir(), relative_path)


def get_installed_executable() -> str:
    """Best command for launching FelfelDM as a separate process."""
    if is_compiled_app():
        exe = os.path.realpath(sys.executable) if sys.executable else ""
        if not exe or not os.path.isfile(exe):
            exe = os.path.realpath(sys.argv[0])
        return exe
    for candidate in (
        shutil.which("FelfelDM"),
        "/opt/felfeldm/FelfelDM",
        "/usr/local/bin/FelfelDM",
        "/usr/bin/FelfelDM",
    ):
        if candidate and os.path.isfile(candidate):
            return candidate
    return sys.executable


def get_error_reason(error_msg: str) -> str:
    """Map a raw aria2 error message to a short human-readable label.

    Backward-compatible wrapper around core.error_classifier. The
    classification logic lives in one place now; this function only
    exists so existing callers don't need to change.
    """
    from core.error_classifier import classify

    if not error_msg:
        return "Download failed"

    return classify(error_msg).label


def get_retry_status(download: dict) -> str:
    """Return a short label describing the current retry state.

    Uses the central classifier to decide whether the last error is
    retriable, instead of assuming every error is permanent.
    """
    if not download:
        return "—"

    status = download.get("status", "")

    if status == "retrying":
        detail = download.get("status_detail", "")
        import re as _re

        m = _re.search(r"in (\d+)s", detail)
        if m:
            return f"In {m.group(1)}s"
        return "In progress"

    if status in ("active", "downloading"):
        return "—"

    if status == "error":
        from core.error_classifier import classify

        hist = download.get("error_history") or []
        if hist and isinstance(hist[-1], dict):
            last = hist[-1]
            if last.get("retriable") is False:
                return "Not retryable"
            return "Retriable"
        # No history: fall back to classifying the raw message.
        ce = classify(download.get("errorMessage", ""), download.get("errorCode"))
        return "Retriable" if ce.retriable else "Not retryable"

    return "—"

# Sites that yt-dlp handles well and that people commonly download from.
# Links on these hosts go straight to the video dialog without a probe.
# Any other site is still tried through is_ytdlp_supported().
KNOWN_VIDEO_HOSTS = (
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "vimeo.com", "dailymotion.com", "twitch.tv",
    "instagram.com", "facebook.com", "fb.watch", "tiktok.com",
    "twitter.com", "x.com", "reddit.com", "v.redd.it",
    "soundcloud.com", "bandcamp.com", "mixcloud.com",
    "bilibili.com", "rumble.com", "odysee.com", "streamable.com",
    "ted.com", "vk.com", "ok.ru", "aparat.com",
)


def is_known_video_site(url: str) -> bool:
    """True if the URL's host is (a subdomain of) a well-known video site."""
    from urllib.parse import urlparse

    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in KNOWN_VIDEO_HOSTS)


def is_ytdlp_supported(url: str) -> bool:
    """Check if yt-dlp can handle this URL (simulate mode, no download).

    Blocks for up to 15 s: call it from a worker thread when possible.
    Playlists are probed with their first item only, so a long playlist does
    not time the check out.
    """
    import subprocess
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        result = subprocess.run(
            ["yt-dlp", "--simulate", "--quiet", "--no-warnings",
             "--playlist-items", "1", url],
            capture_output=True,
            timeout=15,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False