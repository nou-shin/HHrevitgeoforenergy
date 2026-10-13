import clr
clr.AddReference('RevitAPI')
from Autodesk.Revit.DB import UnitUtils

def get_conversion_factor(doc):
    """
    Revit API always returns values in feet internally.
    Returns the factor to convert to Rhino document units.
    For a Rhino model in meters: 0.3048
    For a Rhino model in feet: 1.0
    
    We check Rhino's document units rather than Revit's
    display units, since that's what matters for the
    geometry destination.
    """
    import Rhino
    rhino_units = Rhino.RhinoDoc.ActiveDoc.ModelUnitSystem
    
    # Rhino unit system enum values
    # UnitSystem.Feet = 5
    # UnitSystem.Meters = 4
    # UnitSystem.Millimeters = 2
    # UnitSystem.Centimeters = 3
    # UnitSystem.Inches = 8
    
    unit_name = str(rhino_units)
    
    if 'Meter' in unit_name and 'Milli' not in unit_name \
            and 'Centi' not in unit_name:
        return 0.3048          # feet to meters
    elif 'Feet' in unit_name or 'Foot' in unit_name:
        return 1.0             # feet to feet
    elif 'Millimeter' in unit_name:
        return 304.8           # feet to millimeters
    elif 'Centimeter' in unit_name:
        return 30.48           # feet to centimeters
    elif 'Inch' in unit_name:
        return 12.0            # feet to inches
    else:
        print("Unrecognized Rhino unit system: {} "
              "- defaulting to meters (0.3048)".format(unit_name))
        return 0.3048

def get_conversion_label(doc):
    """
    Revit API always returns values in feet internally.
    Returns the factor to convert to Rhino document units.
    For a Rhino model in meters: 0.3048
    For a Rhino model in feet: 1.0
    
    We check Rhino's document units rather than Revit's
    display units, since that's what matters for the
    geometry destination.
    """
    import Rhino
    rhino_units = Rhino.RhinoDoc.ActiveDoc.ModelUnitSystem
    
    # Rhino unit system enum values
    # UnitSystem.Feet = 5
    # UnitSystem.Meters = 4
    # UnitSystem.Millimeters = 2
    # UnitSystem.Centimeters = 3
    # UnitSystem.Inches = 8
    
    unit_name = str(rhino_units)
    
    if 'Meter' in unit_name and 'Milli' not in unit_name \
            and 'Centi' not in unit_name:
        return "m"          # feet to meters
    elif 'Feet' in unit_name or 'Foot' in unit_name:
        return "ft"            # feet to feet
    elif 'Millimeter' in unit_name:
        return "mm"          # feet to millimeters
    elif 'Centimeter' in unit_name:
        return "cm"           # feet to centimeters
    elif 'Inch' in unit_name:
        return "in"           # feet to inches
    else:
        print("Unrecognized Rhino unit system: {} "
              "- defaulting to meters (0.3048)".format(unit_name))
        return "m"

CONVERSION = get_conversion_factor(doc)
UNITLABEL = get_conversion_label(doc)