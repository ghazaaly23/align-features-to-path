# -*- coding: utf-8 -*-
"""
align_to_path_dialog.py — Align Features to Path v15.5.14
=======================================================
Professional digitising panel.

The alignment engine is untouched.  This module is the dock panel, the
canvas overlay manager and the buffer-distance preview:

* Line / Curve / Arc construction modes with a live Left/Right arc side.
* Trace and Edge Snap switches that stay in sync with the keyboard (T/C/Z/F).
* Halo-outlined active path, preview, trace and curve bands.
* Two-tone tolerance corridor: muted teal = left, slate blue = right, with a
  single warm outline that stays legible on any basemap.
* Align runs directly on the active QGIS layer — no layer selector.
* Floating distance/area badge and an in-panel buffer readout.
* Debounced buffer redraws so dragging the tolerance never stalls drawing.
"""

import math
import os
import time

from qgis.PyQt.QtCore import Qt, QTimer, QSize, QRectF, QSettings
from qgis.PyQt.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from qgis.PyQt.QtWidgets import (
    QDockWidget, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QDoubleSpinBox, QComboBox, QFrame, QPushButton,
    QProgressBar, QSizePolicy, QScrollArea, QApplication, QSpinBox,
    QDialog, QPlainTextEdit, QCheckBox,
)

from qgis.core import (
    QgsApplication, QgsProject, QgsWkbTypes, QgsMessageLog, Qgis,
    QgsFeatureRequest, QgsGeometry, QgsRectangle,
    QgsCoordinateTransform, QgsPointXY, QgsDistanceArea, QgsUnitTypes,
    QgsVectorDataProvider,
)
try:
    from qgis.core import QgsCsException
except ImportError:                                # very old QGIS
    class QgsCsException(Exception):
        pass
from qgis.gui import QgsRubberBand, QgsVertexMarker

from .alignment_path_tool import AlignmentPathTool
from .align_task import AlignTask
from .align_to_path_algorithm import (
    apply_results_in_place, apply_results_conformed, conform_geometry_to_type,
    commit_geometries_chunked, format_commit_report, safe_commit,
    DEFAULT_BATCH,
    pending_edit_count, find_duplicate_layers, diagnose_unchanged,
    _make_buffer, _make_side_buffer, _corridor_join, _buffer_chunked,
    METHOD_FIT, METHOD_PRESERVE,
    SIDE_BOTH, SIDE_LEFT, SIDE_RIGHT,
    END_SQUARE, END_ROUND,
)
from .ui_style import (
    C_BG, C_SURFACE, C_SURFACE_2, C_BORDER, C_ACCENT, C_ACCENT_2,
    C_TEXT, C_MUTED, C_SUCCESS, C_WARN, C_ERROR,
    C_LEFT, C_RIGHT, C_BOTH,
    PATH_MAIN, PATH_HALO, SNAP_HALO, START_MARKER, END_MARKER,
    BUFFER_LEFT_FILL, BUFFER_RIGHT_FILL,
    BUFFER_BASE_LINE,
    Z_BUFFER_BASE, Z_BUFFER_SIDE, Z_PATH_HALO, Z_PATH,
    line_band_pair, fill_line_band, CanvasBadge,
    legend_html, side_key, history_icon as _history_icon,
    THEMES, set_theme as _ui_set_theme,
)


# ══════════════════════════════════════════════════════════════════════════════
# Cross-version enum resolution (QGIS 3 / Qt5  ↔  QGIS 4 / Qt6)
# ══════════════════════════════════════════════════════════════════════════════

def _resolve_enum(candidates, fallback):
    """Return the first resolvable enum value from a list of (root, "A.B.C") pairs."""
    for root, dotted in candidates:
        obj = root
        ok = True
        for part in dotted.split("."):
            try:
                obj = getattr(obj, part)
            except (AttributeError, TypeError):
                ok = False
                break
        if ok:
            return obj
    return fallback


_FLAG_EXACT_INTERSECT = _resolve_enum(
    [(QgsFeatureRequest, "Flag.ExactIntersect"), (Qgis, "FeatureRequestFlag.ExactIntersect")],
    4,
)


def _require_finite(geom: QgsGeometry) -> None:
    """Raise ValueError when the geometry's bbox is not finite.

    A coordinate transform that hits the edge of a CRS's area of use can
    yield inf/nan coordinates; written to a layer such a feature renders
    nowhere and looks deleted (v14.12.21)."""
    bb = geom.boundingBox()
    if not all(math.isfinite(v) for v in
               (bb.xMinimum(), bb.xMaximum(), bb.yMinimum(), bb.yMaximum())):
        raise ValueError("transform produced non-finite coordinates")


def _transformed_copy(geom: QgsGeometry, transform: QgsCoordinateTransform) -> QgsGeometry:
    """Return a CRS-transformed copy of geom, leaving the original untouched.

    v14.12.21: QgsGeometry.transform() does NOT raise on failure - it returns
    a non-zero code and leaves the geometry (partly) untransformed.  That
    used to pass through silently, writing canvas-CRS coordinates into a
    layer-CRS layer (features "disappear").  Now it raises instead."""
    out = QgsGeometry(geom)
    rc = out.transform(transform)
    if rc != 0:
        raise ValueError(f"coordinate transform failed (rc={rc})")
    _require_finite(out)
    return out


def _back_transform_exact(new_geom, orig_proj_geom, layer, fid, transform):
    """
    Transform ``new_geom`` (project CRS) back to the layer CRS while keeping
    every UNCHANGED vertex bit-identical to what is stored in the layer.

    A plain transform round trip (layer -> project -> layer) leaves ~1e-9
    rounding noise on every vertex.  Vertices that the alignment did not
    move are shared with neighbouring parcels that are NOT rewritten, so
    that noise would open hair-line gaps/overlaps against them.  Here a
    vertex equal to an original (project-CRS) vertex gets its original
    layer-CRS coordinates back; only genuinely new/moved vertices are
    transformed.
    """
    out = QgsGeometry(new_geom)
    try:
        orig_layer = layer.getFeature(fid).geometry()
        pv = [(v.x(), v.y()) for v in orig_proj_geom.vertices()]
        lv = [(v.x(), v.y()) for v in orig_layer.vertices()]
        lookup = dict(zip(pv, lv)) if len(pv) == len(lv) else {}
        snapshot = [(v.x(), v.y()) for v in out.vertices()]
        for i, (vx, vy) in enumerate(snapshot):
            key = (vx, vy)
            if key in lookup:
                x, y = lookup[key]
            else:
                p = transform.transform(QgsPointXY(vx, vy))
                x, y = p.x(), p.y()
            out.moveVertex(x, y, i)
        _require_finite(out)
        return out
    except (TypeError, AttributeError, ValueError, KeyError, RuntimeError,
            QgsCsException):
        # v14.12.21: a failed plain transform used to be written as-is
        # (canvas-CRS coordinates into a layer-CRS layer = displaced
        # features).  Signal failure instead; the caller keeps the
        # feature's original geometry and warns.
        try:
            return _transformed_copy(new_geom, transform)
        except (TypeError, AttributeError, ValueError, KeyError,
                RuntimeError, QgsCsException):
            return None


# ══════════════════════════════════════════════════════════════════════════════
# Master stylesheet
# ══════════════════════════════════════════════════════════════════════════════
_CUR_THEME = "dark"

_LIGHT_HEX_MAP = {'#4b5565': '#8a96a8', '#04121c': '#ffffff', '#7d8898': '#8a94a3', '#2b323c': '#d5dce6', '#2a3039': '#dde3ec', '#242a33': '#d4dbe5', '#242a32': '#d4dbe5', '#10141a': '#eef1f6', '#fdba74': '#f59e4b', '#fb923c': '#f58a2c', '#ea7a1f': '#dd6f12', '#eef3f9': '#141a22', '#c4b5fd': '#4c3fb0', '#bef264': '#3f6212', '#a3e635': '#65a30d', '#b9c7d9': '#3d4a5c', '#7dd3fc': '#075f93', '#6fd0ff': '#38a9e8', '#6ee7b7': '#0b6b4a', '#8c9aae': '#5b6778', '#5eead4': '#0f766e', '#5bc8ff': '#2f9ad8', '#8592a3': '#7b8696', '#4cc2fa': '#43b2ee', '#4a5568': '#9aa6b8', '#3a4350': '#c4cdda', '#37404e': '#b4bfce', '#35b4f0': '#2a9ee0', '#2ea8e6': '#1b8fd0', '#2dd4bf': '#14a394', '#262c35': '#d8dee8', '#251d45': '#e6e1fa', '#232931': '#d8dee8', '#20252d': '#e4e9f0', '#1c2b12': '#e8f3d6', '#1b4a66': '#8cc3e4', '#1b1726': '#e9e6f5', '#1b0d02': '#2a1200', '#19202a': '#e6edf6', '#17222e': '#e4eef7', '#161a20': '#e9edf3', '#151a21': '#f7f9fc', '#15191f': '#e9edf3', '#14181e': '#e9edf3', '#121922': '#f4f9fe', '#102f2b': '#d7f1e6', '#3a1317':'#fde2e2', '#f87171':'#d32f2f', '#fca5a5':'#b71c1c', '#0f2f2a': '#d5f2e8', '#0f1319': '#ffffff', '#0f1217': '#e6eaf0', '#0e2f44': '#d6ecfa', '#0e2637': '#e2f1fb', '#0e1116': '#e6eaf0', '#0d2a3c': '#d6ecfa', '#0b2e44': '#d6ecfa'}


def _theme_hex(css):
    """Map the dark hard-coded colours to the light palette when needed."""
    if _CUR_THEME != "light":
        return css
    for k, v in _LIGHT_HEX_MAP.items():
        css = css.replace(k, v).replace(k.upper(), v)
    return css


def _apply_palette(name):
    global _CUR_THEME, C_BG, C_SURFACE, C_SURFACE_2, C_BORDER, C_ACCENT
    global C_ACCENT_2, C_TEXT, C_MUTED, C_SUCCESS, C_WARN, C_ERROR
    global C_LEFT, C_RIGHT, C_BOTH
    _CUR_THEME = name if name in THEMES else "dark"
    _ui_set_theme(_CUR_THEME)
    pal = THEMES[_CUR_THEME]
    C_BG, C_SURFACE, C_SURFACE_2 = pal["C_BG"], pal["C_SURFACE"], pal["C_SURFACE_2"]
    C_BORDER, C_ACCENT, C_ACCENT_2 = pal["C_BORDER"], pal["C_ACCENT"], pal["C_ACCENT_2"]
    C_TEXT, C_MUTED = pal["C_TEXT"], pal["C_MUTED"]
    C_SUCCESS, C_WARN, C_ERROR = pal["C_SUCCESS"], pal["C_WARN"], pal["C_ERROR"]
    C_LEFT, C_RIGHT, C_BOTH = pal["C_LEFT"], pal["C_RIGHT"], pal["C_BOTH"]


def _make_ss():
    s = f"""
* {{
    font-family: 'Segoe UI', 'Inter', 'SF Pro Text', Arial, sans-serif;
    font-size: 11px;
    color: {C_TEXT};
}}
QDockWidget {{
    background: {C_BG};
    border: none;
}}
QDockWidget::title {{
    background: #0f1217;
    color: {C_TEXT};
    padding: 7px 12px;
    font-weight: 700;
    font-size: 11px;
    letter-spacing: 0.6px;
    border-bottom: 1px solid {C_BORDER};
}}
QWidget#root {{
    background: {C_BG};
    border: none;
}}
QScrollArea {{
    background: transparent;
    border: none;
}}
QScrollArea > QWidget > QWidget {{
    background: {C_BG};
}}
QScrollBar:vertical {{
    background: transparent;
    width: 9px;
    margin: 2px 1px 2px 1px;
}}
QScrollBar::handle:vertical {{
    background: #37404e;
    min-height: 26px;
    border-radius: 4px;
}}
QScrollBar::handle:vertical:hover {{
    background: #4a5568;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
}}

/* ── Brand header ── */
QFrame#hero {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 #17222e, stop:1 #1b1726);
    border: 1px solid {C_BORDER};
    border-radius: 9px;
}}
QLabel#brand_title {{
    font-size: 15px;
    font-weight: 800;
    color: {C_TEXT};
    background: transparent;
}}
QLabel#brand_sub {{
    font-size: 9px;
    color: {C_MUTED};
    background: transparent;
}}
QLabel#brand_author {{
    font-size: 8px;
    color: #8c9aae;
    background: transparent;
    letter-spacing: 0.3px;
}}
QLabel#version_chip {{
    background: #0d2a3c;
    color: {C_ACCENT_2};
    border: 1px solid #1b4a66;
    border-radius: 8px;
    padding: 1px 7px;
    font-size: 9px;
    font-weight: 700;
}}

/* ── Section headers + cards ── */
QLabel#section_header {{
    color: #b9c7d9;
    font-size: 9px;
    font-weight: 800;
    letter-spacing: 1.4px;
    background: transparent;
    padding: 2px 1px 0 1px;
}}
QFrame#card {{
    background: {C_SURFACE};
    border: 1px solid {C_BORDER};
    border-radius: 8px;
}}
QFrame#div {{
    background: {C_BORDER};
    max-height: 1px;
    border: none;
}}
QFrame#path_pill {{
    background: #10141a;
    border: 1px solid {C_BORDER};
    border-radius: 6px;
}}

/* ── Inputs ── */
QDoubleSpinBox, QComboBox {{
    background: #0f1319;
    border: 1px solid {C_BORDER};
    border-radius: 5px;
    padding: 3px 7px;
    color: {C_TEXT};
    min-height: 20px;
    selection-background-color: {C_ACCENT};
    selection-color: #04121c;
}}
QDoubleSpinBox:focus, QComboBox:focus {{
    border-color: {C_ACCENT};
    background: #121922;
}}
QDoubleSpinBox:disabled, QComboBox:disabled {{
    color: #8592a3;
    background: #14181e;
    border-color: #262c35;
}}
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    background: #2b323c;
    border: none;
    width: 15px;
    border-radius: 2px;
}}
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
    background: #3a4350;
}}
QDoubleSpinBox::up-arrow {{
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-bottom: 5px solid {C_MUTED};
    width: 0; height: 0;
}}
QDoubleSpinBox::down-arrow {{
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-top: 5px solid {C_MUTED};
    width: 0; height: 0;
}}
QComboBox::drop-down {{
    border: none;
    background: #2b323c;
    width: 21px;
    border-radius: 0 5px 5px 0;
}}
QComboBox::down-arrow {{
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-top: 5px solid {C_MUTED};
    width: 0; height: 0;
}}
QComboBox QAbstractItemView {{
    background: {C_SURFACE};
    color: {C_TEXT};
    selection-background-color: {C_ACCENT};
    selection-color: #04121c;
    border: 1px solid {C_BORDER};
    outline: none;
}}

/* ── Segmented controls ── */
QPushButton#seg {{
    background: {C_SURFACE_2};
    color: {C_MUTED};
    border: 1px solid {C_BORDER};
    border-radius: 5px;
    padding: 3px 5px;
    min-height: 21px;
    font-size: 10px;
    font-weight: 600;
}}
QPushButton#seg:hover {{
    color: {C_TEXT};
    border-color: #4b5565;
    background: #2a3039;
}}
QPushButton#seg[active="true"] {{
    background: #0e2f44;
    color: {C_ACCENT_2};
    border-color: {C_ACCENT};
}}
QPushButton#seg[active="true"][side="left"] {{
    background: #0b2e44;
    color: #7dd3fc;
    border-color: {C_LEFT};
}}
QPushButton#seg[active="true"][side="right"] {{
    background: #251d45;
    color: #c4b5fd;
    border-color: {C_RIGHT};
}}
QPushButton#seg[active="true"][side="both"] {{
    background: #102f2b;
    color: #5eead4;
    border-color: {C_BOTH};
}}
QPushButton#seg:disabled {{
    background: #15191f;
    color: #7d8898;
    border-color: #242a33;
}}

/* ── Switches (Trace / Edge Snap) ── */
QPushButton#switch {{
    background: {C_SURFACE_2};
    color: {C_MUTED};
    border: 1px solid {C_BORDER};
    border-radius: 6px;
    padding: 2px 8px;
    min-height: 22px;
    font-size: 10px;
    font-weight: 700;
    text-align: left;
}}
QPushButton#switch:hover {{
    color: {C_TEXT};
    border-color: #4b5565;
}}
QPushButton#switch[active="true"] {{
    background: #3a1317;
    border-color: #f87171;
    color: #fca5a5;
}}
QPushButton#switch[active="true"][kind="snap"] {{
    background: #1c2b12;
    border-color: #a3e635;
    color: #bef264;
}}
QPushButton#switch:disabled {{
    color: #7d8898;
    border-color: #242a33;
}}

/* ── Primary / secondary buttons ── */
QPushButton#primary {{
    background: {C_ACCENT};
    color: #04121c;
    border: 1px solid {C_ACCENT};
    border-radius: 6px;
    min-height: 32px;
    font-weight: 800;
    font-size: 11px;
    padding: 4px 10px;
}}
QPushButton#primary:hover {{
    background: {C_ACCENT_2};
    border-color: {C_ACCENT_2};
}}
QPushButton#primary:disabled {{
    background: #242a32;
    color: #8592a3;
    border-color: #242a32;
}}
QPushButton#draw {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #4cc2fa, stop:1 #2ea8e6);
    color: #04121c;
    border: 1px solid #5bc8ff;
    border-radius: 7px;
    min-height: 28px;
    font-weight: 800;
    font-size: 11.5px;
    padding: 4px 10px;
}}
QPushButton#draw:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #6fd0ff, stop:1 #35b4f0);
}}
QPushButton#draw:checked {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #fb923c, stop:1 #ea7a1f);
    border-color: #fdba74;
    color: #1b0d02;
}}
QPushButton#ghost {{
    background: #20252d;
    color: {C_MUTED};
    border: 1px solid {C_BORDER};
    border-radius: 5px;
    min-height: 22px;
    font-weight: 600;
    padding: 2px 8px;
}}
QPushButton#ghost:hover {{
    background: #2a3039;
    color: {C_TEXT};
    border-color: #4b5565;
}}
QPushButton#ghost:disabled {{
    background: #161a20;
    color: #7d8898;
    border-color: #232931;
}}

/* ── Method cards ── */
QPushButton#method_card {{
    background: #151a21;
    border: 1px solid {C_BORDER};
    border-radius: 7px;
    padding: 5px 8px;
    text-align: left;
    min-height: 40px;
}}
QPushButton#method_card:hover {{
    border-color: #4b5565;
    background: #19202a;
}}
QPushButton#method_card[active="true"] {{
    background: #0e2637;
    border-color: {C_ACCENT};
}}

QPushButton#theme_btn {{
    background: {C_SURFACE_2};
    color: {C_TEXT};
    border: 1px solid {C_BORDER};
    border-radius: 5px;
    font-size: 13px;
    padding: 0;
}}
QPushButton#theme_btn:hover {{
    border-color: {C_ACCENT};
    background: #2a3039;
}}

/* ── Labels ── */
QLabel#field_label {{
    color: {C_MUTED};
    font-size: 10px;
    background: transparent;
}}
QLabel#hint {{
    color: {C_MUTED};
    font-size: 9px;
    background: transparent;
}}
QLabel#target_hint {{
    color: {C_MUTED};
    font-size: 9px;
    background: transparent;
}}
QLabel#target_hint[state="ready"] {{
    color: {C_TEXT};
    font-size: 10px;
    font-weight: 600;
}}
QLabel#target_hint[state="warn"] {{
    color: {C_WARN};
    font-size: 9px;
}}
QLabel#path_info {{
    color: {C_MUTED};
    font-size: 10px;
    background: transparent;
}}
QLabel#path_info[state="ready"] {{
    color: {C_SUCCESS};
}}
QLabel#path_info[state="drawing"] {{
    color: {C_WARN};
}}
QLabel#buffer_readout {{
    color: #eef3f9;
    font-size: 10px;
    font-weight: 600;
    background: transparent;
}}
QLabel#buffer_legend {{
    color: {C_MUTED};
    font-size: 9px;
    background: transparent;
}}

/* ── Progress + status ── */
QProgressBar {{
    background: #10141a;
    border: 1px solid {C_BORDER};
    border-radius: 3px;
    text-align: center;
    color: {C_TEXT};
    font-size: 9px;
    max-height: 8px;
}}
QProgressBar::chunk {{
    background: {C_ACCENT};
    border-radius: 2px;
}}
QFrame#status_bar {{
    background: #0e1116;
    border-top: 1px solid {C_BORDER};
    min-height: 25px;
    max-height: 25px;
}}
QLabel#status_text {{
    font-size: 10px;
    background: transparent;
    color: {C_MUTED};
}}
QLabel#status_icon {{
    font-size: 12px;
    background: transparent;
}}
"""
    return _theme_hex(s)



# ══════════════════════════════════════════════════════════════════════════════
# Helper widgets
# ══════════════════════════════════════════════════════════════════════════════

def _div():
    f = QFrame()
    f.setObjectName("div")
    f.setFrameShape(QFrame.Shape.HLine)
    return f


def _card(inner_layout, padding=(7, 6, 7, 6), spacing=4):
    f = QFrame()
    f.setObjectName("card")
    inner_layout.setContentsMargins(*padding)
    inner_layout.setSpacing(spacing)
    f.setLayout(inner_layout)
    return f


def _section(text):
    lbl = QLabel(text.upper())
    lbl.setObjectName("section_header")
    return lbl


def _label(text, muted=True):
    lbl = QLabel(text)
    lbl.setObjectName("field_label")
    if not muted:
        lbl.setStyleSheet(f"color:{C_TEXT}; background:transparent;")
    return lbl


def _hint(text):
    lbl = QLabel(text)
    lbl.setObjectName("hint")
    lbl.setWordWrap(True)
    return lbl


def _refresh_property(widget, prop, value):
    """Force Qt style re-evaluation after changing a dynamic property."""
    widget.setProperty(prop, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def _rounded_icon(path, size):
    icon = QIcon(path)
    return icon.pixmap(int(size), int(size))


# ══════════════════════════════════════════════════════════════════════════════
# Toggle group
# ══════════════════════════════════════════════════════════════════════════════

def _dot_icon(color, filled, size=9):
    """Small crisp status dot for the Trace / Edge Snap switches."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    except AttributeError:
        p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(QPen(QColor(color), 1.4))
    p.setBrush(QColor(color) if filled else Qt.BrushStyle.NoBrush)
    p.drawEllipse(QRectF(1.4, 1.4, size - 2.8, size - 2.8))
    p.end()
    return QIcon(pm)


def redo_active_layer(iface):
    """QGIS-native redo on the active layer (what Edit > Redo does)."""
    try:
        layer = iface.activeLayer()
        stack = layer.undoStack() if layer is not None else None
        if stack is not None and stack.canRedo():
            stack.redo()
            return True
    except (AttributeError, TypeError, RuntimeError):
        pass
    return False


class ToggleGroup:
    """A row of exclusive buttons used as a compact segmented control."""

    def __init__(self, items, parent=None, on_change=None, object_name="seg"):
        """
        items: (label, value) or (label, value, {"property": "value", ...})
        """
        self._btns = []
        self._values = []
        self._on_change = on_change
        self._object_name = object_name
        self._layout = QHBoxLayout()
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(3)

        for item in items:
            label, value = item[0], item[1]
            props = item[2] if len(item) > 2 else {}
            btn = QPushButton(label)
            btn.setObjectName(object_name)
            btn.setCheckable(False)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding,
                              QSizePolicy.Policy.Fixed)
            for key, val in props.items():
                btn.setProperty(key, val)
            btn.clicked.connect(lambda _, v=value: self.select(v))
            self._btns.append(btn)
            self._values.append(value)
            self._layout.addWidget(btn)

        if self._values:
            self._selected = self._values[0]
            for btn, v in zip(self._btns, self._values):
                _refresh_property(btn, "active",
                                  "true" if v == self._selected else "false")

    def layout(self):
        return self._layout

    def buttons(self):
        return list(self._btns)

    def select(self, value, notify=True):
        changed = getattr(self, "_selected", None) != value
        self._selected = value
        for btn, v in zip(self._btns, self._values):
            _refresh_property(btn, "active", "true" if v == value else "false")
        if changed and notify and self._on_change is not None:
            try:
                self._on_change(value)
            except (TypeError, AttributeError):
                pass

    def value(self):
        return getattr(self, "_selected",
                       self._values[0] if self._values else None)

    def set_enabled(self, enabled):
        for btn in self._btns:
            btn.setEnabled(bool(enabled))


# ══════════════════════════════════════════════════════════════════════════════
# Method card
# ══════════════════════════════════════════════════════════════════════════════

class MethodCard(QPushButton):
    """A clickable card displaying an alignment method."""

    def __init__(self, title, subtitle, value, parent=None):
        super().__init__(parent)
        self.setObjectName("method_card")
        self._value = value
        self.setCheckable(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(44)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, 6, 9, 6)
        layout.setSpacing(1)

        self._title_lbl = QLabel(title)
        self._title_lbl.setStyleSheet(
            f"font-size:11px; font-weight:700; color:{C_TEXT}; background:transparent;"
        )
        self._sub_lbl = QLabel(subtitle)
        self._sub_lbl.setStyleSheet(
            f"font-size:9px; color:{C_MUTED}; background:transparent;"
        )
        for lbl in (self._title_lbl, self._sub_lbl):
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored,
                              QSizePolicy.Policy.Preferred)
            lbl.setWordWrap(True)
        layout.addWidget(self._title_lbl)
        layout.addWidget(self._sub_lbl)

    def value(self):
        return self._value

    def set_active(self, active: bool):
        _refresh_property(self, "active", "true" if active else "false")
        self._title_lbl.setStyleSheet(
            f"font-size:11px; font-weight:700; "
            f"color:{C_ACCENT_2 if active else C_TEXT}; background:transparent;"
        )
        self._sub_lbl.setStyleSheet(
            f"font-size:9px; color:{'#9dc8e8' if active else C_MUTED}; "
            f"background:transparent;"
        )


# ══════════════════════════════════════════════════════════════════════════════
# Main dock widget
# ══════════════════════════════════════════════════════════════════════════════

class AlignToPathDockWidget(QDockWidget):
    """Align Features to Path — professional digitising panel."""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self._commit_log = []

        self._path_geom = None
        self._prev_tool = None
        self._undo_stack = []          # [(layer, [(fid, QgsGeometry)])]
        self._redo_stack = []          # same shape; filled by Undo
        self._preview_rbs = []
        self._preview_cache = None     # (key, features, layers, results)
        self._task = None              # running AlignTask (background engine)
        self._feat_owner = {}
        self._preview_owner = {}
        self._frozen_feats = []      # read-only neighbour context (C7)
        self._feat_src_hash = {}     # (layer_id, fid) -> source WKB (C12)
        self._syncing_modes = False
        # Tester (geometry diagnostics) state
        self._engine_ctx = None        # inputs of the last engine run
        self._tester_report = None
        self._tester_ctx = None
        self._tester_win = None
        try:
            from . import developer_report as _dr
            _dr.hook_log()
        except Exception as e:                      # noqa: BLE001
            # Diagnostics hook is optional; log instead of failing silently.
            QgsMessageLog.logMessage(
                f"Developer-report log hook unavailable: {str(e)}",
                "AlignFeatures",
                Qgis.Warning
            )
        self._tester_pending = None    # (stage, results, error) of the last run

        self._tool_switch_guard = False
        self._map_tool = AlignmentPathTool(self.canvas)
        try:
            # Keep the Draw Path button honest when the user picks another
            # QGIS tool (vertex tool, add feature, pan ...).
            self.canvas.mapToolSet.connect(self._on_canvas_map_tool_set)
        except (AttributeError, TypeError, RuntimeError):
            pass
        self._map_tool.pathFinished.connect(self._on_path_finished)
        self._map_tool.pathUpdated.connect(self._on_path_updated)
        self._map_tool.drawingCancelled.connect(self._on_drawing_cancelled)
        self._map_tool.traceModeChanged.connect(self._on_tool_trace_changed)
        self._map_tool.constructionModeChanged.connect(
            self._on_tool_construction_changed)
        self._map_tool.curveSideChanged.connect(self._on_tool_curve_side_changed)
        self._map_tool.edgeSnapChanged.connect(self._on_tool_edge_snap_changed)

        # Path-update debounce (the expensive part is re-buffering the path).
        self._pending_path_geom = None
        self._path_preview_timer = QTimer(self)
        self._path_preview_timer.setSingleShot(True)
        self._path_preview_timer.setInterval(40)
        self._path_preview_timer.timeout.connect(self._run_pending_path_preview)

        # Tolerance/unit debounce: keeps dragging the spinner perfectly
        # smooth while still refreshing the corridor almost immediately.
        self._tol_preview_timer = QTimer(self)
        self._tol_preview_timer.setSingleShot(True)
        self._tol_preview_timer.setInterval(110)
        self._tol_preview_timer.timeout.connect(self._refresh_buffer_from_state)

        try:
            self._theme = str(QSettings().value(
                "AlignFeaturesToPath/theme", "dark"))
        except (TypeError, RuntimeError):
            self._theme = "dark"
        if self._theme not in THEMES:
            self._theme = "dark"
        _apply_palette(self._theme)

        self._setup_canvas_visuals()
        self._build_ui()
        self.setStyleSheet(_make_ss())
        self._connect_iface_signals()
        self._refresh_buttons()
        self._update_buffer_labels(None)
        self._sync_mode_controls()

    # ══════════════════════════════════════════════════════════════════════════
    # Canvas visuals
    # ══════════════════════════════════════════════════════════════════════════

    def _make_polygon_band(self, fill, stroke, width, z):
        rb = QgsRubberBand(self.canvas,
                           QgsWkbTypes.GeometryType.PolygonGeometry)
        rb.setColor(fill)
        rb.setStrokeColor(stroke)
        rb.setWidth(int(width))
        try:
            rb.setZValue(float(z))
        except (AttributeError, TypeError, RuntimeError):
            pass
        return rb

    def _make_marker_pair(self, icon_type, size, color, z):
        halo = QgsVertexMarker(self.canvas)
        halo.setIconType(icon_type)
        halo.setIconSize(int(size + 5))
        halo.setPenWidth(3)
        halo.setColor(SNAP_HALO)
        try:
            halo.setZValue(float(z) - 0.1)
        except (AttributeError, TypeError, RuntimeError):
            pass
        halo.setVisible(False)

        main = QgsVertexMarker(self.canvas)
        main.setIconType(icon_type)
        main.setIconSize(int(size))
        main.setPenWidth(2)
        main.setColor(color)
        try:
            main.setZValue(float(z))
        except (AttributeError, TypeError, RuntimeError):
            pass
        main.setVisible(False)
        return halo, main

    def _setup_canvas_visuals(self):
        geom_type = QgsWkbTypes.GeometryType.LineGeometry

        # Tolerance corridor: one soft two-tone ribbon with a single warm
        # outline.  Side bands deliberately have no stroke of their own —
        # drawing three outlines round the same path produced the busy,
        # scalloped look the old preview had.
        transparent = QColor(0, 0, 0, 0)
        self._tol_outer_halo_rb = self._make_polygon_band(
            transparent, QColor(8, 11, 18, 170), 4, Z_BUFFER_BASE - 0.2)
        self._tol_base_rb = self._make_polygon_band(
            transparent, BUFFER_BASE_LINE, 1, Z_BUFFER_BASE)
        self._tol_left_rb = self._make_polygon_band(
            BUFFER_LEFT_FILL, transparent, 1, Z_BUFFER_SIDE)
        self._tol_right_rb = self._make_polygon_band(
            BUFFER_RIGHT_FILL, transparent, 1, Z_BUFFER_SIDE + 0.1)

        # Persistent finished-path overlay (amber with a dark halo).
        self._path_halo_rb, self._path_rb = line_band_pair(
            self.canvas, PATH_HALO, PATH_MAIN, 7, 2)
        try:
            self._path_halo_rb.setZValue(Z_PATH_HALO)
            self._path_rb.setZValue(Z_PATH)
        except (AttributeError, TypeError, RuntimeError):
            pass
        # Reset the helper's generic z-values so path sits above the buffer.
        self._path_halo_rb.reset(geom_type)
        self._path_rb.reset(geom_type)

        self._start_halo, self._start_marker = self._make_marker_pair(
            QgsVertexMarker.IconType.ICON_CIRCLE, 9, START_MARKER, Z_PATH + 1)
        self._end_halo, self._end_marker = self._make_marker_pair(
            QgsVertexMarker.IconType.ICON_BOX, 9, END_MARKER, Z_PATH + 1)

        self._buffer_badge = CanvasBadge(self.canvas)

    # ══════════════════════════════════════════════════════════════════════════
    # UI construction
    # ══════════════════════════════════════════════════════════════════════════

    def _build_ui(self):
        self.setWindowTitle("Align Features")
        self.setMinimumWidth(300)
        self.setMaximumWidth(400)

        root = QWidget()
        root.setObjectName("root")
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setSizePolicy(QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Expanding)

        content = QWidget()
        content.setObjectName("root")
        vbox = QVBoxLayout(content)
        vbox.setContentsMargins(8, 8, 8, 8)
        vbox.setSpacing(5)
        scroll.setWidget(content)

        # ── Brand header ──────────────────────────────────────────────────────
        hero = QFrame()
        hero.setObjectName("hero")
        hero_l = QHBoxLayout(hero)
        hero_l.setContentsMargins(8, 6, 8, 6)
        hero_l.setSpacing(8)

        icon_path = os.path.join(os.path.dirname(__file__), "icon.svg")
        if not os.path.exists(icon_path):
            icon_path = os.path.join(os.path.dirname(__file__), "icon.png")
        brand_icon = QLabel()
        brand_icon.setFixedSize(28, 28)
        brand_icon.setStyleSheet("background:transparent;")
        if os.path.exists(icon_path):
            try:
                brand_icon.setPixmap(_rounded_icon(icon_path, 28))
            except (TypeError, ValueError):
                pass
        hero_l.addWidget(brand_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        brand_text = QVBoxLayout()
        brand_text.setContentsMargins(0, 0, 0, 0)
        brand_text.setSpacing(0)
        title = QLabel("Align Features")
        title.setObjectName("brand_title")
        # Never let the brand text dictate the dock's minimum width — it
        # takes the stretch at normal widths and simply clips if the user
        # drags the dock narrower than the panel's comfortable size.
        author = QLabel(self._author_html())
        self._author_lbl = author
        author.setObjectName("brand_author")
        author.setTextFormat(Qt.TextFormat.RichText)
        for lbl in (title, author):
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored,
                              QSizePolicy.Policy.Preferred)
        brand_text.addWidget(title)
        brand_text.addWidget(author)
        hero_l.addLayout(brand_text, 1)

        chip = QLabel("v14.7.9")
        chip.setObjectName("version_chip")
        chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        hero_l.addWidget(chip, 0, Qt.AlignmentFlag.AlignTop)
        self._btn_theme = QPushButton()
        self._btn_theme.setObjectName("theme_btn")
        self._btn_theme.setFixedSize(26, 22)
        self._btn_theme.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_theme.clicked.connect(self._toggle_theme)
        self._update_theme_button()
        hero_l.addWidget(self._btn_theme, 0, Qt.AlignmentFlag.AlignTop)
        vbox.addWidget(hero)

        # ── 04 · Side & ends ──────────────────────────────────────────────────
        vbox.addWidget(_section("01 · Side & Ends"))
        opts = QGridLayout()
        opts.setContentsMargins(7, 6, 7, 6)
        opts.setHorizontalSpacing(8)
        opts.setVerticalSpacing(4)
        opts.setColumnStretch(1, 1)

        opts.addWidget(_label("Side"), 0, 0)
        self._side_group = ToggleGroup([
            ("Both", SIDE_BOTH, {"side": "both"}),
            ("Left", SIDE_LEFT, {"side": "left"}),
            ("Right", SIDE_RIGHT, {"side": "right"}),
        ], on_change=self._on_side_changed)
        for btn in self._side_group.buttons():
            btn.setToolTip(
                "Which side of the path may move.\n"
                "Both previews two muted tints (teal left, slate blue right).")
        opts.addLayout(self._side_group.layout(), 0, 1)

        opts.addWidget(_label("Ends"), 1, 0)
        self._end_group = ToggleGroup([
            ("Square", END_SQUARE),
            ("Round", END_ROUND),
        ], on_change=self._on_end_changed)
        for btn in self._end_group.buttons():
            btn.setToolTip(
                "How the alignment area ends at the two ends of the path.\n"
                "Square: flat ends - geometry beyond the path ends is never moved.\n"
                "Round: the half-disc around each end is part of the area;\n"
                "vertices inside it are anchored on the end point.")
        opts.addLayout(self._end_group.layout(), 1, 1)

        vbox.addWidget(_card(opts))


        # ── 01 · Path ─────────────────────────────────────────────────────────
        vbox.addWidget(_section("02 · Alignment Path"))

        path_layout = QVBoxLayout()
        path_layout.setContentsMargins(0, 0, 0, 0)
        path_layout.setSpacing(4)

        draw_row = QHBoxLayout()
        draw_row.setSpacing(5)
        self._btn_draw = QPushButton("Draw Path")
        self._btn_draw.setObjectName("draw")
        self._btn_draw.setCheckable(True)
        self._btn_draw.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_draw.setToolTip(
            "Start / stop drawing the alignment path.\n"
            "Left-click adds a vertex.\n"
            "Double-click or Enter finishes.\n"
            "Right-click or Esc cancels."
        )
        self._btn_draw.clicked.connect(self._on_draw_clicked)
        draw_row.addWidget(self._btn_draw, 1)

        self._btn_clear_path = QPushButton("Clear")
        self._btn_clear_path.setObjectName("ghost")
        self._btn_clear_path.setToolTip("Remove the current path and its preview.")
        self._btn_clear_path.clicked.connect(self._clear_path)
        draw_row.addWidget(self._btn_clear_path)
        path_layout.addLayout(draw_row)

        seg_row = QGridLayout()
        seg_row.setContentsMargins(0, 0, 0, 0)
        seg_row.setHorizontalSpacing(7)
        seg_row.setVerticalSpacing(6)
        seg_row.addWidget(_label("Segment"), 0, 0)
        self._construction_group = ToggleGroup([
            ("Line", "line"),
            ("Curve", "curve"),
            ("Arc", "arc"),
        ], on_change=self._on_construction_changed)
        seg_row.addLayout(self._construction_group.layout(), 0, 1)
        for btn, tip in zip(self._construction_group.buttons(), (
            "Straight segments (default).",
            "Tangent curve with a smooth, eased entry (C key).",
            "Exact tangent circular arc — ArcGIS Pro-style (Z key).",
        )):
            btn.setToolTip(tip)
        # Segment selector removed from the UI (C / Z keys still switch
        # between line / curve / arc while drawing).
        self._seg_row_hidden = seg_row

        side_row = QGridLayout()
        side_row.setContentsMargins(0, 0, 0, 0)
        side_row.setHorizontalSpacing(7)
        side_row.addWidget(_label("Curve side"), 0, 0)
        self._curve_side_group = ToggleGroup([
            ("Left", "left", {"side": "left"}),
            ("Right", "right", {"side": "right"}),
        ], on_change=self._on_curve_side_changed)
        self._curve_side_layout = QHBoxLayout()
        self._curve_side_layout.setContentsMargins(0, 0, 0, 0)
        self._curve_side_layout.setSpacing(4)
        self._curve_side_layout.addLayout(self._curve_side_group.layout(), 1)
        key_hint = QLabel("F")
        self._key_hint = key_hint
        self._style_key_hint()
        key_hint.setToolTip("Press F while drawing to flip the arc side.")
        self._curve_side_layout.addWidget(key_hint)
        side_row.addLayout(self._curve_side_layout, 0, 1)
        path_layout.addLayout(side_row)

        # v14.12.4: how a path is finished.
        finish_row = QGridLayout()
        finish_row.setContentsMargins(0, 0, 0, 0)
        finish_row.setHorizontalSpacing(7)
        finish_row.addWidget(_label("Finish"), 0, 0)
        self._finish_group = ToggleGroup([
            ("Double-click", "double"),
            ("One click", "one"),
            ("Auto Align", "auto"),
        ], on_change=self._on_finish_mode_changed)
        for btn, tip in zip(self._finish_group.buttons(), (
                "Draw any number of vertices; a double-click (or Enter) "
                "finishes the path and runs Align at once.",
                "Draw as many vertices as you like. At ANY moment press "
                "Align (button or A key): the path is finished and aligned "
                "in that one click.",
                "Click the start, click the end: the path is finished and "
                "Align runs at once (a straight line, one C / Z arc or one "
                "trace).\nHold Shift while clicking to keep adding "
                "vertices.")):
            btn.setToolTip(tip)
        finish_row.addLayout(self._finish_group.layout(), 0, 1)
        path_layout.addLayout(finish_row)
        try:
            saved = str(QSettings().value(
                "AlignFeaturesToPath/finish_mode", "double"))
        except (TypeError, RuntimeError):
            saved = "double"
        if saved not in ("double", "one", "auto"):
            saved = "double"
        self._finish_group.select(saved, notify=False)
        self._map_tool.finish_mode = saved

        switch_row = QHBoxLayout()
        switch_row.setSpacing(5)
        self._trace_on_icon = _dot_icon(C_ERROR, True)
        self._trace_off_icon = _dot_icon(C_MUTED, False)
        self._snap_on_icon = _dot_icon("#bef264" if _CUR_THEME == "dark" else "#4d7c0f", True)
        self._snap_off_icon = _dot_icon(C_MUTED, False)
        self._btn_trace_mode = QPushButton("Trace")
        self._btn_trace_mode.setObjectName("switch")
        self._btn_trace_mode.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_trace_mode.setIcon(self._trace_off_icon)
        self._btn_trace_mode.setIconSize(QSize(9, 9))
        self._btn_trace_mode.setToolTip(
            "Trace along visible feature edges (T key).\n"
            "Click commits the whole traced polyline at once.\n"
            "Follows the edges of ALL visible layers at once.\n"
            "At a junction, move the cursor toward the branch you want\n"
            "(up / down / left / right) and the trace turns onto it."
        )
        self._btn_trace_mode.clicked.connect(self._on_trace_mode_toggled)
        switch_row.addWidget(self._btn_trace_mode, 1)

        self._btn_edge_snap = QPushButton("Edge Snap")
        self._btn_edge_snap.setObjectName("switch")
        self._btn_edge_snap.setProperty("kind", "snap")
        self._btn_edge_snap.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_edge_snap.setIcon(self._snap_on_icon)
        self._btn_edge_snap.setIconSize(QSize(9, 9))
        self._btn_edge_snap.setToolTip(
            "ArcGIS Pro-style snapping, independent of QGIS's project settings.\n"
            "Snaps to vertices first, then true edge intersections, then\n"
            "the nearest point along an edge."
        )
        self._btn_edge_snap.clicked.connect(self._on_edge_snap_toggled)
        switch_row.addWidget(self._btn_edge_snap, 1)
        path_layout.addLayout(switch_row)

        pill = QFrame()
        pill.setObjectName("path_pill")
        pill_l = QHBoxLayout(pill)
        pill_l.setContentsMargins(8, 3, 8, 3)
        pill_l.setSpacing(6)
        self._path_dot = QLabel("●")
        self._path_dot.setStyleSheet(f"color:{C_MUTED}; background:transparent;")
        self._path_info = QLabel("No path yet — click Draw Path")
        self._path_info.setObjectName("path_info")
        self._path_info.setSizePolicy(QSizePolicy.Policy.Ignored,
                                      QSizePolicy.Policy.Preferred)
        pill_l.addWidget(self._path_dot)
        pill_l.addWidget(self._path_info, 1)
        path_layout.addWidget(pill)

        vbox.addWidget(_card(path_layout))

        # ── 02 · Tolerance ────────────────────────────────────────────────────
        vbox.addWidget(_section("03 · Tolerance"))

        target = QGridLayout()
        target.setContentsMargins(7, 6, 7, 6)
        target.setHorizontalSpacing(8)
        target.setVerticalSpacing(4)
        target.setColumnStretch(1, 1)

        # Target is implicit: Align runs on the visible line/polygon layers
        # (Layers switch below); no layer has to be active.
        hint_row = QHBoxLayout()
        hint_row.setContentsMargins(0, 0, 0, 0)
        hint_row.setSpacing(6)
        hint_row.addWidget(_label("Target"), 0, Qt.AlignmentFlag.AlignVCenter)
        self._target_hint = QLabel()
        self._target_hint.setObjectName("target_hint")
        self._target_hint.setWordWrap(True)
        self._target_hint.setSizePolicy(QSizePolicy.Policy.Ignored,
                                        QSizePolicy.Policy.Preferred)
        hint_row.addWidget(self._target_hint, 1, Qt.AlignmentFlag.AlignVCenter)
        self._target_suffix = _label("layer")
        hint_row.addWidget(self._target_suffix, 0,
                           Qt.AlignmentFlag.AlignVCenter)
        target.addLayout(hint_row, 0, 0, 1, 3)

        # Scope: ArcGIS-Pro-style multi-layer alignment.  "All visible" aligns
        # every visible line/polygon layer in one pass (shared boundaries stay
        # identical across layers); no layer has to be active in the panel.
        scope_row = QHBoxLayout()
        scope_row.setContentsMargins(0, 0, 0, 0)
        scope_row.setSpacing(6)
        scope_row.addWidget(_label("Layers"), 0, Qt.AlignmentFlag.AlignVCenter)
        self._scope_group = ToggleGroup([
            ("All visible", "all"),
            ("Selected features", "features"),
        ], on_change=self._on_scope_changed)
        self._scope_group.select("all", notify=False)
        for btn, tip in zip(self._scope_group.buttons(), (
                "Align every feature of every visible line/polygon layer "
                "that lies inside the tolerance corridor (default).",
                "Align only the features you have selected (any visible "
                "line/polygon layer). Nothing else is touched.")):
            btn.setToolTip(tip)
        scope_row.addLayout(self._scope_group.layout(), 1)

        # v14.12.15: saving to a WFS server in small batches.
        save_row = QHBoxLayout()
        save_row.setContentsMargins(0, 0, 0, 0)
        save_row.setSpacing(6)
        save_row.addWidget(_label("WFS save"), 0, Qt.AlignmentFlag.AlignVCenter)
        self._save_group = ToggleGroup([
            ("Auto batches", "batch"),
            ("Manual", "manual"),
        ])
        sv = str(QSettings().value("AlignFeaturesToPath/wfs_save", "batch"))
        self._save_group.select(sv if sv in ("batch", "manual") else "batch",
                                notify=False)
        for btn, tip in zip(self._save_group.buttons(), (
                "After Align, WFS layers are saved automatically, a few "
                "features per commit (the server limit), with a report per "
                "batch. Other layers stay in edit mode as usual.",
                "Leave every layer in edit mode; you save yourself.")):
            btn.setToolTip(tip)
        save_row.addLayout(self._save_group.layout(), 1)
        self._spin_batch = QSpinBox()
        self._spin_batch.setRange(1, 500)
        try:
            bv = int(QSettings().value("AlignFeaturesToPath/wfs_batch",
                                       DEFAULT_BATCH))
        except (TypeError, ValueError):
            bv = DEFAULT_BATCH
        self._spin_batch.setValue(max(1, min(500, bv)))
        self._spin_batch.setToolTip("Maximum changed features per commit.")
        save_row.addWidget(self._spin_batch)
        scope_box = QVBoxLayout()
        scope_box.setContentsMargins(0, 0, 0, 0)
        scope_box.setSpacing(6)
        scope_box.addLayout(scope_row)
        scope_box.addLayout(save_row)
        target.addLayout(scope_box, 1, 0, 1, 3)

        target.addWidget(_div(), 2, 0, 1, 3)

        tol_lbl = _label("Tolerance")
        tol_lbl.setSizePolicy(QSizePolicy.Policy.Ignored,
                              QSizePolicy.Policy.Preferred)
        target.addWidget(tol_lbl, 3, 0)
        self._spin_tol = QDoubleSpinBox()
        # Free typing: any positive value, up to 6 decimals.  The value is
        # applied when you press Enter / leave the box (not on every key), so
        # typing "0.05" is never clamped or redrawn half-way.
        self._spin_tol.setRange(0.000001, 1000000000.0)
        self._spin_tol.setDecimals(6)
        self._spin_tol.setSingleStep(0.5)
        self._spin_tol.setKeyboardTracking(False)
        self._spin_tol.setMinimumWidth(64)
        self._spin_tol.setSizePolicy(QSizePolicy.Policy.Expanding,
                                     QSizePolicy.Policy.Fixed)
        self._spin_tol.blockSignals(True)
        self._spin_tol.setValue(1.0)
        self._spin_tol.blockSignals(False)
        self._spin_tol.setToolTip(
            "Maximum snap distance. Only features inside this buffer are "
            "aligned, and only vertices within it move.")
        self._spin_tol.valueChanged.connect(self._on_tolerance_changed)
        target.addWidget(self._spin_tol, 3, 1)

        self._combo_unit = QComboBox()
        self._combo_unit.addItems(["m", "ft", "map units"])
        self._combo_unit.setMinimumWidth(58)
        self._combo_unit.setMaximumWidth(82)
        self._combo_unit.setSizePolicy(QSizePolicy.Policy.Preferred,
                                       QSizePolicy.Policy.Fixed)
        self._combo_unit.currentIndexChanged.connect(self._on_unit_changed)
        target.addWidget(self._combo_unit, 3, 2)

        target.addWidget(_div(), 4, 0, 1, 3)

        readout_row = QVBoxLayout()
        readout_row.setContentsMargins(0, 0, 0, 0)
        readout_row.setSpacing(2)
        self._buffer_readout = QLabel("Buffer: draw a path to preview")
        self._buffer_readout.setObjectName("buffer_readout")
        self._buffer_readout.setSizePolicy(QSizePolicy.Policy.Ignored,
                                           QSizePolicy.Policy.Preferred)
        self._buffer_legend = QLabel(legend_html("both"))
        self._buffer_legend.setObjectName("buffer_legend")
        self._buffer_legend.setTextFormat(Qt.TextFormat.RichText)
        self._buffer_legend.setSizePolicy(QSizePolicy.Policy.Ignored,
                                          QSizePolicy.Policy.Preferred)
        readout_row.addWidget(self._buffer_readout, 0)
        readout_row.addWidget(self._buffer_legend, 0,
                              Qt.AlignmentFlag.AlignRight)
        target.addLayout(readout_row, 5, 0, 1, 3)

        vbox.addWidget(_card(target))

        # ── 03 · Method ───────────────────────────────────────────────────────
        vbox.addWidget(_section("04 · Method"))
        method_layout = QVBoxLayout()
        method_layout.setContentsMargins(0, 0, 0, 0)
        method_layout.setSpacing(4)
        self._method_cards = []
        for title, subtitle, value in [
            ("Fit to Path", "Trace near-path edges onto the path", METHOD_FIT),
            ("Preserve Shape", "Keep the shape; snap only vertices inside the buffer", METHOD_PRESERVE),
        ]:
            card = MethodCard(title, subtitle, value)
            card.clicked.connect(lambda _, c=card: self._select_method(c))
            method_layout.addWidget(card)
            self._method_cards.append(card)
        if self._method_cards:
            self._method_cards[0].set_active(True)
        self._active_method_card = self._method_cards[0] if self._method_cards else None
        vbox.addLayout(method_layout)


        # ── Progress + actions ────────────────────────────────────────────────
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setVisible(False)
        vbox.addWidget(self._progress)

        vbox.addWidget(_div())
        hint = _hint("Aligns every feature inside the tolerance corridor.")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        vbox.addWidget(hint)

        act = QHBoxLayout()
        act.setSpacing(5)
        self._btn_preview = QPushButton("Preview")
        self._btn_preview.setObjectName("ghost")
        self._btn_preview.setEnabled(False)
        self._btn_preview.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_preview.setToolTip(
            "Dry run: show the aligned shapes in yellow without editing "
            "the layer.")
        self._btn_preview.clicked.connect(self._run_preview)

        self._btn_undo = QPushButton()
        self._btn_undo.setObjectName("ghost")
        self._btn_undo.setIcon(_history_icon(redo=False))
        self._btn_undo.setIconSize(QSize(16, 16))
        self._btn_undo.setEnabled(False)
        self._btn_undo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_undo.setToolTip("Undo the last Align operation (Ctrl+Z).")
        self._btn_undo.clicked.connect(self._do_undo)

        self._btn_redo = QPushButton()
        self._btn_redo.setObjectName("ghost")
        self._btn_redo.setIcon(_history_icon(redo=True))
        self._btn_redo.setIconSize(QSize(16, 16))
        self._btn_redo.setEnabled(False)
        self._btn_redo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_redo.setToolTip("Redo the Align you just undid (Ctrl+Y).")
        self._btn_redo.clicked.connect(self._do_redo)

        self._btn_align = QPushButton("Align Features")
        self._btn_align.setObjectName("primary")
        self._btn_align.setEnabled(False)
        self._btn_align.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_align.setToolTip(
            "Apply the alignment to the target layer(s).\n"
            "Layers are left in edit mode so you can save or undo.")
        self._btn_align.clicked.connect(self._run_align)

        act.addWidget(self._btn_preview, 1)
        act.addWidget(self._btn_undo, 0)
        act.addWidget(self._btn_redo, 0)
        act.addWidget(self._btn_align, 2)
        # Ghost buttons may clip under an unusually narrow dock; the primary
        # action keeps its full label whenever there is room.
        self._btn_preview.setMinimumWidth(58)
        for btn in (self._btn_undo, self._btn_redo):
            btn.setFixedWidth(36)
        self._btn_align.setMinimumWidth(150)
        self._btn_preview.setSizePolicy(QSizePolicy.Policy.Ignored,
                                        QSizePolicy.Policy.Fixed)
        self._btn_align.setSizePolicy(QSizePolicy.Policy.Ignored,
                                      QSizePolicy.Policy.Fixed)
        vbox.addLayout(act)
        vbox.addWidget(self._build_shortcut_bar())
        vbox.addStretch(1)

        # ── Status bar ────────────────────────────────────────────────────────
        status_bar = QFrame()
        status_bar.setObjectName("status_bar")
        sb = QHBoxLayout(status_bar)
        sb.setContentsMargins(10, 0, 10, 0)
        sb.setSpacing(6)
        self._status_icon = QLabel("●")
        self._status_icon.setObjectName("status_icon")
        self._status_icon.setStyleSheet(
            f"color:{C_MUTED}; background:transparent;")
        self._status_text = QLabel("Ready")
        self._status_text.setObjectName("status_text")
        sb.addWidget(self._status_icon)
        sb.addWidget(self._status_text, 1)
        self._btn_tester = QPushButton("Developer Report")
        self._btn_tester.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_tester.setFixedHeight(17)
        self._btn_tester.setEnabled(False)
        self._btn_tester.setToolTip(
            "Run Preview or Align first, then press this: one self-contained text\n"
            "report (Save / Copy) with everything a developer or AI needs.")
        self._btn_tester.clicked.connect(self._on_tester_clicked)
        sb.addWidget(self._btn_tester)
        self._style_tester_buttons()

        outer.addWidget(scroll, 1)
        outer.addWidget(status_bar)
        self.setWidget(root)

    # ══════════════════════════════════════════════════════════════════════════
    # State & helpers
    # ══════════════════════════════════════════════════════════════════════════

    # ══════════════════════════════════════════════════════════════════════════
    # Theme (dark / light)
    # ══════════════════════════════════════════════════════════════════════════

    def _author_html(self):
        dark = _CUR_THEME == "dark"
        c1 = "#8c9aae" if dark else "#5b6778"
        c2 = "#d3deec" if dark else "#2a3646"
        return (
            f'<span style="color:{c1};font-size:7px;letter-spacing:1.5px;">'
            f'AUTHOR</span>&nbsp;&nbsp;<span style="font-family:\'Palatino '
            f'Linotype\',\'Book Antiqua\',Georgia,Cambria,serif;'
            f'font-style:italic;color:{c2};font-size:12px;'
            f'letter-spacing:0.4px;">Mustafa Elghazaly</span>')

    def _build_shortcut_bar(self):
        """One compact, readable line: M / T / D / A key caps + meaning."""
        bar = QWidget()
        bar.setStyleSheet("background:transparent;")
        h = QHBoxLayout(bar)
        h.setContentsMargins(2, 2, 2, 0)
        h.setSpacing(0)
        self._sc_keys, self._sc_texts = [], []
        items = (
            ("M", "Open / Close", "Show or hide this panel (works anywhere in QGIS)."),
            ("T", "Trace", "Toggle Trace while drawing the path."),
            ("D", "Draw path", "Start / stop drawing the alignment path."),
            ("Z", "Curve", "Switch to the tangent arc (Z curve) while drawing; "
                             "press again for straight lines."),
            ("A", "Align", "Run Align Features (when a path is ready)."),
        )
        h.addStretch(1)
        for n, (key, text, tip) in enumerate(items):
            cell = QWidget()
            cl = QHBoxLayout(cell)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(4)
            k = QLabel(key)
            k.setAlignment(Qt.AlignmentFlag.AlignCenter)
            k.setFixedSize(17, 17)
            t = QLabel(text)
            for w in (cell, k, t):
                w.setToolTip(tip)
            cl.addWidget(k)
            cl.addWidget(t)
            self._sc_keys.append(k)
            self._sc_texts.append(t)
            h.addWidget(cell)
            h.addStretch(1)
        self._style_shortcut_bar()
        return bar

    def _style_shortcut_bar(self):
        try:
            for k in self._sc_keys:
                k.setStyleSheet(
                    f"background:{C_SURFACE_2}; color:{C_TEXT};"
                    f"border:1px solid {C_BORDER}; border-bottom:2px solid {C_BORDER};"
                    "border-radius:3px; font-family:'Segoe UI','Inter',sans-serif;"
                    "font-size:10px; font-weight:800;")
            for t in self._sc_texts:
                t.setStyleSheet(
                    f"background:transparent; color:{C_TEXT};"
                    "font-family:'Segoe UI','Inter',sans-serif;"
                    "font-size:10px; font-weight:600;")
        except (AttributeError, RuntimeError):
            pass

    def _style_tester_buttons(self):
        try:
            self._btn_tester.setStyleSheet(
                f"QPushButton{{background:transparent; border:1px solid {C_BORDER};"
                f"border-radius:3px; color:{C_TEXT}; font-size:9px;"
                "font-weight:600; padding:0 8px;}"
                f"QPushButton:hover{{color:{C_ACCENT}; border-color:{C_ACCENT};}}"
                f"QPushButton:disabled{{color:{C_MUTED}; border-color:{C_BORDER};}}")
        except (AttributeError, RuntimeError):
            pass

    # ══════════════════════════════════════════════════════════════════════════
    # Tester (geometry diagnostics)
    # ══════════════════════════════════════════════════════════════════════════

    def _tester_context(self, stage, results, error=None):
        """Everything the Tester needs, captured NOW (the path is cleared
        right after Align)."""
        c = self._engine_ctx or {}
        try:
            crs = self.canvas.mapSettings().destinationCrs()
            crs_id, geo = crs.authid(), crs.isGeographic()
        except (AttributeError, RuntimeError):
            crs_id, geo = "?", False
        layers = []
        for lyr in (self._scope_layers() or []):
            try:
                layers.append(
                    f"{lyr.name()} [{lyr.crs().authid()}, "
                    f"{lyr.providerType()}, "
                    f"{'editable' if lyr.isEditable() else 'read-only'}]")
            except (AttributeError, RuntimeError):
                pass
        try:
            tol_ui = f"{self._spin_tol.value()} {self._combo_unit.currentText()}"
        except (AttributeError, RuntimeError):
            tol_ui = "?"
        feats = c.get("features")
        if feats is None:
            feats = [f for f, _g in (results or [])]
        return {
            "stage": stage,
            "path": QgsGeometry(c.get("path") or self._path_geom),
            "tol": c.get("tol", 0.0),
            "method": c.get("method", self._get_method()),
            "side": c.get("side", self._get_side()),
            "end_style": c.get("end_style", self._get_end_style()),
            "features": feats,
            "results": results,
            "owner": dict(self._feat_owner),
            "messages": list(c.get("messages") or []),
            "error": error,
            "seconds": c.get("seconds", 0.0),
            "env": {"crs": crs_id, "geographic": geo, "tol_ui": tol_ui,
                    "scope": self._scope_text(), "layers": layers},
        }

    def _scope_text(self):
        try:
            return str(self._scope_group.value())
        except (AttributeError, RuntimeError):
            return "?"

    def _tester_check(self, stage, results, error=None):
        """Remember the last run (cheap). Nothing is analysed or shown until
        the user presses the Tester button."""
        try:
            ctx = self._tester_context(stage, results, error)
        except Exception:                           # noqa: BLE001
            return 0
        self._tester_ctx = ctx
        self._tester_report = None                  # analysed on demand
        self._btn_tester.setEnabled(True)
        return 0

    def _on_tester_clicked(self, _checked=False):
        """تقرير مطور: one self-contained text report (Save / Copy)."""
        if self._tester_ctx is None:
            self._set_status("Developer report: run Preview or Align first",
                             "idle")
            return
        from . import developer_report
        try:
            self._tester_win = developer_report.show_window(
                self, self._tester_ctx)
        except Exception:                           # noqa: BLE001
            import traceback as _tb
            QgsMessageLog.logMessage(
                "Developer report failed:\n" + _tb.format_exc(),
                "AlignFeatures", Qgis.MessageLevel.Warning)
            self._set_status("Developer report failed - see log", "error")

    def _style_key_hint(self):
        self._key_hint.setStyleSheet(
            f"background:{C_SURFACE_2}; border:1px solid {C_BORDER};"
            f"border-radius:3px; color:{C_TEXT}; font-size:9px;"
            f"font-weight:700; padding:1px 5px;")

    def _update_theme_button(self):
        if self._theme == "dark":
            self._btn_theme.setText("\u2600")
            self._btn_theme.setToolTip("Switch to light theme")
        else:
            self._btn_theme.setText("\u263E")
            self._btn_theme.setToolTip("Switch to dark theme")

    def _toggle_theme(self):
        self._theme = "light" if self._theme == "dark" else "dark"
        try:
            QSettings().setValue("AlignFeaturesToPath/theme", self._theme)
        except (TypeError, RuntimeError):
            pass
        self._apply_theme()

    def _apply_theme(self):
        _apply_palette(self._theme)
        self.setStyleSheet(_make_ss())
        self._author_lbl.setText(self._author_html())
        self._style_key_hint()
        self._style_shortcut_bar()
        self._style_tester_buttons()
        self._update_theme_button()
        self._trace_on_icon = _dot_icon(C_ERROR, True)
        self._trace_off_icon = _dot_icon(C_MUTED, False)
        self._snap_on_icon = _dot_icon(
            "#bef264" if _CUR_THEME == "dark" else "#4d7c0f", True)
        self._snap_off_icon = _dot_icon(C_MUTED, False)
        for fn in (
            lambda: self._set_path_state(self._path_info.text(),
                                         self._path_info.property("state") or ""),
            lambda: [c.set_active(c is getattr(self, "_active_method_card", None))
                     for c in self._method_cards],
            self._update_mode_controls,
            self._refresh_buttons,
            lambda: self._update_buffer_labels(self._path_geom),
        ):
            try:
                fn()
            except (AttributeError, TypeError, RuntimeError, ValueError):
                pass
        try:
            self._set_status(self._status_text.text(),
                             getattr(self, "_status_kind", "idle"))
        except (AttributeError, RuntimeError):
            pass
        for w in self.findChildren(QWidget):
            w.style().unpolish(w)
            w.style().polish(w)
        self.update()

    def _set_status(self, text, kind="idle"):
        colors = {
            "idle": C_MUTED,
            "drawing": C_WARN,
            "ready": C_SUCCESS,
            "done": C_SUCCESS,
            "error": C_ERROR,
        }
        self._status_kind = kind
        color = colors.get(kind, C_MUTED)
        self._status_icon.setStyleSheet(
            f"color:{color}; background:transparent;")
        self._status_text.setStyleSheet(
            f"color:{color}; background:transparent; font-size:10px;")
        self._status_text.setText(text)

    def _select_method(self, clicked_card):
        for card in self._method_cards:
            card.set_active(card is clicked_card)
        self._active_method_card = clicked_card

    def _get_method(self):
        if self._active_method_card:
            return self._active_method_card.value()
        return METHOD_FIT

    def _get_side(self):
        return self._side_group.value()

    def _get_end_style(self):
        grp = getattr(self, "_end_group", None)
        return grp.value() if grp is not None else END_SQUARE

    def _refresh_buttons(self, *args):
        if self._task is not None:      # engine running: Align acts as Cancel
            return
        drawing_now = bool(self._btn_draw.isChecked())
        if drawing_now:
            # Mid-drawing: Align is available as soon as there is a segment.
            has_path = self._map_tool.point_count() >= 2
        else:
            has_path = self._path_geom is not None
        ready = has_path and bool(self._scope_layers())
        self._btn_align.setEnabled(bool(ready))
        self._btn_preview.setEnabled(bool(ready) and not drawing_now)
        self._btn_undo.setEnabled(bool(self._undo_stack))
        self._btn_redo.setEnabled(bool(self._redo_stack))
        drawing = bool(self._btn_draw.isChecked())
        self._btn_clear_path.setEnabled(bool(self._path_geom)
                                        and not drawing)
        self._update_target_hint()

    # ── Layer targeting (visible layers; the active layer is irrelevant) ────

    def _connect_iface_signals(self):
        # No dependency on the active layer: only selection and visibility
        # changes matter.
        try:   # selecting / deselecting features changes the scope
            project = QgsProject.instance()
            for lyr in project.mapLayers().values():
                self._hook_selection(lyr)
            project.layersAdded.connect(
                lambda lyrs: [self._hook_selection(l) for l in lyrs])
        except (AttributeError, TypeError, RuntimeError):
            pass
        try:   # layers toggled on/off change what "All visible" covers
            QgsProject.instance().layerTreeRoot().visibilityChanged.connect(
                self._on_active_layer_changed)
        except (AttributeError, TypeError, RuntimeError):
            pass

    def _hook_selection(self, layer):
        try:
            if self._is_alignable(layer):
                layer.selectionChanged.connect(self._on_active_layer_changed)
        except (AttributeError, TypeError, RuntimeError):
            pass

    @staticmethod
    def _is_alignable(layer):
        if layer is None:
            return False
        try:
            geom_type = layer.geometryType()
        except (AttributeError, TypeError, RuntimeError):
            return False
        return geom_type in (QgsWkbTypes.GeometryType.LineGeometry,
                             QgsWkbTypes.GeometryType.PolygonGeometry)

    def _on_scope_changed(self, *_args):
        self._preview_cache = None
        self._refresh_buttons()
        if self._path_geom is not None:
            self._tol_preview_timer.start()

    def _scope_layers(self):
        """Layers Align will work on, according to the Layers scope toggle.

        all      → every visible line/polygon layer in the project
        features → visible layers that have selected features
        The active layer is never consulted: any visible line/polygon layer
        is aligned without having to stand on it.
        """
        mode = self._scope_group.value() if hasattr(self, "_scope_group") \
            else "all"
        layers = []
        try:
            project = QgsProject.instance()
            root = project.layerTreeRoot()
        except (AttributeError, TypeError, RuntimeError):
            project = root = None

        if mode in ("all", "features") and root is not None:
            for node in root.findLayers():
                try:
                    lyr = node.layer()
                    if lyr is None or not node.isVisible() \
                            or not self._is_alignable(lyr):
                        continue
                    if mode == "features" and lyr.selectedFeatureCount() == 0:
                        continue
                    layers.append(lyr)
                except (AttributeError, TypeError, RuntimeError):
                    continue
        return layers

    def _update_target_hint(self):
        layers = self._scope_layers()
        if (not layers and hasattr(self, "_scope_group")
                and self._scope_group.value() == "features"):
            self._target_hint.setText("Select features to align")
            self._target_hint.setToolTip(
                "Select the line/polygon features to align (any visible "
                "layer), or switch Layers to 'All visible'.")
            self._target_suffix.setVisible(False)
            _refresh_property(self._target_hint, "state", "warn")
            return
        if len(layers) > 1:
            names = ", ".join(l.name() for l in layers)
            self._target_hint.setText(f"{len(layers)} layers")
            self._target_hint.setToolTip(f"Align will run on: {names}")
            self._target_suffix.setText("aligned together")
            self._target_suffix.setVisible(True)
            _refresh_property(self._target_hint, "state", "ready")
            return
        self._target_suffix.setText("layer")
        layer = layers[0] if layers else None
        if layer is not None:
            name = layer.name() or "Untitled layer"
            self._target_hint.setText(name)
            self._target_hint.setToolTip(
                f"Align will run on: {name}\n"
                "Make other line / polygon layers visible to align them "
                "together.")
            self._target_suffix.setVisible(True)
            _refresh_property(self._target_hint, "state", "ready")
            return
        self._target_hint.setText("No visible line/polygon layer")
        self._target_hint.setToolTip(
            "Turn on at least one line or polygon layer in the Layers panel. "
            "Every visible layer is aligned; none has to be active.")
        self._target_suffix.setVisible(False)
        _refresh_property(self._target_hint, "state", "warn")

    def _on_active_layer_changed(self, *args):
        self._refresh_buttons()
        if self._path_geom is not None:
            self._tol_preview_timer.start()

    def _to_map_units(self, value, combo):
        """Convert the tolerance to PROJECT-CRS map units (the engine works in
        project CRS).  QgsCoordinateReferenceSystem has no mapUnitsPerMeter(),
        so the old code silently fell back to a factor of 1.0."""
        unit = combo.currentText()
        if unit == "map units":
            return value
        try:
            crs = self.canvas.mapSettings().destinationCrs()
            try:
                meters = Qgis.DistanceUnit.Meters
            except AttributeError:
                meters = QgsUnitTypes.DistanceMeters
            mu_per_m = QgsUnitTypes.fromUnitToUnitFactor(meters, crs.mapUnits())
            if not mu_per_m or mu_per_m <= 0:
                mu_per_m = 1.0
        except (AttributeError, TypeError, ValueError, RuntimeError):
            mu_per_m = 1.0
        return value * mu_per_m if unit == "m" else value * mu_per_m * 0.3048

    def _check_target_editable(self, layer):
        """Return an error string when the layer cannot be edited, else ''."""
        if getattr(layer, "readOnly", lambda: False)():
            return "layer is read-only"
        try:
            caps = layer.dataProvider().capabilities()
            try:
                flag = Qgis.VectorProviderCapability.ChangeGeometries
            except AttributeError:
                flag = QgsVectorDataProvider.ChangeGeometries
            if not (caps & flag):
                return "the data provider does not support geometry edits"
        except (AttributeError, TypeError, RuntimeError):
            pass
        return ""

    # ── Path status / distance formatting ────────────────────────────────────

    @staticmethod
    def _fmt_number(value):
        try:
            return f"{float(value):,.6f}".rstrip("0").rstrip(".")
        except (TypeError, ValueError):
            return str(value)

    def _selection_unit(self):
        return self._combo_unit.currentText()

    def _distance_area(self):
        try:
            crs = self.canvas.mapSettings().destinationCrs()
            da = QgsDistanceArea()
            da.setSourceCrs(crs, QgsProject.instance().transformContext())
            ellipsoid = crs.ellipsoid() or "WGS84"
            da.setEllipsoid(ellipsoid)
            return da
        except (TypeError, AttributeError, ValueError, RuntimeError):
            return None

    def _format_area(self, geom):
        if geom is None or geom.isEmpty():
            return "—"
        da = self._distance_area()
        if da is not None:
            try:
                area = da.measureArea(geom)
                label = QgsUnitTypes.toString(da.areaUnits()).lower()
                if "meter" in label:
                    if area >= 1e6:
                        return f"{area / 1e6:,.2f} km²"
                    return f"{area:,.0f} m²"
                if "feet" in label or "foot" in label:
                    return f"{area:,.0f} ft²"
                if "degree" in label:
                    return f"{area:,.6f} deg²"
                return f"{area:,.2f} {label}"
            except (TypeError, AttributeError, ValueError, RuntimeError):
                pass
        return f"{geom.area():,.1f} map units²"

    def _format_length(self, geom):
        if geom is None or geom.isEmpty():
            return "—"
        da = self._distance_area()
        if da is not None:
            try:
                length = da.measureLength(geom)
                label = QgsUnitTypes.toString(da.lengthUnits()).lower()
                if "meter" in label:
                    if length >= 1000.0:
                        return f"{length / 1000.0:,.2f} km"
                    return f"{length:,.1f} m"
                if "feet" in label or "foot" in label:
                    return f"{length:,.1f} ft"
                if "degree" in label:
                    return f"{length:,.6f}°"
                return f"{length:,.1f} {label}"
            except (TypeError, AttributeError, ValueError, RuntimeError):
                pass
        return f"{geom.length():,.1f} map units"

    def _set_path_state(self, text, state=""):
        self._path_info.setText(text)
        _refresh_property(self._path_info, "state", state)
        dot_colors = {
            "ready": C_SUCCESS,
            "drawing": C_WARN,
            "": C_MUTED,
        }
        self._path_dot.setStyleSheet(
            f"color:{dot_colors.get(state, C_MUTED)}; background:transparent;")

    def _update_mode_controls(self):
        mode = self._map_tool.construction_mode
        self._construction_group.select(mode, notify=False)
        side = self._map_tool.curve_side
        self._curve_side_group.select(side, notify=False)
        curve_active = mode in ("curve", "arc")
        self._curve_side_group.set_enabled(curve_active)
        self._btn_trace_mode.setText("Trace")
        self._btn_trace_mode.setIcon(
            self._trace_on_icon if self._map_tool.trace_mode
            else self._trace_off_icon)
        _refresh_property(self._btn_trace_mode, "active",
                          "true" if self._map_tool.trace_mode else "false")
        self._btn_edge_snap.setText("Edge Snap")
        self._btn_edge_snap.setIcon(
            self._snap_on_icon if self._map_tool.edge_snap_enabled
            else self._snap_off_icon)
        _refresh_property(self._btn_edge_snap, "active",
                          "true" if self._map_tool.edge_snap_enabled else "false")
        self._btn_trace_mode.setToolTip(
            ("Trace mode ON (T toggles).\n" if self._map_tool.trace_mode
             else "Trace mode OFF (T toggles).\n")
            + "Click commits the whole traced polyline at once.\n"
              "Follows all visible layers; at a junction, move toward\n"
              "the branch you want.")
        self._btn_edge_snap.setToolTip(
            ("Edge Snap ON.\n" if self._map_tool.edge_snap_enabled
             else "Edge Snap OFF — no snapping at all.\n")
            + "Vertex → intersection → nearest point along an edge.\n"
              "Independent of QGIS's project snapping settings.")

    def _sync_mode_controls(self):
        self._syncing_modes = True
        try:
            self._update_mode_controls()
        finally:
            self._syncing_modes = False

    # ── Mode callbacks (panel) ───────────────────────────────────────────────

    def _on_construction_changed(self, value):
        if self._syncing_modes:
            return
        self._map_tool.set_construction_mode(value)
        curve_active = value in ("curve", "arc")
        self._curve_side_group.set_enabled(curve_active)
        if self._btn_draw.isChecked():
            label = {"line": "Line", "curve": "Curve", "arc": "Exact arc"}.get(
                value, value)
            self._set_status(f"Drawing · {label}", "drawing")

    def _on_curve_side_changed(self, side):
        if self._syncing_modes:
            return
        self._map_tool.set_curve_side(side)
        if self._btn_draw.isChecked():
            self._set_status(
                f"Drawing · Curve bulges {side}", "drawing")

    def _on_tool_construction_changed(self, mode):
        self._syncing_modes = True
        try:
            self._construction_group.select(mode, notify=False)
            self._curve_side_group.set_enabled(mode in ("curve", "arc"))
            self._curve_side_group.select(
                self._map_tool.curve_side, notify=False)
        finally:
            self._syncing_modes = False
        if self._btn_draw.isChecked():
            label = {"line": "Line", "curve": "Curve", "arc": "Exact arc"}.get(
                mode, mode)
            self._set_status(f"Drawing · {label}", "drawing")

    def _on_tool_curve_side_changed(self, side):
        self._syncing_modes = True
        try:
            self._curve_side_group.select(side, notify=False)
        finally:
            self._syncing_modes = False
        if self._btn_draw.isChecked():
            self._set_status(f"Drawing · Curve bulges {side}", "drawing")

    def _on_tool_trace_changed(self, enabled):
        self._syncing_modes = True
        try:
            self._update_mode_controls()
        finally:
            self._syncing_modes = False
        if enabled:
            self._set_status("Trace ON — follow a visible edge", "drawing")
        elif self._btn_draw.isChecked():
            self._set_status("Trace OFF — freehand line", "drawing")

    def _on_tool_edge_snap_changed(self, enabled):
        self._syncing_modes = True
        try:
            self._update_mode_controls()
        finally:
            self._syncing_modes = False
        if enabled:
            self._set_status("Edge Snap ON", "drawing")
        elif self._btn_draw.isChecked():
            self._set_status("Edge Snap OFF — no snapping", "drawing")

    # ── Toolbar interactions ────────────────────────────────────────────────

    def _on_side_changed(self, value):
        self._buffer_legend.setText(legend_html(side_key(value)))
        if self._pending_path_geom is not None:
            self._path_preview_timer.stop()
            self._run_pending_path_preview()
        elif self._path_geom is not None:
            self._update_tol_preview()
        if self._btn_draw.isChecked():
            self._set_status(f"Drawing · Side: {value}", "drawing")


    def _on_end_changed(self, value):
        if self._pending_path_geom is not None:
            self._path_preview_timer.stop()
            self._run_pending_path_preview()
        elif self._path_geom is not None:
            self._update_tol_preview()
        if self._btn_draw.isChecked():
            self._set_status(f"Drawing · Ends: {value}", "drawing")

    def _on_tolerance_changed(self, *args):
        self._tol_preview_timer.start()

    def _on_unit_changed(self, *args):
        self._tol_preview_timer.start()

    def _on_trace_mode_toggled(self):
        self._map_tool.trace_mode = not self._map_tool.trace_mode
        self._sync_mode_controls()

    def _on_edge_snap_toggled(self):
        self._map_tool.set_edge_snap_enabled(
            not self._map_tool.edge_snap_enabled)
        self._sync_mode_controls()

    # ══════════════════════════════════════════════════════════════════════════
    # Path drawing callbacks
    # ══════════════════════════════════════════════════════════════════════════

    def _on_draw_clicked(self, checked):
        if checked:
            self._clear_preview()
            self._hide_static_path()
            cur = self.canvas.mapTool()
            if cur != self._map_tool:
                self._prev_tool = cur
            self._switch_tool(self._map_tool)
            self._focus_canvas()
            self._btn_draw.setText("Stop Drawing")
            self._btn_draw.setToolTip(
                "Stop drawing. Double-click or Enter finishes and keeps "
                "the path; Esc / right-click cancels.")
            self._set_status("Drawing path — click to add vertices", "drawing")
            self._set_path_state(self._finish_hint(), "drawing")
            self._map_tool.trace_mode = self._map_tool.trace_mode
            self._refresh_buttons()
        else:
            self._leave_draw_tool()
            self._btn_draw.setText("Draw Path")
            self._btn_draw.setToolTip(
                "Start / stop drawing the alignment path.\n"
                "Left-click adds a vertex.\n"
                "Double-click or Enter finishes.\n"
                "Right-click or Esc cancels.")
            if self._path_geom is not None:
                self._show_static_path(self._path_geom)
                self._set_path_state(
                    self._ready_path_text(self._path_geom), "ready")
                self._set_status("Path ready", "ready")
                self._update_tol_preview()
            else:
                self._set_status("Ready", "idle")
                self._set_path_state("No path yet — click Draw Path", "")
            self._refresh_buttons()

    def _switch_tool(self, tool):
        self._tool_switch_guard = True
        try:
            self.canvas.setMapTool(tool)
        except (RuntimeError, TypeError):
            pass
        finally:
            self._tool_switch_guard = False

    def _leave_draw_tool(self):
        """Stop our tool and go back to whatever tool was active before."""
        self._tool_switch_guard = True
        try:
            try:
                self.canvas.unsetMapTool(self._map_tool)
            except (RuntimeError, TypeError):
                pass
            if self._prev_tool:
                try:
                    self.canvas.setMapTool(self._prev_tool)
                except (RuntimeError, TypeError):
                    self._prev_tool = None      # that tool no longer exists
        finally:
            self._tool_switch_guard = False

    def _restore_prev_tool(self):
        if not self._prev_tool:
            return
        self._tool_switch_guard = True
        try:
            self.canvas.setMapTool(self._prev_tool)
        except (RuntimeError, TypeError):
            self._prev_tool = None
        finally:
            self._tool_switch_guard = False

    def _focus_canvas(self):
        try:
            self.canvas.setFocus()
        except (AttributeError, RuntimeError):
            pass

    def _on_canvas_map_tool_set(self, new_tool, old_tool):
        """Another QGIS tool replaced ours: uncheck Draw Path (one click
        re-arms it) instead of leaving a stuck 'Stop Drawing' button."""
        if self._tool_switch_guard or new_tool == self._map_tool:
            return
        if old_tool != self._map_tool or not self._btn_draw.isChecked():
            return
        self._btn_draw.setChecked(False)
        self._btn_draw.setText("Draw Path")
        if self._path_geom is not None:
            self._set_path_state(self._ready_path_text(self._path_geom), "ready")
            self._set_status("Path ready", "ready")
        else:
            self._set_path_state("No path yet — click Draw Path", "")
            self._set_status("Ready", "idle")
        self._refresh_buttons()

    def _rearm_drawing(self):
        """Switch the Draw Path tool back on so the next click starts a new
        path immediately (used after Align, so work can continue)."""
        try:
            if not self._btn_draw.isChecked():
                self._btn_draw.setChecked(True)
                self._on_draw_clicked(True)
            QTimer.singleShot(0, self._focus_canvas)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _ready_path_text(self, geom):
        n = 0
        try:
            n = len(list(geom.vertices()))
        except (TypeError, AttributeError, ValueError, RuntimeError):
            pass
        return f"Path ready · {n} vertices · {self._format_length(geom)}"

    def _on_path_updated(self, geom):
        self._pending_path_geom = geom
        try:
            n_pts = len(list(geom.vertices()))
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            n_pts = 0
        self._set_path_state(f"Drawing · {n_pts} vertices", "drawing")
        self._refresh_buttons()
        if n_pts <= 2:
            self._path_preview_timer.stop()
            self._run_pending_path_preview()
        else:
            self._path_preview_timer.start()

    def _run_pending_path_preview(self):
        geom = self._pending_path_geom
        if geom is None or geom.isEmpty():
            self._clear_buffer_visuals()
            return
        self._render_buffer(geom)

    def _finish_mode_value(self):
        grp = getattr(self, "_finish_group", None)
        return grp.value() if grp is not None else "double"

    def _finish_hint(self):
        if self._finish_mode_value() == "auto":
            return ("Click start, click end - aligns at once "
                    "(Shift = more vertices)")
        if self._finish_mode_value() == "one":
            return ("Click vertices · press Align (A) any time to "
                    "finish and align")
        return "Click to add vertices · Double-click finishes and aligns"

    def _on_finish_mode_changed(self, value):
        self._map_tool.finish_mode = value
        try:
            QSettings().setValue("AlignFeaturesToPath/finish_mode", value)
        except (TypeError, RuntimeError):
            pass
        if self._btn_draw.isChecked():
            self._set_path_state(self._finish_hint(), "drawing")
        self._focus_canvas()

    def _auto_align_after_finish(self):
        """Auto Align: run Align as soon as the path is finished."""
        try:
            if (self._task is None and self._path_geom is not None
                    and self._btn_align.isEnabled()):
                self._run_align()
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _on_path_finished(self, geom):
        self._path_preview_timer.stop()
        self._pending_path_geom = None
        self._path_geom = geom
        self._btn_draw.setChecked(False)
        self._btn_draw.setText("Draw Path")
        self._set_path_state(self._ready_path_text(geom), "ready")
        self._set_status("Path ready", "ready")
        self._restore_prev_tool()
        self._show_static_path(geom)
        self._update_tol_preview()
        self._refresh_buttons()
        # Double-click and Auto Align run Align as soon as the path is
        # finished.  One click waits for the Align button / A key (which can
        # be pressed at any moment, even while still drawing).
        if (self._finish_mode_value() in ("double", "auto")
                and not getattr(self, "_suppress_auto_align", False)):
            QTimer.singleShot(0, self._auto_align_after_finish)

    def _on_drawing_cancelled(self):
        self._path_preview_timer.stop()
        self._pending_path_geom = None
        self._btn_draw.setChecked(False)
        self._btn_draw.setText("Draw Path")
        self._restore_prev_tool()
        if self._path_geom is not None:
            self._show_static_path(self._path_geom)
            self._set_path_state(self._ready_path_text(self._path_geom), "ready")
            self._set_status("Drawing cancelled", "idle")
            self._update_tol_preview()
        else:
            self._clear_path_visuals()
            self._set_path_state("No path yet — click Draw Path", "")
            self._set_status("Ready", "idle")
        self._refresh_buttons()

    def _clear_path(self):
        if self._btn_draw.isChecked():
            self._btn_draw.setChecked(False)
            self._on_draw_clicked(False)
        self._path_geom = None
        self._pending_path_geom = None
        self._path_preview_timer.stop()
        self._tol_preview_timer.stop()
        self._clear_path_visuals()
        self._set_path_state("No path yet — click Draw Path", "")
        self._set_status("Ready", "idle")
        self._refresh_buttons()

    # ══════════════════════════════════════════════════════════════════════════
    # Static path overlay
    # ══════════════════════════════════════════════════════════════════════════

    def _show_static_path(self, geom):
        if geom is None or geom.isEmpty():
            self._hide_static_path()
            return
        pts = [QgsPointXY(v) for v in geom.vertices()]
        fill_line_band(self._path_halo_rb, pts)
        fill_line_band(self._path_rb, pts)
        if pts:
            self._start_halo.setCenter(pts[0])
            self._start_marker.setCenter(pts[0])
            self._start_halo.setVisible(True)
            self._start_marker.setVisible(True)
            self._end_halo.setCenter(pts[-1])
            self._end_marker.setCenter(pts[-1])
            self._end_halo.setVisible(True)
            self._end_marker.setVisible(True)

    def _hide_static_path(self):
        line_type = QgsWkbTypes.GeometryType.LineGeometry
        self._path_halo_rb.reset(line_type)
        self._path_rb.reset(line_type)
        self._start_halo.setVisible(False)
        self._start_marker.setVisible(False)
        self._end_halo.setVisible(False)
        self._end_marker.setVisible(False)

    def _clear_path_visuals(self):
        self._hide_static_path()
        self._clear_buffer_visuals()
        self._preview_cache = None

    # ══════════════════════════════════════════════════════════════════════════
    # Buffer-distance preview
    # ══════════════════════════════════════════════════════════════════════════

    def _set_polygon(self, rb, geom):
        if geom is None or geom.isEmpty():
            rb.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
            return False
        rb.setToGeometry(geom, None)
        return True

    def _refresh_buffer_from_state(self):
        geom = self._pending_path_geom or self._path_geom
        if geom is None or geom.isEmpty():
            self._clear_buffer_visuals()
            return
        self._render_buffer(geom)

    def _render_buffer(self, path_geom):
        """Rebuild the two-tone tolerance corridor and its floating badge."""
        if path_geom is None or path_geom.isEmpty():
            self._clear_buffer_visuals()
            return
        tol = self._to_map_units(self._spin_tol.value(), self._combo_unit)
        if tol <= 0:
            self._clear_buffer_visuals()
            return

        # GEOS cap integer 2 = Flat, 1 = Round.  The engine uses the same
        # caps, so the preview is exactly the area that will be aligned.
        cap = 1 if self._get_end_style() == END_ROUND else 2
        join = _corridor_join(self._get_end_style() == END_ROUND)   # round / mitre
        side = self._get_side()
        key = side_key(side)

        base = None
        left = None
        right = None
        # Display only: a path simplified by 2 % of the tolerance and 8 arc
        # segments look identical on screen but buffer 15-50x faster on the
        # dense paths Trace / Edge Snap produce.  The engine itself always
        # uses the full-resolution path.
        disp = path_geom
        try:
            if path_geom.constGet().nCoordinates() > 60:
                simp = path_geom.simplify(tol * 0.02)
                if simp is not None and not simp.isEmpty():
                    disp = simp
        except (AttributeError, TypeError, RuntimeError):
            disp = path_geom
        seg = 8
        try:
            if key == "both":
                base = _buffer_chunked(disp, tol, cap, join, seg)
                left = _make_side_buffer(disp, tol, cap, join, SIDE_LEFT,
                                         full=base)
                right = _make_side_buffer(disp, tol, cap, join, SIDE_RIGHT,
                                          full=base)
            elif key == "left":
                base = _make_side_buffer(disp, tol, cap, join, SIDE_LEFT,
                                         segments=seg)
                left = base
            else:
                base = _make_side_buffer(disp, tol, cap, join, SIDE_RIGHT,
                                         segments=seg)
                right = base
        except (TypeError, AttributeError, ValueError, RuntimeError):
            self._clear_buffer_visuals()
            return

        self._set_polygon(self._tol_outer_halo_rb, base)
        self._set_polygon(self._tol_base_rb, base)
        self._set_polygon(self._tol_left_rb, left)
        self._set_polygon(self._tol_right_rb, right)

        area_geom = base
        area_text = self._format_area(area_geom)

        side_label = {"both": "Both sides", "left": "Left side",
                      "right": "Right side"}.get(key, side)
        dist_text = f"{self._fmt_number(self._spin_tol.value())} " \
                    f"{self._selection_unit()}"
        self._buffer_readout.setText(f"Buffer {dist_text} · {area_text}")
        self._buffer_legend.setText(legend_html(key))
        self._buffer_legend.setToolTip(
            f"{side_label} will be affected. Area shown is the corridor "
            f"currently drawn.")

        accent = {"left": C_LEFT, "right": C_RIGHT, "both": C_BOTH}.get(
            key, C_BOTH)
        anchor = None
        try:
            if area_geom is not None and not area_geom.isEmpty():
                anchor = area_geom.centroid().asPoint()
        except (TypeError, AttributeError, ValueError, RuntimeError):
            anchor = None
        if anchor is None:
            try:
                anchor = path_geom.interpolate(
                    path_geom.length() / 2.0).asPoint()
            except (TypeError, AttributeError, ValueError, RuntimeError):
                anchor = None

        if anchor is not None:
            self._buffer_badge.set_anchor(anchor)
            self._buffer_badge.set_text(
                f"{dist_text}  ·  {area_text}", QColor(accent))
            self._buffer_badge.setVisible(True)
        else:
            self._buffer_badge.clear()

    def _update_tol_preview(self):
        self._tol_preview_timer.stop()
        if self._path_geom is None:
            self._clear_buffer_visuals()
            return
        self._render_buffer(self._path_geom)

    def _update_buffer_labels(self, geom):
        if geom is None:
            self._buffer_readout.setText("Buffer: draw a path to preview")
            self._buffer_legend.setText(legend_html("both"))
        else:
            self._render_buffer(geom)

    def _clear_buffer_visuals(self):
        polygon = QgsWkbTypes.GeometryType.PolygonGeometry
        for rb in (self._tol_outer_halo_rb, self._tol_base_rb,
                   self._tol_left_rb, self._tol_right_rb):
            rb.reset(polygon)
        try:
            self._buffer_badge.clear()
        except (AttributeError, RuntimeError):
            pass
        if hasattr(self, "_buffer_readout"):
            self._buffer_readout.setText("Buffer: draw a path to preview")
            key = side_key(self._get_side()) if hasattr(self, "_side_group") else "both"
            self._buffer_legend.setText(legend_html(key))

    def _hide_buffer_visuals(self):
        """Remove the corridor from the canvas but keep its readout text.

        Align should leave a clean map: the preview buffer must not stay on
        screen once the operation has run.
        """
        polygon = QgsWkbTypes.GeometryType.PolygonGeometry
        for rb in (self._tol_outer_halo_rb, self._tol_base_rb,
                   self._tol_left_rb, self._tol_right_rb):
            rb.reset(polygon)
        try:
            self._buffer_badge.clear()
        except (AttributeError, RuntimeError):
            pass

    # ══════════════════════════════════════════════════════════════════════════
    # Feature collection
    # ══════════════════════════════════════════════════════════════════════════

    def _get_features(self, layer, tol):
        """Fetch every feature whose geometry intersects the path buffer.

        The bbox is transformed into the layer CRS for the provider query and
        each fetched geometry is transformed into the project CRS so it
        shares one coordinate space with the drawn path.
        """
        if self._path_geom is None:
            return []
        bbox = self._path_geom.boundingBox()
        bbox.grow(tol)
        # v14.12.24 (re-audit N3): the frozen-neighbour margin is 3x the
        # tolerance in MAP units - grow it BEFORE the layer-CRS transform,
        # not after (a degrees CRS made the old margin meaningless).
        fbbox = QgsRectangle(bbox)
        fbbox.grow(3.0 * tol)

        project_crs = self.canvas.mapSettings().destinationCrs()
        layer_crs = layer.crs()
        transform = None
        if layer_crs != project_crs:
            try:
                transform = QgsCoordinateTransform(
                    project_crs, layer_crs, QgsProject.instance()
                )
                if not transform.isValid():
                    raise ValueError("invalid coordinate transform")
                bbox = transform.transformBoundingBox(bbox)
                fbbox = transform.transformBoundingBox(fbbox)
            except (TypeError, AttributeError, ValueError, KeyError,
                    RuntimeError, QgsCsException):
                # v14.12.21: never mix CRSs.  Continuing here used to fetch
                # untransformed (layer-CRS) features and feed them to the
                # engine against a canvas-CRS path, displacing every
                # aligned feature at once.  Skip the layer instead.
                try:
                    self.iface.messageBar().pushMessage(
                        "Align Features",
                        f"Skipped '{layer.name()}': cannot transform between "
                        "its CRS and the project CRS.",
                        level=Qgis.MessageLevel.Critical, duration=10)
                except (AttributeError, RuntimeError):
                    pass
                return []

        # Let the provider apply the rectangle filter (its own spatial index
        # when it has one).  Building a Python QgsSpatialIndex over the whole
        # layer first was O(layer size) on every first align — seconds on a
        # large cadastral layer even when only one feature was near the path.
        if self._scope_group.value() == "features":
            # Only the selected features take part; they are narrowed to the
            # corridor's bounding box here and to the buffer by the engine.
            req = QgsFeatureRequest().setFilterFids(
                list(layer.selectedFeatureIds()))
            feats = []
            for f in layer.getFeatures(req):
                g = f.geometry()
                if g is not None and not g.isEmpty() \
                        and bbox.intersects(g.boundingBox()):
                    feats.append(f)
        else:
            req = QgsFeatureRequest().setFilterRect(bbox)
            req.setFlags(_FLAG_EXACT_INTERSECT)
            feats = list(layer.getFeatures(req))

        # v14.12.23 (audit C12): remember the exact source bytes of every
        # fetched feature (layer CRS, BEFORE the canvas transform below).
        # At apply time each fid is re-fetched and compared; anything that
        # changed underneath the plugin is refused, never overwritten.
        for f in feats:
            try:
                g0 = f.geometry()
                if g0 is not None and not g0.isEmpty():
                    self._feat_src_hash[(layer.id(), f.id())] =                         bytes(g0.asWkb())
            except (AttributeError, TypeError, RuntimeError):
                pass

        # v14.12.23 (audit C7): neighbours just outside the fetched set
        # (unselected in SELECTION scope, or just past the corridor in ALL
        # scope) never reached the engine, so a result could break topology
        # against them unseen.  Fetch them read-only as frozen context: the
        # engine never changes them, but refuses results that would open a
        # gap or grow an overlap against them.
        frozen = []
        try:
            taken = {f.id() for f in feats}
            freq = QgsFeatureRequest().setFilterRect(fbbox)
            freq.setFlags(_FLAG_EXACT_INTERSECT)
            for f in layer.getFeatures(freq):
                if f.id() in taken:
                    continue
                g = f.geometry()
                if g is None or g.isEmpty():
                    continue
                frozen.append(f)
        except (AttributeError, TypeError, RuntimeError):
            frozen = []

        if transform is not None:
            inverse = QgsCoordinateTransform(
                layer_crs, project_crs, QgsProject.instance()
            )
            kept, dropped_crs = [], 0
            for f in feats:
                geom = f.geometry()
                if geom is None or geom.isEmpty():
                    kept.append(f)
                    continue
                try:
                    # v14.12.21: QgsGeometry.transform() returns a non-zero
                    # code on failure WITHOUT raising; the old code kept the
                    # untransformed (layer-CRS) geometry, mixing CRSs inside
                    # the engine.  Drop such a feature instead.
                    if geom.transform(inverse) != 0:
                        raise ValueError("feature transform failed")
                    _require_finite(geom)
                    f.setGeometry(geom)
                    kept.append(f)
                except (TypeError, AttributeError, ValueError, KeyError,
                        RuntimeError, QgsCsException):
                    dropped_crs += 1
            feats = kept
            if frozen:
                kept_fr = []
                for f in frozen:
                    geom = f.geometry()
                    try:
                        if geom.transform(inverse) != 0:
                            raise ValueError("feature transform failed")
                        _require_finite(geom)
                        f.setGeometry(geom)
                        kept_fr.append(f)
                    except (TypeError, AttributeError, ValueError, KeyError,
                            RuntimeError, QgsCsException):
                        continue
                frozen = kept_fr
            if dropped_crs:
                try:
                    self.iface.messageBar().pushMessage(
                        "Align Features",
                        f"{dropped_crs} feature(s) of '{layer.name()}' were "
                        "skipped: their coordinates could not be transformed "
                        "to the project CRS.",
                        level=Qgis.MessageLevel.Warning, duration=8)
                except (AttributeError, RuntimeError):
                    pass

        self._frozen_feats.extend(frozen)
        return feats

    def _get_all_features(self, tol, layers=None):
        """Collect candidate features from every layer in scope.

        ALL features go to the engine in ONE call, so adjacent parcels —
        even when they live in different layers — receive bitwise-identical
        shared boundaries (ArcGIS-Pro-style multi-layer alignment).
        """
        self._feat_owner = {}
        self._frozen_feats = []
        self._feat_src_hash = {}
        if layers is None:
            layers = self._scope_layers()
        all_feats, layers_used = [], []
        for layer in layers:
            feats = self._get_features(layer, tol)
            if not feats:
                continue
            for feat in feats:
                self._feat_owner[id(feat)] = layer
            all_feats.extend(feats)
            layers_used.append((layer, [f.id() for f in feats]))
        return all_feats, layers_used

    # ══════════════════════════════════════════════════════════════════════════
    # Preview (dry run)
    # ══════════════════════════════════════════════════════════════════════════

    def _clear_preview(self):
        for rb in self._preview_rbs:
            rb.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        self._preview_rbs.clear()

    def _on_algo_message(self, level, msg):
        """Surface warnings in the message bar; everything else goes to the log."""
        try:
            if str(level).lower().startswith("warn"):
                self.iface.messageBar().pushMessage(
                    "Align Features", str(msg).strip(),
                    level=Qgis.MessageLevel.Warning, duration=10)
            QgsMessageLog.logMessage(str(msg), "AlignFeatures",
                                     Qgis.MessageLevel.Info)
        except (AttributeError, TypeError, RuntimeError):
            pass

    @staticmethod
    def _layer_revision(layer):
        """Monotonic edit counter for cache validation, when available."""
        try:
            stack = layer.undoStack()
            if stack is not None:
                return stack.index()
        except (AttributeError, TypeError, RuntimeError):
            pass
        try:
            return layer.featureCount()
        except (AttributeError, TypeError, RuntimeError):
            return None

    def _alignment_key(self, layer, features, tol):
        """Everything that changes the alignment result.

        ``layer`` may be one layer or a list of layers."""
        layers = layer if isinstance(layer, (list, tuple)) else [layer]
        try:
            path_key = bytes(self._path_geom.asWkb())
        except (AttributeError, TypeError, RuntimeError):
            path_key = self._path_geom.asWkt().encode("utf-8")
        try:
            # v14.12.21: engine results live in the CANVAS CRS.  Reusing a
            # cached preview after the project CRS changed would apply the
            # wrong back-transform and displace every written feature.
            crs_key = self.canvas.mapSettings().destinationCrs().authid()
        except (AttributeError, RuntimeError):
            crs_key = None
        try:
            # v14.12.23 (audit C10): the undo-stack index does not move for
            # every kind of geometry change (e.g. provider-level writes), so
            # a stale preview could be reused.  Hash the actual geometry
            # content of the candidate features into the key.  The apply
            # path is additionally protected by the per-fid re-fetch in
            # _finish_align (audit C12).
            import hashlib
            hh = hashlib.sha1(usedforsecurity=False)
            for f in features:
                hh.update(str(f.id()).encode("ascii"))
                hh.update(b"\0")
                gg = f.geometry()
                if gg is not None and not gg.isEmpty():
                    hh.update(bytes(gg.asWkb()))
            geoms_key = hh.hexdigest()
        except (AttributeError, TypeError, RuntimeError):
            geoms_key = None
        return (
            tuple((l.id(), self._layer_revision(l)) for l in layers),
            path_key, float(tol), crs_key, geoms_key,
            self._get_method(), self._get_side(), self._get_end_style(),
            tuple(f.id() for f in features),
        )

    def _run_preview(self):
        if self._task is not None:
            return
        self._preview_cache = None
        self._clear_preview()
        layers = self._scope_layers()
        if not layers or not self._path_geom:
            return
        tol = self._to_map_units(self._spin_tol.value(), self._combo_unit)
        features, _layers_used = self._get_all_features(tol, layers)
        if not features:
            self._set_status("No features in range", "error")
            return

        self._start_engine(
            features, tol, "Generating preview",
            lambda results: self._show_preview(
                layers, features, _layers_used, tol, results))

    def _show_preview(self, layer, features, layers_used, tol, results):
        self._tester_check("preview", results)
        # One rubber band for every result: hundreds of separate canvas
        # items made the preview (and every pan/zoom after it) slow.
        geoms = [g for _f, g in results if g is not None and not g.isEmpty()]
        if geoms:
            rb = QgsRubberBand(
                self.canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
            rb.setColor(QColor(255, 212, 59, 46))
            rb.setStrokeColor(QColor(255, 212, 59, 235))
            rb.setWidth(2)
            try:
                rb.setZValue(5.0)
            except (AttributeError, TypeError, RuntimeError):
                pass
            rb.setToGeometry(QgsGeometry.collectGeometry(geoms), None)
            self._preview_rbs.append(rb)

        count = len(results)
        self._preview_owner = dict(self._feat_owner)
        self._preview_cache = (
            self._alignment_key(layer, features, tol),
            features, layers_used, results,
        )
        # v14.12.24 (re-audit N6): an all-refused preview used to say just
        # "0 feature(s)" - say WHY and what to do next.
        if count == 0:
            self._set_status("Preview · 0 feature(s) - all refused", "error")
            self.iface.messageBar().pushMessage(
                "Align Features — Preview",
                "0 feature(s) to align: every candidate was refused by the "
                "safety checks (topology conflicts, side filter or invalid "
                "input), or nothing sits inside the tolerance corridor. "
                "Details are in the log panel; widening the tolerance may "
                "help.",
                level=Qgis.MessageLevel.Warning, duration=8,
            )
            return
        self._set_status(f"Preview · {count} feature(s)", "ready")
        self.iface.messageBar().pushMessage(
            "Align Features — Preview",
            f"{count} feature(s) shown in amber. Click Align Features to apply.",
            level=Qgis.MessageLevel.Info, duration=4,
        )

    # ══════════════════════════════════════════════════════════════════════════
    # Background engine (QgsTask) — keeps QGIS responsive, supports Cancel
    # ══════════════════════════════════════════════════════════════════════════

    def _start_engine(self, features, tol, label, on_results):
        """Run the alignment engine in a worker thread; ``on_results(results)``
        is called on the GUI thread when it finishes successfully."""
        self._progress.setVisible(True)
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._btn_preview.setEnabled(False)
        self._btn_undo.setEnabled(False)
        self._btn_redo.setEnabled(False)
        self._btn_draw.setEnabled(False)
        self._btn_clear_path.setEnabled(False)
        self._btn_align.setText("Cancel")
        self._btn_align.setEnabled(True)
        self._set_status(f"{label}… (background — you can keep working)",
                         "drawing")

        try:
            crs_now = self.canvas.mapSettings().destinationCrs().authid()
        except (AttributeError, RuntimeError):
            crs_now = None
        self._engine_ctx = {
            "path": QgsGeometry(self._path_geom), "tol": tol,
            "features": features, "method": self._get_method(),
            "side": self._get_side(), "end_style": self._get_end_style(),
            "t0": time.time(), "seconds": 0.0, "messages": [],
            "crs": crs_now,   # v14.12.23 (audit C11): refuse a stale apply
        }
        kwargs = dict(
            path_geom=QgsGeometry(self._path_geom),   # private copy
            features=features,
            tolerance=tol,
            offset=0.0,
            method=self._get_method(),
            side=self._get_side(),
            end_style=self._get_end_style(),
            frozen_features=list(getattr(self, "_frozen_feats", []) or []),
        )
        task = AlignTask(
            label, kwargs,
            lambda t, cb=on_results, lb=label: self._on_engine_finished(
                t, cb, lb))
        task.progressChanged.connect(self._on_task_progress)
        self._task = task
        QgsApplication.taskManager().addTask(task)

    def _on_task_progress(self, value):
        try:
            self._progress.setValue(int(value))
        except (RuntimeError, TypeError, ValueError):
            pass

    def _cancel_task(self):
        task = self._task
        if task is not None:
            try:
                task.cancel()
            except (RuntimeError, AttributeError):
                pass
            self._set_status("Cancelling…", "drawing")

    def _on_engine_finished(self, task, on_results, label):
        self._task = None
        self._progress.setVisible(False)
        self._btn_align.setText("Align Features")
        self._btn_draw.setEnabled(True)
        self._refresh_buttons()

        # Engine messages were collected in the worker; show them here.
        for level, msg in task.messages:
            self._on_algo_message(level, msg)
        if self._engine_ctx is not None:
            self._engine_ctx["messages"] = list(task.messages)
            self._engine_ctx["seconds"] = (
                time.time() - self._engine_ctx.get("t0", time.time()))

        if task.was_cancelled:
            self._set_status("Cancelled", "idle")
            return
        if task.error:
            self._set_status("Error — see log", "error")
            QgsMessageLog.logMessage(task.error, "AlignFeatures",
                                     Qgis.MessageLevel.Critical)
            self._tester_check("crash", None, error=task.error)
            return
        if task.results is None:
            self._set_status("Error — see log", "error")
            return
        on_results(task.results)

    # ══════════════════════════════════════════════════════════════════════════
    # Align
    # ══════════════════════════════════════════════════════════════════════════

    def _run_align(self):
        if self._task is not None:          # button is "Cancel" while running
            self._cancel_task()
            return
        # Align pressed while still drawing: finish the path right now, then
        # align it (one click, any time).
        if self._btn_draw.isChecked() and self._map_tool.point_count() >= 2:
            self._suppress_auto_align = True
            try:
                self._map_tool.finish_now()
            finally:
                self._suppress_auto_align = False
        layers = self._scope_layers()
        if not layers or not self._path_geom:
            return

        # Skip layers that cannot be edited (warn), refuse only if none can.
        editable, skipped = [], []
        for lyr in layers:
            problem = self._check_target_editable(lyr)
            if problem:
                skipped.append(f"'{lyr.name()}' ({problem})")
            else:
                editable.append(lyr)
        if skipped:
            self.iface.messageBar().pushMessage(
                "Align Features",
                "Skipped: " + "; ".join(skipped) + ".",
                level=Qgis.MessageLevel.Warning, duration=7)
        if not editable:
            self._set_status("Layer not editable", "error")
            return
        layers = editable

        # The corridor is a drawing aid, not part of the result: remove it as
        # soon as Align starts so the map is clean during and after the run.
        self._hide_buffer_visuals()

        if (self._combo_unit.currentText() != "map units"
                and self.canvas.mapSettings().destinationCrs().isGeographic()):
            self.iface.messageBar().pushMessage(
                "Align Features",
                "Project CRS is geographic (degrees): the metric tolerance is "
                "only approximate. Use a projected (metre) CRS for accurate "
                "results.", level=Qgis.MessageLevel.Warning, duration=8)

        tol = self._to_map_units(self._spin_tol.value(), self._combo_unit)
        features = None
        results = None
        layers_used = None

        # A preview immediately followed by Align with the same settings can
        # reuse the engine output instead of running it twice.
        # v14.12.24 (re-audit C10): the key must be computed from FRESH
        # provider reads, not the cached feature objects - a provider-side
        # change under the cache is invisible in the cached objects' WKB.
        cache = self._preview_cache
        if cache is not None:
            c_key, c_features, c_layers, c_results = cache
            try:
                fresh, fresh_layers = self._get_all_features(tol, layers)
                if fresh:
                    if self._alignment_key(layers, fresh, tol) == c_key:
                        features, layers_used, results = (
                            fresh, c_layers, c_results)
                        self._feat_owner = dict(self._preview_owner)
                    else:
                        # Content changed since the preview: the fresh fetch
                        # is the input for a full engine run below.
                        features, layers_used = fresh, fresh_layers
            except (AttributeError, TypeError, ValueError, RuntimeError):
                features, results = None, None

        if features is None:
            features, layers_used = self._get_all_features(tol, layers)
        self._preview_cache = None

        if not features:
            self._set_status("No features found", "error")
            self.iface.messageBar().pushMessage(
                "Align Features",
                "No features found near the path. Try increasing Tolerance.",
                level=Qgis.MessageLevel.Warning, duration=5,
            )
            return

        if results is None:
            self._start_engine(
                features, tol, "Aligning",
                lambda res: self._finish_align(res, layers_used))
            return

        self._finish_align(results, layers_used)

    def _auto_save_layer(self, lyr):
        """True when this layer is saved in batches after Align (WFS only)."""
        try:
            on = str(self._save_group.value()) == "batch"
            return on and str(lyr.providerType()).upper() == "WFS"
        except (AttributeError, RuntimeError):
            return False

    def _batch_size(self):
        try:
            v = int(self._spin_batch.value())
            QSettings().setValue("AlignFeaturesToPath/wfs_batch", v)
            QSettings().setValue("AlignFeaturesToPath/wfs_save",
                                 str(self._save_group.value()))
            return max(1, v)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return DEFAULT_BATCH

    def _batch_progress(self, i, total, n):
        try:
            self._progress.setVisible(True)
            self._progress.setRange(0, max(total, 1))
            self._progress.setValue(i)
            if i < total:
                self._set_status(f"Saving batch {i + 1}/{total} "
                                 f"({n} feature(s))…", "drawing")
            QApplication.processEvents()
        except (AttributeError, RuntimeError):
            pass

    def _save_chunked(self, lyr, pairs, verify=None):
        """Commit ``pairs`` in batches; report in the message bar and keep
        the full text for the Sweep report."""
        rep = commit_geometries_chunked(
            lyr, pairs, self._batch_size(), self._batch_progress,
            verify=verify)
        lines = format_commit_report(lyr.name(), rep)
        self._commit_log.extend(lines)
        for ln in lines:
            if "FAILED" in ln or ln.startswith("      "):
                QgsMessageLog.logMessage(ln, "AlignFeatures",
                                         Qgis.MessageLevel.Warning)
        nb = len(rep["batches"])
        if rep["failed"] or rep["pending"]:
            bad = ", ".join(str(f) for f in rep["failed"][:12])
            self.iface.messageBar().pushMessage(
                "Align Features - save",
                f"'{lyr.name()}': {len(rep['saved'])} saved, "
                f"{len(rep['failed'])} FAILED (ids {bad}), "
                f"{len(rep['pending'])} not attempted. Failed edits are "
                "still in the edit buffer. Details: Sweep report.",
                level=Qgis.MessageLevel.Critical, duration=15)
        else:
            self.iface.messageBar().pushMessage(
                "Align Features - save",
                f"'{lyr.name()}': {len(rep['saved'])} feature(s) saved in "
                f"{nb} batch(es).",
                level=Qgis.MessageLevel.Success, duration=6)
        return rep

    def _layer_visible(self, lyr):
        try:
            node = QgsProject.instance().layerTreeRoot().findLayer(lyr.id())
            return bool(node is not None and node.isVisible())
        except (AttributeError, RuntimeError, TypeError):
            return None

    def _run_checks(self, results, layers_used, written=None):
        """v14.12.16: build the 'run notes' (stale edits, duplicate layers,
        why features were not modified).  Shown in the message bar and the
        Sweep report.  ``written`` = layers the plugin actually modified."""
        notes = []                     # (code, severity, text)
        all_layers = list(QgsProject.instance().mapLayers().values())
        for lyr, _fids in layers_used:
            n = pending_edit_count(lyr)
            if n:
                notes.append(("PENDING_EDITS", "WARN",
                              f"'{lyr.name()}' already had {n} pending "
                              "uncommitted edit(s) from before this run "
                              "(e.g. a failed commit). They are still in the "
                              "edit buffer and will be saved/committed with "
                              "the next save."))
            for other, why, vis in find_duplicate_layers(
                    lyr, all_layers, self._layer_visible):
                where = ("visible" if vis else
                         "hidden" if vis is False else "visibility unknown")
                notes.append(("DUPLICATE_LAYER", "WARN",
                              f"'{lyr.name()}' [{lyr.providerType()}] and "
                              f"'{other.name()}' [{other.providerType()}] "
                              f"look like the same data ({why}); "
                              f"'{other.name()}' is {where}. Edits go to the "
                              "layer named in 'written to' - check you are "
                              "looking at that one."))
        ctx = self._engine_ctx or {}
        feats = ctx.get("features") or [f for f, _g in (results or [])]
        try:
            why = diagnose_unchanged(
                feats, results, ctx.get("path") or self._path_geom,
                float(ctx.get("tol") or 0.0),
                ctx.get("side", self._get_side()),
                lambda f: self._feat_owner.get(id(f)))
        except (AttributeError, TypeError, ValueError, RuntimeError):
            why = []
        for w in why:
            notes.append((w["code"], "INFO",
                          f"'{w['layer']}' #{w['fid']} not modified: "
                          f"{w['text']}"))
        if written:
            notes.append(("WRITTEN_TO", "INFO",
                          "Results written to: " + ", ".join(written)))
        return notes, why

    def _report_run_notes(self, notes, why, results, written=None):
        warn = [n for n in notes if n[1] == "WARN"]
        try:
            if self._tester_ctx is not None:
                self._tester_ctx["run_notes"] = list(notes)
                self._tester_report = None
        except (AttributeError, TypeError):
            pass
        for code, _sev, text in warn:
            QgsMessageLog.logMessage(text, "AlignFeatures",
                                     Qgis.MessageLevel.Warning)
            self.iface.messageBar().pushMessage(
                "Align Features", text,
                level=Qgis.MessageLevel.Warning, duration=14)
        if not results and why:
            counts = {}
            for w in why:
                counts[w["code"]] = counts.get(w["code"], 0) + 1
            first = why[0]
            summary = "; ".join(f"{n} x {c}" for c, n in counts.items())
            self.iface.messageBar().pushMessage(
                "Align Features - nothing moved",
                f"{len(why)} feature(s) in range, none modified ({summary}). "
                f"Example: '{first['layer']}' #{first['fid']}: "
                f"{first['text']}. Full list in the Sweep report.",
                level=Qgis.MessageLevel.Warning, duration=15)
        elif not results:
            self.iface.messageBar().pushMessage(
                "Align Features - nothing moved",
                "No feature was in range of the path (nothing intersects "
                "the tolerance corridor). Check the tolerance and that the "
                "right layers are visible.",
                level=Qgis.MessageLevel.Warning, duration=12)

    def _conform_results(self, results):
        """v14.12.15: make every result match its layer's single/multi-part
        type BEFORE it is written (a WFS rejects a mismatch at commit).  A
        result that cannot be converted without real loss is dropped, so the
        feature keeps its original shape.  Returns (results, notes) where
        notes = [(layer_name, fid, kind, detail)]."""
        out, notes = [], []
        for feat, geom in results:
            lyr = self._feat_owner.get(id(feat))
            try:
                wkb = lyr.wkbType() if lyr is not None else None
            except (AttributeError, RuntimeError):
                wkb = None
            if wkb is None:
                out.append((feat, geom))
                continue
            g, kind, detail = conform_geometry_to_type(wkb, geom)
            name = lyr.name()
            if kind == "kept_original" or g is None:
                notes.append((name, feat.id(), "kept_original", detail))
                continue
            if kind == "converted":
                notes.append((name, feat.id(), "converted", detail))
            out.append((feat, g))
        kept = [n for n in notes if n[2] == "kept_original"]
        conv = [n for n in notes if n[2] == "converted"]
        if conv:
            QgsMessageLog.logMessage(
                f"{len(conv)} feature(s) converted to the layer's geometry "
                "type before writing.", "AlignFeatures",
                Qgis.MessageLevel.Info)
        if kept:
            ids = ", ".join(str(n[1]) for n in kept[:10])
            more = f" (+{len(kept) - 10} more)" if len(kept) > 10 else ""
            self.iface.messageBar().pushMessage(
                "Align Features",
                f"{len(kept)} feature(s) kept their ORIGINAL shape because "
                f"the result did not fit the layer's geometry type "
                f"(single/multi-part): ids {ids}{more}. See the Sweep report.",
                level=Qgis.MessageLevel.Warning, duration=12)
        return out, notes

    def _source_changed(self, lyr, fid):
        """v14.12.23 (audit C12): True when the feature in ``lyr`` no
        longer matches the source bytes the engine read (changed or
        deleted since) - such a result must be refused, never written."""
        src = self._feat_src_hash.get((lyr.id(), fid))
        if src is None:
            return False
        try:
            lf = lyr.getFeature(fid)
            cur = (bytes(lf.geometry().asWkb())
                   if lf.isValid() and lf.hasGeometry() else None)
        except (AttributeError, TypeError, ValueError,
                KeyError, RuntimeError):
            cur = None
        return cur != src

    def _finish_align(self, results, layers_used):
        """Write the engine output into the layer(s) (GUI thread)."""
        # Check BEFORE writing: the path is cleared right after Align, and
        # the report needs it.  Nothing is blocked - Undo still works.
        conform_notes = []
        if results:
            results, conform_notes = self._conform_results(results)
        if results:
            self._tester_check("align", results)
            try:
                if self._tester_ctx is not None:
                    self._tester_ctx["conform"] = list(conform_notes)
            except (AttributeError, TypeError):
                pass
        if not results:
            self._progress.setVisible(False)
            try:
                if self._tester_ctx is None:
                    self._tester_check("align", [])
                _n, _w = self._run_checks([], layers_used)
                self._report_run_notes(_n, _w, [])
            except (AttributeError, TypeError, ValueError, RuntimeError):
                pass
            self._clear_path()
            self._rearm_drawing()
            self._set_status("Nothing changed", "idle")
            return

        # v14.12.23 (audit C11): the engine computed results in the CANVAS
        # CRS captured at engine-start.  If the project CRS changed since,
        # the back-transform pair no longer matches and every written
        # feature would be displaced.  Refuse the whole write.
        try:
            _ctx_crs = (self._engine_ctx or {}).get("crs")
            _now_crs = self.canvas.mapSettings().destinationCrs().authid()
        except (AttributeError, RuntimeError):
            _ctx_crs = _now_crs = None
        if _ctx_crs and _now_crs and _ctx_crs != _now_crs:
            self.iface.messageBar().pushMessage(
                "Align Features",
                "The project CRS changed since the alignment was computed - "
                "the results were discarded and NOTHING was written. "
                "Run Align again.",
                level=Qgis.MessageLevel.Critical, duration=12)
            QgsMessageLog.logMessage(
                "Project CRS changed between engine run and apply "
                f"({_ctx_crs} -> {_now_crs}); results discarded, nothing "
                "written.", "AlignFeatures", Qgis.MessageLevel.Critical)
            self._set_status("CRS changed - results discarded", "error")
            self._progress.setVisible(False)
            self._refresh_buttons()
            return

        try:
            self._pre_notes, self._pre_why = self._run_checks(results, layers_used)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            self._pre_notes, self._pre_why = [], []

        # ── Undo snapshot (per layer, back in layer CRS) ───────────────
        # v14.12.21: the snapshot is read straight from the layer (always
        # layer CRS, byte-exact).  The old code back-transformed the fetched
        # canvas-CRS geometry: rounding noise on Undo, and a failed transform
        # silently stored canvas-CRS coordinates that Undo would write into
        # the layer.
        undo_entries = {}
        for lyr, fid_list in layers_used:
            undo_entries[id(lyr)] = (lyr, [])

        for feat, new_geom in results:
            fid = feat.id()
            for lyr, fid_list in layers_used:
                if self._feat_owner.get(id(feat)) is lyr:
                    old_geom = None
                    try:
                        lf = lyr.getFeature(fid)
                        if lf.isValid() and lf.hasGeometry():
                            old_geom = QgsGeometry(lf.geometry())
                    except (TypeError, AttributeError, ValueError,
                            KeyError, RuntimeError):
                        old_geom = None
                    if old_geom is not None:
                        undo_entries[id(lyr)][1].append((fid, old_geom))
                    break

        self._redo_stack = []           # a new Align voids Redo
        group = [(lyr, list(snapshot))
                 for lyr, snapshot in undo_entries.values() if snapshot]
        if group:
            self._undo_stack.append(group)     # one step = all layers
        if len(self._undo_stack) > 5:
            self._undo_stack = self._undo_stack[-5:]

        # ── Apply per layer ────────────────────────────────────────────
        self._commit_log = []
        total_count = 0
        modified_layer_names = []
        had_failure = False      # v14.12.23 (C13): downgrade the final message
        # v14.12.24 (re-audit P2): a partial write failure must not leave
        # SOME layers aligned and others not - roll back every layer this
        # run already wrote, using the pre-align snapshot.  Deliberate
        # per-feature refusals (C12 stale, C13 foreign edits) stay as they
        # are: they are safety refusals, not write failures.
        rollback_needed = False
        written_this_run = []    # (lyr, snapshot [(fid, geom)], written fids, auto_save)
        project_crs = self.canvas.mapSettings().destinationCrs()
        for lyr, fid_list in layers_used:
            try:
                # v14.12.21: the layer may have been removed from the project
                # while the engine ran - touching it then raises RuntimeError.
                layer_alive = lyr.crs() is not None
            except RuntimeError:
                layer_alive = False
            if not layer_alive:
                QgsMessageLog.logMessage(
                    "A layer was removed while aligning - its results were "
                    "discarded (nothing written).",
                    "AlignFeatures", Qgis.MessageLevel.Warning)
                continue
            layer_results = [
                (feat, new_geom) for feat, new_geom in results
                if self._feat_owner.get(id(feat)) is lyr
            ]
            # v14.12.23 (audit C12): re-fetch every target fid and compare
            # with the source bytes the engine read.  A feature that was
            # changed or deleted by someone/something else since then is
            # REFUSED - overwriting it would silently destroy that edit.
            verified, stale = [], 0
            for feat, new_geom in layer_results:
                if self._source_changed(lyr, feat.id()):
                    stale += 1
                else:
                    verified.append((feat, new_geom))
            layer_results = verified
            if stale:
                had_failure = True
                self.iface.messageBar().pushMessage(
                    "Align Features",
                    f"{stale} feature(s) of '{lyr.name()}' were changed or "
                    "deleted outside the plugin since the alignment was "
                    "computed - they were NOT overwritten. Run Align again "
                    "to include them.",
                    level=Qgis.MessageLevel.Critical, duration=12)
                QgsMessageLog.logMessage(
                    f"Layer '{lyr.name()}': {stale} result(s) refused - "
                    "source feature changed or deleted since the engine "
                    "run.", "AlignFeatures", Qgis.MessageLevel.Critical)
            if not layer_results:
                continue
            # v14.12.23 (audit C13): the WFS batch save COMMITS the layer.
            # If it carries unsaved edits from anywhere else, those would be
            # committed to the server together with the alignment, mixed in
            # the same transaction.  Refuse until the user saves or
            # discards them.  (Edit-buffer layers stay the user's choice:
            # nothing is committed there.)
            if self._auto_save_layer(lyr):
                try:
                    foreign_pending = lyr.isModified()
                except (AttributeError, RuntimeError):
                    foreign_pending = False
                if foreign_pending:
                    had_failure = True
                    self.iface.messageBar().pushMessage(
                        "Align Features",
                        f"'{lyr.name()}' has UNSAVED edits not made by this "
                        "tool - the batch save would commit them to the "
                        "server together with the alignment. Save or "
                        "discard them first; the layer was NOT changed.",
                        level=Qgis.MessageLevel.Critical, duration=15)
                    self._commit_log.append(
                        f"Layer '{lyr.name()}': NOT WRITTEN - foreign "
                        "unsaved edits present; batch save refused.")
                    continue
            layer_crs = lyr.crs()
            if layer_crs != project_crs:
                back_transform = None
                try:
                    back_transform = QgsCoordinateTransform(
                        project_crs, layer_crs, QgsProject.instance()
                    )
                    if not back_transform.isValid():
                        raise ValueError("invalid coordinate transform")
                except (TypeError, AttributeError, ValueError,
                        KeyError, RuntimeError, QgsCsException):
                    back_transform = None
                if back_transform is None:
                    # v14.12.21: NEVER write canvas-CRS geometry into a
                    # layer with a different CRS - that displaced every
                    # aligned feature at once (features "disappeared").
                    # The old code swallowed this with `except: pass` and
                    # wrote the untransformed results.  Skip the layer.
                    # v14.12.24 (re-audit P2): a hard failure - every layer
                    # already written by this run is rolled back below.
                    rollback_needed = True
                    self.iface.messageBar().pushMessage(
                        "Align Features",
                        f"'{lyr.name()}' was NOT changed: results could not "
                        "be transformed back to the layer CRS. Nothing was "
                        "written.",
                        level=Qgis.MessageLevel.Critical, duration=15)
                    QgsMessageLog.logMessage(
                        f"Layer '{lyr.name()}': back-transform to layer CRS "
                        f"unavailable - {len(layer_results)} result(s) "
                        "discarded, layer untouched.",
                        "AlignFeatures", Qgis.MessageLevel.Critical)
                    self._commit_log.append(
                        f"Layer '{lyr.name()}': NOT WRITTEN - back-transform "
                        "to layer CRS failed; layer left untouched.")
                    continue
                safe_bt, refused_bt = [], 0
                for feat, new_geom in layer_results:
                    bt = _back_transform_exact(
                        new_geom, feat.geometry(), lyr, feat.id(),
                        back_transform)
                    if bt is None:
                        refused_bt += 1
                    else:
                        safe_bt.append((feat, bt))
                layer_results = safe_bt
                if refused_bt:
                    had_failure = True
                    self.iface.messageBar().pushMessage(
                        "Align Features",
                        f"{refused_bt} feature(s) of '{lyr.name()}' kept "
                        "their original shape: the back-transform to the "
                        "layer CRS failed for them.",
                        level=Qgis.MessageLevel.Warning, duration=10)
            if not lyr.isEditable() and not lyr.startEditing():
                rollback_needed = True      # v14.12.24 (re-audit P2)
                self.iface.messageBar().pushMessage(
                    "Align Features",
                    f"Could not switch '{lyr.name()}' to edit mode.",
                    level=Qgis.MessageLevel.Critical, duration=8)
                continue
            command = False
            auto_save = self._auto_save_layer(lyr)
            if not auto_save:
                try:
                    lyr.beginEditCommand(self.tr("Align Features"))
                    command = True
                except (AttributeError, TypeError, RuntimeError):
                    pass
            # Safety net (v14.12.10): never write an empty / null geometry -
            # that would make a feature vanish from the map. Such a result is
            # skipped and the feature keeps its original shape.
            safe_results, dropped = [], 0
            for feat, new_geom in layer_results:
                try:
                    bad = (new_geom is None or new_geom.isNull()
                           or new_geom.isEmpty())
                except (AttributeError, TypeError, RuntimeError):
                    bad = True
                if bad:
                    dropped += 1
                else:
                    safe_results.append((feat, new_geom))
            layer_results = safe_results
            if dropped:
                had_failure = True
                self.iface.messageBar().pushMessage(
                    "Align Features",
                    f"{dropped} feature(s) of '{lyr.name()}' were left "
                    "unchanged because the result geometry was empty.",
                    level=Qgis.MessageLevel.Warning, duration=8)
            # v14.12.24 (re-audit N4): verify each fid's source bytes INSIDE
            # the write loop itself, not only in the pre-check above.
            verify = (lambda fid, _l=lyr: not self._source_changed(_l, fid))
            layer_write_failed = False
            written_fids = []
            count = 0
            try:
                if auto_save:
                    srep = self._save_chunked(
                        lyr, [(f.id(), g) for f, g in layer_results],
                        verify=verify)
                    count = len(srep["saved"])
                    written_fids = list(srep["saved"])
                    if srep.get("failed") or srep.get("pending"):
                        had_failure = True
                        layer_write_failed = True
                else:
                    count, _info = apply_results_conformed(
                        lyr, layer_results, verify=verify)
                    written_fids = list((_info or {}).get("written") or [])
                    if (_info or {}).get("failed"):
                        had_failure = True
                        layer_write_failed = True
                    # v14.12.23 (audit P5): say exactly WHICH features were
                    # converted between single/multi-part on write.
                    _det = (_info or {}).get("converted_details") or []
                    if _det:
                        _ids = ", ".join(str(d[0]) for d in _det[:8])
                        _more = (f" (+{len(_det) - 8} more)"
                                 if len(_det) > 8 else "")
                        self.iface.messageBar().pushMessage(
                            "Align Features",
                            f"{len(_det)} feature(s) of '{lyr.name()}' were "
                            "converted to the layer's single/multi-part "
                            f"type on write: ids {_ids}{_more}.",
                            level=Qgis.MessageLevel.Info, duration=10)
            except (AttributeError, TypeError, ValueError,
                    RuntimeError) as exc_w:
                # v14.12.24 (re-audit P2): a write that throws mid-layer is
                # a partial failure - mark for rollback instead of letting
                # it escape the dialog.
                layer_write_failed = True
                had_failure = True
                QgsMessageLog.logMessage(
                    f"Write to '{lyr.name()}' failed partway: {exc_w}",
                    "AlignFeatures", Qgis.MessageLevel.Critical)
            finally:
                if command:
                    try:
                        lyr.endEditCommand()
                    except (AttributeError, TypeError, RuntimeError):
                        pass
            if layer_write_failed:
                rollback_needed = True
            if written_fids:
                _snap = undo_entries.get(id(lyr), (lyr, []))[1]
                written_this_run.append((lyr, list(_snap),
                                         list(written_fids), auto_save))
            total_count += count
            if count:
                modified_layer_names.append(f"'{lyr.name()}' ({count})")

        # v14.12.24 (re-audit P2): all-or-nothing across layers on a hard
        # write failure - restore every layer this run already changed.
        if rollback_needed and written_this_run:
            rolled_names = []
            rollback_errors = []
            for lyr_w, snapshot_w, fids_w, auto_save_w in written_this_run:
                old_of = {fid: g for fid, g in snapshot_w}
                restored = 0
                try:
                    if not lyr_w.isEditable():
                        lyr_w.startEditing()
                    for fid_w in fids_w:
                        old_g = old_of.get(fid_w)
                        if old_g is not None and lyr_w.changeGeometry(
                                fid_w, old_g):
                            restored += 1
                    if auto_save_w:
                        ok_rb, err_rb = safe_commit(lyr_w)
                        if not ok_rb:
                            raise RuntimeError(
                                err_rb or "rollback commit failed")
                    rolled_names.append(f"'{lyr_w.name()}' ({restored})")
                except (AttributeError, TypeError, ValueError,
                        RuntimeError) as exc_rb:
                    rollback_errors.append(f"'{lyr_w.name()}': {exc_rb}")
                    QgsMessageLog.logMessage(
                        f"Rollback of '{lyr_w.name()}' incomplete: {exc_rb}",
                        "AlignFeatures", Qgis.MessageLevel.Critical)
            if group and self._undo_stack and self._undo_stack[-1] is group:
                self._undo_stack.pop()
            had_failure = True
            if rolled_names:
                self.iface.messageBar().pushMessage(
                    "Align Features",
                    "The write failed partway, so every change from this "
                    "run was rolled back: " + ", ".join(rolled_names) +
                    ". Nothing was left half-written.",
                    level=Qgis.MessageLevel.Critical, duration=15)
            if rollback_errors:
                self.iface.messageBar().pushMessage(
                    "Align Features",
                    "ROLLBACK INCOMPLETE for: "
                    + "; ".join(rollback_errors)
                    + " - do NOT save those layers; use layer Undo.",
                    level=Qgis.MessageLevel.Critical, duration=20)
            self._commit_log.append(
                "ROLLBACK (P2): partial write failure - restored: "
                + (", ".join(rolled_names) or "none")
                + (("; incomplete: " + "; ".join(rollback_errors))
                   if rollback_errors else ""))
            total_count = 0
            modified_layer_names = []

        try:
            self._report_run_notes(
                self._pre_notes + [("WRITTEN_TO", "INFO",
                                    "Results written to: "
                                    + (", ".join(modified_layer_names)
                                       or "no layers"))],
                self._pre_why, results)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            pass
        if self._commit_log:
            try:
                if self._tester_ctx is not None:
                    self._tester_ctx["commit_log"] = list(self._commit_log)
                    self._tester_report = None
            except (AttributeError, TypeError):
                pass

        # The result is in the layer now: consume the path so neither the
        # tolerance corridor nor the drawn path overlay stays on the map.
        self._clear_path()
        # Stay in alignment mode: draw tool armed for the next path.
        self._rearm_drawing()

        if total_count == 0:
            # nothing was written, so there is nothing to undo either
            if group and self._undo_stack and self._undo_stack[-1] is group:
                self._undo_stack.pop()
            self._set_status("Nothing was written", "error")
            self.iface.messageBar().pushMessage(
                "Align Features",
                "No feature could be updated (see the log panel).",
                level=Qgis.MessageLevel.Warning, duration=7)
            self._progress.setVisible(False)
            self._refresh_buttons()
            return
        done_msg = f"Done — {total_count} feature(s) aligned"
        self._set_status(done_msg, "done")
        layers_str = (", ".join(modified_layer_names)
                      if modified_layer_names else "no layers")
        self.iface.messageBar().pushMessage(
            "Align Features",
            f"{total_count} feature(s) updated on {layers_str}. "
            + ("Saved to the server in batches (see the save report). "
               "Ctrl+Z / Ctrl+Y re-save in batches."
               if self._commit_log else
               "Layer(s) in edit mode — save to commit, Ctrl+Z to undo, Ctrl+Y to redo.")
            + (" Some features were skipped, refused or failed - see the "
               "messages above and the log." if had_failure else ""),
            level=(Qgis.MessageLevel.Warning if had_failure
                   else Qgis.MessageLevel.Success), duration=8,
        )
        self._progress.setVisible(False)
        self._refresh_buttons()

    # ══════════════════════════════════════════════════════════════════════════
    # Undo
    # ══════════════════════════════════════════════════════════════════════════

    def _swap_geometries(self, layer, snapshot, label):
        """Write ``snapshot`` [(fid, geometry)] into ``layer`` as ONE edit
        command (so QGIS's own Ctrl+Z / Ctrl+Y treat it as a single step) and
        return ``(count, opposite)`` where ``opposite`` holds what was in the
        layer before, i.e. the snapshot that reverses this step."""
        if self._auto_save_layer(layer):
            opp = []
            for fid, _g in snapshot:
                try:
                    cur = layer.getFeature(fid)
                    if cur.isValid():
                        opp.append((fid, QgsGeometry(cur.geometry())))
                except (AttributeError, TypeError, RuntimeError):
                    pass
            self._commit_log = []
            srep = self._save_chunked(
                layer, [(fid, QgsGeometry(g)) for fid, g in snapshot])
            done = set(srep["saved"])
            return len(done), [(f, g) for f, g in opp if f in done]
        if not layer.isEditable():
            layer.startEditing()
        command = False
        try:
            layer.beginEditCommand(label)
            command = True
        except (AttributeError, TypeError, RuntimeError):
            pass
        count = 0
        opposite = []
        try:
            for fid, geom in snapshot:
                try:
                    cur = layer.getFeature(fid)
                    cur_geom = (QgsGeometry(cur.geometry())
                                if cur.isValid() else None)
                except (AttributeError, TypeError, RuntimeError):
                    cur_geom = None
                if layer.changeGeometry(fid, QgsGeometry(geom)):
                    count += 1
                    if cur_geom is not None:
                        opposite.append((fid, cur_geom))
        finally:
            if command:
                try:
                    if count:
                        layer.endEditCommand()
                    else:
                        layer.destroyEditCommand()
                except (AttributeError, TypeError, RuntimeError):
                    pass
        if count:
            layer.triggerRepaint()
        return count, opposite

    def _history_step(self, source, target, verb, done_word):
        """Move one Align step (all its layers) between the two stacks."""
        group = source[-1]
        source.pop()
        total, opposite_group = 0, []
        try:
            for layer, snapshot in group:
                count, opposite = self._swap_geometries(
                    layer, snapshot, self.tr(f"Align Features — {verb}"))
                total += count
                if opposite:
                    opposite_group.append((layer, opposite))
        except (AttributeError, TypeError, RuntimeError):
            self._set_status(f"{verb} failed — layer gone", "error")
            self._refresh_buttons()
            return
        if opposite_group:
            target.append(opposite_group)
            del target[:-5]
        self._refresh_buttons()
        self._set_status(f"{done_word} — {total} feature(s)", "ready")
        self.iface.messageBar().pushMessage(
            f"Align Features — {verb}",
            f"{total} feature(s) {done_word.lower()} on {len(group)} layer(s). "
            "Layer(s) still in edit mode.",
            level=Qgis.MessageLevel.Info, duration=5,
        )

    def _do_undo(self):
        if self._task is not None or not self._undo_stack:
            return
        self._history_step(self._undo_stack, self._redo_stack,
                           "Undo", "Restored")

    def _do_redo(self):
        """Redo the Align that Undo reverted (button / Ctrl+Y).  With nothing
        of ours to redo it falls back to QGIS's own redo of the layer."""
        if self._task is not None:
            return False
        if self._redo_stack:
            self._history_step(self._redo_stack, self._undo_stack,
                               "Redo", "Re-aligned")
            return True
        return redo_active_layer(self.iface)

    # ══════════════════════════════════════════════════════════════════════════
    # Dock visibility / cleanup
    # ══════════════════════════════════════════════════════════════════════════

    def showEvent(self, event):
        super().showEvent(event)
        if self._path_geom is not None:
            self._show_static_path(self._path_geom)
            self._update_tol_preview()

    def hideEvent(self, event):
        self._cancel_task()
        # Closing the panel resets Tolerance back to its default (1).
        self._spin_tol.blockSignals(True)
        self._spin_tol.setValue(1.0)
        self._spin_tol.blockSignals(False)
        self._clear_preview()
        self._clear_path_visuals()
        self._path_preview_timer.stop()
        self._tol_preview_timer.stop()
        if self._map_tool and self.canvas.mapTool() == self._map_tool:
            self._tool_switch_guard = True
            try:
                self.canvas.unsetMapTool(self._map_tool)
            finally:
                self._tool_switch_guard = False
            self._btn_draw.setChecked(False)
            self._btn_draw.setText("Draw Path")
        super().hideEvent(event)
