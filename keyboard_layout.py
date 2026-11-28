"""v14.12.30: layout-independent shortcut keys (his request: every shortcut
must fire from the same PHYSICAL key with the keyboard in Arabic too).

Qt matches QKeyEvent.key() against the character the CURRENT layout
produces, so with an Arabic layout the physical F key reports the Arabic
letter ب and QKeySequence("F") / key == Qt.Key_F never fire.  This module
normalises a key event back to the Latin letter of the physical key,
using four independent signals, first hit wins:

  1. key() is already a Latin letter (Latin layout) - pass through.
  2. nativeVirtualKey() on Windows: Arabic/Cyrillic layouts still report
     the LATIN virtual-key code (VK_A..VK_Z) for the physical letter
     position - that is exactly why Ctrl+S keeps working there - so this
     is the most reliable signal on his machine.  (v14.12.30: .29 never
     read it, and registerMainWindowAction() clobbered the dual Arabic
     bindings, so nothing matched on a real Arabic-layout run.)
  3. nativeScanCode() - the hardware position: Windows Set-1 scan codes,
     macOS virtual key codes, or X11/evdev codes, picked by platform.
  4. The produced character mapped through the standard Arabic (101)
     layout table - covers platforms where neither native code helps.

Two mechanisms use this:
  * alt_key_sequences() - dual QKeySequence binding (Latin + Arabic
    character) for QActions matched by Qt.  Fallback path only.
  * ShortcutKeyFilter - an application-level event filter that resolves
    the physical key itself and triggers the action directly.  This is
    the primary path: QGIS's registerMainWindowAction() re-binds the
    action's shortcut to the plain Latin string, so dual bindings alone
    do not survive it, and QKeySequence matching never consults the
    native virtual-key code.
"""
import sys

# Standard Arabic (101) layout: physical key -> Arabic character.
_ARABIC_101 = {
    "Q": "ض", "W": "ص", "E": "ث", "R": "ق", "T": "ف", "Y": "غ",
    "U": "ع", "I": "ه", "O": "خ", "P": "ح",
    "A": "ش", "S": "س", "D": "ي", "F": "ب", "G": "ل", "H": "ا",
    "J": "ت", "K": "ن", "L": "م",
    "Z": "ئ", "X": "ء", "C": "ؤ", "V": "ر", "B": "ﻻ", "N": "ى", "M": "ة",
}
_ARABIC_TO_LATIN = {v: k for k, v in _ARABIC_101.items()}

# Windows Set-1 scan codes for the QWERTY letter block.
_WIN_SCAN = {
    0x10: "Q", 0x11: "W", 0x12: "E", 0x13: "R", 0x14: "T", 0x15: "Y",
    0x16: "U", 0x17: "I", 0x18: "O", 0x19: "P",
    0x1E: "A", 0x1F: "S", 0x20: "D", 0x21: "F", 0x22: "G", 0x23: "H",
    0x24: "J", 0x25: "K", 0x26: "L",
    0x2C: "Z", 0x2D: "X", 0x2E: "C", 0x2F: "V", 0x30: "B", 0x31: "N",
    0x32: "M",
}
# X11: nativeScanCode is the evdev hardware code + 8.
_X11_SCAN = {
    24: "Q", 25: "W", 26: "E", 27: "R", 28: "T", 29: "Y",
    30: "U", 31: "I", 32: "O", 33: "P",
    38: "A", 39: "S", 40: "D", 41: "F", 42: "G", 43: "H",
    44: "J", 45: "K", 46: "L",
    52: "Z", 53: "X", 54: "C", 55: "V", 56: "B", 57: "N", 58: "M",
}
# macOS virtual key codes (ANSI layout positions).
_MAC_SCAN = {
    0x0C: "Q", 0x0D: "W", 0x0E: "E", 0x0F: "R", 0x11: "T", 0x10: "Y",
    0x20: "U", 0x22: "I", 0x1F: "O", 0x23: "P",
    0x00: "A", 0x01: "S", 0x02: "D", 0x03: "F", 0x05: "G", 0x04: "H",
    0x26: "J", 0x28: "K", 0x25: "L",
    0x06: "Z", 0x07: "X", 0x08: "C", 0x09: "V", 0x0B: "B", 0x2D: "N",
    0x2E: "M",
}


def _scan_table(platform=None):
    p = platform if platform is not None else sys.platform
    if p.startswith("win"):
        return _WIN_SCAN
    if p == "darwin":
        return _MAC_SCAN
    return _X11_SCAN


def latin_letter(key_int, text="", scan_code=0, platform=None, native_vk=0):
    """The Latin letter of the PHYSICAL key behind an event, or None.

    ``key_int`` is QKeyEvent.key(), ``text`` its text(), ``scan_code`` its
    nativeScanCode(), ``native_vk`` its nativeVirtualKey().  Qt::Key
    values for letters equal their ASCII codes, so the result can be
    compared with Qt.Key.Key_<letter> directly.
    """
    if 0x41 <= key_int <= 0x5A:              # already A-Z
        return chr(key_int)
    p = platform if platform is not None else sys.platform
    if p.startswith("win") and 0x41 <= native_vk <= 0x5A:
        # Windows: Arabic/Cyrillic layouts report the LATIN virtual-key
        # code for the physical letter position - layout-independent.
        return chr(native_vk)
    letter = _scan_table(p).get(scan_code)
    if letter is not None:
        return letter
    # Unicode keysyms: Qt reports non-Latin producer keys either as
    # 0x1000000 + codepoint or as the raw codepoint.
    candidates = []
    if key_int >= 0x1000000:
        candidates.append(key_int - 0x1000000)
    elif 0x0600 <= key_int <= 0x06FF:
        candidates.append(key_int)
    if text:
        candidates.append(ord(text[0]))
    for cp in candidates:
        try:
            ch = chr(cp)
        except (ValueError, OverflowError):
            continue
        letter = _ARABIC_TO_LATIN.get(ch)
        if letter is not None and len(letter) == 1:
            return letter
    return None


def latin_key_of_event(event):
    """latin_letter() straight from a QKeyEvent; None when not a letter key
    (Escape / Enter / digits / ...) - callers keep using event.key() then."""
    try:
        key_int = int(event.key())
    except (TypeError, ValueError):
        return None
    try:
        text = event.text() or ""
    except (TypeError, RuntimeError):
        text = ""
    try:
        scan = int(event.nativeScanCode())
    except (TypeError, ValueError, RuntimeError):
        scan = 0
    try:
        vk = int(event.nativeVirtualKey())
    except (TypeError, ValueError, RuntimeError):
        vk = 0
    return latin_letter(key_int, text, scan, native_vk=vk)


def alt_key_sequences(shortcut):
    """QKeySequence equivalents for the same physical key: the given Latin
    shortcut plus, for every plain letter in it, the Arabic-layout
    character that physical key produces.

    "M"     -> ["M", "ة"]
    "Ctrl+Y"-> ["Ctrl+Y", "Ctrl+غ"]
    """
    from qgis.PyQt.QtGui import QKeySequence
    seqs = [QKeySequence(shortcut)]
    parts = shortcut.split("+")
    base = parts[-1]
    if len(base) == 1 and base.upper() in _ARABIC_101:
        arabic = _ARABIC_101[base.upper()]
        alt = "+".join(parts[:-1] + [arabic])
        seqs.append(QKeySequence(alt))
    return seqs


# ----------------------------------------------------------------------
# v14.12.30: application-level physical-key shortcut dispatch.
# ----------------------------------------------------------------------
def describe_event(event):
    """One-line diagnostic of a key event for the QGIS message log."""
    try:
        key_int = int(event.key())
    except (TypeError, ValueError):
        key_int = -1
    def _safe(fn):
        try:
            return fn()
        except Exception:
            return -1
    return (
        f"key=0x{key_int:X} vk=0x{_safe(lambda: int(event.nativeVirtualKey())):X} "
        f"scan=0x{_safe(lambda: int(event.nativeScanCode())):X} "
        f"text={event.text()!r} mods={int(event.modifiers())}"
    )


def make_shortcut_filter(bindings, log=None):
    """A QObject event filter that fires actions by PHYSICAL key.

    ``bindings``: {"M": action, "Ctrl+Y": action, ...}.  Install on
    QApplication.instance(); it resolves each KeyPress/Shortcut to the
    Latin letter of the physical key (any layout) and triggers the
    matching action, so QAction/QKeySequence matching - which compares
    the produced CHARACTER - is bypassed entirely.  Text-editing focus
    (line edits, text edits, spin boxes, code editors) is never
    hijacked: those widgets keep receiving the key as typed text.

    Returns the filter object; keep a reference for the plugin lifetime.
    """
    from qgis.PyQt.QtCore import QObject, QEvent, Qt
    from qgis.PyQt.QtWidgets import (
        QApplication, QLineEdit, QTextEdit, QPlainTextEdit,
        QAbstractSpinBox, QComboBox,
    )

    plain, ctrl = {}, {}
    for shortcut, action in bindings.items():
        parts = shortcut.split("+")
        letter = parts[-1].upper()
        if "Ctrl" in parts:
            ctrl[letter] = action
        else:
            plain[letter] = action

    def _text_focus():
        w = QApplication.focusWidget()
        while w is not None:
            if isinstance(w, (QLineEdit, QTextEdit, QPlainTextEdit,
                              QAbstractSpinBox)):
                return True
            if isinstance(w, QComboBox) and w.isEditable():
                return True
            name = w.metaObject().className()
            if any(tok in name for tok in
                   ("LineEdit", "TextEdit", "CodeEditor", "Scintilla",
                    "SpinBox")):
                return True
            w = w.parentWidget() if hasattr(w, "parentWidget") else None
        return False

    class _Filter(QObject):
        def _action_for(self, event):
            letter = latin_key_of_event(event)
            if letter is None:
                return None, None
            mods = int(event.modifiers())
            if mods & int(Qt.AltModifier):
                return None, letter
            if mods & int(Qt.ControlModifier):
                return ctrl.get(letter), letter
            return plain.get(letter), letter

        def eventFilter(self, obj, event):  # noqa: N802
            try:
                t = event.type()
            except RuntimeError:
                return False
            if t == QEvent.ShortcutOverride:
                if _text_focus():
                    return False
                action, _letter = self._action_for(event)
                if action is not None:
                    event.accept()
                    return True
                return False
            if t in (QEvent.KeyPress, QEvent.Shortcut):
                try:
                    if event.isAutoRepeat():
                        return False
                except RuntimeError:
                    return False
                action, letter = self._action_for(event)
                if action is not None and not _text_focus():
                    if log is not None:
                        log(f"shortcut by physical key: {describe_event(event)} "
                            f"-> {letter} -> action "
                            f"{action.text()!r} (type={int(t)})")
                    action.trigger()
                    return True
                if letter is not None and log is not None:
                    # A letter key we did NOT claim: log candidates that
                    # resolved to one of OUR letters with the wrong
                    # modifiers, so a failed press is diagnosable.
                    mods = int(event.modifiers())
                    if (letter in plain and mods & int(Qt.ControlModifier)) \
                            or (letter in ctrl
                                and not mods & int(Qt.ControlModifier)):
                        log(f"shortcut key seen but modifiers mismatch: "
                            f"{describe_event(event)} -> {letter}")
            return False

    return _Filter()
