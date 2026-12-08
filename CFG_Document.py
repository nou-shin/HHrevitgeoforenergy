#! python3
import clr
clr.AddReference('RevitAPI')
clr.AddReference('RhinoInside.Revit')
from RhinoInside.Revit import Revit

# The Revit model the rest of the definition works on. Replaces Rhino.Inside's
# Active Document component: wire `doc` into every script's doc input
# (CFG_SelectionSets, MASS_ExtrudeReader, CFG_Export).
#
# The HH Energy plugin sets `target` to the title of the model whose button
# was clicked, and recomputes this component when that changes, so with
# several models open the definition always reads the model the button did.
# Linked models and families are never picked.
#
# Without the plugin (target empty) it uses the active model, as Active
# Document did.
#
# Inputs:
# target - model title, set by the plugin (Item access, str)
# Output:
# doc    - Revit document

PROJECTS_ONLY = lambda d: d is not None and not d.IsLinked and not d.IsFamilyDocument


def open_projects():
    app = Revit.ActiveDBApplication
    return [d for d in app.Documents if PROJECTS_ONLY(d)] if app is not None else []


def active_project():
    try:
        active = Revit.ActiveDBDocument
    except Exception:
        return None
    return active if PROJECTS_ONLY(active) else None


try:
    target
except NameError:
    target = None

key = str(target).strip() if target else ""
projects = open_projects()

if key:
    # Set by the plugin: that model or nothing, never a guess.
    doc = next((d for d in projects if d.Title == key), None)
else:
    doc = active_project() or (projects[0] if len(projects) == 1 else None)
if doc is None:
    print("No Revit model to work on.")
