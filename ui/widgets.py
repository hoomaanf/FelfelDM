# ui/widgets.py

import os
import tempfile

from PyQt6.QtWidgets import (
    QFrame,
    QLabel,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QWidget,
)
from PyQt6.QtCore import QPoint, QRect, QRectF, Qt
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)


# Download dialogs (add / video / progress) are fixed-size windows like other
# modals: a fixed size keeps the window manager from maximising or
# full-screening them, without any reactive event-filter/resize dance that
# would make the window flicker.
def configure_fixed_download_dialog(dialog: QWidget, width: int, height: int) -> None:
    """Give a download dialog a fixed size and no maximise/full-screen button."""
    dialog._fixed_download_dialog = True
    dialog._fixed_download_width = int(width)
    dialog._fixed_download_height = int(height)
    dialog.setSizeGripEnabled(False)
    dialog.setFixedSize(int(width), int(height))


def make_scrollable_tab(widget: QWidget) -> QScrollArea:
    """Put a tab page in a frameless, transparent vertical scroll area.

    The dialog size stays fixed; if wrapping labels (errors, long names,
    playlists, ...) grow taller than the tab can show, the tab scrolls
    instead of resizing or flickering the whole window.
    """
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setStyleSheet(
        "QScrollArea { background: transparent; border: none; }"
        "QScrollArea > QWidget > QWidget { background: transparent; }"
    )
    widget.setAutoFillBackground(False)
    scroll.viewport().setAutoFillBackground(False)
    scroll.setWidget(widget)
    return scroll


def make_wrapping_label(label):
    """Keep long dynamic text (errors, names, paths) inside a fixed width."""
    label.setWordWrap(True)
    policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    policy.setHeightForWidth(True)
    label.setSizePolicy(policy)
    label.setMinimumWidth(0)
    return label


def wrap_text_for_label(text, max_run: int = 16) -> str:
    """Insert zero-width break opportunities in long unbroken tokens.

    QLabel's word wrap only breaks on whitespace, so a long URL, path or
    error without spaces would otherwise overflow or get clipped in a
    fixed-width dialog.  Zero-width spaces are invisible and let the label
    wrap inside the available width.
    """
    if not text:
        return text
    max_run = max(8, int(max_run))
    separators = "/\\?&=.,:;_-|()[]{}<>@\"'"
    out = []
    run = 0
    for ch in str(text):
        out.append(ch)
        if ch.isspace():
            run = 0
        elif ch in separators:
            out.append("\u200b")
            run = 0
        else:
            run += 1
            if run >= max_run:
                out.append("\u200b")
                run = 0
    return "".join(out)


class WrappingLabel(QLabel):
    """QLabel that wraps even long unbroken text without widening its parent."""

    def __init__(self, text: str = "", parent=None, max_run: int = 16):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._max_run = max(8, int(max_run))
        self._raw_text = ""
        self.setText(text)

    def setText(self, text) -> None:
        raw = "" if text is None else str(text)
        if raw == self._raw_text:
            return
        self._raw_text = raw
        super().setText(wrap_text_for_label(raw, self._max_run))

    def text(self) -> str:
        return self._raw_text


class DropOverlay(QWidget):
    """Semi-transparent overlay shown while a drag hovers the main window.

    Draws a tinted background, a dashed border, and a centered hint so
    the user knows the drop is accepted. Mouse events pass through, so
    the overlay never steals input from the widgets underneath.
    """

    def __init__(self, parent=None, message: str = "Drop to add download"):
        super().__init__(parent)
        self._message = message
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def set_message(self, message: str) -> None:
        self._message = message
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        accent = QColor("#3b82f6")

        # Soft tint over the whole window
        painter.fillRect(self.rect(), QColor(accent.red(), accent.green(), accent.blue(), 26))

        # Dashed rounded drop zone
        pen = QPen(accent, 2, Qt.PenStyle.CustomDashLine)
        pen.setDashPattern([6, 5])
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        zone = QRectF(self.rect()).adjusted(12, 12, -12, -12)
        painter.drawRoundedRect(zone, 16, 16)

        # Centered pill with the message
        font = self.font()
        font.setPointSize(13)
        font.setBold(True)
        painter.setFont(font)
        fm = painter.fontMetrics()
        w = fm.horizontalAdvance(self._message) + 56
        h = fm.height() + 28
        pill = QRectF(0, 0, w, h)
        pill.moveCenter(QRectF(self.rect()).center())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        painter.drawRoundedRect(pill, h / 2, h / 2)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, self._message)
        painter.end()


def _make_stripe_pixmap(
    stripe_color: str, base_color: str, width: int = 16, height: int = 16
) -> QPixmap:
    """Build the diagonal-stripe tile used by StripedProgressBar."""
    pixmap = QPixmap(width, height)
    pixmap.fill(QColor(base_color))

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    painter.setPen(QPen(QColor(stripe_color), 4, Qt.PenStyle.SolidLine))

    for x in range(-height, width + height, 8):
        painter.drawLine(x, height, x + height, 0)

    painter.end()
    return pixmap


class StripedProgressBar(QProgressBar):
    """Progress bar with an optional striped fill (used for paused downloads).

    Shared by DownloadProgressDialog and VideoProgressDialog. It used to be
    copy-pasted into both modules and the two copies had drifted apart — the
    video one drew square corners over the rounded background.
    """

    # Fixed track colour: the empty part of the bar should look the same in
    # every theme instead of following the application palette.
    TRACK_COLOR = "#45475a"

    def __init__(self, parent=None):
        super().__init__(parent)
        self._base_color = "#89b4fa"
        self._stripe_color = "#f9e2af"
        self._striped = False
        self._stripe_pixmap = None
        self._build_pixmap()
        self.setStyleSheet(self._build_style())

    def _build_pixmap(self):
        self._stripe_pixmap = _make_stripe_pixmap(self._stripe_color, self._base_color)
        self._stripe_path = os.path.join(
            tempfile.gettempdir(), f"felfel_stripe_{id(self)}.png"
        )
        self._stripe_pixmap.save(self._stripe_path, "PNG")

    def _build_style(self):
        if self._striped and self._stripe_pixmap:
            bg = f'url("{self._stripe_path}") repeat'
        else:
            bg = self._base_color

        return f"""
            QProgressBar {{
                border: none;
                border-radius: 8px;
                background: {self.TRACK_COLOR};
            }}
            QProgressBar::chunk {{
                border-radius: 8px;
                background: {bg};
            }}
        """

    def set_color(self, color: str):
        self._base_color = color
        self._build_pixmap()
        self.setStyleSheet(self._build_style())

    def set_striped(self, striped: bool, stripe_color: str = None):
        self._striped = striped
        if stripe_color:
            self._stripe_color = stripe_color
        self._build_pixmap()
        self.setStyleSheet(self._build_style())

    def paintEvent(self, event):
        super().paintEvent(event)

        if self.value() >= self.maximum():
            return

        rect = self.rect()
        value_range = self.maximum() - self.minimum()
        if value_range <= 0:
            return

        fraction = (self.value() - self.minimum()) / value_range
        filled_width = int(rect.width() * fraction)
        if filled_width <= 0:
            return

        radius = 8
        cover_width = radius
        cover_rect = QRect(
            filled_width - cover_width,
            0,
            cover_width,
            rect.height(),
        )

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        if self._striped:

            path = QPainterPath()
            path.addRoundedRect(
                QRectF(0, 0, filled_width, rect.height()), radius, radius
            )
            painter.setClipPath(path)
            painter.drawTiledPixmap(rect, self._stripe_pixmap, QPoint(0, 0))
        else:

            painter.setBrush(QBrush(QColor(self._base_color)))
            painter.drawRoundedRect(
                QRectF(0, 0, filled_width, rect.height()), radius, radius
            )

        painter.end()
