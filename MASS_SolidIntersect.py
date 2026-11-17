#! python3
import Rhino.Geometry as rg

# Inputs:
# floor_solids - list of closed Brep zone solids
# Output:
# a - list of Breps with all shared faces split to match

tolerance = 0.001
plane_tol = 0.01  # how close two faces need to be to be coplanar


def get_face_plane(brep_face, tol=0.001):
    """Get the plane of a face if it is planar, else None"""
    ok, plane = brep_face.TryGetPlane(tol)
    return plane if ok else None


def faces_are_coplanar(plane_a, plane_b, tol):
    """
    Two faces are coplanar if their normals are parallel
    and the distance between their planes is within tol
    """
    dot = abs(plane_a.Normal.X * plane_b.Normal.X +
              plane_a.Normal.Y * plane_b.Normal.Y +
              plane_a.Normal.Z * plane_b.Normal.Z)
    if dot < 0.99:
        return False
    dist = abs(plane_a.DistanceTo(plane_b.Origin))
    return dist < tol


def get_face_outline(brep_face, tol):
    """Get the outer boundary curve of a face"""
    face_brep = brep_face.DuplicateFace(False)
    edges = face_brep.DuplicateEdgeCurves()
    joined = rg.Curve.JoinCurves(edges, tol)
    if not joined:
        return None
    # Return largest closed curve
    closed = [c for c in joined if c.IsClosed]
    if not closed:
        return None
    return max(closed, key=curve_area)


def get_face_holes(brep_face):
    """Inner loop curves of a face - the courtyard of a holed floor plate."""
    holes = []
    for loop in brep_face.Loops:
        if loop.LoopType == rg.BrepLoopType.Inner:
            crv = loop.To3dCurve()
            if crv is not None and crv.IsClosed:
                holes.append(crv)
    return holes


def curve_area(crv):
    amp = rg.AreaMassProperties.Compute(crv)
    return amp.Area if amp else 0.0


def overlap_outside_holes(overlap_crvs, hole_crvs, plane, tol):
    """
    The parts of an outline overlap that are not inside any hole. Outlines
    are outer loops only, so a face sitting in another face's courtyard
    looks like it overlaps it; once the holes are taken away nothing is
    left, and the pair must not be split against each other.
    """
    remaining = list(overlap_crvs)
    for hole in hole_crvs:
        nxt = []
        for crv in remaining:
            diff = rg.Curve.CreateBooleanDifference(crv, hole, tol)
            if diff:
                nxt.extend(diff)
                continue
            # An empty result means either "nothing left" or "failed" -
            # only drop the curve if it really sits within the hole.
            pts = [crv.PointAt(t) for t in crv.DivideByCount(16, True) or []]
            if any(hole.Contains(p, plane, tol) == rg.PointContainment.Outside
                   for p in pts):
                nxt.append(crv)
        remaining = nxt
    return [c for c in remaining if curve_area(c) > tol * tol]


def project_curve_to_plane(curve, plane):
    """Project a curve onto a plane"""
    xform = rg.Transform.PlanarProjection(plane)
    crv = curve.Duplicate()
    crv.Transform(xform)
    return crv


def get_all_split_curves(curve_a, curve_b, tol):
    """
    Get all region boundaries needed to split both faces:
    the overlap region boundary plus any non-overlapping
    portions. Returns flat list of splitting curves, or an
    empty list if the two regions don't overlap at all.
    """
    overlap = rg.Curve.CreateBooleanIntersection(
        curve_a, curve_b, tol)
    if not overlap:
        return []
    split_crvs = list(overlap)

    a_only = rg.Curve.CreateBooleanDifference(
        curve_a, curve_b, tol)
    if a_only:
        split_crvs.extend(list(a_only))

    b_only = rg.Curve.CreateBooleanDifference(
        curve_b, curve_a, tol)
    if b_only:
        split_crvs.extend(list(b_only))

    return split_crvs


def split_face_with_curves(brep, face_idx, split_curves,
                            plane, tol):
    """
    Split a single face of a brep using a list of curves
    projected onto the face's plane.
    Returns list of replacement face breps.
    """
    face_brep = brep.Faces[face_idx].DuplicateFace(False)

    cutters = []
    for crv in split_curves:
        proj = project_curve_to_plane(crv, plane)
        if proj is None:
            continue
        # Extrude along plane normal to make a cutting surface
        extrusion = rg.Surface.CreateExtrusion(
            proj, plane.Normal * 2.0)
        if extrusion:
            cutter = extrusion.ToBrep()
            if cutter:
                cutters.append(cutter)

    pieces = [face_brep]
    for cutter in cutters:
        new_pieces = []
        for piece in pieces:
            splits = piece.Split(cutter, tol)
            if splits and len(splits) > 1:
                new_pieces.extend(splits)
            else:
                new_pieces.append(piece)
        pieces = new_pieces
    return pieces


def rebuild_brep_replacing_face(brep, face_idx,
                                  replacement_faces, tol):
    """
    Rebuild a brep by replacing one face with multiple
    replacement faces.
    """
    keeper_faces = []
    for i, face in enumerate(brep.Faces):
        if i == face_idx:
            continue
        keeper_faces.append(face.DuplicateFace(False))

    all_faces = keeper_faces + replacement_faces
    joined = rg.Brep.JoinBreps(all_faces, tol)
    if joined and len(joined) > 0:
        return joined[0]
    return brep


def get_all_faces_with_planes(brep, tol):
    """
    Return list of dicts for all planar faces with their
    plane, outline, and index.
    """
    results = []
    for fi in range(brep.Faces.Count):
        face = brep.Faces[fi]
        plane = get_face_plane(face, tol)
        if plane is None:
            continue
        outline = get_face_outline(face, tol)
        if outline is None:
            continue
        projected = project_curve_to_plane(outline, plane)
        results.append({
            'idx': fi,
            'plane': plane,
            'outline': outline,
            'projected': projected,
            'bbox': projected.GetBoundingBox(True),
            'holes': get_face_holes(face)
        })
    return results


def boxes_overlap(box_a, box_b, tol):
    """False only when the boxes are apart by more than tol on some axis,
    in which case the curves inside them cannot overlap either."""
    return (box_a.Min.X <= box_b.Max.X + tol and box_b.Min.X <= box_a.Max.X + tol and
            box_a.Min.Y <= box_b.Max.Y + tol and box_b.Min.Y <= box_a.Max.Y + tol and
            box_a.Min.Z <= box_b.Max.Z + tol and box_b.Min.Z <= box_a.Max.Z + tol)


# Face data only changes when a brep is split, so it is cached per brep
# index and dropped whenever working[i] is replaced.
face_cache = {}


def faces_of(idx):
    if idx not in face_cache:
        face_cache[idx] = get_all_faces_with_planes(working[idx], tolerance)
    return face_cache[idx]


# ── Main: compare every face of every brep against every ──────────
# face of every other brep, split where coplanar faces overlap ────

working = list(floor_solids)
n = len(working)

print("Processing {} breps".format(n))

# We need to process pairs iteratively because splitting
# one brep changes its face indices — process all pairs
# for brep i before moving to brep i+1

for i in range(n):
    print("\nBrep {}:".format(i))

    for j in range(n):
        if i == j:
            continue

        faces_i = faces_of(i)
        faces_j = faces_of(j)

        for fi_data in faces_i:
            plane_i = fi_data['plane']
            idx_i = fi_data['idx']

            for fj_data in faces_j:
                plane_j = fj_data['plane']
                outline_j = fj_data['outline']

                # Check coplanarity
                if not faces_are_coplanar(
                        plane_i, plane_j, plane_tol):
                    continue

                # Project both outlines to the same plane
                # and check for overlap
                proj_i = fi_data['projected']
                proj_j = project_curve_to_plane(
                    outline_j, plane_i)

                # Coplanar faces far apart (e.g. every floor on a
                # level) skip the curve booleans below
                if not boxes_overlap(fi_data['bbox'],
                                     proj_j.GetBoundingBox(True),
                                     tolerance):
                    continue

                # A face inside the other's hole only overlaps its outline
                holes = [project_curve_to_plane(h, plane_i)
                         for h in fi_data['holes'] + fj_data['holes']]
                if holes:
                    overlap = rg.Curve.CreateBooleanIntersection(
                        proj_i, proj_j, tolerance)
                    if not overlap or not overlap_outside_holes(
                            overlap, holes, plane_i, tolerance):
                        continue

                # Get all split curves from the union of
                # both face boundaries (empty if they don't overlap)
                split_crvs = get_all_split_curves(
                    proj_i, proj_j, tolerance)

                if not split_crvs:
                    continue

                # Split face idx_i of brep i
                new_faces = split_face_with_curves(
                    working[i], idx_i,
                    split_crvs, plane_i, tolerance)

                if len(new_faces) > 1:
                    working[i] = rebuild_brep_replacing_face(
                        working[i], idx_i,
                        new_faces, tolerance)
                    face_cache.pop(i, None)
                    print("  Face {} of brep {} split "
                          "into {} faces "
                          "(matched brep {} face {})".format(
                              idx_i, i, len(new_faces),
                              j, fj_data['idx']))
                    # Break out of inner loops since face
                    # indices have changed — outer loop will
                    # re-fetch faces_i on next j iteration
                    break

            else:
                continue
            break

a = working