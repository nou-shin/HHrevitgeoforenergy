#! python3
"""
ROOF_SrfClean2 (EZ_TrimCoveredShades)
-------------------------------------
Delete the portions of roof shade geometry that coincide with a face of zone
massing, so the same patch of roof is not modelled twice (once as the zone's
roof surface, once as a shade).

Rhino 8 Grasshopper Python 3 component.

COMPONENT SETUP
    Input   S     Brep   Access = LIST   roof shade surfaces
    Input   M     Brep   Access = LIST   final massing of roof-attached zones
    Input   run   bool   Access = ITEM
    Input   d     float  Access = ITEM   (optional) how far a massing face may
                                         sit off the roof plane and still count
                                         as touching it, model units. Default
                                         is 10x document tolerance.

    Output  A     kept shade geometry
    Output  B     deleted pieces (bake to inspect)
    Output  L     log

METHOD
    Everything is done face to face, in the plane of each roof face. No solid
    splitting and no point-in-solid tests.

    1. Gate by massing-solid bbox, then by face normal and face bbox. Boundary
       loops (outer + holes) are only built for faces that pass, and cached.
    2. For each planar shade face, find the massing faces that are coplanar
       with it: parallel normal (either sign), every outer-loop vertex within
       d of the shade plane, overlapping bbox. A shade face with no such face
       is passed through untouched - this is the fast path for most faces.
    3. Project the candidates' loops onto the shade plane and split the shade
       face with them. Splitting a planar face with curves lying in its own
       plane is a 2D operation, so there is no coincidence problem.
    4. Classify each piece by a point strictly inside it, tested for 2D
       containment against the candidate regions in the shade plane.
         inside a massing face  -> roof surface already there -> delete
         outside all of them    -> keep
    5. Verify before deleting anything:
         - piece areas add up to the original face area
         - no candidate boundary passes through the interior of a piece
           (otherwise the split failed and a piece straddles the edge)
         - deleted pieces have no boundary point outside every candidate,
           kept pieces have no boundary point inside any candidate
       If any check fails, the original face is kept whole and the failure
       is logged. A face is never cut on an unverified split.
       Slivers narrower than 10 x tol left by the split are always deleted;
       kept, each would be an isolated extra shade. The width is not tied to
       d, so raising d never eats into a genuine narrow overhang.
    6. Rejoin and coplanar-merge the kept faces of each shade so trimming does
       not inflate the face count.

SCOPE
    Only roof that touches a massing face is removed. Roof that passes
    through the interior of a zone without touching any of its faces is
    left alone. Non-planar shade faces are passed through and logged;
    ROOF_SrfClean facetizes curved roofs upstream.
"""

import math

import Rhino
import Rhino.Geometry as rg
from System.Collections.Generic import List

# --------------------------------------------------------------------------
# CONFIG
# --------------------------------------------------------------------------

COPLANAR_FACTOR = 10.0    # default d, * doc tolerance
ANGLE_TOL_DEG = 1.0       # max angle between shade and massing face normals
CONTAIN_FACTOR = 2.0      # 2D containment tolerance, * doc tolerance
SLIVER_FACTOR = 10.0      # pieces narrower than this * tol are slivers
AREA_REL_TOL = 1e-4       # allowed relative area loss across a split
EDGE_SAMPLES = 8          # samples per boundary segment during verification
INTERIOR_TRIES = 5        # mesh triangles tried when picking an interior point


def document_tolerance():
    try:
        t = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
        if t and t > 0:
            return t
    except Exception:
        pass
    return 0.001


def as_brep(obj):
    """Unwrap GH wrappers, Extrusions and Surfaces into a Brep."""
    if obj is None:
        return None
    if isinstance(obj, rg.Brep):
        return obj
    val = getattr(obj, "Value", None)
    if val is not None and val is not obj:
        return as_brep(val)
    if isinstance(obj, rg.Extrusion):
        return obj.ToBrep(True)
    if isinstance(obj, rg.Surface):
        return obj.ToBrep()
    return None


def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


def fast_area(b):
    if b is None:
        return 0.0
    try:
        return abs(b.GetArea())
    except Exception:
        return 0.0


def face_plane(face, tol):
    try:
        ok, pl = face.TryGetPlane(tol)
    except Exception:
        return None
    return pl if ok else None


def face_loops(face):
    """(outer, [inner, ...]) boundary curves of a face, or (None, [])."""
    outer = None
    inners = []
    for loop in face.Loops:
        try:
            crv = loop.To3dCurve()
        except Exception:
            crv = None
        if crv is None or not crv.IsClosed:
            continue
        if loop.LoopType == rg.BrepLoopType.Outer:
            outer = crv
        elif loop.LoopType == rg.BrepLoopType.Inner:
            inners.append(crv)
    return outer, inners


def sample_curve(crv):
    """Segment end points plus EDGE_SAMPLES points along each segment."""
    pts = []
    try:
        segs = crv.DuplicateSegments() or [crv]
    except Exception:
        segs = [crv]
    for seg in segs:
        dom = seg.Domain
        for k in range(EDGE_SAMPLES + 1):
            pts.append(seg.PointAt(dom.ParameterAt(k / float(EDGE_SAMPLES))))
    return pts


def project(crv, xform):
    c = crv.DuplicateCurve()
    c.Transform(xform)
    return c


# --------------------------------------------------------------------------
# 2D regions in a shade plane
# --------------------------------------------------------------------------

IN, EDGE, OUT = 1, 0, -1


def region_relation(pt, outer, inners, plane, tol):
    """Where pt sits relative to the region bounded by outer minus inners."""
    r = outer.Contains(pt, plane, tol)
    if r == rg.PointContainment.Outside:
        return OUT
    if r != rg.PointContainment.Inside:
        return EDGE
    for h in inners:
        r = h.Contains(pt, plane, tol)
        if r == rg.PointContainment.Inside:
            return OUT
        if r != rg.PointContainment.Outside:
            return EDGE
    return IN


def interior_points(piece):
    """Centroids of the piece's largest mesh triangles. On a planar trimmed
    face these lie strictly inside the face, unlike the area centroid, which
    can fall outside a concave piece or on its boundary."""
    try:
        meshes = rg.Mesh.CreateFromBrep(piece, rg.MeshingParameters.FastRenderMesh)
    except Exception:
        meshes = None
    tris = []
    for m in meshes or []:
        m.Faces.ConvertQuadsToTriangles()
        v = m.Vertices
        for f in m.Faces:
            a = rg.Point3d(v[f.A])
            b = rg.Point3d(v[f.B])
            c = rg.Point3d(v[f.C])
            area = rg.Vector3d.CrossProduct(b - a, c - a).Length
            tris.append((area, rg.Point3d((a.X + b.X + c.X) / 3.0,
                                          (a.Y + b.Y + c.Y) / 3.0,
                                          (a.Z + b.Z + c.Z) / 3.0)))
    tris.sort(key=lambda t: -t[0])
    return [p for _, p in tris[:INTERIOR_TRIES]]


# --------------------------------------------------------------------------
# massing faces
# --------------------------------------------------------------------------

def box_tuple(bb):
    return (bb.Min.X, bb.Min.Y, bb.Min.Z, bb.Max.X, bb.Max.Y, bb.Max.Z)


def tuples_overlap(a, b, pad):
    return (a[3] + pad >= b[0] and b[3] + pad >= a[0] and
            a[4] + pad >= b[1] and b[4] + pad >= a[1] and
            a[5] + pad >= b[2] and b[5] + pad >= a[2])


def collect_massing(massing):
    """Per solid: bbox as floats, faces filled in on first use."""
    out = []
    for m in massing:
        bb = m.GetBoundingBox(True)
        if bb.IsValid:
            out.append({"brep": m, "box": box_tuple(bb), "faces": None})
    return out


def solid_faces(ms, tol):
    """Planar faces of one massing solid, with normal and bbox as floats so
    the candidate filters run in plain Python. Loops are built later, only
    for faces that pass those filters."""
    if ms["faces"] is None:
        faces = []
        for face in ms["brep"].Faces:
            pl = face_plane(face, tol)
            if pl is None:
                continue
            n = pl.Normal
            faces.append({"face": face, "normal": (n.X, n.Y, n.Z),
                          "box": box_tuple(face.GetBoundingBox(True)),
                          "outer": None})
        ms["faces"] = faces
    return ms["faces"]


def face_detail(mf):
    """Loops and outer-loop vertices of a massing face, cached. Returns False
    if the face has no usable outer loop."""
    if mf["outer"] is None:
        outer, inners = face_loops(mf["face"])
        if outer is None:
            mf["outer"] = False
            return False
        try:
            segs = outer.DuplicateSegments() or [outer]
        except Exception:
            segs = [outer]
        mf["outer"] = outer
        mf["inners"] = inners
        mf["verts"] = [c.PointAtStart for c in segs]
    return mf["outer"] is not False


def find_candidates(plane, sbox, mass, cos_tol, dist, tol):
    n = plane.Normal
    nx, ny, nz = n.X, n.Y, n.Z
    pad = dist + tol
    hits = []
    for ms in mass:
        if not tuples_overlap(sbox, ms["box"], pad):
            continue
        for mf in solid_faces(ms, tol):
            mn = mf["normal"]
            if abs(nx * mn[0] + ny * mn[1] + nz * mn[2]) < cos_tol:
                continue
            if not tuples_overlap(sbox, mf["box"], pad):
                continue
            if not face_detail(mf):
                continue
            if any(abs(plane.DistanceTo(p)) > dist for p in mf["verts"]):
                continue
            hits.append(mf)
    return hits


# --------------------------------------------------------------------------
# per shade face
# --------------------------------------------------------------------------

def split_face(fb, curves, tol):
    """Pieces of the single-face brep fb split by curves in its plane."""
    arr = List[rg.Curve]()
    for c in curves:
        arr.Add(c)
    try:
        res = fb.Faces[0].Split(arr, tol)
    except Exception:
        res = None
    if res is None or res.Faces.Count == 0:
        return [fb]
    return [res.Faces[i].DuplicateFace(False) for i in range(res.Faces.Count)]


def piece_regions(piece):
    out = []
    for face in piece.Faces:
        outer, inners = face_loops(face)
        if outer is not None:
            out.append((outer, inners))
    return out


def trim_face(fb, plane, cands, tol, ctol, sliver_w):
    """Split one planar shade face by coplanar massing faces and classify.
    Returns (kept, deleted, error). On error both lists are None and the
    caller keeps the face whole."""
    xform = rg.Transform.PlanarProjection(plane)
    regions = []
    cutters = []
    for mf in cands:
        o = project(mf["outer"], xform)
        hs = [project(h, xform) for h in mf["inners"]]
        regions.append((o, hs))
        cutters.append(o)
        cutters.extend(hs)

    pieces = split_face(fb, cutters, tol)

    # area must survive the split
    a0 = fast_area(fb)
    a1 = sum(fast_area(p) for p in pieces)
    if abs(a1 - a0) > max(a0 * AREA_REL_TOL, tol * tol):
        return None, None, "split lost area (%.4f of %.4f)" % (a1, a0)

    infos = []
    for p in pieces:
        area = fast_area(p)
        perim = sum(e.GetLength() for e in p.Edges)
        sliver = (len(pieces) > 1 and perim > 0 and
                  (2.0 * area / perim) < sliver_w)
        bb = p.GetBoundingBox(True)
        bb.Inflate(ctol)
        infos.append({"brep": p, "sliver": sliver, "bbox": bb,
                      "regions": piece_regions(p)})

    # no candidate boundary may pass through a piece's interior
    for o, hs in regions:
        for crv in [o] + hs:
            for pt in sample_curve(crv):
                for info in infos:
                    if info["sliver"] or not info["bbox"].Contains(pt):
                        continue
                    for po, phs in info["regions"]:
                        if region_relation(pt, po, phs, plane, ctol) == IN:
                            return None, None, "massing edge crosses a piece"

    kept = []
    deleted = []
    for info in infos:
        p = info["brep"]
        if info["sliver"]:
            # A strip below modelling resolution, typically left along a
            # flush eave or gable. Kept, it would be an isolated extra shade.
            deleted.append(p)
            continue
        covered = None
        for pt in interior_points(p):
            rels = [region_relation(pt, o, hs, plane, ctol) for o, hs in regions]
            if IN in rels:
                covered = True
                break
            if EDGE not in rels:
                covered = False
                break
        if covered is None:
            return None, None, "piece could not be classified"

        for e in p.Edges:
            for pt in sample_curve(e):
                rels = [region_relation(pt, o, hs, plane, ctol)
                        for o, hs in regions]
                if covered and all(r == OUT for r in rels):
                    return None, None, "deleted piece leaves its massing face"
                if not covered and IN in rels:
                    return None, None, "kept piece overlaps a massing face"

        (deleted if covered else kept).append(p)

    if not deleted:
        return [fb], [], None       # nothing to remove, keep the face unsplit
    return kept, deleted, None


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

A = []
B = []
L = []

if run and S and M:
    TOL = document_tolerance()
    DIST = float(opt("d", TOL * COPLANAR_FACTOR))
    CTOL = TOL * CONTAIN_FACTOR
    COS_TOL = math.cos(math.radians(ANGLE_TOL_DEG))

    shades = [b for b in (as_brep(s) for s in S) if b is not None]
    massing = [b for b in (as_brep(m) for m in M) if b is not None]
    SLIVER_W = SLIVER_FACTOR * TOL
    mass = collect_massing(massing)

    L.append("shades in: %d, massing solids: %d, d: %.4f"
             % (len(shades), len(massing), DIST))

    n_faces = 0
    n_clear = 0
    n_trimmed = 0
    n_removed = 0
    n_nonplanar = 0
    failures = []

    for si, shade in enumerate(shades):
        faces_out = []
        changed = False
        for fi in range(shade.Faces.Count):
            n_faces += 1
            face = shade.Faces[fi]
            fb = face.DuplicateFace(False)
            plane = face_plane(face, TOL)
            if plane is None:
                n_nonplanar += 1
                faces_out.append(fb)
                continue

            cands = find_candidates(plane, box_tuple(fb.GetBoundingBox(True)),
                                    mass, COS_TOL, DIST, TOL)
            if not cands:
                n_clear += 1
                faces_out.append(fb)
                continue

            kept, deleted, err = trim_face(fb, plane, cands, TOL, CTOL,
                                           SLIVER_W)
            if err:
                failures.append("shade %d face %d: %s - kept whole"
                                % (si, fi, err))
                faces_out.append(fb)
                continue

            if deleted:
                changed = True
                B.extend(deleted)
                if kept:
                    n_trimmed += 1
                else:
                    n_removed += 1
            faces_out.extend(kept)

        if not changed:
            A.append(shade)          # untouched, pass the original through
            continue
        if not faces_out:
            continue

        try:
            jb = rg.Brep.JoinBreps(faces_out, TOL)
            joined = list(jb) if jb else faces_out
        except Exception:
            joined = faces_out
        for j in joined:
            try:
                j.MergeCoplanarFaces(TOL)
            except Exception:
                pass
            A.append(j)

    L.append("%d shade face(s): %d clear of massing, %d trimmed, "
             "%d removed entirely" % (n_faces, n_clear, n_trimmed, n_removed))
    L.append("kept %d shade(s), deleted %d piece(s)" % (len(A), len(B)))
    if n_nonplanar:
        L.append("%d non-planar shade face(s) passed through untouched"
                 % n_nonplanar)
    if failures:
        L.append("WARNING %d face(s) failed verification and were kept whole:"
                 % len(failures))
        L.extend("  " + f for f in failures)
    if not B and not failures:
        L.append("no shade face touches a massing face - if zones do reach "
                 "the roof, raise d")

    for line in L:
        print(line)
