# HHrevitgeoforenergy
complimentary scripts for Rhino.Inside GH to process revit model for energy analysis

## Layout

The top folder holds the scripts used by the current definition (`HH_Energy - REVITPY3 PYREVIT.gh`), which works with the HH Energy pyRevit plugin. Each script is pasted into the Grasshopper Python 3 component of the same nickname.

| Group | Scripts |
|---|---|
| Massing | `MASS_ExtrudeReader`, `MASS_AtticBoolean`, `MASS_SolidIntersect` |
| Roofs and shades | `SHADE_SrfClean` sorts every shade by shape: roof-like ones (roofs, floors used as roofs, canopies) go on to `ROOF_SrfClean`, `ROOF_SrfClean2`; vertical ones (fins, walls) are cleaned there |
| Windows | `WNDW_BBox`, `WNDW_FaceSnap` |
| Input | `CFG_Document`: the Revit model the definition works on, set by the plugin to the model whose button was clicked (replaces Active Document; wire it into every `doc` input). `CFG_SelectionSets`: the apertures and shades lists picked in Revit with the plugin (3D View, Add Aperture, Add Shade, Remove) |
| Output | `CFG_Units`, `CFG_Bake`, `CFG_Export` (splits shared room faces again before writing, on copies, so hand edits in Rhino can't break adjacencies) |

`archive/` keeps scripts the plugin has replaced or that are no longer wired in (zone writers and readers, view creation, zone naming, overlap checks, footprint, and `WNDW_LoadGeo` / `WNDW_GlassFilter`, replaced by `CFG_SelectionSets`), and `archive/Py2/` the original IronPython 2 versions.
