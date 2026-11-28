# Align Features to Path

QGIS plugin, v14.7.9. Aligns polygon or line features to a digitised alignment path, with gap-free shared boundaries between neighbouring features.

- Author: Mustafa Elghazaly
- Repository: https://github.com/ghazaaly23/align-features-to-path
- Issues: https://github.com/ghazaaly23/align-features-to-path/issues
- QGIS: 3.16 or newer (3.x and 4.x)
- License: see LICENSE

## Methods

| Method | Description |
|---|---|
| Fit to Path | Replaces the inside-buffer part of each boundary with the exact master-path geometry between its entry and exit points. |
| Preserve Shape | Keeps the feature's own vertices inside the buffer and snaps each one to the path. |

Tolerance is a hard boundary: only features that intersect the tolerance buffer are processed, and only vertices within tolerance move. All snaps come from one canonical master vertex list, so shared boundaries are identical. The alignment area has flat ends; geometry beyond the path ends is never moved.

## Usage

1. Open Vector > Align Features to Path (or press `M`).
2. Click Draw Path and left-click to add vertices. Double-click or `Enter` finishes. Right-click or `Esc` cancels.
   Keys: `C` curve, `Z` exact arc, `T` trace, `F` flip curve side, `Backspace` or `Ctrl+Z` undo last vertex, `Ctrl+Y` redo it.
3. Set Layers (All visible or Selected features), tolerance and unit.
4. Pick Fit to Path or Preserve Shape, and the side (Both, Left, Right).
5. Preview shows the result without editing. Align Features applies it. Undo and Redo revert and restore the last alignment.

## Installation

Copy the `align_features_to_path` folder into your QGIS profile's `python/plugins/` directory, restart QGIS, and enable it in Plugins > Manage and Install Plugins.

## Known limitations

- Arcs touched by the corridor come back as densified polylines (max 0.5 degree per chord). Untouched features keep their arcs.
- Points are not aligned.
- If the tolerance is larger than the parcels near the path, some overlaps or gaps can remain. Undo reverts the run.
- Tiny slivers can remain where boundaries extend a few centimetres past the path start or end.
- A path that cuts through the middle of parcels has no well-defined result.

## Changelog

See the changelog field in `metadata.txt`.
