import ast
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import uuid

import bpy
from bpy.app.handlers import persistent
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup, UIList


# ---------------------------------------------------------------------------
# Helpers & Dynamic Enums
# ---------------------------------------------------------------------------

# Blender requires Python to keep references to dynamic enum strings,
# otherwise the UI can show garbage text or crash.
_engine_items_cache = []
_parent_items_cache = []


def _walk_engine_classes(cls):
    for sub in cls.__subclasses__():
        yield sub
        yield from _walk_engine_classes(sub)


def get_render_engines(self, context):
    """Dynamically fetch all available render engines.

    The RNA enum only lists engines built into Blender's C code, so engines
    registered from Python (Cycles, third-party) are collected from
    RenderEngine subclasses.
    """
    global _engine_items_cache
    items = []
    seen = set()

    engine_prop = bpy.types.RenderSettings.bl_rna.properties.get("engine")
    if engine_prop:
        for item in engine_prop.enum_items:
            items.append((item.identifier, item.name, item.description))
            seen.add(item.identifier)

    for cls in _walk_engine_classes(bpy.types.RenderEngine):
        idname = getattr(cls, "bl_idname", "")
        if idname and idname not in seen:
            items.append((idname, getattr(cls, "bl_label", idname) or idname, ""))
            seen.add(idname)

    if "BLENDER_WORKBENCH" not in seen:
        items.append(("BLENDER_WORKBENCH", "Workbench", ""))

    _engine_items_cache = items or [("CYCLES", "Cycles", "")]
    return _engine_items_cache


def _uses_eevee(scene) -> bool:
    return (
        "EEVEE" in scene.render.engine
        and hasattr(scene, "eevee")
        and hasattr(scene.eevee, "taa_render_samples")
    )


def _scene_samples(scene):
    if scene.render.engine == "CYCLES" and hasattr(scene, "cycles"):
        return scene.cycles.samples
    if _uses_eevee(scene):
        return scene.eevee.taa_render_samples
    return None


def sanitize_take_name(name: str) -> str:
    cleaned = re.sub(r"[^\w\-_.]", "_", name.strip())
    return cleaned or "Take"


def resolve_take_filepath(raw_path: str, take_name: str) -> str:
    safe_name = sanitize_take_name(take_name)
    return raw_path.replace("$TAKE", safe_name)


def fallback_take_filepath(base: str, take_name: str) -> str:
    """Build a per-Take output path from the scene's original output path."""
    base = base or "//renders/"
    safe_name = sanitize_take_name(take_name)
    if base.endswith(("/", "\\")):
        return f"{base}{safe_name}_"
    return f"{base}_{safe_name}_"


def _redraw_ui():
    wm = bpy.context.window_manager
    if not wm:
        return
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type in {"VIEW_3D", "PROPERTIES"}:
                area.tag_redraw()


# ---------------------------------------------------------------------------
# Take Tree (Parent-Child Inheritance)
# ---------------------------------------------------------------------------

def new_uid() -> str:
    return uuid.uuid4().hex[:12]


def ensure_uids(settings):
    """Give every Take a unique id (Takes from v1.0 files have none)."""
    seen = set()
    for take in settings.takes:
        if not take.uid or take.uid in seen:
            take.uid = new_uid()
        seen.add(take.uid)


def find_take(settings, uid):
    if not uid:
        return None
    for take in settings.takes:
        if take.uid == uid:
            return take
    return None


def take_chain(settings, take):
    """Return the Takes from the top ancestor down to `take` (root first)."""
    chain = [take]
    seen = {take.uid}
    current = find_take(settings, take.parent_uid)
    while current is not None and current.uid not in seen:  # guards against cycles
        seen.add(current.uid)
        chain.append(current)
        current = find_take(settings, current.parent_uid)
    chain.reverse()
    return chain


def is_descendant(settings, node, ancestor) -> bool:
    """True when `node` sits anywhere below `ancestor` in the Take tree."""
    if not ancestor.uid:
        return False
    seen = set()
    current = find_take(settings, node.parent_uid)
    while current is not None and current.uid not in seen:
        if current.uid == ancestor.uid:
            return True
        seen.add(current.uid)
        current = find_take(settings, current.parent_uid)
    return False


def inherited_source(settings, take, flag):
    """Nearest ancestor that sets `flag`, or None."""
    for ancestor in reversed(take_chain(settings, take)[:-1]):
        if getattr(ancestor, flag):
            return ancestor
    return None


def effective_filepath(settings, take):
    """Resolved output path from the Take chain, or None if none sets one."""
    path = None
    for item in take_chain(settings, take):
        if item.override_filepath and item.filepath:
            path = item.filepath
    return resolve_take_filepath(path, take.name) if path else None


def user_filepath(scene):
    """The scene's own output path, not one a Take put there."""
    settings = scene.take_system
    if settings.applied_filepath and scene.render.filepath == settings.applied_filepath:
        return settings.base_filepath
    return scene.render.filepath


def _parent_items(self, context):
    global _parent_items_cache
    items = [("NONE", "None", "This Take stands alone", "BLANK1", 0)]
    settings = self.id_data.take_system
    for i, take in enumerate(settings.takes):
        if take.uid == self.uid or not take.uid:
            continue
        if is_descendant(settings, take, self):
            continue
        items.append((take.uid, take.name, f"Inherit settings from {take.name}", "LINKED", i + 1))
    _parent_items_cache = items
    return _parent_items_cache


def _get_parent(self):
    if not self.parent_uid:
        return 0
    for i, take in enumerate(self.id_data.take_system.takes):
        if take.uid == self.parent_uid:
            return i + 1
    return 0


def _set_parent(self, value):
    settings = self.id_data.take_system
    if value == 0:
        self.parent_uid = ""
        return
    idx = value - 1
    if 0 <= idx < len(settings.takes):
        target = settings.takes[idx]
        if target.uid and target.uid != self.uid and not is_descendant(settings, target, self):
            self.parent_uid = target.uid


def _on_parent_changed(self, context):
    settings = self.id_data.take_system
    if settings.is_batch_rendering or not settings.auto_apply:
        return
    if 0 <= settings.active_index < len(settings.takes):
        active = settings.takes[settings.active_index]
        if active.uid == self.uid:
            apply_take_to_scene(self.id_data, active)


# ---------------------------------------------------------------------------
# Light & Shader Helpers
# ---------------------------------------------------------------------------

SHADER_INPUTS = (
    ("BASE_COLOR", "Base Color", "COLOR"),
    ("ROUGHNESS", "Roughness", "FLOAT"),
    ("METALLIC", "Metallic", "FLOAT"),
    ("EMISSION_COLOR", "Emission Color", "COLOR"),
    ("EMISSION_STRENGTH", "Emission Strength", "FLOAT"),
    ("ALPHA", "Alpha", "FLOAT"),
)
SHADER_INPUT_INFO = {ident: (socket, kind) for ident, socket, kind in SHADER_INPUTS}


def _light_radius_attr(light):
    return {"SUN": "angle", "AREA": "size"}.get(light.type, "shadow_soft_size")


def _light_radius_label(light):
    return {"SUN": "Angle", "AREA": "Size"}.get(light.type, "Radius")


def _light_spread_attr(light):
    return {"SPOT": "spot_size", "AREA": "spread"}.get(light.type)


def _read_light(light):
    spread_attr = _light_spread_attr(light)
    return (
        round(light.energy, 6),
        tuple(round(c, 6) for c in light.color),
        round(getattr(light, _light_radius_attr(light)), 6),
        round(getattr(light, spread_attr), 6) if spread_attr else None,
    )


def _principled_node(material, node_name=""):
    if not material or not material.node_tree:
        return None
    nodes = material.node_tree.nodes
    node = nodes.get(node_name) if node_name else None
    if node is None:
        node = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None)
    return node


def find_shader_socket(material, node_name, input_id):
    node = _principled_node(material, node_name)
    info = SHADER_INPUT_INFO.get(input_id)
    if node is None or info is None:
        return None
    socket = node.inputs.get(info[0])
    if socket is None or not hasattr(socket, "default_value"):
        return None
    return socket


def _socket_value(socket):
    value = socket.default_value
    try:
        return tuple(round(v, 6) for v in value)
    except TypeError:
        return round(value, 6)


def _store_shader_value(item, socket):
    if SHADER_INPUT_INFO[item.input_id][1] == "COLOR":
        item.color_value = tuple(socket.default_value)[:4]
    else:
        item.float_value = socket.default_value


# ---------------------------------------------------------------------------
# Capture & Apply
# ---------------------------------------------------------------------------

def capture_take_from_scene(scene, take):
    """Populate or update a Take's overrides using the current scene state."""
    take.camera = scene.camera
    take.world = scene.world
    take.render_engine = scene.render.engine

    samples = _scene_samples(scene)
    if samples is not None:
        take.samples = samples

    take.frame_start = scene.frame_start
    take.frame_end = scene.frame_end

    take.resolution_x = scene.render.resolution_x
    take.resolution_y = scene.render.resolution_y
    take.resolution_percentage = scene.render.resolution_percentage

    for item in take.object_overrides:
        if item.obj:
            item.hide_viewport = item.obj.hide_viewport
            item.hide_render = item.obj.hide_render
            if len(item.obj.material_slots) > item.material_slot_index:
                item.material = item.obj.material_slots[item.material_slot_index].material

    for item in take.collection_overrides:
        if item.collection:
            item.hide_viewport = item.collection.hide_viewport
            item.hide_render = item.collection.hide_render

    for item in take.light_overrides:
        if item.obj and item.obj.type == "LIGHT":
            _capture_light(item)

    for item in take.shader_overrides:
        socket = find_shader_socket(item.material, item.node_name, item.input_id)
        if socket is not None:
            _store_shader_value(item, socket)

    for item in take.tool_overrides:
        refresh_tool_override(item)


def _capture_light(item):
    light = item.obj.data
    item.energy = light.energy
    item.color = light.color
    item.radius = getattr(light, _light_radius_attr(light))
    spread_attr = _light_spread_attr(light)
    if spread_attr:
        item.spread = getattr(light, spread_attr)


# ---------------------------------------------------------------------------
# Change List & Scene Baseline
# ---------------------------------------------------------------------------
# Every override is expressed as (key, label, value). The key names one
# property on one data-block; the value is plain JSON (data-blocks by name).
# Before a Take first changes a property, the scene's own value is saved in
# the baseline, so switching Takes can put the scene back first.

_POINTER_SOURCES = {"camera": "objects", "world": "worlds", "material": "materials"}


def change_key(kind, ident, attr):
    return json.dumps([kind, ident, attr])


def _resolve_target(scene, kind, ident):
    if kind == "scene":
        return scene
    if kind == "render":
        return scene.render
    if kind == "cycles":
        return getattr(scene, "cycles", None)
    if kind == "eevee":
        return getattr(scene, "eevee", None)
    if kind == "obj":
        return bpy.data.objects.get(ident)
    if kind == "col":
        return bpy.data.collections.get(ident)
    if kind == "light":
        obj = bpy.data.objects.get(ident)
        return obj.data if obj is not None and obj.type == "LIGHT" else None
    if kind == "slot":
        obj = bpy.data.objects.get(ident[0])
        if obj is not None and len(obj.material_slots) > ident[1]:
            return obj.material_slots[ident[1]]
        return None
    if kind == "socket":
        mat = bpy.data.materials.get(ident[0])
        if mat is None or mat.node_tree is None:
            return None
        node = mat.node_tree.nodes.get(ident[1])
        return node.inputs.get(ident[2]) if node is not None else None
    return None


def _to_json(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bpy.types.ID):
        return value.name
    try:
        return [float(v) for v in value]
    except TypeError:
        return str(value)


# -- Tool Settings: any property, stored as (ID collection, ID name, data path) --

# id_type -> bpy.data collection
_ID_COLLECTIONS = {
    "OBJECT": "objects", "SCENE": "scenes", "MATERIAL": "materials", "NODETREE": "node_groups",
    "WORLD": "worlds", "CAMERA": "cameras", "LIGHT": "lights", "MESH": "meshes",
    "CURVE": "curves", "COLLECTION": "collections", "TEXTURE": "textures", "IMAGE": "images",
    "ACTION": "actions", "ARMATURE": "armatures", "GREASEPENCIL": "grease_pencils",
}
# RNA struct name of a pointer target -> bpy.data collection
_POINTER_COLLECTIONS = {
    "Object": "objects", "Material": "materials", "World": "worlds", "Collection": "collections",
    "Image": "images", "NodeTree": "node_groups", "Texture": "textures", "Camera": "cameras",
}


def id_collection_name(id_data):
    return _ID_COLLECTIONS.get(getattr(id_data, "id_type", ""), "")


def split_data_path(path):
    """'a.b["c"]' -> ('a.b', 'c', True); 'a.b.c' -> ('a.b', 'c', False)."""
    if path.endswith("]"):
        i = path.rfind("[")
        return path[:i], ast.literal_eval(path[i + 1:-1]), True
    if "." in path:
        parent, attr = path.rsplit(".", 1)
        return parent, attr, False
    return "", path, False


def _rna_owner(ident, path):
    coll, name = ident
    id_data = getattr(bpy.data, coll, {}).get(name) if coll else None
    if id_data is None:
        raise KeyError(path)
    parent, last, is_key = split_data_path(path)
    try:
        owner = id_data.path_resolve(parent) if parent else id_data
    except ValueError:
        raise KeyError(path) from None
    return owner, last, is_key


def read_rna(ident, path):
    owner, last, is_key = _rna_owner(ident, path)
    try:
        value = owner[last] if is_key else getattr(owner, last)
    except (KeyError, IndexError, AttributeError, TypeError):
        raise KeyError(path) from None
    if hasattr(value, "to_list"):
        value = value.to_list()
    return _to_json(value)


def write_rna(ident, path, value) -> bool:
    try:
        owner, last, is_key = _rna_owner(ident, path)
    except KeyError:
        return False
    try:
        if is_key:
            owner[last] = value
            return True
        prop = owner.bl_rna.properties.get(last)
        if prop is not None and prop.type == "POINTER" and (value is None or isinstance(value, str)):
            coll = _POINTER_COLLECTIONS.get(prop.fixed_type.identifier)
            value = getattr(bpy.data, coll).get(value) if (coll and value) else None
        current = getattr(owner, last)
        if isinstance(value, list) and hasattr(current, "__len__") and not isinstance(current, str):
            value = value[:len(current)]
        setattr(owner, last, value)
    except (TypeError, ValueError, AttributeError, KeyError, IndexError):
        return False
    return True


def read_change(scene, key):
    kind, ident, attr = json.loads(key)
    if kind == "rna":
        return read_rna(ident, attr)
    target = _resolve_target(scene, kind, ident)
    if target is None or not hasattr(target, attr):
        raise KeyError(key)
    return _to_json(getattr(target, attr))


def write_change(scene, key, value) -> bool:
    kind, ident, attr = json.loads(key)
    if kind == "rna":
        return write_rna(ident, attr, value)
    target = _resolve_target(scene, kind, ident)
    if target is None:
        return False
    if attr in _POINTER_SOURCES:
        value = getattr(bpy.data, _POINTER_SOURCES[attr]).get(value) if value else None
    try:
        setattr(target, attr, value)
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def take_changes(take):
    """This Take's own overrides (not its parents') as (key, label, value)."""
    out = []

    def add(kind, ident, attr, label, value):
        out.append((change_key(kind, ident, attr), label, _to_json(value)))

    if take.override_camera and take.camera:
        add("scene", "", "camera", "Camera", take.camera)
    if take.override_world:
        add("scene", "", "world", "World", take.world)
    if take.override_render:
        add("render", "", "engine", "Render Engine", take.render_engine)
        if take.render_engine == "CYCLES":
            add("cycles", "", "samples", "Samples", take.samples)
        elif "EEVEE" in take.render_engine:
            add("eevee", "", "taa_render_samples", "Samples", take.samples)
    if take.override_frames:
        add("scene", "", "frame_start", "Frame Start", take.frame_start)
        add("scene", "", "frame_end", "Frame End", take.frame_end)
    if take.override_resolution:
        add("render", "", "resolution_x", "Resolution X", take.resolution_x)
        add("render", "", "resolution_y", "Resolution Y", take.resolution_y)
        add("render", "", "resolution_percentage", "Resolution %", take.resolution_percentage)

    for item in take.object_overrides:
        obj = item.obj
        if not obj:
            continue
        if item.override_visibility:
            add("obj", obj.name, "hide_viewport", f"{obj.name}: Viewport", item.hide_viewport)
            add("obj", obj.name, "hide_render", f"{obj.name}: Render", item.hide_render)
        idx = item.material_slot_index
        if item.override_material and len(obj.material_slots) > idx:
            add("slot", [obj.name, idx], "material", f"{obj.name}: Slot {idx + 1}", item.material)

    for item in take.collection_overrides:
        col = item.collection
        if not col:
            continue
        add("col", col.name, "hide_viewport", f"{col.name}: Viewports", item.hide_viewport)
        add("col", col.name, "hide_render", f"{col.name}: Renders", item.hide_render)

    for item in take.light_overrides:
        obj = item.obj
        if not obj or obj.type != "LIGHT" or not obj.data:
            continue
        light = obj.data
        if item.override_energy:
            add("light", obj.name, "energy", f"{obj.name}: Power", item.energy)
        if item.override_color:
            add("light", obj.name, "color", f"{obj.name}: Color", item.color)
        if item.override_radius:
            add("light", obj.name, _light_radius_attr(light),
                f"{obj.name}: {_light_radius_label(light)}", item.radius)
        spread_attr = _light_spread_attr(light)
        if item.override_spread and spread_attr:
            add("light", obj.name, spread_attr, f"{obj.name}: Spread", item.spread)

    for item in take.shader_overrides:
        if not item.override:
            continue
        socket = find_shader_socket(item.material, item.node_name, item.input_id)
        if socket is None:
            continue
        label, kind = SHADER_INPUT_INFO[item.input_id]
        value = item.color_value if kind == "COLOR" else item.float_value
        add("socket", [item.material.name, socket.node.name, socket.name], "default_value",
            f"{item.material.name}: {label}", value)

    for item in take.tool_overrides:
        if not item.override or not item.id_name or not item.data_path:
            continue
        try:
            value = json.loads(item.value_json)
        except ValueError:
            continue
        add("rna", [item.id_coll, item.id_name], item.data_path, item.label or item.data_path, value)

    return out


def effective_changes(settings, take):
    """Everything a Take sets, parents included: {key: (label, value, source Take)}."""
    merged = {}
    for item in take_chain(settings, take):
        for key, label, value in take_changes(item):
            merged[key] = (label, value, item.name)
    return merged


def load_baseline(settings):
    try:
        data = json.loads(settings.baseline_json or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save_baseline(settings, baseline):
    settings.baseline_json = json.dumps(baseline)


def restore_baseline(scene) -> int:
    """Put back every value a Take changed, then forget the baseline."""
    settings = scene.take_system
    baseline = load_baseline(settings)
    restored = sum(1 for key, value in baseline.items() if write_change(scene, key, value))
    save_baseline(settings, {})
    return restored


def apply_take_to_scene(scene, take):
    """Apply a Take and everything it inherits, top parent first."""
    if not take:
        return
    settings = scene.take_system
    if settings.reset_between_takes:
        restore_baseline(scene)

    baseline = load_baseline(settings)
    for key, (_label, value, _source) in effective_changes(settings, take).items():
        if key not in baseline:
            try:
                baseline[key] = read_change(scene, key)
            except KeyError:
                continue
        write_change(scene, key, value)
    save_baseline(settings, baseline)

    path = effective_filepath(settings, take)
    if path:
        if not settings.applied_filepath or scene.render.filepath != settings.applied_filepath:
            settings.base_filepath = scene.render.filepath
        scene.render.filepath = path
        settings.applied_filepath = path
    elif settings.applied_filepath and scene.render.filepath == settings.applied_filepath:
        # Hand the scene its own output path back.
        scene.render.filepath = settings.base_filepath
        settings.applied_filepath = ""

    # Changes made by applying a Take must never be auto-recorded.
    if _rec["subscribed"]:
        _rec["snapshot"] = _take_snapshot(scene)


def on_active_take_changed(self, context):
    if self.is_batch_rendering:
        return
    if self.auto_apply and 0 <= self.active_index < len(self.takes):
        apply_take_to_scene(context.scene, self.takes[self.active_index])
    elif _rec["subscribed"]:
        _rec["snapshot"] = _take_snapshot(context.scene)


def _copy_props(src, dst, skip=()):
    """Copy every RNA property of a PropertyGroup, recursing into collections."""
    for prop in src.bl_rna.properties:
        pid = prop.identifier
        if pid == "rna_type" or pid in skip:
            continue
        if prop.type == "COLLECTION":
            dst_items = getattr(dst, pid)
            dst_items.clear()
            for item in getattr(src, pid):
                _copy_props(item, dst_items.add())
        elif not prop.is_readonly:
            setattr(dst, pid, getattr(src, pid))


# ---------------------------------------------------------------------------
# Auto-Record (msgbus + snapshot diff)
# ---------------------------------------------------------------------------

_rec = {
    "owner": object(),
    "subscribed": False,
    "snapshot": None,
    "pending": False,
}

# msgbus only tells us that a property changed, not on which object, so each
# notification triggers a short-delayed diff against the last snapshot.
_MSGBUS_KEYS = (
    ("Scene", "camera"),
    ("Scene", "world"),
    ("Scene", "frame_start"),
    ("Scene", "frame_end"),
    ("RenderSettings", "engine"),
    ("RenderSettings", "resolution_x"),
    ("RenderSettings", "resolution_y"),
    ("RenderSettings", "resolution_percentage"),
    ("CyclesRenderSettings", "samples"),
    ("SceneEEVEE", "taa_render_samples"),
    ("Object", "hide_viewport"),
    ("Object", "hide_render"),
    ("Object", "active_material"),
    ("MaterialSlot", "material"),
    ("Collection", "hide_viewport"),
    ("Collection", "hide_render"),
    ("Light", "energy"),
    ("Light", "color"),
    ("Light", "shadow_soft_size"),
    ("PointLight", "shadow_soft_size"),
    ("SpotLight", "shadow_soft_size"),
    ("SpotLight", "spot_size"),
    ("AreaLight", "size"),
    ("AreaLight", "spread"),
    ("SunLight", "angle"),
)


def _take_snapshot(scene):
    objects = {}
    lights = {}
    materials = {}
    for obj in scene.objects:
        slots = tuple(s.material.name_full if s.material else None for s in obj.material_slots)
        objects[obj.name_full] = (obj.hide_viewport, obj.hide_render, slots)
        if obj.type == "LIGHT" and obj.data:
            lights[obj.name_full] = _read_light(obj.data)
        for slot in obj.material_slots:
            if slot.material:
                materials[slot.material.name_full] = slot.material

    shaders = {}
    for mat_name, mat in materials.items():
        if not mat.node_tree:
            continue
        for node in mat.node_tree.nodes:
            if node.type != "BSDF_PRINCIPLED":
                continue
            for input_id, (socket_name, _kind) in SHADER_INPUT_INFO.items():
                socket = node.inputs.get(socket_name)
                if socket is not None and hasattr(socket, "default_value"):
                    shaders[(mat_name, node.name, input_id)] = _socket_value(socket)

    collections = {
        col.name_full: (col.hide_viewport, col.hide_render)
        for col in scene.collection.children_recursive
    }

    return {
        "scene": scene.name_full,
        "camera": scene.camera.name if scene.camera else None,
        "world": scene.world.name if scene.world else None,
        "engine": scene.render.engine,
        "samples": (
            scene.cycles.samples if hasattr(scene, "cycles") else None,
            scene.eevee.taa_render_samples if hasattr(scene, "eevee") else None,
        ),
        "frames": (scene.frame_start, scene.frame_end),
        "resolution": (
            scene.render.resolution_x,
            scene.render.resolution_y,
            scene.render.resolution_percentage,
        ),
        "objects": objects,
        "lights": lights,
        "collections": collections,
        "shaders": shaders,
    }


def _object_entry(take, obj, slot=None):
    if slot is None:
        for item in take.object_overrides:
            if item.obj == obj:
                return item
    else:
        for item in take.object_overrides:
            if item.obj == obj and item.override_material and item.material_slot_index == slot:
                return item
        for item in take.object_overrides:
            if item.obj == obj and not item.override_material:
                return item
    item = take.object_overrides.add()
    item.obj = obj
    item.hide_viewport = obj.hide_viewport
    item.hide_render = obj.hide_render
    item.override_visibility = slot is None
    if slot is not None:
        item.material_slot_index = slot
    return item


def _light_entry(take, obj):
    for item in take.light_overrides:
        if item.obj == obj:
            return item
    item = take.light_overrides.add()
    item.obj = obj
    _capture_light(item)
    return item


def _shader_entry(take, material, node_name, input_id):
    for item in take.shader_overrides:
        if item.material == material and item.input_id == input_id:
            node = _principled_node(material, item.node_name)
            if node is not None and node.name == node_name:
                return item
    item = take.shader_overrides.add()
    item.material = material
    item.node_name = node_name
    item.input_id = input_id
    return item


def record_changes(scene) -> int:
    """Diff the scene against the last snapshot and record changes into the active Take."""
    settings = scene.take_system
    old = _rec["snapshot"]
    new = _take_snapshot(scene)
    _rec["snapshot"] = new

    if not settings.auto_record or settings.is_batch_rendering:
        return 0
    if old is None or old["scene"] != new["scene"]:
        return 0
    if not (0 <= settings.active_index < len(settings.takes)):
        return 0
    take = settings.takes[settings.active_index]
    changes = 0

    # The values from before the edit are the scene's own values, so other
    # Takes can be reset to them.
    baseline = load_baseline(settings)

    def remember(kind, ident, attr, value):
        baseline.setdefault(change_key(kind, ident, attr), _to_json(value))

    if new["camera"] != old["camera"] and scene.camera:
        take.camera = scene.camera
        take.override_camera = True
        remember("scene", "", "camera", old["camera"])
        changes += 1

    if new["world"] != old["world"]:
        take.world = scene.world
        take.override_world = True
        remember("scene", "", "world", old["world"])
        changes += 1

    if new["engine"] != old["engine"] or new["samples"] != old["samples"]:
        try:
            take.render_engine = scene.render.engine
        except TypeError:
            pass
        samples = _scene_samples(scene)
        if samples is not None:
            take.samples = samples
        take.override_render = True
        remember("render", "", "engine", old["engine"])
        if old["samples"][0] is not None:
            remember("cycles", "", "samples", old["samples"][0])
        if old["samples"][1] is not None:
            remember("eevee", "", "taa_render_samples", old["samples"][1])
        changes += 1

    if new["frames"] != old["frames"]:
        take.frame_start, take.frame_end = new["frames"]
        take.override_frames = True
        remember("scene", "", "frame_start", old["frames"][0])
        remember("scene", "", "frame_end", old["frames"][1])
        changes += 1

    if new["resolution"] != old["resolution"]:
        take.resolution_x, take.resolution_y, take.resolution_percentage = new["resolution"]
        take.override_resolution = True
        for attr, value in zip(("resolution_x", "resolution_y", "resolution_percentage"),
                               old["resolution"]):
            remember("render", "", attr, value)
        changes += 1

    scene_objects = {obj.name_full: obj for obj in scene.objects}

    for name, (hide_vp, hide_rd, slots) in new["objects"].items():
        before = old["objects"].get(name)
        obj = scene_objects.get(name)
        if before is None or obj is None:
            continue
        if (hide_vp, hide_rd) != before[:2]:
            item = _object_entry(take, obj)
            item.override_visibility = True
            item.hide_viewport = hide_vp
            item.hide_render = hide_rd
            remember("obj", obj.name, "hide_viewport", before[0])
            remember("obj", obj.name, "hide_render", before[1])
            changes += 1
        if slots != before[2]:
            for index, (now, was) in enumerate(zip(slots, before[2])):
                if now != was:
                    item = _object_entry(take, obj, slot=index)
                    item.override_material = True
                    item.material_slot_index = index
                    item.material = obj.material_slots[index].material
                    remember("slot", [obj.name, index], "material",
                             bpy.data.materials[was].name if was in bpy.data.materials else None)
                    changes += 1

    for name, values in new["lights"].items():
        before = old["lights"].get(name)
        obj = scene_objects.get(name)
        if before is None or obj is None or values == before:
            continue
        item = _light_entry(take, obj)
        light = obj.data
        if values[0] != before[0]:
            item.override_energy = True
            item.energy = light.energy
            remember("light", obj.name, "energy", before[0])
        if values[1] != before[1]:
            item.override_color = True
            item.color = light.color
            remember("light", obj.name, "color", before[1])
        if values[2] != before[2]:
            item.override_radius = True
            item.radius = getattr(light, _light_radius_attr(light))
            remember("light", obj.name, _light_radius_attr(light), before[2])
        if values[3] != before[3] and _light_spread_attr(light):
            item.override_spread = True
            item.spread = getattr(light, _light_spread_attr(light))
            remember("light", obj.name, _light_spread_attr(light), before[3])
        changes += 1

    for name, values in new["collections"].items():
        before = old["collections"].get(name)
        if before is None or values == before:
            continue
        col = bpy.data.collections.get(name)
        if col is None:
            continue
        item = next((c for c in take.collection_overrides if c.collection == col), None)
        if item is None:
            item = take.collection_overrides.add()
            item.collection = col
        item.hide_viewport, item.hide_render = values
        remember("col", col.name, "hide_viewport", before[0])
        remember("col", col.name, "hide_render", before[1])
        changes += 1

    for key, value in new["shaders"].items():
        before = old["shaders"].get(key)
        if before is None or value == before:
            continue
        mat_name, node_name, input_id = key
        material = bpy.data.materials.get(mat_name)
        socket = find_shader_socket(material, node_name, input_id)
        if socket is None:
            continue
        item = _shader_entry(take, material, node_name, input_id)
        item.override = True
        _store_shader_value(item, socket)
        remember("socket", [material.name, node_name, socket.name], "default_value", before)
        changes += 1

    if changes:
        save_baseline(settings, baseline)
    return changes


def _record_timer():
    _rec["pending"] = False
    if not _rec["subscribed"]:
        return None
    try:
        window = bpy.context.window
        scene = window.scene if window else bpy.context.scene
        if scene is not None and record_changes(scene):
            _redraw_ui()
    except (ReferenceError, AttributeError):
        _rec["snapshot"] = None
    return None


def _schedule_record(*_args):
    if _rec["pending"] or not _rec["subscribed"]:
        return
    _rec["pending"] = True
    bpy.app.timers.register(_record_timer, first_interval=0.15)


def start_recording(scene):
    stop_recording()
    for type_name, prop in _MSGBUS_KEYS:
        rna_type = getattr(bpy.types, type_name, None)
        if rna_type is None or prop not in rna_type.bl_rna.properties:
            continue
        try:
            bpy.msgbus.subscribe_rna(
                key=(rna_type, prop),
                owner=_rec["owner"],
                args=(),
                notify=_schedule_record,
            )
        except (TypeError, ValueError):
            pass
    _rec["subscribed"] = True
    _rec["snapshot"] = _take_snapshot(scene)


def stop_recording():
    bpy.msgbus.clear_by_owner(_rec["owner"])
    _rec["subscribed"] = False
    _rec["snapshot"] = None
    _rec["pending"] = False


def _on_auto_record_changed(self, context):
    if self.auto_record:
        start_recording(context.scene)
    else:
        stop_recording()


@persistent
def _on_depsgraph_update(scene, depsgraph):
    # Shader socket values and some light edits never reach msgbus.
    if not _rec["subscribed"]:
        return
    for update in depsgraph.updates:
        if isinstance(update.id, (bpy.types.Material, bpy.types.NodeTree, bpy.types.Light)):
            _schedule_record()
            return


@persistent
def _on_undo_redo(*_args):
    if _rec["subscribed"]:
        try:
            _rec["snapshot"] = _take_snapshot(bpy.context.scene)
        except (ReferenceError, AttributeError):
            _rec["snapshot"] = None


# ---------------------------------------------------------------------------
# Property Groups
# ---------------------------------------------------------------------------

class TAKE_PG_ObjectOverride(PropertyGroup):
    obj: PointerProperty(name="Object", type=bpy.types.Object)
    override_visibility: BoolProperty(name="Override Visibility", default=True)
    hide_viewport: BoolProperty(name="Hide in Viewport", default=False)
    hide_render: BoolProperty(name="Hide in Render", default=False)
    override_material: BoolProperty(name="Override Material", default=False)
    material_slot_index: IntProperty(name="Material Slot", default=0, min=0)
    material: PointerProperty(name="Material", type=bpy.types.Material)


class TAKE_PG_CollectionOverride(PropertyGroup):
    collection: PointerProperty(name="Collection", type=bpy.types.Collection)
    hide_viewport: BoolProperty(name="Disable in Viewports", default=False)
    hide_render: BoolProperty(name="Disable in Renders", default=False)


class TAKE_PG_LightOverride(PropertyGroup):
    obj: PointerProperty(
        name="Light",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == "LIGHT",
    )
    override_energy: BoolProperty(name="Override Power", default=False)
    energy: FloatProperty(name="Power", default=10.0, min=0.0, soft_max=100000.0)
    override_color: BoolProperty(name="Override Color", default=False)
    color: FloatVectorProperty(
        name="Color", subtype="COLOR", size=3, min=0.0, soft_max=1.0, default=(1.0, 1.0, 1.0)
    )
    override_radius: BoolProperty(name="Override Radius / Size", default=False)
    radius: FloatProperty(name="Radius / Size", default=0.1, min=0.0)
    override_spread: BoolProperty(name="Override Spread", default=False)
    spread: FloatProperty(name="Spread", default=0.785398, min=0.0, max=3.141593, subtype="ANGLE")


class TAKE_PG_ShaderOverride(PropertyGroup):
    override: BoolProperty(name="Enabled", default=True)
    material: PointerProperty(name="Material", type=bpy.types.Material)
    node_name: StringProperty(
        name="Node",
        description="Principled BSDF node to change (empty uses the first one found)",
    )
    input_id: EnumProperty(
        name="Input",
        items=[(ident, label, "") for ident, label, _kind in SHADER_INPUTS],
        default="ROUGHNESS",
    )
    float_value: FloatProperty(name="Value", default=0.5, soft_min=0.0, soft_max=1.0)
    color_value: FloatVectorProperty(
        name="Color", subtype="COLOR", size=4, min=0.0, soft_max=1.0, default=(0.8, 0.8, 0.8, 1.0)
    )


class TAKE_PG_ToolOverride(PropertyGroup):
    """Any property (Cloner, Loft, Parameter Linker, or a right-clicked one) by data path."""
    override: BoolProperty(name="Enabled", default=True)
    label: StringProperty(name="Label")
    id_coll: StringProperty(options={"HIDDEN"})
    id_name: StringProperty(name="Data-block")
    data_path: StringProperty(name="Data Path")
    value_json: StringProperty(name="Stored Value", default="null")


# Newer Blender versions warn about "//" paths unless the property opts in;
# Blender 4.2 does not know the option yet.
try:
    StringProperty(options={"PATH_SUPPORTS_BLEND_RELATIVE"})
    _PATH_OPTIONS = {"PATH_SUPPORTS_BLEND_RELATIVE"}
except TypeError:
    _PATH_OPTIONS = set()


class TAKE_PG_TakeItem(PropertyGroup):
    name: StringProperty(name="Take Name", default="Take")
    uid: StringProperty(options={"HIDDEN"})
    parent_uid: StringProperty(options={"HIDDEN"})
    parent: EnumProperty(
        name="Parent",
        description="Take to inherit settings from. Only settings ticked here are stored locally",
        items=_parent_items,
        get=_get_parent,
        set=_set_parent,
        update=_on_parent_changed,
    )
    marked_for_render: BoolProperty(
        name="Batch Render",
        description="Include this Take when running Batch Render Checked Takes",
        default=True,
    )

    # Scene Overrides
    override_camera: BoolProperty(name="Camera", default=True)
    camera: PointerProperty(
        name="Camera",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == "CAMERA",
    )

    override_world: BoolProperty(name="World", default=False)
    world: PointerProperty(name="World", type=bpy.types.World)

    override_render: BoolProperty(name="Render Settings", default=False)
    render_engine: EnumProperty(name="Engine", items=get_render_engines)
    samples: IntProperty(name="Samples", default=128, min=1, max=65536)

    override_resolution: BoolProperty(name="Resolution", default=False)
    resolution_x: IntProperty(name="Resolution X", default=1920, min=4, max=65536, subtype="PIXEL")
    resolution_y: IntProperty(name="Resolution Y", default=1080, min=4, max=65536, subtype="PIXEL")
    resolution_percentage: IntProperty(name="Scale", default=100, min=1, max=32767, subtype="PERCENTAGE")

    override_frames: BoolProperty(name="Frame Range", default=False)
    frame_start: IntProperty(name="Start", default=1)
    frame_end: IntProperty(name="End", default=250)

    override_filepath: BoolProperty(name="Output Path", default=True)
    filepath: StringProperty(
        name="Output Path",
        description="Use $TAKE to automatically insert the Take name into folders or filenames",
        subtype="FILE_PATH",
        default="//renders/$TAKE/$TAKE_",
        options=_PATH_OPTIONS,
    )

    object_overrides: CollectionProperty(type=TAKE_PG_ObjectOverride)
    active_object_override_index: IntProperty(default=0)

    collection_overrides: CollectionProperty(type=TAKE_PG_CollectionOverride)
    active_collection_override_index: IntProperty(default=0)

    light_overrides: CollectionProperty(type=TAKE_PG_LightOverride)
    active_light_override_index: IntProperty(default=0)

    shader_overrides: CollectionProperty(type=TAKE_PG_ShaderOverride)
    active_shader_override_index: IntProperty(default=0)

    tool_overrides: CollectionProperty(type=TAKE_PG_ToolOverride)
    active_tool_override_index: IntProperty(default=0)


class TAKE_PG_SceneSettings(PropertyGroup):
    takes: CollectionProperty(type=TAKE_PG_TakeItem)
    active_index: IntProperty(
        name="Active Take",
        default=0,
        update=on_active_take_changed,
    )
    reset_between_takes: BoolProperty(
        name="Reset Between Takes",
        description=(
            "Before applying a Take, put back everything the previous Take changed, "
            "so each Take starts from the scene's own values"
        ),
        default=True,
    )
    baseline_json: StringProperty(
        description="The scene's own values for everything a Take has changed",
        default="{}",
        options={"HIDDEN"},
    )
    auto_apply: BoolProperty(
        name="Auto-Apply on Select",
        description="Automatically apply overrides when selecting a Take in the list",
        default=True,
    )
    auto_record: BoolProperty(
        name="Auto-Record",
        description=(
            "Record camera, light, material and visibility edits into the active Take "
            "as you make them. Turns off when the file is reopened"
        ),
        default=False,
        options={"SKIP_SAVE"},
        update=_on_auto_record_changed,
    )
    render_animation: BoolProperty(
        name="Render Animation",
        description="Render the full frame range instead of a single still frame per Take",
        default=False,
    )
    render_in_background: BoolProperty(
        name="Background Process",
        description=(
            "Render in a separate background Blender process so this window stays usable. "
            "The file must have been saved once"
        ),
        default=False,
    )
    is_batch_rendering: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})
    # The scene's own output path, and the path last written there by a Take.
    base_filepath: StringProperty(options={"HIDDEN"} | _PATH_OPTIONS)
    applied_filepath: StringProperty(options={"HIDDEN"} | _PATH_OPTIONS)


# ---------------------------------------------------------------------------
# UI Lists
# ---------------------------------------------------------------------------

class TAKE_UL_TakeList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        is_active = (index == data.active_index)
        depth = len(take_chain(data, item)) - 1
        row = layout.row(align=True)
        row.prop(
            item,
            "marked_for_render",
            text="",
            icon="CHECKBOX_HLT" if item.marked_for_render else "CHECKBOX_DEHLT",
            emboss=False,
        )
        for _ in range(depth):
            row.label(text="", icon="BLANK1")
        row.label(text="", icon="RADIOBUT_ON" if is_active else "RADIOBUT_OFF")
        row.prop(item, "name", text="", emboss=False)

        camera = None
        for take in take_chain(data, item):
            if take.override_camera and take.camera:
                camera = take.camera
        if camera:
            # Icon only when the list is narrow; the name is in the Scene panel.
            row.label(text="", icon="CAMERA_DATA")


class TAKE_UL_ObjectOverrideList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        if item.obj:
            row.label(text=item.obj.name, icon="OBJECT_DATA")
        else:
            row.label(text="<Missing Object>", icon="ERROR")

        sub = row.row(align=True)
        sub.enabled = item.override_visibility
        sub.prop(
            item,
            "hide_viewport",
            text="",
            icon="HIDE_ON" if item.hide_viewport else "HIDE_OFF",
            emboss=False,
        )
        sub.prop(
            item,
            "hide_render",
            text="",
            icon="RESTRICT_RENDER_ON" if item.hide_render else "RESTRICT_RENDER_OFF",
            emboss=False,
        )

        if item.override_material:
            row.label(text="", icon="MATERIAL")


class TAKE_UL_CollectionOverrideList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        if item.collection:
            row.label(text=item.collection.name, icon="OUTLINER_COLLECTION")
        else:
            row.label(text="<Missing Collection>", icon="ERROR")

        row.prop(
            item,
            "hide_viewport",
            text="",
            icon="HIDE_ON" if item.hide_viewport else "HIDE_OFF",
            emboss=False,
        )
        row.prop(
            item,
            "hide_render",
            text="",
            icon="RESTRICT_RENDER_ON" if item.hide_render else "RESTRICT_RENDER_OFF",
            emboss=False,
        )


class TAKE_UL_LightOverrideList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        if item.obj:
            row.label(text=item.obj.name, icon="OUTLINER_OB_LIGHT")
        else:
            row.label(text="<Missing Light>", icon="ERROR")
        flags = [
            name for name, on in (
                ("Power", item.override_energy),
                ("Color", item.override_color),
                ("Size", item.override_radius),
                ("Spread", item.override_spread),
            ) if on
        ]
        row.label(text=", ".join(flags) if flags else "No overrides")


class TAKE_UL_ShaderOverrideList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "override", text="")
        label = SHADER_INPUT_INFO[item.input_id][0]
        if item.material:
            row.label(text=f"{item.material.name}: {label}", icon="MATERIAL")
        else:
            row.label(text=f"<Missing Material>: {label}", icon="ERROR")


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

def _has_active_take(context):
    settings = context.scene.take_system
    return 0 <= settings.active_index < len(settings.takes)


def _active_take(context):
    settings = context.scene.take_system
    return settings.takes[settings.active_index]


class TAKE_OT_AddTake(Operator):
    bl_idname = "take_system.add_take"
    bl_label = "New Take"
    bl_description = "Create a new Take capturing current camera, world, and render settings"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        scene = context.scene
        settings = scene.take_system
        ensure_uids(settings)

        take = settings.takes.add()
        take.uid = new_uid()
        idx = len(settings.takes)
        take.name = "Main_Take" if idx == 1 else f"Take_{idx:02d}"
        capture_take_from_scene(scene, take)

        settings.active_index = len(settings.takes) - 1
        return {"FINISHED"}


class TAKE_OT_AddChildTake(Operator):
    bl_idname = "take_system.add_child_take"
    bl_label = "New Child Take"
    bl_description = (
        "Create a Take below the active one. It inherits everything from its parent "
        "until you tick a setting to override it locally"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def execute(self, context):
        scene = context.scene
        settings = scene.take_system
        ensure_uids(settings)
        parent_index = settings.active_index
        parent = settings.takes[parent_index]
        parent_uid = parent.uid
        parent_name = parent.name

        child = settings.takes.add()
        child.uid = new_uid()
        child.parent_uid = parent_uid
        child.name = f"{parent_name}_Child"
        capture_take_from_scene(scene, child)
        for flag in ("override_camera", "override_world", "override_render",
                     "override_frames", "override_resolution", "override_filepath"):
            setattr(child, flag, False)

        # Place the child after the parent's last descendant.
        insert_at = parent_index + 1
        while insert_at < len(settings.takes) - 1 and is_descendant(
            settings, settings.takes[insert_at], settings.takes[parent_index]
        ):
            insert_at += 1
        settings.takes.move(len(settings.takes) - 1, insert_at)

        settings.active_index = insert_at
        return {"FINISHED"}


class TAKE_OT_DuplicateTake(Operator):
    bl_idname = "take_system.duplicate_take"
    bl_label = "Duplicate Take"
    bl_description = "Duplicate the active Take including all of its overrides"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def execute(self, context):
        settings = context.scene.take_system
        ensure_uids(settings)
        src = settings.takes[settings.active_index]
        dst = settings.takes.add()
        src = settings.takes[settings.active_index]  # re-fetch after add()

        _copy_props(src, dst, skip=("uid", "parent"))
        dst.uid = new_uid()
        dst.name = f"{src.name}_Copy"

        settings.active_index = len(settings.takes) - 1
        return {"FINISHED"}


class TAKE_OT_RemoveTake(Operator):
    bl_idname = "take_system.remove_take"
    bl_label = "Remove Take"
    bl_description = "Delete the active Take. Its child Takes move up to its parent"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def execute(self, context):
        settings = context.scene.take_system
        idx = settings.active_index
        removed = settings.takes[idx]
        removed_uid, new_parent = removed.uid, removed.parent_uid
        if removed_uid:
            for take in settings.takes:
                if take.parent_uid == removed_uid:
                    take.parent_uid = new_parent
        settings.takes.remove(idx)
        settings.active_index = max(0, min(idx, len(settings.takes) - 1))
        return {"FINISHED"}


class TAKE_OT_MoveTake(Operator):
    bl_idname = "take_system.move_take"
    bl_label = "Move Take"
    bl_options = {"REGISTER", "UNDO"}

    direction: EnumProperty(items=[("UP", "Up", ""), ("DOWN", "Down", "")])

    @classmethod
    def poll(cls, context):
        return len(context.scene.take_system.takes) > 1

    def execute(self, context):
        settings = context.scene.take_system
        idx = settings.active_index
        target = idx - 1 if self.direction == "UP" else idx + 1
        if 0 <= target < len(settings.takes):
            settings.takes.move(idx, target)
            settings.active_index = target
        return {"FINISHED"}


class TAKE_OT_ApplyTake(Operator):
    bl_idname = "take_system.apply_take"
    bl_label = "Apply Active Take"
    bl_description = "Push the active Take's overrides (and its parents') onto the scene"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def execute(self, context):
        take = _active_take(context)
        apply_take_to_scene(context.scene, take)
        self.report({"INFO"}, f"Applied Take: {take.name}")
        return {"FINISHED"}


class TAKE_OT_UpdateTakeFromScene(Operator):
    bl_idname = "take_system.update_from_scene"
    bl_label = "Update Take from Scene"
    bl_description = "Record current scene camera, world, render settings, and tracked values into the active Take"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def execute(self, context):
        take = _active_take(context)
        capture_take_from_scene(context.scene, take)
        if _rec["subscribed"]:
            _rec["snapshot"] = _take_snapshot(context.scene)
        self.report({"INFO"}, f"Updated Take '{take.name}' from current scene")
        return {"FINISHED"}


class TAKE_OT_AddSelectedObjects(Operator):
    bl_idname = "take_system.add_selected_objects"
    bl_label = "Add Selected Objects"
    bl_description = "Add selected viewport objects to this Take's override list"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context) and bool(context.selected_objects)

    def execute(self, context):
        take = _active_take(context)
        existing = {item.obj for item in take.object_overrides if item.obj}

        added = 0
        for obj in context.selected_objects:
            if obj in existing:
                continue
            item = take.object_overrides.add()
            item.obj = obj
            item.hide_viewport = obj.hide_viewport
            item.hide_render = obj.hide_render
            if len(obj.material_slots) > 0:
                item.material = obj.material_slots[0].material
            added += 1

        take.active_object_override_index = max(0, len(take.object_overrides) - 1)
        self.report({"INFO"}, f"Added {added} object(s) to {take.name}")
        return {"FINISHED"}


class TAKE_OT_RemoveObjectOverride(Operator):
    bl_idname = "take_system.remove_object_override"
    bl_label = "Remove Object Override"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        if not _has_active_take(context):
            return False
        take = _active_take(context)
        return 0 <= take.active_object_override_index < len(take.object_overrides)

    def execute(self, context):
        take = _active_take(context)
        idx = take.active_object_override_index
        take.object_overrides.remove(idx)
        take.active_object_override_index = max(0, min(idx, len(take.object_overrides) - 1))
        return {"FINISHED"}


class TAKE_OT_AddActiveCollection(Operator):
    bl_idname = "take_system.add_active_collection"
    bl_label = "Add Active Collection"
    bl_description = "Add the active Outliner collection to this Take's visibility overrides"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        col = context.collection
        return _has_active_take(context) and col is not None and col != context.scene.collection

    def execute(self, context):
        take = _active_take(context)
        col = context.collection

        if any(item.collection == col for item in take.collection_overrides):
            self.report({"WARNING"}, f"Collection '{col.name}' is already in this Take")
            return {"CANCELLED"}

        item = take.collection_overrides.add()
        item.collection = col
        item.hide_viewport = col.hide_viewport
        item.hide_render = col.hide_render
        take.active_collection_override_index = len(take.collection_overrides) - 1
        return {"FINISHED"}


class TAKE_OT_RemoveCollectionOverride(Operator):
    bl_idname = "take_system.remove_collection_override"
    bl_label = "Remove Collection Override"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        if not _has_active_take(context):
            return False
        take = _active_take(context)
        return 0 <= take.active_collection_override_index < len(take.collection_overrides)

    def execute(self, context):
        take = _active_take(context)
        idx = take.active_collection_override_index
        take.collection_overrides.remove(idx)
        take.active_collection_override_index = max(0, min(idx, len(take.collection_overrides) - 1))
        return {"FINISHED"}


class TAKE_OT_AddSelectedLights(Operator):
    bl_idname = "take_system.add_selected_lights"
    bl_label = "Add Selected Lights"
    bl_description = "Add selected lights to this Take. Tick the values you want it to override"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context) and any(
            obj.type == "LIGHT" for obj in context.selected_objects
        )

    def execute(self, context):
        take = _active_take(context)
        existing = {item.obj for item in take.light_overrides if item.obj}
        added = 0
        for obj in context.selected_objects:
            if obj.type != "LIGHT" or obj in existing:
                continue
            item = take.light_overrides.add()
            item.obj = obj
            _capture_light(item)
            added += 1
        take.active_light_override_index = max(0, len(take.light_overrides) - 1)
        self.report({"INFO"}, f"Added {added} light(s) to {take.name}")
        return {"FINISHED"}


class TAKE_OT_RemoveLightOverride(Operator):
    bl_idname = "take_system.remove_light_override"
    bl_label = "Remove Light Override"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        if not _has_active_take(context):
            return False
        take = _active_take(context)
        return 0 <= take.active_light_override_index < len(take.light_overrides)

    def execute(self, context):
        take = _active_take(context)
        idx = take.active_light_override_index
        take.light_overrides.remove(idx)
        take.active_light_override_index = max(0, min(idx, len(take.light_overrides) - 1))
        return {"FINISHED"}


class TAKE_OT_AddShaderOverride(Operator):
    bl_idname = "take_system.add_shader_override"
    bl_label = "Add Shader Input"
    bl_description = "Override an input of the active object's active material in this Take"
    bl_options = {"REGISTER", "UNDO"}

    input_id: EnumProperty(
        name="Input",
        items=[(ident, label, "") for ident, label, _kind in SHADER_INPUTS],
        default="ROUGHNESS",
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return _has_active_take(context) and obj is not None and obj.active_material is not None

    def execute(self, context):
        take = _active_take(context)
        material = context.active_object.active_material
        node = _principled_node(material)
        if node is None:
            self.report({"WARNING"}, f"'{material.name}' has no Principled BSDF node")
            return {"CANCELLED"}

        item = _shader_entry(take, material, node.name, self.input_id)
        item.override = True
        socket = find_shader_socket(material, node.name, self.input_id)
        if socket is not None:
            _store_shader_value(item, socket)
        take.active_shader_override_index = list(take.shader_overrides).index(item)
        return {"FINISHED"}


class TAKE_OT_RemoveShaderOverride(Operator):
    bl_idname = "take_system.remove_shader_override"
    bl_label = "Remove Shader Input"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        if not _has_active_take(context):
            return False
        take = _active_take(context)
        return 0 <= take.active_shader_override_index < len(take.shader_overrides)

    def execute(self, context):
        take = _active_take(context)
        idx = take.active_shader_override_index
        take.shader_overrides.remove(idx)
        take.active_shader_override_index = max(0, min(idx, len(take.shader_overrides) - 1))
        return {"FINISHED"}


class TAKE_OT_RestoreScene(Operator):
    bl_idname = "take_system.restore_scene"
    bl_label = "Restore Scene"
    bl_description = "Put back the scene's own values for everything the Takes have changed"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        settings = context.scene.take_system
        return bool(load_baseline(settings)) or bool(settings.applied_filepath)

    def execute(self, context):
        scene = context.scene
        settings = scene.take_system
        count = restore_baseline(scene)
        if settings.applied_filepath and scene.render.filepath == settings.applied_filepath:
            scene.render.filepath = settings.base_filepath
            count += 1
        settings.applied_filepath = ""
        if _rec["subscribed"]:
            _rec["snapshot"] = _take_snapshot(scene)
        self.report({"INFO"}, f"Restored {count} scene value(s)")
        return {"FINISHED"}


class TAKE_OT_ToggleMarkAll(Operator):
    bl_idname = "take_system.toggle_mark_all"
    bl_label = "Toggle Mark All"
    bl_description = "Check or uncheck all Takes for batch rendering"
    bl_options = {"REGISTER", "UNDO"}

    mark: BoolProperty(default=True)

    @classmethod
    def poll(cls, context):
        return len(context.scene.take_system.takes) > 0

    def execute(self, context):
        for take in context.scene.take_system.takes:
            take.marked_for_render = self.mark
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Background Render Queue (separate `blender -b` process)
# ---------------------------------------------------------------------------

_BG_MARK = "TAKE_SYSTEM|"
_BG_SUFFIX = ".take_queue.blend"

_bg = {
    "proc": None,
    "thread": None,
    "lines": None,
    "temp": "",
    "total": 0,
    "current": 0,
    "take": "",
    "frame": "",
    "errors": [],
    "message": "",
    "cancelled": False,
}


def background_running() -> bool:
    return _bg["proc"] is not None


def _module_import_names():
    package = __package__ or __name__
    return package, os.path.basename(os.path.dirname(os.path.abspath(__file__)))


def build_background_command(blend_path, indices, animation, pre_args=()):
    """Command line that renders the given Take indices of `blend_path` headless."""
    package, folder = _module_import_names()
    parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    expr = (
        "import importlib, sys\n"
        f"sys.path.append({parent_dir!r})\n"
        "try:\n"
        f"    m = importlib.import_module({package!r})\n"
        "except ImportError:\n"
        f"    m = importlib.import_module({folder!r})\n"
        "m.background_entry()\n"
    )
    return [
        bpy.app.binary_path,
        *pre_args,
        "-b",
        blend_path,
        "--python-expr",
        expr,
        "--",
        "--take-system",
        ",".join(str(i) for i in indices),
        "1" if animation else "0",
    ]


def background_entry():
    """Runs inside the background Blender process."""
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    try:
        pos = argv.index("--take-system")
        indices = [int(x) for x in argv[pos + 1].split(",") if x]
        animation = argv[pos + 2] == "1"
    except (ValueError, IndexError):
        print(f"{_BG_MARK}ERROR|Bad command line arguments", flush=True)
        return

    if not hasattr(bpy.types.Scene, "take_system"):
        register()

    scene = bpy.context.scene
    settings = scene.take_system
    original_path = user_filepath(scene)
    blend_path = bpy.data.filepath
    total = len(indices)
    errors = 0

    def _report_frame(render_scene, *_args):
        print(f"{_BG_MARK}FRAME|{render_scene.frame_current}", flush=True)

    bpy.app.handlers.render_post.append(_report_frame)
    try:
        for count, idx in enumerate(indices, 1):
            if idx >= len(settings.takes):
                continue
            take = settings.takes[idx]
            print(f"{_BG_MARK}START|{count}|{total}|{take.name}", flush=True)

            scene.render.filepath = original_path
            apply_take_to_scene(scene, take)
            scene.render.filepath = (
                effective_filepath(settings, take)
                or fallback_take_filepath(original_path, take.name)
            )

            if scene.camera is None:
                print(f"{_BG_MARK}ERROR|{take.name}: no camera", flush=True)
                errors += 1
                continue
            try:
                bpy.ops.render.render(animation=animation, write_still=not animation)
            except Exception as exc:  # noqa: BLE001 - report and keep going
                print(f"{_BG_MARK}ERROR|{take.name}: {exc}", flush=True)
                errors += 1
                continue
            print(f"{_BG_MARK}DONE|{count}|{total}|{take.name}", flush=True)
    finally:
        print(f"{_BG_MARK}FINISHED|{errors}", flush=True)
        if blend_path.endswith(_BG_SUFFIX):
            try:
                os.remove(blend_path)
            except OSError:
                pass


def _reader_thread(stream, lines):
    for line in stream:
        lines.put(line.rstrip("\n"))
    stream.close()


def _bg_handle_line(line):
    if line.startswith(_BG_MARK):
        parts = line[len(_BG_MARK):].split("|", 4)
        kind = parts[0]
        if kind == "START" and len(parts) >= 4:
            _bg["current"] = int(parts[1])
            _bg["total"] = int(parts[2])
            _bg["take"] = parts[3]
            _bg["frame"] = ""
        elif kind == "FRAME" and len(parts) >= 2:
            _bg["frame"] = parts[1]
        elif kind == "ERROR" and len(parts) >= 2:
            _bg["errors"].append(parts[1])
            print(f"Take System background render: {parts[1]}")


def _bg_finish():
    proc = _bg["proc"]
    code = proc.returncode if proc else None
    if _bg["cancelled"]:
        message = "Background render cancelled"
    elif _bg["errors"]:
        message = f"Background render finished with {len(_bg['errors'])} error(s): {_bg['errors'][-1]}"
    elif code not in (0, None):
        message = f"Background render stopped (exit code {code})"
    else:
        message = f"Background render finished ({_bg['total']} Take(s))"

    temp = _bg["temp"]
    if temp and temp.endswith(_BG_SUFFIX) and os.path.exists(temp):
        try:
            os.remove(temp)
        except OSError:
            pass

    _bg.update(proc=None, thread=None, lines=None, temp="", take="", frame="", message=message)
    print(f"Take System: {message}")


def _bg_poll():
    if _bg["proc"] is None:
        return None
    lines = _bg["lines"]
    while True:
        try:
            _bg_handle_line(lines.get_nowait())
        except queue.Empty:
            break

    thread = _bg["thread"]
    if _bg["proc"].poll() is not None and (thread is None or not thread.is_alive()) and lines.empty():
        _bg_finish()
        _redraw_ui()
        return None

    _redraw_ui()
    return 0.5


def start_background_render(scene, pre_args=()):
    """Save a hidden copy of the file and render the checked Takes from it.

    Returns an error message, or None on success.
    """
    if background_running():
        return "A background render is already running"
    if not bpy.data.is_saved:
        return "Save the .blend file once before using the background process"

    settings = scene.take_system
    indices = [i for i, t in enumerate(settings.takes) if t.marked_for_render]
    if not indices:
        return "No Takes are checked for batch rendering"

    # The copy sits next to the original so relative // paths still resolve.
    folder, filename = os.path.split(bpy.data.filepath)
    temp = os.path.join(folder, f".{os.path.splitext(filename)[0]}{_BG_SUFFIX}")
    try:
        bpy.ops.wm.save_as_mainfile(filepath=temp, copy=True, check_existing=False)
    except RuntimeError as exc:
        return f"Could not save a copy for background rendering: {exc}"

    cmd = build_background_command(temp, indices, settings.render_animation, pre_args)
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            errors="replace",
        )
    except OSError as exc:
        try:
            os.remove(temp)
        except OSError:
            pass
        return f"Could not start Blender in the background: {exc}"

    lines = queue.Queue()
    thread = threading.Thread(target=_reader_thread, args=(proc.stdout, lines), daemon=True)
    thread.start()
    _bg.update(
        proc=proc, thread=thread, lines=lines, temp=temp,
        total=len(indices), current=0, take="", frame="",
        errors=[], message="", cancelled=False,
    )
    bpy.app.timers.register(_bg_poll, first_interval=0.5, persistent=True)
    return None


def cancel_background_render():
    proc = _bg["proc"]
    if proc is None:
        return
    _bg["cancelled"] = True
    try:
        proc.terminate()
    except OSError:
        pass


class TAKE_OT_CancelBackgroundRender(Operator):
    bl_idname = "take_system.cancel_background_render"
    bl_label = "Cancel Background Render"
    bl_description = "Stop the background render process"

    @classmethod
    def poll(cls, context):
        return background_running()

    def execute(self, context):
        cancel_background_render()
        self.report({"WARNING"}, "Cancelling background render")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Modal Batch Render Queue Operator (in this window)
# ---------------------------------------------------------------------------

_batch_state = {
    "active": False,
    "rendering": False,
    "cancelled": False,
    "stop_requested": False,
}


def _render_job_running() -> bool:
    try:
        return bpy.app.is_job_running("RENDER")
    except (AttributeError, TypeError):
        return False


@persistent
def _on_render_complete(scene, depsgraph=None):
    if _batch_state["active"]:
        _batch_state["rendering"] = False


@persistent
def _on_render_cancel(scene, depsgraph=None):
    if _batch_state["active"]:
        _batch_state["rendering"] = False
        _batch_state["cancelled"] = True


@persistent
def _on_load_post(*_args):
    """A file saved or crashed mid-batch must not stay locked in batch mode."""
    _batch_state["active"] = False
    _batch_state["rendering"] = False
    _batch_state["cancelled"] = False
    _batch_state["stop_requested"] = False
    stop_recording()
    for scene in bpy.data.scenes:
        settings = getattr(scene, "take_system", None)
        if not settings:
            continue
        if settings.is_batch_rendering:
            settings.is_batch_rendering = False
        ensure_uids(settings)


class TAKE_OT_BatchRender(Operator):
    bl_idname = "take_system.batch_render"
    bl_label = "Render Checked Takes"
    bl_description = "Sequentially apply and render every Take checked for batch rendering"

    _timer = None
    _queue = []
    _current_pos = 0
    _original_index = 0
    _original_filepath = ""
    _user_filepath = ""

    @classmethod
    def poll(cls, context):
        settings = context.scene.take_system
        if settings.is_batch_rendering or _batch_state["active"] or background_running():
            return False
        return any(t.marked_for_render for t in settings.takes)

    def invoke(self, context, event):
        scene = context.scene
        settings = scene.take_system
        ensure_uids(settings)

        if settings.render_in_background:
            error = start_background_render(scene)
            if error:
                self.report({"ERROR"}, error)
                return {"CANCELLED"}
            self.report({"INFO"}, "Background render started")
            return {"FINISHED"}

        self._queue = [i for i, t in enumerate(settings.takes) if t.marked_for_render]
        if not self._queue:
            self.report({"WARNING"}, "No Takes are checked for batch rendering")
            return {"CANCELLED"}

        self._current_pos = 0
        self._original_index = settings.active_index
        self._original_filepath = scene.render.filepath
        self._user_filepath = user_filepath(scene)

        settings.is_batch_rendering = True
        _batch_state["active"] = True
        _batch_state["rendering"] = False
        _batch_state["cancelled"] = False
        _batch_state["stop_requested"] = False

        wm = context.window_manager
        self._timer = wm.event_timer_add(0.25, window=context.window)
        wm.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        scene = context.scene
        settings = scene.take_system

        if event.type == "ESC" and event.value == "PRESS":
            if _batch_state["rendering"] or _render_job_running():
                # Never change the scene under a running render: stop after it.
                _batch_state["stop_requested"] = True
                context.workspace.status_text_set(
                    "Take System: stopping after the current render finishes..."
                )
                return {"RUNNING_MODAL"}
            _batch_state["cancelled"] = True

        if _batch_state["cancelled"]:
            self._cleanup(context)
            self.report({"WARNING"}, "Batch Take Render cancelled")
            return {"CANCELLED"}

        if event.type != "TIMER":
            return {"PASS_THROUGH"}

        if _batch_state["rendering"] or _render_job_running():
            return {"PASS_THROUGH"}

        if _batch_state["stop_requested"]:
            done = self._current_pos
            self._cleanup(context)
            self.report({"WARNING"}, f"Batch Take Render stopped after {done} Take(s)")
            return {"CANCELLED"}

        if self._current_pos >= len(self._queue):
            total = len(self._queue)
            self._cleanup(context)
            self.report({"INFO"}, f"Batch Render finished ({total} Take(s) rendered)")
            return {"FINISHED"}

        take_idx = self._queue[self._current_pos]
        self._current_pos += 1

        if take_idx >= len(settings.takes):
            return {"PASS_THROUGH"}

        take = settings.takes[take_idx]
        settings.active_index = take_idx
        scene.render.filepath = self._user_filepath
        apply_take_to_scene(scene, take)

        # Ensure every Take writes to its own path, never overwriting another.
        scene.render.filepath = (
            effective_filepath(settings, take)
            or fallback_take_filepath(self._user_filepath, take.name)
        )

        if scene.camera is None:
            self._cleanup(context)
            self.report({"ERROR"}, f"Take '{take.name}' has no camera to render from")
            return {"CANCELLED"}

        context.workspace.status_text_set(
            f"Take System Batch Render [{self._current_pos}/{len(self._queue)}]: {take.name} (Press ESC to abort)"
        )

        _batch_state["rendering"] = True
        try:
            result = bpy.ops.render.render(
                "INVOKE_DEFAULT",
                animation=settings.render_animation,
                write_still=not settings.render_animation,
            )
        except Exception as exc:
            _batch_state["rendering"] = False
            self._cleanup(context)
            self.report({"ERROR"}, f"Render failed on '{take.name}': {exc}")
            return {"CANCELLED"}

        if "CANCELLED" in result:
            # The render never started, so no completion handler will fire.
            _batch_state["rendering"] = False
            self._cleanup(context)
            self.report({"ERROR"}, f"Render could not start for '{take.name}'")
            return {"CANCELLED"}

        return {"PASS_THROUGH"}

    def _cleanup(self, context):
        scene = context.scene
        settings = scene.take_system

        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None

        _batch_state["active"] = False
        _batch_state["rendering"] = False
        _batch_state["cancelled"] = False
        _batch_state["stop_requested"] = False

        scene.render.filepath = self._original_filepath
        settings.is_batch_rendering = False
        if 0 <= self._original_index < len(settings.takes):
            settings.active_index = self._original_index
            apply_take_to_scene(scene, settings.takes[self._original_index])

        context.workspace.status_text_set(None)


# ---------------------------------------------------------------------------
# UI Panels
# ---------------------------------------------------------------------------

def _draw_override_box(layout, settings, take, flag, props, label):
    """Boxed checkbox with a column of values, or where the value comes from."""
    box = layout.box()
    row = box.row(align=True)
    row.prop(take, flag, text=label)
    if not getattr(take, flag):
        source = inherited_source(settings, take, flag)
        if source is not None:
            row.label(text=f"from {source.name}", icon="LINKED")
        return
    col = box.column(align=True)
    for prop, text in props:
        col.prop(take, prop, text=text)


def _engine_label(identifier):
    for item in get_render_engines(None, None):
        if item[0] == identifier:
            return item[1]
    return identifier


def format_change_value(key, value):
    _kind, _ident, attr = json.loads(key)
    if attr.startswith("hide_"):
        return "Hidden" if value else "Visible"
    if attr == "engine":
        return _engine_label(value)
    if attr == "resolution_percentage":
        return f"{value}%"
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "On" if value else "Off"
    if isinstance(value, float):
        if attr in {"spot_size", "spread", "angle"}:
            return f"{math.degrees(value):.1f}\u00b0"
        return f"{value:.3g}"
    if isinstance(value, list):
        return "(" + ", ".join(f"{v:.2f}" for v in value[:3]) + ")"
    return str(value)


def _draw_override_row(layout, settings, take, flag, props, label, prop_text=None):
    """Checkbox + values, or a note saying which parent the value comes from."""
    row = layout.row(align=True)
    row.prop(take, flag, text="")
    if not getattr(take, flag):
        source = inherited_source(settings, take, flag)
        if source is not None:
            row.label(text=f"{label}: from {source.name}", icon="LINKED")
            return
    sub = row.row(align=True)
    sub.enabled = getattr(take, flag)
    for prop in props:
        if prop_text is None:
            sub.prop(take, prop)
        else:
            sub.prop(take, prop, text=prop_text)


class TAKE_PT_MainPanel(Panel):
    bl_label = "Take Manager"
    bl_idname = "TAKE_PT_MainPanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Takes"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        settings = scene.take_system

        row = layout.row()
        row.template_list(
            "TAKE_UL_TakeList",
            "",
            settings,
            "takes",
            settings,
            "active_index",
            rows=6,
        )

        col = row.column(align=True)
        col.operator("take_system.add_take", icon="ADD", text="")
        col.operator("take_system.remove_take", icon="REMOVE", text="")
        col.separator()
        col.operator("take_system.add_child_take", icon="CON_CHILDOF", text="")
        col.operator("take_system.duplicate_take", icon="DUPLICATE", text="")
        col.separator()
        col.operator("take_system.move_take", icon="TRIA_UP", text="").direction = "UP"
        col.operator("take_system.move_take", icon="TRIA_DOWN", text="").direction = "DOWN"

        row = layout.row(align=True)
        row.prop(settings, "auto_apply", text="Auto-Apply")
        row.prop(settings, "reset_between_takes", text="Reset Between")

        row = layout.row(align=True)
        row.operator("take_system.apply_take", text="Apply", icon="PLAY")
        row.operator("take_system.update_from_scene", text="Capture", icon="FILE_REFRESH")
        row.operator("take_system.restore_scene", text="", icon="LOOP_BACK")

        row = layout.row()
        row.alert = settings.auto_record
        row.prop(settings, "auto_record", text="Auto-Record", icon="REC", toggle=True)
        if settings.auto_record and 0 <= settings.active_index < len(settings.takes):
            layout.label(
                text=f"Recording edits into {settings.takes[settings.active_index].name}",
                icon="INFO",
            )

        box = layout.box()
        row = box.row(align=True)
        row.label(text="Batch", icon="RENDER_STILL")
        op_all = row.operator("take_system.toggle_mark_all", text="All")
        op_all.mark = True
        op_none = row.operator("take_system.toggle_mark_all", text="None")
        op_none.mark = False

        row = box.row(align=True)
        row.prop(settings, "render_animation", text="Animation")
        row.prop(settings, "render_in_background", text="Background")

        marked_count = sum(1 for t in settings.takes if t.marked_for_render)
        if settings.is_batch_rendering:
            btn_label = "Batch Rendering..."
        else:
            btn_label = f"Render Checked Takes ({marked_count})"
        col = box.column()
        col.scale_y = 1.3
        col.operator("take_system.batch_render", text=btn_label, icon="RENDER_ANIMATION")

        if background_running():
            status = box.column(align=True)
            text = f"Background: Take {_bg['current']}/{_bg['total']}"
            if _bg["take"]:
                text += f" - {_bg['take']}"
            if _bg["frame"]:
                text += f" (frame {_bg['frame']})"
            status.label(text=text, icon="TIME")
            status.operator("take_system.cancel_background_render", icon="CANCEL")
        elif _bg["message"]:
            box.label(
                text=_bg["message"],
                icon="ERROR" if _bg["errors"] else "CHECKMARK",
            )


class TAKE_PT_SceneOverrides(Panel):
    bl_label = "Scene & Output Overrides"
    bl_idname = "TAKE_PT_SceneOverrides"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Takes"
    bl_parent_id = "TAKE_PT_MainPanel"

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def draw(self, context):
        layout = self.layout
        settings = context.scene.take_system
        take = settings.takes[settings.active_index]

        layout.prop(take, "parent", icon="CON_CHILDOF")
        if take.parent_uid:
            layout.label(text="Unticked settings come from the parent", icon="INFO")
        layout.separator()

        _draw_override_row(layout, settings, take, "override_camera", ("camera",), "Camera")
        _draw_override_row(layout, settings, take, "override_world", ("world",), "World")

        _draw_override_box(
            layout, settings, take, "override_render",
            (("render_engine", "Engine"), ("samples", "Samples")), "Render Settings",
        )
        _draw_override_box(
            layout, settings, take, "override_resolution",
            (("resolution_x", "X"), ("resolution_y", "Y"), ("resolution_percentage", "%")),
            "Resolution",
        )

        _draw_override_row(
            layout, settings, take, "override_frames", ("frame_start", "frame_end"), "Frames"
        )
        layout.label(text="Output Path")
        _draw_override_row(layout, settings, take, "override_filepath", ("filepath",), "Output", prop_text="")


class TAKE_PT_TakeSummary(Panel):
    bl_label = "What This Take Changes"
    bl_idname = "TAKE_PT_TakeSummary"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Takes"
    bl_parent_id = "TAKE_PT_MainPanel"
    bl_options = {"DEFAULT_CLOSED"}

    _MAX_ROWS = 200

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def draw(self, context):
        layout = self.layout
        settings = context.scene.take_system
        take = settings.takes[settings.active_index]
        changes = effective_changes(settings, take)
        path = effective_filepath(settings, take)

        if not changes and not path:
            layout.label(text="This Take changes nothing yet", icon="INFO")
            return

        col = layout.column(align=True)
        for count, (key, (label, value, source)) in enumerate(changes.items()):
            if count >= self._MAX_ROWS:
                col.label(text=f"...and {len(changes) - self._MAX_ROWS} more")
                break
            row = col.row(align=True)
            split = row.split(factor=0.55, align=True)
            split.label(text=label)
            sub = split.row(align=True)
            sub.label(text=format_change_value(key, value))
            # Inherited values show a link icon; hover the Take list for the source.
            if source != take.name:
                sub.label(text="", icon="LINKED")
        if path:
            row = col.row(align=True)
            split = row.split(factor=0.5, align=True)
            split.label(text="Output Path")
            split.label(text=path)

        layout.separator()
        if settings.reset_between_takes:
            layout.label(text="Rest: scene's own values", icon="LOOP_BACK")
        else:
            layout.label(text="Rest: as the last Take left it", icon="ERROR")


class TAKE_PT_ObjectOverrides(Panel):
    bl_label = "Object Overrides"
    bl_idname = "TAKE_PT_ObjectOverrides"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Takes"
    bl_parent_id = "TAKE_PT_MainPanel"

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def draw(self, context):
        layout = self.layout
        take = _active_take(context)

        row = layout.row()
        row.template_list(
            "TAKE_UL_ObjectOverrideList",
            "",
            take,
            "object_overrides",
            take,
            "active_object_override_index",
            rows=3,
        )
        col = row.column(align=True)
        col.operator("take_system.add_selected_objects", icon="ADD", text="")
        col.operator("take_system.remove_object_override", icon="REMOVE", text="")

        idx = take.active_object_override_index
        if 0 <= idx < len(take.object_overrides):
            ov = take.object_overrides[idx]
            box = layout.box()
            box.prop(ov, "obj", text="Target")

            row = box.row(align=True)
            row.prop(ov, "override_visibility", text="Visibility")
            sub = row.row(align=True)
            sub.enabled = ov.override_visibility
            sub.prop(ov, "hide_viewport", text="Viewport", toggle=True)
            sub.prop(ov, "hide_render", text="Render", toggle=True)

            row = box.row(align=True)
            row.prop(ov, "override_material", text="Material")
            if ov.override_material:
                col = box.column(align=True)
                col.prop(ov, "material_slot_index", text="Slot Index")
                col.prop(ov, "material", text="Material")


class TAKE_PT_LightOverrides(Panel):
    bl_label = "Light Overrides"
    bl_idname = "TAKE_PT_LightOverrides"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Takes"
    bl_parent_id = "TAKE_PT_MainPanel"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def draw(self, context):
        layout = self.layout
        take = _active_take(context)

        row = layout.row()
        row.template_list(
            "TAKE_UL_LightOverrideList",
            "",
            take,
            "light_overrides",
            take,
            "active_light_override_index",
            rows=3,
        )
        col = row.column(align=True)
        col.operator("take_system.add_selected_lights", icon="ADD", text="")
        col.operator("take_system.remove_light_override", icon="REMOVE", text="")

        idx = take.active_light_override_index
        if not (0 <= idx < len(take.light_overrides)):
            return
        ov = take.light_overrides[idx]
        box = layout.box()
        box.prop(ov, "obj", text="Light")
        if not ov.obj or ov.obj.type != "LIGHT":
            return
        light = ov.obj.data

        rows = [
            ("override_energy", "energy", "Power"),
            ("override_color", "color", "Color"),
            ("override_radius", "radius", _light_radius_label(light)),
        ]
        if _light_spread_attr(light):
            rows.append(("override_spread", "spread", "Spread"))
        for flag, prop, label in rows:
            row = box.row(align=True)
            row.prop(ov, flag, text="")
            sub = row.row(align=True)
            sub.enabled = getattr(ov, flag)
            sub.prop(ov, prop, text=label)


class TAKE_PT_ShaderOverrides(Panel):
    bl_label = "Shader Overrides"
    bl_idname = "TAKE_PT_ShaderOverrides"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Takes"
    bl_parent_id = "TAKE_PT_MainPanel"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def draw(self, context):
        layout = self.layout
        take = _active_take(context)

        row = layout.row()
        row.template_list(
            "TAKE_UL_ShaderOverrideList",
            "",
            take,
            "shader_overrides",
            take,
            "active_shader_override_index",
            rows=3,
        )
        col = row.column(align=True)
        col.operator_menu_enum("take_system.add_shader_override", "input_id", text="", icon="ADD")
        col.operator("take_system.remove_shader_override", icon="REMOVE", text="")

        idx = take.active_shader_override_index
        if not (0 <= idx < len(take.shader_overrides)):
            layout.label(text="Uses the active object's material", icon="INFO")
            return
        ov = take.shader_overrides[idx]
        box = layout.box()
        box.prop(ov, "material")
        if ov.material and ov.material.node_tree:
            box.prop_search(ov, "node_name", ov.material.node_tree, "nodes", text="Node")
        box.prop(ov, "input_id")

        row = box.row()
        row.enabled = ov.override
        if SHADER_INPUT_INFO[ov.input_id][1] == "COLOR":
            row.prop(ov, "color_value", text="Value")
        else:
            row.prop(ov, "float_value", text="Value")

        socket = find_shader_socket(ov.material, ov.node_name, ov.input_id)
        if ov.material and socket is None:
            box.label(text="Input not found on a Principled BSDF", icon="ERROR")
        elif socket is not None and socket.is_linked:
            box.label(text="Input is connected; the value has no effect", icon="ERROR")


class TAKE_PT_CollectionOverrides(Panel):
    bl_label = "Collection Overrides"
    bl_idname = "TAKE_PT_CollectionOverrides"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Takes"
    bl_parent_id = "TAKE_PT_MainPanel"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def draw(self, context):
        layout = self.layout
        take = _active_take(context)

        row = layout.row()
        row.template_list(
            "TAKE_UL_CollectionOverrideList",
            "",
            take,
            "collection_overrides",
            take,
            "active_collection_override_index",
            rows=3,
        )
        col = row.column(align=True)
        col.operator("take_system.add_active_collection", icon="ADD", text="")
        col.operator("take_system.remove_collection_override", icon="REMOVE", text="")


# ---------------------------------------------------------------------------
# Tool Settings (Motion Forge tools and any right-clicked property)
# ---------------------------------------------------------------------------

# Modifier input sockets that hold data-blocks or geometry are left out:
# they rarely belong to a variation and can't be stored as plain values.
_SKIP_SOCKETS = {
    "NodeSocketGeometry", "NodeSocketObject", "NodeSocketCollection", "NodeSocketMaterial",
    "NodeSocketImage", "NodeSocketTexture", "NodeSocketBundle", "NodeSocketClosure",
}
# Settings-group properties that are bookkeeping, not look.
_SKIP_TOOL_PROPS = {
    "rna_type", "name", "is_cloner", "last_source", "is_loft", "topo_sig", "profiles",
    "active_profile_index", "show_overlay",
}


def refresh_tool_override(item) -> bool:
    """Store the property's current scene value in the override."""
    try:
        value = read_rna([item.id_coll, item.id_name], item.data_path)
    except KeyError:
        return False
    item.value_json = json.dumps(value)
    return True


def add_tool_override(take, id_data, data_path, label):
    """Add (or refresh) one Tool Settings entry. Returns it, or None if unreadable."""
    coll = id_collection_name(id_data)
    if not coll:
        return None
    try:
        read_rna([coll, id_data.name], data_path)
    except KeyError:
        return None
    for item in take.tool_overrides:
        if item.id_coll == coll and item.id_name == id_data.name and item.data_path == data_path:
            refresh_tool_override(item)
            return item
    item = take.tool_overrides.add()
    item.id_coll, item.id_name, item.data_path, item.label = coll, id_data.name, data_path, label
    refresh_tool_override(item)
    take.active_tool_override_index = len(take.tool_overrides) - 1
    return item


def _settings_paths(obj, attr, title):
    group = getattr(obj, attr, None)
    if group is None:
        return []
    out = []
    for prop in group.bl_rna.properties:
        pid = prop.identifier
        if pid in _SKIP_TOOL_PROPS or prop.type == "COLLECTION" or prop.is_readonly:
            continue
        if "HIDDEN" in getattr(prop, "options", set()):
            continue
        out.append((f"{attr}.{pid}", f"{obj.name}: {title} {prop.name}"))
    return out


def modifier_input_paths(obj, mod, title):
    """(data path, label) for each plain-value input of a Geometry Nodes modifier."""
    group = getattr(mod, "node_group", None)
    if mod.type != "NODES" or group is None:
        return []
    props = getattr(mod, "properties", None)
    inputs = getattr(props, "inputs", None) if props is not None else None
    out = []
    for item in group.interface.items_tree:
        if item.item_type != "SOCKET" or item.in_out != "INPUT" or item.socket_type in _SKIP_SOCKETS:
            continue
        ident = item.identifier
        if inputs is not None and hasattr(inputs, ident):
            path = f'modifiers["{mod.name}"].properties.inputs.{ident}.value'
        else:
            path = f'modifiers["{mod.name}"]["{ident}"]'
        out.append((path, f"{obj.name}: {title} {item.name}"))
    return out


def motion_forge_tool_paths(obj):
    """Everything a Take should store for a Cloner or Loft object."""
    out = []
    cloner = getattr(obj, "procedural_cloner", None)
    if cloner is not None and getattr(cloner, "is_cloner", False):
        # Dropdowns first: they write their own socket, the exact values follow.
        out += _settings_paths(obj, "procedural_cloner", "Cloner")
        mod = obj.modifiers.get("Procedural Cloner")
        if mod is not None:
            out += modifier_input_paths(obj, mod, "Cloner")
    loft = getattr(obj, "parametric_loft", None)
    if loft is not None and getattr(loft, "is_loft", False):
        out += _settings_paths(obj, "parametric_loft", "Loft")
    return out


def linker_slider_keys(scene):
    return [key for key in scene.keys() if key.startswith("VPL ")]


class TAKE_UL_ToolOverrideList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "override", text="")
        row.label(text=item.label or item.data_path)
        try:
            value = json.loads(item.value_json)
        except ValueError:
            value = None
        sub = row.row()
        sub.alignment = "RIGHT"
        sub.label(text=format_change_value(change_key("rna", "", item.data_path), value))

    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        flt = []
        if self.filter_name:
            needle = self.filter_name.lower()
            flt = [self.bitflag_filter_item if needle in (i.label or i.data_path).lower() else 0
                   for i in items]
        return flt, []


class TAKE_OT_CaptureToolSettings(Operator):
    bl_idname = "take_system.capture_tool_settings"
    bl_label = "Capture Motion Forge Tools"
    bl_description = (
        "Store the current settings of the selected Cloners and Lofts (and the "
        "Parameter Linker sliders) in the active Take"
    )
    bl_options = {"REGISTER", "UNDO"}

    include_sliders: BoolProperty(
        name="Parameter Linker Sliders",
        description="Also store every Parameter Linker User Slider in this scene",
        default=True,
    )

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def execute(self, context):
        take = _active_take(context)
        count = 0
        for obj in context.selected_objects:
            for path, label in motion_forge_tool_paths(obj):
                if add_tool_override(take, obj, path, label):
                    count += 1
        if self.include_sliders:
            scene = context.scene
            for key in linker_slider_keys(scene):
                if add_tool_override(take, scene, f'["{key}"]', f"Slider: {key[4:]}"):
                    count += 1
        if not count:
            self.report({"WARNING"}, "Select a Cloner or Loft, or add a Parameter Linker slider")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Stored {count} tool setting(s) in '{take.name}'")
        _redraw_ui()
        return {"FINISHED"}


class TAKE_OT_AddPropertyToTake(Operator):
    bl_idname = "take_system.add_property_to_take"
    bl_label = "Add to Active Take"
    bl_description = "Store this property's current value in the active Take"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        if not _has_active_take(context):
            return False
        ptr = getattr(context, "button_pointer", None)
        prop = getattr(context, "button_prop", None)
        return ptr is not None and prop is not None and getattr(ptr, "id_data", None) is not None

    def execute(self, context):
        ptr = context.button_pointer
        prop = context.button_prop
        id_data = ptr.id_data
        ident = prop.identifier
        path = None
        if ptr.bl_rna.properties.get(ident) is not None:
            try:
                path = ptr.path_from_id(ident)
            except ValueError:
                path = None
        else:
            # A custom property (shown by its key).
            try:
                base = ptr.path_from_id() if ptr != id_data else ""
            except ValueError:
                base = None
            if base is not None:
                path = f'{base}["{ident}"]'
        if not path:
            self.report({"WARNING"}, "This property can't be stored in a Take")
            return {"CANCELLED"}
        label = f"{id_data.name}: {getattr(prop, 'name', '') or ident}"
        take = _active_take(context)
        if add_tool_override(take, id_data, path, label) is None:
            self.report({"WARNING"}, "This property can't be stored in a Take")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Added to '{take.name}': {label}")
        _redraw_ui()
        return {"FINISHED"}


class TAKE_OT_RemoveToolOverride(Operator):
    bl_idname = "take_system.remove_tool_override"
    bl_label = "Remove Tool Setting"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        if not _has_active_take(context):
            return False
        take = _active_take(context)
        return 0 <= take.active_tool_override_index < len(take.tool_overrides)

    def execute(self, context):
        take = _active_take(context)
        idx = take.active_tool_override_index
        take.tool_overrides.remove(idx)
        take.active_tool_override_index = max(0, min(idx, len(take.tool_overrides) - 1))
        return {"FINISHED"}


class TAKE_OT_RefreshToolOverrides(Operator):
    bl_idname = "take_system.refresh_tool_overrides"
    bl_label = "Store Current Values"
    bl_description = "Replace every stored tool value in this Take with the scene's current value"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context) and len(_active_take(context).tool_overrides) > 0

    def execute(self, context):
        take = _active_take(context)
        missing = sum(1 for item in take.tool_overrides if not refresh_tool_override(item))
        if missing:
            self.report({"WARNING"}, f"{missing} setting(s) point at data that no longer exists")
        return {"FINISHED"}


class TAKE_PT_ToolOverrides(Panel):
    bl_label = "Tool Settings"
    bl_idname = "TAKE_PT_ToolOverrides"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Takes"
    bl_parent_id = "TAKE_PT_MainPanel"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return _has_active_take(context)

    def draw(self, context):
        layout = self.layout
        take = _active_take(context)
        layout.operator("take_system.capture_tool_settings", icon="IMPORT")
        row = layout.row()
        row.template_list("TAKE_UL_ToolOverrideList", "", take, "tool_overrides",
                          take, "active_tool_override_index", rows=4)
        col = row.column(align=True)
        col.operator("take_system.remove_tool_override", icon="REMOVE", text="")
        col.separator()
        col.operator("take_system.refresh_tool_overrides", icon="FILE_REFRESH", text="")
        if not take.tool_overrides:
            col = layout.column(align=True)
            col.label(text="Select Cloners or Lofts, then capture.", icon="INFO")
            col.label(text="Or right-click any setting:")
            col.label(text="Add to Active Take")
            return
        idx = take.active_tool_override_index
        if 0 <= idx < len(take.tool_overrides):
            item = take.tool_overrides[idx]
            box = layout.box()
            box.prop(item, "label")
            col = box.column(align=True)
            col.enabled = False
            col.prop(item, "id_name")
            col.prop(item, "data_path")
            try:
                read_rna([item.id_coll, item.id_name], item.data_path)
            except KeyError:
                box.label(text="Property not found (renamed or deleted?)", icon="ERROR")


def draw_add_to_take_menu(self, context):
    if TAKE_OT_AddPropertyToTake.poll(context):
        layout = self.layout
        layout.separator()
        layout.operator("take_system.add_property_to_take", icon="RENDER_ANIMATION")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

CLASSES = (
    TAKE_PG_ObjectOverride,
    TAKE_PG_CollectionOverride,
    TAKE_PG_LightOverride,
    TAKE_PG_ShaderOverride,
    TAKE_PG_ToolOverride,
    TAKE_PG_TakeItem,
    TAKE_PG_SceneSettings,
    TAKE_UL_TakeList,
    TAKE_UL_ObjectOverrideList,
    TAKE_UL_CollectionOverrideList,
    TAKE_UL_LightOverrideList,
    TAKE_UL_ShaderOverrideList,
    TAKE_UL_ToolOverrideList,
    TAKE_OT_AddTake,
    TAKE_OT_AddChildTake,
    TAKE_OT_DuplicateTake,
    TAKE_OT_RemoveTake,
    TAKE_OT_MoveTake,
    TAKE_OT_ApplyTake,
    TAKE_OT_UpdateTakeFromScene,
    TAKE_OT_AddSelectedObjects,
    TAKE_OT_RemoveObjectOverride,
    TAKE_OT_AddActiveCollection,
    TAKE_OT_RemoveCollectionOverride,
    TAKE_OT_AddSelectedLights,
    TAKE_OT_RemoveLightOverride,
    TAKE_OT_AddShaderOverride,
    TAKE_OT_RemoveShaderOverride,
    TAKE_OT_RestoreScene,
    TAKE_OT_ToggleMarkAll,
    TAKE_OT_CancelBackgroundRender,
    TAKE_OT_BatchRender,
    TAKE_PT_MainPanel,
    TAKE_PT_SceneOverrides,
    TAKE_PT_TakeSummary,
    TAKE_PT_ObjectOverrides,
    TAKE_PT_LightOverrides,
    TAKE_PT_ShaderOverrides,
    TAKE_PT_CollectionOverrides,
    TAKE_OT_CaptureToolSettings,
    TAKE_OT_AddPropertyToTake,
    TAKE_OT_RemoveToolOverride,
    TAKE_OT_RefreshToolOverrides,
    TAKE_PT_ToolOverrides,
)

_HANDLERS = (
    (bpy.app.handlers.render_complete, _on_render_complete),
    (bpy.app.handlers.render_cancel, _on_render_cancel),
    (bpy.app.handlers.load_post, _on_load_post),
    (bpy.app.handlers.depsgraph_update_post, _on_depsgraph_update),
    (bpy.app.handlers.undo_post, _on_undo_redo),
    (bpy.app.handlers.redo_post, _on_undo_redo),
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.Scene.take_system = PointerProperty(type=TAKE_PG_SceneSettings)
    bpy.types.UI_MT_button_context_menu.append(draw_add_to_take_menu)

    for handler_list, func in _HANDLERS:
        if func not in handler_list:
            handler_list.append(func)


def unregister():
    stop_recording()
    cancel_background_render()
    if bpy.app.timers.is_registered(_bg_poll):
        bpy.app.timers.unregister(_bg_poll)

    for handler_list, func in _HANDLERS:
        if func in handler_list:
            handler_list.remove(func)

    bpy.types.UI_MT_button_context_menu.remove(draw_add_to_take_menu)
    if hasattr(bpy.types.Scene, "take_system"):
        del bpy.types.Scene.take_system

    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
