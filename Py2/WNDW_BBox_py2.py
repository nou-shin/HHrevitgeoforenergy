import Rhino.Geometry as rg

# Input: bbox_breps - list of Brep bounding boxes from GH Bounding Box component
#        windows - flat list of window elements (same order)
# Output: a - deduplicated windows
#         b - deduplicated bbox breps

dedupe_tolerance = 0.5  # meters

# Get center point from each Brep bounding box
centers = []
for brep in bbox_breps:
    # Get the RhinoCommon BoundingBox from the Brep
    rhino_bbox = brep.GetBoundingBox(True)
    center = rhino_bbox.Center
    centers.append(center)

# Deduplicate by center point proximity
kept_indices = []

for i, center_i in enumerate(centers):
    is_duplicate = False
    
    for kept_idx in kept_indices:
        center_kept = centers[kept_idx]
        
        dx = center_i.X - center_kept.X
        dy = center_i.Y - center_kept.Y
        dz = center_i.Z - center_kept.Z
        
        xy_dist = (dx**2 + dy**2) ** 0.5
        z_dist = abs(dz)
        
        if xy_dist < dedupe_tolerance and z_dist < dedupe_tolerance:
            is_duplicate = True
            break
    
    if not is_duplicate:
        kept_indices.append(i)

a = [windows[i] for i in kept_indices]
b = [bbox_breps[i] for i in kept_indices]

print("Input: {}  After dedup: {}  Removed: {}".format(
    len(windows), len(a), len(windows) - len(a)))