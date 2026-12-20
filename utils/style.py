import os
import subprocess
from typing import Optional
from PyQt6.QtWidgets import QApplication, QProxyStyle, QStyle, QStyleFactory, QStyleOptionButton
from PyQt6.QtCore import Qt, QPoint, QObject, QEvent
from PyQt6.QtGui import QPalette, QColor, QBrush, QIcon, QBitmap, QPainter
from PyQt6.QtWidgets import QWidget, QDialog, QPushButton
from PyQt6.QtCore import QTimer


# ═══════════════════════════════════════════════════════════════════
# Design tokens
#   One place to tweak the whole look. Every colour used by the
#   stylesheet, the palette and the custom-painted widgets comes from here.
# ═══════════════════════════════════════════════════════════════════
DARK = {
    "bg": "#141116",
    "surface": "#1b171c",
    "surface2": "#221e24",
    "raised": "#2c262e",
    "raised_hover": "#362f39",
    "raised_pressed": "#262028",
    "input": "#1e1a20",
    "border": "#342e36",
    "border_soft": "#2a242c",
    "border_strong": "#453c48",
    "text": "#f0e8ea",
    "muted": "#a8989e",
    "faint": "#6e6268",
    "accent": "#e85d4c",
    "accent_hover": "#f07060",
    "accent_pressed": "#d14a3a",
    "accent_text": "#f5a099",
    "accent_soft": "rgba(232, 93, 76, 36)",
    "on_accent": "#1a0e0c",
    "success": "#3a8a5c",
    "success_hover": "#4a9d6e",
    "success_text": "#7dd4a4",
    "success_soft": "rgba(58, 138, 92, 32)",
    "warning": "#e0a04a",
    "warning_soft": "rgba(224, 160, 74, 32)",
    "danger": "#e85d4c",
    "danger_soft": "rgba(232, 93, 76, 28)",
    "purple": "#c47a9a",
    "hover": "rgba(255, 255, 255, 10)",
    "hover_strong": "rgba(255, 255, 255, 18)",
    "scroll": "rgba(255, 255, 255, 36)",
    "scroll_hover": "rgba(255, 255, 255, 64)",
}


LIGHT = {
    "bg": "#f7f4f3",
    "surface": "#ffffff",
    "surface2": "#f3eeed",
    "raised": "#ffffff",
    "raised_hover": "#f3eeed",
    "raised_pressed": "#ebe4e2",
    "input": "#ffffff",
    "border": "#e8e0de",
    "border_soft": "#f0eae8",
    "border_strong": "#d4c8c5",
    "text": "#1f1816",
    "muted": "#6b5e5a",
    "faint": "#9a8c88",
    "accent": "#c43c2c",
    "accent_hover": "#d44a3a",
    "accent_pressed": "#a83224",
    "accent_text": "#b83628",
    "accent_soft": "rgba(196, 60, 44, 12)",
    "on_accent": "#ffffff",
    "success": "#1a5c3a",
    "success_hover": "#206b48",
    "success_text": "#1a6b43",
    "success_soft": "rgba(26, 92, 58, 16)",
    "warning": "#9a6b12",
    "warning_soft": "rgba(154, 107, 18, 16)",
    "danger": "#c43c2c",
    "danger_soft": "rgba(196, 60, 44, 14)",
    "purple": "#9a5080",
    "hover": "rgba(31, 24, 22, 6)",
    "hover_strong": "rgba(31, 24, 22, 11)",
    "scroll": "rgba(31, 24, 22, 28)",
    "scroll_hover": "rgba(31, 24, 22, 48)",
}


def tint_icon(icon: QIcon, color: QColor, disabled_color: QColor = None) -> QIcon:
    """Return a copy of ``icon`` painted in a single colour.

    Painted at 16, 24, 32 and 48 px so the resulting QIcon has crisp
    pixmaps for all common sizes. Painting only at 64 px and letting
    Qt scale down produced blurry / "bloated" icons, especially for
    small menu items.
    """
    if icon.isNull():
        return icon

    def paint(size, c):
        pm = icon.pixmap(size, size)
        if pm.isNull():
            return None
        # Preserve the source pixmap's device pixel ratio when possible
        # so HiDPI screens get the right scale.
        painter = QPainter(pm)
        painter.setCompositionMode(
            QPainter.CompositionMode.CompositionMode_SourceIn
        )
        painter.fillRect(pm.rect(), c)
        painter.end()
        return pm

    result = QIcon()
    for size in (16, 24, 32, 48, 64):
        normal = paint(size, color)
        if normal is not None:
            result.addPixmap(normal, QIcon.Mode.Normal, QIcon.State.Off)
            result.addPixmap(normal, QIcon.Mode.Active, QIcon.State.Off)
            result.addPixmap(normal, QIcon.Mode.Selected, QIcon.State.Off)
        if disabled_color is not None:
            disabled = paint(size, disabled_color)
            if disabled is not None:
                result.addPixmap(
                    disabled, QIcon.Mode.Disabled, QIcon.State.Off
                )
    return result
class _IconGuard(QObject):
    """Keeps a painted icon's colour in sync no matter when the owning
    widget calls setIcon().

    The guard runs at paint time. It reads the button's current
    ``variant`` property, ``isDefault()`` state and mouse-over state,
    and re-tints the icon to match the colour the QSS applies to the
    button text in that same state.

    Rules (mirror QSS_TEMPLATE):
        primary                → on_accent
        success                → white
        warning                → warning colour (dark text on hover)
        danger                 → danger colour (white text on hover)
        :default (no variant)  → on_accent
    """

    _P_ORIG = "fdmOrigIcon"     # untinted original of the CURRENT icon
    _P_TINT = "fdmTintKey"      # str(cacheKey) of currently-applied tint
    _P_MODE = "fdmTintMode"     # str describing the tint mode (see below)

    def __init__(self, button: QPushButton):
        super().__init__(button)
        self._button = button

    # ── helpers ───────────────────────────────────────────────────────
    def _icon_key(self) -> Optional[str]:
        icon = self._button.icon()
        if icon.isNull():
            return None
        return str(icon.cacheKey())

    def _is_our_tint(self) -> bool:
        """True if the button's current icon is the tinted copy we made."""
        current = self._icon_key()
        return (
            current is not None
            and current == self._button.property(self._P_TINT)
        )

    def _store_original(self, icon: QIcon) -> None:
        self._button.setProperty(self._P_ORIG, icon)

    def _apply_tint(self, mode: str, color: QColor) -> None:
        original = self._button.property(self._P_ORIG)
        if original is None or original.isNull():
            return
        tinted = tint_icon(original, color, theme_color("faint"))
        self._button.setIcon(tinted)
        self._button.setProperty(self._P_TINT, self._icon_key())
        self._button.setProperty(self._P_MODE, mode)

    def _restore_original(self) -> None:
        original = self._button.property(self._P_ORIG)
        if original is None or original.isNull():
            return
        self._button.setIcon(original)
        self._button.setProperty(self._P_TINT, None)
        self._button.setProperty(self._P_MODE, None)

    def _is_hovered(self) -> bool:
        """Query the button's hover state via its style option.

        underMouse() is sometimes one frame behind on Wayland, so we
        ask the widget's current style option instead — that's the
        same state QSS uses for :hover.
        """
        try:
            opt = QStyleOptionButton()
            self._button.initStyleOption(opt)
            return bool(opt.state & QStyle.StateFlag.State_MouseOver)
        except Exception:
            return self._button.underMouse()

    # ── public entry point ────────────────────────────────────────────
    def refresh(self) -> None:
        try:
            icon = self._button.icon()
            if icon.isNull():
                return

            variant = self._button.property("variant")
            is_primary = variant == "primary"
            is_success = variant == "success"
            is_warning = variant == "warning"
            is_danger = variant == "danger"
            is_default = self._button.isDefault()
            hovered = self._is_hovered()

            # Did the dialog swap the icon behind our back?
            if not self._is_our_tint():
                # Fresh icon from the dialog — remember it as the new original.
                self._store_original(icon)
                self._button.setProperty(self._P_TINT, None)
                self._button.setProperty(self._P_MODE, None)

            # Decide which tint (if any) this button should have right now.
            if is_primary:
                target_mode = "primary"
                target_color = theme_color("on_accent")

            elif is_success:
                # Success is always white text, hover doesn't change it.
                target_mode = "success"
                target_color = QColor("#ffffff")

            elif is_warning:
                # Normal: warning-coloured text on soft background.
                # Hover: dark text on solid warning background.
                if hovered:
                    target_mode = "warning-hover"
                    target_color = QColor("#1b1e25")
                else:
                    target_mode = "warning"
                    target_color = theme_color("warning")

            elif is_danger:
                # Normal: danger-coloured text on soft background.
                # Hover: white text on solid danger background.
                if hovered:
                    target_mode = "danger-hover"
                    target_color = QColor("#ffffff")
                else:
                    target_mode = "danger"
                    target_color = theme_color("danger")

            elif is_default:
                target_mode = "default"
                target_color = theme_color("on_accent")

            else:
                target_mode = None
                target_color = None

            if target_mode is None:
                if self._is_our_tint():
                    self._restore_original()
                return

            # Only re-tint if our stored tint is missing or the mode changed.
            already = (
                self._is_our_tint()
                and self._button.property(self._P_MODE) == target_mode
            )
            if not already:
                self._apply_tint(target_mode, target_color)

        except RuntimeError:
            pass

    # ── event filter ──────────────────────────────────────────────────
    def eventFilter(self, obj, event):
        et = event.type()
        # Paint: fires right before the button is drawn — the perfect
        # moment to correct the icon without any visible flicker.
        # Enter/Leave: fire as soon as hover state changes, so the
        # guard re-tints in the same event loop turn (avoids a 1-frame
        # lag on slow compositors).
        if et in (QEvent.Type.Paint, QEvent.Type.Enter, QEvent.Type.Leave):
            self.refresh()
        return False
    
def _install_icon_guard(button: QPushButton) -> None:
    """Attach (once) an _IconGuard to `button`."""
    if not isinstance(button, QPushButton):
        return
    if button.property("fdmGuardInstalled"):
        return
    guard = _IconGuard(button)
    button.installEventFilter(guard)
    # Keep a reference on the button so Python doesn't GC the filter.
    button.setProperty("fdmGuardInstalled", True)
    button._fdm_icon_guard = guard  # noqa: SLF001

def make_primary(button):
    """Style a QPushButton as a primary button.

    The icon tinting is handled by the _IconGuard installed via polish();
    here we just set the variant property and make sure a guard exists so
    the first paint is already correct.
    """
    button.setProperty("variant", "primary")
    _install_icon_guard(button)
    return button


def sync_default_button_icon(button):
    """No-op placeholder kept for compatibility.

    Icon tinting is now handled by _IconGuard, which runs at paint time
    and follows the default-button state automatically. This function is
    kept so existing callers don't break.
    """
    _install_icon_guard(button)
    
def sync_dialog_icons(dialog):
    """Install icon guards on every push button inside `dialog`."""
    for btn in dialog.findChildren(QPushButton):
        _install_icon_guard(btn)


def is_dark_palette() -> bool:
    """True when the *currently applied* application palette is dark."""
    app = QApplication.instance()
    if app is None:
        return True
    return app.palette().color(QPalette.ColorRole.Window).lightness() < 128


def theme_color(name: str) -> QColor:
    """Return a design-token colour for the active theme (hex tokens only)."""
    tokens = DARK if is_dark_palette() else LIGHT
    return QColor(tokens[name])


class _PopupShaper(QObject):
    """Clips combo-box popups to a rounded shape.

    Qt's popup container can't be styled, so on desktops without a compositor
    (where a translucent window shows up as a black/square box) we shape the
    window itself with a rounded mask.
    """

    RADIUS = 10

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Resize) and isinstance(obj, QWidget):
            w, h = obj.width(), obj.height()
            if w > 0 and h > 0:
                mask = QBitmap(w, h)
                mask.fill(Qt.GlobalColor.color0)
                painter = QPainter(mask)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(Qt.GlobalColor.color1)
                painter.drawRoundedRect(0, 0, w, h, self.RADIUS, self.RADIUS)
                painter.end()
                obj.setMask(mask)
        return False

class CustomProxyStyle(QProxyStyle):
    """Custom style for SpinBox arrows (follows the active palette)."""

    def __init__(self, *args):
        super().__init__(*args)
        self._popup_shaper = _PopupShaper(self)

    def polish(self, obj):
        if isinstance(obj, QPalette):
            return super().polish(obj)
        super().polish(obj)
        if isinstance(obj, QPushButton):
            _install_icon_guard(obj)
        if isinstance(obj, QDialog):
            # Install guards on any buttons already in the dialog,
            # and on any created later.
            for btn in obj.findChildren(QPushButton):
                _install_icon_guard(btn)
        if hasattr(obj, "inherits") and obj.inherits("QComboBoxPrivateContainer"):
            obj.setWindowFlags(
                Qt.WindowType.Popup
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.NoDropShadowWindowHint
            )
            obj.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            obj.installEventFilter(self._popup_shaper)
    def _draw_spin_arrow(self, option, painter, widget, up: bool):
        pal = widget.palette() if widget is not None else QApplication.palette()
        base = pal.color(QPalette.ColorRole.Button)
        dark = pal.color(QPalette.ColorRole.Window).lightness() < 128
        if option.state & QStyle.StateFlag.State_MouseOver:
            bg = base.lighter(118) if dark else base.darker(106)
        else:
            bg = base
        arrow = pal.color(QPalette.ColorRole.ButtonText)

        rect = option.rect
        painter.save()
        painter.setBrush(QBrush(bg))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, 4, 4)
        cx = rect.x() + rect.width() // 2
        cy = rect.y() + rect.height() // 2
        if up:
            points = [QPoint(cx - 4, cy + 2), QPoint(cx + 4, cy + 2), QPoint(cx, cy - 3)]
        else:
            points = [QPoint(cx - 4, cy - 2), QPoint(cx + 4, cy - 2), QPoint(cx, cy + 3)]
        painter.setBrush(QBrush(arrow))
        painter.drawPolygon(points)
        painter.restore()

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PrimitiveElement.PE_IndicatorSpinUp:
            self._draw_spin_arrow(option, painter, widget, up=True)
            return
        if element == QStyle.PrimitiveElement.PE_IndicatorSpinDown:
            self._draw_spin_arrow(option, painter, widget, up=False)
            return
        super().drawPrimitive(element, option, painter, widget)


def detect_system_theme():
    """Detect system theme (dark/light) with multiple methods"""

    # 1. Check QT_QPA_PLATFORMTHEME
    platform_theme = os.environ.get("QT_QPA_PLATFORMTHEME", "")

    # 2. Check KDE using kreadconfig5 (most reliable for KDE)
    try:
        result = subprocess.run(
            ["kreadconfig5", "--group", "Colors:Window", "--key", "BackgroundNormal"],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.stdout:
            color = result.stdout.strip()
            if color.startswith("#"):
                r, g, b = int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
                brightness = (r * 299 + g * 587 + b * 114) / 1000
                is_dark = brightness < 128
                print(f"✓ KDE detected: {'Dark' if is_dark else 'Light'}")
                return is_dark
    except:
        pass

    # 3. Check KDE using config file
    try:
        import configparser

        config = configparser.ConfigParser()
        config_path = os.path.expanduser("~/.config/kdeglobals")
        if os.path.exists(config_path):
            config.read(config_path)
            if config.has_section("Colors:Window"):
                bg = config.get("Colors:Window", "BackgroundNormal", fallback="")
                if bg.startswith("#"):
                    r, g, b = int(bg[1:3], 16), int(bg[3:5], 16), int(bg[5:7], 16)
                    brightness = (r * 299 + g * 587 + b * 114) / 1000
                    is_dark = brightness < 128
                    print(f"✓ KDE config detected: {'Dark' if is_dark else 'Light'}")
                    return is_dark
    except:
        pass

    # 4. Check GNOME using gsettings (color-scheme) - most reliable for GNOME
    try:
        result = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.stdout:
            scheme = result.stdout.strip().strip("'")
            is_dark = "dark" in scheme.lower()
            if scheme and scheme != "":
                print(
                    f"✓ GNOME color-scheme detected: {'Dark' if is_dark else 'Light'}"
                )
                return is_dark
    except:
        pass

    # 5. Check GNOME using gsettings (gtk-theme)
    try:
        result = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.stdout:
            theme_name = result.stdout.strip().strip("'")
            is_dark = any(
                x in theme_name.lower() for x in ["dark", "night", "black", "-dark"]
            )
            print(
                f"✓ GNOME theme detected: {theme_name} → {'Dark' if is_dark else 'Light'}"
            )
            return is_dark
    except:
        pass

    # 6. Check GTK settings.ini
    try:
        gtk_config = os.path.expanduser("~/.config/gtk-3.0/settings.ini")
        if os.path.exists(gtk_config):
            with open(gtk_config, "r") as f:
                for line in f:
                    if "gtk-application-prefer-dark-theme" in line:
                        is_dark = "1" in line or "true" in line.lower()
                        print(
                            f"✓ GTK settings detected: {'Dark' if is_dark else 'Light'}"
                        )
                        return is_dark
                    if "gtk-theme-name" in line:
                        theme_name = line.split("=")[1].strip()
                        is_dark = any(
                            x in theme_name.lower()
                            for x in ["dark", "night", "black", "-dark"]
                        )
                        print(
                            f"✓ GTK theme detected: {theme_name} → {'Dark' if is_dark else 'Light'}"
                        )
                        return is_dark
    except:
        pass

    # 7. Check XDG_CURRENT_DESKTOP
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if "kde" in desktop or "plasma" in desktop:
        print("✓ KDE desktop detected, defaulting to dark")
        return True
    elif "gnome" in desktop or "unity" in desktop:
        try:
            result = subprocess.run(
                ["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"],
                capture_output=True,
                text=True,
                timeout=1,
            )
            if result.stdout:
                theme = result.stdout.strip().strip("'")
                if "-dark" in theme or "-Dark" in theme:
                    return True
        except:
            pass
        return False

    # 8. Fallback: check terminal background
    try:
        result = subprocess.run(
            [
                "dconf",
                "read",
                "/org/gnome/terminal/legacy/profiles:/default/background-color",
            ],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.stdout:
            color = result.stdout.strip().strip("'")
            if color.startswith("#"):
                r, g, b = int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
                brightness = (r * 299 + g * 587 + b * 114) / 1000
                is_dark = brightness < 128
                print(
                    f"✓ Terminal background detected: {'Dark' if is_dark else 'Light'}"
                )
                return is_dark
    except:
        pass

    # 9. Check if Papirus-Dark is set as icon theme
    try:
        result = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "icon-theme"],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.stdout:
            icon_theme = result.stdout.strip().strip("'")
            is_dark = "dark" in icon_theme.lower()
            print(
                f"✓ Icon theme detected: {icon_theme} → {'Dark' if is_dark else 'Light'}"
            )
            return is_dark
    except:
        pass

    # 10. Ultimate fallback
    if platform_theme in ["kde", "gtk3"]:
        print(f"✓ Platform theme is {platform_theme}, defaulting to dark")
        return True

    print("⚠ No theme detected, defaulting to dark")
    return True


# ═══════════════════════════════════════════════════════════════════
# Stylesheet (single template, tokens are substituted as @name@)
# ═══════════════════════════════════════════════════════════════════

QSS_TEMPLATE = """
QMainWindow, QDialog { background-color: @bg@; }
QLabel { background: transparent; }

QToolTip {
    background-color: @surface2@;
    color: @text@;
    border: 1px solid @border_strong@;
    border-radius: 6px;
    padding: 5px 9px;
}

/* ===== Sidebar ===== */
QWidget#sidebar {
    background-color: @surface@;
    border-right: 1px solid @border@;
}
QFrame#queue_card {
    background-color: @surface2@;
    border: 1px solid @border@;
    border-radius: 12px;
}
QFrame#queue_card QLabel { background: transparent; }
QFrame#sidebar_separator {
    background-color: @border@;
    border: none;
}

/* ===== Details card (info panel) ===== */
QFrame#details_card {
    background-color: @surface2@;
    border: 1px solid @border@;
    border-radius: 10px;
}
QFrame#details_card QLabel {
    background: transparent;
    font-size: 12px;
}

QPushButton[tool="true"] {
    min-height: 32px;
    max-height: 32px;
    padding: 0;
}
QPushButton[compact="true"] {
    padding: 4px 14px;
    min-height: 26px;
    border-radius: 8px;
}
QLabel#section_title {
    color: @muted@;
    font-size: 11px;
    font-weight: 700;
    padding: 2px 6px;
}

/* ===== Toolbar ===== */
QWidget#toolbar {
    background-color: @bg@;
    border-bottom: 1px solid @border@;
}
QWidget#toolbar QPushButton {
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 0 12px;
    min-height: 34px;
    color: @text@;
    font-weight: 500;
}
QWidget#toolbar QPushButton:hover { background-color: @hover@; }
QWidget#toolbar QPushButton:pressed { background-color: @hover_strong@; }
QWidget#toolbar QPushButton:disabled { color: @faint@; }
QWidget#toolbar QPushButton:checked {
    background-color: @accent_soft@;
    color: @accent_text@;
}
QWidget#toolbar QPushButton[variant="primary"] {
    background-color: @accent@;
    border-color: @accent@;
    color: @on_accent@;
    font-weight: 600;
    padding: 0 16px;
}
QWidget#toolbar QPushButton[variant="primary"]:hover {
    background-color: @accent_hover@;
    border-color: @accent_hover@;
}
QWidget#toolbar QPushButton[variant="primary"]:pressed {
    background-color: @accent_pressed@;
    border-color: @accent_pressed@;
}
QWidget#toolbar QPushButton[variant="ghost-danger"]:hover:enabled {
    background-color: @danger_soft@;
    color: @danger@;
}
QWidget#toolbar QPushButton[iconOnly="true"] {
    padding: 0;
    min-width: 34px;
    max-width: 34px;
}
QFrame#toolbar_divider {
    background-color: @border@;
    min-width: 1px;
    max-width: 1px;
    border: none;
}

/* ===== Splitter ===== */
QSplitter::handle { background-color: @border@; }
QSplitter::handle:horizontal { width: 1px; }
QSplitter::handle:vertical { height: 1px; }

/* ===== Table ===== */
QTableView {
    background-color: @bg@;
    alternate-background-color: transparent;
    border: none;
    gridline-color: transparent;
    color: @text@;
    selection-background-color: @accent_soft@;
    selection-color: @text@;
    outline: 0;
}
QTableView::item {
    padding: 0 6px;
    border-bottom: 1px solid @border_soft@;
}
QTableView::item:hover { background-color: @hover@; }
QTableView::item:selected { background-color: @accent_soft@; color: @text@; }
QTableCornerButton::section { background-color: @bg@; border: none; }
QHeaderView { background-color: @bg@; }
QHeaderView::section {
    background-color: @bg@;
    color: @muted@;
    padding: 10px 8px;
    border: none;
    border-bottom: 1px solid @border@;
    font-size: 12px;
    font-weight: 600;
}
QHeaderView::section:hover { color: @text@; background-color: @hover@; }

QLabel#empty_state {
    color: @muted@;
    font-size: 14px;
    background: transparent;
}

/* ===== Lists / trees ===== */
QListWidget, QListView {
    background-color: transparent;
    border: none;
    color: @text@;
    outline: none;
}
QListWidget::item {
    padding: 9px 12px;
    border-radius: 8px;
    margin: 1px 0;
}
QListWidget::item:hover:!selected { background-color: @hover@; }
QListWidget::item:selected {
    background-color: @accent_soft@;
    color: @accent_text@;
}
QTreeView, QTreeWidget {
    background-color: @input@;
    border: 1px solid @border@;
    border-radius: 8px;
    outline: 0;
    selection-background-color: @accent_soft@;
    selection-color: @text@;
}
QTreeView::item { padding: 4px 6px; }
QTreeView::item:hover { background-color: @hover@; }
QTreeView::item:selected { background-color: @accent_soft@; color: @text@; }

/* ===== Buttons ===== */
QPushButton {
    background-color: @raised@;
    border: 1px solid @border@;
    border-radius: 8px;
    padding: 7px 14px;
    color: @text@;
    font-weight: 500;
}
QPushButton:hover { background-color: @raised_hover@; border-color: @border_strong@; }
QPushButton:pressed { background-color: @raised_pressed@; }
QPushButton:disabled {
    color: @faint@;
    background-color: @surface2@;
    border-color: @border_soft@;
}
QPushButton:checked {
    background-color: @accent_soft@;
    border-color: @accent@;
    color: @accent_text@;
}

QPushButton:default, QPushButton[variant="primary"] {
    background-color: @accent@;
    border-color: @accent@;
    color: @on_accent@;
    font-weight: 600;
}
QPushButton:default:hover, QPushButton[variant="primary"]:hover {
    background-color: @accent_hover@;
    border-color: @accent_hover@;
}
QPushButton:default:pressed, QPushButton[variant="primary"]:pressed {
    background-color: @accent_pressed@;
    border-color: @accent_pressed@;
}
QPushButton:default:disabled, QPushButton[variant="primary"]:disabled {
    background-color: @surface2@;
    border-color: @border_soft@;
    color: @faint@;
}

QPushButton#start_btn, QPushButton[variant="success"] {
    background-color: @success@;
    border-color: @success@;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#start_btn:hover, QPushButton[variant="success"]:hover {
    background-color: @success_hover@;
    border-color: @success_hover@;
}
QPushButton#start_btn:disabled, QPushButton[variant="success"]:disabled {
    background-color: @surface2@;
    border-color: @border_soft@;
    color: @faint@;
}
QPushButton#pause_btn, QPushButton[variant="warning"] {
    background-color: @warning_soft@;
    border-color: transparent;
    color: @warning@;
    font-weight: 600;
}
QPushButton#pause_btn:hover, QPushButton[variant="warning"]:hover {
    background-color: @warning@;
    color: #1b1e25;
}
QPushButton#pause_btn:disabled, QPushButton[variant="warning"]:disabled {
    background-color: @surface2@;
    border-color: @border_soft@;
    color: @faint@;
}
QPushButton[variant="danger"] {
    background-color: @danger_soft@;
    border-color: transparent;
    color: @danger@;
}
QPushButton[variant="danger"]:hover:enabled {
    background-color: @danger@;
    color: #ffffff;
}
QPushButton[variant="danger"]:disabled {
    background-color: @surface2@;
    border-color: @border_soft@;
    color: @faint@;
}
QPushButton[variant="ghost"] {
    background-color: transparent;
    border-color: transparent;
}
QPushButton[variant="ghost"]:hover { background-color: @hover@; }

QDialog QPushButton { padding: 8px 18px; min-width: 76px; }

QToolButton {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 4px;
}
QToolButton:hover { background-color: @hover@; }
QToolButton:pressed { background-color: @hover_strong@; }

/* ===== Inputs ===== */
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox,
QTimeEdit, QDateEdit, QDateTimeEdit, QComboBox {
    background-color: @input@;
    color: @text@;
    border: 1px solid @border@;
    border-radius: 8px;
    padding: 6px 10px;
    selection-background-color: @accent@;
    selection-color: @on_accent@;
}
QLineEdit:hover, QTextEdit:hover, QPlainTextEdit:hover, QSpinBox:hover,
QDoubleSpinBox:hover, QTimeEdit:hover, QDateEdit:hover, QComboBox:hover {
    border-color: @border_strong@;
}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QSpinBox:focus,
QDoubleSpinBox:focus, QTimeEdit:focus, QDateEdit:focus, QDateTimeEdit:focus,
QComboBox:focus, QComboBox:on {
    border: 1px solid @accent@;
}
QLineEdit:disabled, QTextEdit:disabled, QPlainTextEdit:disabled, QSpinBox:disabled,
QDoubleSpinBox:disabled, QTimeEdit:disabled, QDateEdit:disabled, QComboBox:disabled {
    background-color: @surface2@;
    color: @faint@;
}
/* Drop-down list. Qt's popup container can't be styled, so: use the classic
   drop-down mode (no margin strips around the list); the container window is
   made transparent and masked to a rounded shape in CustomProxyStyle.polish. */
QComboBox { combobox-popup: 0; }
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: center right;
    width: 28px;
    border: none;
    background: transparent;
}
QAbstractSpinBox { padding-right: 28px; }
QAbstractSpinBox::up-button {
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 22px;
    margin: 3px 3px 0 0;
    border: none;
    border-top-right-radius: 6px;
    background: transparent;
}
QAbstractSpinBox::down-button {
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 22px;
    margin: 0 3px 3px 0;
    border: none;
    border-bottom-right-radius: 6px;
    background: transparent;
}
QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover { background-color: @hover_strong@; }
QAbstractSpinBox::up-button:pressed, QAbstractSpinBox::down-button:pressed { background-color: @accent_soft@; }
QAbstractSpinBox::up-arrow { image: url(@arrow_up@); width: 10px; height: 10px; }
QAbstractSpinBox::down-arrow { image: url(@arrow_down@); width: 10px; height: 10px; }
QAbstractSpinBox::up-arrow:disabled, QAbstractSpinBox::up-arrow:off { image: url(@arrow_up_disabled@); }
QAbstractSpinBox::down-arrow:disabled, QAbstractSpinBox::down-arrow:off { image: url(@arrow_down_disabled@); }
QComboBox::down-arrow { image: url(@arrow_down@); width: 12px; height: 12px; }
QComboBox::down-arrow:disabled { image: url(@arrow_down_disabled@); }
QComboBox QAbstractItemView {
    background-color: @surface@;
    color: @text@;
    border: 1px solid @border_strong@;
    border-radius: 10px;
    padding: 4px;
    outline: 0;
    selection-background-color: @accent_soft@;
    selection-color: @accent_text@;
}
QComboBox QAbstractItemView::item {
    padding: 6px 10px;
    border-radius: 6px;
    min-height: 22px;
}
QComboBox QAbstractItemView::item:selected {
    background-color: @accent_soft@;
    color: @accent_text@;
}

/* ===== Progress bar ===== */
QProgressBar {
    background-color: @raised@;
    border: 1px solid @border@;   
    border-radius: 7px;
    text-align: center;
    color: @text@;
    font-size: 11px;
    font-weight: 600;
    min-height: 18px;
}
QProgressBar::chunk { background-color: @accent@; border-radius: 7px; }

/* ===== Menus ===== */
QMenuBar {
    background-color: @bg@;
    color: @text@;
    padding: 3px 8px;
    border-bottom: 1px solid @border@;
}
QMenuBar::item {
    padding: 6px 12px;
    border-radius: 6px;
    background: transparent;
    margin: 0 1px;
}
QMenuBar::item:selected { background-color: @hover_strong@; }
QMenuBar::item:pressed { background-color: @accent_soft@; color: @accent_text@; }
QMenu {
    background-color: @surface@;
    color: @text@;
    border: 1px solid @border_strong@;
    border-radius: 10px;
    padding: 6px;
}
QMenu::item {
    padding: 7px 28px 7px 12px;
    border-radius: 6px;
    margin: 1px 2px;
    background: transparent;
}
QMenu::item:selected { background-color: @accent_soft@; color: @accent_text@; }
QMenu::item:disabled { color: @faint@; }
QMenu::icon { padding-left: 6px; }
QMenu::separator { height: 1px; background: @border@; margin: 5px 8px; }

/* ===== Status bar ===== */
QStatusBar {
    background-color: @surface@;
    border-top: 1px solid @border@;
    color: @muted@;
}
QStatusBar::item { border: none; }
QStatusBar QLabel { color: @muted@; }
QLabel#speed_label {
    color: @accent_text@;
    font-weight: 700;
    min-width: 84px;
}

/* ===== Check / radio ===== */
QCheckBox, QRadioButton { spacing: 8px; }
QCheckBox::indicator, QAbstractItemView::indicator { width: 18px; height: 18px; }
QCheckBox::indicator:unchecked, QAbstractItemView::indicator:unchecked { image: url(@cb_off@); }
QCheckBox::indicator:unchecked:hover, QAbstractItemView::indicator:unchecked:hover { image: url(@cb_off_hover@); }
QCheckBox::indicator:unchecked:pressed { image: url(@cb_off_hover@); }
QCheckBox::indicator:checked, QAbstractItemView::indicator:checked { image: url(@cb_on@); }
QCheckBox::indicator:checked:hover, QAbstractItemView::indicator:checked:hover { image: url(@cb_on_hover@); }
QCheckBox::indicator:checked:pressed { image: url(@cb_on_pressed@); }
QCheckBox::indicator:indeterminate, QAbstractItemView::indicator:indeterminate { image: url(@cb_mixed@); }
QCheckBox::indicator:unchecked:disabled, QAbstractItemView::indicator:unchecked:disabled { image: url(@cb_off_disabled@); }
QCheckBox::indicator:checked:disabled, QAbstractItemView::indicator:checked:disabled { image: url(@cb_on_disabled@); }
QCheckBox::indicator:indeterminate:disabled { image: url(@cb_on_disabled@); }

/* ===== Group box ===== */
QGroupBox {
    background-color: @surface2@;
    border: 1px solid @border@;
    border-radius: 10px;
    margin-top: 14px;
    padding-top: 12px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    bottom:-6px;
    padding: 0 6px;
    color: @muted@;
}

/* ===== Scroll bars ===== */
QScrollBar:vertical { background: transparent; width: 12px; margin: 0; }
QScrollBar::handle:vertical {
    background: @scroll@;
    border-radius: 3px;
    margin: 2px 3px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover { background: @scroll_hover@; }
QScrollBar:horizontal { background: transparent; height: 12px; margin: 0; }
QScrollBar::handle:horizontal {
    background: @scroll@;
    border-radius: 3px;
    margin: 3px 2px;
    min-width: 28px;
}
QScrollBar::handle:horizontal:hover { background: @scroll_hover@; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; background: none; border: none; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }

/* ===== Tabs ===== */
QTabWidget::pane { border: none; border-top: 1px solid @border@; background: transparent; }
QTabBar { background: transparent; }
QTabBar::tab {
    background: transparent;
    color: @muted@;
    padding: 9px 16px;
    border: none;
    border-bottom: 2px solid transparent;
    font-weight: 500;
}
QTabBar::tab:selected { color: @text@; border-bottom: 2px solid @accent@; }
QTabBar::tab:hover:!selected { color: @text@; }

/* ===== Details panel ===== */
QWidget#details_panel {
    background-color: @surface@;
    border-top: 1px solid @border@;
}
QLabel#details_empty { color: @faint@; font-size: 14px; }
QLabel[role="muted"] { color: @muted@; font-size: 12px; font-weight: 600; }
QLabel[role="value"] { font-size: 12px; }
"""


def _make_arrow_icons(tokens: dict) -> dict:
    """Paint the combo-box chevrons once per theme (QSS needs image files)."""
    import tempfile
    from PyQt6.QtGui import QPixmap, QPainter, QPen
    from PyQt6.QtCore import QPointF

    out_dir = os.path.join(tempfile.gettempdir(), "felfeldm-ui")
    os.makedirs(out_dir, exist_ok=True)
    result = {}
    for key, color in (("arrow_down", tokens["muted"]),
                       ("arrow_down_disabled", tokens["faint"]),
                       ("arrow_up", tokens["muted"]),
                       ("arrow_up_disabled", tokens["faint"])):
        up = key.startswith("arrow_up")
        for scale, suffix in ((1, ""), (2, "@2x")):
            size = 12 * scale
            pm = QPixmap(size, size)
            pm.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pm)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(QColor(color), 1.6 * scale)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            y_far, y_near = (7.5, 4.0) if up else (4.5, 8.0)
            painter.drawPolyline([
                QPointF(2.5 * scale, y_far * scale),
                QPointF(6 * scale, y_near * scale),
                QPointF(9.5 * scale, y_far * scale),
            ])
            painter.end()
            name = f"{key}_{color.lstrip('#')}{suffix}.png"
            pm.save(os.path.join(out_dir, name))
        result[key] = os.path.join(out_dir, f"{key}_{color.lstrip('#')}.png").replace("\\", "/")
    return result


def _make_checkbox_icons(tokens: dict) -> dict:
    """Paint the check-box indicators (QSS needs image files), once per theme."""
    import tempfile
    from PyQt6.QtGui import QPixmap, QPen
    from PyQt6.QtCore import QPointF, QRectF

    out_dir = os.path.join(tempfile.gettempdir(), "felfeldm-ui")
    os.makedirs(out_dir, exist_ok=True)

    # name -> (fill, border, mark colour or None, mark kind)
    states = {
        "cb_off": (tokens["input"], tokens["border_strong"], None, None),
        "cb_off_hover": (tokens["input"], tokens["accent"], None, None),
        "cb_off_disabled": (tokens["surface2"], tokens["border"], None, None),
        "cb_on": (tokens["accent"], tokens["accent"], tokens["on_accent"], "check"),
        "cb_on_hover": (tokens["accent_hover"], tokens["accent_hover"], tokens["on_accent"], "check"),
        "cb_on_pressed": (tokens["accent_pressed"], tokens["accent_pressed"], tokens["on_accent"], "check"),
        "cb_on_disabled": (tokens["border"], tokens["border"], tokens["faint"], "check"),
        "cb_mixed": (tokens["accent"], tokens["accent"], tokens["on_accent"], "dash"),
    }
    result = {}
    for key, (fill, border, mark, kind) in states.items():
        tag = "".join(c.lstrip("#") for c in (fill, border, mark or "")) 
        for scale, suffix in ((1, ""), (2, "@2x")):
            size = 18 * scale
            pm = QPixmap(size, size)
            pm.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pm)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            bw = 1.4 * scale
            rect = QRectF(bw / 2 + 0.5 * scale, bw / 2 + 0.5 * scale,
                          size - bw - 1 * scale, size - bw - 1 * scale)
            painter.setPen(QPen(QColor(border), bw))
            painter.setBrush(QColor(fill))
            painter.drawRoundedRect(rect, 5 * scale, 5 * scale)

            if kind:
                pen = QPen(QColor(mark), 2.0 * scale)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                if kind == "check":
                    painter.drawPolyline([
                        QPointF(5.2 * scale, 9.4 * scale),
                        QPointF(7.9 * scale, 12.1 * scale),
                        QPointF(13.0 * scale, 6.2 * scale),
                    ])
                else:
                    painter.drawLine(QPointF(5.4 * scale, 9 * scale),
                                     QPointF(12.6 * scale, 9 * scale))
            painter.end()
            pm.save(os.path.join(out_dir, f"{key}_{tag}{suffix}.png"))
        result[key] = os.path.join(out_dir, f"{key}_{tag}.png").replace("\\", "/")
    return result


def build_stylesheet(tokens: dict) -> str:
    qss = QSS_TEMPLATE
    tokens = {**tokens, **_make_arrow_icons(tokens), **_make_checkbox_icons(tokens)}
    # longest keys first so e.g. @accent_soft@ is never clobbered by @accent@
    for key in sorted(tokens, key=len, reverse=True):
        qss = qss.replace(f"@{key}@", tokens[key])
    return qss


def build_palette(tokens: dict) -> QPalette:
    c = QColor
    p = QPalette()
    R = QPalette.ColorRole
    G = QPalette.ColorGroup
    p.setColor(R.Window, c(tokens["bg"]))
    p.setColor(R.WindowText, c(tokens["text"]))
    p.setColor(R.Base, c(tokens["input"]))
    p.setColor(R.AlternateBase, c(tokens["surface2"]))
    p.setColor(R.Text, c(tokens["text"]))
    p.setColor(R.Button, c(tokens["raised"]))
    p.setColor(R.ButtonText, c(tokens["text"]))
    p.setColor(R.Highlight, c(tokens["accent"]))
    p.setColor(R.HighlightedText, c(tokens["on_accent"]))
    p.setColor(R.ToolTipBase, c(tokens["surface2"]))
    p.setColor(R.ToolTipText, c(tokens["text"]))
    p.setColor(R.PlaceholderText, c(tokens["faint"]))
    p.setColor(R.Link, c(tokens["accent_text"]))
    for role in (R.WindowText, R.Text, R.ButtonText):
        p.setColor(G.Disabled, role, c(tokens["faint"]))
    return p


def _icon_search_dirs():
    dirs = [
        os.path.expanduser("~/.local/share/icons"),
        os.path.expanduser("~/.icons"),
    ]
    for base in os.environ.get("XDG_DATA_DIRS", "").split(":"):
        if base:
            dirs.append(os.path.join(base, "icons"))
    dirs.extend(["/usr/local/share/icons", "/usr/share/icons"])
    return dirs


def _refresh_icon_search_paths():
    """Make system icon themes visible to the bundled Qt.

    The Qt build inside the standalone bundle only searches ``:/icons`` unless
    the system icon directories are added explicitly (XDG_DATA_DIRS is often
    empty on Hyprland), which made every QIcon.fromTheme() call return a null
    icon.
    """
    paths = list(QIcon.themeSearchPaths())
    for directory in _icon_search_dirs():
        if os.path.isdir(directory) and directory not in paths:
            paths.append(directory)
    try:
        QIcon.setThemeSearchPaths(paths)
    except Exception:
        pass


def _icon_theme_exists(name):
    if not name or name == "hicolor":
        return False
    for base in _icon_search_dirs():
        if os.path.isfile(os.path.join(base, name, "index.theme")):
            return True
    return False


def setup_icon_theme():
    """Select the desktop's configured icon theme before widgets are built."""
    _refresh_icon_search_paths()

    configured = ""
    try:
        result = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "icon-theme"],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.returncode == 0:
            configured = result.stdout.strip().strip("'")
    except Exception:
        pass

    if _icon_theme_exists(configured):
        QIcon.setThemeName(configured)
        return configured

    current = QIcon.themeName()
    if _icon_theme_exists(current):
        return current
    for candidate in ("Papirus-Dark", "breeze-dark", "Adwaita", "hicolor"):
        if candidate == "hicolor" or _icon_theme_exists(candidate):
            QIcon.setThemeName(candidate)
            return candidate
    return current


def setup_style(app, theme="auto"):
    """Setup application style with theme support
    theme: 'auto', 'dark', 'light'
    """
    if theme == "auto":
        print("🔄 Detecting system theme...")
        is_dark = detect_system_theme()
        print(f"🎨 Detected: {'Dark' if is_dark else 'Light'} theme")
    else:
        is_dark = theme == "dark"
        print(f"🎨 Theme set to: {'Dark' if is_dark else 'Light'}")

    # Icon theme
    _refresh_icon_search_paths()
    wanted, fallback = (
        ("Papirus-Dark", "breeze-dark") if is_dark else ("Papirus-Light", "breeze")
    )
    try:
        if _icon_theme_exists(wanted):
            QIcon.setThemeName(wanted)
        elif _icon_theme_exists(fallback):
            QIcon.setThemeName(fallback)
        elif not _icon_theme_exists(QIcon.themeName()):
            QIcon.setThemeName("hicolor")
    except Exception:
        QIcon.setThemeName(fallback)

    # One consistent widget style on every desktop; the stylesheet does the rest.
    # (setStyle must come before setPalette, it resets the palette.)
    app.setStyle(CustomProxyStyle("Fusion"))

    tokens = DARK if is_dark else LIGHT
    app.setPalette(build_palette(tokens))
    app.setStyleSheet(build_stylesheet(tokens))
