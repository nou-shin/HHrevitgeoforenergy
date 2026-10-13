import clr
clr.AddReference('RevitAPI')
clr.AddReference('RhinoInside.Revit')
from Autodesk.Revit.DB import (
    BuiltInCategory, FilteredElementCollector, Wall, Panel,
    CurtainSystem, ElementId
)
import RhinoInside.Revit

doc = RhinoInside.Revit.Revit.ActiveDBDocument

# ---------------------------------------------------------------------------
# Inputs:
#   additional_windows  - optional list of window elements from GH-side extractor
#   additional_doors    - optional list of door elements from GH-side extractor
# Outputs:
#   a - exterior openings (windows + doors + curtain panels)
#   b - interior openings
# ---------------------------------------------------------------------------

INCLUDE_SOLID_PANELS = False   # True to keep spandrel / wall-type curtain panels

_ID_ATTR = None

def eid(element_id):
    """Version-safe ElementId -> int. Revit 2024+ uses .Value, earlier .IntegerValue."""
    global _ID_ATTR
    if _ID_ATTR is None:
        _ID_ATTR = 'Value' if hasattr(element_id, 'Value') else 'IntegerValue'
    return getattr(element_id, _ID_ATTR)


def wall_function(host_type):
    """Wall Function enum: 0 Interior, 1 Exterior, 2 Foundation, 3 Retaining,
    4 Soffit, 5 Core-shaft. Treat 1 and 3 as exterior."""
    if host_type is None:
        return None
    for name in ["Function", "Wall Function", "Type Function"]:
        p = host_type.LookupParameter(name)
        if p and p.HasValue:
            return p.AsInteger()
    return None


def classify(elem):
    """Returns 'exterior' or 'interior' for a hosted family instance."""
    try:
        host = elem.Host
        if host is None:
            return 'interior'
        f = wall_function(doc.GetElement(host.GetTypeId()))
        return 'exterior' if f in (1, 2) else 'interior'
    except Exception as e:
        print("classify error: {}".format(e))
        return 'interior'


# --- 1. Base collectors ----------------------------------------------------
base_windows = list(FilteredElementCollector(doc)
    .OfCategory(BuiltInCategory.OST_Windows)
    .WhereElementIsNotElementType().ToElements())
base_doors = list(FilteredElementCollector(doc)
    .OfCategory(BuiltInCategory.OST_Doors)
    .WhereElementIsNotElementType().ToElements())

print("Base windows: {}  Base doors: {}".format(len(base_windows), len(base_doors)))

# --- 2. Merge GH-side extractor input -------------------------------------
seen = set()
all_hosted = []

def add(elem):
    try:
        i = eid(elem.Id)
    except Exception:
        return False
    if i in seen:
        return False
    seen.add(i)
    all_hosted.append(elem)
    return True

for e in base_windows + base_doors:
    add(e)

for label, extra in (("windows", additional_windows), ("doors", additional_doors)):
    if extra:
        n = sum(1 for e in extra if add(e))
        print("Additional {} merged: {} new".format(label, n))

# --- 3. Curtain walls and curtain systems ---------------------------------
curtain_panels = []      # (panel_element, 'exterior'|'interior')
solid_panels = []
skipped_empty = 0

def harvest_grid(grid, verdict):
    global skipped_empty
    if grid is None:
        return
    for pid in grid.GetPanelIds():
        if pid is None or pid == ElementId.InvalidElementId:
            skipped_empty += 1
            continue
        panel = doc.GetElement(pid)
        if panel is None:
            skipped_empty += 1
            continue
        if eid(panel.Id) in seen:      # curtain wall doors already collected
            continue
        seen.add(eid(panel.Id))
        if isinstance(panel, Panel):
            curtain_panels.append((panel, verdict))
        else:
            solid_panels.append((panel, verdict))

curtain_wall_count = 0
for w in FilteredElementCollector(doc).OfClass(Wall).WhereElementIsNotElementType():
    try:
        grid = w.CurtainGrid
    except Exception:
        grid = None
    if grid is None:
        continue
    curtain_wall_count += 1
    f = wall_function(doc.GetElement(w.GetTypeId()))
    harvest_grid(grid, 'exterior' if f in (1, 2) else 'interior')

cs_count = 0
for cs in FilteredElementCollector(doc).OfClass(CurtainSystem).WhereElementIsNotElementType():
    cs_count += 1
    try:
        for grid in cs.CurtainGrids:
            harvest_grid(grid, 'exterior')   # curtain systems have no Function param
    except Exception as e:
        print("curtain system error: {}".format(e))

print("Curtain walls: {}  Curtain systems: {}".format(curtain_wall_count, cs_count))
print("Curtain panels: {} glazed, {} solid, {} empty slots".format(
    len(curtain_panels), len(solid_panels), skipped_empty))

# --- 4. Classify ----------------------------------------------------------
exterior_openings = []
interior_openings = []

for elem in all_hosted:
    (exterior_openings if classify(elem) == 'exterior' else interior_openings).append(elem)

panel_set = curtain_panels + (solid_panels if INCLUDE_SOLID_PANELS else [])
for panel, verdict in panel_set:
    (exterior_openings if verdict == 'exterior' else interior_openings).append(panel)

print("Exterior: {}  Interior: {}".format(len(exterior_openings), len(interior_openings)))

a = exterior_openings
b = interior_openings