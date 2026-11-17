"""
EZ_TrimCoveredShades
--------------------
Delete the portions of roof shade geometry that sit directly on top of zone
massing, keeping only genuine overhangs.

GHPython (IronPython 2.7) component.

COMPONENT SETUP
    Input   S     Brep   Access = LIST   roof shade surfaces
    Input   M     Brep   Access = LIST   final massing of roof-attached zones
    Input   run   bool   Access = ITEM

    Output  A     kept shade geometry (overhangs)
    Output  B     deleted pieces (bake to inspect)
    Output  L     log

METHOD
    1. Split each shade against the massing solids. Splitting an open surface
       with a solid is better behaved than a solid-solid difference, so this is
       the primary path.
    2. If a shade comes back unsplit but its bounding box overlaps the massing,
       the coincident top face probably defeated the intersection. Fall back to
       cutting with VERTICAL surfaces built from the massing's plan section:
       a vertical surface crosses a sloped roof transversally, so there is no
       coincidence anywhere in that intersection.
    3. Classify each piece by dropping a test point slightly BELOW a point on
       the piece and asking whether it lands inside any massing solid.
         inside  -> the zone was brought up to the roof here -> delete
         outside -> nothing beneath it -> overhang -> keep
    4. Rejoin and coplanar-merge the kept pieces of each shade so trimming does
       not inflate the face count.

WHY THE POINT IS DROPPED RATHER THAN TESTED DIRECTLY
    A coplanar piece's own centroid lies exactly ON the massing surface, where
    IsPointInside is a coin flip: strictlyIn=True says outside, False says
    inside, and neither is wrong. Decided per piece, that scatters kept and
    deleted pieces across what should be a uniform region. Dropping the point
    clear of the surface first turns the question into one with real clearance
    on both sides.
"""

import Rhino
import Rhino.Geometry as rg
import scriptcontext as sc
from System.Collections.Generic import List

# --------------------------------------------------------------------------
# CONFIG
# --------------------------------------------------------------------------

DROP_FACTOR = 50.0        # test point drop below the surface, * doc tolerance
DROP_MIN = 0.005          # absolute floor on that drop, model units
BBOX_PAD_FACTOR = 10.0    # bbox padding when matching shades to massing
CUTTER_OVERSHOOT = 2.0    # vertical cutter extension beyond the shade, * height


def document_tolerance():
    try:
        t = sc.doc.ModelAbsoluteTolerance
        if t and t > 0:
            return t
    except Exception:
        pass
    try:
        return Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
    except Exception:
        return 0.001


def as_brep(obj):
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


def boxes_overlap(a, b, pad):
    if a is None or b is None or not a.IsValid or not b.IsValid:
        return False
    if a.Max.X + pad < b.Min.X or b.Max.X + pad < a.Min.X:
        return False
    if a.Max.Y + pad < b.Min.Y or b.Max.Y + pad < a.Min.Y:
        return False
    if a.Max.Z + pad < b.Min.Z or b.Max.Z + pad < a.Min.Z:
        return False
    return True


def point_on_brep(b):
    """A point that genuinely lies on the piece. The area centroid can fall
    outside a concave piece, so it is pulled back onto the surface."""
    try:
        amp = rg.AreaMassProperties.Compute(b)
        cen = amp.Centroid if amp else b.GetBoundingBox(True).Center
    except Exception:
        cen = b.GetBoundingBox(True).Center
    try:
        cp = b.ClosestPoint(cen)
        if cp is not None:
            return cp
    except Exception:
        pass
    return cen


# --------------------------------------------------------------------------
# vertical cutters, fallback path
# --------------------------------------------------------------------------

def build_vertical_cutters(massing, z_low, z_high, tol):
    """Plan section of each massing solid, extruded vertically. A vertical
    surface meets a sloped roof face transversally, so the coincident top face
    never enters the intersection."""
    cutters = []
    for m in massing:
        bb = m.GetBoundingBox(True)
        if not bb.IsValid:
            continue
        z_mid = (bb.Min.Z + bb.Max.Z) * 0.5
        plane = rg.Plane(rg.Point3d(0, 0, z_mid), rg.Vector3d.ZAxis)
        try:
            sections = rg.Brep.CreateContourCurves(m, plane)
        except Exception:
            sections = None
        if not sections:
            continue

        joined = rg.Curve.JoinCurves(list(sections), tol * 2.0)
        for crv in (joined or sections):
            if crv is None:
                continue
            height = (z_high - z_low)
            base = crv.DuplicateCurve()
            base.Translate(rg.Vector3d(0, 0, z_low - z_mid))
            try:
                ext = rg.Surface.CreateExtrusion(
                    base, rg.Vector3d(0, 0, height))
                if ext is not None:
                    cb = ext.ToBrep()
                    if cb is not None:
                        cutters.append(cb)
            except Exception:
                continue
    return cutters


# --------------------------------------------------------------------------
# splitting and classification
# --------------------------------------------------------------------------

def split_by(shade, cutters, tol):
    """Split sequentially, accumulating pieces. Returns None if nothing cut."""
    pieces = [shade]
    any_cut = False
    for cutter in cutters:
        cb = cutter.GetBoundingBox(True)
        next_pieces = []
        for p in pieces:
            if not boxes_overlap(p.GetBoundingBox(True), cb, tol * BBOX_PAD_FACTOR):
                next_pieces.append(p)
                continue
            try:
                res = shade_split(p, cutter, tol)
            except Exception:
                res = None
            if res and len(res) > 1:
                next_pieces.extend(res)
                any_cut = True
            else:
                next_pieces.append(p)
        pieces = next_pieces
    return pieces if any_cut else None


def shade_split(brep, cutter, tol):
    try:
        res = brep.Split(cutter, tol)
    except Exception:
        return None
    if res is None:
        return None
    out = [p for p in res if p is not None]
    return out if out else None


def is_covered(piece, massing, mass_boxes, drop, tol):
    """True when the piece sits directly on massing and should be deleted."""
    pt = point_on_brep(piece)
    test = rg.Point3d(pt.X, pt.Y, pt.Z - drop)
    for i, m in enumerate(massing):
        bb = mass_boxes[i]
        if not bb.IsValid:
            continue
        if test.X < bb.Min.X - tol or test.X > bb.Max.X + tol:
            continue
        if test.Y < bb.Min.Y - tol or test.Y > bb.Max.Y + tol:
            continue
        if test.Z < bb.Min.Z - tol or test.Z > bb.Max.Z + tol:
            continue
        try:
            if m.IsPointInside(test, tol, False):
                return True
        except Exception:
            continue
    return False


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

A = []
B = []
L = []

if run and S and M:
    TOL = document_tolerance()
    DROP = max(TOL * DROP_FACTOR, DROP_MIN)

    shades = [b for b in (as_brep(s) for s in S) if b is not None]
    massing = [b for b in (as_brep(m) for m in M) if b is not None]
    mass_boxes = [m.GetBoundingBox(True) for m in massing]

    L.append("shades in: %d, massing solids: %d, drop: %.4f"
             % (len(shades), len(massing), DROP))

    # Vertical cutters are built lazily, only if a shade resists splitting.
    cutters = [None]

    def get_cutters():
        if cutters[0] is None:
            z_low = min(bb.Min.Z for bb in mass_boxes) - 1.0
            z_high = max(bb.Max.Z for bb in mass_boxes)
            for s in shades:
                sb = s.GetBoundingBox(True)
                if sb.IsValid:
                    z_high = max(z_high, sb.Max.Z)
            span = (z_high - z_low) * CUTTER_OVERSHOOT
            cutters[0] = build_vertical_cutters(
                massing, z_low, z_low + span, TOL)
            L.append("built %d vertical cutter(s)" % len(cutters[0]))
        return cutters[0]

    n_untouched = 0
    n_fallback = 0
    n_whole_deleted = 0
    n_trimmed = 0

    for si, shade in enumerate(shades):
        sb = shade.GetBoundingBox(True)

        near = [i for i in range(len(massing))
                if boxes_overlap(sb, mass_boxes[i], TOL * BBOX_PAD_FACTOR)]
        if not near:
            A.append(shade)          # nowhere near any zone, keep as is
            n_untouched += 1
            continue

        pieces = split_by(shade, [massing[i] for i in near], TOL)

        if pieces is None:
            # Unsplit despite overlapping massing: likely the coincident top
            # face. Retry with vertical cutters, which avoid it entirely.
            vc = get_cutters()
            if vc:
                pieces = split_by(shade, vc, TOL)
                if pieces is not None:
                    n_fallback += 1
        if pieces is None:
            pieces = [shade]

        keep = []
        for p in pieces:
            if is_covered(p, massing, mass_boxes, DROP, TOL):
                B.append(p)
            else:
                keep.append(p)

        if not keep:
            n_whole_deleted += 1
            continue

        if len(keep) < len(pieces):
            n_trimmed += 1

        if len(keep) == 1:
            joined = keep
        else:
            try:
                jb = rg.Brep.JoinBreps(keep, TOL)
                joined = list(jb) if jb else keep
            except Exception:
                joined = keep

        for j in joined:
            try:
                j.MergeCoplanarFaces(TOL)
            except Exception:
                pass
            A.append(j)

    L.append("kept %d, deleted %d piece(s)" % (len(A), len(B)))
    L.append("%d shade(s) clear of massing, %d trimmed, %d removed entirely"
             % (n_untouched, n_trimmed, n_whole_deleted))
    if n_fallback:
        L.append("%d shade(s) needed the vertical-cutter fallback" % n_fallback)

    for line in L:
        print(line)