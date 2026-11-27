import json
import math
import os
import re

import bpy
from bpy.app.handlers import persistent
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Matrix, Vector


# Blender world (X right, Y forward, Z up) -> After Effects world (X right, Y down, Z into screen).
# Both frames are right-handed, so this is a proper rotation: AE = (x, -z, y).
BASIS_BL_TO_AE = Matrix((
    (1.0, 0.0, 0.0),
    (0.0, 0.0, -1.0),
    (0.0, 1.0, 0.0),
))
BASIS_AE_TO_BL = BASIS_BL_TO_AE.inverted()

# AE local axes expressed in Blender local axes, for cameras/spots/suns (Blender looks down -Z
# with +Y up; AE looks down +Z with +Y down) and for planes/cards (Blender face in local XY with
# +Z normal; AE layer in local XY, Y down, front facing -Z). Both come out as the same flip.
CAM_LOCAL_ALIGN = Matrix((
    (1.0, 0.0, 0.0),
    (0.0, -1.0, 0.0),
    (0.0, 0.0, -1.0),
))
PLANE_LOCAL_ALIGN = CAM_LOCAL_ALIGN

# After Effects solids and comps must be between 1 and 30000 pixels on each side.
SOLID_MIN_PX = 4
AE_MAX_PX = 30000

# Layer types that can act as parents in After Effects (their layer space is well defined).
PARENTABLE_TYPES = {"EMPTY", "MESH"}

# Size of an After Effects null layer; its anchor sits at the centre.
NULL_SIZE = 100.0

# Distance (px) along a sun's direction at which its Point of Interest is placed.
PARALLEL_POI_DISTANCE = 1000.0

# Render pass recognition: (role, label, keywords, blend mode, enabled), in bottom-to-top order.
PASS_RULES = (
    ("BEAUTY", "Beauty", ("beauty", "combined", "image", "rgba", "composite", "render"), "NORMAL", True),
    ("AO", "Ambient Occlusion", ("ao", "occlusion", "ambientocclusion"), "MULTIPLY", True),
    ("SHADOW", "Shadow", ("shadow", "shadows", "shad"), "MULTIPLY", True),
    ("REFLECTION", "Reflection", ("reflection", "reflections", "reflect", "refl", "glossy", "gloss", "specular", "spec"), "ADD", True),
    ("EMISSION", "Emission", ("emission", "emit", "glow"), "SCREEN", True),
    ("OBJECT_BUFFER", "Object Buffer", ("indexob", "indexma", "objectbuffer", "objectindex", "object", "obj", "mask", "matte", "cryptomatte", "crypto", "id"), "NORMAL", False),
)
PASS_ORDER = ("BEAUTY", "AO", "SHADOW", "REFLECTION", "EMISSION", "OTHER", "OBJECT_BUFFER")
SEQUENCE_RE = re.compile(r"^(?P<prefix>.*?)(?P<frame>\d+)(?P<ext>\.(?:exr|png|tif|tiff|jpg|jpeg|dpx|tga))$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Transform & Lens Math Helpers
# ---------------------------------------------------------------------------

def sanitize_layer_name(name: str) -> str:
    cleaned = re.sub(r"[\r\n\t\"\\]", "_", name.strip())
    return cleaned or "Layer"


def bl_to_ae_vector(vec, scale: float) -> Vector:
    """Blender world location (meters) -> After Effects world position (pixels)."""
    return Vector((vec.x * scale, -vec.z * scale, vec.y * scale))


def bl_pos_to_ae(vec, scale: float):
    v = bl_to_ae_vector(vec, scale)
    return [round(v.x, 4), round(v.y, 4), round(v.z, 4)]


def object_mode(obj) -> str:
    if obj.type == "CAMERA":
        return "CAMERA"
    if obj.type == "LIGHT":
        return "CAMERA" if obj.data.type in {"SPOT", "SUN", "AREA"} else "NULL"
    if obj.type == "MESH":
        return "PLANE"
    return "NULL"


def ae_rotation_matrix(matrix_world: Matrix, mode: str = "NULL") -> Matrix:
    """World rotation of the After Effects layer (columns = layer axes in AE world)."""
    rot_bl = matrix_world.to_3x3().normalized()
    if mode == "CAMERA":
        return BASIS_BL_TO_AE @ rot_bl @ CAM_LOCAL_ALIGN
    if mode == "PLANE":
        return BASIS_BL_TO_AE @ rot_bl @ PLANE_LOCAL_ALIGN
    return BASIS_BL_TO_AE @ rot_bl @ BASIS_AE_TO_BL


def matrix_to_orientation(rot_ae: Matrix):
    """After Effects builds Orientation as Rx @ Ry @ Rz (right-handed, in its own frame), which
    is exactly Blender's 'ZYX' Euler order, so the angles map over without sign flips."""
    eul = rot_ae.to_euler("ZYX")
    return [
        round(math.degrees(eul.x), 4),
        round(math.degrees(eul.y), 4),
        round(math.degrees(eul.z), 4),
    ]


def bl_rot_to_ae_orientation(matrix_world: Matrix, mode: str = "NULL"):
    return matrix_to_orientation(ae_rotation_matrix(matrix_world, mode))


def compute_ae_camera_zoom(cam_data, res_x: int, res_y: int, pixel_aspect: float) -> float:
    """Compute pixel-accurate After Effects camera Zoom from Blender focal length and sensor."""
    lens = cam_data.lens
    fit = cam_data.sensor_fit

    if fit == "VERTICAL":
        zoom = (lens / cam_data.sensor_height) * res_y
    elif fit == "HORIZONTAL":
        zoom = (lens / cam_data.sensor_width) * (res_x * pixel_aspect)
    else:
        # AUTO fit matches whichever dimension is larger
        if (res_x * pixel_aspect) >= res_y:
            zoom = (lens / cam_data.sensor_width) * (res_x * pixel_aspect)
        else:
            zoom = (lens / cam_data.sensor_width) * res_y

    return round(zoom, 4)


def lens_shift_unit_px(cam_data, res_x: int, res_y: int) -> float:
    """Pixels per 1.0 of Blender lens shift (shift is relative to the sensor-fit dimension)."""
    if cam_data.sensor_fit == "HORIZONTAL":
        return float(res_x)
    if cam_data.sensor_fit == "VERTICAL":
        return float(res_y)
    return float(max(res_x, res_y))


def linear_to_srgb(val: float) -> float:
    val = max(0.0, min(1.0, val))
    if val <= 0.0031308:
        return val * 12.92
    return 1.055 * (val ** (1.0 / 2.4)) - 0.055


def local_bounds(obj):
    """Return (center, size) of an object's local bounding box."""
    corners = [Vector(c) for c in obj.bound_box]
    lo = Vector((min(c.x for c in corners), min(c.y for c in corners), min(c.z for c in corners)))
    hi = Vector((max(c.x for c in corners), max(c.y for c in corners), max(c.z for c in corners)))
    return (lo + hi) * 0.5, hi - lo


def solid_side(size_m: float, world_scale: float):
    """Return (pixels, correction) so that pixels * correction == size in AE pixels."""
    exact = size_m * world_scale
    px = int(round(min(AE_MAX_PX, max(SOLID_MIN_PX, exact))))
    correction = exact / px if exact > 1e-6 else 1.0
    return px, correction


def layer_matrix(pos: Vector, rot: Matrix, scl, anchor: Vector) -> Matrix:
    """After Effects layer-to-world matrix: T(position) R S T(-anchor)."""
    return (
        Matrix.Translation(pos)
        @ rot.to_4x4()
        @ Matrix.Diagonal((scl[0], scl[1], scl[2], 1.0))
        @ Matrix.Translation(-anchor)
    )


def decompose_rotation_scale(m3: Matrix):
    """Split a 3x3 matrix into an orthonormal rotation and per-axis scale (shear is dropped)."""
    cols = [Vector((m3[0][i], m3[1][i], m3[2][i])) for i in range(3)]
    scl = [c.length for c in cols]
    rot = Matrix([[cols[c][r] / (scl[c] or 1.0) for c in range(3)] for r in range(3)])
    return rot.to_quaternion().to_matrix(), scl


# ---------------------------------------------------------------------------
# Keyframe Reduction
# ---------------------------------------------------------------------------

def _values_close(a, b, tol: float) -> bool:
    if isinstance(a, (list, tuple)):
        return all(abs(x - y) <= tol for x, y in zip(a, b))
    return abs(a - b) <= tol


def reduce_channel(times, values, tol: float = 1e-4):
    """Drop keys that change nothing: a static channel becomes one value, and keys in the
    middle of a hold are removed. Linear interpolation between the kept keys is identical."""
    if len(values) <= 1:
        return list(times), list(values)
    if all(_values_close(v, values[0], tol) for v in values):
        return [times[0]], [values[0]]
    keep = [0]
    for i in range(1, len(values) - 1):
        if _values_close(values[i - 1], values[i], tol) and _values_close(values[i], values[i + 1], tol):
            continue
        keep.append(i)
    keep.append(len(values) - 1)
    return [times[i] for i in keep], [values[i] for i in keep]


# ---------------------------------------------------------------------------
# Render Pass Discovery
# ---------------------------------------------------------------------------

def _normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def classify_pass(name: str, render_base: str) -> str:
    lowered = name.lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", lowered) if t]
    for role, _label, keywords, _blend, _enabled in PASS_RULES:
        for kw in keywords:
            if kw in tokens or (len(kw) >= 4 and kw in lowered):
                return role
    if not tokens or _normalize(name) == _normalize(render_base):
        return "BEAUTY"
    return "OTHER"


def render_output_dirs(scene):
    """Folders where this scene's (or its active Take's) renders are written."""
    dirs = []

    def add(raw):
        if not raw or (raw.startswith("//") and not bpy.data.filepath):
            return
        path = bpy.path.abspath(raw)
        folder = path if raw.endswith(("/", "\\")) or os.path.isdir(path) else os.path.dirname(path)
        folder = os.path.normpath(folder)
        if folder not in dirs:
            dirs.append(folder)

    add(scene.render.filepath)

    # Take System add-on: the active Take's own output path ($TAKE = take name)
    takes = getattr(scene, "take_system", None)
    if takes is not None and 0 <= takes.active_index < len(takes.takes):
        take = takes.takes[takes.active_index]
        if getattr(take, "override_filepath", False) and getattr(take, "filepath", ""):
            safe = re.sub(r"[^\w\-_.]", "_", take.name.strip()) or "Take"
            add(take.filepath.replace("$TAKE", safe))
    return dirs


def scan_sequences(folder: str):
    """Group image files in a folder (and its direct sub-folders) into numbered sequences."""
    groups = {}
    try:
        entries = sorted(os.listdir(folder))
    except OSError:
        return []

    locations = [(folder, "")]
    for entry in entries:
        sub = os.path.join(folder, entry)
        if os.path.isdir(sub) and not entry.startswith("."):
            locations.append((sub, entry))

    for loc, sub_name in locations:
        try:
            names = os.listdir(loc)
        except OSError:
            continue
        for fname in names:
            if fname.startswith("."):
                continue
            m = SEQUENCE_RE.match(fname)
            if not m:
                continue
            key = (loc, sub_name, m.group("prefix"), m.group("ext").lower())
            groups.setdefault(key, []).append((int(m.group("frame")), fname))

    sequences = []
    for (loc, sub_name, prefix, ext), files in groups.items():
        files.sort()
        label = "_".join(p for p in (sub_name, prefix.strip(" _-.")) if p)
        sequences.append({
            "label": label,
            "path": os.path.join(loc, files[0][1]),
            "first_frame": files[0][0],
            "count": len(files),
            "ext": ext,
        })
    return sequences


def find_render_passes(scene, settings):
    """Return (folder, passes) for the first folder that contains rendered sequences."""
    if settings.pass_source == "FOLDER":
        raw = settings.passes_dir.strip()
        if not raw or (raw.startswith("//") and not bpy.data.filepath):
            return "", []
        folders = [os.path.normpath(bpy.path.abspath(raw))]
    else:
        folders = render_output_dirs(scene)

    render_base = os.path.basename(bpy.path.abspath(scene.render.filepath or "")).replace("#", "")

    for folder in folders:
        sequences = scan_sequences(folder)
        if not sequences:
            continue

        passes = []
        beauty_taken = False
        for seq in sequences:
            role = classify_pass(seq["label"], render_base)
            rule = next((r for r in PASS_RULES if r[0] == role), None)
            blend = rule[3] if rule else "NORMAL"
            enabled = rule[4] if rule else False
            if role == "BEAUTY":
                # Only one beauty layer can sit at the bottom in Normal mode.
                enabled = not beauty_taken
                beauty_taken = True
            passes.append({
                "name": sanitize_layer_name(seq["label"] or (rule[1] if rule else "Render")),
                "role": role,
                "path": seq["path"],
                "first_frame": seq["first_frame"],
                "count": seq["count"],
                "blend": blend,
                "enabled": enabled,
            })

        passes.sort(key=lambda p: (PASS_ORDER.index(p["role"]), p["name"].lower()))
        return folder, passes
    return (folders[0] if folders else ""), []


# ---------------------------------------------------------------------------
# Scene Extraction
# ---------------------------------------------------------------------------

def resolve_view_layer(scene):
    ctx = bpy.context
    if getattr(ctx, "scene", None) == scene and getattr(ctx, "view_layer", None) is not None:
        return ctx.view_layer
    return scene.view_layers[0] if scene.view_layers else None


def collect_export_objects(scene, view_layer, settings):
    if view_layer is None:
        return []

    layer_objects = list(view_layer.objects)
    selected = [obj for obj in layer_objects if obj.select_get(view_layer=view_layer)]

    if settings.export_scope == "SELECTED":
        candidates = list(selected)
        cam = scene.camera
        if settings.always_include_camera and cam and cam not in candidates and cam.name in view_layer.objects:
            candidates.insert(0, cam)
    else:
        candidates = layer_objects

    selected_set = set(selected)
    result = []
    for obj in candidates:
        if obj.type in {"CAMERA", "LIGHT", "EMPTY"}:
            result.append(obj)
        elif obj.type == "MESH" and is_cloner(obj):
            continue  # Cloners export their clones as nulls (see selected_cloners)
        elif obj.type == "MESH" and settings.export_meshes_as_solids and obj in selected_set:
            # Meshes are only exported when selected, even in "All" mode, so a full scene
            # doesn't turn every mesh into a solid.
            result.append(obj)
    return result


def is_cloner(obj):
    cfg = getattr(obj, "procedural_cloner", None)
    return bool(cfg is not None and getattr(cfg, "is_cloner", False))


def selected_cloners(view_layer, settings):
    """Selected Procedural Cloner objects whose clones become After Effects nulls."""
    if view_layer is None or not settings.export_clones:
        return []
    return [obj for obj in view_layer.objects
            if obj.type == "MESH" and is_cloner(obj) and obj.select_get(view_layer=view_layer)]


def clone_matrices(depsgraph, cloner_names):
    """{(cloner name, clone index): world matrix} for the current frame."""
    out = {}
    for inst in depsgraph.object_instances:
        if not inst.is_instance or inst.parent is None:
            continue
        name = inst.parent.original.name
        if name in cloner_names:
            # persistent_id is the instance path, padded with INT_MAX; the clone's
            # own index is the last real entry, which stays stable across frames.
            path = tuple(v for v in inst.persistent_id if v != 2147483647)
            out[(name, path)] = inst.matrix_world.copy()
    return out


def _add_key(entry, channel, t, value):
    ch = entry["ch"].setdefault(channel, {"t": [], "v": []})
    ch["t"].append(t)
    ch["v"].append(value)


def _world_record(obj, eval_obj, entry, world_scale):
    """Per-frame world transform of the After Effects layer: position, rotation, scale, anchor."""
    mw = eval_obj.matrix_world
    rot = ae_rotation_matrix(mw, object_mode(obj))
    if obj.type == "MESH":
        pos = bl_to_ae_vector(mw @ entry["_center"], world_scale)
        s = mw.to_scale()
        cx, cy = entry["_corr"]
        scl = [s.x * cx, s.y * cy, s.z]
        anchor = Vector((entry["solid_width"] * 0.5, entry["solid_height"] * 0.5, 0.0))
    elif obj.type == "EMPTY":
        pos = bl_to_ae_vector(mw.to_translation(), world_scale)
        s = mw.to_scale()
        scl = [s.x, s.z, s.y]
        anchor = Vector((NULL_SIZE * 0.5, NULL_SIZE * 0.5, 0.0))
    else:
        pos = bl_to_ae_vector(mw.to_translation(), world_scale)
        scl = [1.0, 1.0, 1.0]
        anchor = Vector((0.0, 0.0, 0.0))
    return {"pos": pos, "rot": rot, "scl": scl, "anchor": anchor}


def _export_parent(obj, ids, settings):
    if not settings.preserve_hierarchy:
        return None
    parent = obj.parent
    if parent is None or obj.parent_type != "OBJECT" or parent.name not in ids:
        return None
    if parent.type not in PARENTABLE_TYPES:
        return None
    if obj.type == "LIGHT" and obj.data.type == "SUN":
        return None  # Parallel lights aim at a world-space Point of Interest
    return parent


def bake_scene_data(scene, view_layer, settings) -> dict:
    fps = scene.render.fps / scene.render.fps_base
    res_x = scene.render.resolution_x
    res_y = scene.render.resolution_y
    pixel_aspect = scene.render.pixel_aspect_x / max(0.0001, scene.render.pixel_aspect_y)

    frame_start = scene.frame_start if settings.use_scene_range else settings.custom_frame_start
    frame_end = scene.frame_end if settings.use_scene_range else settings.custom_frame_end
    frame_step = max(1, settings.frame_step)

    if frame_end < frame_start:
        frame_end = frame_start

    original_frame = scene.frame_current
    original_subframe = scene.frame_subframe
    frames = list(range(frame_start, frame_end + 1, frame_step))
    if frames[-1] != frame_end:
        frames.append(frame_end)

    objects = collect_export_objects(scene, view_layer, settings)
    world_scale = settings.world_scale
    depsgraph = view_layer.depsgraph
    ids = {obj.name: i for i, obj in enumerate(objects)}
    parents = {obj.name: _export_parent(obj, ids, settings) for obj in objects}

    scene_cam = scene.camera if scene.camera and scene.camera.type == "CAMERA" else None
    use_shift = bool(settings.export_lens_shift and scene_cam and scene_cam.name in ids)
    screen_objs = []
    if settings.export_screen_nulls and scene_cam:
        screen_objs = [obj for obj in objects if obj.type in {"EMPTY", "LIGHT"}]

    entries = {}
    screen_entries = {}
    shift = {"t": [], "x": [], "y": []}
    try:
        scene.frame_set(frame_start)

        for obj in objects:
            parent = parents[obj.name]
            entry = {
                "id": ids[obj.name],
                "name": sanitize_layer_name(obj.name),
                "type": obj.type,
                "parent": ids[parent.name] if parent else -1,
                "ch": {},
            }

            if obj.type == "CAMERA":
                entry["use_dof"] = bool(obj.data.dof.use_dof)
                entry["active"] = obj == scene_cam

            elif obj.type == "LIGHT":
                light = obj.data
                if light.type == "SPOT":
                    entry["ae_light_type"] = "SPOT"
                    entry["cone_feather"] = round(light.spot_blend * 100.0, 2)
                elif light.type == "SUN":
                    entry["ae_light_type"] = "PARALLEL"
                else:
                    entry["ae_light_type"] = "POINT"
                entry["color"] = [round(linear_to_srgb(c), 4) for c in light.color[:3]]

            elif obj.type == "MESH":
                # The solid matches the mesh's local XY bounds; object scale is exported
                # per frame as layer scale, so animated scale carries over.
                center, size = local_bounds(obj.evaluated_get(depsgraph))
                width, corr_x = solid_side(size.x, world_scale)
                height, corr_y = solid_side(size.y, world_scale)
                entry["solid_width"] = width
                entry["solid_height"] = height
                entry["_center"] = center
                entry["_corr"] = (corr_x, corr_y)

            if obj.type in {"EMPTY", "MESH"}:
                anchor = (
                    [NULL_SIZE * 0.5, NULL_SIZE * 0.5, 0.0] if obj.type == "EMPTY"
                    else [entry["solid_width"] * 0.5, entry["solid_height"] * 0.5, 0.0]
                )
                entry["anchor"] = anchor
            entries[obj.name] = entry

        cloners = selected_cloners(view_layer, settings)
        cloner_names = {obj.name for obj in cloners}
        clone_entries = {}
        next_id = len(objects) + len(screen_objs)
        clone_limit = settings.clone_limit

        for obj in screen_objs:
            screen_entries[obj.name] = {
                "id": len(objects) + len(screen_entries),
                "name": sanitize_layer_name(obj.name + " 2D"),
                "type": "NULL2D",
                "parent": -1,
                "anchor": [NULL_SIZE * 0.5, NULL_SIZE * 0.5],
                "ch": {},
            }

        # Sample keyframes across the timeline
        for frame in frames:
            scene.frame_set(frame)
            t_sec = round((frame - frame_start) / fps, 6)

            records = {}
            for obj in objects:
                records[obj.name] = _world_record(obj, obj.evaluated_get(depsgraph), entries[obj.name], world_scale)

            for obj in objects:
                entry = entries[obj.name]
                rec = records[obj.name]
                parent = parents[obj.name]

                if parent is not None:
                    prec = records[parent.name]
                    parent_m = layer_matrix(prec["pos"], prec["rot"], prec["scl"], prec["anchor"])
                    world_rs = rec["rot"].to_4x4() @ Matrix.Diagonal((rec["scl"][0], rec["scl"][1], rec["scl"][2], 1.0))
                    local = parent_m.inverted_safe() @ Matrix.Translation(rec["pos"]) @ world_rs
                    pos = local.to_translation()
                    rot, scl = decompose_rotation_scale(local.to_3x3())
                else:
                    pos, rot, scl = rec["pos"], rec["rot"], rec["scl"]

                _add_key(entry, "pos", t_sec, [round(pos.x, 4), round(pos.y, 4), round(pos.z, 4)])

                is_point = obj.type == "LIGHT" and entry["ae_light_type"] == "POINT"
                is_parallel = obj.type == "LIGHT" and entry["ae_light_type"] == "PARALLEL"
                if is_parallel:
                    # Parallel lights have no Orientation; they aim at their Point of Interest.
                    poi = rec["pos"] + rec["rot"].col[2] * PARALLEL_POI_DISTANCE
                    _add_key(entry, "poi", t_sec, [round(poi.x, 4), round(poi.y, 4), round(poi.z, 4)])
                elif not is_point:
                    _add_key(entry, "ori", t_sec, matrix_to_orientation(rot))

                if obj.type in {"EMPTY", "MESH"}:
                    _add_key(entry, "scl", t_sec, [round(s * 100.0, 3) for s in scl])

                eval_obj = obj.evaluated_get(depsgraph)
                if obj.type == "CAMERA":
                    cam_eval = eval_obj.data
                    zoom = compute_ae_camera_zoom(cam_eval, res_x, res_y, pixel_aspect)
                    _add_key(entry, "zoom", t_sec, zoom)
                    focus_dist = cam_eval.dof.focus_distance if cam_eval.dof.use_dof else 10.0
                    _add_key(entry, "focus", t_sec, round(focus_dist * world_scale, 4))
                    # Aperture in pixels = focal length / f-number, in comp pixels
                    _add_key(entry, "aperture", t_sec, round(zoom / max(0.1, cam_eval.dof.aperture_fstop), 4))
                    if use_shift and obj == scene_cam:
                        shift["t"].append(t_sec)
                        shift["x"].append(round(cam_eval.shift_x, 6))
                        shift["y"].append(round(cam_eval.shift_y, 6))

                elif obj.type == "LIGHT":
                    light_eval = eval_obj.data
                    _add_key(entry, "int", t_sec, round(light_eval.energy * settings.light_intensity_scale, 2))
                    if light_eval.type == "SPOT":
                        _add_key(entry, "cone", t_sec, round(math.degrees(light_eval.spot_size), 3))

            if cloner_names:
                mats = clone_matrices(depsgraph, cloner_names)
                for key in sorted(mats):
                    entry = clone_entries.get(key)
                    if entry is None:
                        if len(clone_entries) >= clone_limit:
                            continue
                        entry = clone_entries[key] = {
                            "id": next_id,
                            "name": sanitize_layer_name(
                                f"{key[0]} Clone {'-'.join(f'{v:03d}' for v in key[1][1:] or key[1])}"),
                            "type": "EMPTY",
                            "parent": -1,
                            "anchor": [NULL_SIZE * 0.5, NULL_SIZE * 0.5, 0.0],
                            "ch": {},
                        }
                        next_id += 1
                    mw = mats[key]
                    pos = bl_to_ae_vector(mw.to_translation(), world_scale)
                    _add_key(entry, "pos", t_sec, [round(pos.x, 4), round(pos.y, 4), round(pos.z, 4)])
                    _add_key(entry, "ori", t_sec, bl_rot_to_ae_orientation(mw, "NULL"))
                    sc = mw.to_scale()
                    _add_key(entry, "scl", t_sec, [round(v * 100.0, 3) for v in (sc.x, sc.z, sc.y)])

            if screen_objs:
                cam_eval = scene_cam.evaluated_get(depsgraph)
                for obj in screen_objs:
                    co = obj.evaluated_get(depsgraph).matrix_world.to_translation()
                    ndc = world_to_camera_view(scene, cam_eval, co)
                    sentry = screen_entries[obj.name]
                    _add_key(sentry, "pos", t_sec, [round(ndc.x * res_x, 4), round((1.0 - ndc.y) * res_y, 4)])
                    _add_key(sentry, "opa", t_sec, 100.0 if ndc.z > 0.0 else 0.0)

        lens_shift = None
        if use_shift and any(abs(v) > 1e-6 for v in shift["x"] + shift["y"]):
            unit = lens_shift_unit_px(scene_cam.data, res_x, res_y)
            margin_x = int(math.ceil(max(abs(v) for v in shift["x"]) * unit)) + 2
            margin_y = int(math.ceil(max(abs(v) for v in shift["y"]) * unit)) + 2
            lens_shift = {
                "camera": sanitize_layer_name(scene_cam.name),
                "unit": round(unit, 4),
                "comp_width": min(AE_MAX_PX, res_x + 2 * margin_x),
                "comp_height": min(AE_MAX_PX, res_y + 2 * margin_y),
                "shift_x": {"t": shift["t"], "v": shift["x"]},
                "shift_y": {"t": list(shift["t"]), "v": shift["y"]},
            }
    finally:
        scene.frame_set(original_frame, subframe=original_subframe)

    items = ([entries[obj.name] for obj in objects] + list(screen_entries.values())
             + [clone_entries[k] for k in sorted(clone_entries)])
    for entry in items:
        entry.pop("_center", None)
        entry.pop("_corr", None)

    if settings.reduce_keyframes:
        for entry in items:
            for ch in entry["ch"].values():
                ch["t"], ch["v"] = reduce_channel(ch["t"], ch["v"])
        if lens_shift:
            for key in ("shift_x", "shift_y"):
                ch = lens_shift[key]
                ch["t"], ch["v"] = reduce_channel(ch["t"], ch["v"], 1e-6)

    passes_folder, passes = ("", [])
    if settings.build_pass_comp:
        passes_folder, passes = find_render_passes(scene, settings)

    duration = max(1.0 / fps, (frame_end - frame_start + 1) / fps)
    comp_name = settings.comp_name.strip() or sanitize_layer_name(scene.name)

    return {
        "comp_name": comp_name,
        "width": res_x,
        "height": res_y,
        "pixel_aspect": round(pixel_aspect, 4),
        "fps": round(fps, 4),
        "duration": round(duration, 6),
        "frame_start": frame_start,
        "items": items,
        "lens_shift": lens_shift,
        "passes": passes,
        "passes_folder": passes_folder,
    }


# ---------------------------------------------------------------------------
# ExtendScript (.jsx) Generator
# ---------------------------------------------------------------------------

JSX_TEMPLATE = r"""// Generated by Blender After Effects 3D Bridge
#target aftereffects

(function () {
    var D = __SCENE_DATA__;
    var warnings = [];

    function warn(msg) {
        warnings.push(msg);
    }

    function getProp(group, names) {
        if (!group) {
            return null;
        }
        for (var n = 0; n < names.length; n++) {
            var p = null;
            try {
                p = group.property(names[n]);
            } catch (e) {
                p = null;
            }
            if (p) {
                return p;
            }
        }
        return null;
    }

    // Write one baked channel: a single value becomes a static value, several become keys.
    function applyChannel(layerName, p, label, ch, hold) {
        if (!p || !ch || !ch.v || !ch.v.length) {
            return;
        }
        try {
            if (ch.v.length === 1) {
                p.setValue(ch.v[0]);
                return;
            }
            p.setValuesAtTimes(ch.t, ch.v);
            var k;
            if (hold) {
                for (k = 1; k <= p.numKeys; k++) {
                    p.setInterpolationTypeAtKey(k, KeyframeInterpolationType.HOLD);
                }
            } else if (p.isSpatial && p.matchName !== "ADBE Orientation") {
                // Straight motion paths between keys, so holds don't loop or overshoot.
                // After Effects reports Orientation as spatial too, but setting its
                // tangents wipes the Y and Z angles of every key, so it is skipped.
                var zero = (p.propertyValueType === PropertyValueType.TwoD_SPATIAL) ? [0, 0] : [0, 0, 0];
                for (k = 1; k <= p.numKeys; k++) {
                    p.setSpatialTangentsAtKey(k, zero, zero);
                }
            }
        } catch (e) {
            warn(layerName + " > " + label + ": " + e.toString());
        }
    }

    function setStatic(layerName, p, label, value) {
        if (!p) {
            return;
        }
        try {
            p.setValue(value);
        } catch (e) {
            warn(layerName + " > " + label + ": " + e.toString());
        }
    }

    function importPasses(comp) {
        if (!D.passes || !D.passes.length) {
            return;
        }
        var folder = app.project.items.addFolder(D.comp_name + " Passes");
        // Passes arrive bottom-to-top; every new layer lands on top of the previous one.
        for (var i = 0; i < D.passes.length; i++) {
            var ps = D.passes[i];
            var f = new File(ps.path);
            if (!f.exists) {
                warn("Pass " + ps.name + ": file not found (" + ps.path + ")");
                continue;
            }
            try {
                var io = new ImportOptions(f);
                if (ps.count > 1) {
                    io.sequence = true;
                    io.forceAlphabetical = false;
                }
                var footage = app.project.importFile(io);
                footage.parentFolder = folder;
                if (ps.count > 1 && footage.mainSource) {
                    footage.mainSource.conformFrameRate = D.fps;
                }
                var layer = comp.layers.add(footage);
                layer.name = ps.name;
                layer.startTime = (ps.first_frame - D.frame_start) / D.fps;
                layer.blendingMode = BlendingMode[ps.blend];
                layer.enabled = ps.enabled;
            } catch (e) {
                warn("Pass " + ps.name + ": " + e.toString());
            }
        }
    }

    app.beginUndoGroup("Import Blender 3D Scene: " + D.comp_name);

    try {
        if (!app.project) {
            app.newProject();
        }

        var mainComp = app.project.items.addComp(D.comp_name, D.width, D.height, D.pixel_aspect, D.duration, D.fps);
        var ls = D.lens_shift;
        var comp3d = mainComp;
        if (ls) {
            // Lens shift = an off-centre crop of a wider centred view: render the 3D scene in a
            // larger comp and slide it inside the final comp.
            comp3d = app.project.items.addComp(D.comp_name + " 3D", ls.comp_width, ls.comp_height, D.pixel_aspect, D.duration, D.fps);
        }

        importPasses(mainComp);

        var layers = [];
        var cameraLayer = null;
        var i, item, layer;

        // 1. Create the 3D layers
        for (i = 0; i < D.items.length; i++) {
            item = D.items[i];
            layer = null;
            try {
                if (item.type === "CAMERA") {
                    layer = comp3d.layers.addCamera(item.name, [comp3d.width * 0.5, comp3d.height * 0.5]);
                    layer.autoOrient = AutoOrientType.NO_AUTO_ORIENT;
                    if (!cameraLayer || item.active) {
                        cameraLayer = layer;
                    }
                } else if (item.type === "LIGHT") {
                    layer = comp3d.layers.addLight(item.name, [comp3d.width * 0.5, comp3d.height * 0.5]);
                    if (item.ae_light_type === "SPOT") {
                        layer.lightType = LightType.SPOT;
                    } else if (item.ae_light_type === "PARALLEL") {
                        layer.lightType = LightType.PARALLEL;
                    } else {
                        layer.lightType = LightType.POINT;
                    }
                    layer.autoOrient = (item.ae_light_type === "PARALLEL")
                        ? AutoOrientType.CAMERA_OR_POINT_OF_INTEREST
                        : AutoOrientType.NO_AUTO_ORIENT;
                } else if (item.type === "MESH") {
                    layer = comp3d.layers.addSolid([0.2, 0.55, 0.9], item.name, item.solid_width || 500, item.solid_height || 500, 1.0, D.duration);
                    layer.threeDLayer = true;
                } else if (item.type === "EMPTY") {
                    layer = comp3d.layers.addNull(D.duration);
                    layer.name = item.name;
                    layer.threeDLayer = true;
                }
            } catch (e) {
                warn(item.name + ": " + e.toString());
                layer = null;
            }
            layers[item.id] = layer;
        }

        // 2. Parenting first, so After Effects doesn't compensate the baked local values
        for (i = 0; i < D.items.length; i++) {
            item = D.items[i];
            var child = layers[item.id];
            var parentLayer = item.parent >= 0 ? layers[item.parent] : null;
            if (!child || !parentLayer) {
                continue;
            }
            try {
                if (typeof child.setParentWithJump === "function") {
                    child.setParentWithJump(parentLayer);
                } else {
                    child.parent = parentLayer;
                }
            } catch (e) {
                warn(item.name + " > Parent: " + e.toString());
            }
        }

        // 3. Transforms and lens/light settings
        for (i = 0; i < D.items.length; i++) {
            item = D.items[i];
            layer = layers[item.id];
            if (!layer) {
                continue;
            }
            var ch = item.ch;
            var xf = layer.property("ADBE Transform Group");
            if (item.anchor) {
                setStatic(item.name, getProp(xf, ["ADBE Anchor Point"]), "Anchor Point", item.anchor);
            }
            applyChannel(item.name, getProp(xf, ["ADBE Position"]), "Position", ch.pos);
            applyChannel(item.name, getProp(xf, ["ADBE Anchor Point"]), "Point of Interest", ch.poi);
            applyChannel(item.name, getProp(xf, ["ADBE Orientation"]), "Orientation", ch.ori);
            applyChannel(item.name, getProp(xf, ["ADBE Scale"]), "Scale", ch.scl);

            if (item.type === "CAMERA") {
                var camOpts = layer.property("ADBE Camera Options Group");
                applyChannel(item.name, getProp(camOpts, ["ADBE Camera Zoom"]), "Zoom", ch.zoom);
                setStatic(item.name, getProp(camOpts, ["ADBE Camera Depth of Field"]), "Depth of Field", item.use_dof ? 1 : 0);
                applyChannel(item.name, getProp(camOpts, ["ADBE Camera Focus Distance"]), "Focus Distance", ch.focus);
                applyChannel(item.name, getProp(camOpts, ["ADBE Camera Aperture"]), "Aperture", ch.aperture);
            } else if (item.type === "LIGHT") {
                var lightOpts = layer.property("ADBE Light Options Group");
                setStatic(item.name, getProp(lightOpts, ["ADBE Light Color"]), "Color", item.color);
                applyChannel(item.name, getProp(lightOpts, ["ADBE Light Intensity"]), "Intensity", ch["int"]);
                if (item.ae_light_type === "SPOT") {
                    applyChannel(item.name, getProp(lightOpts, ["ADBE Light Cone Angle"]), "Cone Angle", ch.cone);
                    setStatic(item.name, getProp(lightOpts, ["ADBE Light Cone Feather 2", "ADBE Light Cone Feather"]), "Cone Feather", item.cone_feather);
                }
            }
        }

        if (cameraLayer) {
            cameraLayer.moveToBeginning();
        }

        // 4. Lens shift: nest the 3D comp and drive its offset from Shift X / Shift Y sliders
        if (ls) {
            var pre = mainComp.layers.add(comp3d);
            pre.name = comp3d.name;
            var fxSx = pre.property("ADBE Effect Parade").addProperty("ADBE Slider Control");
            fxSx.name = "Shift X";
            applyChannel(pre.name, fxSx.property(1), "Shift X", ls.shift_x);
            var fxSy = pre.property("ADBE Effect Parade").addProperty("ADBE Slider Control");
            fxSy.name = "Shift Y";
            applyChannel(pre.name, fxSy.property(1), "Shift Y", ls.shift_y);
            try {
                pre.property("ADBE Transform Group").property("ADBE Position").expression =
                    "// Blender lens shift (" + ls.camera + "): 1.0 shift = " + ls.unit + " px\n" +
                    "var u = " + ls.unit + ";\n" +
                    "[thisComp.width / 2 - effect(\"Shift X\")(\"Slider\") * u, " +
                    "thisComp.height / 2 + effect(\"Shift Y\")(\"Slider\") * u]";
            } catch (e) {
                warn(pre.name + " > Lens Shift expression: " + e.toString());
            }
        }

        // 5. 2D screen-space nulls in the final comp
        for (i = 0; i < D.items.length; i++) {
            item = D.items[i];
            if (item.type !== "NULL2D") {
                continue;
            }
            try {
                var n2 = mainComp.layers.addNull(D.duration);
                n2.name = item.name;
                var xf2 = n2.property("ADBE Transform Group");
                setStatic(item.name, getProp(xf2, ["ADBE Anchor Point"]), "Anchor Point", item.anchor);
                applyChannel(item.name, getProp(xf2, ["ADBE Position"]), "Position", item.ch.pos);
                applyChannel(item.name, getProp(xf2, ["ADBE Opacity"]), "Opacity", item.ch.opa, true);
            } catch (e) {
                warn(item.name + ": " + e.toString());
            }
        }

        mainComp.openInViewer();

        if (warnings.length && !D.quiet) {
            alert("Blender AE 3D Bridge: imported with " + warnings.length + " warning(s):\n" + warnings.slice(0, 15).join("\n"));
        }
    } catch (err) {
        if (D.quiet) {
            warnings.push("ERROR " + err.toString());
        } else {
            alert("Blender AE 3D Bridge Error:\n" + err.toString());
        }
    } finally {
        app.endUndoGroup();
    }
    // D.quiet is only set by automated tests: no dialogs, the result is returned instead.
    return warnings.join("\n");
})();
"""


def build_extendscript_jsx(payload: dict) -> str:
    """Wrap baked scene JSON in a standalone Adobe After Effects ExtendScript (.jsx)."""
    json_blob = json.dumps(payload, separators=(",", ":"))
    return JSX_TEMPLATE.replace("__SCENE_DATA__", json_blob)


def resolve_export_path(scene, settings) -> str:
    raw_path = settings.export_path.strip() or "//ae_bridge/$SCENE_ae_bridge.jsx"
    if raw_path.startswith("//") and not bpy.data.filepath:
        raise RuntimeError("Save the .blend file first, or set an absolute JSX Output Path")

    safe_scene = sanitize_layer_name(scene.name)
    resolved = os.path.normpath(bpy.path.abspath(raw_path.replace("$SCENE", safe_scene)))
    if not resolved.lower().endswith(".jsx"):
        resolved += ".jsx"
    return resolved


def execute_jsx_export(scene, view_layer):
    """Bake and write the script. Returns (path, payload)."""
    settings = scene.ae_3d_bridge
    resolved = resolve_export_path(scene, settings)

    out_dir = os.path.dirname(resolved)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    payload = bake_scene_data(scene, view_layer, settings)
    jsx_code = build_extendscript_jsx(payload)

    with open(resolved, "w", encoding="utf-8") as f:
        f.write(jsx_code)

    settings.last_exported_path = resolved
    return resolved, payload


# ---------------------------------------------------------------------------
# Render-Complete Auto-Sync Handler
# ---------------------------------------------------------------------------

@persistent
def _on_render_complete_auto_sync(scene, depsgraph=None):
    settings = getattr(scene, "ae_3d_bridge", None)
    if settings is None or not settings.auto_sync_on_render:
        return
    try:
        view_layer = resolve_view_layer(scene)
        if not collect_export_objects(scene, view_layer, settings) and not selected_cloners(view_layer, settings):
            return
        path, _payload = execute_jsx_export(scene, view_layer)
        print(f"[AE 3D Bridge] Auto-sync wrote {path}")
    except Exception as exc:
        print(f"[AE 3D Bridge] Auto-sync failed: {exc}")


# ---------------------------------------------------------------------------
# Property Group
# ---------------------------------------------------------------------------

class AEBRIDGE_PG_SceneSettings(PropertyGroup):
    comp_name: StringProperty(
        name="Comp Name",
        description="Name of the After Effects composition to generate (leave blank to use Scene name)",
        default="",
    )
    export_scope: EnumProperty(
        name="Export Objects",
        items=[
            ("SELECTED", "Selected Objects", "Export selected Cameras, Lights, Empties, and Mesh Planes"),
            ("ALL", "All Scene Items", "Export all Cameras, Lights, and Empties in the active view layer, plus selected meshes"),
        ],
        default="SELECTED",
    )
    always_include_camera: BoolProperty(
        name="Always Include Active Camera",
        description="Automatically include the active scene camera even when exporting selected objects",
        default=True,
    )
    export_meshes_as_solids: BoolProperty(
        name="Export Meshes as 3D Solids",
        description="Convert selected Mesh objects into sized 3D Solid layers (their local XY face) for screen/card replacements",
        default=True,
    )
    export_clones: BoolProperty(
        name="Export Clones as Nulls",
        description=(
            "Selected Procedural Cloners send one 3D null per clone, keyed every frame, "
            "so footage can follow each clone in After Effects"
        ),
        default=True,
    )
    clone_limit: IntProperty(
        name="Max Clones",
        description="Upper limit on clone nulls per export, to keep After Effects responsive",
        default=250,
        min=1,
        max=5000,
    )
    world_scale: FloatProperty(
        name="World Scale (px/m)",
        description="Pixels per Blender meter (100.0 means 1 Blender meter equals 100 AE pixels)",
        default=100.0,
        min=0.01,
        max=100000.0,
    )
    light_intensity_scale: FloatProperty(
        name="Light Scale",
        description="Multiplier converting Blender light energy into After Effects intensity percentage",
        default=1.0,
        min=0.001,
        max=1000.0,
    )
    use_scene_range: BoolProperty(
        name="Use Scene Frame Range",
        default=True,
    )
    custom_frame_start: IntProperty(
        name="Start Frame",
        default=1,
    )
    custom_frame_end: IntProperty(
        name="End Frame",
        default=250,
    )
    frame_step: IntProperty(
        name="Frame Step",
        description="Bake every Nth frame (1 = full per-frame accuracy)",
        default=1,
        min=1,
        max=100,
    )
    preserve_hierarchy: BoolProperty(
        name="Keep Parent Hierarchy",
        description=(
            "Parent layers in After Effects like in Blender (camera rigs, dollies, cranes). "
            "Only Empties and Meshes can be parents; other children are baked in world space"
        ),
        default=True,
    )
    export_lens_shift: BoolProperty(
        name="Export Lens Shift",
        description=(
            "Reproduce the active camera's Shift X / Shift Y: the 3D scene is built in a larger "
            "pre-comp that is offset by an expression driven by animated Shift sliders"
        ),
        default=True,
    )
    reduce_keyframes: BoolProperty(
        name="Reduce Keyframes",
        description="Remove keys on channels that don't change and in the middle of holds (the motion stays identical)",
        default=True,
    )
    export_screen_nulls: BoolProperty(
        name="2D Screen-Space Nulls",
        description=(
            "Also create a 2D null for every exported Empty and Light that follows its position on "
            "screen (for HUD callouts, trackers and lens flares). Hidden while behind the camera"
        ),
        default=False,
    )
    build_pass_comp: BoolProperty(
        name="Build Render Pass Comp",
        description=(
            "Import rendered image sequences (EXR, PNG, TIFF...) and stack Beauty, Shadow, "
            "Reflection, Emission and Object Buffer passes with matching blend modes"
        ),
        default=False,
    )
    pass_source: EnumProperty(
        name="Passes From",
        items=[
            ("AUTO", "Render Output", "Use the scene's render output folder (or the active Take's output folder)"),
            ("FOLDER", "Custom Folder", "Use a folder you choose"),
        ],
        default="AUTO",
    )
    passes_dir: StringProperty(
        name="Passes Folder",
        description="Folder containing the rendered pass sequences (sub-folders are scanned too)",
        subtype="DIR_PATH",
        default="",
    )
    export_path: StringProperty(
        name="JSX Output Path",
        description="Destination path for the generated ExtendScript file ($SCENE inserts the scene name)",
        subtype="FILE_PATH",
        default="//ae_bridge/$SCENE_ae_bridge.jsx",
    )
    auto_sync_on_render: BoolProperty(
        name="Auto-Export After Render",
        description="Automatically update the .jsx file whenever a render completes",
        default=False,
    )
    last_exported_path: StringProperty(
        name="Last Exported File",
        default="",
        options={"HIDDEN"},
    )


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

class AEBRIDGE_OT_ExportJSX(Operator):
    bl_idname = "ae_3d_bridge.export_jsx"
    bl_label = "Export After Effects (.jsx)"
    bl_description = "Bake 3D camera, light, null, and solid transforms into an After Effects .jsx script"

    def execute(self, context):
        scene = context.scene
        view_layer = context.view_layer
        objs = collect_export_objects(scene, view_layer, scene.ae_3d_bridge)
        if not objs and not selected_cloners(view_layer, scene.ae_3d_bridge):
            self.report({"WARNING"}, "No Cameras, Lights, Empties, Meshes or Cloners found to export")
            return {"CANCELLED"}

        try:
            out_path, payload = execute_jsx_export(scene, view_layer)
        except Exception as exc:
            self.report({"ERROR"}, f"Export failed: {exc}")
            return {"CANCELLED"}

        extras = []
        if payload["passes"]:
            extras.append(f"{len(payload['passes'])} pass(es)")
        elif scene.ae_3d_bridge.build_pass_comp:
            extras.append("no render passes found")
        if payload["lens_shift"]:
            extras.append("lens shift")
        suffix = f" ({', '.join(extras)})" if extras else ""
        n_clones = sum(1 for it in payload["items"] if " Clone " in it["name"] and it["parent"] == -1
                       and it["type"] == "EMPTY" and it["id"] >= len(objs))
        if n_clones:
            suffix = f" + {n_clones} clone null(s)" + suffix
        self.report({"INFO"}, f"Exported {len(objs)} object(s){suffix} to {os.path.basename(out_path)}")
        return {"FINISHED"}


class AEBRIDGE_OT_ScanPasses(Operator):
    bl_idname = "ae_3d_bridge.scan_passes"
    bl_label = "Scan Passes"
    bl_description = "List the rendered pass sequences that will be imported into After Effects"

    def execute(self, context):
        folder, passes = find_render_passes(context.scene, context.scene.ae_3d_bridge)
        if not passes:
            where = folder or "the render output folder (save the .blend file or set a folder)"
            self.report({"WARNING"}, f"No image sequences found in {where}")
            return {"CANCELLED"}
        summary = ", ".join(
            f"{p['name']} ({p['blend'].title()}{'' if p['enabled'] else ', off'})" for p in passes
        )
        self.report({"INFO"}, f"{len(passes)} pass(es) in {folder}: {summary}")
        return {"FINISHED"}


class AEBRIDGE_OT_CopyJSXPath(Operator):
    bl_idname = "ae_3d_bridge.copy_jsx_path"
    bl_label = "Copy Script Path"
    bl_description = "Copy the full path of the exported .jsx file to the system clipboard"

    @classmethod
    def poll(cls, context):
        return bool(context.scene.ae_3d_bridge.last_exported_path)

    def execute(self, context):
        path = context.scene.ae_3d_bridge.last_exported_path
        context.window_manager.clipboard = path
        self.report({"INFO"}, "Copied .jsx path to clipboard")
        return {"FINISHED"}


class AEBRIDGE_OT_OpenExportFolder(Operator):
    bl_idname = "ae_3d_bridge.open_export_folder"
    bl_label = "Open Folder"
    bl_description = "Open the directory containing the exported .jsx script"

    @classmethod
    def poll(cls, context):
        path = context.scene.ae_3d_bridge.last_exported_path
        return bool(path) and os.path.isdir(os.path.dirname(path))

    def execute(self, context):
        folder = os.path.dirname(context.scene.ae_3d_bridge.last_exported_path)
        bpy.ops.wm.path_open(filepath=folder)
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# UI Panels
# ---------------------------------------------------------------------------

class AEBRIDGE_PT_MainPanel(Panel):
    bl_label = "After Effects 3D Bridge"
    bl_idname = "AEBRIDGE_PT_MainPanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "AE Bridge"

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        settings = scene.ae_3d_bridge

        # Selection & Scope Box
        box = layout.box()
        box.label(text="Scene Elements", icon="OUTLINER_OB_CAMERA")
        box.row().prop(settings, "export_scope", expand=True)

        if settings.export_scope == "SELECTED":
            box.prop(settings, "always_include_camera")
        box.prop(settings, "export_meshes_as_solids")
        row = box.row(align=True)
        row.prop(settings, "export_clones", text="Clones")
        sub = row.row(align=True)
        sub.enabled = settings.export_clones
        sub.prop(settings, "clone_limit", text="Max")

        objs = collect_export_objects(scene, context.view_layer, settings)
        cam_cnt = sum(1 for o in objs if o.type == "CAMERA")
        lgt_cnt = sum(1 for o in objs if o.type == "LIGHT")
        null_cnt = sum(1 for o in objs if o.type == "EMPTY")
        solid_cnt = sum(1 for o in objs if o.type == "MESH")
        box.label(
            text=f"Ready: {cam_cnt} Cam, {lgt_cnt} Light, {null_cnt} Null, {solid_cnt} Solid",
            icon="CHECKMARK" if objs else "INFO",
        )
        n_cloners = len(selected_cloners(context.view_layer, settings))
        if n_cloners:
            box.label(text=f"+ clones of {n_cloners} Cloner(s) as nulls", icon="MOD_ARRAY")

        # Composition & Scale Settings
        box = layout.box()
        box.label(text="Composition & Scale", icon="RENDER_RESULT")
        try:
            box.prop(settings, "comp_name", text="Comp", placeholder=scene.name)
        except TypeError:
            box.prop(settings, "comp_name", text="Comp")
        col = box.column(align=True)
        col.prop(settings, "world_scale")
        col.prop(settings, "light_intensity_scale")

        box.prop(settings, "use_scene_range")
        if not settings.use_scene_range:
            row = box.row(align=True)
            row.prop(settings, "custom_frame_start")
            row.prop(settings, "custom_frame_end")
        box.prop(settings, "frame_step")

        # Camera rig, keys and 2D helpers
        box = layout.box()
        box.label(text="Camera Rig & Keyframes", icon="CON_CAMERASOLVER")
        box.prop(settings, "preserve_hierarchy")
        box.prop(settings, "export_lens_shift")
        box.prop(settings, "reduce_keyframes")
        box.prop(settings, "export_screen_nulls")

        # Render passes
        box = layout.box()
        box.label(text="Render Passes", icon="RENDERLAYERS")
        box.prop(settings, "build_pass_comp")
        if settings.build_pass_comp:
            box.row().prop(settings, "pass_source", expand=True)
            if settings.pass_source == "FOLDER":
                box.prop(settings, "passes_dir", text="")
            box.operator("ae_3d_bridge.scan_passes", icon="VIEWZOOM")

        # Output & Auto-Sync
        box = layout.box()
        box.label(text="Output Script (.jsx)", icon="FILE_SCRIPT")
        box.prop(settings, "export_path", text="")
        box.prop(settings, "auto_sync_on_render")

        col = layout.column(align=True)
        col.scale_y = 1.4
        col.operator("ae_3d_bridge.export_jsx", text="Export After Effects (.jsx)", icon="EXPORT")

        if settings.last_exported_path:
            row = layout.row(align=True)
            row.operator("ae_3d_bridge.copy_jsx_path", icon="COPYDOWN")
            row.operator("ae_3d_bridge.open_export_folder", icon="FILE_FOLDER")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

CLASSES = (
    AEBRIDGE_PG_SceneSettings,
    AEBRIDGE_OT_ExportJSX,
    AEBRIDGE_OT_ScanPasses,
    AEBRIDGE_OT_CopyJSXPath,
    AEBRIDGE_OT_OpenExportFolder,
    AEBRIDGE_PT_MainPanel,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.Scene.ae_3d_bridge = PointerProperty(type=AEBRIDGE_PG_SceneSettings)

    if _on_render_complete_auto_sync not in bpy.app.handlers.render_complete:
        bpy.app.handlers.render_complete.append(_on_render_complete_auto_sync)


def unregister():
    if _on_render_complete_auto_sync in bpy.app.handlers.render_complete:
        bpy.app.handlers.render_complete.remove(_on_render_complete_auto_sync)

    if hasattr(bpy.types.Scene, "ae_3d_bridge"):
        del bpy.types.Scene.ae_3d_bridge

    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
