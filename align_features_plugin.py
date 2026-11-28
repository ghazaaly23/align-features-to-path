# -*- coding: utf-8 -*-
"""
align_features_plugin.py
=========================
Main plugin class. Registers the toolbar button, menu entry,
and manages the lifecycle of the dock panel.

Author: Mustafa Nehad Elghazaly (mostafanehad188@gmail.com)
Enhanced for local/offline use with improved error handling
"""

import os
import sys

# ============================================================================
# Version Compatibility Layer
# ============================================================================

# Handle Qt/PyQt differences between QGIS 3.x and 4.x
try:
    from qgis.PyQt.QtWidgets import QAction
except ImportError:  # Qt6 / PyQt6 (QGIS 4.x)
    from qgis.PyQt.QtGui import QAction

from qgis.PyQt.QtCore import Qt, QCoreApplication
from qgis.PyQt.QtGui import QIcon, QKeySequence

from .keyboard_layout import (alt_key_sequences,
                            make_shortcut_filter)

# Handle Qgis.MessageLevel differences
try:
    from qgis.core import Qgis
    MESSAGE_LEVEL = Qgis.MessageLevel.Info
except AttributeError:
    # Fallback for older QGIS versions
    MESSAGE_LEVEL = 0  # Qgis.Info

from qgis.core import QgsMessageLog


class AlignFeaturesToPathPlugin:
    """QGIS Plugin Implementation - Local/Offline Enhanced Version."""

    def __init__(self, iface):
        """
        Constructor.

        :param iface: QGIS interface instance (QgsInterface).
        """
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.menu = self.tr("&Align Features to Path")
        self.dock_widget = None
        self._action_show_panel = None
        self._action_redo = None
        self._init_errors = []

    # ------------------------------------------------------------------
    # i18n helper
    # ------------------------------------------------------------------
    def tr(self, message):
        return QCoreApplication.translate("AlignFeaturesToPath", message)

    # ------------------------------------------------------------------
    # Plugin lifecycle
    # ------------------------------------------------------------------
    def initGui(self):
        """Create the menu entry and toolbar button."""
        try:
            icon_path = os.path.join(self.plugin_dir, "icon.png")
            icon = QIcon(icon_path) if os.path.exists(icon_path) else QIcon()

            self._action_show_panel = QAction(
                icon,
                self.tr("Align Features to Path"),
                self.iface.mainWindow(),
            )
            self._action_show_panel.setCheckable(True)
            self._action_show_panel.setToolTip(
                self.tr("Open the Align Features to Path panel (M)")
            )
            self._action_show_panel.triggered.connect(self._toggle_panel)

            # --------------------------------------------------------------
            # M shortcut to open/close the panel quickly.
            # --------------------------------------------------------------
            # Two things make this safe across QGIS versions and avoid
            # silently clashing with another plugin/core shortcut:
            #   1. setShortcut() alone only fires while the toolbar/menu
            #      action's parent widget has focus. Since the map canvas
            #      is usually focused, we ALSO register the action with
            #      iface.registerMainWindowAction() (present on every
            #      QGIS 3.x/4.x iface) so the shortcut works app-wide.
            #   2. registerMainWindowAction() itself throws if "M" is
            #      already bound elsewhere, so it's wrapped in its own
            #      try/except: on a clash we simply skip the shortcut and
            #      keep the toolbar/menu entry fully working, instead of
            #      letting initGui() abort and disable the whole plugin.
            # v14.12.29/30: bind the same PHYSICAL key for an Arabic
            # keyboard too.  ORDER MATTERS: QGIS's registerMainWindowAction()
            # calls action->setShortcut() itself, wiping any earlier
            # setShortcuts(), so the dual Latin+Arabic binding must be
            # re-applied AFTER registration.  The app-level physical-key
            # filter installed below is the layout-independent primary path.
            try:
                self.iface.registerMainWindowAction(
                    self._action_show_panel, "M"
                )
            except Exception as e:
                self._log_message(
                    f"Could not register M shortcut (likely already in "
                    f"use by another plugin/tool): {str(e)}",
                    "AlignFeatures", 2,
                )
            self._action_show_panel.setShortcuts(alt_key_sequences("M"))

            self.iface.addPluginToVectorMenu(self.menu, self._action_show_panel)
            self.iface.addToolBarIcon(self._action_show_panel)
            self.actions.append(self._action_show_panel)

            # --------------------------------------------------------------
            # Redo (Ctrl+Y) - the counterpart of Undo / Ctrl+Z.
            # Redoes the Align that the panel's Undo reverted; with nothing
            # of ours to redo it performs QGIS's own redo on the active
            # layer, so Ctrl+Y never becomes a dead key.  Registered like
            # the M shortcut: a clash is logged and skipped, never fatal.
            # --------------------------------------------------------------
            from .ui_style import history_icon as _history_icon
            self._action_redo = QAction(
                _history_icon(redo=True),
                self.tr("Redo Align (Ctrl+Y)"),
                self.iface.mainWindow(),
            )
            self._action_redo.setToolTip(
                self.tr("Redo the Align you just undid (Ctrl+Y)"))
            self._action_redo.triggered.connect(self._on_redo)
            try:
                self.iface.registerMainWindowAction(
                    self._action_redo, "Ctrl+Y")
            except Exception as e:
                self._log_message(
                    f"Could not register Ctrl+Y shortcut (likely already in "
                    f"use): {str(e)}", "AlignFeatures", 2,
                )
            self._action_redo.setShortcuts(alt_key_sequences("Ctrl+Y"))
            self.iface.addPluginToVectorMenu(self.menu, self._action_redo)
            self.actions.append(self._action_redo)

            # D = start / stop drawing the path, A = run Align (app-wide;
            # a clash with another shortcut is only logged, never fatal).
            self._action_draw = QAction(
                self.tr("Draw Path (D)"), self.iface.mainWindow())
            self._action_draw.triggered.connect(self._on_draw_shortcut)
            self._action_align = QAction(
                self.tr("Align Features (A)"), self.iface.mainWindow())
            self._action_align.triggered.connect(self._on_align_shortcut)
            for _act, _key in ((self._action_draw, "D"),
                               (self._action_align, "A")):
                try:
                    self.iface.registerMainWindowAction(_act, _key)
                except Exception as e:
                    self._log_message(
                        f"Could not register {_key} shortcut (likely already "
                        f"in use): {str(e)}", "AlignFeatures", 2)
                self.iface.addPluginToVectorMenu(self.menu, _act)
                self.actions.append(_act)
            self._action_draw.setShortcuts(alt_key_sequences("D"))
            self._action_align.setShortcuts(alt_key_sequences("A"))

            # ----------------------------------------------------------
            # v14.12.30: PRIMARY shortcut path, layout-independent.
            # An application-level event filter resolves each key press
            # to the PHYSICAL key (Windows: nativeVirtualKey still reports
            # the Latin letter under an Arabic layout) and triggers the
            # action directly, so it works on any keyboard layout.  Every
            # claimed press is logged to the QGIS message log (tag
            # "AlignFeatures") so a failed press is diagnosable on his
            # machine.  Text edits keep their keys (typing is untouched).
            # ----------------------------------------------------------
            try:
                from qgis.PyQt.QtWidgets import QApplication as _QApp
                _app = _QApp.instance()
                if _app is not None:
                    self._key_filter = make_shortcut_filter(
                        {"M": self._action_show_panel,
                         "D": self._action_draw,
                         "A": self._action_align,
                         "Ctrl+Y": self._action_redo},
                        log=lambda m: self._log_message(
                            m, "AlignFeatures", MESSAGE_LEVEL))
                    _app.installEventFilter(self._key_filter)
                    self._log_message(
                        "Physical-key shortcuts active (any keyboard "
                        "layout): M=panel, D=draw path, A=align, "
                        "Ctrl+Y=redo", "AlignFeatures", MESSAGE_LEVEL)
                else:
                    self._key_filter = None
            except Exception as e:
                self._key_filter = None
                self._log_message(
                    f"Could not install physical-key shortcut filter: "
                    f"{str(e)}", "AlignFeatures", 2)

            msg = "Align Features to Path plugin loaded successfully (v14.7.9)"
            self._log_message(msg, "AlignFeatures", MESSAGE_LEVEL)

        except Exception as e:
            error_msg = f"Failed to initialize plugin: {str(e)}"
            self._log_message(error_msg, "AlignFeatures", 2)  # Warning level
            self._init_errors.append(error_msg)

    def unload(self):
        """Remove the plugin menu item and toolbar icon."""
        try:
            _kf = getattr(self, "_key_filter", None)
            if _kf is not None:
                try:
                    from qgis.PyQt.QtWidgets import QApplication as _QApp
                    _app = _QApp.instance()
                    if _app is not None:
                        _app.removeEventFilter(_kf)
                except Exception as e:
                    # Not fatal - filter may already be gone; log for diagnosis.
                    QgsMessageLog.logMessage(
                        f"Could not remove key event filter: {str(e)}",
                        "AlignFeatures",
                        MESSAGE_LEVEL
                    )
                self._key_filter = None
            for action in self.actions:
                try:
                    self.iface.unregisterMainWindowAction(action)
                except (AttributeError, RuntimeError) as e:
                    # Not fatal — e.g. it was never successfully registered
                    # because of a shortcut clash at initGui() time.
                    QgsMessageLog.logMessage(
                        f"Could not unregister action: {str(e)}",
                        "AlignFeatures",
                        MESSAGE_LEVEL
                    )
                self.iface.removePluginVectorMenu(self.menu, action)
                self.iface.removeToolBarIcon(action)

            if self.dock_widget is not None:
                self.iface.removeDockWidget(self.dock_widget)
                self.dock_widget.deleteLater()
                self.dock_widget = None

            self._log_message("Align Features to Path plugin unloaded.", "AlignFeatures", MESSAGE_LEVEL)
        except Exception as e:
            error_msg = f"Error during plugin unload: {str(e)}"
            self._log_message(error_msg, "AlignFeatures", 2)

    # ------------------------------------------------------------------
    # Redo
    # ------------------------------------------------------------------
    def _on_redo(self, _checked=False):
        """Ctrl+Y: redo the last undone Align (or QGIS's own redo)."""
        try:
            if self.dock_widget is not None:
                self.dock_widget._do_redo()
            else:
                from .align_to_path_dialog import redo_active_layer
                redo_active_layer(self.iface)
        except Exception as e:
            self._log_message(f"Redo failed: {str(e)}", "AlignFeatures", 2)

    # ------------------------------------------------------------------
    # D / A shortcuts
    # ------------------------------------------------------------------
    def _on_draw_shortcut(self, _checked=False):
        """D: open the panel if needed, then start / stop drawing."""
        try:
            if self.dock_widget is None:
                self._show_panel()
            elif not self.dock_widget.isVisible():
                self.dock_widget.show()
            if self.dock_widget is not None:
                self.dock_widget._btn_draw.click()
        except Exception as e:
            self._log_message(f"Draw shortcut failed: {str(e)}",
                              "AlignFeatures", 2)

    def _on_align_shortcut(self, _checked=False):
        """A: run Align when a path is ready and no run is in progress."""
        try:
            dw = self.dock_widget
            if (dw is not None and getattr(dw, "_task", None) is None
                    and dw._btn_align.isEnabled()):
                dw._btn_align.click()
        except Exception as e:
            self._log_message(f"Align shortcut failed: {str(e)}",
                              "AlignFeatures", 2)

    # ------------------------------------------------------------------
    # Panel management
    # ------------------------------------------------------------------
    def _toggle_panel(self, checked):
        """Show or hide the dock panel."""
        try:
            if checked:
                self._show_panel()
            else:
                self._hide_panel()
        except Exception as e:
            error_msg = f"Error toggling panel: {str(e)}"
            self._log_message(error_msg, "AlignFeatures", 2)

    def _show_panel(self):
        """Create (if needed) and show the dock widget."""
        try:
            if self.dock_widget is None:
                from .align_to_path_dialog import AlignToPathDockWidget

                self.dock_widget = AlignToPathDockWidget(self.iface, self.iface.mainWindow())
                self.dock_widget.setWindowTitle(self.tr("Align Features to Path"))
                self.dock_widget.visibilityChanged.connect(self._on_panel_visibility_changed)

                self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock_widget)
            else:
                self.dock_widget.show()

            self._action_show_panel.setChecked(True)
        except Exception as e:
            error_msg = f"Error showing panel: {str(e)}"
            self._log_message(error_msg, "AlignFeatures", 2)
            self._action_show_panel.setChecked(False)

    def _hide_panel(self):
        """Hide the dock widget."""
        try:
            if self.dock_widget is not None:
                self.dock_widget.hide()
            self._action_show_panel.setChecked(False)
        except Exception as e:
            error_msg = f"Error hiding panel: {str(e)}"
            self._log_message(error_msg, "AlignFeatures", 2)

    def _on_panel_visibility_changed(self, visible):
        """Sync toolbar button checked state with dock visibility."""
        try:
            self._action_show_panel.setChecked(visible)
        except Exception as e:
            error_msg = f"Error syncing visibility: {str(e)}"
            self._log_message(error_msg, "AlignFeatures", 2)

    # ------------------------------------------------------------------
    # Logging helper
    # ------------------------------------------------------------------
    def _log_message(self, msg, tag, level):
        """Log a message safely."""
        try:
            QgsMessageLog.logMessage(msg, tag, level)
        except (AttributeError, RuntimeError, TypeError):
            # Fallback to stderr if logging fails
            print(f"[{tag}] {msg}", file=sys.stderr)
