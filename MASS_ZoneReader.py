#! python3
import json
import os

# Inputs:
# all_levels      - flat list of all Revit Level elements
# doc             - Revit document
# CONVERSION      - unit conversion factor (from CFG_Units)
# UNITLABEL       - unit label string (from CFG_Units)
# fallback_folder - (optional) folder path to use when the document
#                    has no usable local path, e.g. a model opened
#                    from Autodesk Construction Cloud. Must match
#                    the same input on MASS_ZoneWriter.
# Output:
# a - selected Level elements (matched from saved names)
# b - level name strings (parallel to a)
# c - level elevations in model units (parallel to a)

try:
    fallback_folder
except NameError:
    fallback_folder = None


def get_level_elevation(level):
    """
    ProjectElevation, not Elevation - must match MASS_ZoneWriter exactly,
    or matched levels here will sort/report differently than what was
    selected there. Level.Elevation's meaning depends on the level's
    "Elevation Base" type parameter (Project Base Point vs Survey
    Point); ProjectElevation always reports relative to the project
    origin regardless of that setting, which is what lines up with
    where converted geometry actually lands.
    """
    return level.ProjectElevation * CONVERSION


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


a, b, c = [], [], []

save_dir, doc_name, path_error = resolve_project_folder(doc, fallback_folder)
if path_error:
    print(path_error)
else:
    save_path = os.path.join(save_dir, "{}_energy_zones.json".format(doc_name))

    if not os.path.exists(save_path):
        print("No saved selection found at: {}".format(save_path))
    else:
        try:
            with open(save_path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)

            level_lookup = {lvl.Name: lvl for lvl in all_levels}

            matched = []
            unmatched = []
            for name in data.get('level_names', []):
                if name in level_lookup:
                    matched.append(level_lookup[name])
                else:
                    unmatched.append(name)

            if unmatched:
                print("Warning: saved levels not found "
                      "in current file: {}".format(unmatched))

            a = sorted(matched, key=get_level_elevation)
            b = [lvl.Name for lvl in a]
            c = [get_level_elevation(lvl) for lvl in a]

            print("Loaded {} levels:".format(len(a)))
            for name, elev in zip(b, c):
                print("  {} ({:.2f}{})".format(name, elev, UNITLABEL))

        except Exception as read_err:
            print("Error reading saved levels: {}".format(read_err))
            a, b, c = [], [], []
