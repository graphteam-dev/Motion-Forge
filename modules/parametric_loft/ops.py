# SPDX-License-Identifier: GPL-2.0-or-later
"""Operators for Parametric Loft."""

import bpy
from bpy.props import EnumProperty, StringProperty
from bpy.types import Operator
from mathutils import Vector

from . import nodes, presets, props


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def find_active_loft(context):
    obj = context.active_object
    if obj and obj.parametric_loft.is_loft:
        return obj
    return None


def lofts_using(obj, scene):
    """Lofts in the scene that use obj as a profile or guide."""
    found = []
    for o in scene.objects:
        cfg = o.parametric_loft
        if not cfg.is_loft:
            continue
        if cfg.guide_curve == obj or any(item.curve == obj for item in cfg.profiles):
            found.append(o)
    return found


def world_center(obj):
    corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
    return sum(corners, Vector()) / len(corners)


def sort_spatially(curves):
    """Order curves along the axis on which their centres are most spread out.

    Blender does not record selection order, so this gives a predictable
    sequence; Reverse flips it if needed.
    """
    if len(curves) < 2:
        return list(curves)
    centers = {c: world_center(c) for c in curves}
    spread = [max(v[a] for v in centers.values()) - min(v[a] for v in centers.values()) for a in range(3)]
    axis = spread.index(max(spread))
    return sorted(curves, key=lambda c: (centers[c][axis], c.name))


def _add_profiles(cfg, curves, at=None):
    props.suspend["rebuild"] = True
    try:
        for curve in curves:
            cfg.profiles.add().curve = curve
            if at is not None:
                cfg.profiles.move(len(cfg.profiles) - 1, at)
                at += 1
    finally:
        props.suspend["rebuild"] = False


def _select_only(context, obj):
    for o in context.selected_objects:
        o.select_set(False)
    obj.hide_viewport = False
    obj.hide_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj


def _copy_curve(src, collections):
    new = src.copy()
    new.data = src.data.copy()
    for col in collections:
        col.objects.link(new)
    return new


def _active_item(cfg):
    i = cfg.active_profile_index
    return cfg.profiles[i] if 0 <= i < len(cfg.profiles) else None


class _LoftOp:
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return find_active_loft(context) is not None


# ---------------------------------------------------------------------------
# Create & profile list
# ---------------------------------------------------------------------------

class LOFT_OT_CreateLoft(Operator):
    bl_idname = "parametric_loft.create_loft"
    bl_label = "Create Loft from Selected"
    bl_description = "Generate a live Parametric Loft from the selected Curve objects"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT"

    def execute(self, context):
        curves = sort_spatially([o for o in context.selected_objects if o.type == "CURVE"])

        loft_obj = bpy.data.objects.new("Parametric_Loft", bpy.data.meshes.new("ParametricLoft_Mesh"))
        # Geometry is read in the loft's local space, so the surface stays on
        # the curves wherever the loft origin is.
        loft_obj.location = (curves[0].matrix_world.translation.copy() if curves
                             else context.scene.cursor.location.copy())
        context.collection.objects.link(loft_obj)

        cfg = loft_obj.parametric_loft
        cfg.is_loft = True
        _add_profiles(cfg, curves)
        if curves and curves[0].data.splines:
            cfg.close_u = curves[0].data.splines[0].use_cyclic_u
        nodes.rebuild_loft_node_tree(loft_obj)
        _select_only(context, loft_obj)

        if len(curves) < 2:
            self.report({"INFO"}, "Created Loft - add a second profile, or one profile and a Rail Guide")
        else:
            self.report({"INFO"}, f"Created Parametric Loft across {len(curves)} curves")
        return {"FINISHED"}


class LOFT_OT_AddSelectedCurves(_LoftOp, Operator):
    bl_idname = "parametric_loft.add_selected_curves"
    bl_label = "Add Selected Curves"
    bl_description = "Append the selected Curve objects to this Loft"

    @classmethod
    def poll(cls, context):
        return find_active_loft(context) is not None and any(o.type == "CURVE" for o in context.selected_objects)

    def execute(self, context):
        loft_obj = find_active_loft(context)
        cfg = loft_obj.parametric_loft
        existing = {item.curve for item in cfg.profiles if item.curve} | {cfg.guide_curve}
        new = sort_spatially([o for o in context.selected_objects if o.type == "CURVE" and o not in existing])
        _add_profiles(cfg, new)
        cfg.active_profile_index = max(0, len(cfg.profiles) - 1)
        nodes.rebuild_loft_node_tree(loft_obj)
        self.report({"INFO"}, f"Added {len(new)} profile curve(s)")
        return {"FINISHED"}


class LOFT_OT_AddEmptySlot(_LoftOp, Operator):
    bl_idname = "parametric_loft.add_empty_slot"
    bl_label = "Add Profile Slot"
    bl_description = "Add an empty profile slot to pick a Curve object"

    def execute(self, context):
        cfg = find_active_loft(context).parametric_loft
        cfg.profiles.add()
        cfg.active_profile_index = len(cfg.profiles) - 1
        return {"FINISHED"}


class LOFT_OT_RemoveProfile(_LoftOp, Operator):
    bl_idname = "parametric_loft.remove_profile"
    bl_label = "Remove Profile"
    bl_description = "Remove the highlighted profile from this Loft (the curve object is kept)"

    @classmethod
    def poll(cls, context):
        loft_obj = find_active_loft(context)
        return loft_obj is not None and _active_item(loft_obj.parametric_loft) is not None

    def execute(self, context):
        loft_obj = find_active_loft(context)
        cfg = loft_obj.parametric_loft
        idx = cfg.active_profile_index
        cfg.profiles.remove(idx)
        cfg.active_profile_index = max(0, min(idx, len(cfg.profiles) - 1))
        nodes.rebuild_loft_node_tree(loft_obj)
        return {"FINISHED"}


class LOFT_OT_MoveProfile(_LoftOp, Operator):
    bl_idname = "parametric_loft.move_profile"
    bl_label = "Move Profile"
    bl_description = "Reorder profile curves in the loft sequence"

    direction: EnumProperty(items=[("UP", "Up", ""), ("DOWN", "Down", "")])

    @classmethod
    def poll(cls, context):
        loft_obj = find_active_loft(context)
        return loft_obj is not None and len(loft_obj.parametric_loft.profiles) > 1

    def execute(self, context):
        loft_obj = find_active_loft(context)
        cfg = loft_obj.parametric_loft
        idx = cfg.active_profile_index
        target = idx - 1 if self.direction == "UP" else idx + 1
        if 0 <= target < len(cfg.profiles):
            cfg.profiles.move(idx, target)
            cfg.active_profile_index = target
            nodes.rebuild_loft_node_tree(loft_obj)
        return {"FINISHED"}


class LOFT_OT_ReverseProfiles(_LoftOp, Operator):
    bl_idname = "parametric_loft.reverse_profiles"
    bl_label = "Reverse Profile Order"
    bl_description = "Reverse the sequence of profile curves from start to end"

    @classmethod
    def poll(cls, context):
        loft_obj = find_active_loft(context)
        return loft_obj is not None and len(loft_obj.parametric_loft.profiles) > 1

    def execute(self, context):
        loft_obj = find_active_loft(context)
        cfg = loft_obj.parametric_loft
        rows = [(i.curve, i.reverse, i.start_offset) for i in cfg.profiles][::-1]
        props.suspend["rebuild"] = True
        try:
            for item, (curve, rev, off) in zip(cfg.profiles, rows):
                item.curve, item.reverse, item.start_offset = curve, rev, off
        finally:
            props.suspend["rebuild"] = False
        cfg.active_profile_index = len(cfg.profiles) - 1 - cfg.active_profile_index
        nodes.rebuild_loft_node_tree(loft_obj)
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Jump to / edit curves
# ---------------------------------------------------------------------------

class LOFT_OT_SelectProfileCurve(_LoftOp, Operator):
    bl_idname = "parametric_loft.select_profile_curve"
    bl_label = "Select Profile Curve"
    bl_description = "Unhide and select the highlighted profile curve"

    edit: bpy.props.BoolProperty(name="Edit Mode", default=False)

    @classmethod
    def poll(cls, context):
        loft_obj = find_active_loft(context)
        if not loft_obj or context.mode != "OBJECT":
            return False
        item = _active_item(loft_obj.parametric_loft)
        return item is not None and item.curve is not None

    def execute(self, context):
        curve = _active_item(find_active_loft(context).parametric_loft).curve
        _select_only(context, curve)
        if self.edit:
            bpy.ops.object.mode_set(mode="EDIT")
        return {"FINISHED"}


class LOFT_OT_SelectGuideCurve(_LoftOp, Operator):
    bl_idname = "parametric_loft.select_guide_curve"
    bl_label = "Select Guide Curve"
    bl_description = "Unhide and select the rail guide curve"

    edit: bpy.props.BoolProperty(name="Edit Mode", default=False)

    @classmethod
    def poll(cls, context):
        loft_obj = find_active_loft(context)
        return loft_obj is not None and context.mode == "OBJECT" and loft_obj.parametric_loft.guide_curve is not None

    def execute(self, context):
        _select_only(context, find_active_loft(context).parametric_loft.guide_curve)
        if self.edit:
            bpy.ops.object.mode_set(mode="EDIT")
        return {"FINISHED"}


class LOFT_OT_BackToLoft(Operator):
    bl_idname = "parametric_loft.back_to_loft"
    bl_label = "Back to Loft"
    bl_description = "Leave Edit Mode and select the loft that uses this curve"
    bl_options = {"REGISTER", "UNDO"}

    loft_name: StringProperty()

    def execute(self, context):
        loft_obj = bpy.data.objects.get(self.loft_name)
        if loft_obj is None:
            return {"CANCELLED"}
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        _select_only(context, loft_obj)
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# New profiles
# ---------------------------------------------------------------------------

class LOFT_OT_AddProfileAtCursor(_LoftOp, Operator):
    bl_idname = "parametric_loft.add_profile_at_cursor"
    bl_label = "Add Profile at Cursor"
    bl_description = (
        "Copy the highlighted profile, centre the copy on the 3D Cursor and insert it in the sequence "
        "where it falls along the loft"
    )

    @classmethod
    def poll(cls, context):
        loft_obj = find_active_loft(context)
        if not loft_obj or context.mode != "OBJECT":
            return False
        item = _active_item(loft_obj.parametric_loft)
        return item is not None and item.curve is not None

    def execute(self, context):
        loft_obj = find_active_loft(context)
        cfg = loft_obj.parametric_loft
        src = _active_item(cfg).curve
        new = _copy_curve(src, src.users_collection)
        new.matrix_world = src.matrix_world.copy()
        cursor = context.scene.cursor.location
        new.location += cursor - world_center(src)

        valid = [(i, item.curve) for i, item in enumerate(cfg.profiles) if item.curve]
        at = len(cfg.profiles)
        if len(valid) >= 2:
            a, z = world_center(valid[0][1]), world_center(valid[-1][1])
            axis = (z - a).normalized() if (z - a).length > 1e-9 else Vector((0, 0, 1))
            t_new = (cursor - a).dot(axis)
            at = next((i for i, c in valid if (world_center(c) - a).dot(axis) > t_new), at)
        _add_profiles(cfg, [new], at=at)
        cfg.active_profile_index = min(at, len(cfg.profiles) - 1)
        nodes.rebuild_loft_node_tree(loft_obj)
        self.report({"INFO"}, f"Inserted '{new.name}' as profile {cfg.active_profile_index + 1}")
        return {"FINISHED"}


class LOFT_OT_InsertProfileBetween(_LoftOp, Operator):
    bl_idname = "parametric_loft.insert_profile_between"
    bl_label = "Insert Profile Between"
    bl_description = "Copy the highlighted profile and place the copy halfway to the next profile"

    @classmethod
    def poll(cls, context):
        loft_obj = find_active_loft(context)
        if not loft_obj or context.mode != "OBJECT":
            return False
        cfg = loft_obj.parametric_loft
        i = cfg.active_profile_index
        return (0 <= i < len(cfg.profiles) - 1 and cfg.profiles[i].curve is not None
                and cfg.profiles[i + 1].curve is not None)

    def execute(self, context):
        loft_obj = find_active_loft(context)
        cfg = loft_obj.parametric_loft
        i = cfg.active_profile_index
        a, b = cfg.profiles[i].curve, cfg.profiles[i + 1].curve
        new = _copy_curve(a, a.users_collection)
        la, ra, sa = a.matrix_world.decompose()
        lb, rb, sb = b.matrix_world.decompose()
        from mathutils import Matrix
        new.matrix_world = Matrix.LocRotScale(la.lerp(lb, 0.5), ra.slerp(rb, 0.5), sa.lerp(sb, 0.5))
        new.location += (world_center(a) + world_center(b)) / 2 - world_center(new)
        _add_profiles(cfg, [new], at=i + 1)
        cfg.active_profile_index = i + 1
        nodes.rebuild_loft_node_tree(loft_obj)
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Falloff curves & presets
# ---------------------------------------------------------------------------

class LOFT_OT_ResetFalloff(_LoftOp, Operator):
    bl_idname = "parametric_loft.reset_falloff"
    bl_label = "Reset Curve"
    bl_description = "Reset this curve to its default shape"

    which: EnumProperty(items=[(n, n, "") for n in nodes.CURVE_NODES])

    def execute(self, context):
        if not nodes.reset_falloff_curve(find_active_loft(context), self.which):
            self.report({"WARNING"}, "Add the profiles first")
            return {"CANCELLED"}
        return {"FINISHED"}


_preset_items_cache = []


def _preset_items(self, context):
    items = [(f"B:{n}", n, "Built-in preset", "PRESET", i) for i, n in enumerate(presets.BUILTIN)]
    base = len(items)
    items += [(f"U:{n}", n, "Your preset", "USER", base + i) for i, n in enumerate(presets.user_presets())]
    _preset_items_cache[:] = items  # keep strings alive for Blender
    return _preset_items_cache


class LOFT_OT_LoadPreset(_LoftOp, Operator):
    bl_idname = "parametric_loft.load_preset"
    bl_label = "Load Preset"
    bl_description = "Apply a preset's settings and falloff curves to this loft"
    bl_property = "preset"

    preset: EnumProperty(name="Preset", items=_preset_items)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        try:
            presets.load(find_active_loft(context), self.preset)
        except (OSError, ValueError, KeyError) as exc:
            self.report({"ERROR"}, f"Could not load preset: {exc}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Loaded preset '{self.preset.partition(':')[2]}'")
        return {"FINISHED"}


class LOFT_OT_SavePreset(_LoftOp, Operator):
    bl_idname = "parametric_loft.save_preset"
    bl_label = "Save Preset"
    bl_description = "Save this loft's settings and falloff curves as a preset"

    name: StringProperty(name="Name", default="My Loft")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        try:
            presets.save(find_active_loft(context), self.name)
        except OSError as exc:
            self.report({"ERROR"}, f"Could not save preset: {exc}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Saved preset '{self.name}'")
        return {"FINISHED"}


_user_items_cache = []


def _user_preset_items(self, context):
    items = [(n, n, "") for n in presets.user_presets()] or [("", "No saved presets", "")]
    _user_items_cache[:] = items  # keep strings alive for Blender
    return _user_items_cache


class LOFT_OT_DeletePreset(Operator):
    bl_idname = "parametric_loft.delete_preset"
    bl_label = "Delete Preset"
    bl_description = "Delete one of your saved presets"
    bl_options = {"REGISTER"}
    bl_property = "preset"

    preset: EnumProperty(name="Preset", items=_user_preset_items)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        if self.preset and presets.delete(self.preset):
            self.report({"INFO"}, f"Deleted preset '{self.preset}'")
            return {"FINISHED"}
        return {"CANCELLED"}


# ---------------------------------------------------------------------------
# Duplicate & convert
# ---------------------------------------------------------------------------

class LOFT_OT_DuplicateWithProfiles(_LoftOp, Operator):
    bl_idname = "parametric_loft.duplicate_with_profiles"
    bl_label = "Duplicate with Profiles"
    bl_description = "Copy this loft together with its own copies of the profile and guide curves, then move it"

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and find_active_loft(context) is not None

    def execute(self, context):
        src = find_active_loft(context)
        cfg = src.parametric_loft
        mapping = {}
        for c in [i.curve for i in cfg.profiles if i.curve] + ([cfg.guide_curve] if cfg.guide_curve else []):
            if c not in mapping:
                mapping[c] = _copy_curve(c, c.users_collection)

        new = src.copy()
        new.data = src.data.copy()
        for col in src.users_collection:
            col.objects.link(new)
        ncfg = new.parametric_loft
        props.suspend["rebuild"] = True
        try:
            for item in ncfg.profiles:
                if item.curve in mapping:
                    item.curve = mapping[item.curve]
            if ncfg.guide_curve in mapping:
                ncfg.guide_curve = mapping[ncfg.guide_curve]
        finally:
            props.suspend["rebuild"] = False
        nodes.rebuild_loft_node_tree(new)

        for o in context.selected_objects:
            o.select_set(False)
        for c in mapping.values():
            if c.visible_get():
                c.select_set(True)
        new.select_set(True)
        context.view_layer.objects.active = new
        return {"FINISHED"}

    def invoke(self, context, event):
        result = self.execute(context)
        if "FINISHED" in result:
            bpy.ops.transform.translate("INVOKE_DEFAULT")
        return result


class LOFT_OT_ConvertToMesh(Operator):
    bl_idname = "parametric_loft.convert_to_mesh"
    bl_label = "Convert to Mesh"
    bl_description = "Apply the Parametric Loft modifier into standard editable mesh geometry"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and find_active_loft(context) is not None

    def execute(self, context):
        loft_obj = find_active_loft(context)
        mod = loft_obj.modifiers.get(nodes.MODIFIER_NAME)
        if mod:
            nt = mod.node_group
            with context.temp_override(object=loft_obj, active_object=loft_obj):
                bpy.ops.object.modifier_apply(modifier=mod.name)
            if nt is not None and nt.users == 0:
                bpy.data.node_groups.remove(nt)
        attr = loft_obj.data.attributes.get(nodes.MARKER_ATTR)
        if attr is not None:
            loft_obj.data.attributes.remove(attr)
        loft_obj.parametric_loft.is_loft = False
        self.report({"INFO"}, f"Applied '{loft_obj.name}' to mesh")
        return {"FINISHED"}


CLASSES = (
    LOFT_OT_CreateLoft,
    LOFT_OT_AddSelectedCurves,
    LOFT_OT_AddEmptySlot,
    LOFT_OT_RemoveProfile,
    LOFT_OT_MoveProfile,
    LOFT_OT_ReverseProfiles,
    LOFT_OT_SelectProfileCurve,
    LOFT_OT_SelectGuideCurve,
    LOFT_OT_BackToLoft,
    LOFT_OT_AddProfileAtCursor,
    LOFT_OT_InsertProfileBetween,
    LOFT_OT_ResetFalloff,
    LOFT_OT_LoadPreset,
    LOFT_OT_SavePreset,
    LOFT_OT_DeletePreset,
    LOFT_OT_DuplicateWithProfiles,
    LOFT_OT_ConvertToMesh,
)
