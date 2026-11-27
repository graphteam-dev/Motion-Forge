# SPDX-License-Identifier: GPL-2.0-or-later
"""Per-object settings for Parametric Loft."""

import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import PropertyGroup

from . import nodes

# Set while an operator changes several settings at once, so the update
# callbacks do not rebuild the node tree for every single change.
suspend = {"rebuild": False}


def on_param_changed(self, context):
    nodes.sync_modifier_inputs(self.id_data)


def on_rebuild(self, context):
    if not suspend["rebuild"]:
        nodes.rebuild_loft_node_tree(self.id_data)


def _guide_poll(self, obj):
    return obj.type == "CURVE" and all(item.curve != obj for item in self.profiles)


class LOFT_PG_ProfileItem(PropertyGroup):
    curve: PointerProperty(
        name="Profile Curve",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == "CURVE",
        update=on_rebuild,
    )
    reverse: BoolProperty(
        name="Reverse",
        description="Run this profile the other way round (applied before Auto Direction)",
        default=False,
        update=on_rebuild,
    )
    start_offset: IntProperty(
        name="Start Offset",
        description="Move this profile's start point by this many U samples (closed profiles)",
        default=0,
        min=-512,
        max=512,
        update=on_rebuild,
    )


def _p(**kw):
    """Live setting: synced onto the modifier input without a rebuild."""
    kw.setdefault("update", on_param_changed)
    return kw


class LOFT_PG_ObjectSettings(PropertyGroup):
    is_loft: BoolProperty(default=False, options={"HIDDEN"})
    topo_sig: StringProperty(default="", options={"HIDDEN"})

    profiles: CollectionProperty(type=LOFT_PG_ProfileItem)
    active_profile_index: IntProperty(default=0)

    # Surface ---------------------------------------------------------------
    u_resolution: IntProperty(**_p(
        name="U Resolution", description="Vertices around each profile",
        default=32, min=3, max=512))
    v_subdivisions: IntProperty(**_p(
        name="V Subdivisions",
        description="Rows between neighbouring profiles: each span is split into 2^level steps",
        default=1, min=0, max=6))
    v_mode: EnumProperty(
        name="V Interpolation",
        description="How the surface runs from one profile to the next",
        items=[
            ("CATMULL", "Smooth", "Catmull-Rom: smooth and passes exactly through every profile"),
            ("LINEAR", "Linear", "Straight sections between profiles"),
            ("BSPLINE", "B-Spline", "Smoothest; uses inner profiles as guides without touching them"),
        ],
        default="CATMULL",
        update=on_rebuild,
    )
    close_u: BoolProperty(**_p(
        name="Close Profile (U)", description="Close each cross-section loop", default=True))
    close_v: BoolProperty(**_p(
        name="Close Loft (V)", description="Bridge the last profile back to the first", default=False))
    adaptive_u: FloatProperty(**_p(
        name="Adaptive U",
        description="Put more vertices where the profiles bend and fewer on straight parts",
        default=0.0, min=0.0, max=1.0, subtype="FACTOR"))
    flip_normals: BoolProperty(**_p(name="Flip Normals", description="Invert face direction", default=False))
    shade_smooth: BoolProperty(**_p(name="Shade Smooth", description="Smooth shading on the sides", default=True))

    # Alignment -------------------------------------------------------------
    auto_direction: BoolProperty(**_p(
        name="Auto Direction",
        description="Reverse profiles that run the other way from the one before them",
        default=True))
    match_starts: BoolProperty(**_p(
        name="Match Start Points",
        description="Rotate each closed profile so its start lines up with the previous profile's start",
        default=True))

    # Caps ------------------------------------------------------------------
    cap_start: BoolProperty(**_p(name="Start", description="Close the first opening", default=True))
    cap_end: BoolProperty(**_p(name="End", description="Close the last opening", default=True))
    cap_style: EnumProperty(
        name="Cap Style",
        items=[
            ("FAN", "Fan", "Triangles meeting at the centre"),
            ("NGON", "N-gon", "One flat face"),
            ("TRIS", "Triangles", "Flat, evenly triangulated face"),
            ("RINGS", "Quad Rings", "Concentric quad rings, best for subdivision and rounding"),
        ],
        default="FAN",
        update=on_rebuild,
    )
    cap_rings: IntProperty(**_p(
        name="Rings", description="Quad rings in each cap", default=3, min=1, max=32))
    cap_rounding: FloatProperty(**_p(
        name="Rounding",
        description="Round the edge where the side meets the cap (Quad Rings caps); adds this much length",
        default=0.0, min=0.0, soft_max=1.0, subtype="DISTANCE"))

    # Shape -----------------------------------------------------------------
    twist_angle: FloatProperty(**_p(
        name="Twist Angle",
        description="Twist around the spine at the end of the loft; the Twist curve shapes how it builds up",
        default=0.0, subtype="ANGLE"))
    morph: BoolProperty(**_p(
        name="Morph First to Last",
        description=(
            "Blend the cross-section from the first profile's shape to the last one's, following the "
            "Morph curve; middle profiles then only steer the path"
        ),
        default=False))

    # Guide -----------------------------------------------------------------
    guide_curve: PointerProperty(
        name="Rail Guide",
        description=(
            "Optional curve the loft follows. Its shape bends the path, Tilt banks the sections and point "
            "Radius scales them. With one profile and a guide, the profile is swept along the guide"
        ),
        type=bpy.types.Object,
        poll=_guide_poll,
        update=on_rebuild,
    )
    path_segments: IntProperty(**_p(
        name="Path Segments",
        description="Minimum rows along the loft when it follows a guide",
        default=64, min=1, max=2048))

    # Shell & materials -------------------------------------------------------
    thickness: FloatProperty(**_p(
        name="Thickness",
        description="Wall thickness: positive grows outward along the normals, negative inward",
        default=0.0, soft_min=-1.0, soft_max=1.0, subtype="DISTANCE"))
    side_material: PointerProperty(
        name="Side Material", type=bpy.types.Material, update=on_rebuild,
        description="Material for the side surface")
    cap_material: PointerProperty(
        name="Cap Material", type=bpy.types.Material, update=on_rebuild,
        description="Material for the caps and the rim of a thickened shell")
    uv_pack: BoolProperty(**_p(
        name="Pack UVs",
        description="Fit the side and cap UV islands inside 0-1 (side 0-0.7, caps on the right)",
        default=False))

    # Display ---------------------------------------------------------------
    hide_curves: BoolProperty(**_p(
        name="Hide Source Curves",
        description="Hide the profile and guide curves in the viewport and renders",
        default=False))
    show_overlay: BoolProperty(
        name="Show Profile Overlay",
        description="Show profile numbers and start direction arrows in the viewport",
        default=True)


# Settings saved in presets (falloff curves are saved separately).
PRESET_KEYS = (
    "u_resolution", "v_subdivisions", "v_mode", "close_u", "close_v", "adaptive_u",
    "flip_normals", "shade_smooth", "auto_direction", "match_starts", "cap_start",
    "cap_end", "cap_style", "cap_rings", "cap_rounding", "twist_angle", "morph",
    "path_segments", "thickness", "uv_pack",
)

CLASSES = (LOFT_PG_ProfileItem, LOFT_PG_ObjectSettings)
