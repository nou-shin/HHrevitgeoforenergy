#! python3
import clr
clr.AddReference('RevitAPI')
from Autodesk.Revit.DB import FilteredElementCollector, SelectionFilterElement

# Reads the apertures and shades picked in Revit with the HH Energy plugin:
# the selection sets "HH Energy Apertures" and "HH Energy Shades", coloured
# cyan and orange in the HH Energy 3D view. The 3D View button fills them
# from the starting rules and Add Aperture / Add Shade / Remove edit them, so
# what is coloured in that view is what comes out here. Replaces
# WNDW_LoadGeo (and its exterior/interior and glazed-door sorting) and the
# roof category input.
#
# Curtain walls are already broken into their panels by the plugin, so the
# apertures are windows, doors and curtain panels. Shades are whatever was
# picked: roofs, and any wall, floor or generic model that was added; their
# geometry goes to SHADE_SrfClean, which sorts roof-like from vertical.
#
# Grasshopper doesn't notice edits to the lists in Revit: the plugin's Load
# Geometry button recomputes this component (by its nickname,
# CFG_SelectionSets) and everything downstream.
#
# Inputs (all Item access, no type hint):
# doc     - Revit document
#
# Outputs:
# apertures - Revit elements in HH Energy Apertures
# shades    - Revit elements in HH Energy Shades
# missing   - names of the lists this model doesn't have yet (run 3D View)

APERTURE_SET = "HH Energy Apertures"
SHADE_SET = "HH Energy Shades"


def eid(element_id):
    """Version-safe ElementId -> int. Revit 2024+ uses .Value, earlier .IntegerValue."""
    if hasattr(element_id, 'Value'):
        return element_id.Value
    return element_id.IntegerValue


def find_set(document, name):
    for found in FilteredElementCollector(document).OfClass(SelectionFilterElement):
        if found.Name == name:
            return found
    return None


def set_elements(document, name):
    """Elements in the set, sorted by id so the order is stable, or None if
    the set doesn't exist."""
    selection = find_set(document, name)
    if selection is None:
        return None
    elements = [document.GetElement(i) for i in selection.GetElementIds()]
    # Ids of deleted elements can linger in a set until Revit cleans it.
    return sorted((e for e in elements if e is not None), key=lambda e: eid(e.Id))


def summary(elements):
    counts = {}
    for element in elements:
        name = element.Category.Name if element.Category else "Other"
        counts[name] = counts.get(name, 0) + 1
    return ", ".join("{} {}".format(n, name) for name, n in sorted(counts.items())) or "nothing"


apertures, shades, missing = [], [], []
if doc is None:
    print("No Revit document wired into doc.")
else:
    for name, out in ((APERTURE_SET, apertures), (SHADE_SET, shades)):
        found = set_elements(doc, name)
        if found is None:
            missing.append(name)
            print("{}: not in this model, run 3D View in the HH Energy tab.".format(name))
            continue
        out.extend(found)
        print("{}: {}".format(name, summary(found)))
