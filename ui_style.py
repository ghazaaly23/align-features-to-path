# -*- coding: utf-8 -*-
"""Shared visual system for Align Features to Path.

All canvas and panel colours live here so the drawing tool and the dock
panel cannot drift apart.  Nothing in this module touches alignment maths.
"""

from qgis.PyQt.QtCore import Qt, QPointF, QRectF
from qgis.PyQt.QtGui import (
    QColor, QFont, QFontMetricsF, QIcon, QPainter, QPainterPath, QPen,
    QPixmap, QPolygonF,
)
from qgis.core import QgsWkbTypes
from qgis.gui import QgsMapCanvasItem, QgsRubberBand


# ── Panel palette (dark / light) ─────────────────────────────────────────────
DARK = dict(
    C_BG="#14171c", C_SURFACE="#1c2027", C_SURFACE_2="#232830",
    C_BORDER="#303642", C_BORDER_2="#3c4452",
    C_ACCENT="#38bdf8", C_ACCENT_2="#7dd3fc",
    C_TEXT="#f1f5fa", C_MUTED="#b3bfcf",
    C_SUCCESS="#34d399", C_WARN="#fbbf24", C_ERROR="#f87171",
    C_ORANGE="#fb923c", C_LEFT="#4fb3a9", C_RIGHT="#8b93d6", C_BOTH="#7bc8a4",
)
LIGHT = dict(
    C_BG="#f3f5f8", C_SURFACE="#ffffff", C_SURFACE_2="#e9edf2",
    C_BORDER="#c3ccd8", C_BORDER_2="#aab5c4",
    C_ACCENT="#0b7fc0", C_ACCENT_2="#075f93",
    C_TEXT="#141a22", C_MUTED="#4a5668",
    C_SUCCESS="#0f8a5f", C_WARN="#a86400", C_ERROR="#c62828",
    C_ORANGE="#c2570c", C_LEFT="#18867c", C_RIGHT="#5560b8", C_BOTH="#1f8a5c",
)
THEMES = {"dark": DARK, "light": LIGHT}

C_BG        = DARK["C_BG"]
C_SURFACE   = DARK["C_SURFACE"]
C_SURFACE_2 = DARK["C_SURFACE_2"]
C_BORDER    = DARK["C_BORDER"]
C_BORDER_2  = DARK["C_BORDER_2"]
C_ACCENT    = DARK["C_ACCENT"]
C_ACCENT_2  = DARK["C_ACCENT_2"]
C_TEXT      = DARK["C_TEXT"]
C_MUTED     = DARK["C_MUTED"]
C_SUCCESS   = DARK["C_SUCCESS"]
C_WARN      = DARK["C_WARN"]
C_ERROR     = DARK["C_ERROR"]
C_ORANGE    = DARK["C_ORANGE"]
C_LEFT      = DARK["C_LEFT"]
C_RIGHT     = DARK["C_RIGHT"]
C_BOTH      = DARK["C_BOTH"]


def set_theme(name):
    """Switch the panel palette (updates this module's C_* globals)."""
    globals().update(THEMES.get(name, DARK))


# ── Canvas palette ───────────────────────────────────────────────────────────
PATH_MAIN       = QColor(255, 176, 32, 255)    # amber — active alignment path
PATH_HALO       = QColor(8, 11, 18, 235)       # near-black outline
PREVIEW_MAIN    = QColor(245, 236, 216, 225)   # warm ivory — live segment preview
PREVIEW_HALO    = QColor(10, 12, 16, 190)
TRACE_MAIN      = QColor(156, 203, 134, 240)   # muted sage — traced edges
TRACE_HALO      = QColor(10, 12, 16, 205)
CURVE_MAIN      = QColor(240, 196, 138, 235)   # soft peach — eased curve (C)
CURVE_MAIN_Z    = QColor(240, 196, 138, 235)   # same peach — exact arc (Z)
CURVE_HALO      = QColor(10, 12, 16, 195)
SNAP_VERTEX     = QColor(255, 159, 28, 255)    # orange vertex snap
SNAP_HALO       = QColor(255, 255, 255, 240)   # white outer ring
EDGE_SNAP       = QColor(79, 179, 169, 255)    # muted teal edge/intersection
START_MARKER    = QColor(123, 200, 164, 255)
END_MARKER      = QColor(232, 163, 61, 255)

# The corridor is a soft, low-contrast ribbon: two restrained fills and a
# single warm outline.  Individual side outlines would duplicate the path
# and fill the map with noisy parallel lines.
BUFFER_LEFT_FILL  = QColor(79, 179, 169, 82)
BUFFER_LEFT_LINE  = QColor(0, 0, 0, 0)
BUFFER_RIGHT_FILL = QColor(139, 147, 214, 82)
BUFFER_RIGHT_LINE = QColor(0, 0, 0, 0)
BUFFER_BASE_FILL  = QColor(0, 0, 0, 0)
BUFFER_BASE_LINE  = QColor(245, 236, 216, 165)
BOTH_ACCENT       = QColor(123, 200, 164, 255)


# ── Canvas z-order ───────────────────────────────────────────────────────────
# QgsMapCanvas paints the map layers on a background item around z = -10.
# Negative z-values put the corridor *behind* that item, where it is invisible;
# the buffer therefore lives just above the map and below the path overlays.
Z_BUFFER_BASE = 1.0
Z_BUFFER_SIDE = 2.0
Z_PATH_HALO   = 10.0
Z_PATH        = 11.0
Z_PREVIEW     = 12.0
Z_TRACE       = 13.0
Z_MARKER      = 20.0
Z_BADGE       = 30.0


def line_band_pair(canvas, halo_color, main_color, halo_width, main_width,
                   dash=False):
    """Create a dark outline band plus the bright band drawn on top of it.

    Returns ``(halo_band, main_band)``.  Both bands must be filled with the
    same points.  Drawing the wide dark band first is what keeps the bright
    path legible over satellite imagery and dense cadastral linework.
    """
    style = Qt.PenStyle.DashLine if dash else Qt.PenStyle.SolidLine

    halo = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.LineGeometry)
    halo.setColor(halo_color)
    halo.setWidth(int(halo_width))
    halo.setLineStyle(style)
    try:
        halo.setZValue(Z_PATH_HALO)
    except (AttributeError, TypeError):
        pass

    main = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.LineGeometry)
    main.setColor(main_color)
    main.setWidth(int(main_width))
    main.setLineStyle(style)
    try:
        main.setZValue(Z_PATH)
    except (AttributeError, TypeError):
        pass

    return halo, main


def fill_line_band(band, points):
    """Replace a line band's contents with ``points`` (QgsPointXY list)."""
    band.reset(QgsWkbTypes.GeometryType.LineGeometry)
    for pt in points:
        band.addPoint(pt)


class CanvasBadge(QgsMapCanvasItem):
    """Small floating pill drawn on the map canvas.

    Used to show the selected buffer distance and the affected area right
    next to the shaded corridor.  It never intercepts mouse events, so it
    cannot interfere with drawing.
    """

    def __init__(self, canvas, text="", accent=None):
        super().__init__(canvas)
        self._canvas = canvas
        self._text = text
        self._accent = QColor(accent) if accent is not None else QColor(BOTH_ACCENT)
        self._anchor = None
        self._font = QFont("Segoe UI", 9)
        self._font.setBold(True)
        self._bg = QColor(10, 14, 20, 238)
        self._fg = QColor(240, 248, 255, 255)
        self._w = 0.0
        self._h = 0.0
        self._offset = QPointF(0.0, 0.0)
        try:
            self.setZValue(Z_BADGE)
            self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        except (AttributeError, TypeError):
            pass
        self.setVisible(False)
        self._measure()

    # -- content -----------------------------------------------------------
    def _measure(self):
        fm = QFontMetricsF(self._font)
        try:
            tw = fm.horizontalAdvance(self._text)
        except AttributeError:                     # Qt < 5.11
            tw = fm.width(self._text)
        self._w = max(tw + 20.0, 54.0)
        self._h = fm.height() + 10.0

    def set_text(self, text, accent=None):
        if accent is not None:
            self._accent = QColor(accent)
        if text == self._text and accent is None:
            return
        self._text = text
        self._measure()
        self._reposition()
        self.update()

    def set_anchor(self, point):
        self._anchor = point
        self._reposition()
        self.update()

    def clear(self):
        self._anchor = None
        self.setVisible(False)

    # -- geometry ----------------------------------------------------------
    def boundingRect(self):  # noqa: N802
        return QRectF(0.0, 0.0, self._w, self._h)

    def _reposition(self):
        if self._anchor is None:
            return
        try:
            p = self.toCanvasCoordinates(self._anchor)
            cw = float(self._canvas.width())
            ch = float(self._canvas.height())
            # Sit above the corridor so the pill never covers the path itself.
            ox, oy = 14.0, -(self._h + 10.0)
            if p.x() + ox + self._w + 6.0 > cw:
                ox = -(self._w + 14.0)
            if p.y() + oy < 6.0:
                oy = 12.0
            if p.y() + oy + self._h > ch - 6.0:
                oy = -(self._h + 10.0)
            self._offset = QPointF(0.0, 0.0)
            self.setPos(QPointF(p.x() + ox, p.y() + oy))
        except (AttributeError, TypeError, RuntimeError):
            pass

    def updatePosition(self):  # noqa: N802
        self._reposition()

    def paint(self, painter, option=None, widget=None):  # noqa: N802
        if not self._text:
            return
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        except AttributeError:
            painter.setRenderHint(QPainter.Antialiasing, True)

        rect = QRectF(0.5, 0.5, self._w - 1.0, self._h - 1.0)
        path = QPainterPath()
        path.addRoundedRect(rect, 5.0, 5.0)
        painter.fillPath(path, self._bg)
        painter.setPen(QPen(self._accent, 1.0))
        painter.drawPath(path)

        accent_bar = QRectF(rect.left() + 1.5, rect.top() + 2.0,
                            3.0, rect.height() - 4.0)
        painter.fillRect(accent_bar, self._accent)

        painter.setPen(QPen(self._fg))
        painter.setFont(self._font)
        try:
            painter.drawText(rect.adjusted(10.0, 0.0, -4.0, 0.0),
                             Qt.AlignmentFlag.AlignVCenter |
                             Qt.AlignmentFlag.AlignLeft, self._text)
        except AttributeError:
            painter.drawText(rect.adjusted(10.0, 0.0, -4.0, 0.0),
                             Qt.AlignVCenter | Qt.AlignLeft, self._text)
        painter.restore()


def legend_html(side):
    """Coloured legend text for the dock panel."""
    left = f'<span style="color:{C_LEFT}">&#9679;</span> Left'
    right = f'<span style="color:{C_RIGHT}">&#9679;</span> Right'
    both = f'<span style="color:{C_BOTH}">&#9679;</span> Both sides'
    if side == "left":
        return f'{left} <span style="color:{C_MUTED}">&#183;</span> ' \
               f'<span style="color:{C_MUTED}">right unused</span>'
    if side == "right":
        return f'{right} <span style="color:{C_MUTED}">&#183;</span> ' \
               f'<span style="color:{C_MUTED}">left unused</span>'
    return f'{left} <span style="color:{C_MUTED}">|</span> {right}'


def side_key(value):
    """Map an algorithm SIDE_* label to a short style key."""
    text = str(value).lower()
    if "left" in text:
        return "left"
    if "right" in text:
        return "right"
    return "both"


# ── Undo / Redo icon ─────────────────────────────────────────────────────────
def history_icon(redo=False, size=32):
    """Curved Undo / Redo arrow (Redo is the Undo arrow mirrored)."""
    def _pixmap(color):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        except AttributeError:
            p.setRenderHint(QPainter.Antialiasing, True)
        k = size / 32.0
        p.scale(k, k)
        if redo:
            p.translate(32, 0)
            p.scale(-1, 1)
        col = QColor(color)
        pen = QPen(col, 3.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        path = QPainterPath()
        path.moveTo(12, 12)
        path.lineTo(18, 12)
        path.cubicTo(30, 12, 30, 26, 18, 26)
        path.lineTo(9, 26)
        p.drawPath(path)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawPolygon(QPolygonF([QPointF(4.5, 12), QPointF(13, 5.5),
                                 QPointF(13, 18.5)]))
        p.end()
        return pm
    icon = QIcon()
    icon.addPixmap(_pixmap(C_TEXT), QIcon.Mode.Normal)
    icon.addPixmap(_pixmap(C_MUTED), QIcon.Mode.Disabled)
    return icon
