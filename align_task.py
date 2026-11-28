# -*- coding: utf-8 -*-
"""
Background execution of the alignment engine (v15.5.16).

The engine used to run on QGIS's GUI thread: one long step froze the whole
window ("Not Responding").  ``AlignTask`` runs it in a QgsTask worker thread
instead, so QGIS stays responsive, shows progress in the task manager, and the
user can cancel.

Thread rules followed here
--------------------------
* The worker only touches the objects handed to it (a COPY of the path
  geometry and the already-fetched QgsFeature list).  It never touches layers,
  the canvas, rubber bands or the message bar.
* Engine messages are collected in a list and replayed by the GUI thread in
  ``finished()``.
"""

import traceback

from qgis.core import QgsTask

from .align_to_path_algorithm import align_features_to_path, _AlignCancelled


def _can_cancel_flag():
    try:
        return QgsTask.Flag.CanCancel
    except AttributeError:
        return QgsTask.CanCancel


class AlignTask(QgsTask):
    """Runs ``align_features_to_path(**kwargs)`` off the GUI thread."""

    def __init__(self, description, kwargs, callback):
        super().__init__(description, _can_cancel_flag())
        self._kwargs = kwargs
        self._callback = callback
        self.results = None
        self.messages = []          # [(level, text)] collected in the worker
        self.error = None           # traceback text when the engine raised
        self.was_cancelled = False
        self._last_pct = -1

    # ── worker thread ────────────────────────────────────────────────────
    def _on_progress(self, cur, tot):
        # The engine reports once per feature (thousands of calls); every
        # setProgress() queues a signal to the GUI thread.  Only forward real
        # changes of the whole-number percentage.
        if tot:
            pct = int(100.0 * cur / tot)
            if pct != self._last_pct:
                self._last_pct = pct
                self.setProgress(float(pct))

    def _on_message(self, level, msg):
        self.messages.append((level, msg))

    def run(self):
        try:
            self.results = align_features_to_path(
                progress_callback=self._on_progress,
                feedback_fn=self._on_message,
                should_cancel=self.isCanceled,
                **self._kwargs)
            return not self.isCanceled()
        except _AlignCancelled:
            self.was_cancelled = True
            return False
        except Exception:                       # noqa: BLE001 - report it
            self.error = traceback.format_exc()
            return False

    # ── GUI thread ───────────────────────────────────────────────────────
    def finished(self, result):
        if self.isCanceled():
            self.was_cancelled = True
        try:
            self._callback(self)
        except RuntimeError:
            # The dock was deleted while the task was running.
            pass
