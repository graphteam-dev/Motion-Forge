import json
import os

import blf
import bpy
from bpy.props import (
    BoolProperty,
    BoolVectorProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Menu, Operator, Panel, PropertyGroup
from bpy_extras.io_utils import ExportHelper, ImportHelper
from bpy_extras.view3d_utils import location_3d_to_region_2d
from mathutils import Vector


ADDON_VERSION = (1, 2, 0)

LOOKAT_CONSTRAINT_NAME = "Tag Look-At"
LOOKAT_TARGET_DISTANCE = 5.0

AXIS_VECTORS = {
    "TRACK_X": Vector((1, 0, 0)),
    "TRACK_Y": Vector((0, 1, 0)),
    "TRACK_Z": Vector((0, 0, 1)),
    "TRACK_NEGATIVE_X": Vector((-1, 0, 0)),
    "TRACK_NEGATIVE_Y": Vector((0, -1, 0)),
    "TRACK_NEGATIVE_Z": Vector((0, 0, -1)),
}

# Modifiers the Performance Tag switches off in the viewport (they still render).
HEAVY_MODIFIER_TYPES = {"NODES", "BOOLEAN", "REMESH", "OCEAN"}
SUBDIV_MODIFIER_TYPES = {"SUBSURF", "MULTIRES"}


# ---------------------------------------------------------------------------
# Small Helpers
# ---------------------------------------------------------------------------

def is_editable(obj):
    """Linked (library) objects can't store tag data, so they are skipped."""
    return obj is not None and obj.library is None


def selected_targets(context):
    """Selected objects plus the active one, editable only, in a stable order."""
    targets = list(context.selected_objects)
    active = context.active_object
    if active and active not in targets:
        targets.append(active)
    return [o for o in targets if is_editable(o)]


def get_path(obj, path):
    """Read a dotted property path such as 'cycles.use_motion_blur'. None if missing."""
    value = obj
    for part in path.split("."):
        if not hasattr(value, part):
            return None
        value = getattr(value, part)
    return value


def set_path(obj, path, value):
    *parents, last = path.split(".")
    owner = obj
    for part in parents:
        if not hasattr(owner, part):
            return
        owner = getattr(owner, part)
    if hasattr(owner, last):
        setattr(owner, last, value)


def plain(value):
    """Turn Blender arrays into tuples so values can be compared and copied."""
    if hasattr(value, "__len__") and not isinstance(value, str) and not isinstance(value, bpy.types.ID):
        return tuple(value)
    return value


def values_match(a, b):
    a, b = plain(a), plain(b)
    if isinstance(a, tuple) and isinstance(b, tuple):
        return len(a) == len(b) and all(values_match(x, y) for x, y in zip(a, b))
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) < 1e-4
        except (TypeError, ValueError):
            return False
    return a == b


def to_json_value(value):
    value = plain(value)
    if isinstance(value, bpy.types.ID):
        return {"id": value.name}
    if isinstance(value, tuple):
        return list(value)
    return value


def from_json_value(value, id_collection=None):
    if isinstance(value, dict) and "id" in value:
        return id_collection.get(value["id"]) if id_collection is not None else None
    if isinstance(value, list):
        return tuple(value)
    return value


# Pre-tag state of the object, saved per tag so removing a tag can put it back.

def load_originals(obj):
    try:
        data = json.loads(obj.object_tags.originals or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def save_originals(obj, data):
    obj.object_tags.originals = json.dumps(data)


def get_original(obj, tag_type):
    return load_originals(obj).get(tag_type)


def set_original(obj, tag_type, snapshot):
    data = load_originals(obj)
    if snapshot is None:
        data.pop(tag_type, None)
    else:
        data[tag_type] = snapshot
    save_originals(obj, data)


# ---------------------------------------------------------------------------
# Map Tags: a tag field mirrors one native property
# ---------------------------------------------------------------------------

def make_map_tag(has_field, mapping, defaults, id_collection_name=None):
    """Build apply/capture/check/snapshot/restore/reset for a list of
    (tag field, native property path) pairs."""

    def id_collection():
        return getattr(bpy.data, id_collection_name) if id_collection_name else None

    def apply(obj):
        tags = obj.object_tags
        if not getattr(tags, has_field):
            return
        for field, path in mapping:
            set_path(obj, path, plain(getattr(tags, field)))

    def capture(obj):
        tags = obj.object_tags
        for field, path in mapping:
            value = get_path(obj, path)
            if value is not None or id_collection_name:
                setattr(tags, field, plain(value))

    def check(obj):
        tags = obj.object_tags
        for field, path in mapping:
            native = get_path(obj, path)
            if native is None and not id_collection_name:
                continue  # Property not available (e.g. Cycles disabled).
            if not values_match(getattr(tags, field), native):
                return False
        return True

    def snapshot(obj):
        return {path: to_json_value(get_path(obj, path)) for _, path in mapping}

    def restore(obj, data):
        for path, value in data.items():
            try:
                set_path(obj, path, from_json_value(value, id_collection()))
            except (TypeError, ValueError, AttributeError):
                pass

    def reset(obj):
        for path, value in defaults.items():
            set_path(obj, path, value)

    return {
        "apply": apply, "capture": capture, "check": check,
        "snapshot": snapshot, "restore": restore, "reset": reset,
        "fields": tuple(f for f, _ in mapping),
    }


PROTECTION = make_map_tag(
    "has_protection_tag",
    (
        ("lock_location", "lock_location"),
        ("lock_rotation", "lock_rotation"),
        ("lock_scale", "lock_scale"),
        ("lock_selection", "hide_select"),
    ),
    {
        "lock_location": (False, False, False),
        "lock_rotation": (False, False, False),
        "lock_scale": (False, False, False),
        "hide_select": False,
    },
)


def init_protection(obj):
    tags = obj.object_tags
    tags.lock_location = (True, True, True)
    tags.lock_rotation = (True, True, True)
    tags.lock_scale = (True, True, True)
    tags.lock_selection = obj.hide_select


COMPOSITING = make_map_tag(
    "has_compositing_tag",
    (
        ("seen_by_camera", "visible_camera"),
        ("cast_shadows", "visible_shadow"),
        ("seen_by_diffuse", "visible_diffuse"),
        ("seen_by_glossy", "visible_glossy"),
        ("seen_by_transmission", "visible_transmission"),
        ("seen_by_volume", "visible_volume_scatter"),
        ("is_holdout", "is_holdout"),
        ("is_shadow_catcher", "is_shadow_catcher"),
        ("pass_index", "pass_index"),
    ),
    {
        "visible_camera": True,
        "visible_shadow": True,
        "visible_diffuse": True,
        "visible_glossy": True,
        "visible_transmission": True,
        "visible_volume_scatter": True,
        "is_holdout": False,
        "is_shadow_catcher": False,
        "pass_index": 0,
    },
)

DISPLAY = make_map_tag(
    "has_display_tag",
    (
        ("view_display_type", "display_type"),
        ("view_bounds_type", "display_bounds_type"),
        ("view_show_wire", "show_wire"),
        ("view_show_in_front", "show_in_front"),
        ("view_color", "color"),
    ),
    {
        "display_type": "TEXTURED",
        "display_bounds_type": "BOX",
        "show_wire": False,
        "show_in_front": False,
        "color": (1.0, 1.0, 1.0, 1.0),
    },
)

LIGHTLINK = make_map_tag(
    "has_lightlink_tag",
    (
        ("ll_receivers", "light_linking.receiver_collection"),
        ("ll_blockers", "light_linking.blocker_collection"),
    ),
    {
        "light_linking.receiver_collection": None,
        "light_linking.blocker_collection": None,
    },
    id_collection_name="collections",
)

MOTION = make_map_tag(
    "has_motion_tag",
    (
        ("mb_enabled", "cycles.use_motion_blur"),
        ("mb_deform", "cycles.use_deform_motion"),
        ("mb_steps", "cycles.motion_steps"),
    ),
    {
        "cycles.use_motion_blur": True,
        "cycles.use_deform_motion": True,
        "cycles.motion_steps": 1,
    },
)

RENDERVIS = make_map_tag(
    "has_rendervis_tag",
    (
        ("hide_in_viewport", "hide_viewport"),
        ("hide_in_render", "hide_render"),
    ),
    {"hide_viewport": False, "hide_render": False},
)


# ---------------------------------------------------------------------------
# Look-At Target Tag
# ---------------------------------------------------------------------------

def get_lookat_constraint(obj):
    return obj.constraints.get(LOOKAT_CONSTRAINT_NAME)


def init_lookat(obj):
    tags = obj.object_tags
    tags.lookat_method = "TRACK_TO"
    tags.lookat_influence = 1.0
    if obj.type in {"CAMERA", "LIGHT", "LIGHT_PROBE", "SPEAKER"}:
        # These point down their local -Z axis with +Y as "up".
        tags.track_axis = "TRACK_NEGATIVE_Z"
        tags.up_axis = "UP_Y"
    else:
        tags.track_axis = "TRACK_Y"
        tags.up_axis = "UP_Z"


def apply_lookat(obj):
    tags = obj.object_tags
    if not tags.has_lookat_tag:
        return
    con = get_lookat_constraint(obj)
    if con is not None and con.type != tags.lookat_method:
        obj.constraints.remove(con)
        con = None
    if con is None:
        con = obj.constraints.new(tags.lookat_method)
        con.name = LOOKAT_CONSTRAINT_NAME

    target = tags.lookat_target
    con.target = target if target is not obj else None
    con.track_axis = tags.track_axis
    if con.type == "TRACK_TO":
        con.up_axis = tags.up_axis
    con.influence = tags.lookat_influence


def capture_lookat(obj):
    con = get_lookat_constraint(obj)
    if con is None or con.type not in {"TRACK_TO", "DAMPED_TRACK"}:
        return
    tags = obj.object_tags
    tags.lookat_method = con.type
    tags.track_axis = con.track_axis
    if con.type == "TRACK_TO":
        tags.up_axis = con.up_axis
    tags.lookat_influence = con.influence
    tags.lookat_target = con.target


def check_lookat(obj):
    tags = obj.object_tags
    con = get_lookat_constraint(obj)
    if con is None or con.type != tags.lookat_method:
        return False
    if con.target != tags.lookat_target or con.track_axis != tags.track_axis:
        return False
    if con.type == "TRACK_TO" and con.up_axis != tags.up_axis:
        return False
    return values_match(con.influence, tags.lookat_influence)


def lookat_target_in_use(target, ignore=None):
    """True when anything other than `ignore` still relies on `target`."""
    if target.children:
        return True
    for other in bpy.data.objects:
        if other is ignore or other is target:
            continue
        if other.object_tags.has_lookat_tag and other.object_tags.lookat_target == target:
            return True
        for con in other.constraints:
            if getattr(con, "target", None) == target:
                return True
    return False


def delete_auto_target_if_unused(target, ignore=None):
    if (
        target is not None
        and is_editable(target)
        and target.object_tags.is_auto_target
        and not lookat_target_in_use(target, ignore=ignore)
    ):
        name = target.name
        bpy.data.objects.remove(target)
        return name
    return None


def cleanup_lookat(obj):
    """Remove the constraint, and the auto-created target if nothing else uses it.
    Returns the name of a deleted target, or None."""
    con = get_lookat_constraint(obj)
    if con is not None:
        obj.constraints.remove(con)
    target = obj.object_tags.lookat_target
    obj.object_tags.lookat_target = None
    return delete_auto_target_if_unused(target, ignore=obj)


def aim_point(obj, axis, distance=LOOKAT_TARGET_DISTANCE):
    mat = obj.matrix_world
    direction = mat.to_3x3().normalized() @ AXIS_VECTORS[axis]
    if direction.length == 0:
        direction = Vector((0, 0, -1))
    return mat.translation + direction.normalized() * distance


def link_near(context, new_obj, near_obj=None):
    collection = None
    if near_obj is not None:
        for coll in near_obj.users_collection:
            if coll.library is None:
                collection = coll
                break
    if collection is None:
        collection = context.scene.collection
    collection.objects.link(new_obj)


def create_target_empty(context, name, location, near_obj=None):
    empty = bpy.data.objects.new(name, None)
    empty.empty_display_type = "SPHERE"
    empty.empty_display_size = 0.25
    empty.location = location
    empty.object_tags.is_auto_target = True
    link_near(context, empty, near_obj)
    return empty


def give_new_target(context, obj):
    """Create an empty in front of `obj` (ignoring the constraint) and aim at it."""
    con = get_lookat_constraint(obj)
    if con is not None:
        con.target = None
        context.view_layer.update()
    point = aim_point(obj, obj.object_tags.track_axis)
    empty = create_target_empty(context, f"{obj.name}_Target", point, near_obj=obj)
    obj.object_tags.lookat_target = empty
    return empty


# ---------------------------------------------------------------------------
# Performance Tag
# ---------------------------------------------------------------------------
# The tag remembers each modifier's own viewport state (its "base") in the
# originals snapshot, and derives the viewport state from that base.

def modifier_state(mod):
    levels = mod.levels if mod.type in SUBDIV_MODIFIER_TYPES else None
    return {"show_viewport": mod.show_viewport, "levels": levels}


def snapshot_perf(obj):
    return {"mods": {m.name: modifier_state(m) for m in obj.modifiers}}


def perf_bases(obj):
    data = get_original(obj, "PERF") or {"mods": {}}
    mods = data.setdefault("mods", {})
    changed = False
    for mod in obj.modifiers:
        if mod.name not in mods:
            mods[mod.name] = modifier_state(mod)
            changed = True
    if changed:
        set_original(obj, "PERF", data)
    return mods


def expected_modifier_state(tags, mod, base):
    show = base["show_viewport"]
    if tags.perf_hide_heavy and mod.type in HEAVY_MODIFIER_TYPES:
        show = False
    levels = base.get("levels")
    if levels is not None and tags.perf_limit_subdiv:
        levels = min(levels, tags.perf_subdiv_cap)
    return show, levels


def apply_perf(obj):
    tags = obj.object_tags
    if not tags.has_perf_tag:
        return
    bases = perf_bases(obj)
    for mod in obj.modifiers:
        show, levels = expected_modifier_state(tags, mod, bases[mod.name])
        mod.show_viewport = show
        if levels is not None:
            mod.levels = levels


def check_perf(obj):
    tags = obj.object_tags
    bases = (get_original(obj, "PERF") or {}).get("mods", {})
    for mod in obj.modifiers:
        base = bases.get(mod.name)
        if base is None:
            return False  # A modifier was added after tagging.
        show, levels = expected_modifier_state(tags, mod, base)
        if mod.show_viewport != show or (levels is not None and mod.levels != levels):
            return False
    return True


def capture_perf(obj):
    """Treat the object's current modifier settings as their new base."""
    tags = obj.object_tags
    data = get_original(obj, "PERF") or {"mods": {}}
    mods = data.setdefault("mods", {})
    for mod in obj.modifiers:
        base = mods.get(mod.name) or modifier_state(mod)
        show, levels = expected_modifier_state(tags, mod, base)
        if mod.show_viewport != show:
            if tags.perf_hide_heavy and mod.type in HEAVY_MODIFIER_TYPES and mod.show_viewport:
                tags.perf_hide_heavy = False
            base["show_viewport"] = mod.show_viewport
        if levels is not None and mod.levels != levels:
            base["levels"] = mod.levels
        mods[mod.name] = base
    set_original(obj, "PERF", data)


def restore_perf(obj, data):
    for name, state in data.get("mods", {}).items():
        mod = obj.modifiers.get(name)
        if mod is None:
            continue
        mod.show_viewport = state["show_viewport"]
        if state.get("levels") is not None and mod.type in SUBDIV_MODIFIER_TYPES:
            mod.levels = state["levels"]


def reset_perf(obj):
    for mod in obj.modifiers:
        mod.show_viewport = True


# ---------------------------------------------------------------------------
# Tag Registry
# ---------------------------------------------------------------------------

def no_op(obj, *args):
    return None


def always_in_sync(obj):
    return True


def empty_snapshot(obj):
    return {}


TAG_DEFS = {
    "PROTECTION": {
        "label": "Protection Tag", "short": "Protection", "badge": "Lock", "icon": "LOCKED",
        "has": "has_protection_tag",
        "description": "Lock transforms and viewport selection",
        **PROTECTION, "init": init_protection,
    },
    "COMPOSITING": {
        "label": "Compositing Tag", "short": "Compositing", "badge": "Comp", "icon": "RENDERLAYERS",
        "has": "has_compositing_tag",
        "description": "Control ray visibility and matte passes",
        **COMPOSITING, "init": COMPOSITING["capture"],
    },
    "LOOKAT": {
        "label": "Look-At Tag", "short": "Look-At", "badge": "Aim", "icon": "CON_TRACKTO",
        "has": "has_lookat_tag",
        "description": "Aim the object at a target with a tracking constraint",
        "fields": ("lookat_method", "track_axis", "up_axis", "lookat_influence", "lookat_target"),
        "init": init_lookat, "apply": apply_lookat, "capture": capture_lookat, "check": check_lookat,
        "snapshot": empty_snapshot, "restore": no_op, "reset": no_op, "cleanup": cleanup_lookat,
    },
    "DISPLAY": {
        "label": "Viewport Display Tag", "short": "Display", "badge": "Disp", "icon": "SHADING_WIRE",
        "has": "has_display_tag",
        "description": "Override how the object is drawn in the viewport",
        **DISPLAY, "init": DISPLAY["capture"],
    },
    "LIGHTLINK": {
        "label": "Light Linking Tag", "short": "Light Link", "badge": "Link", "icon": "LIGHT",
        "has": "has_lightlink_tag",
        "description": "Choose which objects this light lights and which block its shadows",
        **LIGHTLINK, "init": LIGHTLINK["capture"],
    },
    "PERF": {
        "label": "Performance Tag", "short": "Performance", "badge": "Perf", "icon": "MODIFIER",
        "has": "has_perf_tag",
        "description": "Turn heavy modifiers off in the viewport only, so they still render",
        "fields": ("perf_hide_heavy", "perf_limit_subdiv", "perf_subdiv_cap"),
        "init": no_op, "apply": apply_perf, "capture": capture_perf, "check": check_perf,
        "snapshot": snapshot_perf, "restore": restore_perf, "reset": reset_perf,
    },
    "MOTION": {
        "label": "Motion Blur Tag", "short": "Motion Blur", "badge": "Blur", "icon": "ONIONSKIN_ON",
        "has": "has_motion_tag",
        "description": "Per-object Cycles motion blur",
        **MOTION, "init": MOTION["capture"],
    },
    "RENDERVIS": {
        "label": "Visibility Tag", "short": "Visibility", "badge": "Vis", "icon": "HIDE_OFF",
        "has": "has_rendervis_tag",
        "description": "Viewport-only guides and render-only proxies",
        **RENDERVIS, "init": RENDERVIS["capture"],
    },
    "NOTE": {
        "label": "Note Tag", "short": "Note", "badge": "Note", "icon": "TEXT",
        "has": "has_note_tag",
        "description": "Leave a note, status and color label for the team",
        "fields": ("note_text", "note_status", "note_color"),
        "init": no_op, "apply": no_op, "capture": no_op, "check": always_in_sync,
        "snapshot": empty_snapshot, "restore": no_op, "reset": no_op,
    },
}

TAG_ITEMS = [(key, d["label"], d["description"]) for key, d in TAG_DEFS.items()]

NOTE_STATUS_ITEMS = [
    ("NONE", "No Status", ""),
    ("WIP", "Work in Progress", ""),
    ("REVIEW", "Needs Review", ""),
    ("APPROVED", "Approved", ""),
    ("FINAL", "Final", "Don't change"),
]
NOTE_STATUS_LABELS = {k: n for k, n, _ in NOTE_STATUS_ITEMS}
NOTE_STATUS_ICONS = {
    "NONE": "BLANK1", "WIP": "TIME", "REVIEW": "VIEWZOOM",
    "APPROVED": "CHECKMARK", "FINAL": "FUND",
}


def has_tag(obj, tag_type):
    return getattr(obj.object_tags, TAG_DEFS[tag_type]["has"])


def tag_in_sync(obj, tag_type):
    return TAG_DEFS[tag_type]["check"](obj)


def object_tag_types(obj):
    return [key for key in TAG_DEFS if has_tag(obj, key)]


def object_in_sync(obj):
    return all(tag_in_sync(obj, key) for key in object_tag_types(obj))


def set_tag(obj, tag_type, **values):
    """Add the tag if needed, write `values`, then push everything onto the object.
    Callbacks stay quiet while the values are written so they land in one go."""
    d = TAG_DEFS[tag_type]
    tags = obj.object_tags
    was_tagged = getattr(tags, d["has"])
    setattr(tags, d["has"], False)
    if not was_tagged:
        set_original(obj, tag_type, d["snapshot"](obj))
        d["init"](obj)
    for field, value in values.items():
        setattr(tags, field, value)
    setattr(tags, d["has"], True)
    d["apply"](obj)


def remove_tag(obj, tag_type, restore=True):
    """Returns the name of a deleted Look-At target, if any."""
    d = TAG_DEFS[tag_type]
    setattr(obj.object_tags, d["has"], False)
    removed = d.get("cleanup", no_op)(obj)
    original = get_original(obj, tag_type)
    if restore and original is not None:
        d["restore"](obj, original)
    else:
        d["reset"](obj)
    set_original(obj, tag_type, None)
    return removed


def read_tag_values(obj, tag_type):
    return {f: plain(getattr(obj.object_tags, f)) for f in TAG_DEFS[tag_type]["fields"]}


def copy_tag(src, dst, tag_type):
    values = read_tag_values(src, tag_type)
    old_target = dst.object_tags.lookat_target if tag_type == "LOOKAT" else None
    set_tag(dst, tag_type, **values)
    if old_target is not None and old_target != dst.object_tags.lookat_target:
        delete_auto_target_if_unused(old_target)


def push_tag(obj, tag_type):
    TAG_DEFS[tag_type]["apply"](obj)


def pull_tag(obj, tag_type):
    d = TAG_DEFS[tag_type]
    setattr(obj.object_tags, d["has"], False)
    d["capture"](obj)
    setattr(obj.object_tags, d["has"], True)
    d["apply"](obj)


def tag_update(tag_type):
    def update(self, context):
        TAG_DEFS[tag_type]["apply"](self.id_data)
    return update


def lookat_target_poll(self, obj):
    return obj is not self.id_data


def redraw_viewports(self=None, context=None):
    wm = bpy.context.window_manager
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


# ---------------------------------------------------------------------------
# Custom Presets (stored as JSON in the extension's user folder)
# ---------------------------------------------------------------------------

_preset_cache = None


def presets_file():
    try:
        folder = bpy.utils.extension_path_user(__package__.rsplit(".modules.", 1)[0], path="object_tags", create=True)
    except Exception:
        folder = bpy.utils.user_resource("CONFIG", path="object_tags", create=True)
    return os.path.join(folder, "presets.json")


def read_preset_file(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    presets = data.get("presets", {}) if isinstance(data, dict) else {}
    return {k: v for k, v in presets.items() if isinstance(k, str) and isinstance(v, dict)}


def load_presets():
    global _preset_cache
    if _preset_cache is None:
        try:
            _preset_cache = read_preset_file(presets_file())
        except (OSError, ValueError):
            _preset_cache = {}
    return _preset_cache


def write_presets(path=None, presets=None):
    data = {"object_tags_presets": 1, "presets": presets if presets is not None else load_presets()}
    with open(path or presets_file(), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def preset_from_object(obj):
    preset = {}
    for key in object_tag_types(obj):
        values = {}
        for field in TAG_DEFS[key]["fields"]:
            if field == "lookat_target":
                continue  # Each object gets its own target when the preset is used.
            values[field] = to_json_value(getattr(obj.object_tags, field))
        preset[key] = values
    return preset


def apply_preset_data(context, obj, preset):
    applied = False
    for key, values in preset.items():
        if key not in TAG_DEFS or not isinstance(values, dict):
            continue
        clean = {}
        for field, value in values.items():
            if field not in TAG_DEFS[key]["fields"] or field == "lookat_target":
                continue
            clean[field] = from_json_value(value, bpy.data.collections)
        try:
            set_tag(obj, key, **clean)
        except (TypeError, ValueError):
            continue  # Value from an incompatible file; skip this tag.
        if key == "LOOKAT" and obj.object_tags.lookat_target is None:
            give_new_target(context, obj)
        applied = True
    return applied


# ---------------------------------------------------------------------------
# Property Groups
# ---------------------------------------------------------------------------

class TAGS_PG_ObjectSettings(PropertyGroup):
    originals: StringProperty(
        name="Original Settings",
        description="The object's settings from before each tag was added (JSON)",
        options={"HIDDEN"},
    )

    # Protection Tag ---------------------------------------------------------
    has_protection_tag: BoolProperty(name="Protection Tag", default=False)
    lock_location: BoolVectorProperty(
        name="Lock Location", subtype="XYZ", size=3,
        default=(True, True, True), update=tag_update("PROTECTION"),
    )
    lock_rotation: BoolVectorProperty(
        name="Lock Rotation", subtype="XYZ", size=3,
        default=(True, True, True), update=tag_update("PROTECTION"),
    )
    lock_scale: BoolVectorProperty(
        name="Lock Scale", subtype="XYZ", size=3,
        default=(True, True, True), update=tag_update("PROTECTION"),
    )
    lock_selection: BoolProperty(
        name="Lock Viewport Selection",
        description="Prevent accidental selection in the 3D Viewport",
        default=False, update=tag_update("PROTECTION"),
    )

    # Compositing Tag --------------------------------------------------------
    has_compositing_tag: BoolProperty(name="Compositing Tag", default=False)
    seen_by_camera: BoolProperty(
        name="Seen by Camera", description="Object is directly visible to camera rays",
        default=True, update=tag_update("COMPOSITING"),
    )
    cast_shadows: BoolProperty(
        name="Cast Shadows", description="Object casts shadows onto other surfaces",
        default=True, update=tag_update("COMPOSITING"),
    )
    seen_by_diffuse: BoolProperty(
        name="Seen by GI / Diffuse",
        description="Object contributes to indirect diffuse bounce lighting",
        default=True, update=tag_update("COMPOSITING"),
    )
    seen_by_glossy: BoolProperty(
        name="Seen by Reflections", description="Object appears in glossy and mirror reflections",
        default=True, update=tag_update("COMPOSITING"),
    )
    seen_by_transmission: BoolProperty(
        name="Seen by Refraction",
        description="Object is visible through refractive/transmissive materials",
        default=True, update=tag_update("COMPOSITING"),
    )
    seen_by_volume: BoolProperty(
        name="Seen by Volume", description="Object interacts with volumetric scattering rays",
        default=True, update=tag_update("COMPOSITING"),
    )
    is_holdout: BoolProperty(
        name="Holdout Matte", description="Render object as a transparent alpha punch-out",
        default=False, update=tag_update("COMPOSITING"),
    )
    is_shadow_catcher: BoolProperty(
        name="Shadow Catcher",
        description="Capture shadows and indirect light for compositing onto backplates",
        default=False, update=tag_update("COMPOSITING"),
    )
    pass_index: IntProperty(
        name="Object Buffer ID", description="Pass index used for Object ID and compositing masks",
        default=0, min=0, max=32767, update=tag_update("COMPOSITING"),
    )

    # Look-At Target Tag -----------------------------------------------------
    has_lookat_tag: BoolProperty(name="Look-At Tag", default=False)
    lookat_target: PointerProperty(
        name="Target", description="Object to aim at",
        type=bpy.types.Object, poll=lookat_target_poll, update=tag_update("LOOKAT"),
    )
    lookat_method: EnumProperty(
        name="Method",
        items=[
            ("TRACK_TO", "Track To", "Aim with a fixed up axis, so the object never rolls (best for cameras)"),
            ("DAMPED_TRACK", "Damped Track", "Shortest rotation towards the target (best for mechanical parts)"),
        ],
        default="TRACK_TO", update=tag_update("LOOKAT"),
    )
    track_axis: EnumProperty(
        name="Aim Axis", description="Local axis that points at the target",
        items=[
            ("TRACK_X", "X", ""), ("TRACK_Y", "Y", ""), ("TRACK_Z", "Z", ""),
            ("TRACK_NEGATIVE_X", "-X", ""), ("TRACK_NEGATIVE_Y", "-Y", ""), ("TRACK_NEGATIVE_Z", "-Z", ""),
        ],
        default="TRACK_NEGATIVE_Z", update=tag_update("LOOKAT"),
    )
    up_axis: EnumProperty(
        name="Up Axis", description="Local axis kept pointing up (Track To only)",
        items=[("UP_X", "X", ""), ("UP_Y", "Y", ""), ("UP_Z", "Z", "")],
        default="UP_Y", update=tag_update("LOOKAT"),
    )
    lookat_influence: FloatProperty(
        name="Influence", min=0.0, max=1.0, default=1.0,
        subtype="FACTOR", update=tag_update("LOOKAT"),
    )
    is_auto_target: BoolProperty(
        name="Auto Target",
        description="This empty was created by a Look-At Tag and is removed with it",
        default=False,
    )

    # Viewport Display Tag ---------------------------------------------------
    has_display_tag: BoolProperty(name="Viewport Display Tag", default=False)
    view_display_type: EnumProperty(
        name="Display As",
        items=[
            ("BOUNDS", "Bounds", "Draw only the bounding shape (fastest)"),
            ("WIRE", "Wire", "Draw as wireframe"),
            ("SOLID", "Solid", "Draw as solid, without textures"),
            ("TEXTURED", "Textured", "Draw normally"),
        ],
        default="TEXTURED", update=tag_update("DISPLAY"),
    )
    view_bounds_type: EnumProperty(
        name="Bounds Shape",
        items=[
            ("BOX", "Box", ""), ("SPHERE", "Sphere", ""), ("CYLINDER", "Cylinder", ""),
            ("CONE", "Cone", ""), ("CAPSULE", "Capsule", ""),
        ],
        default="BOX", update=tag_update("DISPLAY"),
    )
    view_show_wire: BoolProperty(
        name="Wireframe Overlay", description="Draw the wireframe on top of the shading",
        default=False, update=tag_update("DISPLAY"),
    )
    view_show_in_front: BoolProperty(
        name="In Front", description="Draw the object in front of everything else",
        default=False, update=tag_update("DISPLAY"),
    )
    view_color: FloatVectorProperty(
        name="Wire Color",
        description="Object color, used for wireframes when the viewport's wire color is set to Object",
        subtype="COLOR", size=4, min=0.0, max=1.0,
        default=(1.0, 1.0, 1.0, 1.0), update=tag_update("DISPLAY"),
    )

    # Light Linking Tag ------------------------------------------------------
    has_lightlink_tag: BoolProperty(name="Light Linking Tag", default=False)
    ll_receivers: PointerProperty(
        name="Lit Objects",
        description="Collection of objects this light illuminates (empty = everything)",
        type=bpy.types.Collection, update=tag_update("LIGHTLINK"),
    )
    ll_blockers: PointerProperty(
        name="Shadow Blockers",
        description="Collection of objects that cast shadows from this light (empty = everything)",
        type=bpy.types.Collection, update=tag_update("LIGHTLINK"),
    )

    # Performance Tag --------------------------------------------------------
    has_perf_tag: BoolProperty(name="Performance Tag", default=False)
    perf_hide_heavy: BoolProperty(
        name="Hide Heavy Modifiers",
        description="Turn Geometry Nodes, Boolean, Remesh and Ocean modifiers off in the viewport (they still render)",
        default=True, update=tag_update("PERF"),
    )
    perf_limit_subdiv: BoolProperty(
        name="Limit Subdivision",
        description="Cap Subdivision Surface and Multires viewport levels",
        default=True, update=tag_update("PERF"),
    )
    perf_subdiv_cap: IntProperty(
        name="Max Viewport Levels", min=0, max=6, default=1, update=tag_update("PERF"),
    )

    # Motion Blur Tag --------------------------------------------------------
    has_motion_tag: BoolProperty(name="Motion Blur Tag", default=False)
    mb_enabled: BoolProperty(
        name="Motion Blur", description="Blur this object when the render uses motion blur (Cycles)",
        default=True, update=tag_update("MOTION"),
    )
    mb_deform: BoolProperty(
        name="Deformation Blur", description="Also blur shape changes, e.g. from armatures (Cycles)",
        default=True, update=tag_update("MOTION"),
    )
    mb_steps: IntProperty(
        name="Steps", description="Motion samples; raise for fast curved motion (Cycles)",
        min=1, max=7, default=1, update=tag_update("MOTION"),
    )

    # Visibility Tag ---------------------------------------------------------
    has_rendervis_tag: BoolProperty(name="Visibility Tag", default=False)
    hide_in_viewport: BoolProperty(
        name="Hide in Viewport", description="Disable the object in all viewports",
        default=False, update=tag_update("RENDERVIS"),
    )
    hide_in_render: BoolProperty(
        name="Hide in Render", description="Leave the object out of renders",
        default=False, update=tag_update("RENDERVIS"),
    )

    # Note Tag ---------------------------------------------------------------
    has_note_tag: BoolProperty(name="Note Tag", default=False)
    note_text: StringProperty(name="Note", description="Note for anyone working on this object")
    note_status: EnumProperty(name="Status", items=NOTE_STATUS_ITEMS, default="NONE")
    note_color: FloatVectorProperty(
        name="Label Color", subtype="COLOR", size=3, min=0.0, max=1.0,
        default=(1.0, 0.75, 0.2), update=redraw_viewports,
    )


FILTER_ITEMS = [("ALL", "All Tags", "")] + [(k, d["short"], "") for k, d in TAG_DEFS.items()] + [
    ("DRIFT", "Out of Sync", "Objects whose settings no longer match their tags"),
]


class TAGS_PG_SceneSettings(PropertyGroup):
    filter_text: StringProperty(name="Search", description="Only list objects whose name contains this")
    filter_tag: EnumProperty(name="Filter", items=FILTER_ITEMS, default="ALL")
    show_badges: BoolProperty(
        name="Viewport Badges", description="Show tag labels above tagged objects in the 3D Viewport",
        default=True, update=redraw_viewports,
    )


# ---------------------------------------------------------------------------
# Tag Operators
# ---------------------------------------------------------------------------

class TAGS_OT_AddTag(Operator):
    bl_idname = "object_tags.add_tag"
    bl_label = "Add Tag"
    bl_description = "Attach a tag to all selected objects"
    bl_options = {"REGISTER", "UNDO"}

    tag_type: EnumProperty(items=TAG_ITEMS)
    shared_target: BoolProperty(
        name="One Shared Target",
        description="Look-At Tag: aim all selected objects at one new empty instead of one each",
        default=False,
    )

    @classmethod
    def poll(cls, context):
        return bool(context.selected_objects) or (context.active_object is not None)

    @classmethod
    def description(cls, context, properties):
        return f"Add a {TAG_DEFS[properties.tag_type]['label']} to all selected objects: " \
               f"{TAG_DEFS[properties.tag_type]['description'].lower()}"

    def draw(self, context):
        if self.tag_type == "LOOKAT":
            self.layout.prop(self, "shared_target")

    def execute(self, context):
        targets = [o for o in selected_targets(context) if not has_tag(o, self.tag_type)]

        if self.tag_type == "LOOKAT":
            self.add_lookat(context, targets)
        else:
            for obj in targets:
                set_tag(obj, self.tag_type)

        self.report({"INFO"}, f"Added {TAG_DEFS[self.tag_type]['label']} to {len(targets)} object(s)")
        return {"FINISHED"}

    def add_lookat(self, context, targets):
        for obj in targets:
            obj.object_tags.has_lookat_tag = False
            init_lookat(obj)

        if self.shared_target and len(targets) > 1:
            points = [aim_point(o, o.object_tags.track_axis) for o in targets]
            centre = sum(points, Vector()) / len(points)
            empty = create_target_empty(context, "LookAt_Target", centre, near_obj=targets[0])
            for obj in targets:
                set_tag(obj, "LOOKAT", lookat_target=empty)
            return

        for obj in targets:
            point = aim_point(obj, obj.object_tags.track_axis)
            empty = create_target_empty(context, f"{obj.name}_Target", point, near_obj=obj)
            set_tag(obj, "LOOKAT", lookat_target=empty)


class TAGS_OT_RemoveTag(Operator):
    bl_idname = "object_tags.remove_tag"
    bl_label = "Remove Tag"
    bl_description = "Remove this tag from all selected objects"
    bl_options = {"REGISTER", "UNDO"}

    tag_type: EnumProperty(items=TAG_ITEMS)
    restore: BoolProperty(
        name="Restore Original Settings",
        description="Put back the settings the objects had before they were tagged "
                    "(off: reset to Blender's defaults)",
        default=True,
    )

    @classmethod
    def poll(cls, context):
        return bool(selected_targets(context))

    def execute(self, context):
        d = TAG_DEFS[self.tag_type]
        removed_targets = []
        count = 0
        for obj in selected_targets(context):
            if not has_tag(obj, self.tag_type):
                continue
            removed = remove_tag(obj, self.tag_type, restore=self.restore)
            if removed:
                removed_targets.append(removed)
            count += 1

        msg = f"Removed {d['label']} from {count} object(s)"
        if removed_targets:
            msg += f" and deleted {len(removed_targets)} unused target empty(s)"
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class TAGS_OT_ResolveDrift(Operator):
    bl_idname = "object_tags.resolve_drift"
    bl_label = "Resolve Out-of-Sync Tag"
    bl_options = {"REGISTER", "UNDO"}

    tag_type: EnumProperty(items=[("ALL", "All", "")] + TAG_ITEMS)
    mode: EnumProperty(
        items=[
            ("PUSH", "Use Tag", "Put the tag's settings back onto the object"),
            ("PULL", "Keep Object", "Update the tag to match the object's current settings"),
        ]
    )

    @classmethod
    def description(cls, context, properties):
        if properties.mode == "PUSH":
            return "Put the tag's settings back onto the object"
        return "Keep the object's current settings and update the tag to match"

    @classmethod
    def poll(cls, context):
        return bool(selected_targets(context))

    def execute(self, context):
        fn = push_tag if self.mode == "PUSH" else pull_tag
        count = 0
        for obj in selected_targets(context):
            keys = object_tag_types(obj) if self.tag_type == "ALL" else [self.tag_type]
            for key in keys:
                if has_tag(obj, key) and not tag_in_sync(obj, key):
                    fn(obj, key)
                    count += 1
        self.report({"INFO"}, f"Resolved {count} out-of-sync tag(s)")
        return {"FINISHED"}


class TAGS_OT_SetProtectionPreset(Operator):
    bl_idname = "object_tags.set_protection_preset"
    bl_label = "Protection Preset"
    bl_description = "Lock or unlock all transform channels on the active object"
    bl_options = {"REGISTER", "UNDO"}

    lock_all: BoolProperty(default=True)

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return is_editable(obj) and obj.object_tags.has_protection_tag

    def execute(self, context):
        state = (self.lock_all,) * 3
        set_tag(context.active_object, "PROTECTION",
                lock_location=state, lock_rotation=state, lock_scale=state)
        return {"FINISHED"}


class TAGS_OT_CopyTagsToSelected(Operator):
    bl_idname = "object_tags.copy_tags_to_selected"
    bl_label = "Sync Tag to Selected"
    bl_description = "Copy the active object's tag settings onto all other selected objects"
    bl_options = {"REGISTER", "UNDO"}

    tag_type: EnumProperty(items=TAG_ITEMS)

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and len(context.selected_objects) > 1

    def execute(self, context):
        src = context.active_object
        if not has_tag(src, self.tag_type):
            return {"CANCELLED"}

        count = 0
        for dst in context.selected_objects:
            if dst == src or not is_editable(dst):
                continue
            # An object can't aim at itself.
            if self.tag_type == "LOOKAT" and dst == src.object_tags.lookat_target:
                continue
            copy_tag(src, dst, self.tag_type)
            count += 1

        self.report({"INFO"}, f"Synced {TAG_DEFS[self.tag_type]['label']} to {count} selected object(s)")
        return {"FINISHED"}


class TAGS_OT_SyncFromObject(Operator):
    bl_idname = "object_tags.sync_from_object"
    bl_label = "Read from Object"
    bl_description = "Update all of the active object's tags from its current settings"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return is_editable(context.active_object)

    def execute(self, context):
        obj = context.active_object
        for key in object_tag_types(obj):
            pull_tag(obj, key)
        return {"FINISHED"}


class TAGS_OT_SelectByTag(Operator):
    bl_idname = "object_tags.select_by_tag"
    bl_label = "Select by Tag"
    bl_description = "Select every object in the view layer that has this tag"
    bl_options = {"REGISTER", "UNDO"}

    tag_type: EnumProperty(items=FILTER_ITEMS)
    extend: BoolProperty(name="Extend", description="Add to the current selection", default=False)

    def execute(self, context):
        view_layer = context.view_layer
        if not self.extend:
            for obj in view_layer.objects:
                if obj.select_get():
                    obj.select_set(False)

        selected = 0
        locked = 0
        first = None
        for obj in view_layer.objects:
            if not matches_filter(obj, self.tag_type):
                continue
            if obj.hide_select or not obj.visible_get(view_layer=view_layer):
                locked += 1
                continue
            obj.select_set(True)
            first = first or obj
            selected += 1

        active = view_layer.objects.active
        if first and (active is None or not active.select_get()):
            view_layer.objects.active = first

        msg = f"Selected {selected} object(s)"
        if locked:
            msg += f", {locked} hidden or selection-locked"
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class TAGS_OT_UnlockAllSelection(Operator):
    bl_idname = "object_tags.unlock_all_selection"
    bl_label = "Unlock Viewport Selection (Scene)"
    bl_description = "Re-enable viewport selection for all objects with a Protection Tag in this scene"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        unlocked = 0
        for obj in context.scene.objects:
            if not is_editable(obj):
                continue
            if obj.object_tags.has_protection_tag and obj.object_tags.lock_selection:
                obj.object_tags.lock_selection = False
                obj.hide_select = False
                unlocked += 1
        self.report({"INFO"}, f"Unlocked viewport selection on {unlocked} object(s)")
        return {"FINISHED"}


class TAGS_OT_SelectTaggedObject(Operator):
    bl_idname = "object_tags.select_tagged_object"
    bl_label = "Select Object"
    bl_description = "Select and make this tagged object active in the viewport"
    bl_options = {"REGISTER", "UNDO"}

    object_name: StringProperty()

    def execute(self, context):
        obj = context.scene.objects.get(self.object_name)
        view_layer = context.view_layer
        if not obj or view_layer.objects.get(obj.name) is None:
            self.report({"WARNING"}, f"'{self.object_name}' is not in the current view layer")
            return {"CANCELLED"}

        if obj.hide_select and is_editable(obj):
            obj.hide_select = False
            if obj.object_tags.has_protection_tag:
                obj.object_tags.lock_selection = False
            self.report({"INFO"}, f"Viewport selection unlocked on '{obj.name}'")

        # Works in any mode, unlike bpy.ops.object.select_all.
        for other in view_layer.objects:
            if other.select_get():
                other.select_set(False)
        if obj.visible_get(view_layer=view_layer):
            obj.select_set(True)
        view_layer.objects.active = obj
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Look-At Operators
# ---------------------------------------------------------------------------

class TAGS_OT_CreateLookAtTarget(Operator):
    bl_idname = "object_tags.create_lookat_target"
    bl_label = "New Target Empty"
    bl_description = "Create an empty in front of the object and aim at it"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return is_editable(obj) and obj.object_tags.has_lookat_tag

    def execute(self, context):
        give_new_target(context, context.active_object)
        return {"FINISHED"}


class TAGS_OT_SelectLookAtTarget(Operator):
    bl_idname = "object_tags.select_lookat_target"
    bl_label = "Select Target"
    bl_description = "Select the Look-At target so it can be moved"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.object_tags.lookat_target is not None

    def execute(self, context):
        target = context.active_object.object_tags.lookat_target
        return bpy.ops.object_tags.select_tagged_object(object_name=target.name)


# ---------------------------------------------------------------------------
# Display Operators
# ---------------------------------------------------------------------------

class TAGS_OT_UseObjectWireColor(Operator):
    bl_idname = "object_tags.use_object_wire_color"
    bl_label = "Show Object Wire Colors"
    bl_description = "Set this viewport's wireframe color to Object, so tag wire colors show"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        space = context.space_data
        return space is not None and space.type == "VIEW_3D"

    def execute(self, context):
        context.space_data.shading.wireframe_color_type = "OBJECT"
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Light Linking Operators
# ---------------------------------------------------------------------------

LL_ROLE_ITEMS = [
    ("RECEIVERS", "Lit Objects", "Objects the light illuminates"),
    ("BLOCKERS", "Shadow Blockers", "Objects that cast shadows from the light"),
]


def ll_collection(obj, role, create=False):
    tags = obj.object_tags
    field = "ll_receivers" if role == "RECEIVERS" else "ll_blockers"
    coll = getattr(tags, field)
    if coll is None and create:
        suffix = "Light Linking" if role == "RECEIVERS" else "Shadow Linking"
        coll = bpy.data.collections.new(f"{obj.name} {suffix}")
        setattr(tags, field, coll)
    return coll


def ll_members(coll):
    """(object, link-state holder) pairs; both lists share the same order."""
    return list(zip(coll.objects, coll.collection_objects))


class TAGS_OT_LightLinkAdd(Operator):
    bl_idname = "object_tags.light_link_add"
    bl_label = "Link Selected"
    bl_description = "Add the other selected objects to this light's linking collection"
    bl_options = {"REGISTER", "UNDO"}

    role: EnumProperty(items=LL_ROLE_ITEMS)
    state: EnumProperty(
        name="State",
        items=[
            ("INCLUDE", "Include", "Only linked objects are affected"),
            ("EXCLUDE", "Exclude", "Everything except these objects is affected"),
        ],
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return is_editable(obj) and obj.object_tags.has_lightlink_tag and len(context.selected_objects) > 1

    def execute(self, context):
        light = context.active_object
        coll = ll_collection(light, self.role, create=True)
        if coll.library is not None:
            self.report({"WARNING"}, "The linking collection is linked from another file")
            return {"CANCELLED"}
        count = 0
        for obj in context.selected_objects:
            if obj == light:
                continue
            if obj.name not in coll.objects:
                coll.objects.link(obj)
            count += 1
        for member, holder in ll_members(coll):
            if member in context.selected_objects and member != light:
                holder.light_linking.link_state = self.state
        self.report({"INFO"}, f"Linked {count} object(s) to '{coll.name}'")
        return {"FINISHED"}


class TAGS_OT_LightLinkRemove(Operator):
    bl_idname = "object_tags.light_link_remove"
    bl_label = "Unlink Selected"
    bl_description = "Remove the other selected objects from this light's linking collection"
    bl_options = {"REGISTER", "UNDO"}

    role: EnumProperty(items=LL_ROLE_ITEMS)
    object_name: StringProperty(description="Unlink only this object (empty = all selected)")

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return is_editable(obj) and obj.object_tags.has_lightlink_tag

    def execute(self, context):
        light = context.active_object
        coll = ll_collection(light, self.role)
        if coll is None or coll.library is not None:
            return {"CANCELLED"}
        if self.object_name:
            names = {self.object_name}
        else:
            names = {o.name for o in context.selected_objects if o != light}
        count = 0
        for name in names:
            obj = coll.objects.get(name)
            if obj is not None:
                coll.objects.unlink(obj)
                count += 1
        self.report({"INFO"}, f"Unlinked {count} object(s) from '{coll.name}'")
        return {"FINISHED"}


class TAGS_OT_LightLinkSelect(Operator):
    bl_idname = "object_tags.light_link_select"
    bl_label = "Select Linked"
    bl_description = "Select the objects in this light's linking collection"
    bl_options = {"REGISTER", "UNDO"}

    role: EnumProperty(items=LL_ROLE_ITEMS)

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.object_tags.has_lightlink_tag

    def execute(self, context):
        coll = ll_collection(context.active_object, self.role)
        if coll is None:
            return {"CANCELLED"}
        view_layer = context.view_layer
        for obj in view_layer.objects:
            if obj.select_get():
                obj.select_set(False)
        for obj in coll.objects:
            if view_layer.objects.get(obj.name) and obj.visible_get(view_layer=view_layer) and not obj.hide_select:
                obj.select_set(True)
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Visibility Operators
# ---------------------------------------------------------------------------

class TAGS_OT_VisibilityMode(Operator):
    bl_idname = "object_tags.visibility_mode"
    bl_label = "Visibility Mode"
    bl_description = "Set where the active object shows up"
    bl_options = {"REGISTER", "UNDO"}

    mode: EnumProperty(
        items=[
            ("BOTH", "Everywhere", "Visible in the viewport and in renders"),
            ("GUIDE", "Viewport Only", "A guide: visible while working, left out of renders"),
            ("RENDER", "Render Only", "A render proxy: hidden in the viewport, still rendered"),
        ]
    )

    @classmethod
    def description(cls, context, properties):
        return {
            "BOTH": "Visible in the viewport and in renders",
            "GUIDE": "A guide: visible while working, left out of renders",
            "RENDER": "A render proxy: hidden in the viewport, still rendered",
        }[properties.mode]

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return is_editable(obj) and obj.object_tags.has_rendervis_tag

    def execute(self, context):
        hide_view, hide_render = {
            "BOTH": (False, False), "GUIDE": (False, True), "RENDER": (True, False),
        }[self.mode]
        set_tag(context.active_object, "RENDERVIS", hide_in_viewport=hide_view, hide_in_render=hide_render)
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Studio Presets
# ---------------------------------------------------------------------------

PRESET_ITEMS = [
    ("HERO_CAMERA_LOCK", "Hero Camera Lock",
     "Cameras only: lock every transform channel so the shot can't drift"),
    ("GI_BOUNCE_CARD", "Invisible GI Bounce Card",
     "Hidden from camera and shadows, still bounces light and shows in reflections; drawn as wire"),
    ("SHADOW_CATCHER_FLOOR", "Shadow Catcher Floor",
     "Catches shadows for backplate compositing, casts none, locked and unselectable"),
]
PRESET_LABELS = {key: name for key, name, _ in PRESET_ITEMS}


class TAGS_OT_ApplyStudioPreset(Operator):
    bl_idname = "object_tags.apply_studio_preset"
    bl_label = "Apply Studio Preset"
    bl_description = "Set up the selected objects from a studio template"
    bl_options = {"REGISTER", "UNDO"}

    preset: EnumProperty(name="Preset", items=PRESET_ITEMS)

    @classmethod
    def description(cls, context, properties):
        return next(desc for key, _, desc in PRESET_ITEMS if key == properties.preset)

    @classmethod
    def poll(cls, context):
        return bool(selected_targets(context))

    def execute(self, context):
        targets = selected_targets(context)
        all_locked = (True, True, True)
        applied = 0
        skipped = 0

        for obj in targets:
            if self.preset == "HERO_CAMERA_LOCK":
                if obj.type != "CAMERA":
                    skipped += 1
                    continue
                set_tag(obj, "PROTECTION", lock_location=all_locked, lock_rotation=all_locked,
                        lock_scale=all_locked, lock_selection=False)

            elif self.preset == "GI_BOUNCE_CARD":
                set_tag(obj, "COMPOSITING", seen_by_camera=False, cast_shadows=False,
                        seen_by_diffuse=True, seen_by_glossy=True, seen_by_transmission=True,
                        seen_by_volume=False, is_holdout=False, is_shadow_catcher=False)
                set_tag(obj, "DISPLAY", view_display_type="WIRE")

            elif self.preset == "SHADOW_CATCHER_FLOOR":
                set_tag(obj, "COMPOSITING", seen_by_camera=True, cast_shadows=False,
                        seen_by_diffuse=True, seen_by_glossy=True, seen_by_transmission=True,
                        seen_by_volume=True, is_holdout=False, is_shadow_catcher=True)
                set_tag(obj, "PROTECTION", lock_location=all_locked, lock_rotation=all_locked,
                        lock_scale=all_locked, lock_selection=True)
            applied += 1

        msg = f"Applied '{PRESET_LABELS[self.preset]}' to {applied} object(s)"
        if skipped:
            msg += f", skipped {skipped} non-camera object(s)"
        self.report({"WARNING"} if skipped and not applied else {"INFO"}, msg)
        return {"FINISHED"} if applied else {"CANCELLED"}


class TAGS_OT_ApplyCustomPreset(Operator):
    bl_idname = "object_tags.apply_custom_preset"
    bl_label = "Apply Preset"
    bl_description = "Apply this saved preset's tags to all selected objects"
    bl_options = {"REGISTER", "UNDO"}

    name: StringProperty()

    @classmethod
    def poll(cls, context):
        return bool(selected_targets(context))

    def execute(self, context):
        preset = load_presets().get(self.name)
        if preset is None:
            self.report({"WARNING"}, f"Preset '{self.name}' not found")
            return {"CANCELLED"}
        count = sum(1 for obj in selected_targets(context) if apply_preset_data(context, obj, preset))
        self.report({"INFO"}, f"Applied '{self.name}' to {count} object(s)")
        return {"FINISHED"}


class TAGS_OT_SaveCustomPreset(Operator):
    bl_idname = "object_tags.save_custom_preset"
    bl_label = "Save Tags as Preset"
    bl_description = "Save the active object's tags as a reusable preset"
    bl_options = {"REGISTER"}

    name: StringProperty(name="Preset Name", default="My Preset")

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and bool(object_tag_types(obj))

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        name = self.name.strip()
        if not name:
            self.report({"WARNING"}, "Give the preset a name")
            return {"CANCELLED"}
        presets = load_presets()
        replaced = name in presets
        presets[name] = preset_from_object(context.active_object)
        try:
            write_presets()
        except OSError as err:
            self.report({"ERROR"}, f"Couldn't save presets: {err}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"{'Updated' if replaced else 'Saved'} preset '{name}'")
        return {"FINISHED"}


class TAGS_OT_DeleteCustomPreset(Operator):
    bl_idname = "object_tags.delete_custom_preset"
    bl_label = "Delete Preset"
    bl_description = "Delete this saved preset"
    bl_options = {"REGISTER"}

    name: StringProperty()

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        presets = load_presets()
        if presets.pop(self.name, None) is None:
            return {"CANCELLED"}
        try:
            write_presets()
        except OSError as err:
            self.report({"ERROR"}, f"Couldn't save presets: {err}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Deleted preset '{self.name}'")
        return {"FINISHED"}


class TAGS_OT_ExportPresets(Operator, ExportHelper):
    bl_idname = "object_tags.export_presets"
    bl_label = "Export Presets"
    bl_description = "Save all custom presets to a file to share with your team"

    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        return bool(load_presets())

    def execute(self, context):
        try:
            write_presets(self.filepath)
        except OSError as err:
            self.report({"ERROR"}, f"Couldn't write file: {err}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Exported {len(load_presets())} preset(s)")
        return {"FINISHED"}


class TAGS_OT_ImportPresets(Operator, ImportHelper):
    bl_idname = "object_tags.import_presets"
    bl_label = "Import Presets"
    bl_description = "Load presets from a file; presets with the same name are replaced"

    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    def execute(self, context):
        try:
            incoming = read_preset_file(self.filepath)
        except (OSError, ValueError) as err:
            self.report({"ERROR"}, f"Couldn't read presets: {err}")
            return {"CANCELLED"}
        if not incoming:
            self.report({"WARNING"}, "No presets found in that file")
            return {"CANCELLED"}
        presets = load_presets()
        presets.update(incoming)
        try:
            write_presets()
        except OSError as err:
            self.report({"ERROR"}, f"Couldn't save presets: {err}")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Imported {len(incoming)} preset(s)")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Menus
# ---------------------------------------------------------------------------

class TAGS_MT_add_tag(Menu):
    bl_label = "Add Tag"
    bl_idname = "TAGS_MT_add_tag"

    def draw(self, context):
        for key, d in TAG_DEFS.items():
            self.layout.operator("object_tags.add_tag", text=d["label"], icon=d["icon"]).tag_type = key


class TAGS_MT_remove_tag(Menu):
    bl_label = "Remove Tag"
    bl_idname = "TAGS_MT_remove_tag"

    def draw(self, context):
        for key, d in TAG_DEFS.items():
            self.layout.operator("object_tags.remove_tag", text=d["label"], icon=d["icon"]).tag_type = key


class TAGS_MT_select_by_tag(Menu):
    bl_label = "Select by Tag"
    bl_idname = "TAGS_MT_select_by_tag"

    def draw(self, context):
        for key, label, _ in FILTER_ITEMS:
            icon = TAG_DEFS[key]["icon"] if key in TAG_DEFS else ("ERROR" if key == "DRIFT" else "RESTRICT_SELECT_OFF")
            self.layout.operator("object_tags.select_by_tag", text=label, icon=icon).tag_type = key


class TAGS_MT_delete_preset(Menu):
    bl_label = "Delete Preset"
    bl_idname = "TAGS_MT_delete_preset"

    def draw(self, context):
        presets = load_presets()
        if not presets:
            self.layout.label(text="No custom presets")
        for name in sorted(presets):
            self.layout.operator("object_tags.delete_custom_preset", text=name, icon="X").name = name


class TAGS_MT_presets(Menu):
    bl_label = "Studio Presets"
    bl_idname = "TAGS_MT_presets"

    def draw(self, context):
        layout = self.layout
        for key, label, _ in PRESET_ITEMS:
            layout.operator("object_tags.apply_studio_preset", text=label, icon="PRESET").preset = key

        presets = load_presets()
        if presets:
            layout.separator()
            for name in sorted(presets):
                layout.operator("object_tags.apply_custom_preset", text=name, icon="BOOKMARKS").name = name

        layout.separator()
        layout.operator("object_tags.save_custom_preset", icon="ADD")
        layout.operator("object_tags.import_presets", icon="IMPORT")
        layout.operator("object_tags.export_presets", icon="EXPORT")
        layout.menu("TAGS_MT_delete_preset", icon="TRASH")


class TAGS_MT_context(Menu):
    bl_label = "Object Tags"
    bl_idname = "TAGS_MT_context"

    def draw(self, context):
        layout = self.layout
        layout.menu("TAGS_MT_add_tag", icon="ADD")
        layout.menu("TAGS_MT_presets", icon="PRESET")
        layout.menu("TAGS_MT_select_by_tag", icon="RESTRICT_SELECT_OFF")
        layout.separator()
        op = layout.operator("object_tags.resolve_drift", text="Re-apply Tags", icon="FILE_REFRESH")
        op.tag_type, op.mode = "ALL", "PUSH"
        layout.menu("TAGS_MT_remove_tag", icon="TRASH")


class TAGS_MT_pie(Menu):
    bl_label = "Object Tags"
    bl_idname = "TAGS_MT_pie"

    def draw(self, context):
        pie = self.layout.menu_pie()
        # Pie order: left, right, bottom, top, top-left, top-right, bottom-left, bottom-right.
        for key in ("PROTECTION", "COMPOSITING"):
            pie.operator("object_tags.add_tag", text=TAG_DEFS[key]["short"], icon=TAG_DEFS[key]["icon"]).tag_type = key
        pie.menu("TAGS_MT_presets", icon="PRESET")
        pie.menu("TAGS_MT_add_tag", text="All Tags", icon="ADD")
        for key in ("LOOKAT", "DISPLAY", "NOTE"):
            pie.operator("object_tags.add_tag", text=TAG_DEFS[key]["short"], icon=TAG_DEFS[key]["icon"]).tag_type = key
        pie.menu("TAGS_MT_select_by_tag", icon="RESTRICT_SELECT_OFF")


def draw_context_menu(self, context):
    self.layout.separator()
    self.layout.menu("TAGS_MT_context", icon="BOOKMARKS")


# ---------------------------------------------------------------------------
# UI Panels
# ---------------------------------------------------------------------------

def draw_drift_box(layout, obj, tag_type):
    if tag_in_sync(obj, tag_type):
        return
    box = layout.box()
    box.label(text="Object settings changed outside the tag", icon="ERROR")
    row = box.row(align=True)
    op = row.operator("object_tags.resolve_drift", text="Use Tag", icon="IMPORT")
    op.tag_type, op.mode = tag_type, "PUSH"
    op = row.operator("object_tags.resolve_drift", text="Keep Object", icon="EXPORT")
    op.tag_type, op.mode = tag_type, "PULL"


def draw_tag_footer(layout, tag_type):
    row = layout.row(align=True)
    op = row.operator("object_tags.copy_tags_to_selected", text="Apply to Selected", icon="DUPLICATE")
    op.tag_type = tag_type
    op = row.operator("object_tags.remove_tag", text="", icon="TRASH")
    op.tag_type = tag_type


class TagSubPanel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Tags"
    bl_parent_id = "TAGS_PT_MainPanel"
    tag_type = ""

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and has_tag(obj, cls.tag_type)

    def draw_header(self, context):
        obj = context.active_object
        icon = TAG_DEFS[self.tag_type]["icon"] if tag_in_sync(obj, self.tag_type) else "ERROR"
        self.layout.label(text="", icon=icon)

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        layout.enabled = is_editable(obj)
        draw_drift_box(layout, obj, self.tag_type)
        self.draw_tag(context, layout, obj, obj.object_tags)
        draw_tag_footer(layout, self.tag_type)

    def draw_tag(self, context, layout, obj, tags):
        pass


class TAGS_PT_MainPanel(Panel):
    bl_label = "Object Tags"
    bl_idname = "TAGS_PT_MainPanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Tags"

    def draw(self, context):
        layout = self.layout
        obj = context.active_object

        if not obj:
            box = layout.box()
            box.label(text="Select an object to assign tags.", icon="INFO")
            return

        row = layout.row(align=True)
        row.label(text=obj.name, icon="OBJECT_DATA")
        row.operator("object_tags.sync_from_object", text="", icon="FILE_REFRESH")

        if not is_editable(obj):
            layout.label(text="Linked object: tags can't be edited.", icon="LIBRARY_DATA_DIRECT")
            return

        grid = layout.grid_flow(row_major=True, columns=2, even_columns=True, align=True)
        for key, d in TAG_DEFS.items():
            cell = grid.row(align=True)
            cell.enabled = not has_tag(obj, key)
            op = cell.operator("object_tags.add_tag", text=f"+ {d['short']}", icon=d["icon"])
            op.tag_type = key

        layout.menu("TAGS_MT_presets", text="Studio Presets", icon="PRESET")


class TAGS_PT_ProtectionTag(TagSubPanel, Panel):
    bl_label = "Protection Tag"
    bl_idname = "TAGS_PT_ProtectionTag"
    tag_type = "PROTECTION"

    def draw_tag(self, context, layout, obj, tags):
        row = layout.row(align=True)
        op = row.operator("object_tags.set_protection_preset", text="Lock All", icon="LOCKED")
        op.lock_all = True
        op = row.operator("object_tags.set_protection_preset", text="Unlock All", icon="UNLOCKED")
        op.lock_all = False

        box = layout.box()
        col = box.column(align=True)
        for label, prop in (("Position:", "lock_location"), ("Rotation:", "lock_rotation"), ("Scale:", "lock_scale")):
            row = col.row(align=True)
            row.label(text=label)
            row.prop(tags, prop, text="", toggle=True)

        layout.prop(tags, "lock_selection", icon="RESTRICT_SELECT_ON")


class TAGS_PT_CompositingTag(TagSubPanel, Panel):
    bl_label = "Compositing Tag"
    bl_idname = "TAGS_PT_CompositingTag"
    tag_type = "COMPOSITING"

    def draw_tag(self, context, layout, obj, tags):
        box = layout.box()
        box.label(text="Ray Visibility", icon="LIGHT_SUN")
        grid = box.grid_flow(row_major=True, columns=2, even_columns=True, align=True)
        for prop in ("seen_by_camera", "cast_shadows", "seen_by_diffuse",
                     "seen_by_glossy", "seen_by_transmission", "seen_by_volume"):
            grid.prop(tags, prop)

        box = layout.box()
        box.label(text="Matte & Object Buffer", icon="IMAGE_ALPHA")
        row = box.row(align=True)
        row.prop(tags, "is_holdout", toggle=True)
        row.prop(tags, "is_shadow_catcher", toggle=True)
        box.prop(tags, "pass_index")


class TAGS_PT_LookAtTag(TagSubPanel, Panel):
    bl_label = "Look-At Tag"
    bl_idname = "TAGS_PT_LookAtTag"
    tag_type = "LOOKAT"

    def draw_tag(self, context, layout, obj, tags):
        row = layout.row(align=True)
        row.prop(tags, "lookat_target", text="")
        if tags.lookat_target is None:
            row.operator("object_tags.create_lookat_target", text="", icon="EMPTY_AXIS")
        else:
            row.operator("object_tags.select_lookat_target", text="", icon="RESTRICT_SELECT_OFF")

        layout.row().prop(tags, "lookat_method", expand=True)

        col = layout.column(align=True)
        col.label(text="Aim Axis:")
        col.row(align=True).prop(tags, "track_axis", expand=True)
        if tags.lookat_method == "TRACK_TO":
            col.label(text="Up Axis:")
            col.row(align=True).prop(tags, "up_axis", expand=True)
            if tags.track_axis[-1] == tags.up_axis[-1]:
                col.label(text="Aim and Up can't be the same axis.", icon="ERROR")

        layout.prop(tags, "lookat_influence", slider=True)


class TAGS_PT_DisplayTag(TagSubPanel, Panel):
    bl_label = "Viewport Display Tag"
    bl_idname = "TAGS_PT_DisplayTag"
    tag_type = "DISPLAY"

    def draw_tag(self, context, layout, obj, tags):
        layout.row(align=True).prop(tags, "view_display_type", expand=True)
        if tags.view_display_type == "BOUNDS":
            layout.prop(tags, "view_bounds_type")

        row = layout.row(align=True)
        row.prop(tags, "view_show_wire", toggle=True)
        row.prop(tags, "view_show_in_front", toggle=True)

        layout.prop(tags, "view_color")
        space = context.space_data
        if space and space.type == "VIEW_3D" and space.shading.wireframe_color_type != "OBJECT":
            layout.operator("object_tags.use_object_wire_color", icon="COLOR")


class TAGS_PT_LightLinkTag(TagSubPanel, Panel):
    bl_label = "Light Linking Tag"
    bl_idname = "TAGS_PT_LightLinkTag"
    tag_type = "LIGHTLINK"

    def draw_tag(self, context, layout, obj, tags):
        if obj.type != "LIGHT":
            layout.label(text="Works on lights and emissive objects", icon="INFO")
        for role, field, icon in (("RECEIVERS", "ll_receivers", "LIGHT"),
                                  ("BLOCKERS", "ll_blockers", "SHADING_SOLID")):
            box = layout.box()
            box.prop(tags, field, icon=icon)
            row = box.row(align=True)
            op = row.operator("object_tags.light_link_add", text="Include", icon="ADD")
            op.role, op.state = role, "INCLUDE"
            op = row.operator("object_tags.light_link_add", text="Exclude", icon="REMOVE")
            op.role, op.state = role, "EXCLUDE"
            row.operator("object_tags.light_link_remove", text="", icon="X").role = role
            row.operator("object_tags.light_link_select", text="", icon="RESTRICT_SELECT_OFF").role = role

            coll = getattr(tags, field)
            if coll is None:
                box.label(text="Affects everything", icon="WORLD")
                continue
            members = ll_members(coll)
            if not members:
                box.label(text="Empty: select objects, then Include", icon="INFO")
            for member, holder in members[:12]:
                row = box.row(align=True)
                row.label(text=member.name, icon="OBJECT_DATA")
                row.prop(holder.light_linking, "link_state", text="")
                op = row.operator("object_tags.light_link_remove", text="", icon="X", emboss=False)
                op.role, op.object_name = role, member.name
            if len(members) > 12:
                box.label(text=f"… and {len(members) - 12} more")
        layout.label(text="Rendered by Cycles", icon="INFO")


class TAGS_PT_PerfTag(TagSubPanel, Panel):
    bl_label = "Performance Tag"
    bl_idname = "TAGS_PT_PerfTag"
    tag_type = "PERF"

    def draw_tag(self, context, layout, obj, tags):
        layout.prop(tags, "perf_hide_heavy")
        row = layout.row(align=True)
        row.prop(tags, "perf_limit_subdiv", text="")
        sub = row.row(align=True)
        sub.enabled = tags.perf_limit_subdiv
        sub.prop(tags, "perf_subdiv_cap")

        heavy = [m for m in obj.modifiers if m.type in HEAVY_MODIFIER_TYPES | SUBDIV_MODIFIER_TYPES]
        if not heavy:
            layout.label(text="No heavy modifiers on this object", icon="INFO")
            return
        col = layout.column(align=True)
        for mod in heavy:
            row = col.row(align=True)
            row.label(text=mod.name, icon="MODIFIER")
            if mod.type in SUBDIV_MODIFIER_TYPES:
                row.label(text=f"Level {mod.levels}")
            row.label(text="", icon="RESTRICT_VIEW_OFF" if mod.show_viewport else "RESTRICT_VIEW_ON")
        layout.label(text="Renders use full settings", icon="RENDER_STILL")


class TAGS_PT_MotionTag(TagSubPanel, Panel):
    bl_label = "Motion Blur Tag"
    bl_idname = "TAGS_PT_MotionTag"
    tag_type = "MOTION"

    def draw_tag(self, context, layout, obj, tags):
        if not hasattr(obj, "cycles"):
            layout.label(text="Needs the Cycles render engine add-on", icon="ERROR")
            return
        layout.prop(tags, "mb_enabled", toggle=True, icon="ONIONSKIN_ON")
        col = layout.column(align=True)
        col.enabled = tags.mb_enabled
        col.prop(tags, "mb_deform")
        col.prop(tags, "mb_steps")
        if not context.scene.render.use_motion_blur:
            layout.label(text="Motion blur is off in Render settings", icon="INFO")


class TAGS_PT_VisibilityTag(TagSubPanel, Panel):
    bl_label = "Visibility Tag"
    bl_idname = "TAGS_PT_VisibilityTag"
    tag_type = "RENDERVIS"

    def draw_tag(self, context, layout, obj, tags):
        row = layout.row(align=True)
        for mode, label in (("BOTH", "Everywhere"), ("GUIDE", "Viewport Only"), ("RENDER", "Render Only")):
            row.operator("object_tags.visibility_mode", text=label).mode = mode
        row = layout.row(align=True)
        row.prop(tags, "hide_in_viewport", toggle=True, icon="RESTRICT_VIEW_ON")
        row.prop(tags, "hide_in_render", toggle=True, icon="RESTRICT_RENDER_ON")


class TAGS_PT_NoteTag(TagSubPanel, Panel):
    bl_label = "Note Tag"
    bl_idname = "TAGS_PT_NoteTag"
    tag_type = "NOTE"

    def draw_tag(self, context, layout, obj, tags):
        layout.prop(tags, "note_text", text="")
        row = layout.row(align=True)
        row.prop(tags, "note_status", text="", icon=NOTE_STATUS_ICONS[tags.note_status])
        row.prop(tags, "note_color", text="")


def matches_filter(obj, filter_tag):
    tagged = object_tag_types(obj)
    if not tagged:
        return False
    if filter_tag == "ALL":
        return True
    if filter_tag == "DRIFT":
        return not object_in_sync(obj)
    return filter_tag in tagged


class TAGS_PT_SceneOverview(Panel):
    bl_label = "Scene Tagged Objects"
    bl_idname = "TAGS_PT_SceneOverview"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Tags"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        ui = context.scene.object_tags_ui

        row = layout.row(align=True)
        row.prop(ui, "filter_tag", text="")
        row.prop(ui, "filter_text", text="", icon="VIEWZOOM")

        row = layout.row(align=True)
        op = row.operator("object_tags.select_by_tag", text="Select Listed", icon="RESTRICT_SELECT_OFF")
        op.tag_type = ui.filter_tag
        row.prop(ui, "show_badges", text="", icon="HIDE_OFF" if ui.show_badges else "HIDE_ON")
        layout.operator("object_tags.unlock_all_selection", icon="UNLOCKED")

        search = ui.filter_text.lower()
        tagged = [
            o for o in context.scene.objects
            if matches_filter(o, ui.filter_tag) and search in o.name.lower()
        ]
        if not tagged:
            layout.label(text="No matching tagged objects.", icon="INFO")
            return

        box = layout.box()
        for obj in tagged:
            row = box.row(align=True)
            op = row.operator("object_tags.select_tagged_object", text=obj.name, icon="OBJECT_DATA", emboss=False)
            op.object_name = obj.name
            if not object_in_sync(obj):
                row.label(text="", icon="ERROR")
            for key in object_tag_types(obj):
                if key == "NOTE":
                    row.label(text="", icon=NOTE_STATUS_ICONS[obj.object_tags.note_status]
                              if obj.object_tags.note_status != "NONE" else "TEXT")
                else:
                    row.label(text="", icon=TAG_DEFS[key]["icon"])


# ---------------------------------------------------------------------------
# Viewport Badges
# ---------------------------------------------------------------------------

_draw_handle = None


def badge_anchor(obj):
    """World-space point just above the object's bounding box."""
    mat = obj.matrix_world
    corners = [mat @ Vector(c) for c in obj.bound_box]
    top = max(c.z for c in corners)
    centre = sum(corners, Vector()) / 8.0
    return Vector((centre.x, centre.y, top))


def draw_badges():
    context = bpy.context
    scene = context.scene
    if scene is None or not scene.object_tags_ui.show_badges:
        return
    space = context.space_data
    region = context.region
    rv3d = getattr(space, "region_3d", None)
    if rv3d is None or region is None or not space.overlay.show_overlays:
        return

    view_layer = context.view_layer
    font = 0
    scale = context.preferences.system.ui_scale
    blf.size(font, 11 * scale)
    blf.enable(font, blf.SHADOW)
    blf.shadow(font, 3, 0.0, 0.0, 0.0, 0.85)
    line_h = 14 * scale

    try:
        for obj in view_layer.objects:
            keys = object_tag_types(obj)
            if not keys or not obj.visible_get(view_layer=view_layer):
                continue
            pos = location_3d_to_region_2d(region, rv3d, badge_anchor(obj))
            if pos is None:
                continue

            lines = []
            tags = obj.object_tags
            if "NOTE" in keys and (tags.note_text or tags.note_status != "NONE"):
                text = tags.note_text[:40] + ("…" if len(tags.note_text) > 40 else "")
                if tags.note_status != "NONE":
                    text = f"[{NOTE_STATUS_LABELS[tags.note_status]}] {text}".strip()
                lines.append((text, (*tags.note_color, 1.0)))
            codes = " · ".join(TAG_DEFS[k]["badge"] for k in keys if k != "NOTE")
            if codes:
                if not object_in_sync(obj):
                    lines.append(("! " + codes, (1.0, 0.35, 0.3, 1.0)))
                else:
                    lines.append((codes, (0.85, 0.85, 0.85, 0.9)))

            y = pos.y + 8 * scale
            for text, color in lines:
                width = blf.dimensions(font, text)[0]
                blf.position(font, pos.x - width / 2, y, 0)
                blf.color(font, *color)
                blf.draw(font, text)
                y += line_h
    finally:
        blf.disable(font, blf.SHADOW)


def safe_draw_badges():
    try:
        draw_badges()
    except Exception:
        pass  # Never let an overlay error spam the console on every redraw.


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

CLASSES = (
    TAGS_PG_ObjectSettings,
    TAGS_PG_SceneSettings,
    TAGS_OT_AddTag,
    TAGS_OT_RemoveTag,
    TAGS_OT_ResolveDrift,
    TAGS_OT_SetProtectionPreset,
    TAGS_OT_CopyTagsToSelected,
    TAGS_OT_SyncFromObject,
    TAGS_OT_SelectByTag,
    TAGS_OT_UnlockAllSelection,
    TAGS_OT_SelectTaggedObject,
    TAGS_OT_CreateLookAtTarget,
    TAGS_OT_SelectLookAtTarget,
    TAGS_OT_UseObjectWireColor,
    TAGS_OT_LightLinkAdd,
    TAGS_OT_LightLinkRemove,
    TAGS_OT_LightLinkSelect,
    TAGS_OT_VisibilityMode,
    TAGS_OT_ApplyStudioPreset,
    TAGS_OT_ApplyCustomPreset,
    TAGS_OT_SaveCustomPreset,
    TAGS_OT_DeleteCustomPreset,
    TAGS_OT_ExportPresets,
    TAGS_OT_ImportPresets,
    TAGS_MT_add_tag,
    TAGS_MT_remove_tag,
    TAGS_MT_select_by_tag,
    TAGS_MT_delete_preset,
    TAGS_MT_presets,
    TAGS_MT_context,
    TAGS_MT_pie,
    TAGS_PT_MainPanel,
    TAGS_PT_ProtectionTag,
    TAGS_PT_CompositingTag,
    TAGS_PT_LookAtTag,
    TAGS_PT_DisplayTag,
    TAGS_PT_LightLinkTag,
    TAGS_PT_PerfTag,
    TAGS_PT_MotionTag,
    TAGS_PT_VisibilityTag,
    TAGS_PT_NoteTag,
    TAGS_PT_SceneOverview,
)

_keymaps = []


def register():
    global _draw_handle, _preset_cache
    _preset_cache = None
    for cls in CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.Object.object_tags = PointerProperty(type=TAGS_PG_ObjectSettings)
    bpy.types.Scene.object_tags_ui = PointerProperty(type=TAGS_PG_SceneSettings)

    bpy.types.VIEW3D_MT_object_context_menu.append(draw_context_menu)
    bpy.types.OUTLINER_MT_object.append(draw_context_menu)

    _draw_handle = bpy.types.SpaceView3D.draw_handler_add(safe_draw_badges, (), "WINDOW", "POST_PIXEL")

    kc = bpy.context.window_manager.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name="Object Mode", space_type="EMPTY")
        kmi = km.keymap_items.new("wm.call_menu_pie", "T", "PRESS", shift=True, alt=True)
        kmi.properties.name = "TAGS_MT_pie"
        _keymaps.append((km, kmi))


def unregister():
    global _draw_handle
    for km, kmi in _keymaps:
        km.keymap_items.remove(kmi)
    _keymaps.clear()

    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, "WINDOW")
        _draw_handle = None

    bpy.types.OUTLINER_MT_object.remove(draw_context_menu)
    bpy.types.VIEW3D_MT_object_context_menu.remove(draw_context_menu)

    for owner, attr in ((bpy.types.Scene, "object_tags_ui"), (bpy.types.Object, "object_tags")):
        if hasattr(owner, attr):
            delattr(owner, attr)

    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
