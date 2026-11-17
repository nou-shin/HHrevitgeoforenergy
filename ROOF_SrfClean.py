#! python3
import math
import Rhino
import Rhino.Geometry as rg
from System.Collections.Generic import List

# Inputs:
#   breps           - roof Brep solids (planar or curved). Tree access: an
#                     Element Geometry tree (or SHADE_SrfClean.roofs) is
#                     flattened and cleaned in one go, so the face budget and
#                     the twin filter see every roof at once. With List
#                     access on a tree Grasshopper would run once per branch.
#   min_z_component - min Z of a face normal to keep (0.1 keeps mostly-upward
#                     faces; 0.5 keeps only faces > 60deg from horizontal)
# Optional inputs (add as GH params to toggle; sensible defaults otherwise):
#   merge_coplanar  - join split coplanar faces into one where they touch
#   filter_caps     - drop redundant floating caps (ridge-cap strips etc.)
#   angle_tol_deg   - parallel tolerance for both merge and cap tests
#   cover_tol       - how far (model units) a cap may overhang the face below
#                     and still count as covered (default 0.1)
#   facetize        - facetize curved faces instead of passing them through
#   max_faces       - global ceiling on output face count (default 350)
#   min_segments    - floor on segments per curved face (default 6)
#   max_segments    - ceiling on segments per curved face (default 24)
#   area_correct    - expand facets radially so a faceted cone/cylinder has
#                     the same plan area as the true surface (default True)
#   oriented_normals - see the ORIENTATION note below. Default False, which
#                     restores the original raw-NormalAt behaviour.
# Output:
#   a - cleaned list of individual upward-facing surface Breps
#
# Cleaning (both aimed at simplifying the roof feed to RoofConstraint):
#  1. Merge coplanar faces that are split apart: JoinBreps + MergeCoplanarFaces
#     collapses ADJACENT coplanar pieces into a single face; non-adjacent
#     coplanar pieces stay separate. => "only when it becomes one surface".
#  2. Drop redundant floating caps: a face A is removed when another face B is
#     parallel to A, sits below A, and covers A's entire plan footprint -- e.g.
#     the two thin ridge-cap strips floating just above a pitched surface, or
#     the twin faces a roof element's own thickness produces. They only matter
#     for shading and dirty the roof-constraint output.
#
# Facetization:
#  Faces are classified into three routes. Planar faces pass through untouched,
#  which is the overwhelming majority and keeps existing behaviour intact.
#  Singly-curved faces (cone, cylinder, any ruled surface) are cut along their
#  rulings: two rulings plus two cross-sections bound an EXACTLY planar quad,
#  because on a cone both rulings pass through the apex and on a cylinder they
#  are parallel. Two intersecting or parallel lines define a plane. So a
#  conical turret costs N faces for N segments, with no planarity error at all.
#  Doubly-curved faces (domes, freeform) have no such shortcut and get a coarse
#  mesh with a hand-built MaximumEdgeLength.
#
#  Facet-derived faces are merged only among themselves and are excluded from
#  the cap filter entirely. That filter's parallel-above-and-covering test was
#  written for ridge-cap strips; a faceted cone sitting above a planar roof
#  could trip it in ways that have not been characterised, and curved faces
#  were invisible to it before (face_plane returns None for them).
#
# ── ORIENTATION (deliberate, do not "fix" without reading this) ─────────────
#  face_normal() uses raw NormalAt by default, NOT the orientation-corrected
#  normal. Strictly, NormalAt returns the UNDERLYING SURFACE normal, which
#  points opposite the face's true outward direction whenever the face is
#  reversed in the brep - so correcting it is more "right" in isolation.
#
#  But correcting it BREAKS thickness-duplicate removal in practice. A roof
#  element with thickness (or a roof plus a separately-modelled soffit) puts
#  two nearly identical faces a few inches apart. With raw normals, both
#  report upward, both survive the MIN_Z test, and filter_floating_caps sees
#  the pair and drops one - the desired result. With corrected normals the
#  underside is excluded earlier, which sounds better, except when the twins
#  are two SEPARATE Revit elements rather than one solid's two sides; then
#  nothing is excluded, the filter never sees a pair, and both survive into
#  the shading set.
#
#  Since this output feeds shading, where the goal is simply the faces that
#  matter, raw normals produce the better outcome. Set oriented_normals=True
#  to restore the strictly-correct behaviour if a specific model needs it.
#  Known risk when True is off: for a REVERSED curved face, all of its facets
#  can fail the MIN_Z test at once and the whole turret/dome vanishes from
#  the shading set. If a curved roof element disappears, flip this to True
#  for that project.


def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


TOL = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
MIN_Z = opt('min_z_component', 0.0) or 0.1
DO_MERGE = bool(opt('merge_coplanar', True))
DO_FILTER = bool(opt('filter_caps', True))
ANGLE_TOL = float(opt('angle_tol_deg', 1.0))
COS_TOL = math.cos(math.radians(ANGLE_TOL))
COVER_TOL = float(opt('cover_tol', 0.1))

DO_FACET = bool(opt('facetize', True))
MAX_FACES = int(opt('max_faces', 350))
MIN_SEG = int(opt('min_segments', 6))
MAX_SEG = int(opt('max_segments', 24))
AREA_CORRECT = bool(opt('area_correct', True))
ORIENTED = bool(opt('oriented_normals', False))

LINEAR_TOL = max(TOL * 10.0, 0.001)      # isocurve straightness test
PLANAR_TOL = max(TOL * 10.0, 0.001)      # quad planarity before splitting

# Must match the tolerance face_plane() uses to accept a face as planar.
# If classification is STRICTER than face_plane (it was, at raw TOL), then
# slightly-warped faces - very common on imported Revit roofs - get routed
# to facetization, and facet-derived faces are excluded from the cap filter
# by design. The thickness twins then never reach the filter that would
# remove them. Keeping the two tolerances equal is what puts near-planar
# faces back on the planar route where the filter can see them.
PLANAR_CLASSIFY_TOL = max(TOL * 20.0, 0.01)


def brep_list(items):
    lst = List[rg.Brep]()
    for it in items:
        if it is not None:
            lst.Add(it)
    return lst


def curve_area(crv):
    try:
        amp = rg.AreaMassProperties.Compute(crv)
        return amp.Area if amp else 0.0
    except Exception:
        return 0.0


def face_plane(face_brep):
    """Best-fit plane if the face is planar within PLANAR_CLASSIFY_TOL,
    else None."""
    try:
        vs = [v.Location for v in face_brep.Vertices]
        if len(vs) < 3:
            return None
        rc, pl = rg.Plane.FitPlaneToPoints(vs)
        if rc != rg.PlaneFitResult.Success:
            return None
        if max(abs(pl.DistanceTo(p)) for p in vs) > PLANAR_CLASSIFY_TOL:
            return None
        return pl
    except Exception:
        return None


def face_proj_loops(face_brep, tol):
    """All closed plan (z=0) projection loops of a face - the outer
    boundary plus any inner holes - or None. Returning every loop
    (not just the largest) is what lets covers() below treat a hole
    as a hole instead of ignoring it."""
    try:
        # (nakedOuter, nakedInner) - inner MUST be True or a face's hole
        # edges never come back, every face looks solid, and a parapet
        # ring "covers" (and deletes) everything drawn inside it.
        edges = face_brep.DuplicateNakedEdgeCurves(True, True)
        if not edges:
            return None
        joined = rg.Curve.JoinCurves(list(edges), tol)
        if not joined:
            return None
        xf = rg.Transform.PlanarProjection(rg.Plane.WorldXY)
        loops = []
        for j in joined:
            c = j.DuplicateCurve()
            c.Transform(xf)
            if not c.IsClosed:
                c.MakeClosed(tol)
            if c.IsClosed:
                loops.append(c)
        return loops if loops else None
    except Exception:
        return None


def outer_and_holes(loops):
    """Split a face's plan loops into (outer boundary, [holes]). The outer
    boundary is the loop enclosing the largest area."""
    areas = [curve_area(c) for c in loops]
    k = areas.index(max(areas))
    return loops[k], [c for i, c in enumerate(loops) if i != k]


def region_area(loops):
    """Net area of a set of loops (outer boundary minus any holes)."""
    outer, holes = outer_and_holes(loops)
    return max(curve_area(outer) - sum(curve_area(h) for h in holes), 0.0)


def face_centroid(face_brep):
    try:
        amp = rg.AreaMassProperties.Compute(face_brep)
        if amp:
            return amp.Centroid
    except Exception:
        pass
    return face_brep.GetBoundingBox(True).Center


def normals_parallel(n1, n2, cos_tol):
    a = rg.Vector3d(n1)
    b = rg.Vector3d(n2)
    if not a.Unitize() or not b.Unitize():
        return False
    return abs(a * b) >= cos_tol   # parallel or anti-parallel


def plane_z_at(plane, x, y):
    """Z of the plane at (x, y), or None if the plane is vertical."""
    n = plane.Normal
    o = plane.Origin
    if abs(n.Z) < 1e-9:
        return None
    return o.Z - (n.X * (x - o.X) + n.Y * (y - o.Y)) / n.Z


def same_loop(c1, c2, tol):
    """Coincident loops (the matching holes of a thickness twin). Booleans
    on coincident curves are unreliable, so this is checked first."""
    a1, a2 = curve_area(c1), curve_area(c2)
    if abs(a1 - a2) > 0.01 * max(a1, a2, 1e-9):
        return False
    b1, b2 = c1.GetBoundingBox(True), c2.GetBoundingBox(True)
    return (b1.Min.DistanceTo(b2.Min) <= tol and
            b1.Max.DistanceTo(b2.Max) <= tol)


def overlap_area(c1, c2, tol, cover_tol):
    """Plan area shared by two closed loops, or None if it can't be
    determined. Containment is resolved explicitly rather than trusted to
    CreateBooleanIntersection - a face sitting wholly inside a hole is
    exactly the case that matters here."""
    if not rg.BoundingBox.Intersection(
            c1.GetBoundingBox(True), c2.GetBoundingBox(True)).IsValid:
        return 0.0
    if same_loop(c1, c2, cover_tol):
        return min(curve_area(c1), curve_area(c2))
    rel = rg.Curve.PlanarClosedCurveRelationship(
        c1, c2, rg.Plane.WorldXY, tol)
    if rel == rg.RegionContainment.Disjoint:
        return 0.0
    if rel == rg.RegionContainment.AInsideB:
        return curve_area(c1)
    if rel == rg.RegionContainment.BInsideA:
        return curve_area(c2)
    res = rg.Curve.CreateBooleanIntersection(c1, c2, tol)
    if not res:
        return None
    return sum(curve_area(c) for c in res)


def covers(inner_loops, outer_loops, inner_area, tol, cover_tol):
    """Does outer_loops (a region, possibly with holes) contain
    inner_loops almost entirely (in plan)?

    The uncovered part of the inner face is whatever lies outside the
    outer face's boundary PLUS whatever of the inner's material lies over
    one of the outer's holes - the inner's own holes are taken off that,
    so a thickness twin (same holes, top and bottom) still reads as
    covered while a face sitting above a hole stays kept. Allows the
    inner to overhang by up to cover_tol distance: the leftover sliver
    from an overhang of d has area ~ perimeter * d, so the allowance is
    perimeter * cover_tol (plus a small 2%-area floor for boolean noise).
    Any boolean failure counts as not covered, so a face is never dropped
    on an error."""
    if not inner_loops or not outer_loops or inner_area <= 0:
        return False
    a_outer, a_holes = outer_and_holes(inner_loops)
    b_outer, b_holes = outer_and_holes(outer_loops)
    try:
        outside = rg.Curve.CreateBooleanDifference(a_outer, b_outer, tol)
        if outside is None:
            return False
        if len(outside) == 0:
            # Empty means either fully inside or a failed boolean -
            # confirm with the intersection before trusting it.
            inside = rg.Curve.CreateBooleanIntersection(a_outer, b_outer, tol)
            if not inside or sum(curve_area(c) for c in inside) < 0.98 * curve_area(a_outer):
                return False
        rem = sum(curve_area(c) for c in outside)
        for hole in b_holes:
            over_hole = overlap_area(a_outer, hole, tol, cover_tol)
            if over_hole is None:
                return False
            for a_hole in a_holes:
                shared = overlap_area(a_hole, hole, tol, cover_tol)
                if shared is None:
                    return False
                over_hole -= shared
            rem += max(over_hole, 0.0)
    except Exception:
        return False
    allow = max(inner_area * 0.02, a_outer.GetLength() * cover_tol)
    return rem <= allow


def merge_coplanar_faces(faces, tol):
    """Join touching coplanar faces into single faces; explode back to faces."""
    if not faces:
        return faces
    try:
        joined = rg.Brep.JoinBreps(brep_list(faces), tol)
        joined = list(joined) if joined else list(faces)
    except Exception:
        joined = list(faces)
    out = []
    for jb in joined:
        try:
            jb.MergeCoplanarFaces(tol)
        except Exception:
            pass
        for fi in range(jb.Faces.Count):
            fb = jb.Faces[fi].DuplicateFace(False)
            if fb is not None:
                out.append(fb)
    return out


def filter_floating_caps(faces, tol, cos_tol, cover_tol):
    """Drop faces that are parallel to, above, and fully covered by another
    face -- redundant floating caps (ridge-cap strips) and the twin faces
    produced by roof element thickness."""
    planes = [face_plane(f) for f in faces]
    projs = [face_proj_loops(f, tol) for f in faces]
    areas = [region_area(p) if p else 0.0 for p in projs]
    cents = [face_centroid(f) for f in faces]
    keep = [True] * len(faces)
    for i in range(len(faces)):
        pi, ai, ci = planes[i], projs[i], cents[i]
        if pi is None or ai is None:
            continue
        for j in range(len(faces)):
            if i == j:
                continue
            pj, aj = planes[j], projs[j]
            if pj is None or aj is None:
                continue
            if not normals_parallel(pi.Normal, pj.Normal, cos_tol):
                continue
            zj = plane_z_at(pj, ci.X, ci.Y)
            if zj is None or ci.Z <= zj + tol:
                continue                    # i must float above j
            if covers(ai, aj, areas[i], tol, cover_tol):
                keep[i] = False
                break
    return [f for f, k in zip(faces, keep) if k]


# ── Orientation ─────────────────────────────────────────────────────────────

def face_normal(face, u, v):
    """Raw NormalAt by default - see the ORIENTATION note in the header.
    The flip is strictly more correct but suppresses the underside face
    that thickness-duplicate removal relies on having present."""
    n = face.NormalAt(u, v)
    if ORIENTED and face.OrientationIsReversed:
        n.Reverse()
    return n


# ── Curved-face classification ──────────────────────────────────────────────

def iso_is_straight(srf, direction, tol):
    """Are the isocurves running in `direction` straight lines?
    direction 0 -> curve varies in u (v held constant)
    direction 1 -> curve varies in v (u held constant)"""
    hold = srf.Domain(1 if direction == 0 else 0)
    for frac in (0.25, 0.5, 0.75):
        t = hold.Min + hold.Length * frac
        try:
            c = srf.IsoCurve(direction, t)
        except Exception:
            return False
        if c is None:
            return False
        try:
            if not c.IsLinear(tol):
                return False
        except Exception:
            return False
    return True


def classify_face(face, tol):
    """Return ('planar', None) | ('ruled', straight_dir) | ('double', None).
    straight_dir is the parametric direction whose isocurves are the rulings,
    so that direction needs only one division.

    NOTE the planarity test uses PLANAR_CLASSIFY_TOL, not raw tol - it has to
    agree with face_plane() or near-planar faces get facetized and then skip
    the cap filter. See the constant's definition."""
    try:
        if face.IsPlanar(PLANAR_CLASSIFY_TOL):
            return 'planar', None
    except Exception:
        pass

    srf = face.UnderlyingSurface()
    if srf is None:
        return 'planar', None

    u_straight = iso_is_straight(srf, 0, LINEAR_TOL)
    v_straight = iso_is_straight(srf, 1, LINEAR_TOL)

    if u_straight and v_straight:
        return 'planar', None            # both directions linear
    if u_straight:
        return 'ruled', 0
    if v_straight:
        return 'ruled', 1
    return 'double', None


def revolution_axis(face):
    """(origin, unit direction) for a surface of revolution, else None.
    Used only for the area correction."""
    srf = face.UnderlyingSurface()
    if srf is None:
        return None
    try:
        ok, cone = srf.TryGetCone()
        if ok:
            ax = cone.Axis
            d = rg.Vector3d(ax)
            if d.Unitize():
                return (cone.ApexPoint, d)
    except Exception:
        pass
    try:
        ok, cyl = srf.TryGetCylinder()
        if ok:
            d = rg.Vector3d(cyl.Axis)
            if d.Unitize():
                return (cyl.Center, d)
    except Exception:
        pass
    if isinstance(srf, rg.RevSurface):
        try:
            ax = srf.Axis
            d = ax.Direction
            if d.Unitize():
                return (ax.From, d)
        except Exception:
            pass
    return None


# ── Facet construction ──────────────────────────────────────────────────────

def trimmed_uv_box(face):
    """uv extent of the face's TRIM loops, not of the underlying surface.
    A cone trimmed to a half sweep still carries a full 0..2pi surface
    domain, so gridding the raw domain would generate facets over empty
    space."""
    du = face.Domain(0)
    dv = face.Domain(1)
    u0 = v0 = None
    u1 = v1 = None
    try:
        for loop in face.Loops:
            c2 = loop.To2dCurve()
            if c2 is None:
                continue
            bb = c2.GetBoundingBox(True)
            if not bb.IsValid:
                continue
            if u0 is None:
                u0, u1 = bb.Min.X, bb.Max.X
                v0, v1 = bb.Min.Y, bb.Max.Y
            else:
                u0 = min(u0, bb.Min.X)
                u1 = max(u1, bb.Max.X)
                v0 = min(v0, bb.Min.Y)
                v1 = max(v1, bb.Max.Y)
    except Exception:
        pass

    if u0 is None:
        return du.Min, du.Max, dv.Min, dv.Max

    u0 = max(u0, du.Min)
    u1 = min(u1, du.Max)
    v0 = max(v0, dv.Min)
    v1 = min(v1, dv.Max)
    if u1 - u0 < 1e-9 or v1 - v0 < 1e-9:
        return du.Min, du.Max, dv.Min, dv.Max
    return u0, u1, v0, v1


def dedupe_pts(pts, tol):
    out = []
    for p in pts:
        if not out or p.DistanceTo(out[-1]) > tol:
            out.append(p)
    if len(out) > 1 and out[0].DistanceTo(out[-1]) <= tol:
        out.pop()
    return out


def corner_breps(pts, tol):
    """One quad if planar enough, otherwise two triangles. A degenerate
    corner (the apex of a cone) collapses to a single triangle."""
    pts = dedupe_pts(pts, max(tol, 1e-9))
    out = []
    if len(pts) < 3:
        return out
    if len(pts) == 3:
        b = rg.Brep.CreateFromCornerPoints(pts[0], pts[1], pts[2], tol)
        if b:
            out.append(b)
        return out

    p0, p1, p2, p3 = pts[0], pts[1], pts[2], pts[3]
    planar = False
    try:
        pl = rg.Plane(p0, p1, p2)
        if pl.IsValid and abs(pl.DistanceTo(p3)) <= PLANAR_TOL:
            planar = True
    except Exception:
        planar = False

    if planar:
        b = rg.Brep.CreateFromCornerPoints(p0, p1, p2, p3, tol)
        if b:
            out.append(b)
            return out

    for tri in ((p0, p1, p2), (p0, p2, p3)):
        b = rg.Brep.CreateFromCornerPoints(tri[0], tri[1], tri[2], tol)
        if b:
            out.append(b)
    return out


def area_correction_factor(pts_ring, axis):
    """A chord under-cuts its arc, so an inscribed polygon shades less than
    the true surface. k = sqrt(theta / sin theta) makes the polygon
    area-equal to the swept surface, where theta is the angle subtended by
    one segment. Measured from the geometry rather than assumed, so partial
    sweeps are handled."""
    if axis is None or len(pts_ring) < 2:
        return 1.0
    o, d = axis
    rads = []
    for p in pts_ring[:2]:
        v = p - o
        v = v - d * (v * d)
        rads.append(v)
    if rads[0].Length < 1e-9 or rads[1].Length < 1e-9:
        return 1.0
    a = rg.Vector3d(rads[0])
    b = rg.Vector3d(rads[1])
    a.Unitize()
    b.Unitize()
    dot = max(-1.0, min(1.0, a * b))
    theta = math.acos(dot)
    if theta < 1e-6 or theta >= math.pi:
        return 1.0
    return math.sqrt(theta / math.sin(theta))


def scale_radially(pt, axis, k):
    if axis is None or abs(k - 1.0) < 1e-9:
        return pt
    o, d = axis
    v = pt - o
    radial = v - d * (v * d)
    return pt + radial * (k - 1.0)


def facet_ruled(face, n_seg, straight_dir, min_z, tol, use_area_correction):
    """Grid the face along its rulings. The straight direction gets a single
    division because subdividing a straight line adds faces and no accuracy."""
    u0, u1, v0, v1 = trimmed_uv_box(face)
    if straight_dir == 0:
        nu, nv = 1, n_seg
    else:
        nu, nv = n_seg, 1

    us = [u0 + (u1 - u0) * (i / float(nu)) for i in range(nu + 1)]
    vs = [v0 + (v1 - v0) * (j / float(nv)) for j in range(nv + 1)]

    grid = []
    for i in range(nu + 1):
        row = []
        for j in range(nv + 1):
            row.append(face.PointAt(us[i], vs[j]))
        grid.append(row)

    axis = revolution_axis(face) if use_area_correction else None
    k = 1.0
    if axis is not None:
        # Two neighbouring points along the curved (divided) direction.
        if straight_dir == 0:
            ring = [grid[0][0], grid[0][1]]
        else:
            ring = [grid[0][0], grid[1][0]]
        k = area_correction_factor(ring, axis)
        if abs(k - 1.0) > 1e-9:
            for i in range(nu + 1):
                for j in range(nv + 1):
                    grid[i][j] = scale_radially(grid[i][j], axis, k)

    out = []
    for i in range(nu):
        for j in range(nv):
            uc = (us[i] + us[i + 1]) / 2.0
            vc = (vs[j] + vs[j + 1]) / 2.0
            try:
                if face.IsPointOnFace(uc, vc) == rg.PointFaceRelation.Exterior:
                    continue          # facet centre falls in a trimmed hole
            except Exception:
                pass
            n = face_normal(face, uc, vc)
            if n.Z < min_z:
                continue              # per-facet, not once per face
            corners = [grid[i][j], grid[i + 1][j],
                       grid[i + 1][j + 1], grid[i][j + 1]]
            out.extend(corner_breps(corners, tol))
    return out


def facet_double(face, n_target, min_z, tol):
    """Coarse mesh for genuinely doubly-curved faces. MaximumEdgeLength is
    driven off the facet budget rather than a quality preset, and meshing
    (unlike a raw uv grid) respects the trim boundary."""
    dup = face.DuplicateFace(False)
    if dup is None:
        return []

    area = 0.0
    try:
        amp = rg.AreaMassProperties.Compute(dup)
        if amp:
            area = abs(amp.Area)
    except Exception:
        area = 0.0
    if area <= 0.0 or n_target < 1:
        return []

    edge = math.sqrt(area / float(n_target)) * 1.2

    mp = rg.MeshingParameters()
    mp.MaximumEdgeLength = edge
    mp.MinimumEdgeLength = edge * 0.5
    mp.SimplePlanes = True
    mp.RefineGrid = False
    mp.JaggedSeams = True
    mp.GridAmplification = 0.0
    mp.Tolerance = max(tol * 50.0, edge * 0.05)

    try:
        meshes = rg.Mesh.CreateFromBrep(dup, mp)
    except Exception:
        meshes = None
    if not meshes:
        return []

    combined = rg.Mesh()
    for m in meshes:
        if m is not None:
            combined.Append(m)
    if combined.Faces.Count == 0:
        return []

    try:
        combined.Faces.ConvertTrianglesToQuads(
            math.radians(2.0), 0.85)
    except Exception:
        pass
    try:
        combined.FaceNormals.ComputeFaceNormals()
    except Exception:
        pass

    out = []
    for fi in range(combined.Faces.Count):
        try:
            n = combined.FaceNormals[fi]
        except Exception:
            n = rg.Vector3d.ZAxis
        if n.Z < min_z:
            continue
        mf = combined.Faces[fi]
        pts = [rg.Point3d(combined.Vertices[mf.A]),
               rg.Point3d(combined.Vertices[mf.B]),
               rg.Point3d(combined.Vertices[mf.C])]
        if mf.IsQuad:
            pts.append(rg.Point3d(combined.Vertices[mf.D]))
        out.extend(corner_breps(pts, tol))
    return out


def as_brep(item):
    """A Brep from whatever Element Geometry hands over (Brep, Extrusion,
    goo wrapper), else None: meshes and curves can't be cleaned."""
    item = getattr(item, "Value", item) if not isinstance(item, rg.GeometryBase) else item
    if isinstance(item, rg.Brep):
        return item
    if isinstance(item, rg.Extrusion):
        return item.ToBrep()
    return None


def branches(data):
    """The input as a list of branches (lists of Breps): one per tree branch
    for Tree access, one per item for a plain list. Anything that isn't a
    Brep is counted in SKIPPED."""
    if data is None:
        return []
    if hasattr(data, "Paths") and hasattr(data, "Branch"):
        groups = [list(data.Branch(path)) for path in data.Paths]
    elif isinstance(data, (list, tuple)) or hasattr(data, "__iter__") and not hasattr(data, "Faces"):
        groups = [x if isinstance(x, (list, tuple)) else [x] for x in data]
    else:
        groups = [[data]]
    out = []
    for group in groups:
        found = []
        for item in group:
            brep = as_brep(item)
            if brep is None:
                if item is not None:
                    SKIPPED[0] += 1
            else:
                found.append(brep)
        out.append(found)
    return out


SKIPPED = [0]


# ── Extract upward faces ────────────────────────────────────────────────────

planar_faces = []
curved = []          # (face, kind, straight_dir, area)
kept = 0
skipped = 0
n_planar_src = 0
n_ruled_src = 0
n_double_src = 0

for brep in [b for group in branches(breps) for b in group]:
    for fi in range(brep.Faces.Count):
        bf = brep.Faces[fi]

        kind, straight_dir = ('planar', None)
        if DO_FACET:
            kind, straight_dir = classify_face(bf, TOL)

        if kind == 'planar':
            n_planar_src += 1
            u_mid = bf.Domain(0).Mid
            v_mid = bf.Domain(1).Mid
            normal = face_normal(bf, u_mid, v_mid)
            if normal.Z >= MIN_Z:
                face_brep = bf.DuplicateFace(False)
                if face_brep:
                    planar_faces.append(face_brep)
                    kept += 1
            else:
                skipped += 1
            continue

        if kind == 'ruled':
            n_ruled_src += 1
        else:
            n_double_src += 1

        area = 0.0
        try:
            dup = bf.DuplicateFace(False)
            amp = rg.AreaMassProperties.Compute(dup) if dup else None
            if amp:
                area = abs(amp.Area)
        except Exception:
            area = 0.0
        curved.append((bf, kind, straight_dir, area))

# ── Allocate the facet budget globally, by area ─────────────────────────────

facet_faces = []
alloc_log = []

if curved:
    total_area = sum(c[3] for c in curved)
    budget = max(MAX_FACES - len(planar_faces), MIN_SEG * len(curved))

    def allocate(scale):
        out = []
        for (face, kind, sd, area) in curved:
            share = (area / total_area) if total_area > 0 else \
                    (1.0 / len(curved))
            raw = budget * share * scale
            if kind == 'ruled':
                n = int(round(raw))
                n = max(MIN_SEG, min(MAX_SEG, n))
            else:
                n = int(round(raw))
                n = max(MIN_SEG * 2, min(MAX_SEG * 4, n))
            out.append(n)
        return out

    counts = allocate(1.0)
    est = sum(counts)
    if est > budget and est > 0:
        counts = allocate(float(budget) / float(est))

    for idx, (face, kind, sd, area) in enumerate(curved):
        n = counts[idx]
        if kind == 'ruled':
            fs = facet_ruled(face, n, sd, MIN_Z, TOL, AREA_CORRECT)
        else:
            fs = facet_double(face, n, MIN_Z, TOL)
        facet_faces.extend(fs)
        alloc_log.append("  {} face: area {:.1f}, {} seg -> {} facets".format(
            kind, area, n, len(fs)))

n_raw = len(planar_faces)
n_facet_raw = len(facet_faces)

# Planar and facet-derived faces are cleaned separately so the facet tags
# survive: the cap filter never sees a facet, in either role.
if DO_MERGE:
    planar_faces = merge_coplanar_faces(planar_faces, TOL)
    if facet_faces:
        facet_faces = merge_coplanar_faces(facet_faces, TOL)
n_merged = len(planar_faces)

if DO_FILTER:
    planar_faces = filter_floating_caps(planar_faces, TOL, COS_TOL, COVER_TOL)
n_final = len(planar_faces)

result_faces = planar_faces + facet_faces

print("Source faces: {} planar, {} singly-curved, {} doubly-curved".format(
    n_planar_src, n_ruled_src, n_double_src))
if SKIPPED[0]:
    print("Skipped {} item(s) that aren't Breps (meshes, curves)".format(SKIPPED[0]))
print("Normals: {}".format(
    "orientation-corrected" if ORIENTED else "raw NormalAt (dedupe-friendly)"))
print("Upward planar faces: {} kept, {} skipped".format(kept, skipped))
print("Cleaning: {} raw -> {} after merge -> {} after cap filter "
      "({} duplicate/cap face(s) dropped)".format(
          n_raw, n_merged, n_final, n_merged - n_final))
if alloc_log:
    print("Facet budget ({} available):".format(
        max(MAX_FACES - n_raw, 0)))
    for line in alloc_log:
        print(line)
    print("Facets: {} raw -> {} after merge".format(
        n_facet_raw, len(facet_faces)))
print("TOTAL OUT: {} faces (ceiling {})".format(
    len(result_faces), MAX_FACES))
if len(result_faces) > MAX_FACES:
    print("WARNING: over ceiling by {} faces".format(
        len(result_faces) - MAX_FACES))

a = result_faces