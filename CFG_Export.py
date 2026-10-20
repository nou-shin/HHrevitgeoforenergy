#! python3
import json
import os
import re
import Rhino
import Rhino.Geometry as rg

# Inputs:
# _rooms        - list of closed Brep, one per room volume
# _apertures    - list of Brep (flat window geometry)
# _shades       - list of Brep (roof solids; curved faces are OK -
#                 see the Shades section below, no facetize step
#                 required before this for shades specifically)
# _room_ids     - list of str, optional
# _aperture_ids - list of str, optional
# _shade_ids    - list of str, optional
# _silhouette   - Curve(s), optional - building footprint outline(s) for the web
#                 map's location/north widget (plan view, model units). Accepts
#                 one or more curves (set the input to List access for multiple
#                 buildings); they stay linked as one group on the map.
# _run             - bool
# doc              - Revit document (for deriving save path)
# fallback_folder  - (optional) folder path to use when the document
#                     has no usable local path, e.g. a model opened
#                     from Autodesk Construction Cloud.
# Output:
# out - status message

try:
    fallback_folder
except NameError:
    fallback_folder = None

try:
    _silhouette
except NameError:
    _silhouette = None

TOL = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance


def resolve_project_folder(doc, fallback_folder):
    """
    Directory + base filename used for this file's companion JSON.
    fallback_folder wins whenever it is set, even if the document
    also has a local path - an explicit folder is a deliberate
    choice to keep everything in one place. Falls back to the
    document's own saved location only when fallback_folder is
    empty. Every script that reads or writes a companion JSON uses
    an identical copy of this function so they all resolve to the
    same folder.
    """
    folder = (fallback_folder or "").strip().strip('"')
    if folder:
        if os.path.isdir(folder):
            base_name = os.path.splitext(doc.Title)[0]
            return folder, base_name, None
        return None, None, (
            "fallback_folder does not exist: {}".format(folder))

    doc_path = doc.PathName
    if doc_path and os.path.isdir(os.path.dirname(doc_path)):
        folder = os.path.dirname(doc_path)
        base_name = os.path.splitext(os.path.basename(doc_path))[0]
        return folder, base_name, None

    return None, None, (
        "Document has no local path (likely a cloud model) and no "
        "usable fallback_folder was given. Either save the Revit "
        "file locally, or connect a valid folder path to "
        "fallback_folder.")


def sanitize_id(s):
    """
    Replace any character that isn't a letter, number,
    underscore or hyphen with an underscore.
    Honeybee identifier rules: no spaces, no special chars.
    """
    return re.sub(r'[^A-Za-z0-9_\-]', '_', s)


def item_id(ids, i, prefix):
    """Sanitized id for item i: the supplied id if there is one, else prefix_i."""
    return sanitize_id(ids[i] if ids and i < len(ids)
                       else "{}_{}".format(prefix, i))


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
    """Surface -> Brep; anything that isn't a Brep -> None."""
    if isinstance(obj, rg.Surface):
        obj = obj.ToBrep()
    return obj if isinstance(obj, rg.Brep) else None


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

if _run and _rooms:
    save_dir, doc_name, path_error = resolve_project_folder(
        doc, fallback_folder)
    if path_error:
        out = "Error: {}".format(path_error)
    else:
        save_path = os.path.join(
            save_dir, "{}_geometry_export.json".format(doc_name))

        # ── Rooms ─────────────────────────────────────────────────
        rooms_out = []
        for i, brep in enumerate(_rooms):
            room_id = item_id(_room_ids, i, "Room")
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
        for i, obj in enumerate(_apertures or []):
            apt_id = item_id(_aperture_ids, i, "Aperture")
            brep = as_brep(obj)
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
        for i, obj in enumerate(_shades or []):
            shd_base_id = item_id(_shade_ids, i, "Shade")
            brep = as_brep(obj)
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
            "  Rooms:     {} ({} faces)\n"
            "  Apertures: {}\n"
            "  Shades:    {}\n"
            "  Total faces: {}{}".format(
                save_path,
                len(rooms_out), total_room_faces,
                len(apertures_out),
                len(shades_out),
                total_faces, sim_warning))

        print(out)
