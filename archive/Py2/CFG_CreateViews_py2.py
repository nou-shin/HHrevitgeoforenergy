import clr
clr.AddReference('RevitAPI')
from Autodesk.Revit.DB import ViewPlan, ViewFamilyType, ViewFamily, FilteredElementCollector, Transaction

def create_views(doc, levels):
    view_family_types = FilteredElementCollector(doc).OfClass(ViewFamilyType)
    floor_plan_vft = None
    for vft in view_family_types:
        if vft.ViewFamily == ViewFamily.FloorPlan:
            floor_plan_vft = vft
            break

    created_views = []

    for level in levels:
        view_name = "HH_ENERGY - {}".format(level.Name)
        existing = FilteredElementCollector(doc).OfClass(ViewPlan)
        match = next((v for v in existing if v.Name == view_name), None)
        if match:
            print("Already exists, using: {}".format(view_name))
            created_views.append(match)
            continue

        try:
            new_view = ViewPlan.Create(doc, floor_plan_vft.Id, level.Id)
            new_view.Name = view_name
            created_views.append(new_view)
            print("Created: {}".format(view_name))
        except Exception as e:
            print("Failed for level '{}': {}".format(level.Name, e))

    return created_views


if doc.IsModifiable:
    a = create_views(doc, levels)
else:
    t = Transaction(doc, "Create Energy Zone Views")
    t.Start()
    a = create_views(doc, levels)
    t.Commit()