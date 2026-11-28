# -*- coding: utf-8 -*-
"""
Align Features to Path — core algorithm (v14.11.1)
===========================================================================

Aligns polygon / line features to a drawn path, with two methods:

* **Fit to Path** (``METHOD_FIT``): for every ring / line edge that crosses
  the tolerance buffer, the exact entry and exit crossings are projected onto
  the path (segment + parameter ``t``), and the whole inside-buffer stretch
  between them is replaced by the real path geometry.
* **Preserve Shape** (``METHOD_PRESERVE``): same entry / exit anchoring, but
  the vertices between them are kept and only snapped individually to the
  path.

Core guarantees
---------------
* **Global Master Path Snapping.**  The path is expanded once into a canonical
  master vertex list (curve-aware segmentize + fixed-step densify).  Every
  coordinate a feature can receive inside the tolerance zone comes from that
  list, so neighbouring parcels receive bit-identical shared-boundary
  coordinates.
* **Tolerance is a hard boundary.**  Only features intersecting the tolerance
  buffer are processed and only vertices inside it move.  The buffer has flat
  ends: geometry beyond the path ends is never moved.
* **Verified result.**  Dividers are first extended / trimmed along their own
  direction to the path; if that produces overlaps or invalid geometry, the
  offending dividers fall back to the plain nearest-point anchor and the run
  is repeated (up to 9 attempts) keeping the best result.  Small steps left
  next to the path are then healed (inside the buffer only).
* **Input handling.**  Curved geometries are linearised on private copies
  (max 0.5 degree per chord); Z / M values are restored on the output (exact
  for untouched vertices, interpolated for new ones).

``align_features_to_path`` is pure Python on top of the QGIS geometry API and
is safe to run in a worker thread (see ``align_task.py``).
"""

import math
from typing import Callable, Dict, List, Optional, Tuple

from qgis.core import (
    QgsRectangle,
    QgsSpatialIndex,
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsPoint,
    QgsVectorLayer,
    QgsWkbTypes,
    Qgis,
)

try:
    from qgis.core import QgsMessageLog
    _HAS_MSG_LOG = True
except ImportError:
    _HAS_MSG_LOG = False


# ══════════════════════════════════════════════════════════════════════════════
# Constants
# ══════════════════════════════════════════════════════════════════════════════

METHOD_FIT       = "Fit to Path"
METHOD_PRESERVE  = "Preserve Shape"

END_SQUARE = "Square"        # flat ends: geometry beyond the path ends is never moved
END_ROUND  = "Round"         # half-disc at each end belongs to the area; vertices
                              # in it are anchored on the end point
SIDE_BOTH  = "Both sides"
SIDE_LEFT  = "Left only"
SIDE_RIGHT = "Right only"

# Master step as a fraction of tolerance: master vertices are spaced
# tolerance × _MASTER_STEP_FRACTION apart along the path.  Smaller = finer
# quantisation, more vertices.  0.10 keeps along-path displacement ≤ 5 % of
# tolerance while staying light.
_MASTER_STEP_FRACTION = 0.10

# Hard cap on master vertex count (very long paths / tiny tolerances).
_MASTER_MAX_VERTICES = 25000

# A parcel divider is extended/trimmed to the path only if it meets the path at
# an angle of at least asin(_MIN_EXTEND_SIN) (0.5 -> 30 degrees).
_MIN_EXTEND_SIN = 0.17

# How many times the alignment is re-run with problem dividers demoted from
# extend/trim to nearest-point anchoring.
_MAX_EXT_ATTEMPTS = 9

# The first _LOCAL_FALLBACK_ATTEMPTS retries demote ONLY the dividers whose
# extended line actually touches the overlap / self-crossing (the dividers
# that caused it).  Every other divider of the same parcel keeps its straight
# extension.  If the local retries do not clear the problem, later retries
# fall back to the old behaviour (all dividers of the offending parcels), so
# the result can never be worse than before.
_LOCAL_FALLBACK_ATTEMPTS = 3

# v14.11.1: an edge shorter than this fraction of the tolerance is a JOG, never
# the direction of a divider.  Dividers are extended / trimmed along their
# longest real edge (the first edge at least this long, walking away from the
# path); a short jog edge used to be picked as the base, and its different
# direction sent the extension to a far-away point of the path (a divider
# broken by several tolerances).  A jog (up to 0.3 x tolerance) plus the
# short stub next to it stay below this.
_BASE_MIN_FRAC = 0.50

# A divider that makes an overlap / invalid ring is retried in steps instead of
# being thrown straight to the nearest-point anchor (which bends it):
#   level 0 = extend along the divider's last edge (as before)
#   level 1 = extend along the edge BEFORE it   (skips a short jog at the end)
#   level 2 = extend along the edge before that
#   level 3 = nearest-point anchor (last resort)
_NEAREST_LEVEL = 3

# v15.5.8 "Exact path": a short excursion of the aligned ring away from the
# traced path (a notch / spike whose far-most vertex lies within this many
# tolerances of the path) is collapsed onto the path.  See _collapse_wedges.
_WEDGE_REACH = 2.0

# An edge counts as running ALONG the path (a boundary that is being moved)
# when it makes an angle of at most asin(_ALONG_SIN) with the path
# (0.7071 -> 45 degrees).  Everything steeper is a divider that arrives
# across the path and is only ever extended / trimmed, never moved.
_ALONG_SIN = 0.7071

# Longest chain of divider vertices examined when trimming a divider that
# crosses the path.
_MAX_TRIM_WALK = 60

# Safety cap on how many master vertices a single entry→exit span (or a
# whole-ring-inside fill) may emit.  Legitimate spans are always short
# relative to a parcel's own footprint; this only guards against
# pathological paths that loop back on themselves.
_MAX_SPAN_VERTICES = 5000

# ─────────────────────────────────────────────────────────────────────────
# v14.3 — pure buffer-containment eligibility (removes the v14.1 edge-
# angle classifier entirely).
#
# Earlier versions decided alignment in two layers: a vertex was
# "eligible" if it sat inside the tolerance buffer, but a whole extra
# layer on top of that ("is this EDGE's angle close enough to the
# path's tangent to count as FOLLOWING?") could still veto moving it.
# That second layer was meant to protect transverse parcel dividers
# from being warped onto the path, but it made the actual behaviour
# unpredictable: geometry that plainly sat inside the tolerance buffer
# could be left raw (or partially warped) because its local angle
# didn't clear an adaptive threshold, producing self-crossing/reshape
# corruption.
#
# The rule is now the literal one asked for: **anything inside the
# tolerance buffer is redrawn onto the path; anything outside is left
# exactly as drawn.** No angle test, no "following vs. crossing"
# judgement call — buffer containment (``_classify_vertex``) is the
# only eligibility test, for both densification and alignment.
# ─────────────────────────────────────────────────────────────────────────


# ══════════════════════════════════════════════════════════════════════════════
# Version shims (QGIS 3.28 → QGIS 4.x)
# ══════════════════════════════════════════════════════════════════════════════

def _is_curved_wkb_type(wkb_type: int) -> bool:
    """True if the WKB type represents an arc / curved geometry."""
    try:
        return bool(QgsWkbTypes.isCurvedType(wkb_type))
    except (AttributeError, TypeError):
        pass
    # CircularString=8, CompoundCurve=9, CurvePolygon=10, MultiCurve=11,
    # MultiSurface=12 (+ Z/M/ZM offsets of 1000/2000/3000).
    return (wkb_type % 1000) in {8, 9, 10, 11, 12}


def _resolve_buffer_styles() -> Tuple[int, int, int]:
    """Return (cap_round, cap_flat, join_round) across QGIS versions."""
    try:
        return (int(Qgis.EndCapStyle.Round),
                int(Qgis.EndCapStyle.Flat),
                int(Qgis.JoinStyle.Round))
    except AttributeError:
        pass
    try:
        return (int(QgsGeometry.EndCapStyle.CapRound),
                int(QgsGeometry.EndCapStyle.CapFlat),
                int(QgsGeometry.JoinStyle.JoinStyleRound))
    except AttributeError:
        pass
    return 1, 2, 1   # GEOS integers: Round=1, Flat=2 / JoinRound=1


_CAP_ROUND, _CAP_SQUARE, _JOIN_ROUND = _resolve_buffer_styles()


def _resolve_join_bevel() -> int:
    try:
        return int(Qgis.JoinStyle.Bevel)
    except AttributeError:
        pass
    try:
        return int(QgsGeometry.JoinStyle.JoinStyleBevel)
    except AttributeError:
        pass
    return 3   # GEOS: Round=1, Mitre=2, Bevel=3


# v14.12.13: with Square (flat) ends the corridor must be a clean strip.  A
# round join at a bend (or at a tiny last segment) bulges an arc beyond the
# strip, which is the odd shape seen near the path start.  Bevel keeps the
# corridor inside the strip.  Round ends keep round joins.
_JOIN_BEVEL = _resolve_join_bevel()


# v14.12.17: Square style closes as a TRUE square strip: flat (perpendicular)
# ends and MITRE joins, so an outer bend corner is a sharp square corner instead
# of the chamfer a bevel join cuts.  A bend sharper than the mitre limit (turn
# of more than ~120 degrees) falls back to a bevel, so no long spike appears.
def _resolve_join_mitre() -> int:
    try:
        return int(Qgis.JoinStyle.Miter)
    except AttributeError:
        pass
    try:
        return int(Qgis.JoinStyle.Mitre)
    except AttributeError:
        pass
    try:
        return int(QgsGeometry.JoinStyle.JoinStyleMiter)
    except AttributeError:
        pass
    return 2   # GEOS: Round=1, Mitre=2, Bevel=3


_JOIN_MITRE = _resolve_join_mitre()
_MITRE_LIMIT = 2.0     # mitre length / distance; 2.0 = bends up to 120 deg turn

# v14.12.23 (audit C15): above this many densified master vertices the
# tolerance corridor is built from a simplified copy of the path (padded).
_BUFFER_SIMPLIFY_MIN = 4000

# v14.12.23 (audit C14): above this many BASE path vertices the thinning
# Douglas-Peucker is skipped entirely - its worst case is quadratic.
_DP_MAX_VERTICES = 12000


def _corridor_join(round_ends: bool) -> int:
    return _JOIN_ROUND if round_ends else _JOIN_MITRE


def _limit_for(join_style: int) -> float:
    return _MITRE_LIMIT if int(join_style) == _JOIN_MITRE else 5.0


def _make_buffer(geom: QgsGeometry, dist: float,
                 cap_style: int, join_style: int,
                 segments: int = 16) -> QgsGeometry:
    """Buffer with cap/join styles, robust across QGIS 3.x and 4.x.

    ``segments`` (per quarter circle) is 16 for the engine; the on-screen
    preview passes a smaller number because it only has to look right."""

    try:  # enum-typed form (QGIS 4 / PyQt6 requires real enums)
        result = geom.buffer(dist, segments,
                             Qgis.EndCapStyle(cap_style),
                             Qgis.JoinStyle(join_style), _limit_for(join_style))
        if result is not None and not result.isEmpty():
            return result
    except (TypeError, AttributeError):
        # QGIS version doesn't support this API signature, try next fallback
        pass

    try:  # canonical 5-arg int form (QGIS 3.x)
        result = geom.buffer(dist, segments, cap_style, join_style,
                             _limit_for(join_style))
        if result is not None and not result.isEmpty():
            return result
    except (TypeError, AttributeError):
        # QGIS version doesn't support this API signature, try next fallback
        pass

    try:  # plain buffer — always available (round caps)
        result = geom.buffer(dist, segments)
        if result is not None and not result.isEmpty():
            return result
    except (TypeError, AttributeError):
        # Final fallback failed, return empty geometry
        pass

    return QgsGeometry()


# v14.12.24 (re-audit C15/C17): above this many vertices a line is buffered
# in chunks instead of one GEOS call (see _buffer_chunked).
_BUFFER_CHUNK_MIN = 800   # v14.12.25: was 2500 - cancel waited seconds on 800-2499-vertex paths
_BUFFER_CHUNK_SIZE = 800


def _buffer_chunked(geom: QgsGeometry, dist: float,
                    cap_style: int, join_style: int,
                    segments: int = 16,
                    chk: Optional[Callable] = None) -> QgsGeometry:
    """Buffer a long polyline in vertex chunks and union the parts.

    A single GEOS buffer over a path with tens of thousands of sharp bends
    is superlinear and uninterruptible (re-audit C15/C17).  Chunked buffers
    are each fast, the union is near-linear on these thin strips, and
    ``chk`` runs between chunks so Cancel answers within a fraction of a
    second instead of after minutes.

    Region fidelity vs one GEOS buffer call: consecutive chunks OVERLAP by
    three vertices (two edges), so every chunk's end cap lands inside the
    neighbour's interior coverage and only the two true path ends keep
    their (requested-style) caps, and every interior bend - including each
    seam vertex - is joined with the requested join style exactly as the
    single call would.  The union therefore matches the single call's
    region up to float noise.

    Falls back to the plain single buffer for short or non-line inputs and
    on any internal error (correctness first)."""
    _c = chk if callable(chk) else (lambda: None)
    try:
        if geom is None or geom.isEmpty() or geom.isMultipart():
            return _make_buffer(geom, dist, cap_style, join_style, segments)
        pts = [QgsPointXY(v) for v in geom.vertices()]
        if len(pts) < _BUFFER_CHUNK_MIN:
            return _make_buffer(geom, dist, cap_style, join_style, segments)
        step = _BUFFER_CHUNK_SIZE
        spans = []
        i = 0
        while True:
            j = min(i + step, len(pts) - 1)
            spans.append((i, j))
            if j >= len(pts) - 1:
                break
            i = j - 2                # overlap: share 3 vertices / 2 edges
        if len(spans) >= 2 and spans[-1][1] - spans[-1][0] < 2:
            spans[-1] = (max(spans[-2][0] + 1, spans[-1][1] - step),
                         spans[-1][1])
        parts = []
        for (a, b) in spans:
            _c()
            part = _make_buffer(QgsGeometry.fromPolylineXY(pts[a:b + 1]),
                                dist, cap_style, join_style, segments)
            if part is not None and not part.isEmpty():
                parts.append(part)
        if not parts:
            return _make_buffer(geom, dist, cap_style, join_style, segments)
        _c()
        union = QgsGeometry.unaryUnion(parts)
        _c()
        if union is None or union.isEmpty():
            return _make_buffer(geom, dist, cap_style, join_style, segments)
        return union
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return _make_buffer(geom, dist, cap_style, join_style, segments)


def _resolve_buffer_side_enums():
    """Return (left, right) singleSidedBuffer side enums, or (None, None)."""
    try:
        return Qgis.BufferSide.Left, Qgis.BufferSide.Right
    except AttributeError:
        pass
    try:
        return (QgsGeometry.BufferSide.SideLeft,
                QgsGeometry.BufferSide.SideRight)
    except AttributeError:
        pass
    return None, None


_SIDE_LEFT_ENUM, _SIDE_RIGHT_ENUM = _resolve_buffer_side_enums()


def _resolve_join_round_enum():
    try:
        return Qgis.JoinStyle.Round
    except AttributeError:
        pass
    try:
        return QgsGeometry.JoinStyle.JoinStyleRound
    except AttributeError:
        pass
    return None


_JOIN_ROUND_ENUM = _resolve_join_round_enum()


def _resolve_join_mitre_enum():
    for path in ("Qgis.JoinStyle.Miter", "Qgis.JoinStyle.Mitre",
                 "QgsGeometry.JoinStyle.JoinStyleMiter"):
        try:
            obj = Qgis if path.startswith("Qgis") else QgsGeometry
            for part in path.split(".")[1:]:
                obj = getattr(obj, part)
            return obj
        except AttributeError:
            continue
    return None


_JOIN_MITRE_ENUM = _resolve_join_mitre_enum()


def _single_side_mask(axis: List[QgsPointXY], dist: float,
                      side: str, mitre: bool = False) -> Optional[QgsGeometry]:
    """One-sided band via GEOS ``singleSidedBuffer``.

    Properly handles tight bends, where a hand-built offset ring
    self-intersects and GEOS then refuses the intersection (the preview
    used to fall back to the full corridor for *both* sides)."""
    left, right = _SIDE_LEFT_ENUM, _SIDE_RIGHT_ENUM
    if left is None or _JOIN_ROUND_ENUM is None:
        return None
    side_enum = left if side == SIDE_LEFT else right
    join_enum, limit = _JOIN_ROUND_ENUM, 5.0
    if mitre and _JOIN_MITRE_ENUM is not None:
        # The mask must COVER the mitred corridor corner; the intersection
        # with the corridor then trims it, so a generous limit is safe.
        join_enum, limit = _JOIN_MITRE_ENUM, 10.0
    try:
        g = QgsGeometry.fromPolylineXY(axis).singleSidedBuffer(
            dist, 16, side_enum, join_enum, limit)
    except (TypeError, AttributeError, ValueError, RuntimeError):
        return None
    if g is None or g.isEmpty() or not g.isGeosValid():
        return None
    return g


def _side_mask_polygon(geom: QgsGeometry, dist: float, side: str,
                       mitre: bool = False) -> QgsGeometry:
    """Build a clean one-sided band covering exactly the side of the path
    named by ``side`` (SIDE_LEFT / SIDE_RIGHT).

    The band is the polygon between the path and a copy of the path offset by
    ``dist`` on that side.  Its inner edge is the path itself, so intersecting
    it with the full tolerance buffer splits the corridor exactly along the
    drawn path — no per-segment quads crossing each other, which used to
    produce the staircase ("sawtooth") edge between the two fill colours.

    Uses the identical side convention _classify_vertex() uses: for segment
    a→b, LEFT is ``(b-a) x (pt-a) >= 0``.
    """
    sign = 1.0 if side == SIDE_LEFT else -1.0
    # A hair beyond the buffer so the mask never leaves a numerical sliver
    # along the outer arc; the intersection with the buffer trims it.
    off_dist = dist * 1.0005 + 1e-6

    try:
        parts = list(geom.parts())
        vertex_lists = [[QgsPointXY(v) for v in p.vertices()] for p in parts]
    except (AttributeError, ValueError, TypeError):
        vertex_lists = [[QgsPointXY(v) for v in geom.vertices()]]

    masks = []
    for pts in vertex_lists:
        if len(pts) < 2:
            continue
        # Extend both ends by one tolerance along their own tangent.  The
        # alignment test beyond an endpoint still uses the first/last
        # segment's direction, so this extension is exactly the line that
        # splits the round cap — and it covers the whole half-disc, which a
        # flat-ended one-sided buffer would leave unfilled.
        def _unit(a, b):
            dx, dy = b.x() - a.x(), b.y() - a.y()
            L = math.hypot(dx, dy)
            return (dx / L, dy / L) if L > 1e-12 else (0.0, 0.0)

        t0 = _unit(pts[1], pts[0])
        tn = _unit(pts[-2], pts[-1])
        axis = ([QgsPointXY(pts[0].x() + t0[0] * dist,
                            pts[0].y() + t0[1] * dist)] +
                list(pts) +
                [QgsPointXY(pts[-1].x() + tn[0] * dist,
                            pts[-1].y() + tn[1] * dist)])

        band = _single_side_mask(axis, off_dist, side, mitre)
        if band is not None:
            masks.append(band)
            continue

        offset = []
        for i, p in enumerate(axis):
            if i == 0:
                a, b = axis[0], axis[1]
            elif i == len(axis) - 1:
                a, b = axis[-2], axis[-1]
            else:
                a, b = axis[i - 1], axis[i + 1]
            tx, ty = b.x() - a.x(), b.y() - a.y()
            length = math.hypot(tx, ty)
            if length < 1e-12:
                offset.append(QgsPointXY(offset[-1] if offset else p))
                continue
            nx, ny = -ty / length * sign, tx / length * sign
            offset.append(QgsPointXY(p.x() + nx * off_dist,
                                     p.y() + ny * off_dist))
        ring = list(axis) + list(reversed(offset))
        ring.append(ring[0])
        masks.append(QgsGeometry.fromPolygonXY([ring]))

    if not masks:
        return QgsGeometry()

    mask = masks[0]
    for m in masks[1:]:
        try:
            merged = mask.combine(m)
            if merged is not None and not merged.isEmpty():
                mask = merged
        except (TypeError, ValueError, AttributeError):
            pass
    return mask


def _make_side_buffer(geom: QgsGeometry, dist: float, cap_style: int,
                      join_style: int, side: str,
                      full: Optional[QgsGeometry] = None,
                      segments: int = 16) -> QgsGeometry:
    """Buffer the path honouring the Left/Right/Both side filter, so the
    live tolerance-zone preview shown while drawing matches exactly what
    the alignment will actually use — not the full both-sides corridor.

    SIDE_BOTH keeps the existing symmetric _make_buffer() untouched.

    SIDE_LEFT / SIDE_RIGHT intersect the full buffer with a clean offset
    band whose inner edge is the path itself, so the two fills meet exactly
    on the drawn path instead of on a jagged union of per-segment quads.
    The band is extended past the path ends so the round cap is filled too.
    """
    # ``full`` lets the caller reuse one already-computed full buffer for the
    # Both / Left / Right pieces instead of recomputing it three times.
    if full is None:
        full = _make_buffer(geom, dist, cap_style, join_style, segments)
    if side == SIDE_BOTH:
        return full
    if full is None or full.isEmpty():
        return full

    mask = _side_mask_polygon(geom, dist, side,
                              int(join_style) == _JOIN_MITRE)
    if mask is None or mask.isEmpty():
        return full  # never blank the preview outright

    try:
        clipped = full.intersection(mask)
        if clipped is not None and not clipped.isEmpty():
            return clipped
    except (TypeError, ValueError, AttributeError):
        # Geometry intersection failed, return full geometry
        pass

    return full


# ══════════════════════════════════════════════════════════════════════════════
# Feedback helper
# ══════════════════════════════════════════════════════════════════════════════

def _emit(feedback_fn: Optional[Callable], level: str, msg: str):
    if feedback_fn is not None:
        try:
            feedback_fn(level, msg)
            return
        except (TypeError, AttributeError):
            # Feedback function doesn't support this call signature
            pass
    if _HAS_MSG_LOG:
        try:
            QgsMessageLog.logMessage(msg, "AlignFeatures",
                                     Qgis.MessageLevel.Info)
        except (AttributeError, RuntimeError):
            # Message logging not available, skip silently
            pass


# ══════════════════════════════════════════════════════════════════════════════
# Segment-following grid walk (v15.5.16 speed fix)
# ══════════════════════════════════════════════════════════════════════════════
#
# The uniform grids below use a cell of only a few tolerances.  Walking EVERY
# cell of an edge's bounding box costs (L / cell)^2 for a diagonal edge, so a
# 50 m parcel edge with a 5 cm tolerance meant ~10^8 dictionary look-ups (and
# building the buffer-boundary index registered every bbox cell of every long
# buffer segment).  That is what froze QGIS with a small tolerance.  These
# helpers visit only the cells along the segment: O(L / cell).

class _AlignCancelled(Exception):
    """Raised inside the engine when the caller asked to stop."""


def _clip_segment(ax: float, ay: float, bx: float, by: float,
                  xmin: float, ymin: float, xmax: float, ymax: float):
    """Liang-Barsky clip of segment a-b to a rectangle.
    Returns (t0, t1) parameters on a-b, or None when fully outside."""
    dx, dy = bx - ax, by - ay
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, ax - xmin), (dx, xmax - ax),
                 (-dy, ay - ymin), (dy, ymax - ay)):
        if p == 0.0:
            if q < 0.0:
                return None
            continue
        r = q / p
        if p < 0.0:
            if r > t1:
                return None
            if r > t0:
                t0 = r
        else:
            if r < t0:
                return None
            if r < t1:
                t1 = r
    return t0, t1


def _grid_cells(ax: float, ay: float, bx: float, by: float,
                c: float, pad: float, clip=None) -> list:
    """
    Grid cells ``(ix, iy)`` of size ``c`` lying within ``pad`` of segment
    a-b.  Short segments return exactly the bounding-box block (the old
    behaviour); long / diagonal ones return only the cells along the segment.

    ``clip`` = (xmin, ymin, xmax, ymax) of the area that can hold anything
    (e.g. the path's bounding box).  The walk is restricted to the part of
    the segment inside ``clip`` grown by ``pad`` -- cells outside it are
    empty by construction.
    """
    fl = math.floor
    ix0 = int(fl((min(ax, bx) - pad) / c))
    ix1 = int(fl((max(ax, bx) + pad) / c))
    iy0 = int(fl((min(ay, by) - pad) / c))
    iy1 = int(fl((max(ay, by) + pad) / c))
    if (ix1 - ix0 + 1) * (iy1 - iy0 + 1) <= 64:
        return [(ix, iy) for ix in range(ix0, ix1 + 1)
                for iy in range(iy0, iy1 + 1)]

    t0, t1 = 0.0, 1.0
    if clip is not None:
        g = pad + c
        res = _clip_segment(ax, ay, bx, by, clip[0] - g, clip[1] - g,
                            clip[2] + g, clip[3] + g)
        if res is None:
            return []
        t0, t1 = res
    sx, sy = ax + (bx - ax) * t0, ay + (by - ay) * t0
    ex, ey = ax + (bx - ax) * t1, ay + (by - ay) * t1
    length = math.hypot(ex - sx, ey - sy)
    h = c * 0.5
    n = int(length / h) + 1
    r = pad + h
    out: Dict[Tuple[int, int], None] = {}
    for s in range(n + 1):
        t = min(1.0, s / n)
        x = sx + (ex - sx) * t
        y = sy + (ey - sy) * t
        for ix in range(int(fl((x - r) / c)), int(fl((x + r) / c)) + 1):
            for iy in range(int(fl((y - r) / c)), int(fl((y + r) / c)) + 1):
                out[(ix, iy)] = None
    return list(out)


# ══════════════════════════════════════════════════════════════════════════════
# Master path — the single shared source of every output coordinate
# ══════════════════════════════════════════════════════════════════════════════

class _MasterPath:
    """
    Canonical densified representation of the alignment path.

    * ``vertices[i]``  — the ONLY coordinates any feature may receive
    * ``stations[i]``  — cumulative arc length at vertex i
    * grid-bucketed segment index for O(1) nearest-segment queries
    """

    __slots__ = ("vertices", "stations", "step", "length",
                 "_cell", "_grid", "_nseg", "_qcache",
                 "_ax", "_ay", "_dx", "_dy", "_l2", "_ecache", "_bcache", "_bb")

    def __init__(self, vertices: List[QgsPointXY], step: float):
        self.vertices = vertices
        self.step = step
        self._qcache = {}
        self._ecache = {}
        self._bcache = {}

        stations = [0.0]
        for i in range(1, len(vertices)):
            a, b = vertices[i - 1], vertices[i]
            stations.append(stations[-1] +
                            math.hypot(b.x() - a.x(), b.y() - a.y()))
        self.stations = stations
        self.length = stations[-1] if stations else 0.0
        self._nseg = len(vertices) - 1

        # Float copies of the segment endpoints.  ``project`` runs once per
        # vertex *and* per densify sample, so avoiding millions of Python
        # QgsPointXY method calls is the single biggest engine speed-up.
        self._ax = [v.x() for v in vertices]
        self._ay = [v.y() for v in vertices]
        # Bounding box of the path: nothing outside it (grown by the search
        # radius) can ever match, so long edges are clipped to it.
        self._bb = (min(self._ax), min(self._ay),
                    max(self._ax), max(self._ay))
        self._dx = []
        self._dy = []
        self._l2 = []
        for i in range(self._nseg):
            dx = self._ax[i + 1] - self._ax[i]
            dy = self._ay[i + 1] - self._ay[i]
            self._dx.append(dx)
            self._dy.append(dy)
            self._l2.append(dx * dx + dy * dy)

        # Uniform grid over segment bounding boxes.
        self._cell = max(step * 8.0, 1e-9)
        grid: Dict[Tuple[int, int], List[int]] = {}
        c = self._cell
        for i in range(self._nseg):
            a, b = vertices[i], vertices[i + 1]
            ix0 = int(math.floor(min(a.x(), b.x()) / c))
            ix1 = int(math.floor(max(a.x(), b.x()) / c))
            iy0 = int(math.floor(min(a.y(), b.y()) / c))
            iy1 = int(math.floor(max(a.y(), b.y()) / c))
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    grid.setdefault((ix, iy), []).append(i)
        self._grid = grid

    # ── queries ────────────────────────────────────────────────────────────

    def project(self, pt: QgsPointXY,
                radius: float) -> Tuple[float, int, float]:
        """
        Nearest point on the path within ``radius`` of ``pt``.

        Returns (distance, segment_index, t_on_segment) — or
        (inf, -1, 0.0) when nothing is within radius.  t is clamped 0..1.
        """
        px, py = pt.x(), pt.y()
        cache_key = (px, py, radius)
        cached = self._qcache.get(cache_key)
        if cached is not None:
            return cached
        c = self._cell
        ix0 = int(math.floor((px - radius) / c))
        ix1 = int(math.floor((px + radius) / c))
        iy0 = int(math.floor((py - radius) / c))
        iy1 = int(math.floor((py + radius) / c))

        best_d2 = radius * radius
        best_i, best_t = -1, 0.0
        AX = self._ax
        AY = self._ay
        DX = self._dx
        DY = self._dy
        L2S = self._l2

        # Every query using the same grid block scans the same segments, so
        # resolve that (deduplicated, first-occurrence ordered) list once.
        block_key = (ix0, ix1, iy0, iy1)
        candidates = self._bcache.get(block_key)
        if candidates is None:
            seen = set()
            acc = []
            grid = self._grid
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    for i in grid.get((ix, iy), ()):
                        if i in seen:
                            continue
                        seen.add(i)
                        acc.append(i)
            candidates = tuple(acc)
            if len(self._bcache) > 20000:
                self._bcache.clear()
            self._bcache[block_key] = candidates

        for i in candidates:
            ax = AX[i]
            ay = AY[i]
            dx = DX[i]
            dy = DY[i]
            L2 = L2S[i]
            if L2 < 1e-18:
                t = 0.0
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / L2
                t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
            cx, cy = ax + t * dx, ay + t * dy
            ex, ey = px - cx, py - cy
            d2 = ex * ex + ey * ey
            if d2 <= best_d2:
                best_d2, best_i, best_t = d2, i, t

        if best_i < 0:
            result = (float("inf"), -1, 0.0)
        else:
            result = (math.sqrt(best_d2), best_i, best_t)
        if len(self._qcache) > 250000:
            self._qcache.clear()
        self._qcache[cache_key] = result
        return result

    def nearest_on_path(self, pt: QgsPointXY) -> Tuple[int, float]:
        """
        Unbounded nearest segment/t — linear scan fallback used only for the
        rare case where a crossing point falls outside the generous search
        radius (e.g. right at a square-cap corner).  Kept O(n) deliberately
        simple; it fires for a handful of points per run, never per vertex.
        """
        V = self.vertices
        best_d2 = float("inf")
        best_i, best_t = 0, 0.0
        for i in range(self._nseg):
            a, b = V[i], V[i + 1]
            ax, ay = a.x(), a.y()
            dx, dy = b.x() - ax, b.y() - ay
            L2 = dx * dx + dy * dy
            t = 0.0 if L2 < 1e-18 else (
                ((pt.x() - ax) * dx + (pt.y() - ay) * dy) / L2)
            t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
            cx, cy = ax + t * dx, ay + t * dy
            d2 = (pt.x() - cx) ** 2 + (pt.y() - cy) ** 2
            if d2 < best_d2:
                best_d2, best_i, best_t = d2, i, t
        return best_i, best_t

    def seg_min_dist(self, a: QgsPointXY, b: QgsPointXY,
                     radius: float) -> float:
        """
        Exact minimum distance between segment a→b and the path
        (∞ if greater than radius).  Used by the densifier so long edges
        near the path are never missed — no point sampling involved.
        """
        c = self._cell
        seen = set()
        best = float("inf")
        ax_, ay_, bx_, by_ = a.x(), a.y(), b.x(), b.y()
        V = self.vertices
        grid = self._grid
        for cell_key in _grid_cells(a.x(), a.y(), b.x(), b.y(), c, radius,
                                    self._bb):
            for si in grid.get(cell_key, ()):
                if si in seen:
                    continue
                seen.add(si)
                # v14.12.19: bounding-box gap larger than the best distance
                # found so far (or the radius) cannot improve the result.
                q1, q2 = V[si], V[si + 1]
                lim = best if best < radius else radius
                if (min(q1.x(), q2.x()) - max(ax_, bx_) > lim
                        or min(ax_, bx_) - max(q1.x(), q2.x()) > lim
                        or min(q1.y(), q2.y()) - max(ay_, by_) > lim
                        or min(ay_, by_) - max(q1.y(), q2.y()) > lim):
                    continue
                d = _seg_seg_distance(a, b, q1, q2)
                if d < best:
                    best = d
                    if best <= 0.0:
                        return 0.0
        return best

    def point_at(self, seg_idx: int, t: float) -> QgsPointXY:
        """Exact interpolated point at parameter ``t`` along segment
        ``seg_idx`` — NOT rounded to a master vertex.  This is the
        position every snapped coordinate should be built from; using
        ``nearest_vertex_index`` instead (as earlier versions did
        throughout) quantises every result to the path's own
        densification grid, which is both imprecise (up to ``step``
        off the real path) and, on curved stretches, not guaranteed to
        advance monotonically with arc length — the root cause behind
        the v14.1.6/v14.1.7 spike patches."""
        i = max(0, min(seg_idx, self._nseg - 1))
        a, b = self.vertices[i], self.vertices[i + 1]
        tt = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        return QgsPointXY(a.x() + tt * (b.x() - a.x()),
                          a.y() + tt * (b.y() - a.y()))

    def station_at(self, seg_idx: int, t: float) -> float:
        """Continuous cumulative arc length at (seg_idx, t) — monotonic
        along the path by construction, unlike a vertex index."""
        i = max(0, min(seg_idx, self._nseg - 1))
        tt = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        return self.stations[i] + tt * (self.stations[i + 1] - self.stations[i])

    def normal_at(self, idx: int) -> Tuple[float, float]:
        """Unit left-normal of the segment following vertex idx (or the
        previous segment at the path end)."""
        i = min(idx, self._nseg - 1)
        a, b = self.vertices[i], self.vertices[i + 1]
        dx, dy = b.x() - a.x(), b.y() - a.y()
        L = math.hypot(dx, dy)
        if L < 1e-12:
            return 0.0, 0.0
        return -dy / L, dx / L


def _seg_seg_distance(p1: QgsPointXY, p2: QgsPointXY,
                      q1: QgsPointXY, q2: QgsPointXY) -> float:
    """Exact minimum distance between two 2-D segments."""

    def orient(a, b, cpt):
        return ((b.x() - a.x()) * (cpt.y() - a.y())
                - (b.y() - a.y()) * (cpt.x() - a.x()))

    d1 = orient(q1, q2, p1)
    d2 = orient(q1, q2, p2)
    d3 = orient(p1, p2, q1)
    d4 = orient(p1, p2, q2)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return 0.0   # proper intersection

    def pt_seg(p, a, b):
        ax, ay = a.x(), a.y()
        dx, dy = b.x() - ax, b.y() - ay
        L2 = dx * dx + dy * dy
        if L2 < 1e-18:
            return math.hypot(p.x() - ax, p.y() - ay)
        t = ((p.x() - ax) * dx + (p.y() - ay) * dy) / L2
        t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        return math.hypot(p.x() - (ax + t * dx), p.y() - (ay + t * dy))

    return min(pt_seg(p1, q1, q2), pt_seg(p2, q1, q2),
               pt_seg(q1, p1, p2), pt_seg(q2, p1, p2))


def _seg_seg_intersection(
    a: QgsPointXY, b: QgsPointXY, c: QgsPointXY, d: QgsPointXY,
) -> Optional[Tuple[float, QgsPointXY]]:
    """
    Exact intersection of segment a→b with segment c→d.

    Returns (t, point) where t ∈ [0, 1] is the parameter along a→b, or
    None if the segments are parallel or do not overlap.
    """
    x1, y1, x2, y2 = a.x(), a.y(), b.x(), b.y()
    x3, y3, x4, y4 = c.x(), c.y(), d.x(), d.y()
    rx, ry = x2 - x1, y2 - y1
    sx, sy = x4 - x3, y4 - y3
    denom = rx * sy - ry * sx
    if abs(denom) < 1e-15:
        return None
    qx, qy = x3 - x1, y3 - y1
    t = (qx * sy - qy * sx) / denom
    u = (qx * ry - qy * rx) / denom
    if -1e-9 <= t <= 1.0 + 1e-9 and -1e-9 <= u <= 1.0 + 1e-9:
        t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        return t, QgsPointXY(x1 + t * rx, y1 + t * ry)
    return None


def _build_master_path(path_geom: QgsGeometry,
                       tolerance: float, chk: Optional[Callable] = None,
                       return_base: bool = False):
    """Segmentize curves, densify at the master step, build the index.

    ``chk`` is the caller's cancel check (v14.12.23, audit C17): it is
    called around the expensive steps.  With ``return_base`` the function
    returns ``(master, base_vertices)`` where ``base_vertices`` are the
    segmentized-but-not-densified path points - the cheap, much smaller
    vertex set the path-thinning DP runs on (v14.12.23, audit C14)."""
    seg = path_geom

    # Curve-aware arc expansion.
    #
    # NOTE (item 6 — curve fidelity): this still linearises
    # CircularString/CompoundCurve/CurvePolygon geometry into a polyline
    # before anything else happens — true analytical-arc preservation
    # (emitting a CircularString in the aligned OUTPUT) is NOT
    # implemented; that would need a much larger rework of the
    # ring-emission path in ``_process_ring``/``_master_span`` to detect
    # "this whole span maps onto one path arc" and reconstruct curve
    # geometry instead of a vertex list. What IS fixed here: the
    # linearisation tolerance is no longer QGIS's fixed-angle default —
    # it is a deviation (max distance between the true arc and its
    # chord) tied to the user's own alignment tolerance and capped small,
    # so the polyline approximation used for indexing AND for the final
    # traced output stays well under one map unit of error at any
    # tolerance the tool is realistically used with.
    try:
        if _is_curved_wkb_type(seg.wkbType()):
            abs_g = seg.constGet()
            if abs_g is not None:
                seg_tol = max(min(tolerance / 50.0, 0.05), 1e-6)
                segmented = None
                try:
                    segmented = abs_g.segmentize(
                        seg_tol, Qgis.SegmentationToleranceType.MaximumDifference)
                except (AttributeError, TypeError):
                    segmented = None
                if segmented is None:
                    segmented = abs_g.segmentize()   # version-safe fallback
                if segmented is not None:
                    seg = QgsGeometry(segmented.clone())
    except (TypeError, AttributeError, ValueError):
        # Geometry processing failed, continue with original
        pass

    # Master step — quantisation resolution, capped for huge paths.
    step = max(tolerance * _MASTER_STEP_FRACTION, 1e-6)
    try:
        length = seg.length()
        if length > 0 and length / step > _MASTER_MAX_VERTICES:
            step = length / _MASTER_MAX_VERTICES
    except (TypeError, ValueError, AttributeError):
        # Length calculation failed, use default step
        pass

    base_vertices: List[QgsPointXY] = []
    for part in seg.parts():
        for v in part.vertices():
            p = QgsPointXY(v.x(), v.y())
            if base_vertices:
                q = base_vertices[-1]
                if (abs(p.x() - q.x()) < 1e-12
                        and abs(p.y() - q.y()) < 1e-12):
                    continue
            base_vertices.append(p)

    if chk is not None:
        chk()
    try:
        densified = seg.densifyByDistance(step)
        if densified is not None and not densified.isEmpty():
            seg = densified
    except (TypeError, AttributeError, ValueError):
        # Densification failed, use original geometry
        pass

    vertices: List[QgsPointXY] = []
    for part in seg.parts():
        for v in part.vertices():
            p = QgsPointXY(v.x(), v.y())
            if vertices:
                q = vertices[-1]
                if (abs(p.x() - q.x()) < 1e-12
                        and abs(p.y() - q.y()) < 1e-12):
                    continue
            vertices.append(p)

    if len(vertices) < 2:
        return (None, base_vertices) if return_base else None
    master = _MasterPath(vertices, step)
    if chk is not None:
        chk()
    return (master, base_vertices) if return_base else master


# ══════════════════════════════════════════════════════════════════════════════
# Tolerance-buffer boundary index — for exact entry/exit crossing points
# ══════════════════════════════════════════════════════════════════════════════

class _BoundaryIndex:
    """
    Grid-indexed segments of the tolerance buffer's boundary ring(s), used
    to find the *exact* point where a ring edge crosses in/out of the
    alignment area — this is what makes the entry/exit points geometrically
    accurate rather than inferred from vertex spacing.
    """

    __slots__ = ("segs", "cell", "_grid", "_bb")

    def __init__(self, rings: List[List[QgsPointXY]], cell: float):
        self.cell = max(cell, 1e-9)
        segs: List[Tuple[QgsPointXY, QgsPointXY]] = []
        for ring in rings:
            m = len(ring)
            if m < 2:
                continue
            for i in range(m - 1):
                segs.append((ring[i], ring[i + 1]))
            if (abs(ring[0].x() - ring[-1].x()) > 1e-9
                    or abs(ring[0].y() - ring[-1].y()) > 1e-9):
                segs.append((ring[-1], ring[0]))
        self.segs = segs

        grid: Dict[Tuple[int, int], List[int]] = {}
        c = self.cell
        xs = [p.x() for a, b in segs for p in (a, b)]
        ys = [p.y() for a, b in segs for p in (a, b)]
        self._bb = ((min(xs), min(ys), max(xs), max(ys))
                    if xs else (0.0, 0.0, 0.0, 0.0))
        for si, (a, b) in enumerate(segs):
            # Only the cells the segment passes through (a long diagonal
            # buffer edge used to register its whole bounding box).
            for cell_key in _grid_cells(a.x(), a.y(), b.x(), b.y(), c, 0.0):
                grid.setdefault(cell_key, []).append(si)
        self._grid = grid

    def find_crossing(self, a: QgsPointXY,
                      b: QgsPointXY,
                      inside: Optional[QgsPointXY] = None
                      ) -> Optional[QgsPointXY]:
        """
        Point where segment a-b crosses the buffer boundary.

        Direction independent: the intersection is always computed with the
        edge oriented from its lexicographically smaller endpoint, so two
        parcels that traverse the same edge in opposite directions obtain
        bit-identical coordinates.  If several crossings exist, the one
        closest to ``inside`` (the endpoint known to be inside the buffer;
        defaults to ``b``) is returned.
        """
        if _pt_key(b) < _pt_key(a):
            p, q = b, a
        else:
            p, q = a, b
        ref = inside if inside is not None else b

        c = self.cell
        cells = _grid_cells(p.x(), p.y(), q.x(), q.y(), c, c, self._bb)

        seen = set()
        best_d2 = float("inf")
        best_pt = None
        for cell_key in cells:
            for si in self._grid.get(cell_key, ()):
                if si in seen:
                    continue
                seen.add(si)
                p1, p2 = self.segs[si]
                hit = _seg_seg_intersection(p, q, p1, p2)
                if hit is None:
                    continue
                pt = hit[1]
                d2 = (pt.x() - ref.x()) ** 2 + (pt.y() - ref.y()) ** 2
                # tie-break on coordinates so the choice is canonical
                if (d2 < best_d2 or
                        (d2 == best_d2 and best_pt is not None
                         and _pt_key(pt) < _pt_key(best_pt))):
                    best_d2, best_pt = d2, pt
        return best_pt


def _extract_rings(geom: QgsGeometry) -> List[List[QgsPointXY]]:
    """All exterior + interior rings of a (possibly multi-part) polygon."""
    rings: List[List[QgsPointXY]] = []
    for part in geom.parts():
        ext = _ring_to_pointxy_list(part.exteriorRing())
        if ext:
            rings.append(ext)
        for hi in range(part.numInteriorRings()):
            interior = _ring_to_pointxy_list(part.interiorRing(hi))
            if interior:
                rings.append(interior)
    return rings


# ══════════════════════════════════════════════════════════════════════════════
# Ring helpers
# ══════════════════════════════════════════════════════════════════════════════

def _ring_to_pointxy_list(ring) -> List[QgsPointXY]:
    return [QgsPointXY(v.x(), v.y()) for v in ring.vertices()]


def _has_closing_dup(ring: List[QgsPointXY]) -> bool:
    return (len(ring) >= 2
            and abs(ring[0].x() - ring[-1].x()) < 1e-10
            and abs(ring[0].y() - ring[-1].y()) < 1e-10)


def _dedupe(pts: List[QgsPointXY], tol: float = 1e-9) -> List[QgsPointXY]:
    if not pts:
        return pts
    out = [pts[0]]
    for p in pts[1:]:
        q = out[-1]
        if abs(p.x() - q.x()) > tol or abs(p.y() - q.y()) > tol:
            out.append(p)
    return out


def _pt_key(p: QgsPointXY) -> Tuple[float, float]:
    return (p.x(), p.y())


def _is_beyond_end(master: "_MasterPath", pt: QgsPointXY,
                   seg_i: int, t: float) -> bool:
    """
    True when ``pt``'s nearest path point is the path's first/last point AND
    ``pt`` lies PAST it.  Such points are not alongside the path and are
    never moved, densified or used as anchors.
    """
    if seg_i < 0:
        return False
    first = seg_i == 0 and t <= 1e-12
    last = seg_i == master._nseg - 1 and t >= 1 - 1e-12
    if not (first or last):
        return False
    a, b = master.vertices[seg_i], master.vertices[seg_i + 1]
    sx, sy = b.x() - a.x(), b.y() - a.y()
    L2 = sx * sx + sy * sy
    if L2 <= 1e-18:
        return False
    u = ((pt.x() - a.x()) * sx + (pt.y() - a.y()) * sy) / L2
    return (first and u < -1e-9) or (last and u > 1 + 1e-9)


def _canon_edge_interior(a: QgsPointXY, b: QgsPointXY, master: "_MasterPath",
                         tolerance: float) -> List[QgsPointXY]:
    """
    Interior densification vertices for the UNDIRECTED edge a-b, returned
    in a->b order.

    The vertices are always generated walking from the lexicographically
    smaller endpoint to the larger one, then reversed if the caller's edge
    runs the other way.  Two neighbouring parcels that share this edge
    traverse it in opposite directions; generating from a fixed end gives
    both of them bit-identical vertices.  (Generating from ``a`` every time
    -- the old behaviour -- put the new vertices at different places on the
    two sides of every shared boundary, which is what opened gaps/overlaps.)
    """
    flip = _pt_key(b) < _pt_key(a)
    ca, cb = (b, a) if flip else (a, b)

    step = master.step
    seg_len = math.hypot(cb.x() - ca.x(), cb.y() - ca.y())
    if seg_len <= step:
        return []
    if master.seg_min_dist(ca, cb, tolerance) > tolerance:
        return []

    k = int(seg_len // step)
    inv = 1.0 / seg_len
    dx, dy = cb.x() - ca.x(), cb.y() - ca.y()
    pts: List[QgsPointXY] = []
    # A candidate farther than ``tolerance`` from the path's bounding box can
    # never pass the distance test below, so only the stretch of the edge
    # inside that box is sampled (a 50 m edge with a 5 cm step used to be
    # sampled ~1000 times even where it was nowhere near the path).
    j_lo, j_hi = 1, k
    bb = master._bb
    g = tolerance + step
    res = _clip_segment(ca.x(), ca.y(), cb.x(), cb.y(),
                        bb[0] - g, bb[1] - g, bb[2] + g, bb[3] + g)
    if res is None:
        return []
    j_lo = max(1, int(math.floor(res[0] * seg_len / step)) - 1)
    j_hi = min(k, int(math.ceil(res[1] * seg_len / step)) + 1)
    for j in range(j_lo, j_hi + 1):
        t = (j * step) * inv
        if t >= 1.0 - 1e-12:
            break
        cand = QgsPointXY(ca.x() + dx * t, ca.y() + dy * t)
        # Only keep vertices that are themselves within tolerance (a long
        # edge that merely grazes the path must not be flooded with
        # useless vertices).
        d, si, tt = master.project(cand, tolerance)
        if d <= tolerance and not _is_beyond_end(master, cand, si, tt):
            pts.append(cand)
    if flip:
        pts.reverse()
    return pts


def _densify_near_master(pts: List[QgsPointXY], master: "_MasterPath",
                         tolerance: float, closed: bool
                         ) -> Tuple[List[QgsPointXY], List[int]]:
    """
    Subdivide (at the master step) only the edges that come within
    tolerance of the path.  Direction independent -- see
    ``_canon_edge_interior``.

    Returns ``(points, edge_ids)``; ``edge_ids[i]`` is the index of the
    ORIGINAL edge (``pts[e] -> pts[e+1]``) that output point ``i`` lies on
    / starts.  It lets the aligner recover the true direction of a parcel
    divider after densification.
    """
    n = len(pts)
    if n < 2:
        return pts, [0] * len(pts)

    out: List[QgsPointXY] = []
    eids: List[int] = []
    edge_count = n if closed else n - 1
    for i in range(edge_count):
        a = pts[i]
        b = pts[(i + 1) % n]
        out.append(a)
        eids.append(i)
        for q in _canon_edge_interior(a, b, master, tolerance):
            out.append(q)
            eids.append(i)
    if not closed:
        out.append(pts[-1])
        eids.append(max(0, n - 2))
    return out, eids


# ══════════════════════════════════════════════════════════════════════════════
# Vertex classification + master snapping helpers
# ══════════════════════════════════════════════════════════════════════════════

class _BufferTest:
    """
    The single authoritative "am I inside the tolerance area" test.

    Wraps a prepared GEOS engine over the real tolerance-buffer polygon
    (``tol_buf``) so point-in-polygon tests are fast. This is the exact
    same polygon used to pre-filter features and to build the entry/exit
    boundary index — sharing it here is what guarantees vertex
    eligibility can never disagree with the buffer used everywhere else
    (see module docstring for why that disagreement used to cause kinks).
    """

    __slots__ = ("_engine", "_buf", "round_ends")

    def __init__(self, tol_buf: QgsGeometry, round_ends: bool = False):
        self._buf = tol_buf
        self.round_ends = round_ends
        try:
            eng = QgsGeometry.createGeometryEngine(tol_buf.constGet())
            eng.prepareGeometry()
            self._engine = eng
        except (AttributeError, RuntimeError, TypeError):
            # Geometry engine initialization failed
            self._engine = None

    def contains(self, pt: QgsPointXY) -> bool:
        pg = QgsGeometry.fromPointXY(pt)
        if self._engine is not None:
            try:
                return bool(self._engine.intersects(pg.constGet()))
            except (AttributeError, TypeError, RuntimeError):
                # Engine operation failed, fall back to geometry method
                pass
        try:
            return self._buf.intersects(pg)
        except (AttributeError, TypeError, ValueError):
            # Geometry intersection failed
            return False


def _classify_vertex(
    pt: QgsPointXY, master: _MasterPath, tolerance: float,
    side: str, buf_test: _BufferTest,
) -> Tuple[bool, int, float, float]:
    """
    Returns (eligible, seg_i, t, side_sign).

    eligible  : True iff pt lies inside/on the real tolerance buffer
                (``buf_test``) — honouring the side filter. Square-cap
                ends need no special handling here: ``tol_buf`` was
                already built with the correct cap style, so the flat
                cap is simply part of the polygon being tested.
    seg_i, t  : nearest master segment/parameter (valid when eligible).
    side_sign : +1 / -1 / 0, which side of the path the point falls on.
    """
    if not buf_test.contains(pt):
        return False, -1, 0.0, 0.0

    # Point is confirmed inside the real buffer, so it is always within
    # (about) tolerance of some master segment — a generous radius keeps
    # this a fast grid lookup; the unbounded scan is a rare fallback for
    # awkward square-cap corners.
    _, seg_i, t = master.project(pt, tolerance * 2.0)
    if seg_i < 0:
        seg_i, t = master.nearest_on_path(pt)

    a, b = master.vertices[seg_i], master.vertices[seg_i + 1]

    # Beyond the ends of the path: a vertex whose nearest path point is the
    # path's first/last point, but which lies PAST that point, is not
    # "alongside" the path at all.  Snapping it would drag every such vertex
    # onto the single end point (the "fan" of lines meeting in one point).
    # Leave it exactly where it is — unless Round ends are selected, in which
    # case the half-disc around the end point IS part of the alignment area
    # and those vertices belong to it, anchored at the end point.
    if _is_beyond_end(master, pt, seg_i, t) and not buf_test.round_ends:
        return False, -1, 0.0, 0.0

    cross = ((b.x() - a.x()) * (pt.y() - a.y())
             - (b.y() - a.y()) * (pt.x() - a.x()))
    s_sign = 0.0 if abs(cross) < 1e-12 else math.copysign(1.0, cross)

    eligible = True
    if side == SIDE_LEFT and s_sign < 0:
        eligible = False
    elif side == SIDE_RIGHT and s_sign > 0:
        eligible = False

    return eligible, seg_i, t, s_sign


def _snap_point_to_master(pt: QgsPointXY, master: _MasterPath,
                          tolerance: float) -> Tuple[int, float]:
    """
    Nearest CONTINUOUS position ``(seg_i, t)`` on the master path to an
    arbitrary point (used for entry/exit crossing points, which sit ON
    the tolerance buffer boundary — i.e. at ~tolerance distance from the
    path, not necessarily inside it).

    Earlier versions quantised this down to ``nearest_vertex_index``
    immediately, which is where the imprecision (and, on curved
    stretches, the non-monotonic ordering behind the v14.1.6/v14.1.7
    spike bugs) was introduced. Keeping the exact (seg_i, t) all the way
    through removes that quantisation step at the source instead of
    patching its symptoms.
    """
    _, seg_i, t = master.project(pt, max(tolerance * 2.0, master.step * 4.0))
    if seg_i < 0:
        # Rare fallback (e.g. square-cap corner): unbounded linear scan.
        seg_i, t = master.nearest_on_path(pt)
    return seg_i, t


def _pos_point(master: _MasterPath, seg_i: int, t: float, sign: float,
              offset: float, use_offset: bool) -> QgsPointXY:
    """Exact point at continuous position (seg_i, t) — the position
    every snapped coordinate is now built from."""
    v = master.point_at(seg_i, t)
    if not use_offset:
        return v
    nx, ny = master.normal_at(seg_i)
    s = sign if sign != 0.0 else 1.0
    return QgsPointXY(v.x() + s * nx * offset, v.y() + s * ny * offset)


def _master_point(master: _MasterPath, idx: int, sign: float,
                  offset: float, use_offset: bool) -> QgsPointXY:
    """Exact master VERTEX ``idx`` (used for the whole-numbered vertices
    strictly interior to a span — the endpoints of the span itself are
    continuous and go through ``_pos_point`` directly)."""
    return _pos_point(master, idx, 0.0, sign, offset, use_offset)


def _master_span(master: _MasterPath, pos0: Tuple[int, float],
                 pos1: Tuple[int, float], sign: float, offset: float,
                 use_offset: bool,
                 extras: Optional[List[Tuple[int, float]]] = None
                 ) -> List[QgsPointXY]:
    """
    Path geometry from continuous position ``pos0`` to ``pos1``,
    inclusive of the exact (non-quantised) start/end points, passing
    through every whole master vertex strictly between them **in real
    arc-length (station) order**.

    Direction and inclusion are decided from ``master.station_at`` —
    continuous, monotonically increasing arc length — instead of the
    old nearest-vertex-INDEX comparison. Vertex index is not a reliable
    stand-in for "further along the path": on a curved/bent stretch two
    points can have nearest-vertex indices that are out of station
    order even though their true arc-length positions are correctly
    ordered. That mismatch is exactly what produced the self-crossing
    spikes fixed (only partially, by later band-aids) in v14.1.6/7.
    """
    seg0, t0 = pos0
    seg1, t1 = pos1
    p0 = _pos_point(master, seg0, t0, sign, offset, use_offset)
    p1 = _pos_point(master, seg1, t1, sign, offset, use_offset)
    st0 = master.station_at(seg0, t0)
    st1 = master.station_at(seg1, t1)

    if abs(st1 - st0) < 1e-9:
        return [p0, p1]

    # Hairpin guard.  When the path doubles back on itself (a sharp turn or
    # two legs closer together than the tolerance), two points that are
    # right next to each other in space can be far apart ALONG the path.
    # Walking the whole stretch between them would drag the parcel out
    # along the far leg.  Legitimate spans are about as long as the straight
    # distance between their anchors, so anything much longer is replaced by
    # a direct hop.  (master.step is tolerance / 10.)
    chord = math.hypot(p1.x() - p0.x(), p1.y() - p0.y())
    if abs(st1 - st0) > 3.0 * chord + 40.0 * master.step:
        return [p0, p1]

    forward = st1 > st0
    lo_st, hi_st = (st0, st1) if forward else (st1, st0)
    lo_i, hi_i = min(seg0, seg1), max(seg0, seg1) + 1
    interior = [vi for vi in range(lo_i, hi_i + 1)
                if lo_st < master.stations[vi] < hi_st]
    if len(interior) > _MAX_SPAN_VERTICES:
        # Pathological path self-overlap — fall back to a straight hop
        # between the two anchors rather than emitting an unbounded ring.
        return [p0, p1]

    # (station, point) for every vertex strictly between the anchors.
    items = [(master.stations[vi],
              _master_point(master, vi, sign, offset, use_offset))
             for vi in interior]
    if extras:
        for (es, et) in extras:
            st = master.station_at(es, et)
            if lo_st < st < hi_st:
                items.append((st, _pos_point(master, es, et, sign,
                                             offset, use_offset)))
    items.sort(key=lambda it: it[0], reverse=not forward)

    out = [p0]
    out.extend(pt for _, pt in items)
    out.append(p1)
    return out


def _edge_path_hit(master: "_MasterPath", p: QgsPointXY, q: QgsPointXY,
                   outer: QgsPointXY) -> Optional[Tuple[int, float]]:
    """
    Where does the segment p-q cross the path?  Returns the continuous
    master position ``(seg_i, t)`` of the crossing closest to ``outer``
    (the end of the segment that lies away from the path), or None.

    Direction independent (canonical end-point order) so both parcels that
    share this edge obtain the identical point.
    """
    if _pt_key(q) < _pt_key(p):
        p, q = q, p
    c = master._cell
    px, py = p.x(), p.y()
    qx, qy = q.x(), q.y()

    # Two neighbouring parcels share their frontage edge, so the same
    # crossing query is normally issued twice.  Cache every crossing on the
    # (direction independent) edge and pick the one nearest ``outer`` here.
    edge_key = (px, py, qx, qy)
    crossings = master._ecache.get(edge_key)
    if crossings is None:
        crossings = []
        ex0, ex1 = min(px, qx), max(px, qx)
        ey0, ey1 = min(py, qy), max(py, qy)
        pad = 1e-4          # absorbs the 1e-9 parameter tolerance below
        cells = _grid_cells(px, py, qx, qy, c, c, master._bb)
        seen = set()
        AX = master._ax
        AY = master._ay
        DX = master._dx
        DY = master._dy
        L2S = master._l2
        for cell_key in cells:
            for si in master._grid.get(cell_key, ()):
                if si in seen:
                    continue
                seen.add(si)
                ax = AX[si]
                ay = AY[si]
                bx = AX[si + 1]
                by = AY[si + 1]
                if (max(ax, bx) < ex0 - pad or min(ax, bx) > ex1 + pad
                        or max(ay, by) < ey0 - pad
                        or min(ay, by) > ey1 + pad):
                    continue
                hit = _seg_seg_intersection(p, q, master.vertices[si],
                                            master.vertices[si + 1])
                if hit is None:
                    continue
                hx, hy = hit[1].x(), hit[1].y()
                L2 = L2S[si]
                if L2 <= 1e-18:
                    continue
                u = ((hx - ax) * DX[si] + (hy - ay) * DY[si]) / L2
                u = min(1.0, max(0.0, u))
                crossings.append((si, u, hx, hy))
        if len(master._ecache) > 100000:
            master._ecache.clear()
        master._ecache[edge_key] = crossings

    if not crossings:
        return None
    ox, oy = outer.x(), outer.y()
    best = None
    for si, u, hx, hy in crossings:
        d2 = (hx - ox) ** 2 + (hy - oy) ** 2
        key = (d2, si)
        if best is None or key < best[0]:
            best = (key, si, u)
    return best[1], best[2]


def _edge_probe(master: "_MasterPath", a: QgsPointXY, b: QgsPointXY,
                tolerance: float):
    """(distance, seg_i, t) of the point of edge a-b that is NEAREST to the
    path - the place where the edge really meets / touches the path - used to
    judge how the edge relates to it (parallel = frontage, oblique = divider).

    The edge midpoint was used before, which is far from the path for a LONG
    edge that only reaches the path at one end, and a point near an end can be
    far from where a tangent edge actually touches the path (a parcel side
    that runs tangentially into a curved path looked 30+ degrees oblique).
    The edge is sampled (coarse, then refined around the best sample); the
    sampling is made in canonical end-point order so both parcels that share
    the edge get the identical answer."""
    if _pt_key(b) < _pt_key(a):
        a, b = b, a
    return _edge_probe_uncached(master, a, b, tolerance)


def _edge_probe_uncached(master, a, b, tolerance):
    ax, ay = a.x(), a.y()
    ex, ey = b.x() - ax, b.y() - ay
    le = math.hypot(ex, ey)
    radius = 2.0 * tolerance
    best = (float("inf"), -1, 0.0)
    if le < 1e-12:
        return master.project(a, radius)

    def probe(u):
        return master.project(QgsPointXY(ax + ex * u, ay + ey * u), radius)

    n = int(min(24, max(4, math.ceil(le / max(tolerance * 0.5, 1e-9)))))
    bu = 0.5
    for k in range(n + 1):
        u = k / n
        r = probe(u)
        if r[1] >= 0 and r[0] < best[0] - 1e-12:
            best, bu = r, u
    if best[1] < 0:
        return best
    lo, hi = max(0.0, bu - 1.0 / n), min(1.0, bu + 1.0 / n)
    for k in range(9):
        u = lo + (hi - lo) * k / 8.0
        r = probe(u)
        if r[1] >= 0 and r[0] < best[0] - 1e-12:
            best = r
    return best




# A divider is only treated as one when it is at least this oblique to the
# path (sin 30 deg).  Dividers of oblique (diagonal) parcels commonly meet
# the road at 30-45 deg; the old fixed 45 deg cut-off classified those as
# "running along the path", so they were MOVED onto the path (bent into a
# diagonal stub) instead of being extended / trimmed straight to it.
_DIVIDER_MIN_SIN = 0.17
# An edge that is this much (in sin terms) more oblique than the neighbouring
# edge at an in-zone corner is the divider, the neighbour is the frontage.
_REL_DIVIDER_GAP = 0.25


def _edge_path_sin(master: "_MasterPath", a: QgsPointXY, b: QgsPointXY,
                   tolerance: float) -> Optional[float]:
    """sin(angle between edge a-b and the local path segment) or None."""
    ex, ey = b.x() - a.x(), b.y() - a.y()
    le = math.hypot(ex, ey)
    if le < 1e-12:
        return None
    d, si, _t = _edge_probe(master, a, b, tolerance)
    if si < 0:
        return None
    pa, pb = master.vertices[si], master.vertices[si + 1]
    px, py = pb.x() - pa.x(), pb.y() - pa.y()
    lp = math.hypot(px, py)
    if lp < 1e-12:
        return None
    return abs(ex * py - ey * px) / (le * lp)


def _prepass_road(rings_by_feature, master: "_MasterPath", tolerance: float,
                  side: str, buf_test, check=None) -> Tuple[set, set, set]:
    """
    Decide, ONCE for the whole layer, which boundary is moved.

    Returns ``(road_keys, along_edges, divider_edges)``:
      * ``along_edges``   -- original edges that run along the path;
      * ``divider_edges`` -- original edges that arrive ACROSS the path
        (parcel dividers) -- never moved, only extended / trimmed;
      * ``road_keys``     -- vertices inside the tolerance area that touch at
        least one along edge.
    An edge is a divider when it is shared with another parcel and at least
    30 deg oblique to the path, or when it is clearly more oblique than the
    neighbouring edge at an in-zone corner (the frontage).  Everything is
    computed globally so two parcels sharing a vertex or an edge always agree.
    """
    road_keys: set = set()
    along_edges: set = set()
    divider_edges: set = set()

    # edges that occur in more than one ring (= shared parcel dividers)
    count: Dict = {}
    for rings in rings_by_feature:
        if check is not None:
            check()             # v15.5.20: Cancel is honoured in the prep phase
        for ring in rings:
            pts = ring[:-1] if _has_closing_dup(ring) else ring[:]
            n = len(pts)
            if n < 3:
                continue
            seen_here = set()
            for i in range(n):
                ka, kb = _pt_key(pts[i]), _pt_key(pts[(i + 1) % n])
                k = (ka, kb) if ka <= kb else (kb, ka)
                if k in seen_here:
                    continue
                seen_here.add(k)
                count[k] = count.get(k, 0) + 1

    for rings in rings_by_feature:
        if check is not None:
            check()
        for ring in rings:
            pts = ring[:-1] if _has_closing_dup(ring) else ring[:]
            n = len(pts)
            if n < 3:
                continue
            zone = [_classify_vertex(p, master, tolerance, side, buf_test)[0]
                    for p in pts]
            keys = []
            sins: List[Optional[float]] = []
            for i in range(n):
                j = (i + 1) % n
                ka, kb = _pt_key(pts[i]), _pt_key(pts[j])
                keys.append((ka, kb) if ka <= kb else (kb, ka))
                sins.append(_edge_path_sin(master, pts[i], pts[j], tolerance)
                            if (zone[i] or zone[j]) else None)
            al = []
            for i in range(n):
                j = (i + 1) % n
                s_i = sins[i]
                if s_i is None:
                    al.append(False)
                    continue
                is_al = s_i <= _ALONG_SIN
                if is_al and s_i >= _DIVIDER_MIN_SIN:
                    # oblique edge: divider if shared with another parcel ...
                    if count.get(keys[i], 1) > 1:
                        is_al = False
                    else:
                        # ... or clearly more oblique than a neighbouring edge
                        for nb in ((i - 1) % n, (i + 1) % n):
                            s_nb = sins[nb]
                            if (s_nb is not None and s_nb <= _ALONG_SIN
                                    and s_i - s_nb >= _REL_DIVIDER_GAP):
                                is_al = False
                                break
                al.append(is_al)
                if is_al:
                    along_edges.add(keys[i])
                elif s_i > _ALONG_SIN or s_i >= _DIVIDER_MIN_SIN:
                    divider_edges.add(keys[i])
            for i in range(n):
                if zone[i] and (al[i] or al[(i - 1) % n]):
                    road_keys.add(_pt_key(pts[i]))

    # ── Corner CUT by the path (v15.5.9) ─────────────────────────────────
    # A parcel corner inside the tolerance area whose incident edges are all
    # dividers (they cross / touch the path obliquely, none runs along it) was
    # never marked, so the corner stayed where it was while the path replaced
    # it on the neighbouring parcel - leaving a stub from the old corner to the
    # path.  When at least two of the edges meeting at a vertex touch the path
    # AWAY from that vertex, the path is cutting that corner off: the vertex is
    # a road vertex.  Decided once per vertex for the whole layer, so every
    # parcel sharing the corner agrees.
    try:
        inc: Dict = {}
        for rings in rings_by_feature:
            for ring in rings:
                pts = ring[:-1] if _has_closing_dup(ring) else ring[:]
                n = len(pts)
                if n < 3:
                    continue
                for i in range(n):
                    ka, kb = _pt_key(pts[i]), _pt_key(pts[(i + 1) % n])
                    inc.setdefault(ka, set()).add(kb)
                    inc.setdefault(kb, set()).add(ka)
        touch = max(tolerance * 1e-4, 1e-9)
        reach = 2.0 * tolerance
        for key, nbrs in inc.items():
            if key in road_keys or len(nbrs) < 2:
                continue
            p = QgsPointXY(key[0], key[1])
            if not _classify_vertex(p, master, tolerance, side, buf_test)[0]:
                continue
            dv0, si0, _t0 = master.project(p, reach)
            if si0 < 0 or dv0 <= touch:
                continue
            hits = 0
            for nk in nbrs:
                q = QgsPointXY(nk[0], nk[1])
                if master.seg_min_dist(p, q, reach) <= touch:
                    hits += 1
            if hits >= 2:
                road_keys.add(key)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        pass
    return road_keys, along_edges, divider_edges


def _edge_key(orig: List[QgsPointXY], e: int):
    """Direction-independent identity of original edge ``e`` of a ring."""
    a, b = orig[e], orig[(e + 1) % len(orig)]
    ka, kb = _pt_key(a), _pt_key(b)
    return (ka, kb) if ka <= kb else (kb, ka)


def _ext_level(no_ext, key) -> int:
    """Fallback level of a divider (see _NEAREST_LEVEL); 0 = untouched."""
    if not no_ext:
        return 0
    if isinstance(no_ext, dict):
        return no_ext.get(key, 0)
    return _NEAREST_LEVEL if key in no_ext else 0      # legacy set


def _edge_len(orig: List[QgsPointXY], e: int, no: int) -> float:
    a, b = orig[e % no], orig[(e + 1) % no]
    return math.hypot(b.x() - a.x(), b.y() - a.y())


def _effective_level(orig: List[QgsPointXY], e: int, lvl: int, no: int,
                     minlen: float) -> int:
    """Fallback level counted from the first REAL edge.  When the edge next
    to the path is only a jog (shorter than ``minlen``) it is not a base, so
    level 0 already means "the first real edge before it" (v14.11.1)."""
    return lvl + 1 if _edge_len(orig, e, no) < minlen else lvl


def _walk_base(orig: List[QgsPointXY], e: int, step: int, lvl: int,
               no: int, closed: bool, minlen: float) -> Optional[int]:
    """Index of the edge ``lvl`` qualifying edges away from edge ``e``
    (``step`` = -1 walks backwards, +1 forwards).  Edges shorter than
    ``minlen`` never qualify (they are jogs, not the divider's direction).
    ``lvl`` 0 is ``e`` itself."""
    if lvl <= 0:
        return e % no
    cnt, i = 0, e
    for _ in range(no):
        i += step
        if not closed and not (0 <= i < no - 1):
            return None
        i %= no
        a, b = orig[i], orig[(i + 1) % no]
        if math.hypot(b.x() - a.x(), b.y() - a.y()) >= minlen:
            cnt += 1
            if cnt == lvl:
                return i
    return None


def _edges_differ(orig: List[QgsPointXY], i: int, j: int, no: int) -> bool:
    """Do edges i and j point in clearly different directions (> ~3 deg)?"""
    a, b = orig[i], orig[(i + 1) % no]
    c, d = orig[j], orig[(j + 1) % no]
    ux, uy, vx, vy = b.x() - a.x(), b.y() - a.y(), d.x() - c.x(), d.y() - c.y()
    lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
    if lu < 1e-12 or lv < 1e-12:
        return False
    return abs(ux * vy - uy * vx) / (lu * lv) > 0.052


def _log_ext(ext_log, orig, e, lvl, step, no, closed, minlen, base):
    """Record that the divider with edge ``e`` was extended.  When a
    clearly different earlier edge exists (a jog at the end of the divider)
    it is also tagged, so a failed result can retry along that edge."""
    if ext_log is None:
        return
    key = _edge_key(orig, e)
    ext_log.append(key)
    if lvl < _NEAREST_LEVEL - 1:
        nb = _walk_base(orig, e, step, lvl + 1, no, closed, minlen)
        if nb is not None and base is not None and _edges_differ(orig, base, nb, no):
            ext_log.append(("J", key))


def _extend_to_path(master: "_MasterPath", ea: QgsPointXY, eb: QgsPointXY,
                    ref: QgsPointXY, outside: QgsPointXY, inside: QgsPointXY,
                    max_dist: float) -> Optional[Tuple[int, float]]:
    """
    Where does a parcel divider, EXTENDED along its own direction, meet the
    path?

    ``ea``-``eb`` are the end points of the divider's original edge, ``ref``
    a point on it where it enters the tolerance area, and ``outside`` /
    ``inside`` two consecutive ring points (outside / inside the tolerance
    area) that tell which way "towards the path" is.  Returns
    the continuous master position ``(seg_i, t)`` of the nearest crossing
    of the divider's line with the path on the inward side, within
    ``max_dist`` of ``ref`` -- or None (divider parallel to the path, or
    not reaching it).

    Direction independent: the line is always built from its lexicographically
    ordered end points, so the two parcels on either side of a divider obtain
    the identical point.
    """
    if _pt_key(eb) < _pt_key(ea):
        ea, eb = eb, ea
    dx, dy = eb.x() - ea.x(), eb.y() - ea.y()
    L2 = dx * dx + dy * dy
    if L2 < 1e-18:
        return None
    L = math.sqrt(L2)
    sgn = 1.0 if ((inside.x() - outside.x()) * dx
                  + (inside.y() - outside.y()) * dy) >= 0 else -1.0
    t_ref = ((ref.x() - ea.x()) * dx + (ref.y() - ea.y()) * dy) / L2

    # candidate master segments: grid cells along the search ray
    far = QgsPointXY(ref.x() + sgn * dx / L * max_dist,
                     ref.y() + sgn * dy / L * max_dist)
    c = master._cell
    ix0 = int(math.floor((min(ref.x(), far.x()) - max_dist * 0.05) / c))
    ix1 = int(math.floor((max(ref.x(), far.x()) + max_dist * 0.05) / c))
    iy0 = int(math.floor((min(ref.y(), far.y()) - max_dist * 0.05) / c))
    iy1 = int(math.floor((max(ref.y(), far.y()) + max_dist * 0.05) / c))

    V = master.vertices
    best = None          # (|dt|*L, seg_i, u)
    seen = set()
    for ix in range(ix0, ix1 + 1):
        for iy in range(iy0, iy1 + 1):
            for si in master._grid.get((ix, iy), ()):
                if si in seen:
                    continue
                seen.add(si)
                A, B = V[si], V[si + 1]
                sx, sy = B.x() - A.x(), B.y() - A.y()
                den = dx * sy - dy * sx
                # Only dividers that cross the path at a real angle are
                # extended.  A divider that runs nearly parallel to the path
                # would be "extended" over a huge distance to a far-away
                # crossing; those use the nearest-point anchor instead.
                if abs(den) < _MIN_EXTEND_SIN * L * math.hypot(sx, sy):
                    continue
                ax, ay = A.x() - ea.x(), A.y() - ea.y()
                t = (ax * sy - ay * sx) / den
                u = (ax * dy - ay * dx) / den
                if u < -1e-9 or u > 1.0 + 1e-9:
                    continue
                dist = sgn * (t - t_ref) * L
                if dist < -1e-9 or dist > max_dist:
                    continue
                key = (dist, si)
                if best is None or key < best[0:2]:
                    best = (dist, si, min(1.0, max(0.0, u)))
    if best is None:
        return None
    return best[1], best[2]



def _snap_whole_inside(
    pts: List[QgsPointXY], master: _MasterPath,
    seg_i_list: List[int], t_list: List[float], sign_list: List[float],
    offset: float, trace_fill: bool, closed: bool,
) -> List[QgsPointXY]:
    """
    Fallback for a ring/line entirely inside the tolerance area (no
    outside anchor exists, so there is no entry/exit to compute).  Every
    vertex is snapped individually (to its exact continuous position —
    no vertex-index rounding); Fit mode additionally fills, pair by
    pair, the master geometry between consecutive snapped positions via
    ``_master_span`` so the whole loop traces the path with correct,
    station-ordered direction on every pair (including curved ones).
    """
    use_offset = abs(offset) > 1e-12
    n = len(pts)
    positions = [(seg_i_list[i], t_list[i]) for i in range(n)]
    out_pts = [_pos_point(master, seg_i_list[i], t_list[i], sign_list[i],
                          offset, use_offset) for i in range(n)]

    if not trace_fill:
        return _dedupe(out_pts)

    pair_count = n if closed else n - 1
    filled: List[QgsPointXY] = []
    last_span_end = None
    for i in range(pair_count):
        j = (i + 1) % n
        span = _master_span(master, positions[i], positions[j],
                            sign_list[i], offset, use_offset)
        filled.extend(span[:-1])
        last_span_end = span[-1]
    if not closed and last_span_end is not None:
        filled.append(last_span_end)
    return _dedupe(filled)


# ══════════════════════════════════════════════════════════════════════════════
# Entry/exit ring processing — the core fix
# ══════════════════════════════════════════════════════════════════════════════

def _process_ring(
    pts: List[QgsPointXY],
    master: _MasterPath,
    boundary_idx: _BoundaryIndex,
    tolerance: float,
    side: str,
    offset: float,
    buf_test: _BufferTest,
    trace_fill: bool,
    closed: bool,
    eids: Optional[List[int]] = None,
    orig: Optional[List[QgsPointXY]] = None,
    no_ext: Optional[set] = None,
    ext_log: Optional[list] = None,
    edge_mode: bool = False,
    road_keys: Optional[set] = None,
    along_edges: Optional[set] = None,
    divider_edges: Optional[set] = None,
) -> List[QgsPointXY]:
    """
    Process one (already densified) ring or line against the path —
    pure buffer-containment run based (v14.3).

    A vertex is eligible iff it lies inside the tolerance buffer of the
    path (``_classify_vertex`` — a real geometric containment test, not
    an angle heuristic). Maximal runs of consecutive eligible vertices
    are replaced (Fit) or re-anchored (Preserve); the exact entry/exit
    buffer-boundary crossing is computed on the edge immediately before
    and after each run. There is no separate judgement about whether an
    edge "counts" as following the path — anything inside the buffer
    moves, anything outside stays exactly as drawn.
    """
    n = len(pts)
    if n < 2:
        return pts

    use_offset = abs(offset) > 1e-12

    elig: List[bool] = [False] * n
    seg_i_list: List[int] = [-1] * n
    t_list: List[float] = [0.0] * n
    sign_list: List[float] = [0.0] * n
    for i, p in enumerate(pts):
        e, si, t, s = _classify_vertex(p, master, tolerance, side, buf_test)
        elig[i], seg_i_list[i], t_list[i], sign_list[i] = e, si, t, s

    # ── Edge-aware mode ("Align Edge") ───────────────────────────────────
    # Only the boundary that runs ALONG the path is moved.  A vertex that
    # lies inside the tolerance area but touches nothing except dividers
    # (edges that arrive across the path) is NOT moved: dividers keep their
    # own shape, and only the end that meets the moved boundary slides along
    # its own line (see _extend_to_path).
    zone = list(elig)          # inside the tolerance area (before road/divider split)
    if edge_mode and closed and eids is not None and orig is not None \
            and road_keys is not None and len(orig) >= 2 and any(elig):
        road = [False] * n
        for i in range(n):
            if not elig[i]:
                continue
            e = eids[i]
            a_o, b_o = orig[e], orig[(e + 1) % len(orig)]
            if _pt_key(pts[i]) == _pt_key(a_o):
                road[i] = _pt_key(pts[i]) in road_keys      # original vertex
            else:                                            # inserted point
                ek = _edge_key(orig, e)
                road[i] = (ek in along_edges
                           or (_pt_key(a_o) in road_keys
                               and _pt_key(b_o) in road_keys
                               and not (divider_edges and ek in divider_edges)))
        elig = road

    if not any(elig):
        return pts   # untouched — shape preserved byte for byte

    if all(elig):
        return _snap_whole_inside(pts, master, seg_i_list, t_list,
                                  sign_list, offset, trace_fill, closed)

    def _snap_mi(vi: int) -> Tuple[int, float]:
        # Already a continuous (seg_i, t) from _classify_vertex — no
        # index-rounding step here any more.
        return seg_i_list[vi], t_list[vi]

    def _emit_run(out: List[QgsPointXY], run: List[int],
                  prev_pt: Optional[QgsPointXY],
                  next_pt: Optional[QgsPointXY],
                  prev_i: Optional[int] = None,
                  next_i: Optional[int] = None,
                  k_start: int = 0) -> int:
        """
        Snap one maximal run of consecutive in-buffer vertices.
        ``prev_pt``/``next_pt`` are the raw points immediately outside
        the run (None when the run runs off the end of an open line).

        Anchoring (the important part):  where the ring leaves the
        tolerance area along a parcel DIVIDER, the divider is EXTENDED (or
        trimmed) along its own direction until it meets the path, and that
        meeting point is the anchor.  The old behaviour dropped every
        anchor to the *nearest* path point, which bends each divider
        sideways and, near the ends of the path, collapses them into a fan.
        Only when a divider cannot reach the path (parallel to it) does it
        fall back to the nearest-point anchor.
        """
        v0, v1 = run[0], run[-1]
        reach = 6.0 * tolerance
        can_ext = eids is not None and orig is not None and len(orig) >= 2
        no = len(orig) if orig is not None else 0

        # ── Trim: a divider that runs THROUGH the path is cut at its first
        #    crossing; the divider's own vertices beyond the crossing (small
        #    jogs, corners) are dropped, not left dangling on the wrong
        #    side of the new boundary.
        trim_entry = trim_exit = None
        if trim_ok:
            rl_ = len(run)
            # backwards from the run
            cur, steps = k_start, 0
            while True:
                pk = cur - 1
                if pk < 0 and not closed:
                    break
                a_i, b_i = order[pk % m], order[cur % m]
                if elig[a_i]:
                    break
                h = _edge_path_hit(master, pts[a_i], pts[b_i], pts[a_i])
                if h is not None:
                    trim_entry = (h, steps)
                if not zone[a_i]:
                    break
                cur, steps = pk, steps + 1
                if steps > _MAX_TRIM_WALK:
                    break
            # forwards from the run
            cur, steps = k_start + rl_ - 1, 0
            while True:
                nk = cur + 1
                if nk >= m and not closed:
                    break
                a_i, b_i = order[cur % m], order[nk % m]
                if elig[b_i] or b_i in run:
                    break
                h = _edge_path_hit(master, pts[a_i], pts[b_i], pts[b_i])
                if h is not None:
                    trim_exit = (h, steps)
                if not zone[b_i]:
                    break
                cur, steps = nk, steps + 1
                if steps > _MAX_TRIM_WALK:
                    break
        skip = 0
        if trim_entry is not None:
            for _ in range(trim_entry[1]):
                if out:
                    out.pop()

        entry_cross = (boundary_idx.find_crossing(prev_pt, pts[v0], pts[v0])
                       if prev_pt is not None and trim_entry is None else None)
        entry_mi = None
        entry_ext = False
        if trim_entry is not None:
            entry_mi, entry_ext = trim_entry[0], True
        elif prev_pt is not None and can_ext and prev_i is not None \
                and _ext_level(no_ext, _edge_key(orig, eids[prev_i])) \
                < _NEAREST_LEVEL:
            e = eids[prev_i]
            minlen = tolerance * _BASE_MIN_FRAC
            lvl = _effective_level(
                orig, e, _ext_level(no_ext, _edge_key(orig, e)), no, minlen)
            be = _walk_base(orig, e, -1, lvl, no, closed, minlen)
            pop_n, ok = 0, be is not None
            if ok and lvl > 0:
                # The jog edge(s) between the base edge and the path are
                # dropped: the divider is extended straight from the end of
                # the base edge.  Find that vertex among the points already
                # written.
                tgt = _pt_key(orig[(be + 1) % no])
                ok, c = False, 0
                while c < _MAX_TRIM_WALK:
                    c += 1
                    if k_start - c < 0 and not closed:
                        break
                    jx = order[(k_start - c) % m]
                    if elig[jx]:
                        break
                    if _pt_key(pts[jx]) == tgt:
                        pop_n = c - 1
                        ok = (len(out) > pop_n
                              and _pt_key(out[-1 - pop_n]) == tgt)
                        break
                # v14.11.1: only vertices INSIDE the tolerance area may be
                # dropped with the jog (hard tolerance boundary).
                if ok and pop_n and not all(
                        zone[order[(k_start - cc) % m]]
                        for cc in range(1, pop_n + 1)):
                    ok = False
                if (not ok and _ext_level(no_ext, _edge_key(orig, e)) == 0
                        and lvl > 0):
                    # cannot skip the jog -> use the edge next to the path
                    be, pop_n, ok, lvl = e, 0, True, 0
            hit = (_extend_to_path(master, orig[be], orig[(be + 1) % no],
                                   entry_cross if entry_cross is not None
                                   else prev_pt,
                                   prev_pt, pts[v0], reach)
                   if ok else None)
            if hit is not None:
                for _ in range(pop_n):
                    out.pop()
                entry_mi, entry_ext = hit, True
                _log_ext(ext_log, orig, e, lvl, -1, no, closed, minlen, be)
        if entry_mi is None:
            entry_mi = (_snap_point_to_master(entry_cross, master, tolerance)
                        if entry_cross is not None else _snap_mi(v0))

        exit_cross = (boundary_idx.find_crossing(pts[v1], next_pt, pts[v1])
                      if next_pt is not None and trim_exit is None else None)
        exit_mi = None
        exit_ext = False
        if trim_exit is not None:
            exit_mi, exit_ext = trim_exit[0], True
            skip = trim_exit[1]
        elif next_pt is not None and can_ext \
                and _ext_level(no_ext, _edge_key(orig, eids[v1])) \
                < _NEAREST_LEVEL:
            e = eids[v1]
            minlen = tolerance * _BASE_MIN_FRAC
            lvl = _effective_level(
                orig, e, _ext_level(no_ext, _edge_key(orig, e)), no, minlen)
            be = _walk_base(orig, e, 1, lvl, no, closed, minlen)
            skip_n, ok = 0, be is not None
            if ok and lvl > 0:
                # skip the jog edge(s): continue from the START of the base
                src = _pt_key(orig[be % no])
                ok, c = False, 0
                while c <= _MAX_TRIM_WALK:
                    pos = k_start + len(run) + c
                    if pos >= m and not closed:
                        break
                    jx = order[pos % m]
                    if elig[jx] or jx in run:
                        break
                    if _pt_key(pts[jx]) == src:
                        skip_n, ok = c, True
                        break
                    c += 1
                # v14.11.1: only vertices INSIDE the tolerance area may be
                # dropped with the jog (hard tolerance boundary).
                if ok and skip_n and not all(
                        zone[order[(k_start + len(run) + cc) % m]]
                        for cc in range(skip_n)):
                    ok = False
                if (not ok and _ext_level(no_ext, _edge_key(orig, e)) == 0
                        and lvl > 0):
                    be, skip_n, ok, lvl = e, 0, True, 0
            hit = (_extend_to_path(master, orig[be], orig[(be + 1) % no],
                                   exit_cross if exit_cross is not None
                                   else next_pt,
                                   next_pt, pts[v1], reach)
                   if ok else None)
            if hit is not None:
                skip = skip_n
                exit_mi, exit_ext = hit, True
                _log_ext(ext_log, orig, e, lvl, 1, no, closed, minlen, be)
        if exit_mi is None:
            exit_mi = (_snap_point_to_master(exit_cross, master, tolerance)
                       if exit_cross is not None else _snap_mi(v1))
        # An extended divider already runs straight through its entry point,
        # so the buffer-boundary point is redundant (and would be a no-op
        # kink if left in).
        if entry_ext:
            entry_cross = None
        if exit_ext:
            exit_cross = None

        entry_sign = sign_list[v0]
        exit_sign = sign_list[v1]

        if entry_mi[0] < 0 or exit_mi[0] < 0:
            # Should not happen (master always has ≥ 2 vertices once
            # built), but never break topology — keep the run as-is.
            out.extend(pts[q] for q in run)
            return 0

        if trace_fill:
            # Fit to Path: the inside-buffer portion becomes the real
            # path geometry between the two anchors; the run's own
            # vertices are discarded entirely.
            if entry_cross is not None:
                out.append(entry_cross)
            out.extend(_master_span(master, entry_mi, exit_mi,
                                    entry_sign or exit_sign, offset,
                                    use_offset))
            if exit_cross is not None:
                out.append(exit_cross)
        else:
            # Preserve Shape: same canonical anchors as Fit, but the run's
            # own vertices are kept: each one is snapped onto the path at
            # its own continuous position and merged, in true arc-length
            # order, into the master span between the anchors.
            #
            # Why not simply snap each vertex and join them?  Every snapped
            # vertex lies ON the path, so the chain between two anchors is a
            # walk along a one-dimensional curve.  Joining the snapped
            # vertices with straight chords cuts across curved stretches,
            # and any back-tracking encloses zero area but makes the ring
            # self-overlap (invalid).  Walking the path itself, in station
            # order only, can never do either.  The old order-dependent
            # "clamp" is gone: the result no longer depends on which way a
            # neighbour happens to traverse the shared boundary.
            if entry_cross is not None:
                out.append(entry_cross)
            extras = [_snap_mi(q) for q in run]
            out.extend(_master_span(master, entry_mi, exit_mi,
                                    entry_sign or exit_sign, offset,
                                    use_offset, extras=extras))
            if exit_cross is not None:
                out.append(exit_cross)
        return skip

    # Rotate so a run of eligible vertices never wraps ambiguously across
    # the array boundary: start right after some ineligible vertex (one
    # is guaranteed to exist, since not all(elig)).
    trim_ok = False
    if closed:
        outside = [i for i in range(n) if not zone[i]]
        if edge_mode and outside:
            # start on a vertex OUTSIDE the tolerance area: trimming walks
            # (which stop at such a vertex) can then never cross the start
            # of the list.
            start = outside[0]
            trim_ok = True
        else:
            start = next(i for i in range(n) if not elig[(i - 1) % n])
        order = list(range(start, n)) + list(range(0, start))
    else:
        order = list(range(n))
    m = len(order)

    out: List[QgsPointXY] = []
    k = 0
    while k < m:
        vi = order[k]
        if not elig[vi]:
            out.append(pts[vi])
            k += 1
            continue

        # ── Maximal run of consecutive eligible vertices ─────────────
        run = [vi]
        j = k + 1
        while j < m and elig[order[j]]:
            run.append(order[j])
            j += 1
        k_start, rl = k, len(run)
        k = j

        prev_i = (order[(k_start - 1) % m]
                  if (closed or k_start > 0) else None)
        next_i = (order[(k_start + rl) % m]
                  if (closed or k_start + rl < m) else None)
        prev_pt = pts[prev_i] if prev_i is not None else None
        next_pt = pts[next_i] if next_i is not None else None

        k += _emit_run(out, run, prev_pt, next_pt, prev_i, next_i, k_start)

    return _dedupe(out)


# ══════════════════════════════════════════════════════════════════════════════
# Geometry kind helper
# ══════════════════════════════════════════════════════════════════════════════

def _geom_kind(geom: QgsGeometry) -> str:
    """'polygon' | 'line' | 'point' | 'other' — QGIS 3/4 safe."""
    try:
        t = geom.type()
    except (AttributeError, TypeError):
        return "other"
    try:
        GT = QgsWkbTypes.GeometryType
        if t == GT.PolygonGeometry:
            return "polygon"
        if t == GT.LineGeometry:
            return "line"
        if t == GT.PointGeometry:
            return "point"
    except AttributeError:
        if t == QgsWkbTypes.GeometryType.PolygonGeometry:
            return "polygon"
        if t == QgsWkbTypes.GeometryType.LineGeometry:
            return "line"
        if t == QgsWkbTypes.GeometryType.PointGeometry:
            return "point"
    return "other"


# ══════════════════════════════════════════════════════════════════════════════
# Main entry point
# ══════════════════════════════════════════════════════════════════════════════

def align_features_to_path(
    path_geom: QgsGeometry,
    features: List[QgsFeature],
    tolerance: float = 10.0,
    offset: float = 0.0,
    method: str = METHOD_FIT,
    side: str = SIDE_BOTH,
    end_style: str = END_SQUARE,
    progress_callback: Optional[Callable] = None,
    feedback_fn: Optional[Callable] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    frozen_features: Optional[List[QgsFeature]] = None,
    **_legacy_kwargs,                        # absorbs old/removed params
) -> List[Tuple[QgsFeature, QgsGeometry]]:
    """
    Align polygon / line features to the path.

    method    : METHOD_FIT     — replace the inside-buffer portion of each
                                  crossing edge with the real path geometry
                                  between its entry and exit points.
                METHOD_PRESERVE — keep each feature's own shape inside the
                                  buffer, anchoring only the entry/exit
                                  hand-off points onto the master path.
    tolerance : hard boundary in map units.  Only features intersecting the
                tolerance buffer are touched, and only vertices whose true
                distance to the path is ≤ tolerance move.

    Returns [(original_feature, new_geometry), …] for modified features.
    All modified features share bitwise-identical coordinates wherever
    their boundaries hand off to the path (Global Master Path Snapping).
    """
    if _legacy_kwargs:
        _emit(feedback_fn, "debug",
              f"Ignoring deprecated parameters: {sorted(_legacy_kwargs)}")

    def _chk():
        """Stop promptly when the caller cancelled (background task)."""
        if should_cancel is not None and should_cancel():
            raise _AlignCancelled()

    if tolerance <= 0:
        _emit(feedback_fn, "warn", "⚠️  Tolerance must be > 0 — aborting.")
        return []

    if method not in (METHOD_FIT, METHOD_PRESERVE):
        _emit(feedback_fn, "warn",
              f"⚠️  Unknown method {method!r} — using Fit to Path.")
        method = METHOD_FIT

    # Curved geometries (CircularString, CompoundCurve, CurvePolygon...) are
    # linearised on private copies; results are mapped back to the caller's
    # own feature objects before returning.
    originals: Dict[int, QgsFeature] = {}
    frozen_features = list(frozen_features or [])
    frozen_ids = {id(f) for f in frozen_features}
    if any((g := f.geometry()) is not None and not g.isNull()
           and _is_curved_wkb_type(g.wkbType()) for f in features):
        # v14.12.23 (audit C9): curved inputs are linearised on private
        # copies.  That loses curve fidelity - say so once, loudly, instead
        # of silently changing the data's meaning.
        _emit(feedback_fn, "warn",
              "⚠️  Curved geometry (CurvePolygon/CircularString) is "
              "approximated by straight segments for the alignment. The "
              "result is written back only if the target layer accepts "
              "straight geometry; a curve-typed layer keeps its original "
              "feature.")
        work: List[QgsFeature] = []
        for f in features:
            g = f.geometry()
            if (g is not None and not g.isNull() and not g.isEmpty()
                    and _is_curved_wkb_type(g.wkbType())):
                c = QgsFeature(f)
                c.setGeometry(_straighten(g))
                originals[id(c)] = f
                work.append(c)
            else:
                work.append(f)
        features = work

    _chk()
    # v14.12.29: the drawn path end is a HARD LIMIT.  v14.12.27/28 grew the
    # working path along the end tangents (up to one tolerance past each
    # end) so a divider missing the drawn end anchored straight; in his
    # live .28 run that moved geometry BEYOND the end he stopped at, which
    # he rejected ("nothing may be created or changed beyond the end of the
    # path I drew").  The extension is removed: with Square ends the
    # corridor stops at the flat cap of the drawn path and nothing past it
    # is touched.  A divider whose own line misses the drawn end falls back
    # to the nearest-point anchor inside the path extent (pre-.27
    # behaviour) - the accepted trade-off of the hard limit.
    master, base_vertices = _build_master_path(path_geom, tolerance,
                                               chk=_chk, return_base=True)
    if master is None:
        _emit(feedback_fn, "warn",
              "⚠️  Path has fewer than 2 vertices — aborting.")
        return []

    _emit(feedback_fn, "info",
          f"📌 {method} | tolerance={tolerance} | side={side} | "
          f"master: {len(master.vertices)} vertices "
          f"@ step {master.step:.4g}")

    # Tolerance buffer = the hard containment boundary.
    #
    # End style.  Square (default) = FLAT ends: geometry beyond the path ends
    # is never moved.  Round = the half-disc around each path end is part of
    # the alignment area and the vertices inside it are anchored on the end
    # point (this is the v15.5.3 behaviour; it can draw a fan of lines that
    # meet at the end point - that is what a round end means).
    round_ends = str(end_style).strip().lower() == END_ROUND.lower()
    # v14.12.23 (audit C15): a GEOS buffer over a path with thousands of
    # sharp bends is superlinear (tens of seconds, uninterruptible).  For a
    # very dense path, buffer a lightly simplified copy with the distance
    # padded by the simplification deviation, so the corridor is a safe
    # superset of the true one and only the filter gets looser, never the
    # alignment itself (snapping uses the master path, not the buffer edge).
    buf_geom = path_geom
    buf_pad = 0.0
    if len(master.vertices) > _BUFFER_SIMPLIFY_MIN:
        try:
            dev = max(tolerance * 0.02, 1e-6)
            simplified = path_geom.simplify(dev)
            if (simplified is not None and not simplified.isEmpty()
                    and len(list(simplified.vertices()))
                    < len(master.vertices) // 2):
                buf_geom = simplified
                buf_pad = dev
        except (AttributeError, TypeError, ValueError, RuntimeError):
            buf_geom, buf_pad = path_geom, 0.0
    _chk()
    tol_buf = _buffer_chunked(buf_geom, tolerance + buf_pad,
                              _CAP_ROUND if round_ends else _CAP_SQUARE,
                              _corridor_join(round_ends), chk=_chk)
    _chk()
    if tol_buf is None or tol_buf.isEmpty():
        _emit(feedback_fn, "warn",
              "⚠️  Could not build tolerance buffer — aborting.")
        return []
    tol_bbox = tol_buf.boundingBox()

    # One boundary index shared by every feature/ring in this call — this
    # is what lets adjacent parcels resolve their entry/exit crossings
    # against literally the same geometry and land on the same master
    # vertex.
    _chk()
    boundary_idx = _BoundaryIndex(_extract_rings(tol_buf), master.step * 8.0)

    # One prepared point-in-buffer test shared by every feature/ring — the
    # same ``tol_buf`` polygon already used for feature filtering and the
    # boundary index above, so vertex eligibility can never drift from it.
    buf_test = _BufferTest(tol_buf, round_ends)

    trace_fill = method == METHOD_FIT

    # ── Extend/trim anchoring is TRIED first, then verified ─────────────
    # Extending a divider along its own line is only valid where it ends on
    # a straight boundary (the usual road edge).  At other junctions (e.g.
    # three parcels meeting in a point) the extended lines of neighbouring
    # parcels cross and the parcels overlap.  Rather than guess, the result
    # is checked; every divider that took part in an overlapping / repaired
    # parcel is switched to the plain nearest-point anchor (a symmetric,
    # per-edge decision, so neighbours always agree) and the run repeated.
    road_keys = along_edges = divider_edges = None
    try:
        rings_all = []
        for feat in features:
            _chk()
            g = feat.geometry()
            if g is None or g.isEmpty() or _geom_kind(g) != "polygon":
                continue
            if not tol_bbox.intersects(g.boundingBox()):
                continue
            rings_all.append(_extract_rings(g))
        road_keys, along_edges, divider_edges = _prepass_road(
            rings_all, master, tolerance, side, buf_test, check=_chk)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        road_keys = along_edges = divider_edges = None

    holes_orig = None
    baseline_over = None      # overlaps already present in the INPUT data
    origs_for_holes: List[QgsGeometry] = []
    feat_order = {id(feat): i for i, feat in enumerate(features)}

    # Per-feature work that does not depend on the retry attempt (bbox /
    # intersects test against the tolerance buffer, validity check + repair)
    # is done ONCE instead of up to 2 x _MAX_EXT_ATTEMPTS times.
    prep_cache: Dict[int, tuple] = {}
    near_cache = None

    def _prep_feature(feat):
        orig_geom = feat.geometry()
        if orig_geom is None or orig_geom.isEmpty():
            return ("skip",)
        # ── Hard boundary: feature must intersect the tolerance buffer ────
        try:
            if not tol_bbox.intersects(orig_geom.boundingBox()):
                return ("skip",)
            if not orig_geom.intersects(tol_buf):
                return ("skip",)
        except (AttributeError, TypeError, ValueError):
            # Geometry intersection check failed, skip this feature
            return ("skip",)
        kind = _geom_kind(orig_geom)
        if kind in ("point", "other"):
            return ("ok", kind, orig_geom)
        if kind == "polygon" and not orig_geom.isGeosValid():
            area_before = orig_geom.area()
            fixed = orig_geom.makeValid()
            if fixed is None or fixed.isEmpty():
                _emit(feedback_fn, "warn",
                      f"   Feature {feat.id()}: invalid geometry, "
                      f"could not fix — skipped.")
                return ("skip",)
            # v14.12.23 (audit C8): auto-repairing an invalid input changes
            # the data's meaning (a zero-area bowtie becomes two real
            # parts).  Never do that silently.
            _emit(feedback_fn, "warn",
                  f"   Feature {feat.id()}: input geometry was INVALID "
                  f"(e.g. self-intersecting); auto-repaired before aligning "
                  f"(area {area_before:.4g} -> {fixed.area():.4g}). "
                  f"Fix the source geometry.")
            orig_geom = fixed
        return ("ok", kind, orig_geom)

    best = None
    for edge_mode in ((True, False) if road_keys is not None else (False,)):
        no_ext: Dict = {}
        n_over, over_keys = 0, set()
        for _attempt in range(_MAX_EXT_ATTEMPTS):
            results: List[Tuple[QgsFeature, QgsGeometry]] = []
            total = len(features)
            skipped_pts = 0
            ext_by_feat = {}
            repaired_keys: set = set()
            over_probs: Dict[int, list] = {}
            repair_spots: Dict[int, list] = {}

            _chk()
            for fi, feat in enumerate(features):
                if progress_callback:
                    progress_callback(fi + 1, total)
                _chk()

                prep = prep_cache.get(id(feat))
                if prep is None:
                    prep = _prep_feature(feat)
                    prep_cache[id(feat)] = prep
                if prep[0] == "skip":
                    continue
                kind, orig_geom = prep[1], prep[2]
                ext_log: list = []
                ext_by_feat[id(feat)] = ext_log
                if kind == "point":
                    skipped_pts += 1
                    continue
                if kind == "other":
                    continue

                new_parts: List[QgsGeometry] = []
                for part in orig_geom.parts():
                    try:
                        if kind == "polygon":
                            rings_in = [_ring_to_pointxy_list(part.exteriorRing())]
                            rings_in += [
                                _ring_to_pointxy_list(part.interiorRing(hi))
                                for hi in range(part.numInteriorRings())
                            ]
                            rings_out: List[List[QgsPointXY]] = []
                            for ri, ring in enumerate(rings_in):
                                if not ring:
                                    continue
                                work = ring[:-1] if _has_closing_dup(ring) else ring[:]
                                dens, eids = _densify_near_master(
                                    work, master, tolerance, closed=True)
                                snapped = _process_ring(
                                    dens, master, boundary_idx, tolerance, side,
                                    offset, buf_test, trace_fill, closed=True,
                                    eids=eids, orig=work,
                                    no_ext=no_ext, ext_log=ext_log,
                                    edge_mode=edge_mode,
                                    road_keys=road_keys,
                                    along_edges=along_edges,
                                    divider_edges=divider_edges)
                                # v14.12.23 (audit C1/C3/C4): the wedge
                                # collapse only runs on the EXTERIOR ring
                                # (ri == 0), only when the engine actually
                                # changed the ring, and it honours the
                                # Left/Right filter and a dropped-area cap
                                # inside _collapse_wedges.  Before this, a
                                # path crossing a parcel had its far side
                                # silently deleted.
                                if (method == METHOD_FIT and offset == 0.0
                                        and len(snapped) >= 6 and ri == 0
                                        and _ring_points_changed(
                                            snapped, dens)):
                                    try:
                                        snapped = _collapse_wedges(
                                            snapped, master, tolerance,
                                            side=side)
                                    except (AttributeError, TypeError,
                                            ValueError, RuntimeError,
                                            ZeroDivisionError):
                                        pass
                                if len(snapped) < 3:
                                    snapped = work          # never emit degenerate
                                snapped = snapped + [QgsPointXY(snapped[0].x(),
                                                                snapped[0].y())]
                                rings_out.append(snapped)
                            if rings_out:
                                pg = QgsGeometry.fromPolygonXY(rings_out)
                                if pg is not None and not pg.isEmpty():
                                    new_parts.append(pg)
                        else:  # line
                            line = _ring_to_pointxy_list(part)
                            if len(line) < 2:
                                continue
                            dens, eids = _densify_near_master(
                                line, master, tolerance, closed=False)
                            snapped = _process_ring(
                                dens, master, boundary_idx, tolerance, side,
                                offset, buf_test, trace_fill, closed=False,
                                eids=eids, orig=line,
                                no_ext=no_ext, ext_log=ext_log,
                                edge_mode=False)
                            if len(snapped) < 2:
                                snapped = line
                            lg = QgsGeometry.fromPolylineXY(snapped)
                            if lg is not None and not lg.isEmpty():
                                new_parts.append(lg)
                    except Exception as exc:
                        _emit(feedback_fn, "warn",
                              f"   Feature {feat.id()}: part failed ({exc}) — kept.")
                        new_parts.append(QgsGeometry(part.clone()))

                if not new_parts:
                    continue
                new_geom = (new_parts[0] if len(new_parts) == 1
                            else QgsGeometry.collectGeometry(new_parts))
                if new_geom is None or new_geom.isEmpty():
                    continue
                if kind == "polygon" and not new_geom.isGeosValid():
                    repair_spots[id(feat)] = _invalid_spots(new_geom)
                    repaired = _repair_polygon(new_geom)
                    if repaired is None:
                        _emit(feedback_fn, "warn",
                              f"   Feature {feat.id()}: aligned geometry could not "
                              f"be made valid — left unchanged.")
                        continue
                    # v14.12.23 (audit C2): a repair that silently drops an
                    # interior ring (courtyard/building hole) or adds one is
                    # refused - the feature keeps its original shape with a
                    # loud warning instead of losing topology silently.
                    if _hole_count_of(repaired) != _hole_count_of(orig_geom):
                        _emit(feedback_fn, "warn",
                              f"   Feature {feat.id()}: the aligned geometry "
                              f"could not be made valid without changing its "
                              f"holes — left unchanged.")
                        continue
                    new_geom = repaired
                    repaired_keys.add(id(feat))
                if new_geom.equals(orig_geom):
                    continue
                results.append((feat, new_geom))

            # ── Post-pass: make shared boundaries vertex-identical ───────────────
            # NOTE: keyed by object identity, never by feat.id() — the caller may
            # pass features from several layers whose feature ids collide.
            n_over, over_keys = 0, set()
            if results:
                try:
                    region = QgsRectangle(tol_bbox)
                    region.grow(tolerance * 0.05)
                    geoms: Dict[int, QgsGeometry] = {}
                    feat_by_key: Dict[int, QgsFeature] = {}
                    if near_cache is None:
                        near_cache = []
                        for feat in features:
                            _chk()
                            g = feat.geometry()
                            if g is None or g.isEmpty():
                                continue
                            # Only features that actually touch the tolerance
                            # area take part: anything farther away is never
                            # modified.
                            if (region.intersects(g.boundingBox())
                                    and g.intersects(tol_buf)):
                                near_cache.append((feat, g))
                    for feat, g in near_cache:
                        geoms[id(feat)] = g
                        feat_by_key[id(feat)] = feat
                        if holes_orig is None:
                            origs_for_holes.append(g)
                    _chk()
                    if holes_orig is None:
                        holes_orig = _hole_count(origs_for_holes)
                    if baseline_over is None:
                        # ``geoms`` still holds the ORIGINAL geometries here
                        baseline_over = _mark_nested_baseline(
                            _overlap_pairs(geoms, (tolerance * 1e-3) ** 2),
                            geoms)
                    for feat, g in results:
                        geoms[id(feat)] = g
                        feat_by_key[id(feat)] = feat
                    _chk()
                    fixed = _unify_shared_vertices(geoms, tolerance * 1e-6,
                                                   tolerance, region, feat_order)
                    if fixed:
                        by_key = {id(f): i for i, (f, _g) in enumerate(results)}
                        for key, g in list(fixed.items()):
                            if (_geom_kind(g) == "polygon"
                                    and not g.isGeosValid()):
                                repair_spots.setdefault(key, []).extend(
                                    _invalid_spots(g))
                                g = _repair_polygon(g)
                                if g is None:
                                    continue
                                repaired_keys.add(key)
                            if key in by_key:
                                results[by_key[key]] = (results[by_key[key]][0], g)
                            else:
                                results.append((feat_by_key[key], g))
                    _chk()
                    final = dict(geoms)
                    for feat, g in results:
                        final[id(feat)] = g
                    _pairs = _overlap_pairs(final, (tolerance * 1e-3) ** 2)
                    n_over, over_keys = _overlap_info(
                        final, (tolerance * 1e-3) ** 2, baseline_over, _pairs)
                    if over_keys:
                        over_probs = _overlap_problems(
                            final, (tolerance * 1e-3) ** 2, baseline_over,
                            _pairs)
                    # gaps that did not exist before the alignment count too
                    n_over += max(0, _hole_count(list(final.values()))
                                  - holes_orig)
                except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
                    _emit(feedback_fn, "warn",
                          f"   shared-vertex cleanup skipped ({exc}).")


            offenders = over_keys | repaired_keys
            if not offenders or _attempt == _MAX_EXT_ATTEMPTS - 1:
                break
            def _collect(local: bool):
                cand_: set = set()
                jog_: set = set()
                for k in offenders:
                    probs = None
                    if local:
                        probs = (over_probs.get(k, [])
                                 + repair_spots.get(k, [])) or None
                    for ent in ext_by_feat.get(k, ()):
                        is_jog = isinstance(ent[0], str)
                        key_ = ent[1] if is_jog else ent
                        if (probs is not None
                                and not _divider_hits(key_, probs, tolerance)):
                            continue
                        if is_jog:
                            jog_.add(ent[1])    # divider with a jog at its end
                        else:
                            cand_.add(ent)
                cand_ = {k for k in cand_
                         if no_ext.get(k, 0) < _NEAREST_LEVEL}
                jog_ = {k for k in jog_
                        if no_ext.get(k, 0) < _NEAREST_LEVEL - 1}
                return cand_, jog_

            cand, jog = set(), set()
            if _attempt < _LOCAL_FALLBACK_ATTEMPTS:
                cand, jog = _collect(True)
            if not cand and not jog:
                cand, jog = _collect(False)
            if jog:
                # First retry ONLY the dividers that end in a jog, along
                # their earlier (real) direction.  Every other divider keeps
                # its straight extension.
                for k in jog:
                    no_ext[k] = no_ext.get(k, 0) + 1
            elif cand:
                # Last resort (old behaviour): nearest-point anchor.
                for k in cand:
                    no_ext[k] = _NEAREST_LEVEL
            else:
                break


        if best is None or n_over < best[0]:
            best = (n_over, results)
        if n_over == 0:
            break
        if edge_mode:
            _emit(feedback_fn, "info",
                  f"   edge-aware mode left {n_over} overlap(s)/gap(s); "
                  f"trying classic mode.")
    n_over, results = best

    if n_over:
        _emit(feedback_fn, "warn",
              f"⚠️  {n_over} overlap(s)/gap(s) remain. The "
              f"tolerance ({tolerance:g}) is larger than some "
              f"parcels near the path (or the path doubles back "
              f"within the tolerance), so they cannot all be "
              f"snapped without collapsing. Reduce the tolerance "
              f"and run again, or press Undo.")

    if skipped_pts:
        _emit(feedback_fn, "warn",
              f"   {skipped_pts} point feature(s) skipped — polygons and "
              f"lines only.")
    if method in (METHOD_FIT, METHOD_PRESERVE):
        _chk()
        results = _thin_path_vertices(results, master, tolerance,
                                      features, tol_bbox,
                                      base_vertices=base_vertices, chk=_chk)
        _chk()
        try:
            results = _apply_jog_healing(results, features, master,
                                         tolerance, tol_buf, feedback_fn,
                                         side=side, chk=_chk)
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            _emit(feedback_fn, "warn", f"   jog healing skipped ({exc}).")
        # v14.12.16: close hair-thin cracks between neighbouring parcels.
        # v14.12.28: the overlap guard inside this pass always runs
        # (logged as [overlap-guard]); on an internal error the candidates
        # pass through untouched, never the other way round.
        try:
            results = _close_hairs(results, features, tol_bbox, tol_buf,
                                   tolerance, feat_order, feedback_fn,
                                   master=master, side=side, chk=_chk)
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            _emit(feedback_fn, "warn", f"   crack closing skipped ({exc}).")
        # v14.12.11: thinning and jog healing run AFTER the shared-vertex
        # post-pass, so weld / T-junction once more as a final safety net.
        try:
            results = _final_unify(results, features, tol_bbox, tol_buf,
                                   tolerance, feat_order)
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            _emit(feedback_fn, "warn", f"   final vertex cleanup skipped ({exc}).")
    # v14.12.16: never return a result that CREATED a zero / near-zero-width
    # part or a degenerate ring: keep that feature's original geometry.
    try:
        results = _reject_collapsed(results, tolerance, feedback_fn)
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        _emit(feedback_fn, "warn", f"   collapse guard skipped ({exc}).")
    # v14.12.25: the v14.12.23 topology guard (per-feature refusal when an
    # aligned shape would open a gap / grow an overlap against a neighbour)
    # was REMOVED at the user's decision.  On real cadastral work (large
    # tolerance over small parcels) it refused half the fabric, tearing
    # shared boundaries between aligned and refused parcels - a worse
    # result than the v14.12.20 best-effort write.  Alignment now writes
    # everything best-effort again, exactly like v14.12.20, with the single
    # trailing "overlap(s)/gap(s) remain" summary warning below.
    # Only report features whose shape really changed.  The engine rewrites
    # ring start/orientation for every feature it touches, so features that
    # were already on the path used to be returned (and written) as "changed".
    results = [(f, g) for f, g in results if not _geometry_unchanged(f, g)]
    results = [(f, _restore_zm(f.geometry(), g, chk=_chk))
               for f, g in results]
    # v14.12.28: neighbour-overlap cleanup always runs.  Overlaps THIS RUN
    # created between aligned neighbours (or between an aligned feature and
    # an untouched in-range one) are clipped away: the earlier-processed
    # feature keeps its shape, the later one is cut back to the shared
    # boundary.  Never refuses, never touches unmoved features, never
    # touches overlaps that pre-date the run.
    _chk()
    try:
        results = _resolve_neighbour_overlaps(
            results, features, tolerance, feedback_fn, chk=_chk)
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        _emit(feedback_fn, "warn",
              f"   overlap cleanup skipped ({exc}).")
    _emit(feedback_fn, "info",
          f"✅ Done: {len(results)}/{total} feature(s) modified.")
    if originals:
        results = [(originals.get(id(f), f), g) for f, g in results]
    return results


def _resolve_neighbour_overlaps(results, features, tolerance,
                                feedback_fn=None, chk=None):
    """v14.12.28 (always on): clip overlaps this run created between neighbours.

    Each feature is aligned independently, so two aligned neighbours can
    diverge onto different points of a wiggly hand-drawn path and end up
    overlapping along their shared edge.  For every NEW overlap (nothing
    that already overlapped before the run), the earlier-processed feature
    keeps its geometry and the later one is clipped to the shared boundary
    (difference).  An aligned feature that newly overlaps an UNMOVED
    in-range feature is clipped against it - unmoved features are never
    changed.  A clip is skipped (overlap kept + logged) if it would empty,
    invalidate or degenerate the clipped feature.  Never refuses a write.
    """
    def _ok(g):
        return (g is not None and not g.isNull() and not g.isEmpty()
                and g.type() == QgsWkbTypes.PolygonGeometry)

    sliver = max(1e-9, (1e-3 * tolerance) ** 2)
    # final geometry per feature id: aligned result, else the original
    final: Dict[int, QgsGeometry] = {}
    pre: Dict[int, QgsGeometry] = {}
    res_index: Dict[int, int] = {}
    for i, (f, g) in enumerate(results):
        if _ok(g) and _ok(f.geometry()):
            final[f.id()] = g
            pre[f.id()] = f.geometry()
            res_index[f.id()] = i
    unmoved: Dict[int, QgsGeometry] = {}
    for f in features:
        if f.id() not in final and _ok(f.geometry()):
            unmoved[f.id()] = f.geometry()
            pre[f.id()] = f.geometry()
    if not final:
        return results

    def _pre_overlap(a, b):
        ga, gb = pre.get(a), pre.get(b)
        if ga is None or gb is None:
            return 0.0
        if not ga.boundingBox().intersects(gb.boundingBox()):
            return 0.0
        try:
            return ga.intersection(gb).area()
        except (TypeError, RuntimeError, ValueError):
            return 0.0

    order = sorted(final, key=lambda fid: res_index[fid])
    changed: Dict[int, QgsGeometry] = {}
    log: List[Tuple[int, int, float]] = []
    for _pass in range(3):
        any_change = False
        # moved x moved (priority: earlier-processed keeps its shape)
        for i, a in enumerate(order):
            ga = changed.get(a, final[a])
            for b in order[i + 1:]:
                gb = changed.get(b, final[b])
                if not ga.boundingBox().intersects(gb.boundingBox()):
                    continue
                try:
                    ar = ga.intersection(gb).area()
                except (TypeError, RuntimeError, ValueError):
                    continue
                if ar <= sliver or ar <= _pre_overlap(a, b) + sliver:
                    continue
                nb = gb.difference(ga)
                if chk is not None:
                    chk()
                if (nb.isEmpty() or not nb.isGeosValid()
                        or _collapsed_parts(nb, tolerance)
                        > _collapsed_parts(gb, tolerance)):
                    _emit(feedback_fn, "warn",
                          f"   [overlap-resolve] {a} x {b}: clip unsafe - "
                          f"overlap kept ({ar:.4g}).")
                    continue
                removed = gb.area() - nb.area()
                if removed <= sliver:
                    continue
                changed[b] = nb
                any_change = True
                log.append((a, b, removed))
                _emit(feedback_fn, "info",
                      f"   [overlap-resolve] {a} x {b}: clipped {b} by "
                      f"{removed:.4g} (run-created overlap removed).")
        # moved x unmoved-in-range (the aligned feature is clipped back)
        for a in order:
            ga = changed.get(a, final[a])
            for uid, ug in unmoved.items():
                if not ga.boundingBox().intersects(ug.boundingBox()):
                    continue
                try:
                    ar = ga.intersection(ug).area()
                except (TypeError, RuntimeError, ValueError):
                    continue
                if ar <= sliver or ar <= _pre_overlap(a, uid) + sliver:
                    continue
                na = ga.difference(ug)
                if chk is not None:
                    chk()
                if (na.isEmpty() or not na.isGeosValid()
                        or _collapsed_parts(na, tolerance)
                        > _collapsed_parts(ga, tolerance)):
                    _emit(feedback_fn, "warn",
                          f"   [overlap-resolve] {a} x {uid}: clip unsafe "
                          f"- overlap kept ({ar:.4g}).")
                    continue
                removed = ga.area() - na.area()
                if removed <= sliver:
                    continue
                changed[a] = na
                ga = na
                any_change = True
                log.append((a, uid, removed))
                _emit(feedback_fn, "info",
                      f"   [overlap-resolve] {a} x {uid}: clipped {a} by "
                      f"{removed:.4g} (overlap with untouched feature "
                      f"removed).")
        if not any_change:
            break
    if log:
        _emit(feedback_fn, "info",
              f"   [overlap-resolve] {len(log)} overlap(s) removed.")
        out = []
        for f, g in results:
            ng = changed.get(f.id())
            out.append((f, ng) if ng is not None else (f, g))
        return out
    return results


def _collapsed_parts(geom: QgsGeometry, tolerance: float) -> int:
    """Number of polygon parts that are degenerate (area ~ 0) or have a mean
    width (2*area/perimeter) below 0.1 % of the tolerance."""
    if geom is None or geom.isNull() or geom.isEmpty():
        return 0
    if geom.type() != QgsWkbTypes.PolygonGeometry:
        return 0
    n = 0
    try:
        parts = geom.asGeometryCollection()
    except (TypeError, AttributeError, RuntimeError):
        parts = [geom]
    for pg in parts:
        if pg is None or pg.isNull() or pg.isEmpty():
            continue
        per = pg.length()
        ar = pg.area()
        if per <= 0 or 2.0 * ar / per < 1e-3 * tolerance:
            n += 1
    return n


def _reject_collapsed(results, tolerance, feedback_fn=None):
    out = []
    for f, g in results:
        try:
            bad = _collapsed_parts(g, tolerance) > _collapsed_parts(
                f.geometry(), tolerance)
        except (TypeError, AttributeError, RuntimeError):
            bad = False
        if bad:
            _emit(feedback_fn, "warn",
                  f"   Feature {f.id()}: the fit would create a zero-width "
                  f"part / degenerate ring -> original geometry kept.")
            continue
        out.append((f, g))
    return out


def _straighten(geom: QgsGeometry) -> QgsGeometry:
    """Linearise circular arcs / curves (max 0.5 degree per chord).

    The engine treats a ring as a list of vertices.  For a CircularString the
    stored vertices are only the arc's start / mid / end CONTROL points, so
    using them as-is would replace every arc with straight lines through its
    mid point and destroy the shape."""
    try:
        out = geom.convertToStraightSegment(math.radians(0.5))
        if out is not None and not out.isEmpty():
            return out
    except (AttributeError, TypeError, RuntimeError, ValueError):
        pass
    try:
        seg = geom.constGet().segmentize()
        if seg is not None:
            return QgsGeometry(seg)
    except (AttributeError, TypeError, RuntimeError, ValueError):
        pass
    return geom


def _restore_zm(orig: QgsGeometry, new: QgsGeometry,
                chk: Optional[Callable] = None) -> QgsGeometry:
    """Give ``new`` (2D) the Z/M dimensions of ``orig``.

    The engine works in 2D.  Every output vertex that coincides with an
    original vertex gets that vertex's Z/M back unchanged; every other vertex
    (path vertices, crossing points) gets Z/M interpolated along the nearest
    original edge.  Returns ``new`` untouched when ``orig`` has neither.

    v14.12.23 (audit C16): the nearest-edge lookup used to scan EVERY
    original segment for EVERY unmatched output vertex (O(V*E) - tens of
    seconds on rebuilt rings).  Segments now sit in a uniform grid; a
    lookup only scans the cells near the point, expanding until it finds
    candidates (falling back to a full scan only for pathological inputs)."""
    try:
        has_z = QgsWkbTypes.hasZ(orig.wkbType())
        has_m = QgsWkbTypes.hasM(orig.wkbType())
    except (AttributeError, TypeError, RuntimeError):
        return new
    if not (has_z or has_m) or new is None or new.isEmpty():
        return new

    def _zm(v):
        return (v.z() if has_z else 0.0, v.m() if has_m else 0.0)

    exact: Dict[Tuple[float, float], Tuple[float, float]] = {}
    segs: List[Tuple[float, float, float, float, Tuple[float, float],
                     Tuple[float, float]]] = []
    for part in orig.constParts():
        chains = []
        try:
            if hasattr(part, "exteriorRing"):
                chains.append(list(part.exteriorRing().vertices()))
                for hi in range(part.numInteriorRings()):
                    chains.append(list(part.interiorRing(hi).vertices()))
            else:
                chains.append(list(part.vertices()))
        except (AttributeError, TypeError, RuntimeError):
            continue
        for pts in chains:
            for v in pts:
                exact.setdefault((v.x(), v.y()), _zm(v))
            for a, b in zip(pts, pts[1:]):
                segs.append((a.x(), a.y(), b.x(), b.y(), _zm(a), _zm(b)))
    if not exact:
        return new

    # Uniform grid over segment bounding boxes (audit C16).
    if segs:
        xs = [s[0] for s in segs] + [s[2] for s in segs]
        ys = [s[1] for s in segs] + [s[3] for s in segs]
        span = max(max(xs) - min(xs), max(ys) - min(ys), 1e-9)
        cell = max(span / 64.0, 1e-9)
        grid: Dict[Tuple[int, int], List[int]] = {}
        for si, (ax, ay, bx, by, _za, _zb) in enumerate(segs):
            ix0 = int(math.floor(min(ax, bx) / cell))
            ix1 = int(math.floor(max(ax, bx) / cell))
            iy0 = int(math.floor(min(ay, by) / cell))
            iy1 = int(math.floor(max(ay, by) / cell))
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    grid.setdefault((ix, iy), []).append(si)
    else:
        cell, grid = 1.0, {}

    def _lookup(x, y):
        hit = exact.get((x, y))
        if hit is not None:
            return hit
        best, best_d = None, float("inf")

        def _scan(cands):
            nonlocal best, best_d
            for si in cands:
                ax, ay, bx, by, za, zb = segs[si]
                dx, dy = bx - ax, by - ay
                L2 = dx * dx + dy * dy
                t = 0.0 if L2 == 0.0 else max(
                    0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / L2))
                d = (x - ax - t * dx) ** 2 + (y - ay - t * dy) ** 2
                if d < best_d:
                    best_d = d
                    best = (za[0] + t * (zb[0] - za[0]),
                            za[1] + t * (zb[1] - za[1]))

        # Expand ring by ring until no unseen cell can hold a closer
        # segment: a segment not yet seen lies entirely in cells at least
        # (ring_r + 1) cells out, i.e. at distance >= ring_r * cell.
        cx, cy = int(math.floor(x / cell)), int(math.floor(y / cell))
        for ring_r in range(0, 10000):
            if best is not None and ring_r * cell >= math.sqrt(best_d):
                break
            cands = []
            for ix in range(cx - ring_r, cx + ring_r + 1):
                for iy in range(cy - ring_r, cy + ring_r + 1):
                    if max(abs(ix - cx), abs(iy - cy)) != ring_r:
                        continue
                    cands.extend(grid.get((ix, iy), ()))
            if cands:
                _scan(cands)
            elif best is not None and (ring_r + 1) * cell >= math.sqrt(best_d):
                break
        if best is None:
            _scan(range(len(segs)))      # pathological: full scan fallback
        return best if best is not None else (0.0, 0.0)

    try:
        out = QgsGeometry(new)
        if has_z:
            out.get().addZValue(0.0)
        if has_m:
            out.get().addMValue(0.0)
        pts = [(v.x(), v.y()) for v in out.vertices()]
        for i, (x, y) in enumerate(pts):
            if chk is not None and i % 1024 == 0:
                chk()
            z, m = _lookup(x, y)
            out.moveVertex(QgsPoint(x, y, z if has_z else math.nan,
                                    m if has_m else math.nan), i)
        return out
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return new


def _geometry_unchanged(feat: QgsFeature, new_geom: QgsGeometry) -> bool:
    """True when ``new_geom`` is the same shape as the feature's original."""
    old = feat.geometry()
    if old is None or new_geom is None or old.isNull() or new_geom.isNull():
        return False
    try:
        # Same SHAPE is not enough: the engine also adds shared nodes (T-junction
        # / welded vertices) that keep neighbouring parcels topologically
        # identical along a shared edge.  A feature that only gained such a node
        # looks geometrically equal, but dropping it would leave the neighbours
        # with a node this parcel lacks.  So "unchanged" also needs the same
        # vertex count.
        if old.constGet().nCoordinates() != new_geom.constGet().nCoordinates():
            return False
        if old.isGeosEqual(new_geom):
            return True
        if (old.type() == QgsWkbTypes.PolygonGeometry
                and new_geom.type() == QgsWkbTypes.PolygonGeometry):
            diff = old.symDifference(new_geom)
            return (diff is not None and not diff.isNull()
                    and diff.area() <= 1e-9 * max(1.0, old.area()))
    except (AttributeError, TypeError, ValueError, RuntimeError):
        pass
    return False




# ══════════════════════════════════════════════════════════════════════════════
# Output vertex thinning
# ══════════════════════════════════════════════════════════════════════════════
# The master path is densified (every ~tolerance/10) so adjacent parcels get
# bit-identical coordinates, and Fit to Path copies every master vertex of a
# traced span into the parcel ring - far more vertices than the shape needs.
# After alignment, master vertices that are NOT needed to reproduce the path
# (Douglas-Peucker on the master path itself, so the decision is the same for
# every parcel) are dropped from the rings.  Only vertices that both lie
# exactly on the path and have path vertices as ring neighbours are removed,
# so entry/exit points and divider junctions are never touched.

def _dp_keep_keys(verts: List[QgsPointXY], eps: float,
                  chk: Optional[Callable] = None) -> set:
    """Douglas-Peucker over ``verts``; returns the set of kept point keys."""
    n = len(verts)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    iters = 0
    while stack:
        iters += 1
        if chk is not None and iters % 512 == 0:
            chk()
        i0, i1 = stack.pop()
        if i1 <= i0 + 1:
            continue
        ax, ay = verts[i0].x(), verts[i0].y()
        bx, by = verts[i1].x(), verts[i1].y()
        dx, dy = bx - ax, by - ay
        L = math.hypot(dx, dy)
        best_d, best_i = -1.0, -1
        for i in range(i0 + 1, i1):
            px, py = verts[i].x() - ax, verts[i].y() - ay
            if L < 1e-12:
                d = math.hypot(px, py)
            else:
                d = abs(px * dy - py * dx) / L
            if d > best_d:
                best_d, best_i = d, i
        if best_d > eps:
            keep[best_i] = True
            stack.append((i0, best_i))
            stack.append((best_i, i1))
    return {_pt_key(verts[i]) for i in range(n) if keep[i]}


# ══════════════════════════════════════════════════════════════════════════════
# Jog healing (v15.5.13)
# ══════════════════════════════════════════════════════════════════════════════
# Real parcel data often has a small STEP in a long straight boundary (a road
# edge whose two halves are not on the same line: A -> B, short hop B -> C,
# C -> D running parallel to A -> B).  After alignment such a step sits right
# next to the path and looks like a break.  Every step shorter than
# ``_JOG_MAX_FRAC`` x tolerance (at ANY distance from the path since v14.12.12)
# is closed: B and C become ONE point (the one that is on the path when there is
# one - the path stays exact - otherwise the middle of the step).  The mapping
# is decided once per vertex for the whole layer, so every parcel sharing the
# step gets the identical point and no gap / overlap is created.
_JOG_MAX_FRAC = 0.30        # longest step that is healed, x tolerance
_JOG_PARALLEL_COS = 0.906   # flanks within ~25 degrees of each other
_JOG_MIN_SIN = 0.30         # the hop must really cross the flanks


def _heal_jogs(geoms: Dict[int, QgsGeometry], master: "_MasterPath",
               tolerance: float,
               touched: Optional[set] = None,
               chk: Optional[Callable] = None) -> Dict[int, QgsGeometry]:
    """Close small steps in parallel boundaries near the path.
    ``geoms`` maps a key to its current geometry; returns only the geometries
    that changed.

    ``touched`` (v14.12.13) holds the keys of the features Align actually
    worked on (those that intersect the tolerance corridor).  Features outside
    it are FROZEN: they are never rewritten, and a step that touches a vertex
    of a frozen feature is skipped, so no gap or overlap opens next to them."""
    smax = tolerance * _JOG_MAX_FRAC
    _c = chk if callable(chk) else (lambda: None)
    # v14.12.12: jog healing has NO distance cap any more.  ``near`` is only
    # the search radius used to decide whether a point is ON the path; a jog
    # far from the path is closed at the middle of the step.
    near = tolerance * 2.0
    on_eps = max(tolerance * 1e-6, 1e-9)
    band = tolerance + max(tolerance * 1e-3, 1e-9)

    def _on_path(p: QgsPointXY) -> bool:
        d, si, _t = master.project(p, near)
        return si >= 0 and d <= on_eps

    def _near_path(p: QgsPointXY) -> bool:
        # v14.12.28: real band test again (the v14.12.12 "no distance limit"
        # let this pass move vertices 69-221 m from the path by up to 6.6 m
        # on his real data).  No vertex beyond the tolerance band may move:
        # a jog whose ends sit outside the band is left alone.
        d, si, _t = master.project(p, near)
        return si >= 0 and d <= band

    frozen_keys: set = set()
    if touched is not None:
        for key, g in geoms.items():
            if key in touched or g is None or g.isEmpty():
                continue
            for v in g.vertices():
                frozen_keys.add(_pt_key(QgsPointXY(v.x(), v.y())))
    decomp = {}
    cands = {}                      # (keyB, keyC) -> (B, C)
    adj: Dict = {}                  # vertex key -> {neighbour key: QgsPointXY}
    pt_of: Dict = {}
    _nh = 0
    for key, g in geoms.items():
        _nh += 1
        if _nh % 16 == 0:
            _c()
        if g is None or g.isEmpty():
            continue
        kind, parts = _geom_chains(g)
        if kind != "polygon":
            continue
        if touched is None or key in touched:
            decomp[key] = (kind, parts)
        for chains in parts:
            for pts, _closed in chains:
                n = len(pts)
                for i in range(n):
                    P, Q = pts[i], pts[(i + 1) % n]
                    kp, kq = _pt_key(P), _pt_key(Q)
                    if kp == kq:
                        continue
                    pt_of[kp], pt_of[kq] = P, Q
                    adj.setdefault(kp, {})[kq] = Q
                    adj.setdefault(kq, {})[kp] = P

    def _flanks(kb: str, kc: str, B: QgsPointXY, lj: float, jx: float,
                jy: float):
        """Edges leaving B (other than B-C) that cross the hop, as unit
        vectors pointing AWAY from B."""
        out = []
        for kn, Q in adj.get(kb, {}).items():
            if kn == kc:
                continue
            vx, vy = Q.x() - B.x(), Q.y() - B.y()
            lv = math.hypot(vx, vy)
            if lv < lj * 1.5:
                continue
            if abs(jx * vy - jy * vx) / (lj * lv) < _JOG_MIN_SIN:
                continue
            out.append((vx / lv, vy / lv))
        return out

    # every short edge of the layer is a candidate hop B-C
    for kb, nbrs in adj.items():
        B = pt_of[kb]
        if not _near_path(B):
            continue
        if kb in frozen_keys:
            continue
        for kc, C in nbrs.items():
            if kc <= kb or kc in frozen_keys:
                continue
            jx, jy = C.x() - B.x(), C.y() - B.y()
            lj = math.hypot(jx, jy)
            if lj < on_eps * 10 or lj > smax or not _near_path(C):
                continue
            fb = _flanks(kb, kc, B, lj, jx, jy)
            fc = _flanks(kc, kb, C, lj, -jx, -jy)
            if not fb or not fc:
                continue
            # a straight line that steps sideways: the flank leaving B and
            # the flank leaving C point in OPPOSITE directions.
            if any(ax * bx + ay * by <= -_JOG_PARALLEL_COS
                   for ax, ay in fb for bx, by in fc):
                cands.setdefault((kb, kc), (B, C))
    if not cands:
        return {}

    def _build_map(skip: set) -> Dict:
        mp: Dict = {}
        for ck in sorted(cands):
            if ck in skip:
                continue
            B, C = cands[ck]
            if ck[0] in mp or ck[1] in mp:
                continue
            if _on_path(B) and _on_path(C):
                # both ends on the path: the step lies ALONG the path, so
                # the meeting point is the path point halfway between them
                mid = QgsPointXY((B.x() + C.x()) * 0.5, (B.y() + C.y()) * 0.5)
                _d, _si, _t = master.project(mid, near)
                M = master.point_at(_si, _t) if _si >= 0 else mid
            elif _on_path(B):
                M = B
            elif _on_path(C):
                M = C
            else:
                M = QgsPointXY((B.x() + C.x()) * 0.5, (B.y() + C.y()) * 0.5)
            mp[_pt_key(B)] = M
            mp[_pt_key(C)] = M
        return mp

    def _apply(mp: Dict) -> Dict[int, QgsGeometry]:
        out: Dict[int, QgsGeometry] = {}
        for key, (kind, parts) in decomp.items():
            changed = False
            new_parts = []
            for chains in parts:
                new_chains = []
                for pts, closed in chains:
                    q = []
                    for p in pts:
                        m = mp.get(_pt_key(p))
                        if m is not None:
                            changed = True
                            p = m
                        if not q or _pt_key(q[-1]) != _pt_key(p):
                            q.append(p)
                    if len(q) > 1 and _pt_key(q[0]) == _pt_key(q[-1]):
                        q.pop()
                    new_chains.append((q, closed))
                new_parts.append(new_chains)
            if not changed:
                continue
            ng = _geom_from_chains(kind, new_parts)
            out[key] = ng
        return out

    skip: set = set()
    for _round in range(4):
        mp = _build_map(skip)
        if not mp:
            return {}
        healed = _apply(mp)
        bad_keys = {k for k, g in healed.items()
                    if g is None or g.isEmpty() or not g.isGeosValid()
                    or g.area() < geoms[k].area() * 0.5 - 1e-9}
        if not bad_keys:
            return {k: g for k, g in healed.items() if g is not None}
        # drop every step that touches a geometry that became invalid
        bad_vertex = set()
        for k in bad_keys:
            _kind, parts = decomp[k]
            for chains in parts:
                for pts, _c in chains:
                    bad_vertex.update(_pt_key(p) for p in pts)
        for ck in list(cands):
            if ck[0] in bad_vertex or ck[1] in bad_vertex:
                if ck[0] in mp or ck[1] in mp:
                    skip.add(ck)
    return {}


def _path_side_ok(master, side, p) -> bool:
    """v14.12.23 (audit P1/C4): True when point ``p`` is on a side of the
    path the user's Left/Right filter allows.  Used by every post-pass that
    moves vertices, so an excluded-side boundary is never touched."""
    if master is None or side == SIDE_BOTH:
        return True
    try:
        _d, si, _t = master.project(p, master.length + 1.0)
        if si < 0 or si + 1 >= len(master.vertices):
            return True
        a, b = master.vertices[si], master.vertices[si + 1]
        cross = ((b.x() - a.x()) * (p.y() - a.y())
                 - (b.y() - a.y()) * (p.x() - a.x()))
        if abs(cross) < 1e-12:
            return True
        if side == SIDE_LEFT and cross < 0:
            return False
        if side == SIDE_RIGHT and cross > 0:
            return False
    except (AttributeError, TypeError, RuntimeError):
        return True
    return True


def _apply_jog_healing(results, features, master, tolerance, tol_buf,
                       feedback_fn, side=SIDE_BOTH, chk=None):
    """Run ``_heal_jogs`` over the features Align worked on (the ones in
    ``results``) and merge the healed geometries back into ``results``.
    Other polygons are only read, as frozen neighbours."""
    # v14.12.24 (re-audit C17): honour Cancel in this pass too.
    _c = chk if callable(chk) else (lambda: None)
    # v14.12.19: decide who is "touched" FIRST, then READ only the touched
    # features and the polygons whose bounding box meets one of them (the only
    # ones that can share a vertex with them).  Before, all N polygons of the
    # layer were decomposed, which made the run scale with the layer size.
    poly_feats = {}
    _nf = 0
    for feat in features:
        _nf += 1
        if _nf % 64 == 0:
            _c()
        g = feat.geometry()
        if g is None or g.isEmpty() or _geom_kind(g) != "polygon":
            continue
        poly_feats[id(feat)] = feat
    touched = {id(f) for f, _g in results if id(f) in poly_feats}
    cbox = tol_buf.boundingBox() if tol_buf is not None else None
    for k, feat in poly_feats.items():
        if k in touched:
            continue
        try:
            if (cbox is None or cbox.intersects(feat.geometry().boundingBox())) \
                    and feat.geometry().intersects(tol_buf):
                touched.add(k)
        except (TypeError, ValueError, RuntimeError):
            pass
    relevant = set(touched)
    if touched:
        idx_ = QgsSpatialIndex()
        boxes_ = {}
        fid_of = {}
        for n_, (k, feat) in enumerate(poly_feats.items()):
            fid_of[n_] = k
            bb = QgsRectangle(feat.geometry().boundingBox())
            boxes_[k] = bb
            f_ = QgsFeature(n_)
            f_.setGeometry(QgsGeometry.fromRect(bb))
            idx_.addFeature(f_)
        for k in touched:
            bb = QgsRectangle(boxes_[k])
            bb.grow(max(tolerance * 1e-3, 1e-6))
            for n_ in idx_.intersects(bb):
                relevant.add(fid_of[n_])
    geoms: Dict[int, QgsGeometry] = {}
    by_key: Dict[int, QgsFeature] = {}
    for k in relevant:
        feat = poly_feats[k]
        geoms[k] = feat.geometry()
        by_key[k] = feat
    for feat, g in results:
        if id(feat) in geoms:
            geoms[id(feat)] = g
    healed = _heal_jogs(geoms, master, tolerance, touched, chk=_c)
    _c()
    if not healed:
        return results
    # v14.12.23 (audit P1): never accept a heal that moved a vertex on the
    # side of the path the user excluded.
    if side != SIDE_BOTH:
        for key in list(healed.keys()):
            pre = geoms.get(key)
            g = healed[key]
            if pre is None:
                continue
            try:
                pre_pts = {(v.x(), v.y()) for v in pre.vertices()}
                moved = [(v.x(), v.y()) for v in g.vertices()
                         if (v.x(), v.y()) not in pre_pts]
            except (AttributeError, RuntimeError):
                continue
            if any(not _path_side_ok(master, side, QgsPointXY(x, y))
                   for x, y in moved):
                del healed[key]
        if not healed:
            return results
    idx = {id(f): i for i, (f, _g) in enumerate(results)}
    results = list(results)
    for key, g in healed.items():
        if key in idx:
            results[idx[key]] = (results[idx[key]][0], g)
        else:
            results.append((by_key[key], g))
    _emit(feedback_fn, "info",
          f"   closed small steps next to the path on {len(healed)} "
          f"feature(s).")
    return results


_HAIR_FRAC = 0.0499    # just below the tester's 5 % "near miss" limit


def _close_hairs(results, features, tol_bbox, tol_buf, tolerance,
                 feat_order, feedback_fn=None, master=None, side=SIDE_BOTH,
                 chk: Optional[Callable] = None):
    """v14.12.16: a vertex of one parcel that sits a hair (0 < d < 4.99 % of
    the tolerance) off a neighbour's boundary is made to lie EXACTLY on it.

    For every such vertex ``p`` of a feature Align worked on (``X``) and a
    neighbour ``Y``:
      * ``p`` close to a vertex ``v`` of ``Y``  -> ``p`` moves onto ``v``;
      * ``p`` close to the inside of a ``Y`` edge ->
          - ``Y`` also worked on: ``p`` is inserted into that edge (the edge
            bends through ``p``; no vertex of ``Y`` moves),
          - ``Y`` is outside the corridor (frozen): ``p`` moves onto the edge
            (``Y`` keeps its shape; the final unify then adds the node).
    Only the neighbourhood of the corridor is looked at, a feature outside
    the corridor is never rewritten, and a result that is invalid or whose
    area changes by more than the hair itself is dropped."""
    hair = tolerance * _HAIR_FRAC
    tiny = tolerance * 1e-6
    if hair <= 0:
        return results
    # v14.12.24 (re-audit C17): this pass is pure Python and was observed at
    # 80 s on a 14,521-vertex master - honour Cancel throughout it.
    _c = chk if callable(chk) else (lambda: None)
    region = QgsRectangle(tol_bbox)
    region.grow(tolerance * 1.05)
    band = tolerance + max(tolerance * 1e-3, 1e-9)

    def _in_band(p) -> bool:
        # v14.12.28: the grown bounding box above also covers the corners
        # outside the real tolerance band, and vertices out there were
        # moved on his real data.  A vertex may only move inside the band.
        if master is None:
            return True
        d, si, _t = master.project(p, tolerance * 2.0)
        return si >= 0 and d <= band

    polys: Dict[int, list] = {}
    feat_by_key: Dict[int, QgsFeature] = {}
    cur: Dict[int, QgsGeometry] = {}
    touched = set()
    res_key = {id(f): g for f, g in results}
    _nf = 0
    for feat in features:
        _nf += 1
        if _nf % 64 == 0:
            _c()
        g = feat.geometry()
        if g is None or g.isEmpty() or _geom_kind(g) != "polygon":
            continue
        k = id(feat)
        if not region.intersects(g.boundingBox()):
            continue
        feat_by_key[k] = feat
        if k in res_key:
            g = res_key[k]
            touched.add(k)
        elif feat.geometry().intersects(tol_buf):
            touched.add(k)
        cur[k] = g
    if len(cur) < 2 or not touched:
        return results

    def _to_polys(g):
        try:
            if g.isMultipart():
                return [[[QgsPointXY(q) for q in ring] for ring in poly]
                        for poly in g.asMultiPolygon()]
            return [[[QgsPointXY(q) for q in ring] for ring in g.asPolygon()]]
        except (AttributeError, TypeError, ValueError):
            return None

    def _from_polys(pl, multi):
        return (QgsGeometry.fromMultiPolygonXY(pl) if multi
                else QgsGeometry.fromPolygonXY(pl[0]))

    multi_of = {}
    for k, g in cur.items():
        pl = _to_polys(g)
        if pl is None:
            continue
        polys[k] = pl
        multi_of[k] = g.isMultipart()
    order = sorted(polys, key=lambda k: (feat_order.get(k, 1 << 30)
                                         if feat_order else 0, k))
    orig = {k: QgsGeometry(cur[k]) for k in polys}
    boxes = {}

    def _box(k):
        b = boxes.get(k)
        if b is None:
            b = _from_polys(polys[k], multi_of[k]).boundingBox()
            b.grow(hair)
            boxes[k] = b
        return b

    def _closest_on(pl, p):
        """(dist, q, ring_ref, edge_index, vertex_pt, vertex_dist)."""
        best = None
        bv, bvd = None, 1e300
        px, py = p.x(), p.y()
        _nseg = 0
        for poly in pl:
            for ring in poly:
                n = len(ring) - 1          # closed ring: last == first
                for i in range(n):
                    _nseg += 1
                    if _nseg % 256 == 0:
                        _c()
                    a, b = ring[i], ring[i + 1]
                    # v14.12.19: only segments within `hair` of p can matter
                    # (the caller ignores d >= hair); skip the rest cheaply.
                    ax, ay, bx_, by_ = a.x(), a.y(), b.x(), b.y()
                    if ax < bx_:
                        if px < ax - hair or px > bx_ + hair:
                            continue
                    elif px < bx_ - hair or px > ax + hair:
                        continue
                    if ay < by_:
                        if py < ay - hair or py > by_ + hair:
                            continue
                    elif py < by_ - hair or py > ay + hair:
                        continue
                    dvx = math.hypot(a.x() - px, a.y() - py)
                    if dvx < bvd:
                        bv, bvd = a, dvx
                    ex, ey = b.x() - a.x(), b.y() - a.y()
                    L2 = ex * ex + ey * ey
                    t = 0.0 if L2 <= 0 else max(0.0, min(1.0, (
                        (px - a.x()) * ex + (py - a.y()) * ey) / L2))
                    qx, qy = a.x() + t * ex, a.y() + t * ey
                    d = math.hypot(qx - px, qy - py)
                    if best is None or d < best[0]:
                        best = (d, QgsPointXY(qx, qy), ring, i, t)
        return best, bv, bvd

    changed = set()
    dirty = None                 # pass 2+: only pairs involving a changed feature
    for _pass in range(6):
        _c()
        moved = False
        pass_changed = set()
        for _ikx, kx in enumerate(order):
            if _ikx % 32 == 0:
                _c()
            if kx not in touched:
                continue
            bx = _box(kx)
            for ky in order:
                if ky == kx or not _box(ky).intersects(bx):
                    continue
                if dirty is not None and kx not in dirty and ky not in dirty:
                    continue
                yb = _box(ky)
                for poly in polys[kx]:
                    for ring in poly:
                        for vi in range(len(ring) - 1):
                            p = ring[vi]
                            if not (region.contains(p) and yb.contains(p)):
                                continue
                            if not _in_band(p):
                                continue
                            # v14.12.23 (audit P1): a vertex on the
                            # excluded side of the path never moves.
                            if not _path_side_ok(master, side, p):
                                continue
                            best, bv, bvd = _closest_on(polys[ky], p)
                            if best is None:
                                continue
                            d, q, yring, ei, t = best
                            if d <= tiny or d >= hair:
                                continue
                            if bvd < hair and bvd > 0:
                                tgt = QgsPointXY(bv.x(), bv.y())
                                ring[vi] = tgt
                                if vi == 0:
                                    ring[-1] = tgt
                                changed.add(kx); pass_changed.add(kx); moved = True
                            elif ky in touched:
                                yring.insert(ei + 1, QgsPointXY(p.x(), p.y()))
                                changed.add(ky); pass_changed.add(ky); moved = True
                                boxes.pop(ky, None)
                            else:
                                ring[vi] = QgsPointXY(q.x(), q.y())
                                if vi == 0:
                                    ring[-1] = ring[0]
                                changed.add(kx); pass_changed.add(kx); moved = True
                            boxes.pop(kx, None)
        if not moved:
            break
        dirty = pass_changed
    if not changed:
        return results

    out = list(results)
    idx = {id(f): i for i, (f, _g) in enumerate(out)}
    n_fixed = 0
    cand: Dict[int, QgsGeometry] = {}
    for k in changed:
        g = _from_polys(polys[k], multi_of[k])
        if g is None or g.isNull() or g.isEmpty():
            continue
        if not g.isGeosValid():
            g = _repair_polygon(g)
            if g is None:
                continue
        old = orig[k]
        try:
            per = old.constGet().boundary().length() if hasattr(
                old.constGet(), "boundary") else 0.0
        except (AttributeError, TypeError):
            per = 0.0
        if abs(g.area() - old.area()) > max(hair * (per or 1.0), 1e-9):
            continue
        cand[k] = g
    # v14.12.28 (always on): a
    # "hair" can be up to 5 % of the tolerance, as large as a real step in
    # the boundary.  Snapping / bending across such a step can move ONE
    # parcel's vertex into its neighbour and open a long triangular overlap.
    # The area test above cannot see that, so every candidate is also tested
    # against its neighbours: a feature whose hair fix would create or
    # enlarge an overlap keeps the shape it had before this pass, and the
    # revert is logged.  Mechanism ported from Mustafa's v14.12.26 audit
    # build; here it always runs and is logged, and on an internal error the
    # candidates all pass through (exact v14.12.25 behaviour), never the
    # other way round.
    # v14.12.28: the guard always runs (reverts are logged as
    # [overlap-guard]); on an internal error the candidates pass through.
    try:
        cand = _drop_hairs_that_overlap(cand, orig, hair, tolerance, _c,
                                        feedback_fn=feedback_fn,
                                        feat_by_key=feat_by_key)
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        _emit(feedback_fn, "warn",
              f"   hair overlap guard skipped ({exc}).")
    for k, g in cand.items():
        feat = feat_by_key[k]
        if k in idx:
            out[idx[k]] = (out[idx[k]][0], g)
        else:
            out.append((feat, g))
            idx[k] = len(out) - 1
        n_fixed += 1
    if n_fixed:
        _emit(feedback_fn, "info",
              f"   closed hair-thin cracks on {n_fixed} feature(s).")
    return out


def _drop_hairs_that_overlap(cand: Dict[int, QgsGeometry],
                             base: Dict[int, QgsGeometry],
                             hair: float, tolerance: float,
                             chk: Optional[Callable] = None,
                             feedback_fn=None,
                             feat_by_key=None) -> Dict[int, QgsGeometry]:
    """v14.12.28 (always on): keep only the ``_close_hairs`` candidates that do
    not create or enlarge an overlap with a neighbour.

    ``cand`` = {key: new geometry}; ``base`` = {key: geometry BEFORE the
    hair pass}.  Overlaps that already existed in ``base`` are not held
    against a candidate.  While some candidate overlaps a neighbour, the
    worst offender (the member of the pair whose shape changed most) goes
    back to its old shape - logged as [overlap-guard] - and everything is
    checked again.  Nothing is ever moved by this function: it only removes
    candidates."""
    if not cand:
        return cand
    _c = chk if callable(chk) else (lambda: None)
    min_area = (tolerance * 1e-3) ** 2
    cand = dict(cand)
    cboxes = []
    for k in cand:
        b = QgsRectangle(base[k].boundingBox())
        b.combineExtentWith(cand[k].boundingBox())
        b.grow(max(hair, tolerance * 1e-3))
        cboxes.append(b)
    sub = {}
    for k, g in base.items():
        if k in cand:
            sub[k] = g
            continue
        gb = g.boundingBox()
        if any(b.intersects(gb) for b in cboxes):
            sub[k] = g
    base_pairs = _mark_nested_baseline(_overlap_pairs(sub, min_area), sub)

    def _fid(k):
        try:
            f = (feat_by_key or {}).get(k)
            return f.id() if f is not None else k
        except (AttributeError, RuntimeError):
            return k

    for _round in range(len(cand) + 1):
        _c()
        merged = dict(sub)
        merged.update(cand)
        pairs = _overlap_pairs(merged, min_area)
        worst = None
        for (ka, kb), ar in pairs.items():
            if ar <= base_pairs.get((ka, kb), 0.0) + min_area:
                continue
            if ka not in cand and kb not in cand:
                continue
            if worst is None or ar > worst[0]:
                worst = (ar, ka, kb)
        if worst is None:
            break
        _ar, ka, kb = worst
        members = [k for k in (ka, kb) if k in cand]
        members.sort(key=lambda k: -abs(cand[k].area() - base[k].area()))
        drop = members[0]
        cand.pop(drop, None)
        _emit(feedback_fn, "info",
              f"   [overlap-guard] feature {_fid(drop)}: hair fix reverted "
              f"- it would create/enlarge an overlap with "
              f"{_fid(ka if drop == kb else kb)} ({_ar:.4g}).")
    else:
        # rounds exhausted: give up on the remaining candidates entirely
        for k in list(cand):
            _emit(feedback_fn, "info",
                  f"   [overlap-guard] feature {_fid(k)}: hair fix "
                  f"reverted - overlap check did not converge.")
        cand = {}
    return cand


def _final_unify(results, features, tol_bbox, tol_buf, tolerance,
                 feat_order):
    """Weld vertices / insert T-junction nodes once more after thinning and
    jog healing.  Only geometries that stay valid and keep their area are
    accepted; anything else keeps its previous shape."""
    if not results:
        return results
    region = QgsRectangle(tol_bbox)
    region.grow(tolerance * 0.05)
    geoms: Dict[int, QgsGeometry] = {}
    feat_by_key: Dict[int, QgsFeature] = {}
    for feat in features:
        g = feat.geometry()
        if g is None or g.isEmpty():
            continue
        if region.intersects(g.boundingBox()) and g.intersects(tol_buf):
            geoms[id(feat)] = g
            feat_by_key[id(feat)] = feat
    for feat, g in results:
        geoms[id(feat)] = g
        feat_by_key[id(feat)] = feat
    before = dict(geoms)
    fixed = _unify_shared_vertices(geoms, tolerance * 1e-6, tolerance,
                                   region, feat_order)
    if not fixed:
        return results
    by_key = {id(f): i for i, (f, _g) in enumerate(results)}
    results = list(results)
    for key, g in fixed.items():
        old = before.get(key)
        if _geom_kind(g) == "polygon":
            if not g.isGeosValid():
                g = _repair_polygon(g)
                if g is None:
                    continue
            if old is not None and abs(g.area() - old.area()) > max(
                    old.area() * 1e-6, 1e-9):
                continue
        if key in by_key:
            results[by_key[key]] = (results[by_key[key]][0], g)
        else:
            results.append((feat_by_key[key], g))
    return results


def _thin_path_vertices(results, master: "_MasterPath", tolerance: float,
                        features=None, region=None, base_vertices=None,
                        chk: Optional[Callable] = None):
    """
    Drop redundant vertices from the aligned polygon rings:
      1. master-path vertices not needed to reproduce the path, and
      2. vertices that were INSERTED by the densification (not original
         vertices of any feature) and lie on a straight line between their
         ring neighbours - in EVERY ring that contains them, so shared
         boundaries stay identical.
    """
    if not results:
        return results
    # v15.5.9: the old eps (1-5 cm) turned a tight arc into a few long chords
    # (visible kinks).  Keep the path's own curve vertices: only vertices
    # that are collinear to within a fraction of a millimetre are dropped.
    eps = max(min(tolerance * 1e-4, 0.0005), 1e-6)
    # v14.12.23 (audit C14): the DP ran on the DENSIFIED master (one point
    # per tolerance/10 - ~26k points for a 2 km road, quadratic worst case
    # on zigzag noise).  The shape decision is identical when taken on the
    # segmentized-but-not-densified base path, which is 10-30x smaller;
    # densified points between two base vertices are collinear by
    # construction.  Over the size cap the DP is skipped entirely.
    dp_src = base_vertices if base_vertices else master.vertices
    mkeys = {_pt_key(v) for v in master.vertices}
    if 2 < len(dp_src) <= _DP_MAX_VERTICES:
        keep = _dp_keep_keys(dp_src, eps, chk=chk)
        if len(keep) >= len(dp_src):
            # v14.12.24 (re-audit N2): the DP kept EVERY base vertex (dense,
            # noisy path).  `keep = set()` here did the OPPOSITE of the old
            # comment's claim: stage 1 removes vertices NOT in keep, so an
            # empty keep let it strip zig-zag apexes that v14.12.22 kept
            # (corners cut by up to the amplitude).  Protect every base
            # vertex instead - that is exactly what v14.12.22's
            # DP-on-the-master kept (densified points sit exactly on their
            # segment, so the master DP's keep-set equals the base DP's).
            keep = {_pt_key(v) for v in dp_src}
    else:
        # v14.12.24 (re-audit N2): over the size cap (or a degenerate base)
        # the DP is skipped; stage 1 may still thin DENSIFIED points but
        # must never drop a base vertex the DP would have kept.
        keep = {_pt_key(v) for v in dp_src}
    cdev = max(tolerance * 1e-7, 1e-9)
    cache: Dict = {}

    orig_keys: set = set()
    for f in (features or []):
        try:
            g = f.geometry()
            if g is None or g.isEmpty():
                continue
            if region is not None and not region.intersects(g.boundingBox()):
                continue
            for v in g.vertices():
                orig_keys.add((v.x(), v.y()))
        except (AttributeError, TypeError, ValueError, RuntimeError):
            continue

    def on_path(pt: QgsPointXY) -> bool:
        k = _pt_key(pt)
        r = cache.get(k)
        if r is None:
            if k in mkeys:
                r = True
            else:
                _d, si, _t = master.project(pt, 1e-6)
                r = si >= 0
            cache[k] = r
        return r

    def open_pts(ring):
        return ring[:-1] if _has_closing_dup(ring) else ring[:]

    def collinear(a, b, c) -> bool:
        dx, dy = c.x() - a.x(), c.y() - a.y()
        L = math.hypot(dx, dy)
        px, py = b.x() - a.x(), b.y() - a.y()
        if L < 1e-12:
            return False
        if abs(px * dy - py * dx) / L > cdev:
            return False
        return (px * dx + py * dy) / (L * L) > 0.0 and \
            (px * dx + py * dy) / (L * L) < 1.0     # b really between a and c

    # ---- stage 1 on every ring ------------------------------------------
    # v14.12.11: stage 1 is now decided ACROSS rings, exactly like stage 2.
    # Before, each ring dropped a master vertex on its own when both ring
    # neighbours were on the path.  A neighbouring parcel that meets the path
    # at that vertex (a divider junction) kept it, so one outline ran straight
    # past a vertex the other still had: a "near miss" up to the DP tolerance
    # (a fraction of a millimetre) off the shared boundary.  Now a master
    # vertex is dropped only if EVERY ring that contains it agrees.
    raw = []                       # per result: (feat, geom, multipart, polys)
    for feat, geom in results:
        try:
            if _geom_kind(geom) != "polygon":
                raw.append((feat, geom, None, None))
                continue
            mp = geom.isMultipart()
            polys = geom.asMultiPolygon() if mp else [geom.asPolygon()]
            raw.append((feat, geom, mp,
                        [[open_pts(r) for r in poly] for poly in polys]))
        except (AttributeError, TypeError, ValueError, RuntimeError):
            raw.append((feat, geom, None, None))

    rem1: Dict = {}
    for _f, _g, _mp, polys in raw:
        if polys is None:
            continue
        for poly in polys:
            for pts in poly:
                n = len(pts)
                onp = [on_path(q) for q in pts] if n >= 5 else None
                for i, q in enumerate(pts):
                    k = _pt_key(q)
                    ok = (onp is not None
                          and k in mkeys and k not in keep
                          and k not in orig_keys
                          and onp[i - 1] and onp[(i + 1) % n])
                    if rem1.get(k, True) and not ok:
                        rem1[k] = False
                    elif k not in rem1:
                        rem1[k] = ok

    def stage1(pts):
        if len(pts) < 5:
            return pts
        out = [q for q in pts if not rem1.get(_pt_key(q), False)]
        return out if len(out) >= 3 else pts

    staged = []                    # per result: (feat, geom, multipart, polys)
    for feat, geom, mp, polys in raw:
        if polys is None:
            staged.append((feat, geom, None, None))
        else:
            staged.append((feat, geom, mp,
                           [[stage1(pts) for pts in poly] for poly in polys]))

    # ---- stage 2: collinear inserted vertices, only if ALL rings agree ---
    removable: Dict = {}
    for _f, _g, _mp, polys in staged:
        if polys is None:
            continue
        for poly in polys:
            for pts in poly:
                n = len(pts)
                if n < 4:
                    continue
                for i, p in enumerate(pts):
                    k = _pt_key(p)
                    ok = (k not in orig_keys and k not in mkeys
                          and collinear(pts[i - 1], p, pts[(i + 1) % n]))
                    if removable.get(k, True) and not ok:
                        removable[k] = False
                    elif k not in removable:
                        removable[k] = ok

    new_results = []
    for feat, geom, mp, polys in staged:
        if polys is None:
            new_results.append((feat, geom))
            continue
        try:
            built = []
            for poly in polys:
                rings = []
                for pts in poly:
                    kept = [p for p in pts if not removable.get(_pt_key(p),
                                                                False)]
                    if len(kept) < 3:
                        kept = pts
                    rings.append(kept + [QgsPointXY(kept[0].x(),
                                                    kept[0].y())])
                built.append(rings)
            ng = (QgsGeometry.fromMultiPolygonXY(built) if mp
                  else QgsGeometry.fromPolygonXY(built[0]))
            if (ng is None or ng.isEmpty() or not ng.isGeosValid()
                    or abs(ng.area() - geom.area())
                    > max(geom.area() * 1e-4, 1e-6)):
                new_results.append((feat, geom))
            else:
                new_results.append((feat, ng))
        except (AttributeError, TypeError, ValueError, RuntimeError):
            new_results.append((feat, geom))
    return new_results


# ══════════════════════════════════════════════════════════════════════════════
# Exact-path pass — collapse notches / spikes left beside the path
# ══════════════════════════════════════════════════════════════════════════════
# Fit to Path replaces the part of an edge that lies INSIDE the tolerance buffer
# by the path.  When a parcel vertex sits just OUTSIDE the buffer (typically a
# frontage corner a little farther from the path than the tolerance) the ring
# used to run   path -> buffer crossing -> old corner -> buffer crossing -> path,
# i.e. a U / V shaped notch hanging off the path, so the boundary was NOT on the
# path.  Such a notch is an excursion of the ring that starts and ends ON the
# path and never goes farther than ``_WEDGE_REACH * tolerance`` from it.  It is
# replaced by the path itself between its two end points.  The ring's main
# body (the excursion reaching farthest from the path) is never touched, nor is
# anything that leaves the reach, so parcel depth / dividers are unaffected.

def _ring_points_changed(a: List[QgsPointXY], b: List[QgsPointXY]) -> bool:
    """True when two point lists differ (v14.12.23, audit C1 gate)."""
    if len(a) != len(b):
        return True
    for pa, pb in zip(a, b):
        if pa.x() != pb.x() or pa.y() != pb.y():
            return True
    return False


def _ring_signed_area(pts: List[QgsPointXY]) -> float:
    """Shoelace area of an open ring (no closing duplicate)."""
    s = 0.0
    m = len(pts)
    for i in range(m):
        a, b = pts[i], pts[(i + 1) % m]
        s += a.x() * b.y() - b.x() * a.y()
    return 0.5 * s


# v14.12.23 (audit C1/C3): the collapse may never remove more than this
# fraction of the ring's area (a genuine notch hanging off the path is a
# few square metres; a parcel side cut through by the path is a third of
# the parcel).
_WEDGE_MAX_DROP_FRAC = 0.05


def _collapse_wedges(pts: List[QgsPointXY], master: "_MasterPath",
                     tolerance: float,
                     side: str = SIDE_BOTH) -> List[QgsPointXY]:
    n = len(pts)
    if n < 6:
        return pts
    reach = tolerance * _WEDGE_REACH
    eps = max(tolerance * 1e-4, 1e-6)
    d_ = []
    pos = []
    for p in pts:
        d, si, t = master.project(p, reach)
        d_.append(d)
        pos.append((si, t))
    on = [d <= eps for d in d_]
    on_idx = [i for i in range(n) if on[i]]
    if len(on_idx) < 2:
        return pts

    # excursions between consecutive on-path vertices (cyclic)
    runs = []                       # (u, w, [indices], peak, peak_j)
    for k, u in enumerate(on_idx):
        w = on_idx[(k + 1) % len(on_idx)]
        if len(on_idx) == 1:
            break
        idxs = []
        j = (u + 1) % n
        while j != w:
            idxs.append(j)
            j = (j + 1) % n
            if len(idxs) > n:
                break
        if not idxs:
            continue
        peak_j = max(idxs, key=lambda jj: d_[jj])
        peak = d_[peak_j]                       # inf when beyond reach
        runs.append((u, w, idxs, peak, peak_j))
    if len(runs) < 2:
        return pts

    def _run_side_ok(peak_j: int) -> bool:
        """v14.12.23 (audit C4): a run whose apex lies on the side the
        user excluded (Left/Right only) is never collapsed."""
        if side == SIDE_BOTH:
            return True
        si, _t = pos[peak_j]
        if si < 0 or si + 1 >= len(master.vertices):
            return False
        a, b = master.vertices[si], master.vertices[si + 1]
        p = pts[peak_j]
        cross = ((b.x() - a.x()) * (p.y() - a.y())
                 - (b.y() - a.y()) * (p.x() - a.x()))
        if abs(cross) < 1e-12:
            return True
        if side == SIDE_LEFT and cross < 0:
            return False
        if side == SIDE_RIGHT and cross > 0:
            return False
        return True

    body = max(range(len(runs)), key=lambda r: runs[r][3])
    drop = set()
    insert_after: Dict[int, List[QgsPointXY]] = {}
    for r, (u, w, idxs, peak, peak_j) in enumerate(runs):
        if r == body or peak == float("inf") or peak <= eps:
            continue
        if not _run_side_ok(peak_j):
            continue
        pu, pw = pos[u], pos[w]
        if pu[0] < 0 or pw[0] < 0:
            continue
        a = master.point_at(pu[0], pu[1])
        b = master.point_at(pw[0], pw[1])
        chord = math.hypot(b.x() - a.x(), b.y() - a.y())
        dst = abs(master.station_at(pw[0], pw[1])
                  - master.station_at(pu[0], pu[1]))
        if dst > 3.0 * chord + 40.0 * master.step:
            continue                              # path doubles back here
        span = _master_span(master, pu, pw, 1.0, 0.0, False)
        drop.update(idxs)
        insert_after[u] = span[1:-1]

    if not drop:
        return pts
    out: List[QgsPointXY] = []
    for i in range(n):
        if i not in drop:
            out.append(pts[i])
        if i in insert_after:
            out.extend(insert_after[i])
    out = _dedupe(out)
    if len(out) >= 2 and abs(out[0].x() - out[-1].x()) < 1e-12 \
            and abs(out[0].y() - out[-1].y()) < 1e-12:
        out.pop()
    if len(out) < 3:
        return pts
    # v14.12.23 (audit C1/C3): area guard.  Collapsing genuine notches
    # changes the area by a few square metres; deleting a parcel side
    # changes it by a large fraction.  Over the cap, keep the uncollapsed
    # ring.
    a0 = abs(_ring_signed_area(pts))
    a1 = abs(_ring_signed_area(out))
    if abs(a0 - a1) > max(_WEDGE_MAX_DROP_FRAC * a0,
                          min(0.25 * tolerance * tolerance, 1.0)):
        return pts
    return out


def _repair_polygon(geom: QgsGeometry) -> Optional[QgsGeometry]:
    """
    Return a valid polygonal version of ``geom`` without moving any
    boundary that is not itself broken.

    Aligned rings can touch themselves at a single path vertex when a
    parcel's outline dips out of the tolerance buffer for a moment and
    comes back to the same master position (a pinched "lobe").  Splitting
    the ring at that vertex (``makeValid``) turns it into a valid
    MultiPolygon with the same area and the same edges, so neighbouring
    parcels, which share those edges, stay perfectly matched.  Zero-width
    spikes and other non-polygon debris produced by the repair are dropped.
    """
    try:
        if geom.isGeosValid():
            return geom
        fixed = geom.makeValid()
    except (AttributeError, TypeError, RuntimeError):
        return None
    if fixed is None or fixed.isEmpty():
        return None
    polys: List[QgsGeometry] = []
    for part in fixed.parts():
        pg = QgsGeometry(part.clone())
        if _geom_kind(pg) == "polygon" and pg.area() > 0.0:
            polys.append(pg)
    if not polys:
        return None
    out = polys[0] if len(polys) == 1 else QgsGeometry.collectGeometry(polys)
    return out if out is not None and out.isGeosValid() else None


# ══════════════════════════════════════════════════════════════════════════════
# Shared-vertex topology cleanup (post-pass)
# ══════════════════════════════════════════════════════════════════════════════

def _geom_chains(geom: QgsGeometry):
    """
    Decompose a polygon/line geometry into editable chains.

    Returns (kind, parts) where parts is a list of parts and each part a
    list of chains; each chain is (points, closed).  For polygons the
    closing duplicate vertex is dropped (closed=True).
    """
    kind = _geom_kind(geom)
    parts = []
    if kind == "polygon":
        for part in geom.parts():
            chains = []
            rings = [_ring_to_pointxy_list(part.exteriorRing())]
            rings += [_ring_to_pointxy_list(part.interiorRing(i))
                      for i in range(part.numInteriorRings())]
            for r in rings:
                if r and _has_closing_dup(r):
                    r = r[:-1]
                chains.append((r, True))
            parts.append(chains)
    elif kind == "line":
        for part in geom.parts():
            parts.append([(_ring_to_pointxy_list(part), False)])
    return kind, parts


def _geom_from_chains(kind: str, parts) -> Optional[QgsGeometry]:
    out: List[QgsGeometry] = []
    for chains in parts:
        if kind == "polygon":
            rings = []
            for pts, _closed in chains:
                if len(pts) < 3:
                    return None
                rings.append(pts + [QgsPointXY(pts[0].x(), pts[0].y())])
            g = QgsGeometry.fromPolygonXY(rings)
        else:
            pts = chains[0][0]
            if len(pts) < 2:
                return None
            g = QgsGeometry.fromPolylineXY(pts)
        if g is None or g.isEmpty():
            return None
        out.append(g)
    if not out:
        return None
    return out[0] if len(out) == 1 else QgsGeometry.collectGeometry(out)


def _unify_shared_vertices(
    geoms: Dict[int, QgsGeometry],
    eps: float,
    cell: float,
    region: "QgsRectangle",
    order: Optional[Dict[int, int]] = None,
) -> Dict[int, QgsGeometry]:
    """
    Make every shared boundary vertex-identical across features.

    1. *Vertex welding* — vertices closer than ``eps`` become one canonical
       vertex, so floating-point noise (1e-12 style) can never open a
       sliver between two parcels.
    2. *T-junction insertion* — a vertex of one feature that lies on an
       edge of another feature (within ``eps``) is inserted into that edge.
       This is exactly what QGIS "topological editing" does, applied once
       to the whole aligned neighbourhood.  Without it one parcel can run a
       straight chord past a vertex the neighbour has, and the two outlines
       differ by a hair — reported as gaps / overlaps.

    Only the neighbourhood of the tolerance area (``region``) is touched.
    Returns the geometries that actually changed.
    """
    eps = max(eps, 1e-12)
    cell = max(cell, eps * 8.0)
    wcell = eps * 4.0

    # ``geoms`` is keyed by ``id(feat)`` to keep same-numbered features from
    # different layers apart.  Object addresses change from run to run, so
    # iterating them in address order made vertex welding (which canonical
    # vertex "wins") and therefore the chosen attempt non-reproducible.
    # ``order`` carries the caller's stable feature order instead.
    def _order_key(key: int):
        if order is not None and key in order:
            return (0, order[key])
        return (1, key)

    # ---- decompose --------------------------------------------------------
    decomp: Dict[int, Tuple[str, list]] = {}
    for fid in sorted(geoms, key=_order_key):
        g = geoms[fid]
        if g is None or g.isEmpty():
            continue
        kind, parts = _geom_chains(g)
        if kind in ("polygon", "line") and parts:
            decomp[fid] = (kind, parts)

    rx0, rx1 = region.xMinimum(), region.xMaximum()
    ry0, ry1 = region.yMinimum(), region.yMaximum()

    def _near_region(x: float, y: float) -> bool:
        return rx0 <= x <= rx1 and ry0 <= y <= ry1

    # ---- 1. vertex welding ------------------------------------------------
    wgrid: Dict[Tuple[int, int], List[QgsPointXY]] = {}

    def _canon(pt: QgsPointXY) -> QgsPointXY:
        px, py = pt.x(), pt.y()
        cx, cy = int(math.floor(px / wcell)), int(math.floor(py / wcell))
        best, best_d2 = None, eps * eps
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for rep in wgrid.get((cx + dx, cy + dy), ()):
                    d2 = (rep.x() - px) ** 2 + (rep.y() - py) ** 2
                    if d2 <= best_d2:
                        best, best_d2 = rep, d2
        if best is not None:
            return best
        wgrid.setdefault((cx, cy), []).append(pt)
        return pt

    changed: set = set()
    for fid in sorted(decomp, key=_order_key):
        kind, parts = decomp[fid]
        for chains in parts:
            for ci, (pts, closed) in enumerate(chains):
                new_pts: List[QgsPointXY] = []
                for p in pts:
                    q = _canon(p) if _near_region(p.x(), p.y()) else p
                    if q is not p:
                        changed.add(fid)
                    if new_pts and q.x() == new_pts[-1].x() \
                            and q.y() == new_pts[-1].y():
                        changed.add(fid)
                        continue
                    new_pts.append(q)
                if (closed and len(new_pts) > 1
                        and new_pts[0].x() == new_pts[-1].x()
                        and new_pts[0].y() == new_pts[-1].y()):
                    new_pts.pop()
                    changed.add(fid)
                chains[ci] = (new_pts, closed)

    # ---- 2. T-junction insertion -----------------------------------------
    vgrid: Dict[Tuple[int, int], Dict[Tuple[float, float], set]] = {}
    chain_id = 0
    chain_ids: Dict[Tuple[int, int, int], int] = {}
    for fid in sorted(decomp, key=_order_key):
        kind, parts = decomp[fid]
        for pi, chains in enumerate(parts):
            for ci, (pts, closed) in enumerate(chains):
                chain_ids[(fid, pi, ci)] = chain_id
                for p in pts:
                    if not _near_region(p.x(), p.y()):
                        continue
                    key = (int(math.floor(p.x() / cell)),
                           int(math.floor(p.y() / cell)))
                    vgrid.setdefault(key, {}).setdefault(
                        (p.x(), p.y()), set()).add(chain_id)
                chain_id += 1

    for fid in sorted(decomp, key=_order_key):
        kind, parts = decomp[fid]
        for pi, chains in enumerate(parts):
            for ci, (pts, closed) in enumerate(chains):
                cid = chain_ids[(fid, pi, ci)]
                n = len(pts)
                if n < 2:
                    continue
                ecount = n if closed else n - 1
                rebuilt: List[QgsPointXY] = []
                inserted_any = False
                for i in range(ecount):
                    a, b = pts[i], pts[(i + 1) % n]
                    rebuilt.append(a)
                    ax, ay = a.x(), a.y()
                    bx, by = b.x(), b.y()
                    if not (_near_region(ax, ay) or _near_region(bx, by)):
                        continue
                    ex, ey = bx - ax, by - ay
                    L2 = ex * ex + ey * ey
                    if L2 <= eps * eps:
                        continue
                    hits: List[Tuple[float, float, float]] = []
                    for cell_key in _grid_cells(ax, ay, bx, by, cell, eps,
                                                (rx0, ry0, rx1, ry1)):
                        for (vx, vy), owners in vgrid.get(
                                cell_key, {}).items():
                            if owners == {cid}:
                                continue      # only this chain's own vertex
                            t = ((vx - ax) * ex + (vy - ay) * ey) / L2
                            if t <= 0.0 or t >= 1.0:
                                continue
                            px, py = ax + t * ex, ay + t * ey
                            if (vx - px) ** 2 + (vy - py) ** 2 > eps * eps:
                                continue
                            hits.append((t, vx, vy))
                    if hits:
                        hits.sort()
                        last = None
                        for t, vx, vy in hits:
                            if last == (vx, vy):
                                continue
                            rebuilt.append(QgsPointXY(vx, vy))
                            last = (vx, vy)
                        inserted_any = True
                if not closed:
                    rebuilt.append(pts[-1])
                if inserted_any:
                    changed.add(fid)
                    chains[ci] = (rebuilt, closed)

    # ---- rebuild ---------------------------------------------------------
    out: Dict[int, QgsGeometry] = {}
    for fid in changed:
        kind, parts = decomp[fid]
        g = _geom_from_chains(kind, parts)
        if g is not None and not g.isEmpty():
            out[fid] = g
    return out



def _hole_count_of(geom: QgsGeometry) -> int:
    """Total interior-ring count of one polygon/multi-polygon (v14.12.23)."""
    n = 0
    try:
        for part in geom.constParts():
            if hasattr(part, "numInteriorRings"):
                n += part.numInteriorRings()
    except (AttributeError, TypeError, RuntimeError):
        return -1
    return n


def _hole_count(geoms: List[QgsGeometry]) -> int:
    """Number of interior holes (gaps) in the union of the polygons."""
    polys = [g for g in geoms if g is not None and not g.isEmpty()
             and _geom_kind(g) == "polygon"]
    if not polys:
        return 0
    try:
        u = QgsGeometry.unaryUnion(polys)
    except (TypeError, RuntimeError):
        return 0
    if u is None or u.isEmpty():
        return 0
    return sum(part.numInteriorRings() for part in u.parts()
               if hasattr(part, "numInteriorRings"))


def _overlap_pairs(geoms: Dict[int, QgsGeometry], min_area: float
                   ) -> Dict[Tuple[int, int], float]:
    """{(key_a, key_b): overlap area} for every polygon pair overlapping
    by more than ``min_area``."""
    polys = {k: g for k, g in geoms.items()
             if g is not None and not g.isEmpty()
             and _geom_kind(g) == "polygon"}
    out: Dict[Tuple[int, int], float] = {}
    if len(polys) < 2:
        return out
    idx = QgsSpatialIndex()
    for k, g in polys.items():
        f = QgsFeature(k)
        f.setGeometry(g)
        idx.addFeature(f)
    for k, g in polys.items():
        for other in idx.intersects(g.boundingBox()):
            if other <= k or other not in polys:
                continue
            inter = g.intersection(polys[other])
            if inter is not None and not inter.isEmpty() \
                    and inter.area() > min_area:
                out[(k, other)] = inter.area()
    return out


# v14.12.3: a pair of polygons whose INPUT overlap already covers at least this
# fraction of the smaller one is a NESTED pair (e.g. a BASIN / block polygon that
# contains the parcels, or two stacked layers).  Their overlap is the data's
# structure, not a result of the alignment: a parcel that grows or shrinks by a
# few square centimetres INSIDE its container is not an overlap error.
_NESTED_FRAC = 0.5


def _mark_nested_baseline(baseline: Dict[Tuple[int, int], float],
                          geoms: Dict[int, QgsGeometry],
                          frac: float = _NESTED_FRAC
                          ) -> Dict[Tuple[int, int], float]:
    """Exempt nested pairs from the overlap check.

    Before this, such a pair was counted as a NEW overlap as soon as the
    contained parcel gained a sliver (overlap 4837.1 -> 4845.9 against its
    basin), the extend/trim anchoring was thrown away "to fix" it and the
    divider fell back to the nearest-point anchor - a kink at the neighbour.

    v14.12.23 (audit P4): the exemption is no longer absolute (+inf).  The
    baseline is the existing overlap plus 1 % of the smaller polygon, so a
    small sliver of growth inside a container is still tolerated, but a
    LARGE new overlap between a nested pair (which should not exist at all
    on a pure cadastral layer) is flagged again."""
    for (k, other), area in list(baseline.items()):
        try:
            smaller = min(geoms[k].area(), geoms[other].area())
        except (KeyError, AttributeError, RuntimeError):
            continue
        if smaller > 0.0 and area >= frac * smaller:
            baseline[(k, other)] = area + 0.01 * smaller
    return baseline


def _overlap_info(geoms: Dict[int, QgsGeometry], min_area: float,
                  baseline: Optional[Dict[Tuple[int, int], float]] = None,
                  pairs: Optional[Dict[Tuple[int, int], float]] = None
                  ) -> Tuple[int, set]:
    """(number of overlapping polygon pairs, keys of the polygons involved).

    ``baseline`` = overlaps that already existed in the input data.  Those
    are not the plugin's doing (and no setting of the plugin can remove
    them), so a pair only counts if its overlap is NEW or has grown by more
    than ``min_area`` compared with the input."""
    count = 0
    keys: set = set()
    if pairs is None:
        pairs = _overlap_pairs(geoms, min_area)
    for (k, other), area in pairs.items():
        if baseline is not None and area <= baseline.get((k, other), 0.0) + min_area:
            continue
        count += 1
        keys.add(k)
        keys.add(other)
    return count, keys


def _overlap_problems(geoms: Dict[int, QgsGeometry], min_area: float,
                      baseline: Optional[Dict[Tuple[int, int], float]] = None,
                      pairs: Optional[Dict[Tuple[int, int], float]] = None
                      ) -> Dict[int, list]:
    """{polygon key: [overlap geometries]} for the NEW / enlarged overlaps
    (same rule as ``_overlap_info``).  Tells WHERE each problem is."""
    out: Dict[int, list] = {}
    if pairs is None:
        pairs = _overlap_pairs(geoms, min_area)
    for (k, other), area in pairs.items():
        if baseline is not None and area <= baseline.get((k, other), 0.0) + min_area:
            continue
        try:
            inter = geoms[k].intersection(geoms[other])
        except (AttributeError, TypeError, RuntimeError):
            continue
        if inter is None or inter.isEmpty():
            continue
        out.setdefault(k, []).append(inter)
        out.setdefault(other, []).append(inter)
    return out


def _invalid_spots(geom: QgsGeometry) -> list:
    """Point geometries where ``geom`` is invalid (self-crossing / pinch)."""
    spots: list = []
    try:
        for err in geom.validateGeometry():
            try:
                spots.append(QgsGeometry.fromPointXY(err.where()))
            except (AttributeError, TypeError, RuntimeError):
                pass
    except (AttributeError, TypeError, RuntimeError):
        pass
    return spots


def _divider_hits(key, probs: list, tolerance: float) -> bool:
    """Does the (extended) line of divider ``key`` touch one of the problem
    geometries?  The overlap / crossing of two extended dividers has its
    boundary ON those dividers' lines, so only the dividers that caused it
    qualify.  Anything unreadable counts as a hit (old behaviour)."""
    try:
        (ax, ay), (bx, by) = key
        dx, dy = bx - ax, by - ay
        L = math.hypot(dx, dy)
        if L < 1e-12:
            return True
        reach = 2.5 * tolerance
        ux, uy = dx / L, dy / L
        line = QgsGeometry.fromPolylineXY([
            QgsPointXY(ax - ux * reach, ay - uy * reach),
            QgsPointXY(bx + ux * reach, by + uy * reach)])
        eps = max(0.5, tolerance * 0.02)
        for g in probs:
            if g.distance(line) <= eps:
                return True
        return False
    except (TypeError, ValueError, AttributeError, RuntimeError):
        return True


# ══════════════════════════════════════════════════════════════════════════════
# Layer helpers
# ══════════════════════════════════════════════════════════════════════════════

# Largest-part rule: a multi-part result may go into a single-part layer only
# when the parts that would be dropped are at most this fraction of the whole
# (area for polygons, length for lines).
_PART_LOSS_MAX = 1e-4


def conform_geometry_to_type(layer_wkb, geom: QgsGeometry):
    """Make ``geom`` match the single/multi-part type of a layer.

    Returns ``(geometry_or_None, kind, detail)``; ``kind`` is
    ``"ok"`` (unchanged), ``"converted"`` or ``"kept_original"`` (geometry
    is None: the caller must keep the feature's original shape).
    Written for v14.12.14 after a WFS refused a commit ("geometries not
    changed") when a MultiPolygon result met a single-part Polygon layer."""
    try:
        if geom is None or geom.isNull() or geom.isEmpty():
            return geom, "ok", ""
        # v14.12.23 (audit C9): NEVER write straight geometry into a
        # curve-typed layer - that silently changes the layer's schema and
        # destroys the arcs.  Keep the feature's original shape instead.
        if _is_curved_wkb_type(layer_wkb) \
                and not _is_curved_wkb_type(geom.wkbType()):
            return None, "kept_original", (
                "curve-typed layer: the aligned result is straight "
                "geometry, writing it would change the layer's geometry "
                "type and drop the arcs - original geometry kept")
        gtype = QgsWkbTypes.geometryType(geom.wkbType())
        if QgsWkbTypes.geometryType(layer_wkb) != gtype:
            return geom, "ok", ""
        want_multi = QgsWkbTypes.isMultiType(layer_wkb)
        is_multi = QgsWkbTypes.isMultiType(geom.wkbType())
        if want_multi == is_multi:
            return geom, "ok", ""
        if want_multi:
            out = None
            # v14.12.27: keep Z/M through the conversion - convertToType
            # flattens them away (aligned features lost the layer's Z flag
            # on the single -> multi-part conform).
            try:
                cg = geom.constGet()
                if cg is not None and (cg.is3D() or cg.isMeasure()):
                    out = QgsGeometry.collectGeometry([geom])
            except (AttributeError, TypeError, RuntimeError):
                out = None
            if out is None or out.isNull() or out.isEmpty():
                out = geom.convertToType(gtype, True)
            if out is not None and not out.isNull() and not out.isEmpty():
                return out, "converted", "single -> multi-part"
            return None, "kept_original", "could not convert to multi-part"
        parts = geom.asGeometryCollection()
        if len(parts) <= 1:
            # v14.12.27: keep Z/M - the single part already has the target
            # flat type; convertToType would flatten its Z/M away.
            out = (QgsGeometry(parts[0]) if parts
                   else geom.convertToType(gtype, False))
            if out is not None and not out.isNull() and not out.isEmpty():
                return out, "converted", "multi (1 part) -> single-part"
            return None, "kept_original", "could not convert to single-part"

        def _m(g):
            return g.area() if gtype == QgsWkbTypes.GeometryType.PolygonGeometry \
                else g.length()
        sizes = [_m(p) for p in parts]
        total = sum(sizes)
        big = max(range(len(parts)), key=lambda i: sizes[i])
        loss = (total - sizes[big]) / total if total > 0 else 1.0
        if loss <= _PART_LOSS_MAX:
            # v14.12.27: keep Z/M - the part already has the target flat
            # type; convertToType would flatten its Z/M away.
            return (QgsGeometry(parts[big]), "converted",
                    f"{len(parts)} parts -> largest part "
                    f"(dropped {loss * 100:.4f}%)")
        return None, "kept_original", (
            f"result has {len(parts)} parts but the layer is single-part and "
            f"dropping the smaller parts would lose {loss * 100:.2f}% - "
            f"original geometry kept")
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return geom, "ok", ""


def apply_results_conformed(layer: QgsVectorLayer, results, verify=None):
    """Like apply_results_in_place but conforms each result to the layer's
    single/multi-part type first.  Returns ``(count, info)`` with
    ``info = {"converted": n, "kept": [(fid, detail)]}``.

    ``verify`` (v14.12.24, re-audit N4): optional callable(fid) -> bool run
    INSIDE the write loop immediately before each change; a False verdict
    refuses that feature.  This keeps the concurrent-edit guard (C12)
    inside the write path itself, not only in the caller."""
    if not layer.isEditable():
        layer.startEditing()
    wkb = layer.wkbType()
    info = {"converted": 0, "kept": [], "converted_details": [],
            "written": [], "failed": [], "refused_stale": []}
    count = 0
    for feat, new_geom in results:
        if verify is not None:
            try:
                if not verify(feat.id()):
                    info["refused_stale"].append(feat.id())
                    info["kept"].append((
                        feat.id(),
                        "source feature changed or deleted - refused"))
                    continue
            except (AttributeError, TypeError, ValueError, RuntimeError):
                info["refused_stale"].append(feat.id())
                info["kept"].append((feat.id(), "verify failed - refused"))
                continue
        g, kind, detail = conform_geometry_to_type(wkb, new_geom)
        if kind == "kept_original" or g is None:
            info["kept"].append((feat.id(), detail))
            if _HAS_MSG_LOG:
                QgsMessageLog.logMessage(
                    f"Feature {feat.id()}: {detail}", "AlignFeatures",
                    Qgis.MessageLevel.Warning)
            continue
        if kind == "converted":
            info["converted"] += 1
            # v14.12.23 (audit P5): a conversion that drops parts is never
            # silent - the caller reports fids and the dropped share.
            info["converted_details"].append((feat.id(), detail))
        if layer.changeGeometry(feat.id(), g):
            count += 1
            info["written"].append(feat.id())
        else:
            # v14.12.24 (re-audit P2): the caller needs exact per-fid
            # outcomes so a partial write can be rolled back.
            info["failed"].append(feat.id())
            if _HAS_MSG_LOG:
                QgsMessageLog.logMessage(
                    f"Failed to update feature {feat.id()}.",
                    "AlignFeatures", Qgis.MessageLevel.Warning)
    return count, info


def apply_results_in_place(
    layer: QgsVectorLayer,
    results: List[Tuple[QgsFeature, QgsGeometry]],
) -> int:
    """Apply alignment results in-place to an editable vector layer."""
    return apply_results_conformed(layer, results)[0]


# ══════════════════════════════════════════════════════════════════════════════
# Chunked saving + server diagnostics (v14.12.15)
# ══════════════════════════════════════════════════════════════════════════════

DEFAULT_BATCH = 10


def commit_error_text(layer) -> str:
    """Everything the layer / provider reports about a failed commit, as
    readable text (the full WFS-T exception text when the server sent one)."""
    parts: List[str] = []
    try:
        errs = list(layer.commitErrors())
        parts.extend(str(e) for e in errs)
    except (AttributeError, RuntimeError, TypeError):
        pass
    try:
        pe = layer.dataProvider().errors()
        parts.extend(str(e) for e in pe)
    except (AttributeError, RuntimeError, TypeError):
        pass
    try:
        le = layer.dataProvider().lastError()
        if le:
            parts.append(str(le))
    except (AttributeError, RuntimeError, TypeError):
        pass
    seen, out = set(), []
    for p in parts:
        p = p.strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return "\n".join(out)


def safe_commit(layer) -> Tuple[bool, str]:
    """commitChanges() that never raises and always returns the full error
    text on failure.  The edit buffer is kept when it fails."""
    try:
        ok = bool(layer.commitChanges())
    except Exception as exc:                        # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}\n" + commit_error_text(layer)
    if ok:
        return True, ""
    return False, commit_error_text(layer) or "commit failed (no error text)"


def commit_geometries_chunked(layer, pairs, batch: int = DEFAULT_BATCH,
                              progress: Optional[Callable] = None,
                              verify: Optional[Callable] = None) -> dict:
    """Write ``pairs`` [(fid, QgsGeometry)] into ``layer`` in batches of at
    most ``batch`` changed features: apply a batch, commit it, apply the
    next.  Each geometry is first conformed to the layer's single/multi-part
    type.  Stops at the first failed batch: its changes stay in the edit
    buffer, the batches after it are not applied.

    ``verify`` (v14.12.24, re-audit N4): optional callable(fid) -> bool run
    immediately before each change; a False verdict refuses the feature
    (it lands in ``kept``), keeping the concurrent-edit guard inside the
    write path itself.

    Returns {"batches": [{"n", "fids", "ok", "error"}], "saved": [fid],
             "failed": [fid], "pending": [fid], "kept": [(fid, why)],
             "converted": int, "chunk": batch}."""
    batch = max(1, int(batch))
    rep = {"batches": [], "saved": [], "failed": [], "pending": [],
           "kept": [], "converted": 0, "chunk": batch,
           "converted_details": []}
    wkb = layer.wkbType()
    ready = []
    for fid, g in pairs:
        if verify is not None:
            try:
                if not verify(fid):
                    rep["kept"].append((
                        fid,
                        "source feature changed or deleted - refused"))
                    continue
            except (AttributeError, TypeError, ValueError, RuntimeError):
                rep["kept"].append((fid, "verify failed - refused"))
                continue
        cg, kind, detail = conform_geometry_to_type(wkb, g)
        if kind == "kept_original" or cg is None:
            rep["kept"].append((fid, detail))
            continue
        if kind == "converted":
            rep["converted"] += 1
            rep["converted_details"].append((fid, detail))
        ready.append((fid, cg))
    total = (len(ready) + batch - 1) // batch
    for bi in range(total):
        chunk = ready[bi * batch:(bi + 1) * batch]
        if progress:
            progress(bi, total, len(chunk))
        if not layer.isEditable():
            layer.startEditing()
        applied, refused = [], []
        for fid, g in chunk:
            (applied if layer.changeGeometry(fid, g) else refused).append(fid)
        ok, err = (True, "")
        if applied:
            ok, err = safe_commit(layer)
        entry = {"n": len(chunk), "fids": [f for f, _g in chunk],
                 "ok": ok and not refused, "error": err,
                 "refused": refused}
        rep["batches"].append(entry)
        if ok:
            rep["saved"].extend(applied)
            rep["failed"].extend(refused)
            if refused and not err:
                entry["error"] = ("the layer refused changeGeometry for: "
                                  + ", ".join(str(f) for f in refused))
        else:
            rep["failed"].extend(applied + refused)
            rep["pending"] = [f for f, _g in ready[(bi + 1) * batch:]]
            break
    if progress:
        progress(total, total, 0)
    return rep


def format_commit_report(layer_name: str, rep: dict) -> List[str]:
    """Readable lines for the Sweep report."""
    lines = [f"Layer '{layer_name}': batches of up to {rep['chunk']} "
             f"features per commit"]
    for i, b in enumerate(rep["batches"], 1):
        if b["ok"]:
            lines.append(f"  batch {i}/{len(rep['batches'])}: {b['n']} "
                         f"feature(s) saved")
        else:
            lines.append(f"  batch {i}: FAILED  ids "
                         + ", ".join(str(f) for f in b["fids"]))
            for ln in (b["error"] or "no error text").splitlines():
                lines.append("      " + ln)
    lines.append(f"  saved {len(rep['saved'])}, failed {len(rep['failed'])}, "
                 f"not attempted {len(rep['pending'])}")
    if rep["failed"]:
        lines.append("  failed ids (still in the edit buffer): "
                     + ", ".join(str(f) for f in rep["failed"]))
    if rep["pending"]:
        lines.append("  not attempted ids (original shape on the server): "
                     + ", ".join(str(f) for f in rep["pending"]))
    for fid, why in rep["kept"]:
        lines.append(f"  feature {fid}: not written - {why}")
    if rep["converted"]:
        lines.append(f"  {rep['converted']} feature(s) type-converted "
                     "(single <-> multi-part)")
        # v14.12.23 (audit P5): say WHICH features and what was dropped.
        for fid, detail in rep.get("converted_details", []):
            lines.append(f"    feature {fid}: {detail}")
    return lines


# ══════════════════════════════════════════════════════════════════════════════
# Run diagnostics: why nothing moved, stale edits, duplicate layers (v14.12.16)
# ══════════════════════════════════════════════════════════════════════════════

def pending_edit_count(layer) -> int:
    """Number of uncommitted edits sitting in the layer's edit buffer."""
    try:
        if not layer.isEditable():
            return 0
        eb = layer.editBuffer()
        if eb is None:
            return 0
        return (len(eb.changedGeometries()) + len(eb.addedFeatures())
                + len(eb.deletedFeatureIds())
                + len(eb.changedAttributeValues()))
    except (AttributeError, RuntimeError, TypeError):
        return 0


def can_change_geometries(layer) -> bool:
    try:
        caps = layer.dataProvider().capabilities()
        flag = getattr(type(layer.dataProvider()), "ChangeGeometries", None)
        if flag is None:
            from qgis.core import QgsVectorDataProvider
            flag = QgsVectorDataProvider.Capability.ChangeGeometries
        return bool(caps & flag)
    except (AttributeError, RuntimeError, TypeError):
        return True


def find_duplicate_layers(layer, project_layers, is_visible=None) -> list:
    """Other vector layers that look like the same data as ``layer``: same
    name, same source, or a name that contains the other's name with the same
    feature count (e.g. a 'temp edit' memory copy of a WFS layer).
    Returns [(layer, reason, visible_bool_or_None)]."""
    out = []
    try:
        lname, lsrc = layer.name().strip().lower(), layer.source()
    except (AttributeError, RuntimeError):
        return out
    try:
        lcount = layer.featureCount()
    except (AttributeError, RuntimeError):
        lcount = -1
    for other in project_layers:
        try:
            if other.id() == layer.id() or not hasattr(other, "getFeatures"):
                continue
            oname, osrc = other.name().strip().lower(), other.source()
            reason = None
            if oname == lname:
                reason = "same name"
            elif osrc == lsrc and osrc:
                reason = "same source"
            elif (lname in oname or oname in lname) and lname and oname \
                    and other.featureCount() == lcount and lcount > 0:
                reason = "similar name and same feature count"
            if reason:
                vis = None
                if is_visible is not None:
                    try:
                        vis = bool(is_visible(other))
                    except (AttributeError, RuntimeError, TypeError):
                        vis = None
                out.append((other, reason, vis))
        except (AttributeError, RuntimeError, TypeError):
            continue
    return out


def diagnose_unchanged(features, results, path_geom, tol, side, layer_of):
    """Why was each in-range feature NOT modified?  Returns a list of
    {"layer", "fid", "code", "text"} (one per unmodified feature).
    ``layer_of(feature)`` returns the feature's layer (or None)."""
    done = {id(f) for f, _g in (results or [])}
    out = []
    for f in features or []:
        if id(f) in done:
            continue
        lyr = layer_of(f)
        lname = ""
        try:
            lname = lyr.name() if lyr is not None else ""
        except (AttributeError, RuntimeError):
            pass
        fid = f.id()
        g = f.geometry()
        code, text = "NOT_MODIFIED", ""
        try:
            kind = _geom_kind(g) if g is not None and not g.isNull() else "other"
        except (AttributeError, RuntimeError, TypeError):
            kind = "other"
        if kind not in ("polygon", "line"):
            code, text = "TYPE_FILTERED", (
                "geometry type is not supported (only line and polygon "
                "features are aligned; points are skipped)")
        elif lyr is not None and not can_change_geometries(lyr):
            code, text = "LAYER_READ_ONLY", (
                "the layer's provider cannot change geometries (read-only)")
        else:
            pend = False
            try:
                if lyr is not None and lyr.isEditable() and \
                        fid in lyr.editBuffer().changedGeometries():
                    pend = True
            except (AttributeError, RuntimeError, TypeError):
                pass
            try:
                bl = g.convertToType(QgsWkbTypes.GeometryType.LineGeometry,
                                     False) if kind == "polygon" else g
                dist = bl.distance(path_geom) if bl is not None else None
            except (AttributeError, RuntimeError, TypeError, ValueError):
                dist = None
            if dist is not None and dist > tol:
                code, text = "NO_BOUNDARY_IN_TOLERANCE", (
                    f"no boundary within tolerance: its nearest boundary is "
                    f"{dist:.3f} from the path, tolerance is {tol:.3f}")
            elif pend:
                code, text = "PENDING_IN_BUFFER", (
                    "the feature has an earlier uncommitted geometry edit "
                    "in the layer's edit buffer")
            elif str(side).lower().startswith(("left", "right")):
                code, text = "SIDE_FILTER", (
                    f"within tolerance"
                    + (f" ({dist:.3f} from the path)" if dist is not None
                       else "")
                    + f" but the side filter is '{side}': nothing to move "
                      "on that side")
            else:
                code, text = "NOTHING_TO_MOVE", (
                    "within tolerance"
                    + (f" ({dist:.3f} from the path)" if dist is not None
                       else "")
                    + " but nothing to move: its boundary already lies on "
                      "the path or no vertex / edge needs changing")
        out.append({"layer": lname, "fid": fid, "code": code, "text": text})
    return out
