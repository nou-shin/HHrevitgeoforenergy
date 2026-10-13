import json
import os
import Rhino.Geometry as rg
import Grasshopper as gh

# Inputs:
# doc             - Revit document
# UNITLABEL       - unit label string
# fallback_folder - (optional) folder path to use when the document
#                    has no usable local path, e.g. a model opened
#                    from Autodesk Construction Cloud. Must match
#                    the same input on ConstraintsWriter.
# Output:
# a - DataTree of extrusion vectors (matching curve structure)
# b - DataTree of zone names
# c - DataTree of zone level names
# d - DataTree of boundary curves
# e - DataTree of roof-constraint flags (bool, matching structure)
# f - DataTree of attic-mode flags (int: 1 = Attached to zone below,
#     0 = Detached / own zone)
#
# NOTE ON FILE HANDLES AND EXCEPTION NAMES
#   'e' and 'f' are OUTPUT variables. Opening the JSON as 'f', or catching
#   an exception as 'e', overwrites them. Both used to happen here and both
#   happened to recover because the trees were reassigned afterwards - but
#   reorder those lines and the outputs silently become a file object and an
#   exception. File handles are 'fh' and caught exceptions are named for
#   what they are.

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
    empty. Must stay identical to the copy of this function in the
    paired reader/writer script so both resolve to the same
    save_path.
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

save_dir, doc_name, path_error = resolve_project_folder(
    doc, fallback_folder)
if path_error:
    print(path_error)
    a = gh.DataTree[object]()
    b = gh.DataTree[object]()
    c = gh.DataTree[object]()
    d = gh.DataTree[object]()
    e = gh.DataTree[object]()
    f = gh.DataTree[object]()
else:
    save_path = os.path.join(
        save_dir,
        "{}_zone_constraints.json".format(doc_name))

    if not os.path.exists(save_path):
        print("No saved constraints found at: {}".format(
            save_path))
        a = gh.DataTree[object]()
        b = gh.DataTree[object]()
        c = gh.DataTree[object]()
        d = gh.DataTree[object]()
        e = gh.DataTree[object]()
        f = gh.DataTree[object]()
    else:
        try:
            with open(save_path, 'r') as fh:
                data = json.load(fh)

            heights = data.get('heights', [])
            names = data.get('names', [])
            levels = data.get('levels', [])
            paths = data.get('paths', [])
            curves_data = data.get('curves', [])
            roof_flags = data.get('roof_flags', [])
            conditioned_flags = data.get('conditioned_flags', [])

            vec_tree = gh.DataTree[object]()
            name_tree_out = gh.DataTree[object]()
            level_tree_out = gh.DataTree[object]()
            curve_tree_out = gh.DataTree[object]()
            roof_tree_out = gh.DataTree[object]()
            cond_tree_out = gh.DataTree[object]()

            n_curve_fail = 0

            for i, (h, name, level, path_str) in enumerate(
                    zip(heights, names, levels, paths)):

                try:
                    nums = [int(x.strip())
                            for x in
                            path_str.strip('{}').split(';')
                            if x.strip()]
                    path = gh.Kernel.Data.GH_Path(*nums)
                except Exception:
                    path = gh.Kernel.Data.GH_Path(i)

                vec_tree.Add(rg.Vector3d(0, 0, h), path)
                name_tree_out.Add(name, path)
                level_tree_out.Add(level, path)

                roof_flag = (roof_flags[i]
                             if i < len(roof_flags) else False)
                cond_raw = (conditioned_flags[i]
                            if i < len(conditioned_flags)
                            else "Attached")
                # 1 = Attached (attic joins the zone below), 0 = Detached
                # (attic is its own zone). Accepts the current
                # "Attached"/"Detached" strings, the legacy
                # "Conditioned"/"Unconditioned" ones, and numeric/bool
                # values from older saves.
                if isinstance(cond_raw, bool):
                    cond_flag = 1 if cond_raw else 0
                elif isinstance(cond_raw, (int, float)):
                    cond_flag = 1 if cond_raw else 0
                else:
                    cond_flag = (
                        1 if str(cond_raw).strip().lower()
                        in ("attached", "conditioned") else 0)
                roof_tree_out.Add(bool(roof_flag), path)
                cond_tree_out.Add(cond_flag, path)

                # Reconstruct curve from saved vertices. On failure a null
                # goes in at the same path: the other five trees always get
                # an item here, so skipping this one would shift the curve
                # tree out of step and silently pair the wrong zone's name
                # and height with a curve downstream.
                crv_out = None
                if i < len(curves_data) and curves_data[i]:
                    pts = curves_data[i]
                    try:
                        rhino_pts = [rg.Point3d(
                            p[0], p[1], p[2]) for p in pts]
                        if len(rhino_pts) >= 2:
                            crv = rg.PolylineCurve(rhino_pts)
                            if crv and crv.IsValid:
                                crv_out = crv
                    except Exception as crv_err:
                        print("Curve rebuild error "
                              "zone {}: {}".format(i, crv_err))

                if crv_out is None:
                    n_curve_fail += 1
                curve_tree_out.Add(crv_out, path)

            a = vec_tree
            b = name_tree_out
            c = level_tree_out
            d = curve_tree_out
            e = roof_tree_out
            f = cond_tree_out

            print("Loaded {} zone constraints".format(
                len(heights)))
            if n_curve_fail:
                print("  {} zone(s) have no usable curve "
                      "(null placeholders added)".format(n_curve_fail))
            for name, lev, h in zip(names, levels, heights):
                print("  '{}' on '{}': {:.2f}{}".format(
                    name, lev, h, UNITLABEL))

        except Exception as read_err:
            print("Error reading constraints: {}".format(read_err))
            a = gh.DataTree[object]()
            b = gh.DataTree[object]()
            c = gh.DataTree[object]()
            d = gh.DataTree[object]()
            e = gh.DataTree[object]()
            f = gh.DataTree[object]()