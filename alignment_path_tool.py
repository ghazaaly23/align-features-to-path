# -*- coding: utf-8 -*-
"""
alignment_path_tool.py  — v14.11 (cursor-guided, multi-layer edge-graph trace)
=========================================================
What's new in v14
-------------------
*  **Trace mode is now graph-based, not single-feature-based.**  Instead of
   picking the one nearest feature and walking its geometry in isolation,
   every visible line feature and every ring of every visible polygon's
   boundary() within a local search corridor is merged into a small planar
   edge graph (coincident vertices from different features collapse onto
   shared graph nodes).  The last committed point and the cursor are
   projected onto the graph and Dijkstra finds the shortest connecting
   path.  This is what makes trace mode:
     - follow the COMPLETE edge, never stopping partway through it;
     - hand off cleanly onto a touching/adjacent feature at a shared
       vertex instead of jumping or freezing;
     - correctly trace polygon boundaries (incl. holes) and multi-part
       geometries, since every ring/part is just more edges in one graph;
     - pick the shorter direction around a closed ring automatically,
       while a direction-continuity bias stops it flip-flopping sides as
       the cursor drifts past the ring's midpoint;
     - trace curved segments faithfully (segmentized before graphing).
   See `_TraceGraph`, `_build_trace_graph()` and `_trace_path_from_graph()`
   for the implementation, and `AlignmentPathTool._get_trace_graph()` for
   the move-to-move caching that keeps this responsive.

*  T key / Trace button toggles trace mode on/off while drawing.

*  Trace rubber band styled in muted sage so it's visually distinct from the
   amber path rubber band.

*  All earlier features unchanged:
   - Real vertex snapping (QgsSnappingUtils + manual fallback).
   - Orange snap-vertex marker.
   - pathFinished / pathUpdated / drawingCancelled signals.
   - Curve mode (tangent-arc, C/F keys), a second independent tangent-arc
     curve mode (Z/F keys), and undo (Backspace/Ctrl+Z).

*  **New: independent "Edge Snap Engine" (ArcGIS Pro-style edge snapping).**
   QGIS's own snapping only activates whatever is configured project-wide
   (and is vertex-only unless the user has separately turned on Edge/
   Segment snapping in QGIS's settings). This plugin now ships its own
   snapping engine that runs completely independently of QGIS's project
   snapping config and its own toggle icon (see AlignToPathDockWidget's
   "🧲 Edge Snap" button):
     - Snaps to the nearest point anywhere along a visible line/polygon
       edge — not only at vertices — exactly like ArcGIS Pro's default
       snapping feel.
     - Vertices still win over edges within the same tolerance (ArcGIS
       Pro's own priority order), so exact corners remain easy to hit.
     - The whole matched edge is highlighted (green) while the cursor is
       near it, so — like ArcGIS Pro — you can see and feel which edge
       you're about to stick to before you click.
     - Toggled independently of QGIS's project snapping settings via
       set_edge_snap_enabled() / the edge_snap_enabled property, so it
       keeps working even when QGIS's own snapping is off, and can be
       switched off to fall back to the previous QgsSnappingUtils-based
       behaviour.
   See _find_snap_point_edge_engine(), _get_cached_snap_segments() and
   _closest_point_on_segment().

Author: Mustafa Nehad Elghazaly (mostafanehad188@gmail.com)
"""

import math
import time  # FIX 1: used for the double-click time-window threshold
from typing import List, Optional, Tuple

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QCursor

from qgis.core import (
    QgsGeometry,
    QgsPointXY,
    QgsRectangle,
    QgsWkbTypes,
    QgsMessageLog,
    QgsProject,
    QgsFeatureRequest,
    QgsSpatialIndex,
    QgsCoordinateTransform,
    Qgis,
)
from qgis.gui import QgsMapTool, QgsVertexMarker

from .keyboard_layout import latin_key_of_event
from .ui_style import (
    PATH_MAIN, PATH_HALO, PREVIEW_MAIN, PREVIEW_HALO,
    TRACE_MAIN, TRACE_HALO, CURVE_MAIN, CURVE_MAIN_Z, CURVE_HALO,
    SNAP_VERTEX, SNAP_HALO, EDGE_SNAP,
    Z_PATH_HALO, Z_PATH, Z_PREVIEW, Z_TRACE, Z_MARKER,
    line_band_pair, fill_line_band,
)

# ---------------------------------------------------------------------------
# Shared per-layer spatial index cache
# ---------------------------------------------------------------------------
# PERF: QgsFeatureRequest().setFilterRect() only benefits from the data
# provider's OWN spatial index — which many local sources (a Shapefile
# with no .qix sidecar, a plain CSV/delimited-text layer, some memory
# layers) simply don't have. Without one, "just query the bbox" degrades
# into a full scan of the whole layer, EVERY time it's called — during
# drawing (snap lookups), during Preview, and during Align, since all of
# them ultimately ask the layer for "features near this rectangle". That
# shared bottleneck is what made the plugin feel heavy across the board.
#
# QgsSpatialIndex is QGIS's own in-memory R-tree; we build one per layer
# ONCE (lazily, on first use) and reuse it for the rest of the session —
# regardless of whether the underlying provider has an index of its own.
# Subsequent bbox lookups become O(log n) intersects() calls instead of a
# provider-level scan.
_LAYER_SPATIAL_INDEX_CACHE = {}  # layer.id() -> (QgsSpatialIndex, feature_count)

# Provider types where "just fetch the whole layer to build a local index"
# is the wrong move: WFS/ArcGIS FeatureServer/OAPIF layers are backed by a
# remote server, so layer.getFeatures() with no filter tries to download
# the ENTIRE remote dataset — slow, sometimes capped by the server's own
# maxFeatures limit, and it can hang the UI on a first touch far longer
# than the provider-level scan we were trying to avoid. For these we skip
# the local index entirely and let the provider's own setFilterRect()
# turn into what it's designed for: an efficient server-side BBOX query.
# Provider types that already push bbox filtering down to a properly
# spatially-indexed backend — building a redundant local QgsSpatialIndex
# for these doesn't speed anything up, it just adds the cost of pulling
# every row across the connection first:
#   * WFS / arcgisfeatureserver / OAPIF — remote HTTP services; see above.
#   * postgres  — PostGIS tables have a native GiST spatial index, and
#     setFilterRect() is pushed down as an indexed SQL query (&&/
#     ST_Intersects). Same story for spatialite (SQLite R-tree) and the
#     other server-backed providers below.
_REMOTE_PROVIDER_TYPES = {
    "WFS", "arcgisfeatureserver", "OAPIF",
    "postgres", "spatialite", "oracle", "mssql",
}


def _is_remote_provider(layer) -> bool:
    try:
        return layer.providerType() in _REMOTE_PROVIDER_TYPES
    except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
        return False


def _get_layer_spatial_index(layer):
    """Return a cached QgsSpatialIndex for `layer`, (re)building it if this
    is the first request for this layer or its feature count has changed
    since the index was built (cheap, good-enough invalidation — catches
    edits/undo without needing to wire up per-layer edit signals).

    Returns None for remote/server-backed layers (WFS and similar) — see
    _is_remote_provider() — so callers fall back to a plain, provider-
    filtered request instead of pulling the whole remote dataset locally.
    """
    if _is_remote_provider(layer):
        return None

    try:
        lid = layer.id()
        current_count = layer.featureCount()
    except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
        return None

    cached = _LAYER_SPATIAL_INDEX_CACHE.get(lid)
    if cached is not None and cached[1] == current_count:
        return cached[0]

    try:
        index = QgsSpatialIndex(layer.getFeatures())
    except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
        return None

    _LAYER_SPATIAL_INDEX_CACHE[lid] = (index, current_count)
    return index


def _get_features_near_rect(layer, rect):
    """Fetch features from `layer` whose bbox intersects `rect`, using the
    shared per-layer QgsSpatialIndex instead of a raw provider-level
    setFilterRect() scan. Falls back to the plain provider query if the
    index can't be built for some reason (e.g. an unusual data source),
    or is deliberately skipped for a remote provider (see
    _is_remote_provider()) — in that case setFilterRect() is exactly the
    right call, since it becomes a server-side BBOX request instead of a
    local full scan.
    """
    index = _get_layer_spatial_index(layer)
    if index is None:
        return list(layer.getFeatures(QgsFeatureRequest().setFilterRect(rect)))

    fids = index.intersects(rect)
    if not fids:
        return []
    return list(layer.getFeatures(QgsFeatureRequest().setFilterFids(fids)))


def _canvas_geometries(layer, rect, dest_crs):
    """v14.12.20: yield feature geometries of `layer` that fall in `rect`,
    both expressed in the CANVAS (destination) CRS.  A layer whose CRS differs
    from the canvas is drawn reprojected on the fly, so its raw coordinates do
    not match what the user sees; snapping to raw coordinates put the vertex
    metres (or hundreds of km) away from the edge that was clicked."""
    xform = None
    try:
        if dest_crs is not None and layer.crs().isValid() and \
                dest_crs.isValid() and layer.crs() != dest_crs:
            xform = QgsCoordinateTransform(
                layer.crs(), dest_crs, QgsProject.instance())
    except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
        xform = None
    lrect = rect
    if xform is not None:
        try:
            lrect = xform.transformBoundingBox(
                rect, QgsCoordinateTransform.TransformDirection.ReverseTransform)
        except Exception:
            return
    for feat in _get_features_near_rect(layer, lrect):
        geom = feat.geometry()
        if geom is None or geom.isEmpty():
            continue
        if xform is not None:
            geom = QgsGeometry(geom)
            try:
                if geom.transform(xform) != 0:
                    continue
            except Exception as e:
                # Skip un-transformable geometry, but keep it diagnosable.
                QgsMessageLog.logMessage(
                    f"Skipping geometry that failed to transform: {str(e)}",
                    "AlignFeatures",
                    Qgis.Warning
                )
                continue
        yield geom


# ---------------------------------------------------------------------------
# Compatibility shim
# ---------------------------------------------------------------------------
try:
    from qgis.core import QgsTolerance
    try:
        # Qt6 / QGIS 4 (and modern 3.x): fully-scoped enum access.
        QgsTolerance_ProjectUnits = QgsTolerance.UnitType.ProjectUnits
    except AttributeError:
        # Older PyQt5 / QGIS where the unscoped alias is the only form.
        QgsTolerance_ProjectUnits = QgsTolerance.UnitType.ProjectUnits
except (ImportError, AttributeError):
    QgsTolerance_ProjectUnits = 1
# ── Trace path helpers (v14 — local edge-graph tracer) ─────────────────────────
#
# Why a graph instead of "find the nearest single feature and walk it"?
# ---------------------------------------------------------------------
# The previous implementation picked ONE feature (nearest to the cursor,
# anchored near the last committed point) and walked its geometry with
# lineLocatePoint()/interpolate().  That works well as long as the user's
# stroke stays on a single feature, but real-world layers are rarely one
# continuous feature end-to-end: parcel boundaries are drawn as separate
# polygons that merely SHARE an edge, road centrelines are split at every
# intersection, a traced ring may need to hand off onto a spur line that
# touches it, etc.  Whenever the cursor crossed onto a neighbouring
# feature the old tracer would either freeze at the end of the current
# feature (only part of the edge followed) or jump to whichever feature
# happened to be nearest the cursor (a visible "pop" in the preview).
#
# ArcGIS Pro's Trace tool avoids this by tracing a small local NETWORK
# GRAPH of edges rather than a single feature.  We do the same here:
#
#   1. Every visible line feature, and every ring of every visible
#      polygon's boundary(), contributes its vertices as graph edges
#      within a tight corridor around the current drag.
#   2. Vertices that coincide (within a small merge tolerance) — e.g. two
#      polygons sharing a boundary vertex, or a line touching a polygon
#      edge — collapse onto the same graph node, so the graph is
#      connected across feature boundaries exactly where the geometries
#      physically touch.
#   3. The last committed point and the cursor are projected onto their
#      nearest graph edges (not merely the nearest vertex) using the same
#      segment-projection math QGIS's lineLocatePoint()/interpolate() use
#      internally, and spliced into the graph as new nodes.
#   4. Dijkstra's algorithm finds the shortest path, by cumulative
#      geometric length, between those two spliced nodes.
#
# This one mechanism transparently gives us: full continuous tracing
# across touching/adjacent features, correct polygon-boundary and
# multi-part handling (every ring/part is just more edges in the same
# graph), automatic closed-ring "choose the shorter direction" behaviour
# (Dijkstra already finds the minimum-length arc), and curved-segment
# support (curves are segmentized into dense polylines before being
# added as edges).  A local search corridor + a hard vertex budget keep
# it fast even on large, densely-vertexed layers.

import heapq


def _dist(a: QgsPointXY, b: QgsPointXY) -> float:
    return math.hypot(a.x() - b.x(), a.y() - b.y())


# Minimum "backwards-ness" penalty multiplier applied to the first hop out
# of the trace's start node when it points away from the current drawing
# direction.  This is what stops the trace flipping to the wrong side of a
# closed ring, or doubling back along a spur, the instant the cursor drifts
# past the halfway point — it biases Dijkstra toward continuing the stroke
# without hard-coding any ring-specific logic.
_TRACE_DIR_MIN_DOT = 0.2
_TRACE_DIR_PENALTY = 3.0


def _project_point_on_segment(
    p: QgsPointXY, a: QgsPointXY, b: QgsPointXY
) -> Tuple[QgsPointXY, float]:
    """Project point `p` onto the segment a→b, clamped to the segment.

    Returns (projected_point, distance_from_p_to_projection).  This is the
    same closest-point-on-segment computation QgsGeometry.lineLocatePoint()/
    interpolate() perform internally, done directly on a segment so it can
    be reused for arbitrary (possibly cross-feature) graph edges.
    """
    ax, ay = a.x(), a.y()
    bx, by = b.x(), b.y()
    px, py = p.x(), p.y()
    dx, dy = bx - ax, by - ay
    seg_len2 = dx * dx + dy * dy
    if seg_len2 < 1e-18:
        return QgsPointXY(ax, ay), _dist(p, a)
    t = ((px - ax) * dx + (py - ay) * dy) / seg_len2
    t = max(0.0, min(1.0, t))
    proj = QgsPointXY(ax + t * dx, ay + t * dy)
    return proj, _dist(p, proj)


def _to_traceable_line(geom: QgsGeometry, geom_type) -> Optional[QgsGeometry]:
    """Return a line-type geometry suitable for edge tracing.

    For polygons:   prefer QgsGeometry.boundary() (returns all rings —
                    outer + holes — as a (Multi)LineString/CompoundCurve,
                    preserving topology).  Falls back to
                    convertToType(LineGeometry) for very old QGIS builds
                    where boundary() is unavailable.
    For lines:      returned unchanged.
    """
    if geom_type == QgsWkbTypes.GeometryType.PolygonGeometry:
        try:
            b = geom.boundary()
            if b is not None and not b.isEmpty():
                return b
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            pass
        try:
            return geom.convertToType(QgsWkbTypes.GeometryType.LineGeometry, False)
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            return None
    return geom


def _segmentize_if_curved(line_geom: QgsGeometry) -> QgsGeometry:
    """If the line has curved segments (CircularString / CompoundCurve /
    etc.), expand them into a fine polyline via QGIS's native segmentize()
    so the graph captures the true arc shape.  Straight LineStrings are
    returned unchanged (no needless densification).
    """
    try:
        if QgsWkbTypes.isCurvedType(line_geom.wkbType()):
            abs_g = line_geom.constGet()
            if abs_g is not None:
                segmented = abs_g.segmentize()
                if segmented is not None:
                    return QgsGeometry(segmented.clone())
    except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
        pass
    return line_geom


def _iter_traceable_polylines(geom: QgsGeometry, geom_type) -> List[List[QgsPointXY]]:
    """Return `geom` as a list of ordered vertex chains, one per part/ring,
    ready to be added as graph edges.

    Polygons are converted to their boundary rings first (both the outer
    ring and every interior hole are traced); multi-part lines/polygons
    contribute one chain per part.  Curves are segmentized first so they
    trace their true shape rather than a chord.
    """
    trace_geom = _to_traceable_line(geom, geom_type)
    if trace_geom is None or trace_geom.isEmpty():
        return []
    trace_geom = _segmentize_if_curved(trace_geom)

    chains: List[List[QgsPointXY]] = []
    try:
        is_multi = trace_geom.isMultipart()
    except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
        is_multi = False

    if is_multi:
        try:
            parts = list(trace_geom.parts())
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            parts = None
        if parts:
            for part in parts:
                part_geom = QgsGeometry(part.clone())
                if part_geom.isEmpty():
                    continue
                pts = [QgsPointXY(v.x(), v.y()) for v in part_geom.vertices()]
                if len(pts) >= 2:
                    chains.append(pts)
            return chains

    pts = [QgsPointXY(v.x(), v.y()) for v in trace_geom.vertices()]
    if len(pts) >= 2:
        chains.append(pts)
    return chains


class _TraceGraph:
    """A lightweight planar graph of feature edges, used to find the
    shortest continuous path along visible line/polygon geometry between
    two arbitrary points -- across features AND layers (shared vertex, or a
    vertex that merely touches another edge: a T-junction), through polygon
    hole rings, or around a closed ring.

    Vertices that land within `precision` map units of each other are merged
    onto one node.  ``node_t_junctions`` then connects every node that lies
    on (or within a small tolerance of) the INTERIOR of another edge, which
    is what lets a boundary that ends on a neighbour's line without sharing
    a vertex with it still be walked onto from that line.
    """

    __slots__ = ("_precision", "_nodes", "_key_to_node", "_adj")

    def __init__(self, precision: float):
        self._precision = max(precision, 1e-9)
        self._nodes: List[QgsPointXY] = []
        self._key_to_node: dict = {}
        self._adj: dict = {}

    def _round_key(self, pt: QgsPointXY) -> Tuple[float, float]:
        p = self._precision
        return (round(pt.x() / p) * p, round(pt.y() / p) * p)

    def _node_for(self, pt: QgsPointXY) -> int:
        key = self._round_key(pt)
        idx = self._key_to_node.get(key)
        if idx is None:
            idx = len(self._nodes)
            self._nodes.append(pt)
            self._key_to_node[key] = idx
            self._adj[idx] = []
        return idx

    def node(self, idx: int) -> QgsPointXY:
        return self._nodes[idx]

    def _link(self, ia: int, ib: int, d: float) -> None:
        self._adj[ia].append((ib, d))
        self._adj[ib].append((ia, d))

    def add_edge(self, a: QgsPointXY, b: QgsPointXY) -> None:
        d = _dist(a, b)
        if d < 1e-9:
            return
        ia = self._node_for(a)
        ib = self._node_for(b)
        if ia == ib:
            return
        self._link(ia, ib, d)

    def add_polyline(self, pts: List[QgsPointXY]) -> None:
        for i in range(len(pts) - 1):
            self.add_edge(pts[i], pts[i + 1])

    def is_empty(self) -> bool:
        return not self._nodes

    @staticmethod
    def edge_key(u: int, v: int) -> Tuple[int, int]:
        return (u, v) if u < v else (v, u)

    def unique_edges(self):
        """Each undirected edge once, as (a_idx, b_idx) with a < b."""
        for a, nbs in self._adj.items():
            for b, _w in nbs:
                if a < b:
                    yield a, b

    def node_t_junctions(self, node_tol: float,
                         max_nodes: int = 8000,
                         max_samples: int = 200000) -> int:
        """Connect nodes to the edges they touch.

        For every node N and every edge A-B (N not an end of it) with N
        within ``node_tol`` of the edge's interior, the edge is split at the
        projection P of N and N is joined to P (no connector when N is
        already on the edge).  Likewise a node within ``node_tol`` of a
        different node (a small gap between two line ends) is joined to it.
        Edge geometry is never moved: the line stays straight, only a
        junction node is added.  Returns the number of junctions made.
        """
        nodes = self._nodes
        n_nodes = len(nodes)
        if n_nodes < 3 or n_nodes > max_nodes or node_tol <= 0.0:
            return 0
        prec = self._precision
        cs = node_tol * 4.0
        step = cs * 0.5

        # Grid of NODES (cheap); each edge then looks only at the cells it
        # passes through.
        grid: dict = {}
        for i, p in enumerate(nodes):
            grid.setdefault((int(math.floor(p.x() / cs)),
                             int(math.floor(p.y() / cs))), []).append(i)

        edges = list(self.unique_edges())
        splits: dict = {}      # (a, b) -> [(t, n, proj, d)]
        links = set()          # node-to-node gap closers
        samples = 0
        for a, b in edges:
            pa, pb = nodes[a], nodes[b]
            length = _dist(pa, pb)
            ns = max(1, int(math.ceil(length / step)))
            samples += ns
            if samples > max_samples:
                break
            seen_cells = set()
            dx, dy = pb.x() - pa.x(), pb.y() - pa.y()
            for k in range(ns + 1):
                f = k / ns
                cx = int(math.floor((pa.x() + dx * f) / cs))
                cy = int(math.floor((pa.y() + dy * f) / cs))
                for ox in (-1, 0, 1):
                    for oy in (-1, 0, 1):
                        seen_cells.add((cx + ox, cy + oy))
            cand = set()
            for c in seen_cells:
                lst = grid.get(c)
                if lst:
                    cand.update(lst)
            cand.discard(a)
            cand.discard(b)
            for n in cand:
                pn = nodes[n]
                proj, d = _project_point_on_segment(pn, pa, pb)
                if d > node_tol:
                    continue
                da, db = _dist(proj, pa), _dist(proj, pb)
                if da <= prec or db <= prec:
                    # Near an END of the edge: a gap between two line ends.
                    end = a if da <= db else b
                    if _dist(pn, nodes[end]) > prec:
                        links.add(self.edge_key(n, end))
                    continue
                t = da / length
                splits.setdefault((a, b), []).append((t, n, proj, d))

        made = 0
        for (a, b), lst in splits.items():
            lst.sort(key=lambda x: x[0])
            self._adj[a] = [(v, w) for (v, w) in self._adj[a] if v != b]
            self._adj[b] = [(v, w) for (v, w) in self._adj[b] if v != a]
            chain = [a]
            for _t, n, proj, d in lst:
                if d <= prec:
                    chain.append(n)            # N is on the edge: use it
                    continue
                pidx = len(nodes)
                nodes.append(proj)
                self._adj[pidx] = []
                self._link(pidx, n, d)         # tiny connector N - P
                chain.append(pidx)
                made += 1
            chain.append(b)
            for u, v in zip(chain, chain[1:]):
                if u != v:
                    self._link(u, v, _dist(nodes[u], nodes[v]))
        for u, v in links:
            if all(x != v for x, _w in self._adj[u]):
                self._link(u, v, _dist(nodes[u], nodes[v]))
                made += 1
        return made

    def nearest_edge_projection(
        self,
        target: QgsPointXY,
        bias_point: Optional[QgsPointXY] = None,
        bias_weight: float = 0.0,
    ) -> Optional[Tuple[int, int, QgsPointXY, float]]:
        """Closest point on ANY edge of the graph to `target`.

        Returns (node_a_idx, node_b_idx, projected_point, distance), or
        None if the graph has no edges.
        """
        best = None
        best_score = float("inf")
        for a_idx, b_idx in self.unique_edges():
            proj, d = _project_point_on_segment(
                target, self._nodes[a_idx], self._nodes[b_idx])
            score = d
            if bias_point is not None and bias_weight > 0.0:
                score += bias_weight * _dist(proj, bias_point)
            if score < best_score:
                best_score = score
                best = (a_idx, b_idx, proj, d)
        return best


def _build_trace_graph(
    layers, corridor_geom: QgsGeometry, max_vertices: int = 20000,
    precision: float = 1e-6, node_tol: float = 0.0, dest_crs=None,
) -> _TraceGraph:
    """Build a local trace graph from every line/polygon feature that
    intersects `corridor_geom` -- a buffered strip around the current drag --
    across all supplied (already visibility-filtered) layers, so one stroke
    can walk e.g. a "land" boundary and a "basin" boundary together.

    ``precision`` is the node-merge distance; ``node_tol`` is the distance
    within which a vertex counts as touching another edge (T-junctions and
    small gaps between layers), see ``_TraceGraph.node_t_junctions``.

    A hard vertex budget keeps this bounded and fast even if an enormous,
    densely-vertexed layer falls inside the search corridor.
    """
    graph = _TraceGraph(precision=max(precision, 1e-9))
    search_rect = corridor_geom.boundingBox()
    vertex_budget = max_vertices

    for layer in layers:
        if vertex_budget <= 0:
            break
        try:
            wkb = layer.wkbType()
            if wkb in (QgsWkbTypes.Type.NoGeometry, QgsWkbTypes.Type.Unknown):
                continue
            geom_type = QgsWkbTypes.geometryType(wkb)
            if geom_type not in (
                QgsWkbTypes.GeometryType.LineGeometry,
                QgsWkbTypes.GeometryType.PolygonGeometry,
            ):
                continue
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            continue

        try:
            for geom in _canvas_geometries(layer, search_rect, dest_crs):
                if vertex_budget <= 0:
                    break
                if not geom.boundingBox().intersects(search_rect):
                    continue
                try:
                    if not geom.intersects(corridor_geom):
                        continue
                except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
                    pass  # if the exact test fails, trace it anyway
                for chain in _iter_traceable_polylines(geom, geom_type):
                    graph.add_polyline(chain)
                    vertex_budget -= len(chain)
                    if vertex_budget <= 0:
                        break
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            continue

    if node_tol > 0.0:
        try:
            graph.node_t_junctions(node_tol)
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError,
                ZeroDivisionError):
            pass
    return graph


def _trace_path_from_graph(
    graph: _TraceGraph,
    start: QgsPointXY,
    end_cursor: QgsPointXY,
    snap_tol: float,
    prev_tangent: Optional[Tuple[float, float]] = None,
    bias_point: Optional[QgsPointXY] = None,
) -> Optional[List[QgsPointXY]]:
    """Trace along the edges from `start` to the cursor, GUIDED BY THE
    CURSOR (v14.11.0).

    The trace stays on geometry (it never draws a straight line off it),
    but it is no longer confined to the edge it started on: the cursor is
    matched to the nearest point of the whole local graph (every visible
    layer), and the trace is the shortest walk along edges to that point.
    At a junction / vertex between edges the branch you take is simply the
    one the cursor moves toward -- up, down, left or right -- and a boundary
    of another layer that meets the line is a branch like any other.

    Hopping onto a parallel neighbour is discouraged by (a) hysteresis
    toward the previous cursor projection and (b) a penalty on candidates
    that are only reachable through a long detour compared with their
    straight distance from the start.

    Return values:
      * a list of >= 2 points -- the trace;
      * ``None`` -- `start` is not on / near any traceable edge (caller may
        draw a plain segment);
      * ``[]`` -- `start` IS on an edge but no trace could be produced;
        the caller must NOT fall back to a straight line.
    """
    if graph.is_empty():
        return None
    start_hit = graph.nearest_edge_projection(start)
    if start_hit is None or start_hit[3] > snap_tol * 3.0:
        return None

    nodes = graph._nodes
    prec = graph._precision
    sa, sb, sproj, _d = start_hit
    start_edge = graph.edge_key(sa, sb)

    # ── seed costs of the walk (virtual start point: graph is not mutated) ──
    prev: dict = {}
    dist: dict = {}
    heap: list = []
    da, db = _dist(sproj, nodes[sa]), _dist(sproj, nodes[sb])
    at_node = None
    if da <= prec * 10.0:
        at_node = sa
    elif db <= prec * 10.0:
        at_node = sb
    if at_node is not None:
        # Start ON a vertex / junction: every edge there is open, no bias.
        dist[at_node] = 0.0
        prev[at_node] = -1
        heap.append((0.0, at_node))
    else:
        for n, dn in ((sa, da), (sb, db)):
            pen = 1.0
            if prev_tangent is not None and dn > 1e-12:
                ux = (nodes[n].x() - sproj.x()) / dn
                uy = (nodes[n].y() - sproj.y()) / dn
                pen += max(0.0, -(ux * prev_tangent[0]
                                  + uy * prev_tangent[1])) * _TRACE_DIR_PENALTY
            dist[n] = dn * pen
            prev[n] = -1
            heap.append((dn * pen, n))
    heapq.heapify(heap)

    straight = _dist(start, end_cursor)
    limit = 6.0 * straight + 8.0 * snap_tol
    visited = set()
    while heap:
        d, u = heapq.heappop(heap)
        if u in visited:
            continue
        visited.add(u)
        if d > limit:
            break
        for v, w in graph._adj.get(u, ()):
            if v in visited:
                continue
            nd = d + w
            if nd < dist.get(v, float("inf")):
                dist[v] = nd
                prev[v] = u
                heapq.heappush(heap, (nd, v))

    # ── pick the edge point the cursor is aiming at ──
    best = None
    best_score = float("inf")
    inf = float("inf")
    for a, b in graph.unique_edges():
        pa, pb = nodes[a], nodes[b]
        proj, dcur = _project_point_on_segment(end_cursor, pa, pb)
        if (a, b) == start_edge:
            cost, via = _dist(sproj, proj), None        # same edge: direct
        else:
            ca = dist.get(a, inf) + _dist(pa, proj)
            cb = dist.get(b, inf) + _dist(pb, proj)
            if ca <= cb:
                cost, via = ca, a
            else:
                cost, via = cb, b
            if cost == inf:
                continue
        detour = max(0.0, cost - _dist(sproj, proj))
        score = dcur + 0.6 * detour
        if bias_point is not None:
            score += 0.45 * _dist(proj, bias_point)
        if score < best_score:
            best_score = score
            best = (proj, via)
    if best is None:
        return []

    proj, via = best
    pts = [proj]
    if via is not None:
        n = via
        while n != -1:
            pts.append(nodes[n])
            n = prev.get(n, -1)
    pts.append(sproj)
    pts.reverse()

    # Connect visually to the user's actual last committed point.
    if _dist(pts[0], start) > 1e-6:
        pts.insert(0, start)
    out = [pts[0]]
    for p in pts[1:]:
        if _dist(p, out[-1]) > 1e-8:
            out.append(p)
    return out if len(out) >= 2 else []


# ── Curve mode helpers ─────────────────────────────────────────────────────────

# Maximum angular step of a committed curve segment.  0.5° keeps the chord
# sagitta far below half a pixel even when the curve is greatly magnified
# (at a radius of 200000 px it is still under 1 px), so the drawn path and
# the aligned boundary that follows it stay visually round at every zoom.
# It is a fixed geometry-space rule, not a scale-dependent one: the vertex
# count therefore stays small (a half-circle is ~360 vertices) and the same
# path looks identical at any map scale.
_CURVE_MAX_SEG_DEG = 0.5
_CURVE_MAX_SEGMENTS = 2000


def _arc_segment_count(sweep_rad: float, min_n: int = 8) -> int:
    """Number of equal angular steps for a curve sweeping ``sweep_rad``.

    Fine enough that consecutive chords never form a visible corner, hard
    capped so a pathological sweep can never produce an unbounded path.
    """
    sweep = abs(sweep_rad)
    if sweep <= 1e-12:
        return min_n
    step = math.radians(_CURVE_MAX_SEG_DEG)
    return max(min_n, min(int(math.ceil(sweep / step)), _CURVE_MAX_SEGMENTS))


def _straight_line_points(
    p0: QgsPointXY,
    p1: QgsPointXY,
    n: int = 32,
) -> List[QgsPointXY]:
    """Densified straight segment from p0 to p1 — graceful fallback used by
    _arc_points() whenever the three-point geometry collapses (zero tangent,
    zero chord, or near-collinear)."""
    ax, ay = p0.x(), p0.y()
    bx, by = p1.x(), p1.y()
    pts = [p0]
    inv = 1.0 / (n + 1)
    for i in range(1, n + 1):
        t = i * inv
        pts.append(QgsPointXY(ax + t * (bx - ax),
                              ay + t * (by - ay)))
    pts.append(p1)
    return pts


def _solve_tangent_arc(
    p_start: QgsPointXY,
    tangent: Tuple[float, float],
    p_end: QgsPointXY,
    flip: int = 1,
):
    """Closed-form circle solve shared by every tangent-arc point generator.

    Returns ``(cx, cy, radius, start_angle, delta_angle)`` for the unique
    circle through ``p_start`` tangent to ``tangent`` and passing through
    ``p_end`` — or ``None`` when the geometry degenerates (tangent
    parallel/anti-parallel to the chord), in which case callers should fall
    back to ``_straight_line_points``.
    """
    EPS = 1e-10
    tx, ty = tangent

    # Perpendicular normal, flipped to choose the arc side.
    # +flip → centre on the LEFT  of the tangent direction (CCW sweep).
    # −flip → centre on the RIGHT of the tangent direction (CW  sweep).
    nx, ny = -ty * flip, tx * flip

    # Vector from p_end → p_start, used in the closed-form radius solve.
    ax = p_start.x() - p_end.x()
    ay = p_start.y() - p_end.y()
    denom = 2.0 * (ax * nx + ay * ny)

    if abs(denom) < EPS:
        return None

    # Signed radius (negative when the arc swings the other way).
    r  = -(ax * ax + ay * ay) / denom
    cx = p_start.x() + r * nx
    cy = p_start.y() + r * ny
    ar = abs(r)

    a1 = math.atan2(p_start.y() - cy, p_start.x() - cx)
    a2 = math.atan2(p_end.y()   - cy, p_end.x()   - cx)

    # Sweep direction follows the sign of r so the arc actually bulges
    # toward the perpendicular-normal side chosen above.
    if r > 0.0:
        da = (a2 - a1) % (2.0 * math.pi)
        if da > math.pi:
            da -= 2.0 * math.pi
    else:
        da = -((a1 - a2) % (2.0 * math.pi))
        if da < -math.pi:
            da += 2.0 * math.pi

    return (cx, cy, ar, a1, da)


def _arc_points(
    p_start: QgsPointXY,
    tangent: Tuple[float, float],
    p_end: QgsPointXY,
    n: int = 8,
    flip: int = 1,
) -> List[QgsPointXY]:
    """Build a circular arc from ``p_start`` to ``p_end`` whose tangent
    direction at ``p_start`` matches the unit vector ``tangent``.

    Adapted directly from Abanoub's ``arc_from_tangent`` design — a
    single tangent-anchored arc, no biarc, no through-point.  The
    workflow that drives this function is one click per arc:
    each new click adds one arc starting from the previously committed
    vertex with its tangent inherited from the previous segment's exit
    direction (computed by ``AlignmentPathTool._incoming_tangent()``).

    Parameters
    ----------
    p_start
        Start of the arc (the last committed vertex of the polyline).
    tangent
        Unit direction vector ``(tx, ty)`` at ``p_start``.  Callers
        should pre-normalise — ``_incoming_tangent()`` already does.
    p_end
        End of the arc (the new click, or cursor position in preview).
    n
        Minimum number of segments along the arc.  Long sweeps get more
        subdivisions automatically (~1 segment per 6°).
    flip
        Side selector: ``+1`` curves the arc to the LEFT of the tangent
        direction, ``-1`` curves it to the RIGHT.  Bound to the **F**
        key in the map tool so the user can flip mid-stroke if the arc
        bulges the wrong way.

    Returns
    -------
    List[QgsPointXY]
        ``seg_count + 1`` densified vertices from p_start to p_end
        along the arc, or a straight-line densification when the
        geometry degenerates (tangent parallel to chord, zero chord).
    """
    solved = _solve_tangent_arc(p_start, tangent, p_end, flip)
    if solved is None:
        # Tangent parallel/anti-parallel to chord → arc collapses to a
        # straight line.  Graceful fallback so the preview never blanks.
        return _straight_line_points(p_start, p_end, n)

    cx, cy, ar, a1, da = solved

    # Uniform angular sampling at <= _CURVE_MAX_SEG_DEG per chord.  No
    # Douglas-Peucker pass afterwards: the old DP kept only a handful of
    # vertices per radian, which is exactly what left the visible corners
    # ("small kinks") on long curves.
    seg_count = _arc_segment_count(da, n)
    return [
        QgsPointXY(
            cx + ar * math.cos(a1 + da * i / seg_count),
            cy + ar * math.sin(a1 + da * i / seg_count),
        )
        for i in range(seg_count + 1)
    ]


def _true_tangent_arc_points(
    p_start: QgsPointXY,
    tangent: Tuple[float, float],
    p_end: QgsPointXY,
    flip: int = 1,
    seg_deg: float = _CURVE_MAX_SEG_DEG,
    min_n: int = 8,
) -> Optional[List[QgsPointXY]]:
    """TRUE tangent circular arc — the Z curve's ONLY point generator.

    Matches ArcGIS Pro's ``TangentCurveDefinition`` exactly:

        S = p_start                       (previous segment end)
        T = tangent                       (previous segment unit tangent)
        E = p_end                         (user click / cursor)
        N = perpendicular(T)              (side chosen by ``flip``)
        D = E - S

        R      = dot(D, D) / (2 * dot(D, N))
        Center = S + R * N

    A single circular arc from S to E around Center, radius ``|R|``.
    This is a pure closed-form solve — exact tangent at S (guaranteed
    algebraically because N is perpendicular to T, so the radius vector
    at S is perpendicular to T), exact endpoint E, and constant radius
    by construction. NO spiral, NO Newton iteration, NO clamping, NO
    fallback of any kind.

    Returns ``None`` when the geometry is degenerate — D parallel/
    anti-parallel to T (the arc solve is undefined) or a zero-length
    chord. Callers MUST leave the Z curve state unchanged when this
    happens (no partial/garbage arc is ever produced).
    """
    EPS = 1e-10
    sx, sy = p_start.x(), p_start.y()
    ex, ey = p_end.x(), p_end.y()
    tx, ty = tangent

    tlen = math.hypot(tx, ty)
    if tlen < EPS:
        return None
    tx, ty = tx / tlen, ty / tlen

    # N = perpendicular(T); flip selects which side the arc bulges to.
    nx, ny = -ty * flip, tx * flip

    dx, dy = ex - sx, ey - sy
    dd = dx * dx + dy * dy
    if dd < EPS:
        return None  # zero-length chord — nothing to draw

    dn = dx * nx + dy * ny
    denom = 2.0 * dn
    if abs(denom) < EPS:
        return None  # D parallel/anti-parallel to T — no finite circle

    R = dd / denom
    if abs(R) < EPS:
        return None

    cx = sx + R * nx
    cy = sy + R * ny
    r  = abs(R)

    a1 = math.atan2(sy - cy, sx - cx)
    a2 = math.atan2(ey - cy, ex - cx)

    # Sweep direction follows the sign of R so the arc bulges toward the
    # N side chosen above (same convention as the closed-form solve used
    # elsewhere in this module).
    if R > 0.0:
        da = (a2 - a1) % (2.0 * math.pi)
        if da > math.pi:
            da -= 2.0 * math.pi
    else:
        da = -((a1 - a2) % (2.0 * math.pi))
        if da < -math.pi:
            da += 2.0 * math.pi

    seg_count = _arc_segment_count(da, min_n)
    if seg_deg < _CURVE_MAX_SEG_DEG:
        seg_count = max(seg_count, int(
            math.ceil(abs(math.degrees(da)) / max(seg_deg, 1e-6))))
        seg_count = min(seg_count, _CURVE_MAX_SEGMENTS)
    pts = [
        QgsPointXY(
            cx + r * math.cos(a1 + da * i / seg_count),
            cy + r * math.sin(a1 + da * i / seg_count),
        )
        for i in range(seg_count + 1)
    ]
    # Force exact endpoints regardless of any trig round-off in the
    # sampling above — S and E must land exactly, every time.
    pts[0]  = p_start
    pts[-1] = p_end
    return pts


# ── Main map tool ──────────────────────────────────────────────────────────────

class AlignmentPathTool(QgsMapTool):
    """
    Interactive polyline drawing tool with vertex snapping and trace mode.

    Signals
    -------
    pathFinished(QgsGeometry)  – user finished drawing
    pathUpdated(QgsGeometry)   – emitted on each new vertex
    drawingCancelled()         – user cancelled

    Drawing-completion logic (this revision)
    ----------------------------------------
    QGIS delivers a double-click as THREE events, in this order:

        canvasReleaseEvent   (release #1 — appends the final vertex)
        canvasDoubleClickEvent (finishes the path)
        canvasReleaseEvent   (release #2 — must be swallowed)

    The logic below is built around that ordering so that:
      * a path can never finish with fewer than 3 points,
      * a slow/deliberate second click in the same spot does NOT finish
        (only a genuine fast double-click does — see the time-window guard),
      * the trailing release #2 of a double-click never leaves a dangling
        vertex or a duplicate,
      * the very first click ALWAYS starts a fresh session, even if it
        snapped to a distant vertex.
    """

    pathFinished     = pyqtSignal(object)
    pathUpdated      = pyqtSignal(object)
    drawingCancelled = pyqtSignal()
    # Keep the dock panel in lock-step when modes are changed with the
    # keyboard (T / C / Z / F) instead of the panel buttons.
    traceModeChanged        = pyqtSignal(bool)
    constructionModeChanged = pyqtSignal(str)   # "line" | "curve" | "arc"
    curveSideChanged        = pyqtSignal(str)   # "left" | "right"
    edgeSnapChanged         = pyqtSignal(bool)

    _LINE_COLOR    = PATH_MAIN
    _LINE_WIDTH    = 2
    _PREVIEW_COLOR = PREVIEW_MAIN
    _TRACE_COLOR   = TRACE_MAIN
    _SNAP_COLOR    = SNAP_VERTEX
    _EDGE_SNAP_COLOR = EDGE_SNAP
    _CURVE_COLOR   = CURVE_MAIN
    _CURVE_COLOR_Z = CURVE_MAIN_Z

    _DEFAULT_SNAP_PX = 12
    _MAX_SNAP_PX = 15

    # ── Drawing-completion tuning (CHANGED / NEW class attributes) ─────────────
    # FIX 1: double-click detection radius reduced from the old hard-coded 8 px
    #        to 5 px so two nearby-but-distinct clicks are not mistaken for a
    #        double-click.
    _DOUBLE_CLICK_PX = 5
    # v14.12.7: a click this close (pixels) to the last vertex finishes the path
    #          in "one click" finish mode.
    _FINISH_CLICK_PX = 10
    # FIX 1: the "small threshold" that prevents accidental finishes — a second
    #        click only counts as the trailing half of a double-click if it
    #        arrives within this many milliseconds of the previous click.  A
    #        slow, deliberate second click in the same spot will therefore add
    #        a vertex instead of finishing.  (Qt's default double-click interval
    #        is ~400 ms; tune here if needed.)
    _DOUBLE_CLICK_MS = 400
    # FIX 3: configurable trace-preview tolerance multiplier (was hard-coded 4).
    _TRACE_TOL_MULTIPLIER = 4

    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self._points        = []
        self._is_drawing    = False
        # FIX 3: explicit session-state flag, separate from the per-vertex
        # _is_drawing.  True between _start_drawing() and _finish()/_cancel().
        self._drawing_active = False
        self._last_click_pt = None
        # FIX 1: timestamp of the last committed click, for the double-click
        # time-window check.  0.0 means "no click yet".
        self._last_click_time = 0.0
        # Set by _finish() so the trailing release #2 of a finishing
        # double-click is swallowed instead of starting a new session.
        self._just_finished = False
        # v14.12.29: a double-click's trailing release arrives WITHOUT a new
        # canvas press (the second press becomes canvasDoubleClickEvent), so
        # only a release with no press since the finish may be swallowed.
        # Without this, a path finished with Enter / One-click / Auto left
        # the flag armed and SWALLOWED the first click of the next drawing
        # when he clicked within 0.6 s (the tool stays active between
        # drawings, so the activate() clearing never ran) - his "the first
        # vertex does not land where I clicked".
        self._press_since_finish = False
        # v14.12.4: how a path is finished.
        #   "double" - double-click (or Enter) finishes.
        #   "one"    - draw as many vertices as you like; Align (button / A) can
        #              be pressed at ANY moment while drawing (see finish_now).
        #   "auto"   - the click that completes the FIRST segment / arc / trace
        #              finishes the path (Shift keeps it open for more).
        self._finish_mode = "double"
        self._snap_pt: Optional[QgsPointXY] = None
        self._trace_mode    = False
        self._trace_path: Optional[List[QgsPointXY]] = None
        self._trace_blocked = False   # anchored on an edge but no trace -> click commits nothing
        # Local edge-graph cache for trace mode — (anchor_point, cached_bbox,
        # _TraceGraph).  Rebuilt only when the anchor changes (new committed
        # vertex) or the cursor drifts outside the cached search corridor;
        # reused as-is for every other mouse move so trace mode stays
        # responsive even on large layers.  See _get_trace_graph().
        self._trace_graph_cache = None
        # Continuity hint for the trace end projection.  Remembering where
        # the cursor projected last frame lets the tracer resist jumping to
        # a neighbouring parallel edge: a new edge only wins once it is
        # clearly closer than the edge the cursor was already following.
        self._trace_bias_point = None
        # PERF: local vertex cache for the manual snap fallback —
        # (cached_bbox, [(x, y), ...]).  Reused while the cursor stays
        # inside cached_bbox so we don't hit the data provider (shapefile/
        # GeoPackage/DB) on every single mouse-move event; only rebuilt
        # once the cursor drifts near/outside the cached area. See
        # _find_snap_point().
        self._snap_vertex_cache = None
        # ── Edge Snap Engine state ───────────────────────────────────────
        # Independent, ArcGIS-Pro-style snapping engine — ON by default.
        # Bypasses QGIS's own QgsSnappingUtils/project snapping config
        # entirely while active; see _find_snap_point_edge_engine().
        self._edge_snap_enabled = True
        # Cache of nearby edge segments — (cached_bbox, [(x1,y1,x2,y2), ...]).
        # Same padded-bbox reuse strategy as _snap_vertex_cache, kept as a
        # fully separate cache since it stores segments, not points.
        self._edge_snap_segment_cache = None
        # Undo stack — each entry is a snapshot of self._points taken
        # immediately BEFORE a click is committed.  Backspace / Ctrl+Z
        # pops the last snapshot and restores it.
        self._undo_stack: List[List[QgsPointXY]] = []
        # Redo stack (v15.5.20) - filled by Undo, emptied by any new click.
        self._redo_stack: List[List[QgsPointXY]] = []
        # Curve mode state (C key toggle — Abanoub-style tangent-arc):
        # one click per arc, tangent inherited from previous segment.
        self._curve_mode  = False
        self._arc_flip    = 1                              # F key toggles +1 / −1
        self._last_map_pt: Optional[QgsPointXY] = None     # last cursor pos, for F-key preview refresh

        # Second, independent tangent-arc curve mode (Z key toggle).  Same
        # underlying tangent-anchored-arc math as Curve mode above (this is
        # already an exact match for ArcGIS Pro's "Tangent Curve Segment"
        # tool), kept as a fully separate on/off state and rubber band so it
        # never interferes with the C-bound curve mode.  Mutually exclusive
        # with it at the keyboard-toggle level (see keyPressEvent) since only
        # one arc-drawing behaviour can drive a given click at a time.
        self._curve_mode_z = False
        self._arc_flip_z   = 1                              # F key toggles +1 / −1 while active

        # ── Drawing bands ────────────────────────────────────────────────
        # Every visible line is drawn twice: a wide, near-black halo first
        # and the saturated colour on top.  This is what keeps the active
        # path legible over satellite imagery, orthophotos and dense
        # cadastral linework.
        self._rb_halo, self._rb = line_band_pair(
            canvas, PATH_HALO, self._LINE_COLOR, 7, self._LINE_WIDTH)
        self._set_z(self._rb_halo, Z_PATH_HALO)
        self._set_z(self._rb, Z_PATH)

        # Normal preview band (last point → cursor).  Kept deliberately thin:
        # the live preview should whisper, not compete with the committed path.
        self._rb_preview_halo, self._rb_preview = line_band_pair(
            canvas, PREVIEW_HALO, self._PREVIEW_COLOR, 4, 1, dash=True)
        self._set_z(self._rb_preview_halo, Z_PREVIEW - 0.1)
        self._set_z(self._rb_preview, Z_PREVIEW)

        # Trace preview band (highlights the traced path)
        self._rb_trace_halo, self._rb_trace = line_band_pair(
            canvas, TRACE_HALO, self._TRACE_COLOR, 5, 2)
        self._set_z(self._rb_trace_halo, Z_TRACE - 0.1)
        self._set_z(self._rb_trace, Z_TRACE)

        # Curve preview bands (eased C curve and exact Z arc)
        self._rb_curve_halo, self._rb_curve = line_band_pair(
            canvas, CURVE_HALO, self._CURVE_COLOR, 4, 2, dash=True)
        self._set_z(self._rb_curve_halo, Z_PREVIEW - 0.1)
        self._set_z(self._rb_curve, Z_PREVIEW)

        self._rb_curve_z_halo, self._rb_curve_z = line_band_pair(
            canvas, CURVE_HALO, self._CURVE_COLOR_Z, 4, 2, dash=True)
        self._set_z(self._rb_curve_z_halo, Z_PREVIEW - 0.1)
        self._set_z(self._rb_curve_z, Z_PREVIEW)

        # ── Snap markers ─────────────────────────────────────────────────
        # Each marker has a white outer copy so the coloured centre stays
        # readable on both dark and light basemaps.
        self._snap_marker_halo = self._make_marker(
            QgsVertexMarker.IconType.ICON_BOX, 16, 3, SNAP_HALO, Z_MARKER - 0.1)
        self._snap_marker = self._make_marker(
            QgsVertexMarker.IconType.ICON_BOX, 10, 2, self._SNAP_COLOR, Z_MARKER)

        self._edge_snap_marker_halo = self._make_marker(
            QgsVertexMarker.IconType.ICON_X, 18, 3, SNAP_HALO, Z_MARKER - 0.1)
        self._edge_snap_marker = self._make_marker(
            QgsVertexMarker.IconType.ICON_X, 12, 2, self._EDGE_SNAP_COLOR,
            Z_MARKER)

        # Edge-snap highlight band — kept for the full-edge hover cue.
        self._edge_highlight_halo, self._edge_highlight_rb = line_band_pair(
            canvas, PATH_HALO, self._EDGE_SNAP_COLOR, 4, 2)
        self._set_z(self._edge_highlight_halo, Z_PREVIEW - 0.2)
        self._set_z(self._edge_highlight_rb, Z_PREVIEW - 0.1)

        # Trace end marker (emerald circle with a white outer ring)
        self._trace_marker_halo = self._make_marker(
            QgsVertexMarker.IconType.ICON_CIRCLE, 18, 3, SNAP_HALO,
            Z_MARKER - 0.1)
        self._trace_marker = self._make_marker(
            QgsVertexMarker.IconType.ICON_CIRCLE, 12, 2, self._TRACE_COLOR,
            Z_MARKER)

        self.setCursor(QCursor(Qt.CursorShape.CrossCursor))

        # Event filter — intercepts canvas-level key events in QGIS 4 / Qt6.
        # QGIS 4 consumes key events at the canvas before the tool's
        # keyPressEvent is called, so we install a filter (same pattern used
        # by Abanoub's ArcMapTool) to catch Backspace reliably.
        canvas.installEventFilter(self)

    # ── Visual helpers ─────────────────────────────────────────────────────────

    @staticmethod
    def _set_z(item, z):
        try:
            item.setZValue(float(z))
        except (AttributeError, TypeError, RuntimeError):
            pass

    def _make_marker(self, icon_type, size, pen_width, color, z):
        marker = QgsVertexMarker(self.canvas)
        marker.setIconType(icon_type)
        marker.setIconSize(int(size))
        marker.setPenWidth(int(pen_width))
        marker.setColor(color)
        self._set_z(marker, z)
        marker.setVisible(False)
        return marker

    @staticmethod
    def _fill_pair(halo, main, points):
        fill_line_band(halo, points)
        fill_line_band(main, points)

    @staticmethod
    def _reset_pair(halo, main):
        geom_type = QgsWkbTypes.GeometryType.LineGeometry
        halo.reset(geom_type)
        main.reset(geom_type)

    @staticmethod
    def _show_marker_pair(halo, main, point, visible=True):
        if visible and point is not None:
            halo.setCenter(point)
            main.setCenter(point)
            halo.setVisible(True)
            main.setVisible(True)
        else:
            halo.setVisible(False)
            main.setVisible(False)

    # ── Properties ────────────────────────────────────────────────────────────

    @property
    def finish_mode(self) -> str:
        return self._finish_mode

    @finish_mode.setter
    def finish_mode(self, value: str):
        self._finish_mode = value if value in ("one", "auto") else "double"

    @property
    def trace_mode(self) -> bool:
        return self._trace_mode

    @trace_mode.setter
    def trace_mode(self, value: bool):
        value = bool(value)
        changed = value != self._trace_mode
        self._trace_mode = value
        if not value:
            self._reset_pair(self._rb_trace_halo, self._rb_trace)
            self._trace_path = None
            self._trace_bias_point = None
            self._show_marker_pair(
                self._trace_marker_halo, self._trace_marker, None, False)
            self._trace_graph_cache = None   # release the cached edge graph
        if changed and value:
            self._trace_bias_point = None
        QgsMessageLog.logMessage(
            f"Trace mode: {'ON' if value else 'OFF'}",
            "AlignFeatures", Qgis.MessageLevel.Info,
        )
        if changed:
            self.traceModeChanged.emit(value)

    @property
    def edge_snap_enabled(self) -> bool:
        return self._edge_snap_enabled

    def set_edge_snap_enabled(self, enabled: bool):
        """Toggle the custom ArcGIS-Pro-style Edge Snap Engine on/off.

        ON  — snapping is done entirely by this tool's own engine: nearest
              vertex, then a real segment intersection, then the nearest
              point along any nearby edge, all computed locally and
              independently of QGIS's project snapping configuration.
        OFF — no snapping whatsoever (neither this engine nor QGIS's
              project snapping config); the raw cursor position is used.
        """
        enabled = bool(enabled)
        if enabled == self._edge_snap_enabled:
            return
        self._edge_snap_enabled = enabled
        self._edge_snap_segment_cache = None
        self._snap_vertex_cache = None
        self._reset_pair(self._edge_highlight_halo, self._edge_highlight_rb)
        self._edge_snap_marker.setVisible(False)
        self._edge_snap_marker_halo.setVisible(False)
        self._snap_marker.setVisible(False)
        self._snap_marker_halo.setVisible(False)
        QgsMessageLog.logMessage(
            f"Edge Snap Engine: {'ON' if enabled else 'OFF'}",
            "AlignFeatures", Qgis.MessageLevel.Info,
        )
        self.edgeSnapChanged.emit(enabled)

    # ── Construction / curve mode controls (panel + keyboard) ─────────────────

    @property
    def construction_mode(self) -> str:
        if self._curve_mode:
            return "curve"
        if self._curve_mode_z:
            return "arc"
        return "line"

    @property
    def curve_side(self) -> str:
        flip = self._arc_flip_z if self._curve_mode_z else self._arc_flip
        return "right" if flip < 0 else "left"

    def set_construction_mode(self, mode: str):
        """Switch between Line / Curve (C) / Arc (Z) from the panel or keys."""
        mode = str(mode).lower()
        if mode in ("z", "arc", "arc (z)"):
            mode = "arc"
        elif mode in ("c", "curve"):
            mode = "curve"
        else:
            mode = "line"

        changed = mode != self.construction_mode
        self._curve_mode = mode == "curve"
        self._curve_mode_z = mode == "arc"
        self._reset_pair(self._rb_curve_halo, self._rb_curve)
        self._reset_pair(self._rb_curve_z_halo, self._rb_curve_z)

        if self._last_map_pt is not None and self._is_drawing:
            if mode in ("curve", "arc"):
                self._render_curve_preview(self._last_map_pt, z=(mode == "arc"))

        if changed:
            QgsMessageLog.logMessage(
                f"Construction mode: {mode.upper()}",
                "AlignFeatures", Qgis.MessageLevel.Info,
            )
            self.constructionModeChanged.emit(mode)

    def set_curve_side(self, side: str):
        """Set the side the next arc bulges toward ("left" / "right")."""
        side = "right" if str(side).lower().startswith("r") else "left"
        flip = -1 if side == "right" else 1
        changed = self._arc_flip != flip or self._arc_flip_z != flip
        self._arc_flip = flip
        self._arc_flip_z = flip
        mode = self.construction_mode
        if mode in ("curve", "arc") and self._last_map_pt is not None \
                and self._is_drawing:
            self._render_curve_preview(self._last_map_pt, z=(mode == "arc"))
        if changed:
            self.curveSideChanged.emit(side)

    def flip_curve_side(self):
        mode = self.construction_mode
        if mode == "curve":
            self._arc_flip *= -1
        elif mode == "arc":
            self._arc_flip_z *= -1
        else:
            return
        if self._last_map_pt is not None and self._is_drawing:
            self._render_curve_preview(self._last_map_pt, z=(mode == "arc"))
        self.curveSideChanged.emit(self.curve_side)

    # ── Event filter (QGIS 4 / Qt6 Backspace fix) ────────────────────────────

    _HOTKEYS = (Qt.Key.Key_T, Qt.Key.Key_C, Qt.Key.Key_Z, Qt.Key.Key_F)

    def _is_active_tool(self) -> bool:
        try:
            return self.canvas.mapTool() == self
        except (TypeError, AttributeError, RuntimeError):
            return False

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        """Deliver canvas key events to this tool while it is the active tool.

        QGIS 4 / Qt6 can consume key events before keyPressEvent is called,
        so the tool listens at canvas level.  v15.5.14: the filter is
        (re)installed in activate() and removed in deactivate() - before,
        it was installed once in __init__ and removed on the first
        deactivate, so Z / C / T / F / Enter / Backspace stopped working
        after the first path or Align.  It only acts while this tool is the
        active map tool, and only consumes keys it actually handles.
        """
        try:
            if obj is self.canvas and self._is_active_tool():
                from qgis.PyQt.QtCore import QEvent
                et = event.type()
                if et == QEvent.Type.ShortcutOverride:
                    # Stop a QGIS / plugin shortcut from stealing T/C/Z/F
                    # (plain, no Ctrl/Alt) while we are drawing.
                    mods = event.modifiers()
                    blocked = (Qt.KeyboardModifier.ControlModifier
                               | Qt.KeyboardModifier.AltModifier
                               | Qt.KeyboardModifier.MetaModifier)
                    # v15.5.20: while a path has history, Ctrl+Z / Ctrl+Y
                    # (Ctrl+Shift+Z) belong to the path, not to QGIS.  With
                    # nothing to undo / redo they still reach QGIS / the
                    # panel's Align undo-redo.
                    _ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
                    _shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
                    _oth = bool(mods & (Qt.KeyboardModifier.AltModifier
                                        | Qt.KeyboardModifier.MetaModifier))
                    _k = event.key()
                    _lk = latin_key_of_event(event)
                    if _lk is not None:      # physical key (Arabic layout too)
                        _k = ord(_lk)
                    if _ctrl and not _oth:
                        if (_k == Qt.Key.Key_Z and not _shift
                                and self._undo_stack):
                            event.accept()
                            return False
                        if (((_k == Qt.Key.Key_Y and not _shift)
                             or (_k == Qt.Key.Key_Z and _shift))
                                and self._redo_stack):
                            event.accept()
                            return False
                    if _k in self._HOTKEYS and not (mods & blocked):
                        event.accept()
                    return False
                if et == QEvent.Type.KeyPress:
                    self.keyPressEvent(event)
                    if event.isAccepted():
                        return True
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            pass
        return super().eventFilter(obj, event)

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def activate(self):
        super().activate()
        # Re-install every time: deactivate() removes it (see eventFilter).
        # installEventFilter() on an already-installed filter just moves it
        # to the front, so this can never register twice.
        self.canvas.installEventFilter(self)
        self._reset()
        # A path finished with Enter (no trailing double-click release) left
        # this flag set, so the FIRST click of the next drawing was swallowed.
        self._just_finished = False
        self._finish_time = 0.0
        self._press_since_finish = False
        try:
            self.canvas.setFocus()      # Enter / Esc / T work straight away
        except (AttributeError, RuntimeError):
            pass
        self.canvas.setCursor(QCursor(Qt.CursorShape.CrossCursor))
        # FIX 4: clear, action-oriented instruction message.
        QgsMessageLog.logMessage(
            "Drawing started - click to add vertices, double-click or press "
            "Enter to finish",
            "AlignFeatures", Qgis.MessageLevel.Info,
        )
        # Keep the detailed hint as well (cancel / trace toggle).
        QgsMessageLog.logMessage(
            "Right-click or Esc = cancel.  T = toggle trace mode.",
            "AlignFeatures", Qgis.MessageLevel.Info,
        )

    def deactivate(self):
        self.canvas.removeEventFilter(self)
        self._clear_bands()
        self._snap_marker.setVisible(False)
        self._snap_marker_halo.setVisible(False)
        self._edge_snap_marker.setVisible(False)
        self._edge_snap_marker_halo.setVisible(False)
        self._trace_marker.setVisible(False)
        self._trace_marker_halo.setVisible(False)
        super().deactivate()

    # ── Snapping helpers ───────────────────────────────────────────────────────

    def _canvas_crs(self):
        try:
            return self.canvas.mapSettings().destinationCrs()
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            return None

    def _snap_tolerance_map_units(self) -> float:
        try:
            cfg = QgsProject.instance().snappingConfig()
            if cfg.enabled():
                try:
                    unit = cfg.toleranceUnit()
                except AttributeError:
                    unit = QgsTolerance_ProjectUnits
                if unit == QgsTolerance_ProjectUnits:
                    # v14.12.16: a project tolerance of "12 project units"
                    # (metres) meant 12 PIXELS to most users; as metres it
                    # pulled the first vertex to a vertex up to 12 m away.
                    # Never reach further than _MAX_SNAP_PX on screen.
                    try:
                        cap = self._MAX_SNAP_PX * self.canvas.mapUnitsPerPixel()
                        return min(cfg.tolerance(), cap)
                    except (TypeError, AttributeError, ValueError,
                            RuntimeError):
                        return cfg.tolerance()
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            pass
        try:
            return self._DEFAULT_SNAP_PX * self.canvas.mapUnitsPerPixel()
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            return self._DEFAULT_SNAP_PX

    def _get_cached_snap_vertices(self, map_pt: QgsPointXY, tol: float):
        """Return (x, y) vertices near map_pt, from cache when possible.

        The cache covers a padded area (several times `tol`) around the
        point it was built for. As long as the cursor stays inside that
        padded area we skip re-querying every visible layer's data
        provider — which is what made the fallback path expensive on
        large local layers. Invalidated on layer add/remove/edit by
        simply going stale once the cursor leaves the cached area (cheap
        and self-correcting; edits mid-drag are rare enough not to need
        explicit signal wiring here).
        """
        cache = self._snap_vertex_cache
        if cache is not None:
            cached_bbox, cached_vertices = cache
            if cached_bbox.contains(map_pt):
                return cached_vertices

        pad = max(tol * 4.0, tol + 1e-6)
        search_geom = QgsGeometry.fromPointXY(map_pt).buffer(pad, 4)
        search_rect = search_geom.boundingBox()

        vertices = []
        for layer in self._visible_layers():
            try:
                for geom in _canvas_geometries(
                        layer, search_rect, self._canvas_crs()):
                    for v in geom.vertices():
                        vertices.append((v.x(), v.y()))
            except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
                continue

        self._snap_vertex_cache = (search_rect, vertices)
        return vertices

    # ── Edge Snap Engine (ArcGIS Pro-style) ──────────────────────────────────

    def _iter_point_sequences(self, geom: QgsGeometry):
        """Yield ordered [QgsPointXY, ...] sequences from `geom` — one per
        line part, or one per polygon ring (rings already closed by QGIS).
        Consecutive points in a yielded sequence are exactly the segments
        the Edge Snap Engine should test — using explicit parts/rings here
        (rather than a flat geom.vertices() walk) avoids ever joining the
        last vertex of one part/ring to the first vertex of the next.
        """
        if geom is None or geom.isEmpty():
            return
        try:
            gt = QgsWkbTypes.geometryType(geom.wkbType())
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            return
        try:
            if gt == QgsWkbTypes.GeometryType.LineGeometry:
                if geom.isMultipart():
                    for part in geom.asMultiPolyline():
                        if len(part) >= 2:
                            yield part
                else:
                    part = geom.asPolyline()
                    if len(part) >= 2:
                        yield part
            elif gt == QgsWkbTypes.GeometryType.PolygonGeometry:
                if geom.isMultipart():
                    for poly in geom.asMultiPolygon():
                        for ring in poly:
                            if len(ring) >= 2:
                                yield ring
                else:
                    for ring in geom.asPolygon():
                        if len(ring) >= 2:
                            yield ring
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            return

    def _get_cached_snap_segments(self, map_pt: QgsPointXY, tol: float):
        """Return [(x1, y1, x2, y2), ...] edge segments near map_pt, from
        cache when possible. Mirrors _get_cached_snap_vertices()'s padded-
        bbox reuse strategy so the Edge Snap Engine stays responsive on
        large/local layers.
        """
        cache = self._edge_snap_segment_cache
        if cache is not None:
            cached_bbox, cached_segments = cache
            if cached_bbox.contains(map_pt):
                return cached_segments

        pad = max(tol * 4.0, tol + 1e-6)
        search_geom = QgsGeometry.fromPointXY(map_pt).buffer(pad, 4)
        search_rect = search_geom.boundingBox()

        segments = []
        for layer in self._visible_layers():
            try:
                for geom in _canvas_geometries(
                        layer, search_rect, self._canvas_crs()):
                    for seq in self._iter_point_sequences(geom):
                        for i in range(len(seq) - 1):
                            p1, p2 = seq[i], seq[i + 1]
                            segments.append((p1.x(), p1.y(), p2.x(), p2.y()))
            except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
                continue

        self._edge_snap_segment_cache = (search_rect, segments)
        return segments

    @staticmethod
    def _closest_point_on_segment(px, py, x1, y1, x2, y2):
        """Perpendicular-projection of (px, py) onto segment (x1,y1)-(x2,y2),
        clamped to the segment. Returns (cx, cy, distance).
        """
        dx, dy = x2 - x1, y2 - y1
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq < 1e-12:
            return x1, y1, math.hypot(px - x1, py - y1)
        t = ((px - x1) * dx + (py - y1) * dy) / seg_len_sq
        t = max(0.0, min(1.0, t))
        cx, cy = x1 + t * dx, y1 + t * dy
        return cx, cy, math.hypot(px - cx, py - cy)

    @staticmethod
    def _segment_intersection(ax, ay, bx, by, cx, cy, dx, dy):
        """Intersection point of segments AB and CD, or None.

        Used by the Edge Snap Engine so two crossing boundaries can be
        snapped exactly — a junction is a far more useful digitising target
        than an arbitrary point a few millimetres along either line.
        """
        rx, ry = bx - ax, by - ay
        sx, sy = dx - cx, dy - cy
        denom = rx * sy - ry * sx
        if abs(denom) < 1e-14:
            return None
        qx, qy = cx - ax, cy - ay
        t = (qx * sy - qy * sx) / denom
        u = (qx * ry - qy * rx) / denom
        if -1e-9 <= t <= 1.0 + 1e-9 and -1e-9 <= u <= 1.0 + 1e-9:
            return (ax + t * rx, ay + t * ry)
        return None


    # Edge-interior snap uses a tighter radius than vertex snap, so you
    # have to be genuinely close to a line before it offers to grab a
    # mid-edge point — it won't reach out and pull you in from as far
    # away as a vertex would. Keeps vertex snapping generous while
    # keeping edge snapping deliberate.
    _EDGE_INTERIOR_TOL_FACTOR = 0.5
    _INTERSECTION_TOL_FACTOR = 0.85
    _MAX_INTERSECTION_SEGMENTS = 96

    def _find_snap_point_edge_engine(self, map_pt: QgsPointXY):
        """The Edge Snap Engine's own snap lookup — independent of QGIS's
        project snapping configuration.

        Priority (ArcGIS Pro order):
          1. A vertex within the full tolerance always wins.
          2. A true crossing of two nearby edges (junction snap) within a
             slightly tighter radius.
          3. Otherwise, the nearest point anywhere along a nearby edge —
             but only within a tighter radius (half the vertex
             tolerance), so it takes deliberate proximity to the line
             to grab a mid-edge point instead of it reaching out and
             pulling the cursor in from far away.
          4. Outside both radii, nothing snaps — the cursor stays
             exactly where you place it.

        Returns (snapped_point_or_None, edge_segment_or_None). edge_segment
        is a (QgsPointXY, QgsPointXY) pair for highlighting the matched
        edge, and is None when the snap hit a vertex instead.
        """
        tol = self._snap_tolerance_map_units()
        mx, my = map_pt.x(), map_pt.y()

        vertices = self._get_cached_snap_vertices(map_pt, tol)
        best_d, best_pt = float("inf"), None
        for (vx, vy) in vertices:
            d = math.hypot(mx - vx, my - vy)
            if d < best_d and d <= tol:
                best_d, best_pt = d, QgsPointXY(vx, vy)
        if best_pt is not None:
            return best_pt, None

        edge_tol = tol * self._EDGE_INTERIOR_TOL_FACTOR
        int_tol = tol * self._INTERSECTION_TOL_FACTOR
        segments = self._get_cached_snap_segments(map_pt, tol)

        # ── Junction snap: intersect nearby crossing segments ──────────
        # Only segments whose bbox is near the cursor take part, so this
        # stays a small pairwise test even on very dense layers.
        near = []
        for seg in segments:
            x1, y1, x2, y2 = seg
            if (min(x1, x2) - int_tol <= mx <= max(x1, x2) + int_tol and
                    min(y1, y2) - int_tol <= my <= max(y1, y2) + int_tol):
                near.append(seg)
                if len(near) >= self._MAX_INTERSECTION_SEGMENTS:
                    break
        best_int_d, best_int = float("inf"), None
        best_int_seg = None
        for i in range(len(near)):
            x1, y1, x2, y2 = near[i]
            for j in range(i + 1, len(near)):
                x3, y3, x4, y4 = near[j]
                hit = self._segment_intersection(x1, y1, x2, y2, x3, y3, x4, y4)
                if hit is None:
                    continue
                d = math.hypot(mx - hit[0], my - hit[1])
                if d < best_int_d and d <= int_tol:
                    best_int_d = d
                    best_int = QgsPointXY(hit[0], hit[1])
                    best_int_seg = (QgsPointXY(x3, y3), QgsPointXY(x4, y4))
        if best_int is not None:
            return best_int, best_int_seg

        # ── Nearest point along a single edge ──────────────────────────
        best_d, best_pt, best_seg = float("inf"), None, None
        for (x1, y1, x2, y2) in segments:
            cx, cy, d = self._closest_point_on_segment(mx, my, x1, y1, x2, y2)
            if d < best_d and d <= edge_tol:
                best_d = d
                best_pt = QgsPointXY(cx, cy)
                best_seg = (QgsPointXY(x1, y1), QgsPointXY(x2, y2))
        if best_pt is not None:
            return best_pt, best_seg
        return None, None

    def _update_snap(self, map_pt: QgsPointXY):
        if not self._edge_snap_enabled:
            # Engine OFF — NO snapping at all: neither this tool's engine
            # nor QGIS's project snapping config / QgsSnappingUtils.
            # The cursor position is used exactly as-is.
            self._snap_pt = None
            self._reset_pair(self._edge_highlight_halo, self._edge_highlight_rb)
            self._edge_snap_marker.setVisible(False)
            self._edge_snap_marker_halo.setVisible(False)
            self._snap_marker.setVisible(False)
            self._snap_marker_halo.setVisible(False)
            return

        snap, edge_seg = self._find_snap_point_edge_engine(map_pt)
        self._snap_pt = snap

        if snap is None:
            self._reset_pair(self._edge_highlight_halo, self._edge_highlight_rb)
            self._edge_snap_marker.setVisible(False)
            self._edge_snap_marker_halo.setVisible(False)
            self._snap_marker.setVisible(False)
            self._snap_marker_halo.setVisible(False)
            return

        self._reset_pair(self._edge_highlight_halo, self._edge_highlight_rb)
        if edge_seg is not None:
            # Snapped onto an edge or junction — green X with white halo.
            self._snap_marker.setVisible(False)
            self._snap_marker_halo.setVisible(False)
            self._show_marker_pair(
                self._edge_snap_marker_halo, self._edge_snap_marker, snap, True)
        else:
            # Snapped onto a vertex — orange box with white halo.
            self._edge_snap_marker.setVisible(False)
            self._edge_snap_marker_halo.setVisible(False)
            self._show_marker_pair(
                self._snap_marker_halo, self._snap_marker, snap, True)

    def _visible_layers(self):
        """Line/polygon vector layers that are actually visible right now —
        checked against the layer-tree visibility checkbox and, where
        available, the layer's scale-based-visibility range at the canvas'
        current scale.  Trace mode should only ever pick up geometry the
        user can actually see, per requirement #1.
        """
        try:
            root = QgsProject.instance().layerTreeRoot()
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            root = None
        try:
            canvas_scale = self.canvas.scale()
        except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
            canvas_scale = None

        out = []
        for lyr in QgsProject.instance().mapLayers().values():
            if not hasattr(lyr, "getFeatures"):
                continue
            try:
                wkb = lyr.wkbType()
                if wkb in (QgsWkbTypes.Type.NoGeometry, QgsWkbTypes.Type.Unknown):
                    continue
                geom_type = QgsWkbTypes.geometryType(wkb)
                if geom_type not in (
                    QgsWkbTypes.GeometryType.LineGeometry,
                    QgsWkbTypes.GeometryType.PolygonGeometry,
                ):
                    continue
            except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
                continue

            if root is not None:
                try:
                    node = root.findLayer(lyr.id())
                    if node is not None and not node.isVisible():
                        continue
                except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
                    pass

            if canvas_scale is not None:
                try:
                    if not lyr.isInScaleRange(canvas_scale):
                        continue
                except (TypeError, AttributeError, ValueError, KeyError, RuntimeError):
                    pass

            out.append(lyr)
        return out

    # ── Curve mode helpers ─────────────────────────────────────────────────────

    def _incoming_tangent(self) -> Optional[Tuple[float, float]]:
        """Unit-vector tangent at the last committed vertex, derived from
        the direction of the previous segment.  Returns ``None`` when the
        path has fewer than two vertices.

        Because arc segments are stored as densified vertices, the last
        two points of an arc record give the arc's exit tangent
        naturally — so the same calculation works whether the previous
        segment was a straight line or a curve.
        """
        if len(self._points) < 2:
            return None
        prev = self._points[-2]
        here = self._points[-1]
        dx = here.x() - prev.x()
        dy = here.y() - prev.y()
        L  = math.hypot(dx, dy)
        if L < 1e-9:
            return None
        return (dx / L, dy / L)

    def _render_curve_preview(self, cursor_pt: QgsPointXY, *, z: bool = False) -> None:
        """Draw the live tangent-arc preview into the curve rubber bands.

        ``z=True`` targets the exact-arc mode (its own rubber bands and
        arc-flip state) instead of the eased Curve mode — the two never
        write into each other's preview.

        The preview uses the SAME uniformly sampled vertex list the click
        will commit, so what the user sees while dragging is exactly what
        lands in the path — with no thinning pass, which would otherwise
        put visible corners back into the curve.
        """
        if z:
            halo, main = self._rb_curve_z_halo, self._rb_curve_z
        else:
            halo, main = self._rb_curve_halo, self._rb_curve
        arc_flip = self._arc_flip_z if z else self._arc_flip

        if z:
            if not self._points:
                self._reset_pair(halo, main)
                return
            tangent = self._incoming_tangent()
            if tangent is None:
                # No tangent yet → straight preview seeds the first arc.
                self._fill_pair(halo, main, [self._points[-1], cursor_pt])
                return
            pts = _true_tangent_arc_points(
                self._points[-1], tangent, cursor_pt, flip=arc_flip)
            if pts is None:
                # Invalid geometry → leave the preview unchanged.
                return
            self._fill_pair(halo, main, pts)
            return

        self._reset_pair(halo, main)
        if not self._points:
            return
        tangent = self._incoming_tangent()
        if tangent is not None:
            pts = _arc_points(
                self._points[-1], tangent, cursor_pt, flip=arc_flip)
            self._fill_pair(halo, main, pts)
        else:
            # No tangent yet → straight-line preview (first curve click
            # always lays down a line to seed the tangent).
            self._fill_pair(halo, main, [self._points[-1], cursor_pt])

    # ── Trace mode ─────────────────────────────────────────────────────────────

    def _get_trace_graph(self, anchor: QgsPointXY, cursor: QgsPointXY, tol: float,
                         force_rebuild: bool = False):
        """Return a local edge graph covering `anchor`..`cursor`, rebuilding
        it only when necessary — this is what keeps trace mode responsive
        on large layers: most mouse moves reuse the existing graph instead
        of re-querying every visible layer.

        The cache is reused while the anchor is unchanged and the cursor
        stays inside the padded corridor the graph was built for.  This is
        deliberately more generous than requiring the whole anchor→cursor
        corridor to fit inside the old bbox (the old test rebuilt on almost
        every move, which caused visible hesitation).  If a reused graph
        cannot connect the cursor, the caller rebuilds once and retries.
        """
        radius = max(tol, 1e-9)

        cache = self._trace_graph_cache
        if cache is not None and not force_rebuild:
            cached_anchor, cached_bbox, cached_graph = cache
            if (_dist(cached_anchor, anchor) < 1e-9
                    and cached_bbox.contains(cursor)):
                return cached_graph, True

        # (Re)build with generous padding so ordinary cursor movement/
        # jitter doesn't thrash the cache with constant rebuilds.
        # Padded by a quarter of the drag length as well, so an edge that
        # bows away from the straight anchor->cursor line (a curve, the far
        # side of a ring) is still fully inside the graph and the locked
        # trace can follow it all the way.
        pad_radius = radius * 2.5 + 0.25 * _dist(anchor, cursor)
        build_corridor = QgsGeometry.fromRect(QgsRectangle(
            min(anchor.x(), cursor.x()) - pad_radius,
            min(anchor.y(), cursor.y()) - pad_radius,
            max(anchor.x(), cursor.x()) + pad_radius,
            max(anchor.y(), cursor.y()) + pad_radius))
        # Merge near-coincident vertices from adjacent features, but never
        # by more than a tiny fraction of the search radius.
        precision = max(1e-6, radius * 1e-4)
        graph = _build_trace_graph(
            self._visible_layers(), build_corridor, precision=precision,
            node_tol=max(precision * 10.0, radius * 0.08),
            dest_crs=self._canvas_crs())
        self._trace_graph_cache = (anchor, build_corridor.boundingBox(), graph)
        return graph, False

    def _update_trace_preview(self, map_pt: QgsPointXY):
        """Compute and display the trace path from the last committed point
        to the cursor using the local edge graph.

        Stability rules added in v15.5:
          * the cursor-side projection is biased toward last frame's
            projection (hysteresis against hopping to a parallel edge);
          * a cursor far from every traced edge falls back rather than
            snapping onto a distant neighbour;
          * if a cached graph cannot connect the cursor, one forced rebuild
            is attempted before giving up;
          * when a transient miss occurs, the last valid trace is kept on
            screen instead of flickering to a straight line.
        """
        if not self._points:
            self._reset_pair(self._rb_trace_halo, self._rb_trace)
            self._show_marker_pair(
                self._trace_marker_halo, self._trace_marker, None, False)
            self._trace_path = None
            self._trace_bias_point = None
            return

        tol = self._snap_tolerance_map_units() * self._TRACE_TOL_MULTIPLIER

        # The trace END is the SNAPPED cursor whenever a snap is active, so
        # it finishes exactly on the vertex / edge point the snap marker
        # shows and the next segment starts from that very point (it used to
        # use the raw mouse position, which is why a new stroke did not begin
        # where you had snapped).  Without a snap the raw cursor is used and
        # is projected onto the edge continuously.
        cursor_pt = self._snap_pt if self._snap_pt is not None else map_pt
        anchor = self._points[-1]

        # EDGE LOCK is always on: the trace stays on the edge being walked.
        graph, reused = self._get_trace_graph(anchor, cursor_pt, tol)
        trace = _trace_path_from_graph(
            graph, anchor, cursor_pt, tol,
            prev_tangent=self._incoming_tangent(),
            bias_point=self._trace_bias_point,
        )
        if not trace and reused:
            # The cached corridor may not contain the cursor's edge any
            # more — rebuild once against the current cursor and retry.
            graph, _ = self._get_trace_graph(
                anchor, cursor_pt, tol, force_rebuild=True)
            trace = _trace_path_from_graph(
                graph, anchor, cursor_pt, tol,
                prev_tangent=self._incoming_tangent(),
                bias_point=self._trace_bias_point,
            )

        self._trace_blocked = False
        if trace and len(trace) >= 2:
            # A real edge-following trace was found.
            self._trace_path = trace
            self._trace_bias_point = trace[-1]
            self._fill_pair(self._rb_trace_halo, self._rb_trace, trace)
            self._show_marker_pair(
                self._trace_marker_halo, self._trace_marker, trace[-1], True)
            return

        # A transient miss: keep the last valid trace visible while the
        # cursor is still near its end, so following an edge never blinks.
        prev = self._trace_path
        if (prev and len(prev) >= 2 and self._trace_bias_point is not None
                and _dist(cursor_pt, prev[-1]) <= tol * 1.5):
            return

        if trace is not None:
            # Anchored ON an edge but no trace this frame ([]): the lock
            # holds -- never fall back to a straight line off the edge.
            # Keep the last valid trace on screen if there is one; a click
            # in this state commits nothing.
            self._trace_blocked = True
            if not (self._trace_path and len(self._trace_path) >= 2):
                self._reset_pair(self._rb_trace_halo, self._rb_trace)
                self._show_marker_pair(
                    self._trace_marker_halo, self._trace_marker, None, False)
                self._trace_path = None
            return

        # The anchor is not on any traceable edge, so there is nothing to
        # lock to.  Fall back to a straight line from the last committed
        # vertex to the cursor.
        self._reset_pair(self._rb_trace_halo, self._rb_trace)
        self._show_marker_pair(
            self._trace_marker_halo, self._trace_marker, None, False)
        self._trace_bias_point = None
        fallback = [anchor, cursor_pt]
        if _dist(fallback[0], fallback[1]) > 1e-9:
            self._trace_path = fallback
            self._fill_pair(self._rb_trace_halo, self._rb_trace, fallback)
        else:
            self._trace_path = None

    # ── Canvas events ──────────────────────────────────────────────────────────

    def canvasMoveEvent(self, event):
        # PERF FIX: high-poll-rate mice/trackpads can fire many move events
        # per rendered frame. Skip re-running snap/trace work for sub-pixel
        # jitter — it's invisible to the user but was previously re-doing
        # the full snap lookup (and, in trace mode, the trace preview)
        # every single time, compounding the lag from _find_snap_point.
        pos = event.pos()
        last_pos = getattr(self, "_last_move_px", None)
        if last_pos is not None and (pos - last_pos).manhattanLength() < 1:
            return
        self._last_move_px = pos

        map_pt = QgsPointXY(event.mapPoint())
        self._update_snap(map_pt)

        if not self._is_drawing or not self._points:
            return

        cursor_pt = self._snap_pt if self._snap_pt is not None else map_pt
        self._last_map_pt = cursor_pt   # remember for F-key preview refresh

        if self._trace_mode:
            self._update_trace_preview(map_pt)
            # Hide normal/curve preview while trace is active
            self._reset_pair(self._rb_preview_halo, self._rb_preview)
            self._reset_pair(self._rb_curve_halo, self._rb_curve)
            self._reset_pair(self._rb_curve_z_halo, self._rb_curve_z)
        elif self._curve_mode and self._is_drawing:
            self._reset_pair(self._rb_trace_halo, self._rb_trace)
            self._show_marker_pair(
                self._trace_marker_halo, self._trace_marker, None, False)
            self._reset_pair(self._rb_preview_halo, self._rb_preview)
            self._reset_pair(self._rb_curve_z_halo, self._rb_curve_z)
            self._render_curve_preview(cursor_pt)
        elif self._curve_mode_z and self._is_drawing:
            self._reset_pair(self._rb_trace_halo, self._rb_trace)
            self._show_marker_pair(
                self._trace_marker_halo, self._trace_marker, None, False)
            self._reset_pair(self._rb_preview_halo, self._rb_preview)
            self._reset_pair(self._rb_curve_halo, self._rb_curve)
            self._render_curve_preview(cursor_pt, z=True)
        else:
            self._reset_pair(self._rb_trace_halo, self._rb_trace)
            self._show_marker_pair(
                self._trace_marker_halo, self._trace_marker, None, False)
            self._reset_pair(self._rb_curve_halo, self._rb_curve)
            self._reset_pair(self._rb_curve_z_halo, self._rb_curve_z)
            self._fill_pair(
                self._rb_preview_halo, self._rb_preview,
                [self._points[-1], cursor_pt])

    _CLICK_SLOP_PX = 5

    def canvasPressEvent(self, event):
        """v14.12.16: remember WHERE the button went down.  The vertex is
        committed on release; if the pointer slid a few pixels in between
        (trackpad / touch / a slightly shaky click), the vertex used to land
        at the release point, i.e. not where the user clicked."""
        try:
            if event.button() == Qt.MouseButton.LeftButton:
                self._press_info = (QgsPointXY(event.mapPoint()), event.pos())
                self._press_since_finish = True   # a real new click gesture
            else:
                self._press_info = None
        except (AttributeError, TypeError, RuntimeError):
            self._press_info = None

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self._cancel()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return

        # FIX 1: swallow the trailing release (#2) of a double-click that has
        # just finished the path via canvasDoubleClickEvent.  Without this the
        # second release would be seen as a brand-new first click and leave a
        # dangling vertex.
        if self._just_finished:
            self._just_finished = False
            # Only the release that belongs to the finishing double-click
            # (it arrives within a fraction of a second, with no new press
            # since the finish) is swallowed.
            if not self._press_since_finish and \
                    (time.monotonic() - getattr(self, "_finish_time", 0.0)) < 0.6:
                return

        map_pt = QgsPointXY(event.mapPoint())
        press = getattr(self, "_press_info", None)
        self._press_info = None
        if press is not None:
            try:
                if (event.pos() - press[1]).manhattanLength() <= \
                        self._CLICK_SLOP_PX:
                    map_pt = press[0]       # the click is where it went down
            except (AttributeError, TypeError, RuntimeError):
                pass
        # Re-snap at the exact click position: the stored snap comes from the
        # last mouse-move, which can be stale (sub-pixel moves are skipped,
        # the canvas may have panned) -- the click must use the snap that is
        # under the cursor NOW.
        self._update_snap(map_pt)
        pt = self._snap_pt if self._snap_pt is not None else map_pt

        now = time.monotonic()

        # FIX 6: the very first click ALWAYS starts a fresh drawing session and
        # is always registered — even if it snapped to a distant vertex.  We
        # bypass the double-click guard entirely here because there is nothing
        # to finish yet, and any stale click-tracking state from a previous
        # session must never swallow the first click.
        if not self._points:
            self._start_drawing()
            self._push_undo()  # snapshot before first click
            self._points.append(pt)
            self._last_click_pt   = pt
            self._last_click_time = now
            self._is_drawing      = True
            self._rebuild_rb()
            return

        # FIX 1: double-click detection.  This release is treated as the
        # trailing half of a double-click ONLY when it is BOTH
        #   (a) within _DOUBLE_CLICK_PX pixels of the previous click  (was 8 px),
        #   (b) within the _DOUBLE_CLICK_MS time window of it (the threshold
        #       that stops a slow deliberate second click from finishing).
        # When that pattern is detected we FINISH only if there are already at
        # least 3 points (FIX 1); otherwise we simply swallow the release so it
        # cannot append a duplicate vertex.  (canvasDoubleClickEvent normally
        # performs the finish first; this branch is a platform-safe fallback
        # plus the duplicate guard for the < 3 case.)
        if self._last_click_pt is not None:
            canvas_last = self.toCanvasCoordinates(self._last_click_pt)
            dist_px     = (canvas_last - event.pos()).manhattanLength()
            within_time = (now - self._last_click_time) <= (self._DOUBLE_CLICK_MS / 1000.0)
            if dist_px < self._DOUBLE_CLICK_PX and within_time:
                if len(self._points) >= 3:
                    self._finish()
                return

        # Normal single click — record tracking state, then commit.
        self._last_click_pt   = pt
        self._last_click_time = now

        if self._trace_mode and len(self._points) >= 1:
            # Recompute the trace at the exact click position (the stored
            # one comes from the last mouse-move and may be stale).
            self._update_trace_preview(map_pt)
            if self._trace_blocked:
                # Anchored on an edge but no trace: commit nothing rather
                # than a straight segment off the edge.
                return
        if self._trace_mode and self._trace_path and len(self._points) >= 1:
            # Commit all trace points at once (skip first — already committed)
            self._push_undo()   # snapshot before trace commit
            for trace_pt in self._trace_path[1:]:
                self._points.append(trace_pt)
            self._trace_path = None
            self._trace_bias_point = None
            self._reset_pair(self._rb_trace_halo, self._rb_trace)
            self._show_marker_pair(
                self._trace_marker_halo, self._trace_marker, None, False)
        elif self._curve_mode and self._is_drawing and self._points:
            # Abanoub-style: one click per arc.  Tangent comes from the
            # exit direction of the previous segment.  If there's no
            # tangent yet (only one vertex committed) just lay down a
            # straight segment — same as line mode for that single click,
            # which gives us the seed direction for the NEXT arc.
            self._push_undo()   # snapshot before arc commit
            tangent = self._incoming_tangent()
            if tangent is not None:
                arc_pts = _arc_points(
                    self._points[-1], tangent, pt,
                    flip=self._arc_flip,
                )
                for arc_pt in arc_pts[1:]:   # skip first — already in _points
                    self._points.append(arc_pt)
            else:
                # No tangent yet → straight click, builds the seed
                # direction for subsequent arcs.
                self._points.append(pt)
            self._reset_pair(self._rb_curve_halo, self._rb_curve)
        elif self._curve_mode_z and self._is_drawing and self._points:
            # Z curve commit: TRUE tangent circular arc only, generated by
            # the exact same closed-form solve as the live preview
            # (_true_tangent_arc_points) — Preview = Commit, bit for bit.
            # No spiral, no Newton, no fallback to the C arc generator.
            # Invalid geometry leaves the Z curve state completely
            # unchanged: the click is dropped, nothing is appended.
            tangent = self._incoming_tangent()
            if tangent is not None:
                arc_pts = _true_tangent_arc_points(
                    self._points[-1], tangent, pt, flip=self._arc_flip_z,
                )
                if arc_pts is None:
                    # Invalid geometry → leave Z unchanged; drop this click.
                    return
                self._push_undo()   # snapshot before arc commit
                for arc_pt in arc_pts[1:]:   # skip first — already in _points
                    self._points.append(arc_pt)
            else:
                # No tangent yet → straight click, builds the seed
                # direction for subsequent arcs.
                self._push_undo()
                self._points.append(pt)
            self._reset_pair(self._rb_curve_z_halo, self._rb_curve_z)
        else:
            self._push_undo()   # snapshot before normal click
            self._points.append(pt)

        self._is_drawing     = True
        self._drawing_active = True
        self._rebuild_rb()
        if len(self._points) >= 2:
            self.pathUpdated.emit(QgsGeometry.fromPolylineXY(self._points))
            # "auto" finish: the click that completes the first segment (a
            # straight line, one C / Z arc or one traced run) ends the path.
            # Shift keeps it open for more vertices.
            if self._finish_mode == "auto":
                try:
                    keep_open = bool(event.modifiers()
                                     & Qt.KeyboardModifier.ShiftModifier)
                except (AttributeError, TypeError):
                    keep_open = False
                if not keep_open:
                    self._finish()

    def canvasDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return

        # FIX 2: never finish with fewer than 3 points.  (The count here
        # includes the final vertex that release #1 of this double-click just
        # appended, so >= 3 means at least two deliberate vertices plus the
        # closing click.)
        if len(self._points) < 3:
            return

        # Remove the duplicate vertex that release #1 appended if it coincides
        # with the previous vertex (i.e. the user double-clicked on an existing
        # point rather than at a new location).
        if len(self._points) >= 2:
            last = self._points[-1]
            prev = self._points[-2]
            if (abs(last.x() - prev.x()) < 1e-10 and
                    abs(last.y() - prev.y()) < 1e-10):
                self._points.pop()

        self._finish()

    def keyPressEvent(self, event):
        # v14.12.29: resolve the PHYSICAL key first, so T / C / Z / F (and
        # Ctrl+Z / Ctrl+Y) fire with the keyboard in Arabic too, where Qt
        # reports the Arabic character of that key position instead.
        key = event.key()
        _latin = latin_key_of_event(event)
        if _latin is not None:
            key = ord(_latin)
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        other = bool(mods & (Qt.KeyboardModifier.AltModifier
                             | Qt.KeyboardModifier.MetaModifier))

        if key in (Qt.Key.Key_Escape, Qt.Key.Key_Delete):
            self._cancel()
            event.accept()
        elif ctrl and not other and (
                (key == Qt.Key.Key_Y and not shift)
                or (key == Qt.Key.Key_Z and shift)):
            # Redo (Ctrl+Y / Ctrl+Shift+Z): put back the point Undo removed.
            if self._redo_stack:
                self._undo_stack.append(list(self._points))
                self._points = self._redo_stack.pop()
                self._rebuild_rb()
                self._is_drawing = bool(self._points)
                self._drawing_active = bool(self._points)
                self._emit_path_if_ready()
                QgsMessageLog.logMessage(
                    f"Redo — {len(self._points)} point(s).",
                    "AlignFeatures", Qgis.MessageLevel.Info,
                )
                event.accept()
            else:
                event.ignore()      # let the panel / QGIS redo the Align
        elif key == Qt.Key.Key_Backspace or (
                key == Qt.Key.Key_Z and ctrl and not shift):
            # Undo last committed click: each click pushes a snapshot of
            # _points onto _undo_stack, popping restores it.  The state
            # undone is kept on _redo_stack so Ctrl+Y can bring it back.
            if self._undo_stack:
                self._redo_stack.append(list(self._points))
                self._points = self._undo_stack.pop()
                self._rebuild_rb()
                self._is_drawing = bool(self._points)
                self._emit_path_if_ready()
                QgsMessageLog.logMessage(
                    f"Undo — {len(self._points)} point(s) remaining.",
                    "AlignFeatures", Qgis.MessageLevel.Info,
                )
                event.accept()
            else:
                event.ignore()      # let QGIS do its own Ctrl+Z
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            # Enter is an explicit, unambiguous finish - 2 points is enough.
            if len(self._points) >= 2:
                self._finish()
                event.accept()
            else:
                event.ignore()
        elif key in self._HOTKEYS and not ctrl and not other:
            if not event.isAutoRepeat():
                if key == Qt.Key.Key_T:
                    self.trace_mode = not self._trace_mode
                elif key == Qt.Key.Key_C:
                    self.set_construction_mode(
                        "line" if self._curve_mode else "curve")
                elif key == Qt.Key.Key_Z:
                    # Z = exact tangent Arc mode (toggle)
                    self.set_construction_mode(
                        "line" if self._curve_mode_z else "arc")
                elif key == Qt.Key.Key_F:
                    if self._curve_mode or self._curve_mode_z:
                        self.flip_curve_side()
            event.accept()
        else:
            event.ignore()

    def _push_undo(self):
        """Snapshot the points before a click; a new click voids Redo."""
        self._undo_stack.append(list(self._points))
        self._redo_stack = []

    def point_count(self) -> int:
        """Vertices committed so far in the path being drawn."""
        return len(self._points)

    def finish_now(self) -> bool:
        """Finish the path being drawn right now (used when Align is pressed
        in the middle of drawing).  True when a path was finished."""
        if len(self._points) >= 2:
            self._finish()
            return True
        return False

    def _emit_path_if_ready(self):
        """Refresh the dock's corridor preview after Undo / Redo."""
        if len(self._points) >= 2:
            self.pathUpdated.emit(QgsGeometry.fromPolylineXY(self._points))

    # ── Internal helpers ───────────────────────────────────────────────────────

    def _start_drawing(self):
        """FIX 5: Establish a clean slate at the start of every drawing session.

        Called automatically on the first click so that no stale points, rubber
        bands, trace path, or click-tracking state from a previous (finished or
        cancelled) session can leak into the new path.  This makes each drawing
        session fully independent and is what guarantees the first click always
        behaves predictably.
        """
        self._clear_bands()
        self._points          = []
        self._undo_stack      = []   # clear undo history for the new session
        self._redo_stack      = []
        self._trace_path       = None
        self._trace_bias_point = None
        self._trace_graph_cache = None   # stale from any previous session
        self._snap_vertex_cache = None   # stale from any previous session
        # v14.12.31: clear the EDGE segment cache too.  Only the vertex
        # cache was cleared here, so a new drawing session started while
        # the cursor was still inside the old padded bbox kept snapping
        # to the PREVIOUS session's edges - stale geometry after an Align
        # changed the layer.  That made Edge Snap follow old (pre-align)
        # edges: "it works when it feels like it".  (_reset() already
        # clears both; _start_drawing() must as well.)
        self._edge_snap_segment_cache = None
        self._last_click_pt   = None
        self._last_click_time = 0.0
        self._snap_pt         = None
        self._just_finished   = False
        self._is_drawing      = True
        self._drawing_active  = True
        self._last_map_pt     = None
        QgsMessageLog.logMessage(
            "Drawing session started.", "AlignFeatures", Qgis.MessageLevel.Info,
        )

    def _rebuild_rb(self):
        self._set_z(self._rb_halo, Z_PATH_HALO)
        self._set_z(self._rb, Z_PATH)
        self._fill_pair(self._rb_halo, self._rb, self._points)

    def _finish(self):
        if len(self._points) < 2:
            QgsMessageLog.logMessage(
                "Need at least 2 points.", "AlignFeatures", Qgis.MessageLevel.Warning
            )
            return
        geom   = QgsGeometry.fromPolylineXY(self._points)
        length = geom.length()
        n      = len(self._points)
        QgsMessageLog.logMessage(
            f"Path finished: {n} vertices, length={length:.4f} map units.",
            "AlignFeatures", Qgis.MessageLevel.Info,
        )
        self._clear_bands()
        self._reset()
        # FIX 1: mark that a finish just happened so the trailing release #2 of
        # the finishing double-click is swallowed by canvasReleaseEvent.
        self._just_finished  = True
        self._finish_time    = time.monotonic()
        self._press_since_finish = False
        self._drawing_active = False
        self.pathFinished.emit(geom)

    def _cancel(self):
        self._clear_bands()
        self._reset()
        self._drawing_active = False
        self.drawingCancelled.emit()

    def _clear_bands(self):
        self._reset_pair(self._rb_halo, self._rb)
        self._reset_pair(self._rb_preview_halo, self._rb_preview)
        self._reset_pair(self._rb_trace_halo, self._rb_trace)
        self._reset_pair(self._rb_curve_halo, self._rb_curve)
        self._reset_pair(self._rb_curve_z_halo, self._rb_curve_z)
        self._reset_pair(self._edge_highlight_halo, self._edge_highlight_rb)
        self._snap_marker.setVisible(False)
        self._snap_marker_halo.setVisible(False)
        self._edge_snap_marker.setVisible(False)
        self._edge_snap_marker_halo.setVisible(False)
        self._trace_marker.setVisible(False)
        self._trace_marker_halo.setVisible(False)

    def _reset(self):
        self._points          = []
        self._undo_stack      = []   # clear undo history on reset
        self._redo_stack      = []
        self._is_drawing      = False
        self._drawing_active  = False
        self._last_click_pt   = None
        self._last_click_time = 0.0
        # NOTE: _just_finished is intentionally NOT cleared here — _finish()
        # calls _reset() and then sets _just_finished = True, and we must not
        # stomp that flag before the trailing release is swallowed.  It is
        # cleared in canvasReleaseEvent and in _start_drawing().
        self._snap_pt         = None
        self._trace_path      = None
        self._trace_bias_point = None
        self._trace_graph_cache = None
        self._snap_vertex_cache = None
        self._edge_snap_segment_cache = None
        self._last_map_pt     = None
