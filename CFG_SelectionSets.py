#! python3
import clr
clr.AddReference('RevitAPI')
from Autodesk.Revit.DB import FilteredElementCollector, SelectionFilterElement, View3D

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
# Only list members drawn in the HH Energy 3D view are sent: what is
# coloured there is exactly what comes out. A list can hold elements the
# view doesn't draw - another design option's roof, an element hidden in the
# view - and those stay behind.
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
VIEW_NAME = "HH Energy"  # the plugin's 3D view (hh_energy.VIEW_NAME)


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


def shown(document):
    """Element id values drawn in the HH Energy view (its design option,
    hidden elements and categories applied), or None without that view."""
    for view in FilteredElementCollector(document).OfClass(View3D):
        if not view.IsTemplate and view.Name == VIEW_NAME:
            return set(eid(i) for i in FilteredElementCollector(document, view.Id)
                       .WhereElementIsNotElementType().ToElementIds())
    return None


def in_model(element):
    """Without the view: leave out secondary design options, which Revit
    doesn't show by default."""
    option = element.DesignOption
    return option is None or option.IsPrimary


def set_elements(document, name, visible):
    """Elements in the set that are shown (see shown), sorted by id so the
    order is stable, or None if the set doesn't exist."""
    selection = find_set(document, name)
    if selection is None:
        return None
    elements = [document.GetElement(i) for i in selection.GetElementIds()]
    # Ids of deleted elements can linger in a set until Revit cleans it.
    elements = [e for e in elements if e is not None and
                (eid(e.Id) in visible if visible is not None else in_model(e))]
    return sorted(elements, key=lambda e: eid(e.Id))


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
    visible = shown(doc)
    for name, out in ((APERTURE_SET, apertures), (SHADE_SET, shades)):
        found = set_elements(doc, name, visible)
        if found is None:
            missing.append(name)
            print("{}: not in this model, run 3D View in the HH Energy tab.".format(name))
            continue
        out.extend(found)
        print("{}: {}".format(name, summary(found)))
