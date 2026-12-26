#!/usr/bin/env python3
"""
FelfelDM - Download Manager
"""

import sys
import signal
import os
import argparse
import threading
import time
import subprocess
import shutil
import glob

from PyQt6.QtWidgets import QApplication
from PyQt6.QtGui import QGuiApplication, QIcon
from PyQt6.QtCore import Qt, QTimer, QCoreApplication
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from ui.main_window.window import MainWindow
from utils.helpers import get_resource_path
from utils.style import setup_style, setup_icon_theme, CustomProxyStyle
from utils.logger import setup_logging

setup_logging()
import traceback as _traceback


def _global_excepthook(exc_type, exc_value, exc_tb):
    print("\n" + "=" * 70, flush=True)
    print("🚨 UNHANDLED PYTHON EXCEPTION", flush=True)
    print("=" * 70, flush=True)
    _traceback.print_exception(exc_type, exc_value, exc_tb)
    print("=" * 70 + "\n", flush=True)
    sys.__excepthook__(exc_type, exc_value, exc_tb)


sys.excepthook = _global_excepthook
# Global reference for cleanup
server = None
app = None
local_server = None

APP_ID = f"FelfelDM_{os.getenv('USER', 'default')}"

# Do not force DISPLAY: hard-defaulting it to :0 breaks multi-seat, remote
# and `ssh -X` sessions. Qt falls back to the ambient DISPLAY/WAYLAND_DISPLAY.


_SESSION_ENV_KEYS = (
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_SESSION_TYPE",
)


def _adopt_session_env():
    """Recover the graphical session environment when it is missing.

    The systemd user service (`--daemon`) starts at login, often before
    DISPLAY / WAYLAND_DISPLAY exist, and freezes that empty environment. The
    GUI it spawns inherits it and Qt dies with "could not connect to display".
    The systemd user manager learns the real values later, so ask it for the
    live ones. Does nothing when the process already has a display (normal
    launch, `ssh -X`, multi-seat), so those setups are left untouched.
    """
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
        return

    runtime_dir = os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")

    try:
        out = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
    except Exception:
        out = ""
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep and value and key in _SESSION_ENV_KEYS:
            os.environ.setdefault(key, value)

    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        # Last resort: a Wayland compositor socket in the runtime dir.
        socks = [
            s
            for s in sorted(glob.glob(os.path.join(runtime_dir, "wayland-*")))
            if not s.endswith(".lock")
        ]
        if socks:
            os.environ["WAYLAND_DISPLAY"] = os.path.basename(socks[0])


def signal_handler(sig, frame):
    """Handle SIGINT and SIGTERM signals"""
    print("\n🛑 Received signal, shutting down...")
    global server
    if server:
        try:
            server.stop()
            print("✅ Server stopped")
        except:
            pass

    global local_server
    if local_server:
        try:
            local_server.close()
            QLocalServer.removeServer(APP_ID)
        except:
            pass

    # The normal quit path (MainWindow.quit_app) is skipped on a signal, and
    # aria2 used to keep running afterwards.
    try:
        from core import aria2_process

        aria2_process.stop()
    except Exception:
        pass

    global app
    if app:
        try:
            app.quit()
        except:
            pass

    def force_exit():
        print("⏰ Force exiting...")
        sys.exit(0)

    timer = threading.Timer(2.0, force_exit)
    timer.daemon = True
    timer.start()


def update_self():
    """Update FelfelDM from GitHub using install.sh"""
    print("🔄 Updating FelfelDM from GitHub...")
    print(
        "📥 Running: bash <(curl -s https://raw.githubusercontent.com/hoomaanf/FelfelDM/main/install.sh)"
    )
    print("")

    try:
        result = subprocess.run(
            [
                "bash",
                "-c",
                "curl -s https://raw.githubusercontent.com/hoomaanf/FelfelDM/main/install.sh | bash",
            ],
            capture_output=False,
            text=True,
        )

        if result.returncode == 0:
            print("")
            print("✅ Update completed successfully!")
            return True
        else:
            print("")
            print(f"❌ Update failed with code: {result.returncode}")
            return False

    except FileNotFoundError:
        print("❌ Error: curl or bash not found. Please install them first.")
        return False
    except Exception as e:
        print(f"❌ Update error: {e}")
        return False


def main():
    global server, app, local_server

    parser = argparse.ArgumentParser(description="FelfelDM - Download Manager")
    parser.add_argument("--add", nargs="+", help="Add URLs to download")
    parser.add_argument("--clear", action="store_true", help="Clear all data")
    parser.add_argument("--daemon", action="store_true", help="Run as daemon (no GUI)")
    parser.add_argument(
        "--update", action="store_true", help="Update FelfelDM from GitHub"
    )
    parser.add_argument(
        "--video-url",
        "--youtube-url",  # old name, kept so existing launchers keep working
        dest="video_url",
        type=str,
        default=None,
    )
    args = parser.parse_args()

    if args.update:
        print("🌶️ FelfelDM Updater")
        print("=" * 50)
        if update_self():
            print("=" * 50)
            print("✅ Update successful! Please restart FelfelDM.")
            print("💡 Run: FelfelDM")
        else:
            print("=" * 50)
            print(
                "❌ Update failed! Please check your internet connection and try again."
            )
            print(
                "💡 Or manually run: bash <(curl -s https://raw.githubusercontent.com/hoomaanf/FelfelDM/main/install.sh)"
            )
        return

    if args.clear:
        config_dir = os.path.expanduser("~/.config/felfelDM")
        if os.path.exists(config_dir):
            shutil.rmtree(config_dir)
            print("✅ Data cleared!")
        return

    if args.daemon:
        print("🌶️ FelfelDM Daemon starting...")
        from core.local_server import LocalServer

        app = QCoreApplication(sys.argv)
        server = LocalServer()
        server.start(8765)

        running = True

        def signal_handler(sig, frame):
            global running
            print(f"🛑 Received signal {sig}, shutting down daemon...")
            running = False
            server.stop()
            app.quit()
            sys.exit(0)

        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

        while running:
            try:
                time.sleep(0.5)
            except:
                break

        print("Daemon stopped.")
        return

    # Normal GUI mode
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    _adopt_session_env()
    # Prefer the Wayland plugin only when a Wayland session actually exists;
    # otherwise Qt would fail to open a window on an X11-only system instead
    # of falling back to xcb. "wayland;xcb" lets Qt fall back to xcb if the
    # Wayland connection fails.
    if os.environ.get("WAYLAND_DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "wayland;xcb")
    os.environ.setdefault("QT_QPA_PLATFORMTHEME", "kde")

    # Match the installed desktop entry (felfeldm.desktop) so Wayland
    # compositors/docks resolve the right icon and application entry.
    QCoreApplication.setApplicationName("FelfelDM")
    QGuiApplication.setDesktopFileName("felfeldm")

    app = QApplication(sys.argv)
    setup_icon_theme()

    # ===== Single Instance Check =====
    socket = QLocalSocket()
    socket.connectToServer(APP_ID)

    if socket.waitForConnected(300):
        print("🔄 Another instance is running. Activating existing window...")
        socket.disconnectFromServer()
        sys.exit(0)

    local_server = QLocalServer()
    QLocalServer.removeServer(APP_ID)

    if not local_server.listen(APP_ID):
        print(f"❌ Error: Could not start local server on {APP_ID}")
        sys.exit(1)

    def on_new_connection():
        client_socket = local_server.nextPendingConnection()
        if client_socket:
            if win:
                win.show()
                win.raise_()
                win.activateWindow()
            client_socket.disconnectFromServer()

    local_server.newConnection.connect(on_new_connection)

    # Icon
    icon_paths = [
        get_resource_path("logo/icon512.png"),
    ]
    icon_set = False
    for path in icon_paths:
        if os.path.exists(path):
            app.setWindowIcon(QIcon(path))
            icon_set = True
            break
    if not icon_set:
        print("⚠️ No icon found! Using default.")

    app.setStyle(CustomProxyStyle())
    app.setApplicationName("FelfelDM")
    app.setQuitOnLastWindowClosed(False)

    win = MainWindow()
    theme = win.store.settings.get("theme", "auto")
    # Reuse the theme already detected during UI construction instead of
    # running detect_system_theme() (multiple subprocesses) a second time.
    if theme == "auto":
        theme = "dark" if getattr(win, "_detected_dark", False) else "light"
    setup_style(app, theme)
    win._refresh_theme_icons()

    # Detect if this launch is triggered by the browser extension
    is_extension_launch = bool(args.add and len(args.add) > 0)

    if not is_extension_launch:
        win.show()

    if is_extension_launch:
        urls = args.add
        print(f"📥 Adding {len(urls)} URL(s)...")
        QTimer.singleShot(1000, lambda: win._add_from_extension(urls))

    # ── Handle --video-url (from daemon / browser extension) ──
    if getattr(args, "video_url", None):
        yt_url = args.video_url
        print(f"📥 Opening Video dialog for: {yt_url}")
        # Show the window (since is_extension_launch is False, it was shown
        # already, but ensure it is visible and on top).
        win.show()
        win.raise_()
        win.activateWindow()
        # Delay slightly so the window and its dialogs are fully initialised.
        QTimer.singleShot(800, lambda: win._open_video_dialog_with_url(yt_url))

        # Do NOT exit via sys.exit(app.exec()) twice — just let the event
        # loop continue; the timer will fire and open the dialog.

    sys.exit(app.exec())


if __name__ == "__main__":
    # Default signal handlers
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    main()
