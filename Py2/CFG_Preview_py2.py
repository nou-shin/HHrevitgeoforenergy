"""Offsets planar surfaces symmetrically to build thin solids,
so preview geometry doesn't z-fight against coincident faces.

Inputs:
    srfs      - planar Surfaces or single-face Breps
    thickness - total thickness of the resulting solid (model units)
Output:
    a - thin solid Breps, offset equally to both sides of each input face
"""

import Rhino.Geometry as rg
import scriptcontext as sc

def to_face(geo):
    """Coerce a Surface or single-face Brep into a BrepFace."""
    if isinstance(geo, rg.BrepFace):
        return geo
    if isinstance(geo, rg.Brep):
        if geo.Faces.Count != 1:
            print("Skipped a brep with more than one face, pass single planar surfaces only.")
            return None
        return geo.Faces[0]
    if isinstance(geo, rg.Surface):
        return geo.ToBrep().Faces[0]
    return None

t = thickness if thickness else 0.01
half = t / 2.0
tol = sc.doc.ModelAbsoluteTolerance

solids = []
for s in srfs:
    face = to_face(s)
    if face is None:
        continue
    result = rg.Brep.CreateFromOffsetFace(face, half, tol, True, True)
    if result:
        solids.append(result)
    else:
        print("Offset failed on a surface, check that it's actually planar.")

a = solids