"""v14.12.17: one self-contained plain-text "Developer report" (تقرير مطور).

Everything an AI assistant / developer needs to diagnose a run without asking
follow-up questions: environment, layers, settings, path WKT, the full Sweep
report, the complete SAVE TO SERVER text, full-precision WKT of every flagged
feature, engine messages and the last lines of the plugin log.  Nothing is
truncated.  Secrets in source URIs are redacted.
"""
import collections
import os
import platform
import re
import sys
import time

from qgis.core import Qgis, QgsApplication, QgsProject, QgsMessageLog

LOG_TAG = "AlignFeatures"


def plugin_version():
    try:
        meta = os.path.join(os.path.dirname(__file__), "metadata.txt")
        with open(meta, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("version="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "?"

LOG_LINES = 200
_LOG = collections.deque(maxlen=2000)
_HOOKED = False


def _on_log(message, tag, level):
    if str(tag) == LOG_TAG:
        lv = str(getattr(level, "name", level)).split(".")[-1]
        _LOG.append(f"{time.strftime('%H:%M:%S')} [{lv}] {message}")


def hook_log():
    """Start keeping the plugin's own log messages (idempotent)."""
    global _HOOKED
    if _HOOKED:
        return
    try:
        QgsApplication.messageLog().messageReceived.connect(_on_log)
        _HOOKED = True
    except (AttributeError, TypeError, RuntimeError):
        pass


_SECRET = re.compile(
    r"(?i)(password|passwd|pwd|pass|token|apikey|api_key|api-key|key|secret|"
    r"authcfg|access_token|sessionid)\s*=\s*('[^']*'|\"[^\"]*\"|[^&\s]+)")
_URLCRED = re.compile(r"(?i)(\w+://[^/\s:@]+):([^@\s/]+)@")


def redact(text):
    s = str(text)
    s = _URLCRED.sub(r"\1:***@", s)
    return _SECRET.sub(lambda m: f"{m.group(1)}=***", s)


def _wkt_full(geom):
    try:
        if geom is None or geom.isNull():
            return "(none)"
        return geom.asWkt(17)
    except (TypeError, AttributeError, RuntimeError):
        return "(unavailable)"


def _facts(label, g):
    try:
        if g is None or g.isNull():
            return f"{label}: (none)"
        nv = sum(1 for _ in g.vertices())
        return (f"{label}: type={g.wkbType()} valid={g.isGeosValid()} "
                f"area={g.area():.6f} length={g.length():.6f} vertices={nv} "
                f"parts={len(g.asGeometryCollection())}")
    except (TypeError, AttributeError, RuntimeError):
        return f"{label}: (facts unavailable)"


def _widgets(dlg):
    """Every simple input widget held by the dialog: name = value."""
    from qgis.PyQt.QtWidgets import (QAbstractButton, QComboBox, QDoubleSpinBox,
                                     QSpinBox, QLineEdit)
    out = []
    for name in sorted(vars(dlg)):
        w = vars(dlg)[name]
        try:
            if isinstance(w, QComboBox):
                out.append((name, w.currentText()))
            elif isinstance(w, (QSpinBox, QDoubleSpinBox)):
                out.append((name, w.value()))
            elif isinstance(w, QAbstractButton) and w.isCheckable():
                out.append((name, bool(w.isChecked())))
            elif isinstance(w, QLineEdit):
                out.append((name, w.text()))
        except RuntimeError:
            continue
    return out


def _layer_block(lyr, eng, add):
    try:
        src = redact(lyr.source())
    except (AttributeError, RuntimeError):
        src = "?"
    try:
        add(f"  - {lyr.name()}")
        add(f"      id            : {lyr.id()}")
        add(f"      provider      : {lyr.providerType()}")
        add(f"      source        : {src}")
        add(f"      CRS           : {lyr.crs().authid()}")
        add(f"      geometry type : {lyr.wkbType()} / {lyr.geometryType()}")
        add(f"      editable      : {lyr.isEditable()}")
        try:
            add(f"      pending edits : {eng.pending_edit_count(lyr)}")
        except (AttributeError, RuntimeError, TypeError):
            add("      pending edits : ?")
        try:
            add(f"      can change geometries : {eng.can_change_geometries(lyr)}")
        except (AttributeError, RuntimeError, TypeError):
            pass
        add(f"      feature count : {lyr.featureCount()}")
    except (AttributeError, RuntimeError) as exc:
        add(f"      (layer details failed: {exc})")


def build(dlg, ctx):
    """Return the full developer report text (UTF-8 str)."""
    from . import align_to_path_algorithm as eng
    L = []
    add = L.append
    bar = "=" * 78
    add(bar)
    add("ALIGN FEATURES TO PATH - DEVELOPER REPORT")
    add(f"generated : {time.strftime('%Y-%m-%d %H:%M:%S')}")
    add("Purpose   : self-contained diagnostic dump. Nothing is truncated.")
    add(bar)

    add("")
    add("1. ENVIRONMENT")
    add(f"  plugin version : {plugin_version()}")
    add(f"  QGIS version   : {Qgis.QGIS_VERSION} (int {Qgis.QGIS_VERSION_INT})")
    try:
        from qgis.core import QgsExpression  # noqa: F401
        from osgeo import gdal
        add(f"  GDAL           : {gdal.__version__}")
    except Exception as e:                             # noqa: BLE001
        # GDAL missing only means the version line is skipped; log it.
        QgsMessageLog.logMessage(
            f"Developer report: GDAL version unavailable: {str(e)}",
            "AlignFeatures",
            Qgis.Warning
        )
    try:
        from qgis.PyQt.QtCore import QT_VERSION_STR
        add(f"  Qt             : {QT_VERSION_STR}")
    except Exception as e:                             # noqa: BLE001
        # Qt version line is skipped when unavailable; log it.
        QgsMessageLog.logMessage(
            f"Developer report: Qt version unavailable: {str(e)}",
            "AlignFeatures",
            Qgis.Warning
        )
    add(f"  OS             : {platform.platform()}")
    add(f"  Python         : {sys.version.splitlines()[0]}")
    try:
        crs = QgsProject.instance().crs()
        add(f"  project CRS    : {crs.authid()}  ({crs.description()})  "
            f"geographic={crs.isGeographic()}  units={crs.mapUnits()}")
    except (AttributeError, RuntimeError):
        add("  project CRS    : ?")
    try:
        add(f"  map canvas CRS : {dlg.canvas.mapSettings().destinationCrs().authid()}")
    except (AttributeError, RuntimeError):
        pass

    add("")
    add("1b. SNAPPING (QGIS project config + this tool's own edge engine)")
    try:
        from qgis.core import QgsProject as _QP
        cfg = _QP.instance().snappingConfig()
        add(f"  project snapping enabled : {cfg.enabled()}")
        for label, fn in (("mode", "mode"), ("type", "type"),
                          ("tolerance", "tolerance"),
                          ("tolerance unit", "units"),
                          ("intersection snapping", "intersectionSnapping"),
                          ("self snapping", "selfSnapping"),
                          ("scale dependent", "scaleDependencyMode")):
            try:
                add(f"  {label:<24}: {getattr(cfg, fn)()}")
            except Exception as exc:                   # noqa: BLE001
                add(f"  {label:<24}: ? ({exc})")
        try:
            for lyr_, ls in cfg.individualLayerSettings().items():
                add(f"  per-layer: {lyr_.name()} enabled={ls.enabled()} "
                    f"type={ls.typeFlag()} tol={ls.tolerance()} unit={ls.units()}")
        except Exception as exc:                       # noqa: BLE001
            add(f"  per-layer settings: ? ({exc})")
    except Exception as exc:                           # noqa: BLE001
        add(f"  project snapping config unavailable: {exc}")
    try:
        tool = getattr(dlg, "_map_tool", None)
        add(f"  tool edge snap enabled   : {getattr(tool, '_edge_snap_enabled', '?')}")
        add(f"  tool snap tolerance (map units) : {tool._snap_tolerance_map_units()}")
        add(f"  canvas mapUnitsPerPixel  : {dlg.canvas.mapUnitsPerPixel()}")
        add(f"  canvas scale             : {dlg.canvas.scale()}")
        add(f"  tool last snap point     : {getattr(tool, '_snap_pt', None)}")
        dest = dlg.canvas.mapSettings().destinationCrs()
        add("  visible layers the snap engine reads (layer CRS vs canvas CRS):")
        for lyr_ in tool._visible_layers():
            flag = "" if lyr_.crs() == dest else "   <-- DIFFERENT CRS (reprojected for snapping since 14.12.20)"
            add(f"    {lyr_.name()} [{lyr_.crs().authid()}]{flag}")
    except Exception as exc:                           # noqa: BLE001
        add(f"  tool snap state unavailable: {exc}")

    add("")
    add("2. LAYERS IN SCOPE")
    try:
        add(f"  scope setting : {dlg._scope_text()}")
        scope = list(dlg._scope_layers() or [])
    except Exception:                                  # noqa: BLE001
        scope = []
    if not scope:
        add("  (none)")
    for lyr in scope:
        _layer_block(lyr, eng, add)
    add("")
    add("  Possible duplicates of the scope layers (same name / source):")
    try:
        proj_layers = list(QgsProject.instance().mapLayers().values())
        seen = False
        for lyr in scope:
            for other, why, vis in eng.find_duplicate_layers(
                    lyr, proj_layers, getattr(dlg, "_layer_visible", None)):
                seen = True
                add(f"    {lyr.name()} <-> {other.name()}  ({why}; visible={vis})")
                _layer_block(other, eng, add)
        if not seen:
            add("    none found")
    except Exception as exc:                           # noqa: BLE001
        add(f"    (duplicate check failed: {exc})")

    add("")
    add("3. PLUGIN SETTINGS")
    add(f"  tolerance (engine, map units) : {ctx.get('tol')}")
    add(f"  tolerance (UI)                : {ctx.get('env', {}).get('tol_ui')}")
    add(f"  method                        : {ctx.get('method')}")
    add(f"  side                          : {ctx.get('side')}")
    add(f"  end style                     : {ctx.get('end_style')}")
    add(f"  stage                         : {ctx.get('stage')}")
    add("  all UI controls (name = value; covers corridor, WFS batch size,")
    add("  auto/manual save, scope ...):")
    for n, v in _widgets(dlg):
        add(f"    {n} = {v!r}")

    add("")
    add("4. DRAWN PATH (WKT, full precision)")
    add("  " + _wkt_full(ctx.get("path")))

    add("")
    add("5. RUN SUMMARY AND NOTES")
    feats_l = list(ctx.get("features") or [])
    res = {f.id(): g for f, g in (ctx.get("results") or [])}
    add(f"  features in range : {len(feats_l)}")
    add(f"  modified          : {len(res)}")
    add(f"  engine seconds    : {ctx.get('seconds')}")
    notes = ctx.get("run_notes") or []
    if not notes:
        add("  run notes         : none")
    for n in notes:
        try:
            code, sev, text = n
            add(f"  [{sev}] {code}: {text}")
        except (TypeError, ValueError):
            add(f"  {n}")
    for n in (ctx.get("conform") or []):
        add(f"  [conform] {n}")

    add("")
    add("6. SAVE TO SERVER (verbatim, complete)")
    cl = ctx.get("commit_log") or []
    if cl:
        for ln in cl:
            add("  " + str(ln))
    else:
        add("  (no save-to-server activity recorded for the last run)")

    add("")
    add("7. FEATURES IN RANGE: FACTS + ORIGINAL AND RESULT WKT (full precision, ALL)")
    owner_map = ctx.get("owner") or {}
    if not feats_l:
        add("  none")
    for f in feats_l:
        fid = f.id()
        g0 = f.geometry()
        g1 = res.get(fid)
        owner = owner_map.get(fid)
        if owner is None:
            owner = owner_map.get(id(f))
        add(f"  feature #{fid}" + (f"  (layer: {owner})" if owner else "")
            + f"   status: {'MODIFIED' if g1 is not None else 'not modified'}")
        add("    " + _facts("original", g0))
        if g1 is not None:
            add("    " + _facts("result  ", g1))
        add("    original WKT: " + _wkt_full(g0))
        if g1 is not None:
            add("    result WKT  : " + _wkt_full(g1))

    add("")
    add("8. ENGINE MESSAGES (all)")
    msgs = ctx.get("messages") or []
    if not msgs:
        add("  none")
    for lvl, text in msgs:
        add(f"  [{lvl}] {str(text).strip()}")
    if ctx.get("error"):
        add("")
        add("  ENGINE ERROR:")
        add("  " + str(ctx.get("error")))

    add("")
    add(f"9. PLUGIN LOG (last {LOG_LINES} lines of the '{LOG_TAG}' message log)")
    lines = list(_LOG)[-LOG_LINES:]
    if not lines:
        add("  (empty - log capture starts when the plugin dock opens)")
    for ln in lines:
        add("  " + redact(ln))
    add(bar)
    add("END OF REPORT")
    return redact_report("\n".join(L))


def redact_report(text):
    """Last safety net: never leak credentials in URIs inside the text."""
    return _URLCRED.sub(r"\1:***@", text)


def save_dialog(parent, text, iface=None):
    from qgis.PyQt.QtWidgets import QFileDialog
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path, _f = QFileDialog.getSaveFileName(
        parent, "Save developer report",
        os.path.join(os.path.expanduser("~"), f"afp_developer_report_{stamp}.txt"),
        "Text report (*.txt)")
    if not path:
        return None
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def show_window(dlg, ctx):
    """Open the preview window (Save / Copy). Returns the dialog."""
    from qgis.PyQt.QtWidgets import (QApplication, QDialog, QHBoxLayout,
                                     QPlainTextEdit, QPushButton, QVBoxLayout)
    from qgis.PyQt.QtGui import QFont
    from qgis.PyQt.QtCore import Qt
    try:
        text = build(dlg, ctx)
    except Exception:                                   # noqa: BLE001
        import traceback
        text = "DEVELOPER REPORT FAILED TO BUILD\n" + traceback.format_exc()
    win = QDialog(dlg.iface.mainWindow())
    win.setWindowTitle("Developer Report")
    win.setWindowFlag(Qt.WindowType.Window, True)
    win.setModal(False)
    win.resize(900, 640)
    v = QVBoxLayout(win)
    box = QPlainTextEdit()
    box.setReadOnly(True)
    box.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    f = QFont("Consolas")
    f.setStyleHint(QFont.StyleHint.Monospace)
    box.setFont(f)
    box.setPlainText(text)
    v.addWidget(box, 1)
    row = QHBoxLayout()
    b_save = QPushButton("Save…")
    b_copy = QPushButton("Copy to clipboard")
    b_close = QPushButton("Close")

    def _save():
        try:
            path = save_dialog(win, text)
        except OSError as exc:
            dlg.iface.messageBar().pushMessage(
                "Align Features", f"Could not save: {exc}",
                level=Qgis.MessageLevel.Critical, duration=8)
            return
        if path:
            dlg.iface.messageBar().pushMessage(
                "Align Features", f"Developer report saved: {path}",
                level=Qgis.MessageLevel.Success, duration=6)

    def _copy():
        QApplication.clipboard().setText(text)
        b_copy.setText("Copied ✔")

    b_save.clicked.connect(_save)
    b_copy.clicked.connect(_copy)
    b_close.clicked.connect(win.close)
    row.addWidget(b_save)
    row.addWidget(b_copy)
    row.addStretch(1)
    row.addWidget(b_close)
    v.addLayout(row)
    win.dev_text = text
    win._text = box
    win.show()
    win.raise_()
    return win
