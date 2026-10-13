import Rhino
import Rhino.Geometry as rg

# Inputs:
#   crvs - overlapping zone boundary curves (closed or open)
# Output:
#   a - closed outline curve(s) of the combined footprint
#
# This is the scripted equivalent of the CurveBoolean command with every
# region selected. CreateBooleanRegions builds a planar arrangement: it
# shatters the curves at their intersections, works out every enclosed cell,
# and returns them. Overlapping and open curves are ordinary input to it.
#
# Curve.CreateBooleanUnion is a DIFFERENT operation - it unions closed
# regions pairwise, and that is the one that fails on the coincident edges
# shared zone walls produce.
#
# combine_regions=True merges touching cells, so the result is the outer
# boundary plus any courtyard loops, with interior walls gone.

TOL = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance

a = []

if crvs:
    flat = []
    for c in crvs:
        if c is None:
            continue
        d = c.DuplicateCurve()
        d.Transform(rg.Transform.PlanarProjection(rg.Plane.WorldXY))
        flat.append(d)

    result = rg.Curve.CreateBooleanRegions(
        flat, rg.Plane.WorldXY, True, TOL)

    if result is None:
        print("CreateBooleanRegions returned nothing.")
    else:
        for i in range(result.RegionCount):
            for c in result.RegionCurves(i):
                if c is not None:
                    a.append(c)
        print("Regions: {}, curves: {}".format(result.RegionCount, len(a)))
        result.Dispose()