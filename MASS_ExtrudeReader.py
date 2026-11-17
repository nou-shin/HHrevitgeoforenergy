#! python3
import json
import os
import Rhino
import Rhino.Geometry as rg
import Grasshopper as gh
from System.Collections.Generic import List

# Reads the zone constraints saved by Zone Heights (HH Energy plugin) or
# MASS_ExtrudeWriter and does all the per-zone routing for the massing, so
# the rest of the chunk is four components:
#
#   roofs --Extrude(roof_drop)--+
#                                +--Solid Intersection--> pieces
#   probes ---------------------+
#   zones + pieces + modes + names --MASS_AtticBoolean--> massing + names
#
# Every output is a tree on the zone's own path {view;zone}, so the outputs
# line up branch for branch and nothing needs matching or culling by hand.
#
# Inputs (all Item access, no type hint):
# doc             - Revit document
# UNITLABEL       - unit label string (from CFG_Units), for the printout
# probe           - (optional) how far the probes reach up and the roof is
#                    extruded down, in model units. Default 50 ft. Must be
#                    more than the tallest attic or To Roof zone.
#
# Outputs (no flatten / graft on any of them):
# zones     - the extruded zone solid, footprint holes included. Empty
#             branch for a To Roof zone: it has no level top, its whole
#             mass comes from the roof intersection.
# probes    - a solid reaching up `probe` from the top of an attic zone, or
#             from the base of a To Roof zone. Solid Intersection with the
#             roof extruded down by roof_drop leaves exactly the attic, or
#             the To Roof mass. Empty branch for zones with neither.
# names     - the zone name
# modes     - what happens to the zone:
#               "none"      no attic, the zone is its extrusion
#               "attached"  attic joins the zone below as one zone
#               "detached"  attic pieces become their own zones,
#                           "<zone> Attic 1", "<zone> Attic 2", ...
#               "to_roof"   the zone is its roof intersection
# roof_drop - vector (0, 0, -probe): wire it into the Extrude that pushes
#             the roof geometry down, so roof and probes always agree.
#
# NOTE ON NAMES
#   The outputs above are script variables. Never reuse one for something
#   else in this script - a file handle called 'names' would replace the
#   output. File handles are 'fh', the JSON lists are 'saved_*'.

PROBE_FEET = 50.0  # default probe length, in feet

try:
    probe
except NameError:
    probe = None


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


NONE, ATTACHED, DETACHED, TO_ROOF = "none", "attached", "detached", "to_roof"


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


def zone_mode(roof_flag, attic_raw, to_roof):
    """One of NONE / ATTACHED / DETACHED / TO_ROOF. To Roof wins: such a zone
    never gets an attic (the writer already clears its roof flag)."""
    if to_roof:
        return TO_ROOF
    if not roof_flag:
        return NONE
    return ATTACHED if attic_mode_flag(attic_raw) else DETACHED


def describe(mode, height):
    """Printout text for one zone."""
    if mode == TO_ROOF:
        return "to roof"
    top = "{:.2f}{}".format(height, UNITLABEL)
    if mode == NONE:
        return top
    return "{}, attic {}".format(top, mode)


def saved(values, i, default):
    """values[i], or default for saves made before that list existed."""
    return values[i] if i < len(values) else default


def feet_to_model():
    """Feet -> Rhino model units, matching CFG_Units."""
    units = Rhino.RhinoDoc.ActiveDoc.ModelUnitSystem
    us = Rhino.UnitSystem
    return {us.Meters: 0.3048, us.Feet: 1.0, us.Millimeters: 304.8,
            us.Centimeters: 30.48, us.Inches: 12.0}.get(units, 0.3048)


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


def rebuild_region(outer, hole_pts_list, zone_index, tol):
    """Planar Brep of the outer curve minus its holes, or None. Falls back
    to the outer boundary alone (with a warning) if the holes won't trim."""
    if outer is None or not outer.IsClosed:
        return None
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


def extrude_up(region, base_z, height, tol):
    """Closed solid: the planar region moved to base_z and extruded straight
    up by height, courtyard holes included. None if it fails."""
    if region is None or height <= tol:
        return None
    face_brep = region.DuplicateBrep()
    face_z = face_brep.GetBoundingBox(True).Min.Z
    if abs(base_z - face_z) > tol:
        face_brep.Translate(rg.Vector3d(0, 0, base_z - face_z))
    centre = face_brep.GetBoundingBox(True).Center
    path = rg.LineCurve(rg.Point3d(centre.X, centre.Y, base_z),
                        rg.Point3d(centre.X, centre.Y, base_z + height))
    try:
        solid = face_brep.Faces[0].CreateExtrusion(path, True)
    except Exception as ext_err:
        print("Extrusion error: {}".format(ext_err))
        solid = None
    if solid is not None and not solid.IsSolid:
        capped = solid.CapPlanarHoles(tol)
        solid = capped if capped is not None else solid
    return solid if solid is not None and solid.IsValid else None


zones = gh.DataTree[object]()
probes = gh.DataTree[object]()
names = gh.DataTree[object]()
modes = gh.DataTree[object]()

tol = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
probe_length = float(probe) if probe else PROBE_FEET * feet_to_model()
roof_drop = rg.Vector3d(0, 0, -probe_length)

save_dir, doc_name, path_error = resolve_project_folder(doc)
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

            saved_heights = data.get('heights', [])
            saved_names = data.get('names', [])
            saved_levels = data.get('levels', [])
            saved_paths = data.get('paths', [])
            saved_curves = data.get('curves', [])
            saved_roof = data.get('roof_flags', [])
            saved_attic = data.get('conditioned_flags', [])
            # Both absent from saves made before holes / To Roof existed.
            saved_holes = data.get('holes', [])
            saved_to_roof = data.get('to_roof_flags', [])

            counts = {NONE: 0, ATTACHED: 0, DETACHED: 0, TO_ROOF: 0}
            problems = []
            lines = []

            for i, (height, zone_name, level, path_str) in enumerate(
                    zip(saved_heights, saved_names, saved_levels, saved_paths)):
                path = parse_path(path_str, i)
                mode = zone_mode(bool(saved(saved_roof, i, False)),
                                 saved(saved_attic, i, "Attached"),
                                 bool(saved(saved_to_roof, i, False)))

                # names and modes always get their item, so the four trees
                # share every path even when the geometry below fails.
                names.Add(zone_name, path)
                modes.Add(mode, path)
                counts[mode] += 1

                outline = rebuild_curve(saved(saved_curves, i, None), i)
                region = rebuild_region(outline, saved(saved_holes, i, None), i, tol)
                if region is None:
                    problems.append("'{}' on '{}': no usable footprint, left out".format(
                        zone_name, level))
                    zones.EnsurePath(path)
                    probes.EnsurePath(path)
                    continue
                base_z = region.GetBoundingBox(True).Min.Z

                zone_solid = None
                if mode != TO_ROOF:
                    zone_solid = extrude_up(region, base_z, height, tol)
                    if zone_solid is None:
                        problems.append("'{}' on '{}': extrusion failed".format(zone_name, level))
                zones.EnsurePath(path)
                if zone_solid is not None:
                    zones.Add(zone_solid, path)

                probe_solid = None
                if mode in (ATTACHED, DETACHED):
                    probe_solid = extrude_up(region, base_z + height, probe_length, tol)
                elif mode == TO_ROOF:
                    probe_solid = extrude_up(region, base_z, probe_length, tol)
                probes.EnsurePath(path)
                if probe_solid is not None:
                    probes.Add(probe_solid, path)
                elif mode != NONE:
                    problems.append("'{}' on '{}': probe failed".format(zone_name, level))

                n_holes = len(saved(saved_holes, i, None) or [])
                lines.append("  '{}' on '{}': {}{}".format(
                    zone_name, level, describe(mode, height),
                    ", {} hole(s)".format(n_holes) if n_holes else ""))

            print("Loaded {} zones: {} plain, {} attic attached, {} attic "
                  "detached, {} to roof. Probe {:.2f}{}".format(
                      sum(counts.values()), counts[NONE], counts[ATTACHED],
                      counts[DETACHED], counts[TO_ROOF], probe_length, UNITLABEL))
            for problem in problems:
                print("  !! " + problem)
            for line in lines:
                print(line)

        except Exception as read_err:
            print("Error reading constraints: {}".format(read_err))
