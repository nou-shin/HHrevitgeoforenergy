#! python3
import clr
clr.AddReference('RevitAPI')
from Autodesk.Revit.DB import (
    ViewPlan, ViewFamilyType, ViewFamily, FilteredElementCollector, Transaction
)

# Inputs:
#   doc    - Revit document
#   levels - Revit Level elements to create energy-zone plans for
# Output:
#   a - one ViewPlan per level (existing views are reused)


def create_views(doc, levels):
    floor_plan_vft = next(
        (vft for vft in FilteredElementCollector(doc).OfClass(ViewFamilyType)
         if vft.ViewFamily == ViewFamily.FloorPlan), None)
    if floor_plan_vft is None:
        print("No Floor Plan view family type found in this document.")
        return []

    existing = {v.Name: v for v in FilteredElementCollector(doc).OfClass(ViewPlan)}

    created_views = []
    for level in levels:
        view_name = "HH_ENERGY - {}".format(level.Name)
        match = existing.get(view_name)
        if match:
            print("Already exists, using: {}".format(view_name))
            created_views.append(match)
            continue

        try:
            new_view = ViewPlan.Create(doc, floor_plan_vft.Id, level.Id)
            new_view.Name = view_name
            existing[view_name] = new_view
            created_views.append(new_view)
            print("Created: {}".format(view_name))
        except Exception as err:
            print("Failed for level '{}': {}".format(level.Name, err))

    return created_views


if doc.IsModifiable:
    a = create_views(doc, levels)
else:
    t = Transaction(doc, "Create Energy Zone Views")
    t.Start()
    try:
        a = create_views(doc, levels)
        t.Commit()
    except Exception:
        t.RollBack()
        raise
