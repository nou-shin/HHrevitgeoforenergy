# HHrevitgeoforenergy
complimentary scripts for Rhino.Inside GH to process revit model for energy analysis

## Layout

The top folder holds the scripts used by the current definition (`HH_Energy - REVITPY3 PYREVIT.gh`), which works with the HH Energy pyRevit plugin. Each script is pasted into the Grasshopper Python 3 component of the same nickname.

| Group | Scripts |
|---|---|
| Massing | `MASS_ExtrudeReader`, `MASS_AtticBoolean`, `MASS_SolidIntersect` |
| Roofs | `ROOF_SrfClean`, `ROOF_SrfClean2` |
| Windows | `WNDW_LoadGeo`, `WNDW_GlassFilter`, `WNDW_BBox`, `WNDW_FaceSnap` |
| Output | `CFG_Units`, `CFG_Bake`, `CFG_Export` |

`archive/` keeps scripts the plugin has replaced or that are no longer wired in (zone writers and readers, view creation, zone naming, overlap checks, footprint), and `archive/Py2/` the original IronPython 2 versions.
