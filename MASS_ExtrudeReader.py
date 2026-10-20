#! python3
import json
import os
import Rhino
import Rhino.Geometry as rg
import Grasshopper as gh
from System.Collections.Generic import List

# Inputs:
# doc             - Revit document
# UNITLABEL       - unit label string (from CFG_Units)
# fallback_folder - (optional) folder path to use when the document
#                    has no usable local path, e.g. a model opened
#                    from Autodesk Construction Cloud. Must match
#                    the same input on MASS_ExtrudeWriter.
# Output:
# a - DataTree of extrusion vectors (matching curve structure)
# b - DataTree of zone names
# c - DataTree of zone level names
# d - DataTree of boundary curves
# e - DataTree of roof-constraint flags (bool, matching structure)
# f - DataTree of attic-mode flags (int: 1 = Attached to zone below,
#     0 = Detached / own zone)
# g - DataTree of planar region Breps: the footprint WITH its holes (a floor
#     plate around a courtyard). Extrude this instead of the curve in 'd' so
#     the mass gets its courtyard walls; 'd' is the outer boundary only and is
#     kept for anything that just needs the outline.
# h - DataTree of to-roof flags (bool). True = the zone has no level top
#     constraint: route it to the roof-search extrusion (extrude straight up
#     to the roof geometry above its footprint). Its 'a' vector is zero and
#     its 'e' flag is False, so it must NOT go through the plain Extrude.
#
# NOTE ON FILE HANDLES AND EXCEPTION NAMES
#   'a'-'h' are OUTPUT variables. Never open a file as 'f', catch an
#   exception as 'e', or name a height 'h' in this script - it would
#   overwrite (and in Python 3, delete) the output. File handles are 'fh',
#   caught exceptions are named for what they are, heights are 'height'.

try:
    fallback_folder
except NameError:
    fallback_folder = None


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


def parse_path(path_str, fallback_index):
    """'{0;3}' -> GH_Path(0, 3). Falls back to GH_Path(fallback_index)."""
    try:
        nums = [int(x.strip()) for x in path_str.strip('{}').split(';')
                if x.strip()]
        return gh.Kernel.Data.GH_Path(*nums)
    except Exception:
        return gh.Kernel.Data.GH_Path(fallback_index)


def attic_mode_flag(cond_raw):
    """1 = Attached (attic joins the zone below), 0 = Detached (attic is its
    own zone). Accepts the current "Attached"/"Detached" strings, the legacy
    "Conditioned"/"Unconditioned" ones, and numeric/bool values from older
    saves."""
    if isinstance(cond_raw, (bool, int, float)):
        return 1 if cond_raw else 0
    return 1 if str(cond_raw).strip().lower() in ("attached", "conditioned") else 0


def rebuild_curve(pts, zone_index):
    """PolylineCurve from saved [[x, y, z], ...] vertices, or None."""
    if not pts:
        return None
    try:
        rhino_pts = [rg.Point3d(p[0], p[1], p[2]) for p in pts]
        if len(rhino_pts) >= 2:
            crv = rg.PolylineCurve(rhino_pts)
            if crv and crv.IsValid:
                return crv
    except Exception as crv_err:
        print("Curve rebuild error zone {}: {}".format(zone_index, crv_err))
    return None


def rebuild_region(outer, hole_pts_list, zone_index):
    """Planar Brep of the outer curve minus its holes, or None. Falls back
    to the outer boundary alone (with a warning) if the holes won't trim."""
    if outer is None or not outer.IsClosed:
        return None
    tol = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
    holes = [hc for hc in (rebuild_curve(pts, zone_index)
                           for pts in hole_pts_list or []) if hc is not None]
    loops = List[rg.Curve]()
    loops.Add(outer)
    for hc in holes:
        loops.Add(hc)
    try:
        breps = rg.Brep.CreatePlanarBreps(loops, tol)
    except Exception as region_err:
        print("Region rebuild error zone {}: {}".format(zone_index, region_err))
        breps = None
    if breps and len(breps) == 1:
        return breps[0]
    if holes:
        print("  zone {}: holes did not trim the footprint - extruding "
              "the outer boundary only".format(zone_index))
    solo = rg.Brep.CreatePlanarBreps(outer, tol)
    return solo[0] if solo else None


a = gh.DataTree[object]()
b = gh.DataTree[object]()
c = gh.DataTree[object]()
d = gh.DataTree[object]()
e = gh.DataTree[object]()
f = gh.DataTree[object]()
g = gh.DataTree[object]()
h = gh.DataTree[object]()

save_dir, doc_name, path_error = resolve_project_folder(doc, fallback_folder)
if path_error:
    print(path_error)
else:
    save_path = os.path.join(save_dir, "{}_zone_constraints.json".format(doc_name))

    if not os.path.exists(save_path):
        print("No saved constraints found at: {}".format(save_path))
    else:
        try:
            with open(save_path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)

            heights = data.get('heights', [])
            names = data.get('names', [])
            levels = data.get('levels', [])
            paths = data.get('paths', [])
            curves_data = data.get('curves', [])
            roof_flags = data.get('roof_flags', [])
            conditioned_flags = data.get('conditioned_flags', [])
            # Both absent from saves made before holes / To Roof existed.
            holes_data = data.get('holes', [])
            to_roof_flags = data.get('to_roof_flags', [])

            vec_tree = gh.DataTree[object]()
            name_tree = gh.DataTree[object]()
            level_tree = gh.DataTree[object]()
            curve_tree = gh.DataTree[object]()
            roof_tree = gh.DataTree[object]()
            cond_tree = gh.DataTree[object]()
            region_tree = gh.DataTree[object]()
            to_roof_tree = gh.DataTree[object]()

            n_curve_fail = 0

            for i, (height, name, level, path_str) in enumerate(
                    zip(heights, names, levels, paths)):
                path = parse_path(path_str, i)

                vec_tree.Add(rg.Vector3d(0, 0, height), path)
                name_tree.Add(name, path)
                level_tree.Add(level, path)
                roof_tree.Add(
                    bool(roof_flags[i] if i < len(roof_flags) else False), path)
                cond_tree.Add(attic_mode_flag(
                    conditioned_flags[i] if i < len(conditioned_flags)
                    else "Attached"), path)

                # On failure a null goes in at the same path: the other five
                # trees always get an item here, so skipping this one would
                # shift the curve tree out of step and silently pair the
                # wrong zone's name and height with a curve downstream.
                crv = rebuild_curve(
                    curves_data[i] if i < len(curves_data) else None, i)
                if crv is None:
                    n_curve_fail += 1
                curve_tree.Add(crv, path)

                # Same rule: a null region keeps g in step with the rest.
                region_tree.Add(rebuild_region(
                    crv, holes_data[i] if i < len(holes_data) else None, i),
                    path)
                to_roof_tree.Add(
                    bool(to_roof_flags[i] if i < len(to_roof_flags)
                         else False), path)

            a, b, c, d, e, f, g, h = (vec_tree, name_tree, level_tree,
                                      curve_tree, roof_tree, cond_tree,
                                      region_tree, to_roof_tree)

            print("Loaded {} zone constraints".format(len(heights)))
            if n_curve_fail:
                print("  {} zone(s) have no usable curve "
                      "(null placeholders added)".format(n_curve_fail))
            for i, (name, lev, height) in enumerate(zip(names, levels, heights)):
                n_holes = len(holes_data[i]) if i < len(holes_data) else 0
                to_roof = bool(to_roof_flags[i]) if i < len(to_roof_flags) else False
                print("  '{}' on '{}': {}{}".format(
                    name, lev,
                    "to roof" if to_roof
                    else "{:.2f}{}".format(height, UNITLABEL),
                    ", {} hole(s)".format(n_holes) if n_holes else ""))

        except Exception as read_err:
            print("Error reading constraints: {}".format(read_err))
