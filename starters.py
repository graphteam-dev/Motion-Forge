# SPDX-License-Identifier: GPL-2.0-or-later
"""Starter scenes: small, ready-to-play examples of each tool.

Every starter is built in a new scene, so the user's own scene is never touched.
"""

import math

import bpy
from bpy.props import EnumProperty
from bpy.types import Menu, Operator


def _op(category, name):
    """An operator from a Motion Forge tool, or None when that tool is switched off."""
    group = getattr(bpy.ops, category, None)
    if group is None:
        return None
    op = getattr(group, name, None)
    try:
        op.get_rna_type()
    except (AttributeError, KeyError):
        return None
    return op


def _select_only(context, *objs):
    for o in context.view_layer.objects:
        o.select_set(False)
    for o in objs:
        o.select_set(True)
    if objs:
        context.view_layer.objects.active = objs[-1]


def _camera(context, location, look_at=(0.0, 0.0, 0.0), lens=50.0):
    cam = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
    cam.data.lens = lens
    context.collection.objects.link(cam)
    cam.location = location
    direction = cam.location - __import__("mathutils").Vector(look_at)
    cam.rotation_euler = direction.to_track_quat("Z", "Y").to_euler()
    context.scene.camera = cam
    return cam


def _sun(context, energy=3.0, rotation=(0.8, 0.2, 0.6)):
    sun = bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", "SUN"))
    sun.data.energy = energy
    sun.rotation_euler = rotation
    context.collection.objects.link(sun)
    return sun


def _material(name, color, roughness=0.4):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = (*color, 1.0)
        bsdf.inputs["Roughness"].default_value = roughness
    return mat


def _key(obj, path, frame, value):
    setattr(obj, path, value)
    obj.keyframe_insert(path, frame=frame)


ORANGE = (0.93, 0.31, 0.15)
PEACH = (0.98, 0.78, 0.68)


# -- Starters -----------------------------------------------------------------

def starter_cloner(context):
    create = _op("procedural_cloner", "create_cloner")
    if create is None:
        return "Turn on Procedural Cloner in Preferences first"
    from .modules import procedural_cloner as pc

    bpy.ops.mesh.primitive_cube_add(size=0.6, location=(0, 0, 0))
    src = context.active_object
    src.data.materials.append(_material("Clone Orange", ORANGE))
    create()
    cloner = context.active_object
    cloner.procedural_cloner.mode = "GRID"
    mod = pc.get_cloner_modifier(cloner)
    pc.set_input(mod, "Grid Count X", 9)
    pc.set_input(mod, "Grid Count Y", 9)
    pc.set_input(mod, "Grid Spacing", (0.8, 0.8, 0.8))
    pc.set_input(mod, "Effector Position", (0.0, 0.0, 1.2))
    pc.set_input(mod, "Effector Scale", (0.5, 0.5, 0.5))
    _op("procedural_cloner", "add_falloff_gizmo")()
    gizmo = context.active_object
    _key(gizmo, "location", 1, (-5.0, -2.0, 0.0))
    _key(gizmo, "location", 120, (5.0, 2.0, 0.0))
    pc.set_input(mod, "Random Enable", True)
    pc.set_input(mod, "Random Use Falloff", True)
    _camera(context, (9.0, -9.0, 7.0), lens=40)
    _sun(context)
    _select_only(context, cloner)
    return "Play the timeline: the falloff gizmo sweeps across the grid"


def starter_loft(context):
    create = _op("parametric_loft", "create_loft")
    if create is None:
        return "Turn on Parametric Loft in Preferences first"
    rings = []
    for z, r in ((0.0, 0.9), (0.6, 1.3), (1.6, 0.6), (2.4, 0.75)):
        bpy.ops.curve.primitive_bezier_circle_add(radius=r, location=(0, 0, z))
        rings.append(context.active_object)
    _select_only(context, *rings)
    create()
    loft = context.active_object
    cfg = loft.parametric_loft
    cfg.cap_end = False
    cfg.thickness = 0.04
    cfg.twist_angle = math.radians(30)
    loft.data.materials.append(_material("Vase", PEACH, 0.2))
    _camera(context, (6.0, -6.0, 4.0), (0, 0, 1.2), lens=45)
    _sun(context)
    _select_only(context, loft)
    return "Select a ring curve and scale or move it: the vase follows"


def starter_splines(context):
    create = _op("spline_generators", "create_generator")
    if create is None:
        return "Turn on Spline Generators in Preferences first"
    # Wine-glass profile for the Lathe
    cu = bpy.data.curves.new("Glass Profile", "CURVE")
    cu.dimensions = "3D"
    sp = cu.splines.new("POLY")
    pts = [(0.0, 0, 0.0), (0.7, 0, 0.0), (0.08, 0, 0.1), (0.08, 0, 1.0), (0.6, 0, 1.4), (0.7, 0, 2.2)]
    sp.points.add(len(pts) - 1)
    for p, co in zip(sp.points, pts):
        p.co = (*co, 1.0)
    prof = bpy.data.objects.new("Glass Profile", cu)
    context.collection.objects.link(prof)
    prof.location = (-2.0, 0, 0)
    _select_only(context, prof)
    create(mode="LATHE")
    glass = context.active_object
    glass.data.materials.append(_material("Glass", PEACH, 0.05))
    # A sweep that draws itself on
    bpy.ops.curve.primitive_bezier_curve_add(location=(1.5, 0, 0.5))
    path = context.active_object
    path.scale = (1.5, 1.5, 1.5)
    _select_only(context, path)
    create(mode="SWEEP")
    sweep = context.active_object
    sweep.data.materials.append(_material("Stroke", ORANGE))
    cfg = sweep.spline_generator
    cfg.sweep_end_growth = 0.0
    cfg.keyframe_insert("sweep_end_growth", frame=1)
    cfg.sweep_end_growth = 1.0
    cfg.keyframe_insert("sweep_end_growth", frame=60)
    _camera(context, (0.0, -8.0, 3.0), (0, 0, 0.8), lens=40)
    _sun(context)
    _select_only(context, glass)
    return "A lathed glass, and a sweep that grows over frames 1-60"


def starter_fracture(context):
    shatter = _op("procedural_fracture", "shatter_mesh")
    if shatter is None:
        return "Turn on Voronoi Fracture in Preferences first"
    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=3, radius=1.5)
    ball = context.active_object
    ball.data.materials.append(_material("Shell", PEACH))
    ball.procedural_fracture.piece_count = 40
    shatter()
    frac = context.active_object
    _op("procedural_fracture", "add_falloff_gizmo")()
    gizmo = context.active_object
    frac.procedural_fracture.falloff_radius = 2.0
    _key(gizmo, "location", 1, (0.0, 0.0, -4.0))
    _key(gizmo, "location", 120, (0.0, 0.0, 4.0))
    _camera(context, (7.0, -7.0, 4.0), lens=45)
    _sun(context)
    _select_only(context, frac)
    return "Play the timeline: the gizmo blasts the chunks as it passes"


def starter_product(context):
    rig = _op("motion_camera_rig", "create_rig")
    light = _op("studio_light_rig", "spawn_light")
    if rig is None or light is None:
        return "Turn on Camera Rig and Studio Lights in Preferences first"
    context.scene.render.engine = "CYCLES"
    bpy.ops.mesh.primitive_plane_add(size=30)
    floor = context.active_object
    floor.data.materials.append(_material("Floor", (0.05, 0.05, 0.06), 0.6))
    bpy.ops.mesh.primitive_monkey_add(location=(0, 0, 1.0))
    hero = context.active_object
    bpy.ops.object.shade_smooth()
    hero.data.materials.append(_material("Hero", ORANGE, 0.25))
    _select_only(context, hero)
    light(preset="SOFTBOX")
    _select_only(context, hero)
    light(preset="STRIP_RIM")
    rim = context.active_object
    rim.location = (-2.5, 2.5, 2.0)
    _select_only(context, hero)
    rig()
    cam = context.active_object
    cfg = cam.motion_cam_rig
    cfg.boom_distance = 6.0
    cfg.crane_height = 1.0
    cfg.orbit_pitch = math.radians(75)
    cfg.keyframe_insert("orbit_yaw", frame=1)
    cfg.orbit_yaw = math.radians(60)
    cfg.keyframe_insert("orbit_yaw", frame=120)
    cfg.enable_target_track = True
    _select_only(context, cam)
    return "A product turntable: camera rig orbit plus softbox and rim light (Cycles)"


def starter_takes(context):
    add = _op("take_system", "add_take")
    if add is None:
        return "Turn on Take Manager in Preferences first"
    bpy.ops.mesh.primitive_monkey_add(location=(0, 0, 1))
    bpy.ops.object.shade_smooth()
    hero = context.active_object
    bpy.ops.mesh.primitive_plane_add(size=20)
    sun = _sun(context, 4.0)
    lamp = bpy.data.objects.new("Lamp", bpy.data.lights.new("Lamp", "POINT"))
    lamp.data.energy = 300
    lamp.location = (2, -2, 3)
    context.collection.objects.link(lamp)
    wide = _camera(context, (8, -8, 5), (0, 0, 1), lens=35)
    wide.name = "Wide"
    close = _camera(context, (2.5, -2.5, 1.6), (0, 0, 1), lens=85)
    close.name = "Close"
    settings = context.scene.take_system
    plans = (("Day Wide", wide, 4.0, 0.0), ("Night Close", close, 0.2, 800.0), ("Day Close", close, 4.0, 0.0))
    for name, cam, sun_power, lamp_power in plans:
        add()
        take = settings.takes[settings.active_index]
        take.name = name
        take.override_camera = True
        take.camera = cam
        _select_only(context, sun, lamp)
        _op("take_system", "add_selected_lights")()
        for item in take.light_overrides:
            item.override_energy = True
            item.energy = sun_power if item.obj == sun else lamp_power
    settings.active_index = 0
    _select_only(context, hero)
    return "Three Takes: click one in the Takes panel to switch camera and lighting"


STARTERS = (
    ("CLONER", "Cloner + Falloff", "Grid cloner with an animated falloff gizmo", "MOD_ARRAY", starter_cloner),
    ("FRACTURE", "Fracture Blast", "Shattered sphere with a gizmo passing through", "MOD_EXPLODE", starter_fracture),
    ("LOFT", "Loft Vase", "A vase lofted through four ring curves", "SURFACE_NSURFACE", starter_loft),
    ("SPLINES", "Lathe + Sweep", "A lathed glass and a sweep that draws itself on", "CURVE_BEZCURVE", starter_splines),
    ("PRODUCT", "Product Turntable", "Camera rig orbit with softbox and rim light", "CAMERA_DATA", starter_product),
    ("TAKES", "Takes Demo", "Three Takes with different cameras and lighting", "RENDER_ANIMATION", starter_takes),
)


class MOTIONFORGE_OT_StarterScene(Operator):
    bl_idname = "motion_forge.starter_scene"
    bl_label = "Starter Scene"
    bl_description = "Build a small example in a new scene (your current scene is left as it is)"
    bl_options = {"REGISTER", "UNDO"}

    starter: EnumProperty(
        name="Starter",
        items=[(k, label, desc, icon, i) for i, (k, label, desc, icon, _fn) in enumerate(STARTERS)],
    )

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT"

    def execute(self, context):
        key, label, _desc, _icon, build = next(s for s in STARTERS if s[0] == self.starter)
        scene = bpy.data.scenes.new(f"Starter - {label}")
        scene.frame_start, scene.frame_end = 1, 120
        scene.world = bpy.data.worlds.new(f"{label} World")
        scene.world.color = (0.02, 0.02, 0.025)
        if context.window is not None:
            context.window.scene = scene
            message = build(bpy.context)
        else:
            layer = scene.view_layers[0]
            with context.temp_override(scene=scene, view_layer=layer, collection=scene.collection):
                message = build(bpy.context)
        self.report({"INFO"}, f"{label}: {message}")
        return {"FINISHED"}


class MOTIONFORGE_MT_Starters(Menu):
    bl_label = "Starter Scenes"
    bl_idname = "MOTIONFORGE_MT_starters"

    def draw(self, _context):
        layout = self.layout
        for key, label, _desc, icon, _fn in STARTERS:
            layout.operator("motion_forge.starter_scene", text=label, icon=icon).starter = key


CLASSES = (MOTIONFORGE_OT_StarterScene, MOTIONFORGE_MT_Starters)
