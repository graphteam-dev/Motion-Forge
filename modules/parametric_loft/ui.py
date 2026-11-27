# SPDX-License-Identifier: GPL-2.0-or-later
"""N-panel UI (3D Viewport > Sidebar > Loft)."""

from bpy.types import Panel, UIList

from . import nodes
from .ops import find_active_loft, lofts_using


class LOFT_UL_ProfileList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=f"{index + 1:02d}", icon="CURVE_DATA")
        if item.curve:
            row.prop(item.curve, "name", text="", emboss=False)
            if item.curve.type == "CURVE" and len(item.curve.data.splines) > 1:
                row.label(text=f"{len(item.curve.data.splines)}", icon="OUTLINER_DATA_CURVE")
            if item.reverse:
                row.label(text="", icon="ARROW_LEFTRIGHT")
            if item.start_offset:
                row.label(text=f"{item.start_offset:+d}")
        else:
            row.label(text="<Empty Slot>", icon="ERROR")


class LOFT_PT_MainPanel(Panel):
    bl_label = "Parametric Loft"
    bl_idname = "LOFT_PT_MainPanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Loft"

    def draw(self, context):
        layout = self.layout
        loft_obj = find_active_loft(context)
        obj = context.active_object

        # Editing a profile or guide: offer the way back.
        if loft_obj is None and obj is not None and obj.type == "CURVE":
            users = lofts_using(obj, context.scene)
            if users:
                box = layout.box()
                box.label(text=f"Used by {len(users)} loft(s)", icon="LINKED")
                for loft in users:
                    box.operator("parametric_loft.back_to_loft", text=f"Back to {loft.name}",
                                 icon="LOOP_BACK").loft_name = loft.name

        row = layout.row()
        row.scale_y = 1.3
        row.operator("parametric_loft.create_loft", text="Create Loft from Selected", icon="ADD")

        if loft_obj is None:
            if not (obj is not None and obj.type == "CURVE" and lofts_using(obj, context.scene)):
                layout.box().label(text="Select Curve objects or an active Loft.", icon="INFO")
            return

        cfg = loft_obj.parametric_loft
        layout.separator()
        row = layout.row()
        row.label(text="Profiles", icon="CURVE_BEZCIRCLE")
        row.operator("parametric_loft.reverse_profiles", text="Reverse", icon="ARROW_LEFTRIGHT")

        row = layout.row()
        row.template_list("LOFT_UL_ProfileList", "", cfg, "profiles", cfg, "active_profile_index", rows=5)
        col = row.column(align=True)
        col.operator("parametric_loft.add_selected_curves", icon="ADD", text="")
        col.operator("parametric_loft.add_empty_slot", icon="PLUS", text="")
        col.operator("parametric_loft.remove_profile", icon="REMOVE", text="")
        col.separator()
        col.operator("parametric_loft.move_profile", icon="TRIA_UP", text="").direction = "UP"
        col.operator("parametric_loft.move_profile", icon="TRIA_DOWN", text="").direction = "DOWN"
        col.separator()
        col.operator("parametric_loft.add_profile_at_cursor", icon="PIVOT_CURSOR", text="")
        col.operator("parametric_loft.insert_profile_between", icon="CENTER_ONLY", text="")

        idx = cfg.active_profile_index
        if 0 <= idx < len(cfg.profiles):
            item = cfg.profiles[idx]
            row = layout.row(align=True)
            row.prop(item, "curve", text="")
            row.operator("parametric_loft.select_profile_curve", text="", icon="RESTRICT_SELECT_OFF").edit = False
            row.operator("parametric_loft.select_profile_curve", text="", icon="EDITMODE_HLT").edit = True
            row = layout.row(align=True)
            row.prop(item, "reverse", toggle=True, icon="ARROW_LEFTRIGHT")
            row.prop(item, "start_offset")

        valid = [i.curve for i in cfg.profiles if i.curve is not None]
        if len(valid) < 2 and not (len(valid) == 1 and cfg.guide_curve):
            layout.label(text="Add a second profile, or a Rail Guide to sweep one.", icon="ERROR")
        else:
            counts = {len(c.data.splines) for c in valid if c.type == "CURVE"}
            if len(counts) > 1:
                layout.label(text=f"Profiles have different spline counts; using {min(counts)}.",
                             icon="INFO")
            if cfg.guide_curve and len(valid) == 1:
                layout.label(text="Sweeping the profile along the guide.", icon="CURVE_PATH")


class _Sub:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Loft"
    bl_parent_id = "LOFT_PT_MainPanel"

    @classmethod
    def poll(cls, context):
        return find_active_loft(context) is not None

    def cfg(self, context):
        return find_active_loft(context).parametric_loft


class LOFT_PT_Surface(_Sub, Panel):
    bl_label = "Surface"
    bl_idname = "LOFT_PT_Surface"

    def draw(self, context):
        cfg = self.cfg(context)
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        col = layout.column(align=True)
        col.prop(cfg, "u_resolution")
        col.prop(cfg, "adaptive_u", slider=True)
        col = layout.column(align=True)
        col.prop(cfg, "v_subdivisions")
        col.prop(cfg, "v_mode", text="V Mode")
        layout.use_property_split = False
        row = layout.row(align=True)
        row.prop(cfg, "close_u", toggle=True)
        row.prop(cfg, "close_v", toggle=True)
        row = layout.row(align=True)
        row.prop(cfg, "shade_smooth", toggle=True)
        row.prop(cfg, "flip_normals", toggle=True)


class LOFT_PT_Alignment(_Sub, Panel):
    bl_label = "Profile Alignment"
    bl_idname = "LOFT_PT_Alignment"

    def draw(self, context):
        cfg = self.cfg(context)
        layout = self.layout
        layout.prop(cfg, "auto_direction")
        row = layout.row()
        row.enabled = cfg.close_u
        row.prop(cfg, "match_starts")
        layout.label(text="Per profile: Reverse, Start Offset", icon="INFO")


class LOFT_PT_Caps(_Sub, Panel):
    bl_label = "Caps"
    bl_idname = "LOFT_PT_Caps"

    def draw(self, context):
        cfg = self.cfg(context)
        layout = self.layout
        can = cfg.close_u and not cfg.close_v
        if not can:
            layout.label(text="Caps need Close Profile on and Close Loft off.", icon="INFO")
        col = layout.column()
        col.enabled = can
        row = col.row(align=True)
        row.prop(cfg, "cap_start", toggle=True)
        row.prop(cfg, "cap_end", toggle=True)
        col.prop(cfg, "cap_style", text="")
        sub = col.column(align=True)
        sub.enabled = cfg.cap_style == "RINGS"
        sub.prop(cfg, "cap_rings")
        sub.prop(cfg, "cap_rounding")


class LOFT_PT_Shape(_Sub, Panel):
    bl_label = "Twist, Taper & Morph"
    bl_idname = "LOFT_PT_Shape"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        loft_obj = find_active_loft(context)
        cfg = loft_obj.parametric_loft
        layout = self.layout
        layout.prop(cfg, "twist_angle")
        layout.prop(cfg, "morph")
        rows = (
            (nodes.TAPER_NODE, "Taper (scale, start to end)"),
            (nodes.TWIST_NODE, "Twist (share of Twist Angle)"),
            (nodes.BLEND_NODE, "Morph (first to last shape)"),
        )
        for name, label in rows:
            node = nodes.get_curve_node(loft_obj, name)
            if node is None:
                layout.label(text="Add the profiles to edit the curves.", icon="INFO")
                return
            if name == nodes.BLEND_NODE and not cfg.morph:
                continue
            row = layout.row()
            row.label(text=label)
            row.operator("parametric_loft.reset_falloff", text="", icon="LOOP_BACK").which = name
            layout.template_curve_mapping(node, "mapping")


class LOFT_PT_Guide(_Sub, Panel):
    bl_label = "Rail Guide"
    bl_idname = "LOFT_PT_Guide"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        cfg = self.cfg(context)
        layout = self.layout
        row = layout.row(align=True)
        row.prop(cfg, "guide_curve", text="")
        row.operator("parametric_loft.select_guide_curve", text="", icon="RESTRICT_SELECT_OFF").edit = False
        row.operator("parametric_loft.select_guide_curve", text="", icon="EDITMODE_HLT").edit = True
        col = layout.column()
        col.enabled = cfg.guide_curve is not None
        col.prop(cfg, "path_segments")
        col = layout.column(align=True)
        col.scale_y = 0.8
        col.label(text="Shape bends the loft path", icon="INFO")
        col.label(text="Tilt (Ctrl T) banks the sections", icon="BLANK1")
        col.label(text="Radius (Alt S) scales the sections", icon="BLANK1")
        col.label(text="One profile + guide = sweep", icon="BLANK1")


class LOFT_PT_Shell(_Sub, Panel):
    bl_label = "Shell, Materials & UVs"
    bl_idname = "LOFT_PT_Shell"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        cfg = self.cfg(context)
        layout = self.layout
        layout.prop(cfg, "thickness")
        layout.prop(cfg, "side_material", text="Side")
        layout.prop(cfg, "cap_material", text="Caps")
        layout.prop(cfg, "uv_pack")


class LOFT_PT_Presets(_Sub, Panel):
    bl_label = "Presets"
    bl_idname = "LOFT_PT_Presets"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        row = layout.row(align=True)
        row.operator("parametric_loft.load_preset", text="Load", icon="PRESET")
        row.operator("parametric_loft.save_preset", text="Save", icon="ADD")
        row.operator("parametric_loft.delete_preset", text="", icon="TRASH")


class LOFT_PT_Output(_Sub, Panel):
    bl_label = "Display & Output"
    bl_idname = "LOFT_PT_Output"

    def draw(self, context):
        cfg = self.cfg(context)
        layout = self.layout
        layout.prop(cfg, "hide_curves")
        layout.prop(cfg, "show_overlay")
        layout.operator("parametric_loft.duplicate_with_profiles", icon="DUPLICATE")
        row = layout.row()
        row.scale_y = 1.2
        row.operator("parametric_loft.convert_to_mesh", icon="CHECKMARK")


CLASSES = (
    LOFT_UL_ProfileList,
    LOFT_PT_MainPanel,
    LOFT_PT_Surface,
    LOFT_PT_Alignment,
    LOFT_PT_Caps,
    LOFT_PT_Shape,
    LOFT_PT_Guide,
    LOFT_PT_Shell,
    LOFT_PT_Presets,
    LOFT_PT_Output,
)
