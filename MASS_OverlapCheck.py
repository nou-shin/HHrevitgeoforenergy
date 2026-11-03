#! python3
import clr
clr.AddReference('RevitAPI')
from Autodesk.Revit.DB import (
    FilteredElementCollector, FilledRegion, TextNote, Arc, Line
)
import math
import Rhino
import Rhino.Geometry as rg
from System.Collections.Generic import List

# Standalone review tool: reads the Filled Regions and zone-name text notes
# straight from the energy-zone views (same rules as MASS_ExtrudeWriter's
# collect_zones), then reports, for every pair of zones on the same level:
#   OVERLAP - footprints that intersect, and
#   GAP     - near-miss boundaries: edges running parallel to a neighbour's
#             edge, closer than gap_tol but not coincident. The sliver between
#             them belongs to neither zone, so both walls read as exterior.
# Needs no JSON and writes nothing - drop it anywhere.
#
# Inputs:
# views      - list of Energy Zone floor plan views
# doc        - Revit document
# CONVERSION - unit conversion factor (from CFG_Units)
# UNITLABEL  - unit label string (from CFG_Units)
# min_area   - (optional) overlaps smaller than this, in MODEL units
#              squared, are ignored. Default 10 x (Rhino tolerance)^2 -
#              small enough to still catch a drafting sliver along a shared
#              wall, large enough to drop the zero-area result of two
#              regions merely touching. Raise it to hide tiny slivers.
# gap_tol    - (optional) edges further apart than this, in MODEL units, are
#              treated as genuinely separate, not a near miss. Default 1 ft
#              (converted). If zones are drawn to wall faces instead of
#              centrelines, keep this below the wall thickness.
# match_tol  - (optional) edges closer than this count as coincident.
#              Default: the Rhino model tolerance.
# Output:
# a - report: one line per overlapping / near-miss pair
# b - every zone boundary curve (outer and hole loops), for context
# c - overlap regions as planar Breps (shade these, e.g. Custom Preview red)
# d - highlight circles around each overlap, so slivers are easy to spot
# e - label points at each overlap and gap (parallel to f, for a Text Tag 3D)
# f - label text "ZoneA x ZoneB" / "ZoneA | ZoneB gap" (parallel to e)
# g - unique names of every zone involved in an overlap or gap
# h - near-miss outlines: the sliver between the two edges, closed where it
#     has length, a single bridging line where it is one sample long
# i - highlight circles around each near miss (colour apart from d)
#
# NOTE ON NAMES
#   'a'-'i' are OUTPUT variables. Never catch an exception as 'e', name a
#   loop variable 'f', 'g' or 'i', or a height 'h' here - it would overwrite
#   the output.

SPLINE_SEG = 10

# Near-miss sampling. A sample counts only when the gap runs across the
# edge (within PARALLEL_DEG of its normal) AND the neighbour's edge there is
# parallel to it. That rules out the false hits at corners, where an edge
# turning away from a shared wall is still within gap_tol of its end.
PARALLEL_DEG = 15.0
SIN_PAR = math.sin(math.radians(PARALLEL_DEG))
COS_PAR = math.cos(math.radians(PARALLEL_DEG))
MAX_SAMPLES_PER_SEG = 200


def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


try:
    TOL = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
except Exception:
    TOL = 0.001
MIN_AREA = float(opt('min_area', 10.0 * TOL * TOL))
GAP_TOL = float(opt('gap_tol', 1.0 * CONVERSION))
MATCH_TOL = float(opt('match_tol', TOL))
# Half the gap tolerance between samples, so any near miss at least that
# long along the edge gets two hits; every segment gets at least one.
SAMPLE_STEP = max(GAP_TOL * 0.5, TOL * 10.0)


# ── Revit -> Rhino ────────────────────────────────────────────────

def to_rhino_pt(p, z):
    return rg.Point3d(p.X * CONVERSION, p.Y * CONVERSION, z)


def revit_curve_to_rhino(revit_curve, z):
    """Lines and arcs come across exactly - NOT faceted like the writer does.
    Two zones sharing a curved wall facet it differently when the arc is
    split differently on each side, and the chords would show up here as
    fake slivers. Exact arcs coincide and cancel. Splines/ellipses are
    sampled."""
    try:
        if isinstance(revit_curve, Line):
            raw = [revit_curve.GetEndPoint(0), revit_curve.GetEndPoint(1)]
        elif isinstance(revit_curve, Arc):
            if revit_curve.IsBound:
                arc = rg.Arc(to_rhino_pt(revit_curve.Evaluate(0.0, True), z),
                             to_rhino_pt(revit_curve.Evaluate(0.5, True), z),
                             to_rhino_pt(revit_curve.Evaluate(1.0, True), z))
                crv = rg.ArcCurve(arc)
            else:
                circle = rg.Circle(
                    rg.Plane(to_rhino_pt(revit_curve.Center, z), rg.Vector3d.ZAxis),
                    revit_curve.Radius * CONVERSION)
                crv = rg.ArcCurve(circle)
            return crv if crv.IsValid else None
        else:
            n = SPLINE_SEG
            raw = [revit_curve.Evaluate(k / float(n), True)
                   for k in range(n + 1)]

        pts = []
        for p in raw:
            q = to_rhino_pt(p, z)
            if not pts or pts[-1].DistanceTo(q) > 1e-6:
                pts.append(q)
        if len(pts) < 2:
            return None
        crv = rg.PolylineCurve(pts)
        return crv if crv.IsValid else None
    except Exception:
        return None


def point_in_curve(pt, crv, tol=0.01):
    if not crv.IsClosed:
        return False
    crv_flat = crv.Duplicate()
    crv_flat.Transform(rg.Transform.PlanarProjection(rg.Plane.WorldXY))
    result = crv_flat.Contains(
        rg.Point3d(pt.X, pt.Y, 0), rg.Plane.WorldXY, tol)
    return result == rg.PointContainment.Inside


def point_in_region(pt, outer, holes):
    return point_in_curve(pt, outer) and not any(
        point_in_curve(pt, hc) for hc in holes)


def curve_area(crv):
    amp = rg.AreaMassProperties.Compute(crv) if crv.IsClosed else None
    return amp.Area if amp else 0.0


def split_loops(loop_crvs):
    """(outer, holes, islands) - largest loop is the outer boundary."""
    ordered = sorted(loop_crvs, key=curve_area, reverse=True)
    outer, holes, islands = ordered[0], [], []
    for lc in ordered[1:]:
        p = lc.PointAtStart
        if point_in_curve(p, outer) and not any(
                point_in_curve(p, hc) for hc in holes):
            holes.append(lc)
        else:
            islands.append(lc)
    return outer, holes, islands


def view_level(view):
    """(level name, absolute Z) - ProjectElevation, as in the writer."""
    try:
        level = view.GenLevel
        if level:
            return level.Name, level.ProjectElevation * CONVERSION
    except Exception:
        pass
    return view.Name, 0.0


def collect_zones(views):
    """One record per Filled Region, named the same way the writer names it:
    text note inside it nearest its centroid, else nearest text note in the
    view, else Zone_<n>."""
    zones = []
    for view in views:
        level_name, level_z = view_level(view)

        regions = []
        for fr in FilteredElementCollector(doc, view.Id).OfClass(FilledRegion):
            try:
                loop_crvs = []
                for loop in fr.GetBoundaries():
                    segs = [rh for rh in (revit_curve_to_rhino(seg, level_z)
                                          for seg in loop) if rh]
                    joined = rg.Curve.JoinCurves(segs, 0.01) if segs else None
                    if joined:
                        loop_crvs.append(joined[0])
                if not loop_crvs:
                    continue
                outer, holes, islands = split_loops(loop_crvs)
                if not outer.IsClosed:
                    print("WARNING: a filled region on '{}' has an open "
                          "boundary - skipped".format(level_name))
                    continue
                if islands:
                    print("WARNING: a filled region on '{}' has {} separate "
                          "piece(s) besides its main outline - only the main "
                          "outline is checked.".format(level_name, len(islands)))
                amp = rg.AreaMassProperties.Compute(outer)
                centroid = amp.Centroid if amp else outer.PointAtStart
                regions.append((outer, holes, centroid, fr.Id.ToString()))
            except Exception as region_err:
                print("Region error: {}".format(region_err))

        text_items = []
        for tn in FilteredElementCollector(doc, view.Id).OfClass(TextNote):
            try:
                coord = tn.Coord
                pt = rg.Point3d(coord.X * CONVERSION, coord.Y * CONVERSION, level_z)
                text_items.append((tn.Text.strip(), pt))
            except Exception:
                pass

        for zone_idx, (outer, holes, centroid, elem_id) in enumerate(regions):
            inside = [(centroid.DistanceTo(pt), text)
                      for text, pt in text_items if point_in_region(pt, outer, holes)]
            if inside:
                zone_name = min(inside, key=lambda x: x[0])[1]
            elif text_items:
                zone_name = min(text_items,
                                key=lambda x: centroid.DistanceTo(x[1]))[0]
            else:
                zone_name = "Zone_{}".format(zone_idx)
            zones.append({
                'name': zone_name,
                'level': level_name,
                'z': level_z,
                'outer': outer,
                'holes': holes,
                'id': elem_id,
            })
    return zones


# ── Overlap geometry ──────────────────────────────────────────────

def outer_overlap(crv_a, crv_b, plane):
    """Closed curves bounding where two outer boundaries overlap."""
    rel = rg.Curve.PlanarClosedCurveRelationship(crv_a, crv_b, plane, TOL)
    if rel == rg.RegionContainment.Disjoint:
        return []
    if rel == rg.RegionContainment.AInsideB:
        return [crv_a.DuplicateCurve()]
    if rel == rg.RegionContainment.BInsideA:
        return [crv_b.DuplicateCurve()]
    result = rg.Curve.CreateBooleanIntersection(crv_a, crv_b, TOL)
    return [c for c in (result or []) if c and c.IsClosed]


def subtract_hole(regions, hole, plane):
    """regions is a list of (outer, [inner loops]). Removes one hole from
    each: dropped if it sits inside the hole, cut where they cross, or given
    the hole as an inner loop when the hole sits wholly inside it."""
    out = []
    for outer, inners in regions:
        rel = rg.Curve.PlanarClosedCurveRelationship(outer, hole, plane, TOL)
        if rel == rg.RegionContainment.Disjoint:
            out.append((outer, inners))
        elif rel == rg.RegionContainment.AInsideB:
            continue
        elif rel == rg.RegionContainment.BInsideA:
            out.append((outer, inners + [hole]))
        else:
            pieces = rg.Curve.CreateBooleanDifference(outer, hole, TOL) or []
            for piece in pieces:
                if not piece.IsClosed:
                    continue
                kept = [ic for ic in inners
                        if point_in_curve(ic.PointAtStart, piece)]
                out.append((piece, kept))
    return out


def region_brep(outer, inners):
    """Trimmed planar Brep, or None. Unlike the reader there is no
    outer-only fallback: showing an untrimmed outline would paint a zone
    drawn inside another's courtyard as one big overlap."""
    loops = List[rg.Curve]()
    loops.Add(outer)
    for ic in inners:
        loops.Add(ic)
    breps = rg.Brep.CreatePlanarBreps(loops, TOL)
    return breps[0] if breps and len(breps) == 1 else None


def zone_overlaps(za, zb):
    """List of (area, Brep or None) where zone A and zone B overlap, holes
    removed. Area is taken from the curves so a region still counts even if
    its Brep won't trim; the Brep is only for preview."""
    plane = rg.Plane(rg.Point3d(0, 0, za['z']), rg.Vector3d.ZAxis)
    regions = [(c, []) for c in outer_overlap(za['outer'], zb['outer'], plane)]
    for hole in za['holes'] + zb['holes']:
        if not regions:
            break
        regions = subtract_hole(regions, hole, plane)
    found = []
    for outer, inners in regions:
        # A zone filling another's courtyard exactly gives an inner loop
        # coincident with the outer: net area ~0, skipped here.
        net = curve_area(outer) - sum(curve_area(ic) for ic in inners)
        if net > MIN_AREA:
            found.append((net, outer, region_brep(outer, inners)))
    return found


# ── Near-miss geometry ────────────────────────────────────────────

def loop_samples(loop):
    """(point, unit tangent) samples along a loop, in loop order. Taken at
    segment mid-spans, never on a vertex, where the tangent is ambiguous."""
    segs = list(loop.DuplicateSegments() or []) or [loop]
    out = []
    for seg in segs:
        length = seg.GetLength()
        if length <= MATCH_TOL:
            continue
        n = max(1, min(MAX_SAMPLES_PER_SEG,
                       int(math.ceil(length / SAMPLE_STEP))))
        for k in range(n):
            ok, t = seg.NormalizedLengthParameter((k + 0.5) / n)
            if not ok:
                t = seg.Domain.ParameterAt((k + 0.5) / n)
            tan = seg.TangentAt(t)
            out.append((seg.PointAt(t), tan))
    return out


def closest_on_loops(pt, loops):
    """(distance, point, unit tangent) on the nearest of loops, or None."""
    best = None
    for lp in loops:
        ok, t = lp.ClosestPoint(pt)
        if not ok:
            continue
        q = lp.PointAt(t)
        dist = pt.DistanceTo(q)
        if best is None or dist < best[0]:
            best = (dist, q, lp.TangentAt(t))
    return best


def near_miss_hit(pt, tan, zb, loops_b):
    """(pt, closest point on B, gap) if this sample of A's edge is a near
    miss against zone B, else None."""
    near = closest_on_loops(pt, loops_b)
    if near is None:
        return None
    dist, q, tan_b = near
    if dist <= MATCH_TOL or dist > GAP_TOL:
        return None
    gap_dir = q - pt
    if not gap_dir.Unitize():
        return None
    if abs(gap_dir * tan) > SIN_PAR:      # gap runs along the edge: a corner
        return None
    if abs(tan * tan_b) < COS_PAR:        # neighbour's edge not parallel
        return None
    if point_in_region(pt, zb['outer'], zb['holes']):
        return None                       # inside B: an overlap, not a gap
    return (pt, q, dist)


def runs_of_hits(hits):
    """Consecutive non-None hits grouped into runs, wrapping round the
    closed loop so a run crossing the loop's start isn't split in two."""
    n = len(hits)
    if not any(hits):
        return []
    if all(hits):
        return [list(hits)]
    start = next(k for k, hit in enumerate(hits) if hit is None)
    runs, cur = [], []
    for k in range(1, n + 1):
        hit = hits[(start + k) % n]
        if hit:
            cur.append(hit)
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    return runs


def zone_near_misses(za, zb):
    """Runs of near-miss samples along A's edges (outer and holes) against
    B. Checked from A's side only: a gap seen from A is the same gap seen
    from B, so checking both would report it twice."""
    loops_b = [zb['outer']] + zb['holes']
    runs = []
    for loop in [za['outer']] + za['holes']:
        hits = [near_miss_hit(pt, tan, zb, loops_b)
                for pt, tan in loop_samples(loop)]
        runs.extend(runs_of_hits(hits))
    return runs


def gap_outline(run):
    """Closed outline of the sliver between the two edges, or the single
    bridging line for a one-sample run."""
    pts_a = [hit[0] for hit in run]
    pts_b = [hit[1] for hit in run]
    if len(run) == 1:
        return rg.LineCurve(pts_a[0], pts_b[0])
    ring = pts_a + list(reversed(pts_b)) + [pts_a[0]]
    return rg.PolylineCurve(ring)


def highlight_ring(bb, min_ring):
    radius = max(0.6 * bb.Diagonal.Length, min_ring)
    return rg.Circle(rg.Plane(bb.Center, rg.Vector3d.ZAxis),
                     radius).ToNurbsCurve()


# ── Main ──────────────────────────────────────────────────────────

a, b, c, d, e, f, g, h, i = [], [], [], [], [], [], [], [], []

if not views:
    print("Connect the energy-zone views to 'views'")
else:
    view_list = list(views) if hasattr(views, '__iter__') else [views]
    zones = collect_zones(view_list)

    for z in zones:
        b.append(z['outer'])
        b.extend(z['holes'])

    by_level = {}
    for z in zones:
        by_level.setdefault(z['level'], []).append(z)

    # Ring radius floor: 2% of the drawing extent, so a hairline sliver
    # still gets a ring you can see from a zoomed-out view.
    extent = rg.BoundingBox.Empty
    for z in zones:
        extent = rg.BoundingBox.Union(extent, z['outer'].GetBoundingBox(True))
    min_ring = 0.02 * extent.Diagonal.Length if extent.IsValid else 1.0

    flagged = []
    n_overlap = 0
    n_gap = 0
    grow = rg.Vector3d(GAP_TOL, GAP_TOL, GAP_TOL)
    for level_name, lvl_zones in by_level.items():
        for ia in range(len(lvl_zones)):
            for ib in range(ia + 1, len(lvl_zones)):
                za, zb = lvl_zones[ia], lvl_zones[ib]
                bb_a = za['outer'].GetBoundingBox(True)
                bb_b = zb['outer'].GetBoundingBox(True)
                # Grown by gap_tol so a near miss just outside the other
                # zone's box isn't culled before it's checked.
                bb_a = rg.BoundingBox(bb_a.Min - grow, bb_a.Max + grow)
                if not rg.BoundingBox.Intersection(bb_a, bb_b).IsValid:
                    continue
                pair = "{} x {}".format(za['name'], zb['name'])
                ids = "(region ids {} / {})".format(za['id'], zb['id'])

                overlaps = zone_overlaps(za, zb)
                if overlaps:
                    n_overlap += 1
                    total = sum(ov[0] for ov in overlaps)
                    a.append("OVERLAP '{}' x '{}' on '{}': {} overlap(s), "
                             "{:.4f}{}2 {}".format(
                                 za['name'], zb['name'], level_name,
                                 len(overlaps), total, UNITLABEL, ids))
                    for _, ov_outer, br in overlaps:
                        # Untrimmable region: its outline still previews.
                        c.append(br if br is not None else ov_outer)
                        bb = ov_outer.GetBoundingBox(True)
                        d.append(highlight_ring(bb, min_ring))
                        e.append(bb.Center)
                        f.append(pair)

                runs = zone_near_misses(za, zb)
                if runs:
                    n_gap += 1
                    gaps = [hit[2] for run in runs for hit in run]
                    a.append("GAP     '{}' | '{}' on '{}': {} near-miss "
                             "edge(s), gap {:.4f}-{:.4f}{} {}".format(
                                 za['name'], zb['name'], level_name,
                                 len(runs), min(gaps), max(gaps),
                                 UNITLABEL, ids))
                    for run in runs:
                        h.append(gap_outline(run))
                        run_pts = List[rg.Point3d]()
                        for hit in run:
                            run_pts.Add(hit[0])
                            run_pts.Add(hit[1])
                        bb = rg.BoundingBox(run_pts)
                        i.append(highlight_ring(bb, min_ring))
                        mid = run[len(run) // 2]
                        e.append(0.5 * (mid[0] + mid[1]))
                        f.append("{} | {} gap".format(za['name'], zb['name']))

                if overlaps or runs:
                    for name in (za['name'], zb['name']):
                        if name not in flagged:
                            flagged.append(name)

    g = flagged

    print("Checked {} zone(s) on {} level(s); near-miss range {:.4f}-{:.4f}{}"
          .format(len(zones), len(by_level), MATCH_TOL, GAP_TOL, UNITLABEL))
    print("{} overlapping pair(s), {} near-miss pair(s)".format(
        n_overlap, n_gap))
    for line in a:
        print("  " + line)
    if not a:
        a = ["No overlaps or near misses found"]
