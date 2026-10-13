#! python3
import Rhino

# Revit API always returns lengths in feet internally. This works out the
# factor to convert those feet into the Rhino document's units, plus a short
# label for printing. Rhino's units are checked rather than Revit's display
# units, since that's what matters for the geometry destination.
#
# Outputs:
#   CONVERSION - multiply a Revit length (feet) by this to get model units
#   UNITLABEL  - short unit label for display ("m", "ft", ...)

US = Rhino.UnitSystem

# (unit system, feet -> unit factor, label)
UNIT_TABLE = [
    (US.Meters, 0.3048, "m"),
    (US.Feet, 1.0, "ft"),
    (US.Millimeters, 304.8, "mm"),
    (US.Centimeters, 30.48, "cm"),
    (US.Inches, 12.0, "in"),
]


def get_unit_conversion():
    """(factor, label) for the active Rhino document's unit system."""
    rhino_units = Rhino.RhinoDoc.ActiveDoc.ModelUnitSystem
    for unit, factor, label in UNIT_TABLE:
        if rhino_units == unit:
            return factor, label
    print("Unrecognized Rhino unit system: {} "
          "- defaulting to meters (0.3048)".format(rhino_units))
    return 0.3048, "m"


CONVERSION, UNITLABEL = get_unit_conversion()
