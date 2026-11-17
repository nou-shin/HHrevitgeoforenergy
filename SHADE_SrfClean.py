#! python3
import math
import Rhino
import Rhino.Geometry as rg
from System.Collections.Generic import List

# First stop for every shade (shades from CFG_SelectionSets). Sorts them by
# shape, not by Revit category, since a roof is often modelled as a floor
# and a fin as a wall:
#
#  roof-like - more of the surface area faces up or down (any slope with a
#              normal Z of at least min_z_component, as in ROOF_SrfClean)
#              than sideways: roofs, floors used as roofs, canopy slabs.
#              Passed out untouched on `roofs`, for ROOF_SrfClean and the
#              roof constraint.
#  vertical  - the rest: fins, walls, screens. ROOF_SrfClean's upward-face
#              filter would throw these away, so they are cleaned here, in
#              any orientation, down to the surface that matters for shading:
#
#  0. Flat faces: faces within about 25 degrees of horizontal (normal Z of
#     flat_z or more: tops, bottoms, caps, ledges) are dropped. They are a
#     small share of a vertical element and do little for its shading.
#  1. Twin faces: of two parallel faces at most max_thickness apart that
#     overlap (the two sides of a fin or slab), the larger is kept.
#  2. Thin sides: a face no wider than max_thickness, square to a face that
#     kept its twin and touching it (the edges and ends of a fin), is
#     dropped.
#  3. Coplanar faces that touch are merged into one, as in ROOF_SrfClean.
#  4. Box: an element still left with more than max_faces faces (a column
#     with mouldings, a round column, a fin with a profiled edge) is
#     replaced by its snuggest oriented bounding box, which goes through 1-3
#     again, but only when the element fills at least min_fill of that box.
#     Shapes that don't fill their box (an L-bracket, a sculpture, anything
#     open with no volume) keep their cleaned faces. The box is tried
#     aligned to the world and to each large planar face, so tilted or
#     rotated elements get a box that follows them.
#
#  5. Gaps: across all the vertical shades, faces in the same plane (within
#     plane_tol) with at most max_gap between them are replaced by one
#     rectangle covering them, a row of fins by one panel, as long as the
#     faces fill at least gap_fill of the rectangle. The fill check keeps
#     the extra shading from the gaps small, and stops faces of different
#     heights or in an L from merging into a rectangle much bigger than them.
#
# Each element (tree branch) is cleaned on its own up to step 4. Anything thicker than
# max_thickness keeps all its faces. Curved faces pass through untouched
# unless the element is boxed.
#
# Inputs (no type hint):
# breps         - (Tree access) Element Geometry of all the shades, one
#                 branch per element: an element is sorted as a whole. A
#                 plain list works too, each item sorted on its own.
# min_z_component - (optional, Item) default 0.1, same as ROOF_SrfClean
# max_thickness - (optional, Item) thickest element still collapsed to one
#                 surface, model units. Default 2 ft.
# min_overlap   - (optional, Item) share of the smaller face two twins must
#                 overlap, 0-1. Default 0.5.
# angle_tol_deg - (optional, Item) parallel / square tolerance. Default 1.
# merge_coplanar - (optional, Item) default True.
# flat_z        - (optional, Item) normal Z from which a face counts as flat
#                 and is dropped, 0-1. Default 0.9. 1.01 keeps every face.
# max_faces     - (optional, Item) faces an element may keep before it is
#                 boxed, counted after flat faces are dropped. Default 6.
# min_fill      - (optional, Item) share of its box an element's volume must
#                 fill to be boxed, 0-1. Default 0.7 (a round column fills
#                 0.79). 1 or more turns boxing off.
# max_gap       - (optional, Item) widest gap bridged between faces in one
#                 plane, model units. Default 1 ft. 0 turns step 5 off.
# plane_tol     - (optional, Item) how far apart two faces' planes may be
#                 and still count as one plane. Default 3 in.
# gap_fill      - (optional, Item) share of the merged rectangle the faces
#                 must fill, 0-1. Default 0.8.
#
# Outputs:
# roofs   - roof-like breps, untouched, as one flat list: wire into
#           ROOF_SrfClean
# a       - the vertical shades, cleaned: wire into the export with the
#           ROOF_SrfClean / ROOF_SrfClean2 result
# dropped - faces removed from the vertical shades (bake to inspect)
# boxed   - the boxes that replaced elements (bake to compare)


def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


DOC = Rhino.RhinoDoc.ActiveDoc
TOL = DOC.ModelAbsoluteTolerance
FEET = Rhino.RhinoMath.UnitScale(Rhino.UnitSystem.Feet, DOC.ModelUnitSystem)
MAX_THICK = float(opt('max_thickness', 0) or 2.0 * FEET)
MIN_OVERLAP = float(opt('min_overlap', 0.5))
ANGLE_TOL = float(opt('angle_tol_deg', 1.0))
COS_TOL = math.cos(math.radians(ANGLE_TOL))
SIN_TOL = math.sin(math.radians(ANGLE_TOL))
DO_MERGE = bool(opt('merge_coplanar', True))
MIN_Z = float(opt('min_z_component', 0.0) or 0.1)
MAX_FACES = int(opt('max_faces', 6))
FLAT_Z = float(opt('flat_z', 0.9))
MIN_FILL = float(opt('min_fill', 0.7))
BOX_FRAME_FACES = 8   # largest planar faces tried as box orientations
MAX_GAP = float(opt('max_gap', 1.0 * FEET))
PLANE_TOL = float(opt('plane_tol', 0) or 0.25 * FEET)
GAP_FILL = float(opt('gap_fill', 0.8))
# Same planarity allowance as ROOF_SrfClean: imported Revit faces are often
# a hair off planar.
PLANAR_TOL = max(TOL * 20.0, 0.01)


class Face(object):
    def __init__(self, brep, plane, area, centroid, width, loop):
        self.brep = brep
        self.plane = plane
        self.area = area
        self.centroid = centroid
        self.width = width        # narrowest extent in its own plane
        self.loop = loop          # outer boundary, 3D
        self.box = brep.GetBoundingBox(True)
        self.paired = False       # kept a twin


def face_info(face_brep):
    """Face for a planar single-face brep, else None."""
    try:
        points = [v.Location for v in face_brep.Vertices]
        if len(points) < 3:
            return None
        rc, plane = rg.Plane.FitPlaneToPoints(points)
        if rc != rg.PlaneFitResult.Success:
            return None
        if max(abs(plane.DistanceTo(p)) for p in points) > PLANAR_TOL:
            return None
        amp = rg.AreaMassProperties.Compute(face_brep)
        if amp is None or amp.Area <= 0:
            return None
        local = face_brep.GetBoundingBox(plane)
        width = min(local.Max.X - local.Min.X, local.Max.Y - local.Min.Y)
        loop = face_brep.Faces[0].OuterLoop.To3dCurve()
        return Face(face_brep, plane, amp.Area, amp.Centroid, width, loop)
    except Exception:
        return None


def curve_area(curve):
    try:
        amp = rg.AreaMassProperties.Compute(curve)
        return amp.Area if amp else 0.0
    except Exception:
        return 0.0


def near(a, b, gap):
    """Bounding boxes within gap of each other."""
    return (a.box.Min.X - gap <= b.box.Max.X and b.box.Min.X - gap <= a.box.Max.X and
            a.box.Min.Y - gap <= b.box.Max.Y and b.box.Min.Y - gap <= a.box.Max.Y and
            a.box.Min.Z - gap <= b.box.Max.Z and b.box.Min.Z - gap <= a.box.Max.Z)


def overlap_share(a, b):
    """Share of the smaller face that overlaps the other, with a projected
    onto b's plane. 0 when it can't be worked out, so nothing is dropped on
    an error."""
    try:
        to_plane = rg.Transform.PlanarProjection(b.plane)
        ca = a.loop.DuplicateCurve()
        cb = b.loop.DuplicateCurve()
        ca.Transform(to_plane)
        cb.Transform(to_plane)
        for c in (ca, cb):
            if not c.IsClosed:
                c.MakeClosed(TOL)
        if not ca.IsClosed or not cb.IsClosed:
            return 0.0
        rel = rg.Curve.PlanarClosedCurveRelationship(ca, cb, b.plane, TOL)
        if rel == rg.RegionContainment.Disjoint:
            return 0.0
        if rel == rg.RegionContainment.AInsideB:
            shared = curve_area(ca)
        elif rel == rg.RegionContainment.BInsideA:
            shared = curve_area(cb)
        else:
            pieces = rg.Curve.CreateBooleanIntersection(ca, cb, TOL)
            shared = sum(curve_area(c) for c in pieces) if pieces else 0.0
        return shared / min(a.area, b.area)
    except Exception:
        return 0.0


def is_twin(face, other):
    if abs(face.plane.Normal * other.plane.Normal) < COS_TOL:
        return False
    if abs(other.plane.DistanceTo(face.centroid)) > MAX_THICK + TOL:
        return False
    if not near(face, other, MAX_THICK + TOL):
        return False
    return overlap_share(face, other) >= MIN_OVERLAP


def is_thin_side(face, paired):
    if face.width > MAX_THICK + TOL:
        return False
    for other in paired:
        if abs(face.plane.Normal * other.plane.Normal) > SIN_TOL:
            continue                      # not square to it
        if near(face, other, MAX_THICK + TOL):
            return True
    return False


def merge_coplanar_faces(faces):
    """Join touching coplanar faces into single faces; explode back."""
    if not faces:
        return faces
    lst = List[rg.Brep]()
    for f in faces:
        lst.Add(f)
    try:
        joined = rg.Brep.JoinBreps(lst, TOL)
        joined = list(joined) if joined else list(faces)
    except Exception:
        joined = list(faces)
    out = []
    for jb in joined:
        try:
            jb.MergeCoplanarFaces(TOL)
        except Exception:
            pass
        for fi in range(jb.Faces.Count):
            fb = jb.Faces[fi].DuplicateFace(False)
            if fb is not None:
                out.append(fb)
    return out


def face_area(face_brep):
    try:
        amp = rg.AreaMassProperties.Compute(face_brep)
        return abs(amp.Area) if amp else 0.0
    except Exception:
        return 0.0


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


def is_roof_like(element_breps):
    """More area facing up or down than sideways, over all of an element's
    breps. Normals are taken at each face's middle, so a curved face counts
    by its average direction."""
    flat = upright = 0.0
    for brep in element_breps:
        for fi in range(brep.Faces.Count):
            face = brep.Faces[fi]
            normal = face.NormalAt(face.Domain(0).Mid, face.Domain(1).Mid)
            normal.Unitize()
            area = face_area(face.DuplicateFace(False))
            if abs(normal.Z) >= MIN_Z:
                flat += area
            else:
                upright += area
    return flat >= upright


# ── Sort by element ─────────────────────────────────────────────────────────

roofs, vertical_elements = [], []
n_roof_elements = 0
for group in branches(breps):
    if not group:
        continue
    if is_roof_like(group):
        roofs.extend(group)
        n_roof_elements += 1
    else:
        vertical_elements.append(group)

def split_faces(element_breps):
    """(planar Face infos, curved face breps) of an element."""
    planar, curved = [], []
    for brep in element_breps:
        for fi in range(brep.Faces.Count):
            face_brep = brep.Faces[fi].DuplicateFace(False)
            if face_brep is None:
                continue
            info = face_info(face_brep)
            if info is None:
                curved.append(face_brep)
            else:
                planar.append(info)
    return planar, curved


def clean_faces(planar):
    """Steps 0-3 on one element's planar faces: (kept breps, dropped breps,
    flat faces dropped, twins dropped, thin sides dropped)."""
    dropped = [f.brep for f in planar if abs(f.plane.Normal.Z) >= FLAT_Z]
    n_flat = len(dropped)
    planar = [f for f in planar if abs(f.plane.Normal.Z) < FLAT_Z]
    kept = []
    # Largest first, so the bigger side of each pair is kept.
    for face in sorted(planar, key=lambda f: -f.area):
        twin = next((k for k in kept if is_twin(face, k)), None)
        if twin is None:
            kept.append(face)
        else:
            twin.paired = True
            dropped.append(face.brep)
    n_twins = len(dropped) - n_flat
    paired = [f for f in kept if f.paired]
    final = []
    for face in kept:
        if not face.paired and is_thin_side(face, paired):
            dropped.append(face.brep)
        else:
            final.append(face.brep)
    if DO_MERGE:
        final = merge_coplanar_faces(final)
    return final, dropped, n_flat, n_twins, len(dropped) - n_flat - n_twins


def solid_volume(element_breps):
    """Total volume, or None if any brep is open (no volume to compare)."""
    total = 0.0
    for brep in element_breps:
        if not brep.IsSolid:
            return None
        vmp = rg.VolumeMassProperties.Compute(brep)
        if vmp is None:
            return None
        total += abs(vmp.Volume)
    return total


def box_frames(planar):
    """World XY, then frames lined up with the largest planar faces: the
    face normal as one axis, world Z (or X for a flat face) squared to it
    as the other."""
    frames = [rg.Plane.WorldXY]
    for face in sorted(planar, key=lambda f: -f.area)[:BOX_FRAME_FACES]:
        normal = rg.Vector3d(face.plane.Normal)
        normal.Unitize()
        up = rg.Vector3d.ZAxis if abs(normal.Z) < 0.9 else rg.Vector3d.XAxis
        second = up - normal * (up * normal)
        if not second.Unitize():
            continue
        frames.append(rg.Plane(face.centroid, normal, second))
    return frames


def snug_box(element_breps, planar):
    """(Box, volume) of the smallest oriented bounding box over the frames."""
    best = None
    for frame in box_frames(planar):
        local = rg.BoundingBox.Empty
        for brep in element_breps:
            local = rg.BoundingBox.Union(local, brep.GetBoundingBox(frame))
        if not local.IsValid:
            continue
        box = rg.Box(frame, local)
        volume = abs(box.Volume)
        if volume > 0 and (best is None or volume < best[1]):
            best = (box, volume)
    return best


# ── Clean each vertical element ─────────────────────────────────────────────

a, dropped, boxed = [], [], []
n_src = n_flat = n_twins = n_sides = n_curved = n_boxed = n_unfilled = 0
for element in vertical_elements:
    planar, curved = split_faces(element)
    n_src += len(planar) + len(curved)
    faces, gone, flats, twins, sides = clean_faces(planar)
    faces = faces + curved
    if len(faces) > MAX_FACES and MIN_FILL < 1.0:
        volume = solid_volume(element)
        snug = snug_box(element, planar) if volume else None
        if snug is not None and volume / snug[1] >= MIN_FILL:
            box_brep = snug[0].ToBrep()
            box_planar, box_curved = split_faces([box_brep])
            faces, gone, flats, twins, sides = clean_faces(box_planar)
            boxed.append(box_brep)
            n_boxed += 1
            curved = []
        elif snug is not None:
            n_unfilled += 1
    n_curved += len(curved)
    n_flat += flats
    n_twins += twins
    n_sides += sides
    a.extend(faces)
    dropped.extend(gone)

# ── 5. Bridge gaps between faces in one plane ───────────────────────────────

def plane_key(face):
    """(unit normal pointing a fixed way, offset): faces on one plane get
    the same key, whichever side they face."""
    n = rg.Vector3d(face.plane.Normal)
    n.Unitize()
    # Flip so the first clearly non-zero component is positive.
    lead = next((c for c in (n.X, n.Y, n.Z) if abs(c) > 1e-6), 1.0)
    if lead < 0:
        n = rg.Vector3d(-n.X, -n.Y, -n.Z)
    return n, n * rg.Vector3d(face.centroid)


def same_plane(a, b):
    return abs(a[0] * b[0]) >= COS_TOL and abs(a[1] - b[1]) <= PLANE_TOL


def plane_frame(normal, origin):
    """Frame in the plane: x along the plane horizontally, y up it (for a
    vertical plane, world Z), so rectangles follow the fins' own edges."""
    x = rg.Vector3d.CrossProduct(rg.Vector3d.ZAxis, normal)
    if not x.Unitize():
        x = rg.Vector3d(rg.Vector3d.XAxis)
    y = rg.Vector3d.CrossProduct(normal, x)
    y.Unitize()
    return rg.Plane(origin, x, y)


class Patch(object):
    """Faces merged so far: their area and 2D extent in the plane's frame."""
    def __init__(self, faces, area, box):
        self.faces, self.area, self.box = faces, area, box


def gap_between(a, b):
    dx = max(b.box.Min.X - a.box.Max.X, a.box.Min.X - b.box.Max.X, 0.0)
    dy = max(b.box.Min.Y - a.box.Max.Y, a.box.Min.Y - b.box.Max.Y, 0.0)
    return max(dx, dy)


def joined_fill(a, b):
    box = rg.BoundingBox.Union(a.box, b.box)
    rect = (box.Max.X - box.Min.X) * (box.Max.Y - box.Min.Y)
    return (a.area + b.area) / rect if rect > 0 else 0.0, box


def bridge_gaps(face_breps):
    """(faces out, how many faces were merged away)."""
    infos, others = [], []
    for b in face_breps:
        info = face_info(b)
        (infos if info is not None else others).append(info or b)
    groups = []   # [(key, [Face])]
    for f in infos:
        key = plane_key(f)
        for g in groups:
            if same_plane(g[0], key):
                g[1].append(f)
                break
        else:
            groups.append((key, [f]))
    out, n_merged = list(others), 0
    for key, faces in groups:
        if len(faces) == 1:
            out.append(faces[0].brep)
            continue
        frame = plane_frame(key[0], faces[0].centroid)
        patches = [Patch([f], f.area, f.brep.GetBoundingBox(frame)) for f in faces]
        merged = True
        while merged and len(patches) > 1:
            merged = False
            best = None
            for i in range(len(patches)):
                for j in range(i + 1, len(patches)):
                    if gap_between(patches[i], patches[j]) > MAX_GAP:
                        continue
                    fill, box = joined_fill(patches[i], patches[j])
                    if fill >= GAP_FILL and (best is None or fill > best[0]):
                        best = (fill, i, j, box)
            if best is not None:
                fill, i, j, box = best
                joined = Patch(patches[i].faces + patches[j].faces,
                               patches[i].area + patches[j].area, box)
                patches = [p for k, p in enumerate(patches) if k not in (i, j)] + [joined]
                merged = True
        for patch in patches:
            if len(patch.faces) == 1:
                out.append(patch.faces[0].brep)
                continue
            b = patch.box
            corners = [frame.PointAt(x, y) for x, y in
                       ((b.Min.X, b.Min.Y), (b.Max.X, b.Min.Y),
                        (b.Max.X, b.Max.Y), (b.Min.X, b.Max.Y))]
            rect = rg.Brep.CreateFromCornerPoints(corners[0], corners[1], corners[2],
                                                  corners[3], TOL)
            if rect is None:
                out.extend(f.brep for f in patch.faces)
                continue
            out.append(rect)
            n_merged += len(patch.faces) - 1
    return out, n_merged


n_before_gaps = len(a)
n_gap_merged = 0
if MAX_GAP > 0:
    a, n_gap_merged = bridge_gaps(a)

print("Sorted {} shade element(s): {} roof-like ({} breps to `roofs`), {} vertical".format(
    n_roof_elements + len(vertical_elements), n_roof_elements, len(roofs),
    len(vertical_elements)))
if SKIPPED[0]:
    print("Skipped {} item(s) that aren't Breps (meshes, curves)".format(SKIPPED[0]))
print("Thickness limit {:.3f} (model units), overlap {:.0%}".format(MAX_THICK, MIN_OVERLAP))
print("Source faces: {}; dropped {} flat face(s), {} twin face(s) and {} thin side(s); "
      "{} curved kept".format(n_src, n_flat, n_twins, n_sides, n_curved))
print("Boxed {} element(s) with more than {} faces; {} more kept their faces because "
      "they fill under {:.0%} of their box".format(n_boxed, MAX_FACES, n_unfilled, MIN_FILL))
print("Gaps up to {:.3f} bridged in one plane: {} -> {} faces (fill {:.0%} or more)".format(
    MAX_GAP, n_before_gaps, len(a), GAP_FILL))
print("TOTAL OUT: {} faces".format(len(a)))
