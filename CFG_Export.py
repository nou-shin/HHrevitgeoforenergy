#! python3
import json
import os
import re
import Rhino
import Rhino.Geometry as rg

# Exports the geometry baked by CFG_Bake, read straight from the Rhino
# document rather than from Grasshopper wires:
#
#     HH_ENERGY::Massing    -> rooms      (closed Breps, one per room)
#     HH_ENERGY::Apertures  -> apertures  (flat window geometry)
#     HH_ENERGY::Shades     -> shades     (curved faces are OK - see the
#                                          Shades section below)
#
# Each object's Rhino name is its identifier (CFG_Bake names them from the
# zone names, or <Prefix>_<n>). Unnamed objects, e.g. drawn on the layer by
# hand, fall back to <Prefix>_<n>. Every object on the layer is exported,
# hidden and locked ones included, so the layer is exactly what is sent.
#
# Before the rooms are written, their shared faces are split to match (see
# Intersect rooms below), on copies: the layer itself is left as it is.
#
# Inputs:
# _silhouette   - Curve(s), optional - building footprint outline(s) for the web
#                 map's location/north widget (plan view, model units). Accepts
#                 one or more curves (set the input to List access for multiple
#                 buildings); they stay linked as one group on the map.
# _run             - bool
# doc              - Revit document (for deriving save path)
# Output:
# out - status message


try:
    _silhouette
except NameError:
    _silhouette = None

TOL = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance

# Same layer paths as CFG_Bake.
LAYERS = {
    'rooms':     ("HH_ENERGY::Massing",   "Room"),
    'apertures': ("HH_ENERGY::Apertures", "Aperture"),
    'shades':    ("HH_ENERGY::Shades",    "Shade"),
}


def stored_folder(doc):
    """
    Save folder chosen with the HH Energy pyRevit plugin (Zone Plans or
    Setup All), kept in the model's extensible storage on Project
    Information, or None. The GUID and field name must match
    lib/hh_energy_settings.py in the plugin.
    """
    try:
        import clr
        clr.AddReference('RevitAPI')
        from Autodesk.Revit.DB.ExtensibleStorage import Schema
        from System import Guid, String
        schema = Schema.Lookup(Guid("7be241c8-c630-4c0e-8e9a-1c8f71215fd4"))
        if schema is None:
            return None
        entity = doc.ProjectInformation.GetEntity(schema)
        if entity is None or not entity.IsValid():
            return None
        return entity.Get[String]("SaveFolder") or None
    except Exception as err:
        # Said out loud: a silent miss would send this script to a
        # different folder than the plugin writes to.
        print("Could not read the HH Energy save folder from the model: {}".format(err))
        return None


def resolve_project_folder(doc):
    """
    Directory + base filename used for this file's companion JSON: the
    folder stored in the model by the HH Energy plugin (Zone Plans or Setup
    All), else the document's own saved location. MASS_ExtrudeReader and
    CFG_Export use an identical copy of this function (and stored_folder),
    and the plugin resolves the folder the same way, so they all agree.
    """
    folder = (stored_folder(doc) or "").strip()
    if folder:
        if os.path.isdir(folder):
            base_name = os.path.splitext(doc.Title)[0]
            return folder, base_name, None
        return None, None, (
            "Save folder does not exist: {}".format(folder))

    doc_path = doc.PathName
    if doc_path and os.path.isdir(os.path.dirname(doc_path)):
        folder = os.path.dirname(doc_path)
        base_name = os.path.splitext(os.path.basename(doc_path))[0]
        return folder, base_name, None

    return None, None, (
        "Document has no local path (likely a cloud model) and no "
        "save folder is set. Pick one with the HH Energy plugin's Zone "
        "Plans button, or save the Revit file locally.")


def sanitize_id(s):
    """
    Replace any character that isn't a letter, number,
    underscore or hyphen with an underscore.
    Honeybee identifier rules: no spaces, no special chars.
    """
    return re.sub(r'[^A-Za-z0-9_\-]', '_', s)


def read_layer(rdoc, key):
    """[(id, Brep or None)] for every object on one HH_ENERGY layer, in
    document order. Ids are sanitized object names, made unique: a repeated
    name gets _2, _3, ... with a warning, since Honeybee rejects duplicate
    identifiers. Returns None if the layer does not exist."""
    layer_path, prefix = LAYERS[key]
    layer_idx = rdoc.Layers.FindByFullPath(layer_path, -1)
    if layer_idx < 0:
        return None
    settings = Rhino.DocObjects.ObjectEnumeratorSettings()
    settings.LayerIndexFilter = layer_idx
    settings.HiddenObjects = True
    settings.LockedObjects = True
    out = []
    seen = {}
    for n, obj in enumerate(rdoc.Objects.GetObjectList(settings)):
        name = (obj.Attributes.Name or "").strip()
        base = sanitize_id(name or "{}_{}".format(prefix, n))
        count = seen.get(base, 0) + 1
        seen[base] = count
        oid = base if count == 1 else "{}_{}".format(base, count)
        if count > 1:
            print("WARNING: {} name '{}' used more than once, exported as "
                  "{}".format(prefix, base, oid))
        out.append((oid, as_brep(obj.Geometry)))
    return out


def is_planar_face(brep_face, tol=0.01):
    return brep_face.IsPlanar(tol)


def face_vertices(brep_face, loop=None):
    """
    Return [[x,y,z], ...] for one loop of a single BrepFace - the outer
    loop unless another is given.
    Walks the loop's trims and takes each trim's start point,
    evaluated directly on the face - this doesn't require the face
    to be planar, it just returns one point per boundary edge. For
    a typical 4-sided curved patch (a loft/sweep boundary) that
    naturally gives a 4-point flat-quad approximation of the curve,
    which is why this same function is reused for shades regardless
    of planarity below. Returns None if fewer than 3 points.
    """
    pts = []
    prev = None
    for trim in (loop or brep_face.OuterLoop).Trims:
        uv = trim.PointAtStart
        pt = brep_face.PointAt(uv.X, uv.Y)
        if prev is not None and pt.DistanceTo(prev) <= TOL:
            continue
        pts.append([pt.X, pt.Y, pt.Z])
        prev = pt
    return pts if len(pts) >= 3 else None


def curve_to_xy(curve):
    """
    Return [[x, y], ...] plan-view points for a footprint curve.
    Uses the polyline vertices when the curve is a polyline,
    otherwise samples the curve evenly. Drops Z and the closing
    duplicate point. Returns None if fewer than 3 points.
    """
    if curve is None:
        return None

    pts = []
    ok, polyline = curve.TryGetPolyline()
    if ok and polyline is not None:
        pts = [[p.X, p.Y] for p in polyline]
    else:
        params = curve.DivideByCount(100, True)
        if params:
            for t in params:
                p = curve.PointAt(t)
                pts.append([p.X, p.Y])

    # Drop a duplicated closing point if the ring is closed.
    if len(pts) >= 2:
        dx = abs(pts[0][0] - pts[-1][0])
        dy = abs(pts[0][1] - pts[-1][1])
        if dx <= TOL and dy <= TOL:
            pts = pts[:-1]

    return pts if len(pts) >= 3 else None


def as_brep(obj):
    """Extrusion / Surface -> Brep; anything that isn't a Brep -> None."""
    if isinstance(obj, rg.Extrusion):
        obj = obj.ToBrep(True)
    elif isinstance(obj, rg.Surface):
        obj = obj.ToBrep()
    return obj if isinstance(obj, rg.Brep) else None


# ── Intersect rooms ───────────────────────────────────────────────
# Split every room face where it meets a coplanar face of another room, so
# each shared wall, floor or ceiling comes out as matching pieces on both
# sides and Honeybee can pair them up as adjacencies.
#
# MASS_SolidIntersect does this before CFG_Bake, but Rhino undoes it as soon
# as the massing is edited by hand: BooleanUnion and friends merge coplanar
# faces by default, wiping out the splits. So the export redoes it on the
# geometry it actually sends. It runs on in-memory copies only; the
# HH_ENERGY::Massing layer is never changed, so the model stays easy to edit.
#
# Same algorithm and tolerances as MASS_SolidIntersect, with one change: a
# pair of rooms is processed until nothing more splits (capped), not stopped
# after the first split face, since hand-edited rooms (an L wrapping a
# neighbour, say) can share more than one face.
#
# Only faces that touch within the tolerances below are split. Two rooms a
# hair apart after a manual edit are not made adjacent; fix those in Rhino.

INTERSECT_TOL = 0.001
INTERSECT_PLANE_TOL = 0.01   # how close two faces must be to count as coplanar
MAX_SPLITS_PER_PAIR = 20


def _face_plane(brep_face, tol):
    ok, plane = brep_face.TryGetPlane(tol)
    return plane if ok else None


def _coplanar(plane_a, plane_b, tol):
    """Normals parallel (either direction) and planes within tol."""
    dot = abs(plane_a.Normal.X * plane_b.Normal.X +
              plane_a.Normal.Y * plane_b.Normal.Y +
              plane_a.Normal.Z * plane_b.Normal.Z)
    if dot < 0.99:
        return False
    return abs(plane_a.DistanceTo(plane_b.Origin)) < tol


def _curve_area(crv):
    amp = rg.AreaMassProperties.Compute(crv)
    return amp.Area if amp else 0.0


def _face_outline(brep_face, tol):
    """Outer boundary of a face as one closed curve, or None."""
    edges = brep_face.DuplicateFace(False).DuplicateEdgeCurves()
    joined = rg.Curve.JoinCurves(edges, tol)
    closed = [c for c in (joined or []) if c.IsClosed]
    return max(closed, key=_curve_area) if closed else None


def _face_holes(brep_face):
    holes = []
    for loop in brep_face.Loops:
        if loop.LoopType == rg.BrepLoopType.Inner:
            crv = loop.To3dCurve()
            if crv is not None and crv.IsClosed:
                holes.append(crv)
    return holes


def _project(curve, plane):
    crv = curve.Duplicate()
    crv.Transform(rg.Transform.PlanarProjection(plane))
    return crv


def _boxes_overlap(box_a, box_b, tol):
    return (box_a.Min.X <= box_b.Max.X + tol and box_b.Min.X <= box_a.Max.X + tol and
            box_a.Min.Y <= box_b.Max.Y + tol and box_b.Min.Y <= box_a.Max.Y + tol and
            box_a.Min.Z <= box_b.Max.Z + tol and box_b.Min.Z <= box_a.Max.Z + tol)


def _overlap_outside_holes(overlap_crvs, hole_crvs, plane, tol):
    """The parts of an outline overlap not inside any hole: a face sitting in
    another face's courtyard only overlaps its outer outline."""
    remaining = list(overlap_crvs)
    for hole in hole_crvs:
        nxt = []
        for crv in remaining:
            diff = rg.Curve.CreateBooleanDifference(crv, hole, tol)
            if diff:
                nxt.extend(diff)
                continue
            # Empty means "nothing left" or "failed": keep the curve unless
            # it really sits within the hole.
            pts = [crv.PointAt(t) for t in crv.DivideByCount(16, True) or []]
            if any(hole.Contains(p, plane, tol) == rg.PointContainment.Outside
                   for p in pts):
                nxt.append(crv)
        remaining = nxt
    return [c for c in remaining if _curve_area(c) > tol * tol]


def _split_curves(curve_a, curve_b, tol):
    """Overlap region plus each side's leftovers, or [] if no overlap."""
    overlap = rg.Curve.CreateBooleanIntersection(curve_a, curve_b, tol)
    if not overlap:
        return []
    out = list(overlap)
    for diff in (rg.Curve.CreateBooleanDifference(curve_a, curve_b, tol),
                 rg.Curve.CreateBooleanDifference(curve_b, curve_a, tol)):
        if diff:
            out.extend(diff)
    return out


def _split_face(brep, face_idx, curves, plane, tol):
    """Pieces of one face cut by curves extruded along its normal."""
    pieces = [brep.Faces[face_idx].DuplicateFace(False)]
    for crv in curves:
        proj = _project(crv, plane)
        ext = rg.Surface.CreateExtrusion(proj, plane.Normal * 2.0) if proj else None
        cutter = ext.ToBrep() if ext else None
        if cutter is None:
            continue
        nxt = []
        for piece in pieces:
            res = piece.Split(cutter, tol)
            if res and len(res) > 1:
                nxt.extend(res)
            else:
                nxt.append(piece)
        pieces = nxt
    return pieces


def _replace_face(brep, face_idx, new_faces, tol):
    """brep with one face swapped for its pieces, or None if the pieces
    don't join back into one brep (closed, if the room was closed)."""
    faces = [f.DuplicateFace(False) for i, f in enumerate(brep.Faces) if i != face_idx]
    joined = rg.Brep.JoinBreps(faces + list(new_faces), tol)
    if joined and len(joined) == 1 and (joined[0].IsSolid or not brep.IsSolid):
        return joined[0]
    return None


def _faces_info(brep, tol):
    info = []
    for fi in range(brep.Faces.Count):
        face = brep.Faces[fi]
        plane = _face_plane(face, tol)
        if plane is None:
            continue
        outline = _face_outline(face, tol)
        if outline is None:
            continue
        proj = _project(outline, plane)
        info.append({'idx': fi, 'plane': plane, 'outline': outline,
                     'projected': proj, 'bbox': proj.GetBoundingBox(True),
                     'holes': _face_holes(face)})
    return info


def _split_once(working, cache, i, j):
    """Split the first face of room i that overlaps a coplanar face of room
    j without matching it. True if room i changed."""
    for fi in cache[i]:
        for fj in cache[j]:
            if not _coplanar(fi['plane'], fj['plane'], INTERSECT_PLANE_TOL):
                continue
            proj_i = fi['projected']
            proj_j = _project(fj['outline'], fi['plane'])
            if not _boxes_overlap(fi['bbox'], proj_j.GetBoundingBox(True), INTERSECT_TOL):
                continue
            holes = [_project(h, fi['plane']) for h in fi['holes'] + fj['holes']]
            if holes:
                overlap = rg.Curve.CreateBooleanIntersection(proj_i, proj_j, INTERSECT_TOL)
                if not overlap or not _overlap_outside_holes(
                        overlap, holes, fi['plane'], INTERSECT_TOL):
                    continue
            curves = _split_curves(proj_i, proj_j, INTERSECT_TOL)
            if not curves:
                continue
            pieces = _split_face(working[i], fi['idx'], curves, fi['plane'], INTERSECT_TOL)
            if len(pieces) < 2:
                continue  # already matches this neighbour
            rebuilt = _replace_face(working[i], fi['idx'], pieces, INTERSECT_TOL)
            if rebuilt is None:
                continue  # never trade a closed room for a broken one
            working[i] = rebuilt
            cache[i] = _faces_info(rebuilt, INTERSECT_TOL)
            return True
    return False


def intersect_rooms(breps):
    """(new breps, number of faces split). breps may contain None, which is
    passed through. Inputs are not modified."""
    working = [b.DuplicateBrep() if b is not None else None for b in breps]
    idx = [k for k, b in enumerate(working) if b is not None]
    cache = dict((k, _faces_info(working[k], INTERSECT_TOL)) for k in idx)
    boxes = dict((k, working[k].GetBoundingBox(True)) for k in idx)
    splits = 0
    for i in idx:
        for j in idx:
            if i == j or not _boxes_overlap(boxes[i], boxes[j], INTERSECT_PLANE_TOL):
                continue
            for _ in range(MAX_SPLITS_PER_PAIR):
                if not _split_once(working, cache, i, j):
                    break
                splits += 1
    return working, splits


def brep_to_face_dicts(brep, base_id):
    """
    Convert a solid Brep to a list of face dicts.
    All faces are expected to be planar (rooms are extruded
    solids). Skips any face that is curved with a warning - unlike
    shades, an approximated room face risks a non-watertight zone,
    which matters far more to EnergyPlus than a shading surface's
    exact shape ever will, so this stays strict on purpose.
    """
    face_dicts = []
    skipped = 0

    for fi in range(brep.Faces.Count):
        bf = brep.Faces[fi]

        if not is_planar_face(bf):
            skipped += 1
            print("  WARNING: {}_Face_{} is curved and "
                  "will be skipped - rooms must stay watertight, "
                  "check this room's geometry".format(base_id, fi))
            continue

        verts = face_vertices(bf)
        if verts:
            face_dict = {
                "identifier": sanitize_id("{}_Face_{}".format(base_id, fi)),
                "vertices": verts
            }
            # Inner loops: the floor/roof of a plate around a courtyard, or
            # a face MASS_SolidIntersect split around a neighbour's footprint.
            # Dropping them would make this face cover the hole as well,
            # overlapping whatever face fills it. create_rooms splits holed
            # faces into simple polygons on import.
            holes = [h for h in (face_vertices(bf, lp) for lp in bf.Loops
                                 if lp.LoopType == rg.BrepLoopType.Inner) if h]
            if holes:
                face_dict["holes"] = holes
            face_dicts.append(face_dict)

    if skipped:
        print("  {} curved faces skipped in {}".format(skipped, base_id))

    return face_dicts


# ── Main ──────────────────────────────────────────────────────────

out = "Set _run to True to export."

if _run:
    rdoc = Rhino.RhinoDoc.ActiveDoc
    layer_items = dict((k, read_layer(rdoc, k)) for k in LAYERS)
    save_dir, doc_name, path_error = resolve_project_folder(doc)
    if path_error:
        out = "Error: {}".format(path_error)
    elif not layer_items['rooms']:
        out = ("Error: nothing on {} - bake the massing with CFG_Bake "
               "first.".format(LAYERS['rooms'][0]))
    else:
        for k in ('apertures', 'shades'):
            if layer_items[k] is None:
                print("{} layer not found, exporting no {}".format(
                    LAYERS[k][0], k))
        save_path = os.path.join(
            save_dir, "{}_geometry_export.json".format(doc_name))

        # ── Rooms ─────────────────────────────────────────────────
        # Re-split shared faces on copies of the rooms (see Intersect rooms).
        room_ids = [rid for rid, _ in layer_items['rooms']]
        room_breps, faces_split = intersect_rooms(
            [b for _, b in layer_items['rooms']])

        rooms_out = []
        for room_id, brep in zip(room_ids, room_breps):
            if brep is None:
                print("Room {}: not a valid Brep, skipping".format(room_id))
                continue
            face_dicts = brep_to_face_dicts(brep, room_id)
            if not face_dicts:
                print("Room {}: no valid faces, skipping".format(room_id))
                continue
            rooms_out.append({"identifier": room_id, "faces": face_dicts})

        # ── Apertures ─────────────────────────────────────────────
        # Apertures are single flat surfaces (window panes).
        # Written as flat {"identifier", "vertices"} objects,
        # not nested in a faces list like rooms.
        apertures_out = []
        for apt_id, brep in layer_items['apertures'] or []:
            if brep is None:
                print("Aperture {}: not a valid Brep, skipping".format(apt_id))
                continue

            # First planar face that yields a usable outline
            verts = None
            for bf in brep.Faces:
                if is_planar_face(bf):
                    verts = face_vertices(bf)
                    if verts:
                        break

            if verts:
                apertures_out.append({"identifier": apt_id, "vertices": verts})
            else:
                print("Aperture {}: no valid planar face found, "
                      "skipping".format(apt_id))

        # ── Shades ────────────────────────────────────────────────
        # Honeybee shades are single surfaces, not solids.
        # Explode each shade brep into individual faces, each
        # becoming its own shade object with a flat
        # {"identifier", "vertices"} structure. Curved faces are NOT
        # skipped here (unlike rooms) - face_vertices() just walks
        # the outer loop's trims and evaluates each trim's start
        # point directly on the face, which works the same whether
        # the face is planar or not. For a typical 4-sided curved
        # patch this naturally comes out as a 4-point flat-quad
        # approximation of the curve - a coarse stand-in is fine for
        # shading purposes, and it means no upstream meshing/
        # facetizing pass is required for shades at all. A face with
        # a more subdivided boundary (more than 4 trim segments)
        # will still come back with more points than that - this
        # approximates the boundary as modeled, it doesn't force a
        # specific vertex count.
        shades_out = []
        for shd_base_id, brep in layer_items['shades'] or []:
            if brep is None:
                print("Shade {}: not a valid Brep, skipping".format(shd_base_id))
                continue

            face_count = 0
            for fi in range(brep.Faces.Count):
                bf = brep.Faces[fi]
                verts = face_vertices(bf)
                if not verts:
                    continue

                if not is_planar_face(bf):
                    print("Shade {}_Face_{}: curved, approximated with {} "
                          "corner vertices".format(shd_base_id, fi, len(verts)))

                shades_out.append({
                    "identifier": sanitize_id(
                        "{}_Face_{}".format(shd_base_id, fi)),
                    "vertices": verts
                })
                face_count += 1

            if face_count == 0:
                print("Shade {}: no valid faces, skipping".format(shd_base_id))

        # ── Face counts ───────────────────────────────────────────
        total_room_faces = sum(len(r['faces']) for r in rooms_out)
        total_aperture_faces = len(apertures_out)
        total_shade_faces = len(shades_out)
        total_faces = (total_room_faces +
                       total_aperture_faces +
                       total_shade_faces)

        # ── Site footprint (for the web map location/north widget) ─
        # Optional _silhouette curve(s), drawn in plan in model units.
        site_out = None
        if _silhouette is not None:
            # Accept a single curve or a list of curves (multiple buildings).
            curves = ([_silhouette] if isinstance(_silhouette, rg.Curve)
                      else list(_silhouette))
            footprints = [fp for fp in (curve_to_xy(c) for c in curves) if fp]
            if footprints:
                site_out = {
                    "footprints": footprints,
                    "units": str(Rhino.RhinoDoc.ActiveDoc.ModelUnitSystem)
                }
            else:
                print("Silhouette: no valid curves "
                      "(each needs >= 3 points), skipping site")

        # ── Write JSON ────────────────────────────────────────────
        data = {
            "rooms": rooms_out,
            "apertures": apertures_out,
            "shades": shades_out,
            "meta": {
                "total_faces": total_faces,
                "room_faces": total_room_faces,
                "aperture_faces": total_aperture_faces,
                "shade_faces": total_shade_faces
            }
        }
        if site_out:
            data["site"] = site_out

        with open(save_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)

        # ── Status ────────────────────────────────────────────────
        sim_warning = ""
        if total_faces > 500:
            sim_warning = (
                "\nWARNING: {} total faces - simulation "
                "will be slow. Consider reducing shade "
                "geometry complexity.".format(total_faces))
        elif total_faces > 200:
            sim_warning = (
                "\nNOTE: {} total faces - moderate "
                "simulation time expected.".format(total_faces))

        out = (
            "Exported to: {}\n"
            "  Rooms:     {} ({} faces, {} split to match neighbours)\n"
            "  Apertures: {}\n"
            "  Shades:    {}\n"
            "  Total faces: {}{}".format(
                save_path,
                len(rooms_out), total_room_faces, faces_split,
                len(apertures_out),
                len(shades_out),
                total_faces, sim_warning))

        print(out)
