# SPDX-License-Identifier: GPL-2.0-or-later
import math
import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    PointerProperty,
    StringProperty,
)
from bpy.app.handlers import persistent
from bpy.types import Operator, Panel, PropertyGroup
from mathutils import Vector


AIM_CONSTRAINT_NAME = "StudioLight_AimTarget"


# ---------------------------------------------------------------------------
# Light Shader Builder
# ---------------------------------------------------------------------------

def rebuild_studio_light_shader(light_obj):
    """Build or update the procedural node tree on light_obj.data."""
    if not light_obj or light_obj.type != "LIGHT" or not hasattr(light_obj, "studio_light"):
        return

    cfg = light_obj.studio_light
    if not cfg.is_studio_light:
        return

    light = light_obj.data
    light.use_nodes = True
    nt = light.node_tree
    nodes = nt.nodes
    links = nt.links
    nodes.clear()

    out_node = nodes.new("ShaderNodeOutputLight")
    out_node.location = (900, 0)

    emission = nodes.new("ShaderNodeEmission")
    emission.location = (660, 0)
    emission.inputs["Strength"].default_value = 1.0
    links.new(emission.outputs["Emission"], out_node.inputs["Surface"])

    # Color Source: RGB vs Blackbody Kelvin
    if cfg.use_kelvin:
        bb = nodes.new("ShaderNodeBlackbody")
        bb.name = "SL Blackbody"
        bb.location = (220, 220)
        bb.inputs["Temperature"].default_value = cfg.kelvin_temp
        color_sock = bb.outputs["Color"]
    else:
        rgb = nodes.new("ShaderNodeRGB")
        rgb.name = "SL Color"
        rgb.location = (220, 220)
        rgb.outputs[0].default_value = (cfg.light_color[0], cfg.light_color[1], cfg.light_color[2], 1.0)
        color_sock = rgb.outputs["Color"]

    tex_coord = nodes.new("ShaderNodeTexCoord")
    tex_coord.location = (-900, -100)

    # Area lights use Parametric coordinates (0..1); Spot lights use Normal/Generated
    if light.type == "AREA":
        # The Geometry node's Parametric output is the 0-1 position across an area light.
        geom = nodes.new("ShaderNodeNewGeometry")
        geom.location = (-900, 120)
        base_coord = geom.outputs["Parametric"]
    else:
        base_coord = tex_coord.outputs["Normal"]

    mapping = nodes.new("ShaderNodeMapping")
    mapping.name = "SL Mapping"
    mapping.location = (-680, -100)
    mapping.inputs["Location"].default_value = (cfg.pattern_offset[0], cfg.pattern_offset[1], 0.0)
    mapping.inputs["Rotation"].default_value = (0.0, 0.0, cfg.pattern_rotation)
    mapping.inputs["Scale"].default_value = (cfg.pattern_scale, cfg.pattern_scale, 1.0)
    links.new(base_coord, mapping.inputs["Vector"])

    # Remap 0..1 parametric UV to -1..1 centered coordinates
    center_vec = nodes.new("ShaderNodeVectorMath")
    center_vec.location = (-460, -100)
    center_vec.operation = "MULTIPLY_ADD"
    links.new(mapping.outputs["Vector"], center_vec.inputs[0])
    center_vec.inputs[1].default_value = (2.0, 2.0, 0.0)
    center_vec.inputs[2].default_value = (-1.0, -1.0, 0.0)

    mask_sock = None

    if cfg.preset_mode == "SOFTBOX":
        vec_len = nodes.new("ShaderNodeVectorMath")
        vec_len.location = (-220, -100)
        vec_len.operation = "LENGTH"
        links.new(center_vec.outputs["Vector"], vec_len.inputs[0])

        map_soft = nodes.new("ShaderNodeMapRange")
        map_soft.name = "SL Mask"
        map_soft.location = (0, -100)
        map_soft.interpolation_type = "SMOOTHSTEP"
        map_soft.clamp = True
        links.new(vec_len.outputs["Value"], map_soft.inputs["Value"])
        map_soft.inputs["From Min"].default_value = max(0.0, 1.0 - cfg.edge_softness)
        map_soft.inputs["From Max"].default_value = 1.05
        map_soft.inputs["To Min"].default_value = 1.0
        map_soft.inputs["To Max"].default_value = 0.0
        mask_sock = map_soft.outputs["Result"]

    elif cfg.preset_mode == "RING_LIGHT":
        vec_len = nodes.new("ShaderNodeVectorMath")
        vec_len.location = (-220, -100)
        vec_len.operation = "LENGTH"
        links.new(center_vec.outputs["Vector"], vec_len.inputs[0])

        # Distance from ring center radius (0.65)
        sub_ring = nodes.new("ShaderNodeMath")
        sub_ring.location = (-20, -100)
        sub_ring.operation = "SUBTRACT"
        links.new(vec_len.outputs["Value"], sub_ring.inputs[0])
        sub_ring.inputs[1].default_value = 0.65

        abs_ring = nodes.new("ShaderNodeMath")
        abs_ring.location = (160, -100)
        abs_ring.operation = "ABSOLUTE"
        links.new(sub_ring.outputs["Value"], abs_ring.inputs[0])

        map_ring = nodes.new("ShaderNodeMapRange")
        map_ring.name = "SL Mask"
        map_ring.location = (340, -100)
        map_ring.interpolation_type = "SMOOTHSTEP"
        map_ring.clamp = True
        links.new(abs_ring.outputs["Value"], map_ring.inputs["Value"])
        map_ring.inputs["From Min"].default_value = max(0.02, cfg.ring_thickness * (1.0 - cfg.edge_softness))
        map_ring.inputs["From Max"].default_value = max(0.03, cfg.ring_thickness)
        map_ring.inputs["To Min"].default_value = 1.0
        map_ring.inputs["To Max"].default_value = 0.0
        mask_sock = map_ring.outputs["Result"]

    elif cfg.preset_mode == "STRIP_RIM":
        sep_xy = nodes.new("ShaderNodeSeparateXYZ")
        sep_xy.location = (-220, -100)
        links.new(center_vec.outputs["Vector"], sep_xy.inputs["Vector"])

        abs_x = nodes.new("ShaderNodeMath")
        abs_x.location = (-20, -100)
        abs_x.operation = "ABSOLUTE"
        links.new(sep_xy.outputs["X"], abs_x.inputs[0])

        map_strip = nodes.new("ShaderNodeMapRange")
        map_strip.name = "SL Mask"
        map_strip.location = (180, -100)
        map_strip.interpolation_type = "SMOOTHSTEP"
        map_strip.clamp = True
        links.new(abs_x.outputs["Value"], map_strip.inputs["Value"])
        map_strip.inputs["From Min"].default_value = max(0.0, 1.0 - cfg.edge_softness)
        map_strip.inputs["From Max"].default_value = 1.0
        map_strip.inputs["To Min"].default_value = 1.0
        map_strip.inputs["To Max"].default_value = 0.0
        mask_sock = map_strip.outputs["Result"]

    elif cfg.preset_mode == "GOBO_BLINDS":
        wave = nodes.new("ShaderNodeTexWave")
        wave.name = "SL Wave"
        wave.location = (-220, -100)
        wave.wave_type = "BANDS"
        wave.bands_direction = "Y"
        wave.wave_profile = "SIN"
        wave.inputs["Scale"].default_value = cfg.gobo_frequency
        wave.inputs["Distortion"].default_value = 0.0
        links.new(mapping.outputs["Vector"], wave.inputs["Vector"])

        ramp = nodes.new("ShaderNodeValToRGB")
        ramp.name = "SL Ramp"
        ramp.location = (60, -100)
        sharp = max(0.01, min(0.49, (1.0 - cfg.gobo_sharpness) * 0.45))
        ramp.color_ramp.elements[0].position = 0.5 - sharp
        ramp.color_ramp.elements[0].color = (0.0, 0.0, 0.0, 1.0)
        ramp.color_ramp.elements[1].position = 0.5 + sharp
        ramp.color_ramp.elements[1].color = (1.0, 1.0, 1.0, 1.0)
        links.new(wave.outputs["Fac"], ramp.inputs["Fac"])
        mask_sock = ramp.outputs["Color"]

    elif cfg.preset_mode == "GOBO_FOLIAGE":
        noise = nodes.new("ShaderNodeTexNoise")
        noise.name = "SL Noise"
        noise.location = (-220, -100)
        noise.inputs["Scale"].default_value = cfg.gobo_frequency * 1.5
        noise.inputs["Detail"].default_value = 4.0
        noise.inputs["Roughness"].default_value = 0.6
        links.new(mapping.outputs["Vector"], noise.inputs["Vector"])

        ramp = nodes.new("ShaderNodeValToRGB")
        ramp.name = "SL Ramp"
        ramp.location = (60, -100)
        sharp = max(0.01, min(0.45, (1.0 - cfg.gobo_sharpness) * 0.35))
        ramp.color_ramp.elements[0].position = max(0.05, 0.52 - sharp)
        ramp.color_ramp.elements[0].color = (0.0, 0.0, 0.0, 1.0)
        ramp.color_ramp.elements[1].position = min(0.95, 0.52 + sharp)
        ramp.color_ramp.elements[1].color = (1.0, 1.0, 1.0, 1.0)
        links.new(noise.outputs["Fac"], ramp.inputs["Fac"])
        mask_sock = ramp.outputs["Color"]

    elif cfg.preset_mode == "GOBO_IMAGE":
        tex_img = nodes.new("ShaderNodeTexImage")
        tex_img.name = "SL Image"
        tex_img.location = (-220, -100)
        tex_img.extension = "CLIP"
        if cfg.gobo_image:
            tex_img.image = cfg.gobo_image
        links.new(mapping.outputs["Vector"], tex_img.inputs["Vector"])
        mask_sock = tex_img.outputs["Color"]

    if mask_sock is not None:
        mix_col = nodes.new("ShaderNodeMix")
        mix_col.location = (440, 60)
        mix_col.data_type = "RGBA"
        mix_col.blend_type = "MULTIPLY"
        mix_col.inputs["Factor"].default_value = 1.0
        links.new(color_sock, mix_col.inputs[6])
        links.new(mask_sock, mix_col.inputs[7])
        links.new(mix_col.outputs[2], emission.inputs["Color"])
    else:
        links.new(color_sock, emission.inputs["Color"])


GOBO_MODES = {"GOBO_BLINDS", "GOBO_FOLIAGE", "GOBO_IMAGE"}


def _shader_signature(cfg):
    """What changes the node layout; anything else is updated in place."""
    image = cfg.gobo_image.name if cfg.gobo_image else ""
    return f"{cfg.preset_mode}|{cfg.use_kelvin}|{image}"


def apply_light_values(light_obj, scene=None):
    """Write every value onto the light and its nodes without rebuilding.

    Also runs on frame change, so keyframed settings and pattern drift
    animate in playback and renders."""
    cfg = light_obj.studio_light
    light = light_obj.data
    scene = scene or bpy.context.scene

    if light.energy != cfg.energy:
        light.energy = cfg.energy
    light.use_shadow = cfg.cast_shadows
    if light_obj.visible_camera != cfg.visible_to_camera:
        light_obj.visible_camera = cfg.visible_to_camera

    if cfg.preset_mode in GOBO_MODES:
        if light.type == "SPOT":
            light.spot_size = cfg.spot_cone_angle
            light.spot_blend = cfg.spot_blend
            light.shadow_soft_size = cfg.gobo_radius
    elif light.type == "AREA":
        light.size = cfg.size_x
        if cfg.preset_mode != "RING_LIGHT":
            light.size_y = cfg.size_y
        if hasattr(light, "spread"):
            light.spread = cfg.beam_spread

    nt = light.node_tree
    if nt is None:
        return
    nodes = nt.nodes
    if "SL Color" in nodes:
        nodes["SL Color"].outputs[0].default_value = (*cfg.light_color[:3], 1.0)
    if "SL Blackbody" in nodes:
        nodes["SL Blackbody"].inputs["Temperature"].default_value = cfg.kelvin_temp
    mapping = nodes.get("SL Mapping")
    if mapping is not None:
        fps = scene.render.fps / scene.render.fps_base
        t = (scene.frame_current + scene.frame_subframe) / fps
        mapping.inputs["Location"].default_value = (
            cfg.pattern_offset[0] + cfg.pattern_drift[0] * t,
            cfg.pattern_offset[1] + cfg.pattern_drift[1] * t, 0.0)
        mapping.inputs["Rotation"].default_value = (0.0, 0.0, cfg.pattern_rotation)
        mapping.inputs["Scale"].default_value = (cfg.pattern_scale, cfg.pattern_scale, 1.0)
    mask = nodes.get("SL Mask")
    if mask is not None:
        if cfg.preset_mode == "RING_LIGHT":
            lo = max(0.02, cfg.ring_thickness * (1.0 - cfg.edge_softness))
            hi = max(0.03, cfg.ring_thickness)
        elif cfg.preset_mode == "SOFTBOX":
            lo, hi = max(0.0, 1.0 - cfg.edge_softness), 1.05
        else:
            lo, hi = max(0.0, 1.0 - cfg.edge_softness), 1.0
        mask.inputs["From Min"].default_value = lo
        mask.inputs["From Max"].default_value = hi
    if "SL Wave" in nodes:
        nodes["SL Wave"].inputs["Scale"].default_value = cfg.gobo_frequency
    if "SL Noise" in nodes:
        nodes["SL Noise"].inputs["Scale"].default_value = cfg.gobo_frequency * 1.5
    ramp = nodes.get("SL Ramp")
    if ramp is not None:
        els = ramp.color_ramp.elements
        if cfg.preset_mode == "GOBO_BLINDS":
            sharp = max(0.01, min(0.49, (1.0 - cfg.gobo_sharpness) * 0.45))
            els[0].position, els[1].position = 0.5 - sharp, 0.5 + sharp
        else:
            sharp = max(0.01, min(0.45, (1.0 - cfg.gobo_sharpness) * 0.35))
            els[0].position, els[1].position = max(0.05, 0.52 - sharp), min(0.95, 0.52 + sharp)


def sync_studio_light(light_obj):
    """Light type, aim constraint and shader layout, then all values."""
    if not light_obj or light_obj.type != "LIGHT" or not hasattr(light_obj, "studio_light"):
        return
    cfg = light_obj.studio_light
    if not cfg.is_studio_light:
        return

    light = light_obj.data
    if cfg.preset_mode in GOBO_MODES:
        if light.type != "SPOT":
            light.type = "SPOT"
            light = light_obj.data
    else:
        if light.type != "AREA":
            light.type = "AREA"
            light = light_obj.data
        light.shape = "SQUARE" if cfg.preset_mode == "RING_LIGHT" else "RECTANGLE"

    con = light_obj.constraints.get(AIM_CONSTRAINT_NAME)
    if cfg.aim_target:
        if not con or con.type != "TRACK_TO":
            con = light_obj.constraints.new(type="TRACK_TO")
            con.name = AIM_CONSTRAINT_NAME
        con.target = cfg.aim_target
        con.track_axis = "TRACK_NEGATIVE_Z"
        con.up_axis = "UP_Y"
        con.influence = 1.0
    elif con:
        light_obj.constraints.remove(con)

    sig = _shader_signature(cfg) + f"|{light.type}"
    if light.node_tree is None or cfg.shader_signature != sig or "SL Mapping" not in light.node_tree.nodes:
        rebuild_studio_light_shader(light_obj)
        cfg.shader_signature = sig
    apply_light_values(light_obj)
    light_obj.update_tag()


def on_studio_light_updated(self, context):
    obj = self.id_data
    if obj and obj.type == "LIGHT":
        sync_studio_light(obj)


@persistent
def _on_frame_change(scene, depsgraph=None):
    """Keyframed settings and pattern drift: update animated Studio Lights each frame."""
    for obj in scene.objects:
        if obj.type != "LIGHT":
            continue
        cfg = getattr(obj, "studio_light", None)
        if cfg is None or not cfg.is_studio_light:
            continue
        drifting = cfg.pattern_drift[0] != 0.0 or cfg.pattern_drift[1] != 0.0
        if drifting or obj.animation_data is not None:
            apply_light_values(obj, scene)


# ---------------------------------------------------------------------------
# Property Group
# ---------------------------------------------------------------------------

class STUDIOLIGHT_PG_ObjectSettings(PropertyGroup):
    is_studio_light: BoolProperty(default=False, options={"HIDDEN"})
    shader_signature: StringProperty(options={"HIDDEN"})
    aim_target: PointerProperty(
        name="Aim Target",
        type=bpy.types.Object,
        update=on_studio_light_updated,
    )

    preset_mode: EnumProperty(
        name="Light Type",
        items=[
            ("SOFTBOX", "Softbox", "Area light with smooth quadratic edge vignette", "LIGHT_AREA", 0),
            ("RING_LIGHT", "Ring Light", "Concentric ring catchlight mask", "MESH_CIRCLE", 1),
            ("STRIP_RIM", "Rim Strip", "Narrow edge-highlight gradient strip", "IPO_LINEAR", 2),
            ("GOBO_BLINDS", "Blinds Gobo", "Procedural Venetian blinds shadow projector", "LIGHT_SPOT", 3),
            ("GOBO_FOLIAGE", "Foliage Gobo", "Organic dappled leaf shadow projector", "OUTLINER_OB_FORCE_FIELD", 4),
            ("GOBO_IMAGE", "Image Gobo", "Custom texture mask projector", "IMAGE_DATA", 5),
        ],
        default="SOFTBOX",
        update=on_studio_light_updated,
    )

    # Power & Color
    energy: FloatProperty(
        name="Power (W)",
        default=250.0,
        min=0.0,
        update=on_studio_light_updated,
    )
    use_kelvin: BoolProperty(
        name="Use Kelvin Temperature",
        default=False,
        update=on_studio_light_updated,
    )
    kelvin_temp: FloatProperty(
        name="Temperature (K)",
        default=5600.0,
        min=1500.0,
        max=12000.0,
        update=on_studio_light_updated,
    )
    light_color: FloatVectorProperty(
        name="Color",
        subtype="COLOR",
        size=3,
        default=(1.0, 1.0, 1.0),
        min=0.0,
        max=1.0,
        update=on_studio_light_updated,
    )
    cast_shadows: BoolProperty(
        name="Cast Shadows",
        default=True,
        update=on_studio_light_updated,
    )
    visible_to_camera: BoolProperty(
        name="Seen by Camera",
        default=False,
        update=on_studio_light_updated,
    )

    # Area Light Geometry
    size_x: FloatProperty(
        name="Width",
        subtype="DISTANCE",
        default=2.0,
        min=0.01,
        update=on_studio_light_updated,
    )
    size_y: FloatProperty(
        name="Height",
        subtype="DISTANCE",
        default=1.2,
        min=0.01,
        update=on_studio_light_updated,
    )
    beam_spread: FloatProperty(
        name="Beam Spread",
        subtype="ANGLE",
        default=math.radians(110.0),
        min=math.radians(5.0),
        max=math.radians(180.0),
        update=on_studio_light_updated,
    )
    edge_softness: FloatProperty(
        name="Edge Softness",
        subtype="FACTOR",
        default=0.45,
        min=0.0,
        max=1.0,
        update=on_studio_light_updated,
    )
    ring_thickness: FloatProperty(
        name="Ring Width",
        subtype="FACTOR",
        default=0.22,
        min=0.02,
        max=0.6,
        update=on_studio_light_updated,
    )

    # Gobo Projector Controls
    spot_cone_angle: FloatProperty(
        name="Cone Angle",
        subtype="ANGLE",
        default=math.radians(55.0),
        min=math.radians(5.0),
        max=math.radians(175.0),
        update=on_studio_light_updated,
    )
    spot_blend: FloatProperty(
        name="Cone Feather",
        subtype="FACTOR",
        default=0.25,
        min=0.0,
        max=1.0,
        update=on_studio_light_updated,
    )
    gobo_radius: FloatProperty(
        name="Shadow Sharpness Radius",
        description="Smaller radius produces crisper gobo shadows",
        subtype="DISTANCE",
        default=0.03,
        min=0.001,
        max=2.0,
        update=on_studio_light_updated,
    )
    gobo_frequency: FloatProperty(
        name="Pattern Frequency",
        default=6.0,
        min=0.2,
        max=50.0,
        update=on_studio_light_updated,
    )
    gobo_sharpness: FloatProperty(
        name="Pattern Contrast",
        subtype="FACTOR",
        default=0.75,
        min=0.0,
        max=1.0,
        update=on_studio_light_updated,
    )
    pattern_scale: FloatProperty(
        name="Pattern Scale",
        default=1.0,
        min=0.05,
        max=20.0,
        update=on_studio_light_updated,
    )
    pattern_rotation: FloatProperty(
        name="Pattern Rotation",
        subtype="ANGLE",
        default=0.0,
        update=on_studio_light_updated,
    )
    pattern_offset: FloatVectorProperty(
        name="Pattern Offset",
        size=2,
        default=(0.0, 0.0),
        update=on_studio_light_updated,
    )
    pattern_drift: FloatVectorProperty(
        name="Drift per Second",
        description="Slide the pattern continuously (blinds sliding, leaves in the wind)",
        size=2,
        default=(0.0, 0.0),
        update=on_studio_light_updated,
    )
    gobo_image: PointerProperty(
        name="Gobo Texture",
        type=bpy.types.Image,
        update=on_studio_light_updated,
    )


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

def _find_active_studio_light(context):
    obj = context.active_object
    if obj and obj.type == "LIGHT" and obj.studio_light.is_studio_light:
        return obj
    return None


class STUDIOLIGHT_OT_SpawnLight(Operator):
    bl_idname = "studio_light_rig.spawn_light"
    bl_label = "Spawn Studio Light"
    bl_description = "Create a procedural Studio Light aimed at the active object or 3D cursor"
    bl_options = {"REGISTER", "UNDO"}

    preset: EnumProperty(
        items=[
            ("SOFTBOX", "Softbox", ""),
            ("RING_LIGHT", "Ring Light", ""),
            ("STRIP_RIM", "Rim Strip", ""),
            ("GOBO_BLINDS", "Gobo Projector", ""),
        ],
        default="SOFTBOX",
    )

    def execute(self, context):
        subject = context.active_object
        target_loc = subject.matrix_world.translation.copy() if subject else context.scene.cursor.location.copy()

        # Spawn Aim Target Empty
        target = bpy.data.objects.new(f"StudioLight_{self.preset.title()}_Target", None)
        target.empty_display_type = "PLAIN_AXES"
        target.empty_display_size = 0.35
        target.location = target_loc
        context.collection.objects.link(target)

        # Spawn Light Object
        light_type = "SPOT" if self.preset == "GOBO_BLINDS" else "AREA"
        light_data = bpy.data.lights.new(name=f"StudioLight_{self.preset.title()}", type=light_type)
        light_obj = bpy.data.objects.new(name=f"StudioLight_{self.preset.title()}", object_data=light_data)
        light_obj.location = target_loc + Vector((2.5, -2.5, 2.2))
        context.collection.objects.link(light_obj)

        cfg = light_obj.studio_light
        cfg.is_studio_light = True
        cfg.aim_target = target
        cfg.preset_mode = self.preset

        if self.preset == "STRIP_RIM":
            cfg.size_x = 0.35
            cfg.size_y = 2.8
            cfg.energy = 400.0
        elif self.preset == "RING_LIGHT":
            cfg.size_x = 1.6
            cfg.energy = 220.0
        elif self.preset == "GOBO_BLINDS":
            cfg.energy = 800.0

        sync_studio_light(light_obj)

        bpy.ops.object.select_all(action="DESELECT")
        light_obj.select_set(True)
        context.view_layer.objects.active = light_obj
        self.report({"INFO"}, f"Created {self.preset.replace('_', ' ').title()} Rig")
        return {"FINISHED"}


class STUDIOLIGHT_OT_SnapTarget(Operator):
    bl_idname = "studio_light_rig.snap_target"
    bl_label = "Aim at Selected Object"
    bl_description = "Move the active Studio Light's Aim Target to the other selected object"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        light_obj = _find_active_studio_light(context)
        return light_obj is not None and len(context.selected_objects) > 1

    def execute(self, context):
        light_obj = _find_active_studio_light(context)
        target = light_obj.studio_light.aim_target
        if not target:
            return {"CANCELLED"}

        for obj in context.selected_objects:
            if obj != light_obj and obj != target:
                target.location = obj.matrix_world.translation.copy()
                self.report({"INFO"}, f"Aimed '{light_obj.name}' at '{obj.name}'")
                return {"FINISHED"}

        return {"CANCELLED"}


class STUDIOLIGHT_OT_LinkSelectedObjects(Operator):
    bl_idname = "studio_light_rig.link_selected"
    bl_label = "Link Selected Objects to Light"
    bl_description = "Create or update a Light Linking receiver collection containing selected objects"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        light_obj = _find_active_studio_light(context)
        return light_obj is not None and len(context.selected_objects) > 1

    def execute(self, context):
        light_obj = _find_active_studio_light(context)
        col = light_obj.light_linking.receiver_collection
        if col is None:
            col = bpy.data.collections.new(f"{light_obj.name}_Receivers")
            light_obj.light_linking.receiver_collection = col

        added = 0
        for obj in context.selected_objects:
            if obj == light_obj or obj == light_obj.studio_light.aim_target:
                continue
            if obj.name not in col.objects:
                col.objects.link(obj)
                added += 1

        self.report({"INFO"}, f"Linked {added} object(s) to '{light_obj.name}'")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# UI Panels
# ---------------------------------------------------------------------------

class STUDIOLIGHT_PT_MainPanel(Panel):
    bl_label = "Studio Lights"
    bl_idname = "STUDIOLIGHT_PT_MainPanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Studio Light"

    def draw(self, context):
        layout = self.layout
        light_obj = _find_active_studio_light(context)

        # Quick Spawn Presets
        box = layout.box()
        box.label(text="Create Studio Light Rig", icon="LIGHT_AREA")
        grid = box.grid_flow(row_major=True, columns=2, even_columns=True, align=True)
        for preset_id, label, icon_name in (
            ("SOFTBOX", "Softbox", "LIGHT_AREA"),
            ("RING_LIGHT", "Ring Light", "MESH_CIRCLE"),
            ("STRIP_RIM", "Rim Strip", "IPO_LINEAR"),
            ("GOBO_BLINDS", "Gobo Spot", "LIGHT_SPOT"),
        ):
            op = grid.operator("studio_light_rig.spawn_light", text=label, icon=icon_name)
            op.preset = preset_id

        if not light_obj:
            layout.label(text="Select a Studio Light to edit parameters.", icon="INFO")
            return

        cfg = light_obj.studio_light

        layout.separator()
        layout.prop(cfg, "preset_mode", text="Mode")

        row = layout.row(align=True)
        row.prop(cfg, "aim_target", text="Target")
        row.operator("studio_light_rig.snap_target", text="", icon="SNAP_ON")

        # Power & Color Box
        box = layout.box()
        box.label(text="Intensity & Color", icon="LIGHT_SUN")
        box.prop(cfg, "energy")
        box.prop(cfg, "use_kelvin", toggle=True)
        if cfg.use_kelvin:
            box.prop(cfg, "kelvin_temp")
        else:
            box.prop(cfg, "light_color", text="")

        row = box.row(align=True)
        row.prop(cfg, "cast_shadows", toggle=True)
        row.prop(cfg, "visible_to_camera", toggle=True)

        # Beam & Gobo Controls
        if context.scene.render.engine != "CYCLES":
            layout.label(text="Light patterns and gobos render in Cycles", icon="INFO")
        box = layout.box()
        if cfg.preset_mode in {"GOBO_BLINDS", "GOBO_FOLIAGE", "GOBO_IMAGE"}:
            box.label(text="Gobo Projector Settings", icon="LIGHT_SPOT")
            col = box.column(align=True)
            col.prop(cfg, "spot_cone_angle")
            col.prop(cfg, "spot_blend")
            col.prop(cfg, "gobo_radius")

            if cfg.preset_mode == "GOBO_IMAGE":
                box.template_ID(cfg, "gobo_image", open="image.open")
            else:
                col = box.column(align=True)
                col.prop(cfg, "gobo_frequency")
                col.prop(cfg, "gobo_sharpness")

            col = box.column(align=True)
            col.prop(cfg, "pattern_scale")
            col.prop(cfg, "pattern_rotation")
            col.prop(cfg, "pattern_offset")
            col.prop(cfg, "pattern_drift")
        else:
            box.label(text="Softbox & Beam Shape", icon="LIGHT_AREA")
            col = box.column(align=True)
            col.prop(cfg, "size_x")
            if cfg.preset_mode != "RING_LIGHT":
                col.prop(cfg, "size_y")
            col.prop(cfg, "beam_spread")
            col.prop(cfg, "edge_softness")
            if cfg.preset_mode == "RING_LIGHT":
                col.prop(cfg, "ring_thickness")

        # Native Light Linking Box
        box = layout.box()
        box.label(text="Light Linking", icon="LINKED")
        box.prop(light_obj.light_linking, "receiver_collection", text="Receivers")
        box.prop(light_obj.light_linking, "blocker_collection", text="Blockers")
        box.operator("studio_light_rig.link_selected", icon="ADD")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

CLASSES = (
    STUDIOLIGHT_PG_ObjectSettings,
    STUDIOLIGHT_OT_SpawnLight,
    STUDIOLIGHT_OT_SnapTarget,
    STUDIOLIGHT_OT_LinkSelectedObjects,
    STUDIOLIGHT_PT_MainPanel,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.Object.studio_light = PointerProperty(type=STUDIOLIGHT_PG_ObjectSettings)
    if _on_frame_change not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(_on_frame_change)


def unregister():
    if _on_frame_change in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(_on_frame_change)
    if hasattr(bpy.types.Object, "studio_light"):
        del bpy.types.Object.studio_light

    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
