# SPDX-License-Identifier: GPL-2.0-or-later
"""Visual Parameter Linker: a node graph that wires object transforms,
range mappers, springs, logic and custom viewport sliders together, and can
compile the graph into native Blender drivers."""

import json
import math
import re

import bpy
from bpy.app.handlers import persistent
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Menu, Node, NodeSocket, NodeTree, Operator, Panel
from mathutils import Vector


ADDON_VERSION = (1, 1, 0)
TREE_IDNAME = "VPL_NT_ParameterTree"
EPSILON = 1e-6
EXPR_LIMIT = 250  # Blender stores at most 255 characters per driver expression

_is_evaluating = False
# Pointers of the IDs the last evaluation wrote to. A depsgraph update made
# only of those IDs is our own echo and is skipped, so a graph that reads and
# writes the same object cannot loop forever.
_self_written = set()
# Spring Lag state per node: key -> [position, velocity, frame, last_target]
_spring_state = {}
_record_cache = {}


# ---------------------------------------------------------------------------
# ID helpers (shared by Property nodes, the compiler and Send to Linker)
# ---------------------------------------------------------------------------

ID_TYPES = (
    ("OBJECT", "Object", "objects", bpy.types.Object, "OBJECT_DATA"),
    ("SCENE", "Scene", "scenes", bpy.types.Scene, "SCENE_DATA"),
    ("WORLD", "World", "worlds", bpy.types.World, "WORLD"),
    ("MATERIAL", "Material", "materials", bpy.types.Material, "MATERIAL"),
    ("MESH", "Mesh", "meshes", bpy.types.Mesh, "MESH_DATA"),
    ("CURVE", "Curve", "curves", bpy.types.Curve, "CURVE_DATA"),
    ("LIGHT", "Light", "lights", bpy.types.Light, "LIGHT_DATA"),
    ("CAMERA", "Camera", "cameras", bpy.types.Camera, "CAMERA_DATA"),
    ("ARMATURE", "Armature", "armatures", bpy.types.Armature, "ARMATURE_DATA"),
    ("KEY", "Shape Keys", "shape_keys", bpy.types.Key, "SHAPEKEY_DATA"),
    ("NODETREE", "Node Tree", "node_groups", bpy.types.NodeTree, "NODETREE"),
)
ID_TYPE_ITEMS = [(t, label, "", icon, i) for i, (t, label, _c, _cls, icon) in enumerate(ID_TYPES)]
ID_COLLECTION = {t: coll for t, _l, coll, _c, _i in ID_TYPES}


def id_type_of(id_data):
    for t, _l, _coll, cls, _i in ID_TYPES:
        if isinstance(id_data, cls):
            return t
    return None


def find_id(id_type, name):
    coll = getattr(bpy.data, ID_COLLECTION.get(id_type, ""), None)
    return coll.get(name) if coll is not None and name else None


def _is_linked(id_data):
    return bool(id_data is None or id_data.library or getattr(id_data, "override_library", None))


def _quote(key):
    return '["%s"]' % key.replace("\\", "\\\\").replace('"', '\\"')


def _split_path(path):
    """'modifiers["Bevel"].width' -> ('modifiers["Bevel"]', 'attr', 'width');
    '["prop"]' -> ('', 'key', 'prop')."""
    if path.endswith('"]'):
        i = path.rfind('["')
        if i < 0:
            return None
        key = path[i + 2:-2].replace('\\"', '"').replace("\\\\", "\\")
        return path[:i].rstrip("."), "key", key
    if path.endswith("]"):
        return None  # collection index: points at a struct, not a value
    i = path.rfind(".")
    return (path[:i], "attr", path[i + 1:]) if i >= 0 else ("", "attr", path)


def resolve_value(id_data, path):
    if id_data is None or not path:
        return None
    try:
        value = id_data.path_resolve(path)
    except (ValueError, TypeError, AttributeError):
        return None
    if isinstance(value, (bool, int, float)):
        return value
    if hasattr(value, "__len__") and not isinstance(value, str):
        try:
            if all(isinstance(v, (bool, int, float)) for v in value):
                return value
        except TypeError:
            return None
    return None


def _convert_like(current, value):
    if isinstance(current, bool):
        return value > 0.5
    if isinstance(current, int):
        return int(round(value))
    return float(value)


def write_value(id_data, path, index, value):
    """Write a float or vector to id_data.path[index]. Returns True when changed."""
    parts = _split_path(path)
    if parts is None:
        return False
    parent_path, kind, name = parts
    try:
        owner = id_data.path_resolve(parent_path) if parent_path else id_data
        current = owner[name] if kind == "key" else getattr(owner, name)
    except (ValueError, KeyError, AttributeError, TypeError):
        return False

    is_array = hasattr(current, "__len__") and not isinstance(current, str)
    if is_array:
        if index >= 0:
            if index >= len(current):
                return False
            new = _convert_like(current[index], as_float(value))
            if not _differs(current[index], new):
                return False
            current[index] = new
        else:
            vals = as_vector(value) if _is_vector(value) else (as_float(value),) * len(current)
            vals = [_convert_like(current[i], vals[i] if i < len(vals) else vals[-1]) for i in range(len(current))]
            if not _differs(current, vals):
                return False
            current[:] = vals
        return True

    new = _convert_like(current, as_float(value))
    if not _differs(current, new):
        return False
    if kind == "key":
        owner[name] = new
    else:
        setattr(owner, name, new)
    return True


# ---------------------------------------------------------------------------
# Value helpers
# ---------------------------------------------------------------------------

def _is_vector(value):
    return hasattr(value, "__len__")


def as_float(value):
    """Vector -> average of its components (like Blender's implicit conversion)."""
    if _is_vector(value):
        return sum(float(v) for v in value) / len(value) if len(value) else 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def as_vector(value):
    """Float -> (v, v, v)."""
    if _is_vector(value):
        vals = [float(v) for v in value][:3]
        while len(vals) < 3:
            vals.append(vals[-1] if vals else 0.0)
        return tuple(vals)
    f = as_float(value)
    return (f, f, f)


def _differs(a, b):
    if _is_vector(a):
        return len(a) != len(b) or any(abs(float(x) - float(y)) > EPSILON for x, y in zip(a, b))
    return abs(float(a) - float(b)) > EPSILON


def _compare(op, a, b, eps):
    if op == "GREATER":
        return a > b
    if op == "LESS":
        return a < b
    if op == "GREATER_EQUAL":
        return a >= b
    if op == "LESS_EQUAL":
        return a <= b
    if op == "EQUAL":
        return abs(a - b) <= eps
    if op == "NOT_EQUAL":
        return abs(a - b) > eps
    return False


def _math_op(op, a, b):
    try:
        if op == "ADD":
            return a + b
        if op == "SUBTRACT":
            return a - b
        if op == "MULTIPLY":
            return a * b
        if op == "DIVIDE":
            return a / b if b != 0 else 0.0
        if op == "SIN":
            return math.sin(a)
        if op == "COS":
            return math.cos(a)
        if op == "ABS":
            return abs(a)
        if op == "POWER":
            res = math.pow(a, b)
            return res if math.isfinite(res) else 0.0
        if op == "MODULO":
            return math.fmod(a, b) if b != 0 else 0.0
        if op == "MIN":
            return min(a, b)
        if op == "MAX":
            return max(a, b)
    except (ValueError, OverflowError):
        pass
    return 0.0


# ---------------------------------------------------------------------------
# User Slider storage (scene custom properties: keyframable and portable)
# ---------------------------------------------------------------------------

def _clean_label(text):
    text = re.sub(r"[^A-Za-z0-9 _\-]", "", text or "").strip()
    return text[:48] or "Slider"


def _all_slider_nodes():
    for ng in bpy.data.node_groups:
        if ng.bl_idname == TREE_IDNAME:
            for n in ng.nodes:
                if n.bl_idname == "VPL_ND_UserSlider":
                    yield n


def _assign_slider_key(node):
    base = "VPL " + _clean_label(node.slider_name)
    taken = {n.prop_key for n in _all_slider_nodes() if n.as_pointer() != node.as_pointer()}
    key, i = base, 2
    while key in taken:
        key, i = f"{base} {i}", i + 1
    node.prop_key = key


def _slider_range(node):
    return tuple(sorted((node.min_value, node.max_value)))


def _sync_slider_ui(node, scene):
    lo, hi = _slider_range(node)
    try:
        scene.id_properties_ui(node.prop_key).update(min=lo, max=hi, soft_min=lo, soft_max=hi)
    except (TypeError, KeyError):
        pass


def ensure_slider_prop(node, scene):
    """Make sure the slider's scene property exists and return its value."""
    if not node.prop_key:
        _assign_slider_key(node)
    key = node.prop_key
    lo, hi = _slider_range(node)
    if key not in scene or not isinstance(scene[key], (int, float)):
        scene[key] = float(max(lo, min(hi, node.value)))  # node.value: 1.0.x files
        _sync_slider_ui(node, scene)
    return float(scene[key])


# ---------------------------------------------------------------------------
# Evaluation Engine (Topological Node Graph Solver)
# ---------------------------------------------------------------------------

def _compiled_channels(ng):
    """Sockets that native drivers already handle: (node name, socket name)."""
    raw = ng.compiled_record
    if not raw:
        return frozenset()
    cached = _record_cache.get(raw)
    if cached is None:
        try:
            data = json.loads(raw)
        except ValueError:
            data = {}
        cached = frozenset((d["node"], d["sock"]) for d in data.get("drivers", ()))
        _record_cache.clear()
        _record_cache[raw] = cached
    return cached


def _animation_playing():
    wm = getattr(bpy.context, "window_manager", None)
    for win in (wm.windows if wm else ()):
        if win.screen and win.screen.is_animation_playing:
            return True
    return False


def evaluate_all_parameter_trees(scene=None, frame_changed=False):
    """Evaluate all Parameter Linker node trees in topological order."""
    global _is_evaluating
    if _is_evaluating:
        return

    if scene is None:
        scene = getattr(bpy.context, "scene", None)
    if scene is None:
        return

    trees = [ng for ng in bpy.data.node_groups if ng.bl_idname == TREE_IDNAME and ng.is_enabled]
    if not trees:
        return

    _is_evaluating = True
    written = set()
    try:
        for ng in trees:
            try:
                _evaluate_single_tree(ng, scene, written, frame_changed)
            except Exception as exc:  # keep one broken graph from stopping the rest
                print(f"Visual Parameter Linker: error in '{ng.name}': {exc}")
    finally:
        _is_evaluating = False
    _self_written.clear()
    _self_written.update(written)


def _topological_order(ng):
    nodes = list(ng.nodes)
    deps = {n: set() for n in nodes}
    for link in ng.links:
        if not link.is_valid or link.is_muted:
            continue
        if link.from_node in deps and link.to_node in deps:
            deps[link.to_node].add(link.from_node)

    # Kahn's topological sort (safely breaks any accidental feedback loops)
    ordered = []
    ready = [n for n, d in deps.items() if not d]
    visited = set()
    while ready:
        curr = ready.pop(0)
        if curr in visited:
            continue
        visited.add(curr)
        ordered.append(curr)
        for node, d_set in deps.items():
            if curr in d_set:
                d_set.discard(curr)
                if not d_set and node not in visited:
                    ready.append(node)

    # Append any remaining nodes if a cycle existed
    ordered.extend(n for n in nodes if n not in visited)
    return ordered


def _first_link(sock):
    if sock is None or not sock.is_linked:
        return None
    for link in sock.links:
        if link.is_valid and not link.is_muted:
            return link
    return None


def _evaluate_single_tree(ng, scene, written, frame_changed):
    ordered = _topological_order(ng)
    if not ordered:
        return
    skip = _compiled_channels(ng)

    # Socket value cache: (node_name, output_socket_identifier) -> value
    cache = {}

    def read_raw(node, socket_name, fallback):
        sock = node.inputs.get(socket_name)
        if not sock:
            return fallback
        link = _first_link(sock)
        if link:
            key = (link.from_node.name, link.from_socket.identifier)
            if key in cache:
                return cache[key]
        if hasattr(sock, "default_value"):
            val = sock.default_value
            return tuple(val) if _is_vector(val) else float(val)
        return fallback

    def read_float(node, socket_name, fallback=0.0):
        return as_float(read_raw(node, socket_name, fallback))

    def read_vector(node, socket_name, fallback=(0.0, 0.0, 0.0)):
        return as_vector(read_raw(node, socket_name, fallback))

    def write_output(node, socket_name, value):
        sock = node.outputs.get(socket_name)
        if sock:
            cache[(node.name, sock.identifier)] = value

    def linked(node, socket_name):
        return _first_link(node.inputs.get(socket_name)) is not None and (node.name, socket_name) not in skip

    fps = scene.render.fps / max(0.001, scene.render.fps_base)
    frame = float(scene.frame_current) + float(scene.frame_subframe)

    for node in ordered:
        if node.mute:
            continue

        nid = node.bl_idname

        if nid == "NodeReroute":
            if node.inputs and node.outputs:
                link = _first_link(node.inputs[0])
                if link:
                    key = (link.from_node.name, link.from_socket.identifier)
                    if key in cache:
                        cache[(node.name, node.outputs[0].identifier)] = cache[key]

        elif nid == "VPL_ND_ObjectInput":
            obj = node.target_object
            if obj:
                write_output(node, "Location", tuple(obj.location))
                write_output(node, "Rotation", tuple(obj.rotation_euler))
                write_output(node, "Scale", tuple(obj.scale))
                prop_val = 0.0
                key = node.custom_prop_name.strip()
                if key and key in obj:
                    prop_val = as_float(obj[key])
                write_output(node, "Custom Property", prop_val)
            else:
                write_output(node, "Location", (0.0, 0.0, 0.0))
                write_output(node, "Rotation", (0.0, 0.0, 0.0))
                write_output(node, "Scale", (1.0, 1.0, 1.0))
                write_output(node, "Custom Property", 0.0)

        elif nid == "VPL_ND_PropertyInput":
            value = resolve_value(node.get_target(), node.data_path.strip())
            if value is None:
                value = 0.0
            if _is_vector(value) and node.index >= 0:
                value = value[node.index] if node.index < len(value) else 0.0
            write_output(node, "Value", as_float(value))
            write_output(node, "Vector", as_vector(value))

        elif nid == "VPL_ND_UserSlider":
            lo, hi = _slider_range(node)
            val = ensure_slider_prop(node, scene)
            write_output(node, "Value", float(max(lo, min(hi, val))))

        elif nid == "VPL_ND_TimeInput":
            write_output(node, "Frame", frame)
            write_output(node, "Seconds", frame / fps)

        elif nid == "VPL_ND_SeparateXYZ":
            vec = read_vector(node, "Vector")
            write_output(node, "X", vec[0])
            write_output(node, "Y", vec[1])
            write_output(node, "Z", vec[2])

        elif nid == "VPL_ND_CombineXYZ":
            write_output(node, "Vector", (
                read_float(node, "X"),
                read_float(node, "Y"),
                read_float(node, "Z"),
            ))

        elif nid == "VPL_ND_Math":
            write_output(node, "Result", _math_op(node.operation, read_float(node, "A"), read_float(node, "B")))

        elif nid == "VPL_ND_RangeMap":
            val = read_float(node, "Value")
            in_min = read_float(node, "In Min", 0.0)
            in_max = read_float(node, "In Max", 1.0)
            out_min = read_float(node, "Out Min", 0.0)
            out_max = read_float(node, "Out Max", 1.0)

            span = in_max - in_min
            t = (val - in_min) / span if span != 0 else 0.0
            if node.clamp:
                t = max(0.0, min(1.0, t))
            write_output(node, "Result", float(out_min + t * (out_max - out_min)))

        elif nid == "VPL_ND_Distance":
            va = read_vector(node, "Vector A")
            vb = read_vector(node, "Vector B")
            write_output(node, "Distance", float((Vector(va) - Vector(vb)).length))

        elif nid == "VPL_ND_Compare":
            ok = _compare(node.operation, read_float(node, "A"), read_float(node, "B"),
                          abs(read_float(node, "Epsilon")))
            write_output(node, "Result", 1.0 if ok else 0.0)

        elif nid == "VPL_ND_Switch":
            on = read_float(node, "Switch") > 0.5
            write_output(node, "Result", read_float(node, "True" if on else "False"))
            write_output(node, "Vector", read_vector(node, "True Vector" if on else "False Vector"))

        elif nid == "VPL_ND_SpringLag":
            target = read_float(node, "Value")
            delay = max(1e-3, read_float(node, "Delay"))
            overshoot = max(0.0, min(1.0, read_float(node, "Overshoot")))
            write_output(node, "Result", _spring(ng, node, target, delay, overshoot,
                                                 scene, frame, fps, frame_changed))

        elif nid == "VPL_ND_ObjectOutput":
            _apply_object_output(node, read_float, read_vector, linked, written)

        elif nid == "VPL_ND_PropertyOutput":
            _apply_property_output(node, read_float, read_vector, linked, written)


def _spring(ng, node, target, delay, overshoot, scene, frame, fps, frame_changed):
    """Damped spring that chases `target`. It steps only when the frame
    advances; edits made while paused snap straight to the new value."""
    key = (ng.as_pointer(), node.name)
    st = _spring_state.get(key)

    def snap():
        _spring_state[key] = [target, 0.0, frame, target]
        return target

    if st is None or frame <= scene.frame_start:
        return snap()

    pos, vel, last_frame, last_target = st
    if frame_changed:
        dt_frames = frame - last_frame
        if dt_frames < 0 or dt_frames > 2.0:
            return snap()  # jumped or went backwards: restart at rest
        if dt_frames > 0:
            omega = 4.0 / delay          # settles in roughly `delay` seconds
            zeta = 1.0 - overshoot       # 1 = no overshoot, 0 = endless wobble
            dt = dt_frames / fps
            steps = max(1, min(64, int(dt * omega * 4.0) + 1))
            h = dt / steps
            for _ in range(steps):
                acc = omega * omega * (target - pos) - 2.0 * zeta * omega * vel
                vel += acc * h
                pos += vel * h
        _spring_state[key] = [pos, vel, frame, target]
        return pos

    if _differs(target, last_target) and not _animation_playing():
        return snap()
    return pos


def _apply_object_output(node, read_float, read_vector, linked, written):
    obj = node.target_object
    if _is_linked(obj):
        return

    def set_vec(attr, value):
        if _differs(getattr(obj, attr), value):
            setattr(obj, attr, value)
            written.add(obj.as_pointer())

    if linked(node, "Location"):
        set_vec("location", read_vector(node, "Location"))
    if linked(node, "Rotation"):
        set_vec("rotation_euler", read_vector(node, "Rotation"))
    if linked(node, "Scale"):
        set_vec("scale", read_vector(node, "Scale"))

    if linked(node, "Light Energy") and obj.type == "LIGHT" and not _is_linked(obj.data):
        energy = max(0.0, read_float(node, "Light Energy"))
        if _differs(obj.data.energy, energy):
            obj.data.energy = energy
            written.add(obj.data.as_pointer())

    key = node.custom_prop_name.strip()
    if key and linked(node, "Custom Property"):
        value = read_float(node, "Custom Property")
        current = obj.get(key)
        if not isinstance(current, (int, float)) or _differs(current, value):
            obj[key] = value
            obj.update_tag()
            written.add(obj.as_pointer())


def _apply_property_output(node, read_float, read_vector, linked, written):
    id_data = node.get_target()
    path = node.data_path.strip()
    if _is_linked(id_data) or not path:
        return
    current = resolve_value(id_data, path)
    if current is None:
        return
    changed = False
    if linked(node, "Vector") and _is_vector(current):
        idx = node.index if node.index < len(current) else -1
        vec = read_vector(node, "Vector")
        changed = write_value(id_data, path, idx, vec[idx] if idx >= 0 else vec)
    elif linked(node, "Value"):
        changed = write_value(id_data, path, node.index if _is_vector(current) else -1,
                              read_float(node, "Value"))
    if changed:
        id_data.update_tag()
        written.add(id_data.as_pointer())


def _tree_of(self):
    tree = getattr(self, "id_data", None)
    return tree if getattr(tree, "bl_idname", "") == TREE_IDNAME else None


def on_graph_value_changed(self, context):
    tree = _tree_of(self)
    if tree is not None and tree.compiled_record:
        tree.compile_dirty = True
    evaluate_all_parameter_trees(getattr(context, "scene", None))


# ---------------------------------------------------------------------------
# Compile to Native Drivers
# ---------------------------------------------------------------------------

class NotCompilable(Exception):
    pass


class _Expr:
    __slots__ = ("text", "names")

    def __init__(self, text, names=()):
        self.text = text
        self.names = frozenset(names)


def _const(value):
    value = round(float(value), 7)
    if value == 0:
        value = 0.0  # no "-0.0"
    text = repr(value)
    return _Expr(f"({text})" if value < 0 else text)


def _resolve_link_source(sock):
    """Follow reroutes upstream. Returns the real output socket or None."""
    seen = set()
    link = _first_link(sock)
    while link is not None:
        node = link.from_node
        if node.mute or node.as_pointer() in seen:
            return None
        if node.bl_idname != "NodeReroute":
            return link.from_socket
        seen.add(node.as_pointer())
        link = _first_link(node.inputs[0]) if node.inputs else None
    return None


# Names our expression templates use, for folding constant sub-expressions.
_FOLD_NS = {
    "sin": math.sin, "cos": math.cos, "abs": abs, "pow": math.pow, "fmod": math.fmod,
    "min": min, "max": max, "sqrt": math.sqrt,
    "clamp": lambda v, lo, hi: max(lo, min(hi, v)),
}


class _Compiler:
    def __init__(self, tree, scene):
        self.tree = tree
        self.scene = scene
        self.vars = {}       # (id_type, pointer, path) -> name
        self.var_info = {}   # name -> (id_type, id, path)
        self.memo = {}
        self.props = []      # helper scene properties created for long chains
        self.prefix = "_vpl_" + re.sub(r"[^A-Za-z0-9_]", "_", tree.name)

    # -- building blocks ----------------------------------------------------
    def var(self, id_type, id_data, path):
        key = (id_type, id_data.as_pointer(), path)
        name = self.vars.get(key)
        if name is None:
            name = f"v{len(self.vars)}"
            self.vars[key] = name
            self.var_info[name] = (id_type, id_data, path)
        return _Expr(name, (name,))

    def compose(self, fmt, children):
        children = list(children)
        if children and not any(c.names or "frame" in c.text for c in children):
            # All inputs are constants: fold them into one number now.
            try:
                return _const(eval(fmt(*[c.text for c in children]), {"__builtins__": {}}, _FOLD_NS))
            except (ArithmeticError, ValueError, TypeError):
                pass
        while True:
            text = fmt(*[c.text for c in children])
            if len(text) <= EXPR_LIMIT:
                return _Expr(text, set().union(*[c.names for c in children]) if children else ())
            longest = max(range(len(children)), key=lambda i: len(children[i].text))
            if len(children[longest].text) <= 4:
                raise NotCompilable("expression is too long for one driver")
            children[longest] = self.materialize(children[longest])

    @staticmethod
    def _is_zero(e):
        return not e.names and e.text in ("0.0", "0")

    def add(self, a, b):
        if self._is_zero(a):
            return b
        if self._is_zero(b):
            return a
        return self.compose(lambda x, y: f"({x}+{y})", [a, b])

    def sub(self, a, b):
        if self._is_zero(b):
            return a
        return self.compose(lambda x, y: f"({x}-{y})", [a, b])

    def materialize(self, expr):
        """Move a sub-expression into its own driven scene property."""
        key = f"{self.prefix}_{len(self.props)}"
        self.scene[key] = 0.0
        self.props.append(key)
        fc = self.scene.driver_add(_quote(key))
        self.setup_driver(fc, expr)
        return self.var("SCENE", self.scene, _quote(key))

    def setup_driver(self, fcurve, expr):
        if len(expr.text) > 255:
            raise NotCompilable("expression is too long for one driver")
        drv = fcurve.driver
        drv.type = "SCRIPTED"
        drv.use_self = False
        while drv.variables:
            drv.variables.remove(drv.variables[0])
        for name in sorted(expr.names):
            id_type, id_data, path = self.var_info[name]
            v = drv.variables.new()
            v.name = name
            v.type = "SINGLE_PROP"
            tgt = v.targets[0]
            tgt.id_type = id_type
            tgt.id = id_data
            tgt.data_path = path
        drv.expression = expr.text
        for mod in list(fcurve.modifiers):
            fcurve.modifiers.remove(mod)

    # -- graph walking ------------------------------------------------------
    def input(self, node, name, comp=None):
        """Expression for an input socket. comp=None for float, 0..2 for a vector component."""
        sock = node.inputs.get(name)
        if sock is None:
            return _const(0.0)
        src = _resolve_link_source(sock)
        if src is not None:
            src_is_vec = src.bl_idname == "VPL_SOCK_Vector"
            if comp is None and src_is_vec:
                parts = [self.output(src.node, src.name, c) for c in range(3)]
                return self.compose(lambda a, b, c: f"(({a})+({b})+({c}))/3", parts)
            return self.output(src.node, src.name, comp if src_is_vec else None)
        dv = getattr(sock, "default_value", 0.0)
        if _is_vector(dv):
            return _const(as_float(dv) if comp is None else dv[comp])
        return _const(dv)

    def output(self, node, name, comp):
        key = (node.name, name, comp)
        if key not in self.memo:
            self.memo[key] = self._output(node, name, comp)
        return self.memo[key]

    def _output(self, node, name, comp):
        nid = node.bl_idname
        c = comp if comp is not None else 0

        if nid == "VPL_ND_ObjectInput":
            obj = node.target_object
            if name == "Custom Property":
                key = node.custom_prop_name.strip()
                if obj and key and isinstance(obj.get(key), (int, float)):
                    return self.var("OBJECT", obj, _quote(key))
                return _const(0.0)
            attr = {"Location": "location", "Rotation": "rotation_euler", "Scale": "scale"}[name]
            if obj is None:
                return _const(1.0 if attr == "scale" else 0.0)
            if comp is None:
                parts = [self.var("OBJECT", obj, f"{attr}[{i}]") for i in range(3)]
                return self.compose(lambda a, b, d: f"(({a})+({b})+({d}))/3", parts)
            return self.var("OBJECT", obj, f"{attr}[{c}]")

        if nid == "VPL_ND_PropertyInput":
            id_data = node.get_target()
            path = node.data_path.strip()
            value = resolve_value(id_data, path)
            if value is None:
                return _const(0.0)
            id_type = node.id_type
            if not _is_vector(value):
                return self.var(id_type, id_data, path)
            if node.index >= 0:
                return self.var(id_type, id_data, f"{path}[{node.index}]") if node.index < len(value) else _const(0.0)
            n = len(value)
            if name == "Vector" and comp is not None:
                return self.var(id_type, id_data, f"{path}[{min(c, n - 1)}]")
            parts = [self.var(id_type, id_data, f"{path}[{min(i, n - 1)}]") for i in range(3)]
            return self.compose(lambda a, b, d: f"(({a})+({b})+({d}))/3", parts)

        if nid == "VPL_ND_UserSlider":
            ensure_slider_prop(node, self.scene)
            lo, hi = _slider_range(node)
            v = self.var("SCENE", self.scene, _quote(node.prop_key))
            return self.compose(lambda a, l, h: f"clamp({a},{l},{h})", [v, _const(lo), _const(hi)])

        if nid == "VPL_ND_TimeInput":
            if name == "Frame":
                return _Expr("frame")
            fps = self.var("SCENE", self.scene, "render.fps")
            base = self.var("SCENE", self.scene, "render.fps_base")
            return self.compose(lambda f, a, b: f"({f}*{b}/{a})", [_Expr("frame"), fps, base])

        if nid == "VPL_ND_SeparateXYZ":
            return self.input(node, "Vector", "XYZ".index(name))

        if nid == "VPL_ND_CombineXYZ":
            if comp is None:
                parts = [self.input(node, a) for a in "XYZ"]
                return self.compose(lambda a, b, d: f"(({a})+({b})+({d}))/3", parts)
            return self.input(node, "XYZ"[c])

        if nid == "VPL_ND_Math":
            a, b = self.input(node, "A"), self.input(node, "B")
            fmt = {
                "ADD": lambda a, b: f"({a}+{b})",
                "SUBTRACT": lambda a, b: f"({a}-{b})",
                "MULTIPLY": lambda a, b: f"({a}*{b})",
                "DIVIDE": lambda a, b: f"({a}/{b} if {b}!=0 else 0)",
                "SIN": lambda a, b: f"sin({a})",
                "COS": lambda a, b: f"cos({a})",
                "ABS": lambda a, b: f"abs({a})",
                "POWER": lambda a, b: f"pow({a},{b})",
                "MODULO": lambda a, b: f"(fmod({a},{b}) if {b}!=0 else 0)",
                "MIN": lambda a, b: f"min({a},{b})",
                "MAX": lambda a, b: f"max({a},{b})",
            }[node.operation]
            return self.compose(fmt, [a, b])

        if nid == "VPL_ND_RangeMap":
            v, a, b, c, d = [self.input(node, s) for s in ("Value", "In Min", "In Max", "Out Min", "Out Max")]
            # Min inputs are used twice; long ones get their own helper property.
            if len(a.text) > 24:
                a = self.materialize(a)
            if len(c.text) > 24:
                c = self.materialize(c)
            span = self.sub(b, a)
            if not span.names and "frame" not in span.text:
                if float(span.text.strip("()")) == 0:
                    t = _const(0.0)
                elif float(span.text.strip("()")) == 1:
                    t = self.sub(v, a)
                else:
                    t = self.compose(lambda x, s: f"({x}/{s})", [self.sub(v, a), span])
            else:
                if len(span.text) > 24:
                    span = self.materialize(span)
                t = self.compose(lambda x, s: f"({x}/{s} if {s}!=0 else 0)", [self.sub(v, a), span])
            if node.clamp:
                t = self.compose(lambda x: f"clamp({x},0,1)", [t])
            scaled = self.compose(lambda x, s: f"({x}*{s})", [t, self.sub(d, c)])
            return self.add(c, scaled)

        if nid == "VPL_ND_Distance":
            parts = [self.input(node, "Vector A", i) for i in range(3)] + \
                    [self.input(node, "Vector B", i) for i in range(3)]
            return self.compose(
                lambda a, b, d, e, f, g: f"sqrt(pow({a}-{e},2)+pow({b}-{f},2)+pow({d}-{g},2))", parts)

        if nid == "VPL_ND_Compare":
            a, b, e = self.input(node, "A"), self.input(node, "B"), self.input(node, "Epsilon")
            fmt = {
                "GREATER": lambda a, b, e: f"(1 if {a}>{b} else 0)",
                "LESS": lambda a, b, e: f"(1 if {a}<{b} else 0)",
                "GREATER_EQUAL": lambda a, b, e: f"(1 if {a}>={b} else 0)",
                "LESS_EQUAL": lambda a, b, e: f"(1 if {a}<={b} else 0)",
                "EQUAL": lambda a, b, e: f"(1 if abs({a}-{b})<=abs({e}) else 0)",
                "NOT_EQUAL": lambda a, b, e: f"(1 if abs({a}-{b})>abs({e}) else 0)",
            }[node.operation]
            return self.compose(fmt, [a, b, e])

        if nid == "VPL_ND_Switch":
            s = self.input(node, "Switch")
            if name == "Vector":
                f, t = self.input(node, "False Vector", c), self.input(node, "True Vector", c)
                if comp is None:
                    f, t = self.input(node, "False Vector"), self.input(node, "True Vector")
            else:
                f, t = self.input(node, "False"), self.input(node, "True")
            return self.compose(lambda s, f, t: f"({t} if {s}>0.5 else {f})", [s, f, t])

        if nid == "VPL_ND_SpringLag":
            raise NotCompilable(f"'{node.name}' needs live evaluation (springs remember earlier frames)")

        raise NotCompilable(f"'{node.name}' cannot be compiled")

    # -- output channels ----------------------------------------------------
    def channels(self):
        """Yield (node, socket, id_type, id, path, index, [expr builder per index])."""
        for node in self.tree.nodes:
            if node.mute:
                continue
            if node.bl_idname == "VPL_ND_ObjectOutput":
                obj = node.target_object
                if _is_linked(obj):
                    continue
                for sock, attr in (("Location", "location"), ("Rotation", "rotation_euler"), ("Scale", "scale")):
                    if _resolve_link_source(node.inputs[sock]) is not None:
                        yield node, sock, "OBJECT", obj, attr, [
                            (i, (lambda i=i, s=sock, n=node: self.input(n, s, i))) for i in range(3)]
                if (_resolve_link_source(node.inputs["Light Energy"]) is not None
                        and obj.type == "LIGHT" and not _is_linked(obj.data)):
                    yield node, "Light Energy", "LIGHT", obj.data, "energy", [
                        (-1, lambda n=node: self.compose(lambda e: f"max(0,{e})", [self.input(n, "Light Energy")]))]
                key = node.custom_prop_name.strip()
                if key and _resolve_link_source(node.inputs["Custom Property"]) is not None:
                    if not isinstance(obj.get(key), (int, float)):
                        obj[key] = 0.0
                    yield node, "Custom Property", "OBJECT", obj, _quote(key), [
                        (-1, lambda n=node: self.input(n, "Custom Property"))]

            elif node.bl_idname == "VPL_ND_PropertyOutput":
                id_data = node.get_target()
                path = node.data_path.strip()
                current = resolve_value(id_data, path)
                if _is_linked(id_data) or current is None:
                    continue
                is_vec = _is_vector(current)
                if is_vec and _resolve_link_source(node.inputs["Vector"]) is not None:
                    idxs = [node.index] if 0 <= node.index < len(current) else range(min(3, len(current)))
                    yield node, "Vector", node.id_type, id_data, path, [
                        (i, (lambda i=i, n=node: self.input(n, "Vector", i))) for i in idxs]
                elif _resolve_link_source(node.inputs["Value"]) is not None:
                    idxs = ([node.index] if node.index >= 0 else range(len(current))) if is_vec else [-1]
                    yield node, "Value", node.id_type, id_data, path, [
                        (i, (lambda n=node: self.input(n, "Value"))) for i in idxs]


def _find_driver(id_data, path, index):
    ad = getattr(id_data, "animation_data", None)
    if ad is None:
        return None
    return ad.drivers.find(path, index=max(index, 0))


def _load_record(tree):
    try:
        data = json.loads(tree.compiled_record) if tree.compiled_record else {}
    except ValueError:
        data = {}
    data.setdefault("drivers", [])
    data.setdefault("props", [])
    data.setdefault("skipped", [])
    return data


def remove_compiled_drivers(tree):
    """Delete every driver and helper property this tree's compile created."""
    data = _load_record(tree)
    removed = 0
    for d in data["drivers"]:
        id_data = find_id(d["t"], d["n"])
        if id_data is not None and _find_driver(id_data, d["p"], d["i"]) is not None:
            try:
                id_data.driver_remove(d["p"], d["i"])
                removed += 1
            except (TypeError, RuntimeError):
                pass
    for p in data["props"]:
        scene = bpy.data.scenes.get(p["scene"])
        if scene is not None:
            try:
                scene.driver_remove(_quote(p["key"]))
            except (TypeError, RuntimeError):
                pass
            if p["key"] in scene:
                del scene[p["key"]]
    tree.compiled_record = ""
    tree.compile_dirty = False
    return removed


def compile_tree(tree, scene):
    """Turn the tree's output chains into native drivers. Returns the record."""
    remove_compiled_drivers(tree)
    comp = _Compiler(tree, scene)
    ours = set()
    drivers, skipped = [], []

    for node, sock, id_type, id_data, path, builders in list(comp.channels()):
        label = f"{node.name} > {sock}"
        try:
            exprs = [(idx, build()) for idx, build in builders]
        except NotCompilable as exc:
            skipped.append(f"{label}: {exc}")
            continue
        clash = [idx for idx, _e in exprs
                 if _find_driver(id_data, path, idx) is not None and (id_data.as_pointer(), path, idx) not in ours]
        if clash:
            skipped.append(f"{label}: already has a driver of its own")
            continue
        try:
            for idx, expr in exprs:
                fc = id_data.driver_add(path, idx) if idx >= 0 else id_data.driver_add(path)
                comp.setup_driver(fc, expr)
                ours.add((id_data.as_pointer(), path, idx))
                drivers.append({"t": id_type, "n": id_data.name, "p": path, "i": idx,
                                "node": node.name, "sock": sock})
        except (NotCompilable, TypeError, RuntimeError) as exc:
            skipped.append(f"{label}: {exc}")

    record = {
        "drivers": drivers,
        "props": [{"scene": scene.name, "key": k} for k in comp.props],
        "skipped": skipped,
    }
    tree.compiled_record = json.dumps(record) if (drivers or comp.props) else ""
    tree.compile_dirty = False
    if not tree.is_enabled:
        set_drivers_muted(tree, True)
    for id_type, id_data, _path in comp.var_info.values():
        id_data.update_tag()
    return record


def set_drivers_muted(tree, muted):
    data = _load_record(tree)
    for d in data["drivers"]:
        id_data = find_id(d["t"], d["n"])
        fc = _find_driver(id_data, d["p"], d["i"]) if id_data else None
        if fc is not None:
            fc.mute = muted
    for p in data["props"]:
        scene = bpy.data.scenes.get(p["scene"])
        fc = _find_driver(scene, _quote(p["key"]), -1) if scene else None
        if fc is not None:
            fc.mute = muted


# ---------------------------------------------------------------------------
# Node Tree & Custom Sockets
# ---------------------------------------------------------------------------

def _on_tree_enabled(self, context):
    if self.compiled_record:
        set_drivers_muted(self, not self.is_enabled)
    evaluate_all_parameter_trees(getattr(context, "scene", None))


class VPL_NT_ParameterTree(NodeTree):
    bl_idname = TREE_IDNAME
    bl_label = "Parameter Linker"
    bl_icon = "DRIVER"

    is_enabled: BoolProperty(
        name="Active",
        description="Enable or mute this Parameter Linker graph (and its compiled drivers)",
        default=True,
        update=_on_tree_enabled,
    )
    compiled_record: StringProperty(
        name="Compiled Drivers",
        description="Internal list of the drivers made by Compile to Drivers",
        default="",
        options={"HIDDEN"},
    )
    compile_dirty: BoolProperty(
        name="Out of Date",
        description="The graph changed after it was compiled to drivers",
        default=False,
        options={"HIDDEN"},
    )

    def update(self):
        # Blender updates existing trees while the socket classes are still
        # being registered; touching `self` then crashes, so wait until done.
        if _registering["active"]:
            return
        if self.compiled_record:
            self.compile_dirty = True
        evaluate_all_parameter_trees()


class VPL_SOCK_Float(NodeSocket):
    bl_idname = "VPL_SOCK_Float"
    bl_label = "Float"

    default_value: FloatProperty(
        name="Value",
        default=0.0,
        update=on_graph_value_changed,
    )

    def draw(self, context, layout, node, text):
        if self.is_output or self.is_linked:
            layout.label(text=text)
        else:
            layout.prop(self, "default_value", text=text)

    def draw_color(self, context, node):
        return (0.63, 0.63, 0.63, 1.0)


class VPL_SOCK_Vector(NodeSocket):
    bl_idname = "VPL_SOCK_Vector"
    bl_label = "Vector"

    default_value: FloatVectorProperty(
        name="Vector",
        size=3,
        default=(0.0, 0.0, 0.0),
        update=on_graph_value_changed,
    )

    def draw(self, context, layout, node, text):
        if self.is_output or self.is_linked:
            layout.label(text=text)
        else:
            col = layout.column(align=True)
            col.prop(self, "default_value", text=text)

    def draw_color(self, context, node):
        return (0.39, 0.39, 0.82, 1.0)


# ---------------------------------------------------------------------------
# Node Base & Definitions
# ---------------------------------------------------------------------------

class VPLNodeBase:
    @classmethod
    def poll(cls, ntree):
        return ntree.bl_idname == TREE_IDNAME


class VPL_ND_ObjectInput(Node, VPLNodeBase):
    bl_idname = "VPL_ND_ObjectInput"
    bl_label = "Object Input"
    bl_icon = "OBJECT_DATA"

    target_object: PointerProperty(
        name="Object",
        type=bpy.types.Object,
        update=on_graph_value_changed,
    )
    custom_prop_name: StringProperty(
        name="Property",
        description="Optional custom property key to read from the object",
        default="",
        update=on_graph_value_changed,
    )

    def init(self, context):
        self.outputs.new("VPL_SOCK_Vector", "Location")
        self.outputs.new("VPL_SOCK_Vector", "Rotation")
        self.outputs.new("VPL_SOCK_Vector", "Scale")
        self.outputs.new("VPL_SOCK_Float", "Custom Property")

    def draw_buttons(self, context, layout):
        layout.prop(self, "target_object", text="")
        layout.prop(self, "custom_prop_name", text="Prop", icon="PROPERTIES")


class _PropertyTarget:
    """Shared by Property Input / Output: any ID + data path (+ array index)."""

    def get_target(self):
        return getattr(self, "id_" + self.id_type.lower(), None)

    def draw_target(self, layout):
        row = layout.row(align=True)
        row.prop(self, "id_type", text="", icon_only=True)
        row.prop(self, "id_" + self.id_type.lower(), text="")
        layout.prop(self, "data_path", text="", icon="RNA")
        layout.prop(self, "index")
        id_data = self.get_target()
        if id_data is not None and self.data_path.strip() and resolve_value(id_data, self.data_path.strip()) is None:
            layout.label(text="Path not found", icon="ERROR")


def _add_target_props(cls):
    ann = cls.__annotations__
    ann["id_type"] = EnumProperty(name="ID Type", items=ID_TYPE_ITEMS, default="OBJECT",
                                  update=on_graph_value_changed)
    for t, label, _coll, id_cls, _icon in ID_TYPES:
        ann["id_" + t.lower()] = PointerProperty(name=label, type=id_cls, update=on_graph_value_changed)
    ann["data_path"] = StringProperty(
        name="Data Path",
        description="Path from the ID to the property, e.g. location, energy, modifiers[\"Bevel\"].width or [\"my_prop\"]",
        default="", update=on_graph_value_changed)
    ann["index"] = IntProperty(
        name="Index", description="Array component to use (-1 = the whole vector)",
        default=-1, min=-1, max=31, update=on_graph_value_changed)
    return cls


@_add_target_props
class VPL_ND_PropertyInput(_PropertyTarget, Node, VPLNodeBase):
    bl_idname = "VPL_ND_PropertyInput"
    bl_label = "Property Input"
    bl_icon = "RNA"
    bl_width_default = 200

    def init(self, context):
        self.outputs.new("VPL_SOCK_Float", "Value")
        self.outputs.new("VPL_SOCK_Vector", "Vector")

    def draw_buttons(self, context, layout):
        self.draw_target(layout)


@_add_target_props
class VPL_ND_PropertyOutput(_PropertyTarget, Node, VPLNodeBase):
    bl_idname = "VPL_ND_PropertyOutput"
    bl_label = "Property Output"
    bl_icon = "EXPORT"
    bl_width_default = 200

    def init(self, context):
        self.inputs.new("VPL_SOCK_Float", "Value")
        self.inputs.new("VPL_SOCK_Vector", "Vector")

    def draw_buttons(self, context, layout):
        self.draw_target(layout)
        if _is_linked(self.get_target()) and self.get_target() is not None:
            layout.label(text="Linked data: read-only", icon="ERROR")


def _scene_prop_animated(scene, key):
    ad = scene.animation_data
    if ad is None:
        return False
    path = _quote(key)
    if ad.drivers.find(path) is not None:
        return True
    action = ad.action
    if action is None:
        return False
    fcurves = getattr(action, "fcurves", None)  # Blender 4.x
    if fcurves is None:  # Blender 4.4+/5.x layered actions
        fcurves = [fc for layer in action.layers for strip in layer.strips
                   for bag in strip.channelbags for fc in bag.fcurves]
    return any(fc.data_path == path for fc in fcurves)


def _slider_label_changed(self, context):
    """Rename the scene property with the label, unless keyframes or
    compiled drivers already point at the old name."""
    old = self.prop_key
    tree = _tree_of(self)
    if old and (tree is not None and tree.compiled_record
                or any(_scene_prop_animated(s, old) for s in bpy.data.scenes)):
        return
    _assign_slider_key(self)
    new = self.prop_key
    if not old or new == old:
        return
    for scene in bpy.data.scenes:
        if old in scene:
            scene[new] = scene[old]
            del scene[old]
            _sync_slider_ui(self, scene)


def _slider_range_changed(self, context):
    scene = getattr(context, "scene", None)
    if scene is not None and self.prop_key in scene:
        lo, hi = _slider_range(self)
        _sync_slider_ui(self, scene)
        val = scene[self.prop_key]
        if isinstance(val, (int, float)) and not lo <= val <= hi:
            scene[self.prop_key] = float(max(lo, min(hi, val)))
    on_graph_value_changed(self, context)


class VPL_ND_UserSlider(Node, VPLNodeBase):
    bl_idname = "VPL_ND_UserSlider"
    bl_label = "User Slider"
    bl_icon = "SETTINGS"

    slider_name: StringProperty(
        name="Label",
        default="Control Slider",
        update=_slider_label_changed,
    )
    prop_key: StringProperty(
        name="Scene Property",
        description="Scene custom property that stores this slider's value (keyframable)",
        default="",
    )
    # Value storage of 1.0.x files; read once to seed the scene property.
    value: FloatProperty(name="Value (1.0)", default=0.0, options={"HIDDEN"})
    min_value: FloatProperty(
        name="Min",
        default=0.0,
        update=_slider_range_changed,
    )
    max_value: FloatProperty(
        name="Max",
        default=1.0,
        update=_slider_range_changed,
    )

    def init(self, context):
        self.outputs.new("VPL_SOCK_Float", "Value")
        _assign_slider_key(self)

    def copy(self, node):
        old_key = node.prop_key
        _assign_slider_key(self)
        for scene in bpy.data.scenes:
            if old_key in scene and isinstance(scene[old_key], (int, float)):
                scene[self.prop_key] = float(scene[old_key])
                _sync_slider_ui(self, scene)

    def draw_buttons(self, context, layout):
        layout.prop(self, "slider_name", text="")
        scene = context.scene
        if self.prop_key in scene:
            layout.prop(scene, _quote(self.prop_key), text="Value", slider=True)
        else:
            layout.label(text="Value appears after the first update")
        row = layout.row(align=True)
        row.prop(self, "min_value", text="Min")
        row.prop(self, "max_value", text="Max")


class VPL_ND_TimeInput(Node, VPLNodeBase):
    bl_idname = "VPL_ND_TimeInput"
    bl_label = "Scene Time"
    bl_icon = "TIME"

    def init(self, context):
        self.outputs.new("VPL_SOCK_Float", "Frame")
        self.outputs.new("VPL_SOCK_Float", "Seconds")


class VPL_ND_SeparateXYZ(Node, VPLNodeBase):
    bl_idname = "VPL_ND_SeparateXYZ"
    bl_label = "Separate XYZ"
    bl_icon = "DRIVER_TRANSFORM"

    def init(self, context):
        self.inputs.new("VPL_SOCK_Vector", "Vector")
        self.outputs.new("VPL_SOCK_Float", "X")
        self.outputs.new("VPL_SOCK_Float", "Y")
        self.outputs.new("VPL_SOCK_Float", "Z")


class VPL_ND_CombineXYZ(Node, VPLNodeBase):
    bl_idname = "VPL_ND_CombineXYZ"
    bl_label = "Combine XYZ"
    bl_icon = "DRIVER_TRANSFORM"

    def init(self, context):
        self.inputs.new("VPL_SOCK_Float", "X")
        self.inputs.new("VPL_SOCK_Float", "Y")
        self.inputs.new("VPL_SOCK_Float", "Z")
        self.outputs.new("VPL_SOCK_Vector", "Vector")


def _enum_label(node, prop):
    return node.bl_rna.properties[prop].enum_items[getattr(node, prop)].name


class VPL_ND_Math(Node, VPLNodeBase):
    bl_idname = "VPL_ND_Math"
    bl_label = "Math"
    bl_icon = "FORCE_HARMONIC"

    operation: EnumProperty(
        name="Operation",
        items=[
            ("ADD", "Add", "A + B"),
            ("SUBTRACT", "Subtract", "A - B"),
            ("MULTIPLY", "Multiply", "A * B"),
            ("DIVIDE", "Divide", "A / B"),
            ("SIN", "Sine", "sin(A)"),
            ("COS", "Cosine", "cos(A)"),
            ("ABS", "Absolute", "abs(A)"),
            ("POWER", "Power", "A ^ B"),
            ("MODULO", "Modulo", "A mod B"),
            ("MIN", "Minimum", "min(A, B)"),
            ("MAX", "Maximum", "max(A, B)"),
        ],
        default="MULTIPLY",
        update=on_graph_value_changed,
    )

    def init(self, context):
        self.inputs.new("VPL_SOCK_Float", "A")
        self.inputs.new("VPL_SOCK_Float", "B")
        self.outputs.new("VPL_SOCK_Float", "Result")

    def draw_buttons(self, context, layout):
        layout.prop(self, "operation", text="")

    def draw_label(self):
        return _enum_label(self, "operation")


class VPL_ND_RangeMap(Node, VPLNodeBase):
    bl_idname = "VPL_ND_RangeMap"
    bl_label = "Range Mapper"
    bl_icon = "NORMALIZE_FCURVES"

    clamp: BoolProperty(
        name="Clamp Output",
        default=True,
        update=on_graph_value_changed,
    )

    def init(self, context):
        self.inputs.new("VPL_SOCK_Float", "Value")
        self.inputs.new("VPL_SOCK_Float", "In Min").default_value = 0.0
        self.inputs.new("VPL_SOCK_Float", "In Max").default_value = 1.0
        self.inputs.new("VPL_SOCK_Float", "Out Min").default_value = 0.0
        self.inputs.new("VPL_SOCK_Float", "Out Max").default_value = math.radians(90.0)
        self.outputs.new("VPL_SOCK_Float", "Result")

    def draw_buttons(self, context, layout):
        layout.prop(self, "clamp")


class VPL_ND_Distance(Node, VPLNodeBase):
    bl_idname = "VPL_ND_Distance"
    bl_label = "Distance"
    bl_icon = "DRIVER_DISTANCE"

    def init(self, context):
        self.inputs.new("VPL_SOCK_Vector", "Vector A")
        self.inputs.new("VPL_SOCK_Vector", "Vector B")
        self.outputs.new("VPL_SOCK_Float", "Distance")


class VPL_ND_SpringLag(Node, VPLNodeBase):
    bl_idname = "VPL_ND_SpringLag"
    bl_label = "Spring Lag"
    bl_icon = "FORCE_HARMONIC"

    def init(self, context):
        self.inputs.new("VPL_SOCK_Float", "Value")
        self.inputs.new("VPL_SOCK_Float", "Delay").default_value = 0.3
        self.inputs.new("VPL_SOCK_Float", "Overshoot").default_value = 0.3
        self.outputs.new("VPL_SOCK_Float", "Result")

    def draw_buttons(self, context, layout):
        col = layout.column(align=True)
        col.scale_y = 0.8
        col.label(text="Delay: seconds to settle", icon="INFO")
        col.label(text="Overshoot: 0 = none, 1 = wobble")


class VPL_ND_Compare(Node, VPLNodeBase):
    bl_idname = "VPL_ND_Compare"
    bl_label = "Compare"
    bl_icon = "ARROW_LEFTRIGHT"

    operation: EnumProperty(
        name="Operation",
        items=[
            ("GREATER", "Greater Than", "1 when A > B"),
            ("LESS", "Less Than", "1 when A < B"),
            ("GREATER_EQUAL", "Greater or Equal", "1 when A >= B"),
            ("LESS_EQUAL", "Less or Equal", "1 when A <= B"),
            ("EQUAL", "Equal", "1 when A and B are within Epsilon"),
            ("NOT_EQUAL", "Not Equal", "1 when A and B differ by more than Epsilon"),
        ],
        default="GREATER",
        update=on_graph_value_changed,
    )

    def init(self, context):
        self.inputs.new("VPL_SOCK_Float", "A")
        self.inputs.new("VPL_SOCK_Float", "B")
        self.inputs.new("VPL_SOCK_Float", "Epsilon").default_value = 0.001
        self.outputs.new("VPL_SOCK_Float", "Result")

    def draw_buttons(self, context, layout):
        layout.prop(self, "operation", text="")

    def draw_label(self):
        return _enum_label(self, "operation")


def _switch_type_changed(self, context):
    # Looping instead of inputs[name]: Blender 5.x name lookup skips disabled sockets.
    vec = self.data_type == "VECTOR"
    for sock in list(self.inputs) + list(self.outputs):
        if sock.name == "Switch":
            continue
        sock.enabled = (sock.bl_idname == "VPL_SOCK_Vector") == vec
    on_graph_value_changed(self, context)


class VPL_ND_Switch(Node, VPLNodeBase):
    bl_idname = "VPL_ND_Switch"
    bl_label = "Switch"
    bl_icon = "UV_SYNC_SELECT"

    data_type: EnumProperty(
        name="Type",
        items=[("FLOAT", "Float", "Switch between two numbers"),
               ("VECTOR", "Vector", "Switch between two vectors")],
        default="FLOAT",
        update=_switch_type_changed,
    )

    def init(self, context):
        self.inputs.new("VPL_SOCK_Float", "Switch")
        self.inputs.new("VPL_SOCK_Float", "False")
        self.inputs.new("VPL_SOCK_Float", "True").default_value = 1.0
        self.inputs.new("VPL_SOCK_Vector", "False Vector")
        self.inputs.new("VPL_SOCK_Vector", "True Vector")
        self.outputs.new("VPL_SOCK_Float", "Result")
        self.outputs.new("VPL_SOCK_Vector", "Vector")
        _switch_type_changed(self, context)

    def draw_buttons(self, context, layout):
        layout.prop(self, "data_type", text="")
        layout.label(text="True when Switch > 0.5")


class VPL_ND_ObjectOutput(Node, VPLNodeBase):
    bl_idname = "VPL_ND_ObjectOutput"
    bl_label = "Object Output"
    bl_icon = "EXPORT"

    target_object: PointerProperty(
        name="Target",
        type=bpy.types.Object,
        update=on_graph_value_changed,
    )
    custom_prop_name: StringProperty(
        name="Property",
        description="Optional custom property key to write onto the target object",
        default="",
        update=on_graph_value_changed,
    )

    def init(self, context):
        self.inputs.new("VPL_SOCK_Vector", "Location")
        self.inputs.new("VPL_SOCK_Vector", "Rotation")
        self.inputs.new("VPL_SOCK_Vector", "Scale")
        self.inputs.new("VPL_SOCK_Float", "Light Energy")
        self.inputs.new("VPL_SOCK_Float", "Custom Property")

    def draw_buttons(self, context, layout):
        layout.prop(self, "target_object", text="")
        layout.prop(self, "custom_prop_name", text="Prop", icon="PROPERTIES")
        obj = self.target_object
        if not obj:
            return
        if _is_linked(obj):
            layout.label(text="Linked object: read-only", icon="ERROR")
        elif obj.rotation_mode in {"QUATERNION", "AXIS_ANGLE"} and self.inputs["Rotation"].is_linked:
            layout.label(text="Rotation needs an Euler mode", icon="ERROR")


# ---------------------------------------------------------------------------
# Node Add Menu (Shift+A in Parameter Linker Editor)
# ---------------------------------------------------------------------------

def _add_node_op(layout, node_type, label, icon="NONE"):
    op = layout.operator("node.add_node", text=label, icon=icon)
    op.type = node_type
    op.use_transform = True


class VPL_MT_AddInput(Menu):
    bl_idname = "VPL_MT_AddInput"
    bl_label = "Input"

    def draw(self, context):
        _add_node_op(self.layout, "VPL_ND_ObjectInput", "Object Input")
        _add_node_op(self.layout, "VPL_ND_PropertyInput", "Property Input")
        _add_node_op(self.layout, "VPL_ND_UserSlider", "User Slider")
        _add_node_op(self.layout, "VPL_ND_TimeInput", "Scene Time")


class VPL_MT_AddVector(Menu):
    bl_idname = "VPL_MT_AddVector"
    bl_label = "Vector"

    def draw(self, context):
        _add_node_op(self.layout, "VPL_ND_SeparateXYZ", "Separate XYZ")
        _add_node_op(self.layout, "VPL_ND_CombineXYZ", "Combine XYZ")
        _add_node_op(self.layout, "VPL_ND_Distance", "Distance")


class VPL_MT_AddMath(Menu):
    bl_idname = "VPL_MT_AddMath"
    bl_label = "Math & Logic"

    def draw(self, context):
        _add_node_op(self.layout, "VPL_ND_Math", "Math")
        _add_node_op(self.layout, "VPL_ND_RangeMap", "Range Mapper")
        _add_node_op(self.layout, "VPL_ND_SpringLag", "Spring Lag")
        self.layout.separator()
        _add_node_op(self.layout, "VPL_ND_Compare", "Compare")
        _add_node_op(self.layout, "VPL_ND_Switch", "Switch")


class VPL_MT_AddOutput(Menu):
    bl_idname = "VPL_MT_AddOutput"
    bl_label = "Output"

    def draw(self, context):
        _add_node_op(self.layout, "VPL_ND_ObjectOutput", "Object Output")
        _add_node_op(self.layout, "VPL_ND_PropertyOutput", "Property Output")


def draw_vpl_add_menu(self, context):
    space = getattr(context, "space_data", None)
    if not space or getattr(space, "tree_type", "") != TREE_IDNAME:
        return
    layout = self.layout
    layout.menu("VPL_MT_AddInput", icon="IMPORT")
    layout.menu("VPL_MT_AddVector", icon="DRIVER_TRANSFORM")
    layout.menu("VPL_MT_AddMath", icon="FORCE_HARMONIC")
    layout.menu("VPL_MT_AddOutput", icon="EXPORT")


# ---------------------------------------------------------------------------
# Right-click "Send to Parameter Linker"
# ---------------------------------------------------------------------------

def _embedded_owner(tree):
    """Material/World/Light/... that owns an embedded node tree."""
    for coll in ("materials", "worlds", "lights", "scenes", "textures", "linestyles"):
        for owner in getattr(bpy.data, coll, ()):
            if getattr(owner, "node_tree", None) == tree:
                return owner
    return None


def button_target(context):
    """(id_type, id, data_path, index, size) for the button under the cursor, or None."""
    info = getattr(context, "property", None)
    if not info or len(info) < 3:
        return None
    ptr, prop_path, index = info[0], info[1], info[2]
    id_data = getattr(ptr, "id_data", None)
    if id_data is None or not prop_path:
        return None
    rna = ptr.bl_rna.properties.get(prop_path) if hasattr(ptr, "bl_rna") else None
    if rna is not None and rna.type not in {"FLOAT", "INT", "BOOLEAN"}:
        return None
    try:
        full = prop_path if ptr == id_data else ptr.path_from_id(prop_path)
    except (ValueError, TypeError, AttributeError):
        return None
    if isinstance(id_data, bpy.types.NodeTree) and id_data.is_embedded_data:
        owner = _embedded_owner(id_data)
        if owner is None:
            return None
        id_data, full = owner, "node_tree." + full
    id_type = id_type_of(id_data)
    value = resolve_value(id_data, full)
    if id_type is None or value is None:
        return None
    size = len(value) if _is_vector(value) else 0
    return id_type, id_data, full, (index if size else -1), size


def _target_tree(context):
    screen = getattr(context, "screen", None)
    for area in (screen.areas if screen else ()):
        if area.type == "NODE_EDITOR":
            tree = getattr(area.spaces.active, "node_tree", None)
            if tree is not None and tree.bl_idname == TREE_IDNAME:
                return tree
    trees = [ng for ng in bpy.data.node_groups if ng.bl_idname == TREE_IDNAME and not ng.library]
    return trees[-1] if trees else None


def _show_tree(context, tree):
    screen = getattr(context, "screen", None)
    for area in (screen.areas if screen else ()):
        if area.type == "NODE_EDITOR":
            space = area.spaces.active
            space.tree_type = TREE_IDNAME
            space.node_tree = tree
            return True
    return False


class VPL_OT_SendToLinker(Operator):
    bl_idname = "visual_parameter_linker.send_to_linker"
    bl_label = "Send to Parameter Linker"
    bl_description = "Add a Property Input or Output node for this property to a Parameter Linker graph"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    mode: EnumProperty(items=[("INPUT", "Input", ""), ("OUTPUT", "Output", "")], default="INPUT")
    id_type: EnumProperty(items=ID_TYPE_ITEMS, default="OBJECT")
    id_name: StringProperty()
    data_path: StringProperty()
    index: IntProperty(default=-1, min=-1)

    def execute(self, context):
        id_data = find_id(self.id_type, self.id_name)
        if id_data is None:
            self.report({"ERROR"}, f"Could not find '{self.id_name}'")
            return {"CANCELLED"}
        if self.mode == "OUTPUT" and _is_linked(id_data):
            self.report({"ERROR"}, f"'{id_data.name}' is linked from another file and cannot be driven")
            return {"CANCELLED"}

        tree = _target_tree(context) or bpy.data.node_groups.new("Parameter_Rig", TREE_IDNAME)
        active = tree.nodes.active if tree.nodes.active and tree.nodes.active.select else None
        xs = [n.location.x for n in tree.nodes] or [0.0]
        ys = [n.location.y for n in tree.nodes] or [0.0]

        is_input = self.mode == "INPUT"
        node = tree.nodes.new("VPL_ND_PropertyInput" if is_input else "VPL_ND_PropertyOutput")
        node.id_type = self.id_type
        setattr(node, "id_" + self.id_type.lower(), id_data)
        node.data_path = self.data_path
        node.index = self.index
        suffix = f"[{self.index}]" if self.index >= 0 else ""
        node.label = f"{id_data.name}: {self.data_path}{suffix}"[:60]

        is_vec = _is_vector(resolve_value(id_data, self.data_path)) and self.index < 0
        sock_name = "Vector" if is_vec else "Value"
        if active is not None:
            node.location = (active.location.x + (-260 if is_input else 260), active.location.y)
            # Pre-wire to the selected node when there is a free matching socket.
            if is_input:
                free = [s for s in active.inputs if s.enabled and not s.is_linked]
                match = [s for s in free if (s.bl_idname == "VPL_SOCK_Vector") == is_vec] or free
                if match:
                    tree.links.new(node.outputs[sock_name], match[0])
            else:
                outs = [s for s in active.outputs if s.enabled]
                match = [s for s in outs if (s.bl_idname == "VPL_SOCK_Vector") == is_vec] or outs
                if match:
                    tree.links.new(match[0], node.inputs[sock_name])
        else:
            node.location = (min(xs) - 260, sum(ys) / len(ys)) if is_input else (max(xs) + 260, sum(ys) / len(ys))

        for n in tree.nodes:
            n.select = False
        node.select = True
        tree.nodes.active = node

        shown = _show_tree(context, tree)
        where = "" if shown else " (open a Node Editor and pick Parameter Linker to see it)"
        self.report({"INFO"}, f"Added {node.bl_label} for {node.label} to '{tree.name}'{where}")
        evaluate_all_parameter_trees(context.scene)
        return {"FINISHED"}


def draw_send_to_menu(self, context):
    try:
        target = button_target(context)
    except Exception:
        return
    if target is None:
        return
    id_type, id_data, path, index, size = target
    layout = self.layout
    layout.separator()
    entries = [("INPUT", "Send to Parameter Linker: Input", "IMPORT", index)]
    if size and index >= 0:
        entries.append(("INPUT", "Send to Parameter Linker: Input (All)", "IMPORT", -1))
    if not _is_linked(id_data):
        entries.append(("OUTPUT", "Send to Parameter Linker: Output", "EXPORT", index))
        if size and index >= 0:
            entries.append(("OUTPUT", "Send to Parameter Linker: Output (All)", "EXPORT", -1))
    for mode, text, icon, idx in entries:
        op = layout.operator(VPL_OT_SendToLinker.bl_idname, text=text, icon=icon)
        op.mode = mode
        op.id_type = id_type
        op.id_name = id_data.name
        op.data_path = path
        op.index = idx


# ---------------------------------------------------------------------------
# Operators & 3D Viewport Custom Slider Panel
# ---------------------------------------------------------------------------

class VPL_OT_CreateStarterRig(Operator):
    bl_idname = "visual_parameter_linker.create_starter_rig"
    bl_label = "Create Parameter Rig"
    bl_description = (
        "Create a new Parameter Linker node tree pre-wired with a User Slider "
        "and Range Mapper that spins the active object"
    )
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        ng = bpy.data.node_groups.new("Parameter_Rig", TREE_IDNAME)
        ng.is_enabled = False  # no half-built evaluation while nodes are added

        target = context.active_object
        if _is_linked(target):
            target = None
        start = tuple(target.rotation_euler) if target else (0.0, 0.0, 0.0)

        slider = ng.nodes.new("VPL_ND_UserSlider")
        slider.location = (-400, 100)
        slider.slider_name = "Spin Control"

        # Slider at 0 keeps the object's current rotation; at 1 it has
        # turned a full 360 degrees around Z.
        mapper = ng.nodes.new("VPL_ND_RangeMap")
        mapper.location = (-140, 100)
        mapper.inputs["Out Min"].default_value = start[2]
        mapper.inputs["Out Max"].default_value = start[2] + math.radians(360.0)

        comb = ng.nodes.new("VPL_ND_CombineXYZ")
        comb.location = (120, 100)
        comb.inputs["X"].default_value = start[0]
        comb.inputs["Y"].default_value = start[1]

        out = ng.nodes.new("VPL_ND_ObjectOutput")
        out.location = (360, 100)
        if target:
            out.target_object = target

        ng.links.new(slider.outputs["Value"], mapper.inputs["Value"])
        ng.links.new(mapper.outputs["Result"], comb.inputs["Z"])
        ng.links.new(comb.outputs["Vector"], out.inputs["Rotation"])

        _show_tree(context, ng)
        ng.is_enabled = True
        evaluate_all_parameter_trees(context.scene)
        self.report({"INFO"}, f"Created '{ng.name}' — open a Parameter Linker editor to customize nodes")
        return {"FINISHED"}


class VPL_OT_EvaluateNow(Operator):
    bl_idname = "visual_parameter_linker.evaluate_now"
    bl_label = "Force Evaluate Graphs"
    bl_description = "Immediately evaluate all active Parameter Linker graphs"

    def execute(self, context):
        evaluate_all_parameter_trees(context.scene)
        return {"FINISHED"}


def _tree_from_name(name):
    ng = bpy.data.node_groups.get(name)
    return ng if ng is not None and ng.bl_idname == TREE_IDNAME else None


class VPL_OT_CompileDrivers(Operator):
    bl_idname = "visual_parameter_linker.compile_drivers"
    bl_label = "Compile to Drivers"
    bl_description = (
        "Turn this graph's output chains into native Blender drivers. They run without "
        "Python and keep working when the extension is disabled or the file is shared"
    )
    bl_options = {"REGISTER", "UNDO"}

    tree_name: StringProperty()

    def execute(self, context):
        tree = _tree_from_name(self.tree_name)
        if tree is None:
            self.report({"ERROR"}, "Parameter Linker graph not found")
            return {"CANCELLED"}
        evaluate_all_parameter_trees(context.scene)  # make sure slider properties exist
        record = compile_tree(tree, context.scene)
        n, skipped = len(record["drivers"]), record["skipped"]
        for line in skipped:
            self.report({"WARNING"}, line)
        if not n and not skipped:
            self.report({"WARNING"}, f"'{tree.name}' has no linked outputs to compile")
            return {"CANCELLED"}
        msg = f"'{tree.name}': {n} native driver{'s' if n != 1 else ''}"
        if skipped:
            msg += f", {len(skipped)} output{'s' if len(skipped) != 1 else ''} kept live (see Info log)"
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class VPL_OT_RemoveDrivers(Operator):
    bl_idname = "visual_parameter_linker.remove_drivers"
    bl_label = "Remove Compiled Drivers"
    bl_description = "Delete the drivers made by Compile to Drivers and go back to live evaluation"
    bl_options = {"REGISTER", "UNDO"}

    tree_name: StringProperty()

    def execute(self, context):
        tree = _tree_from_name(self.tree_name)
        if tree is None:
            return {"CANCELLED"}
        n = remove_compiled_drivers(tree)
        evaluate_all_parameter_trees(context.scene)
        self.report({"INFO"}, f"Removed {n} driver{'s' if n != 1 else ''} from '{tree.name}'")
        return {"FINISHED"}


def draw_compile_controls(layout, tree):
    data = _load_record(tree)
    row = layout.row(align=True)
    if data["drivers"] or data["props"]:
        op = row.operator(VPL_OT_CompileDrivers.bl_idname, text="Recompile", icon="FILE_REFRESH")
        op.tree_name = tree.name
        op = row.operator(VPL_OT_RemoveDrivers.bl_idname, text="", icon="TRASH")
        op.tree_name = tree.name
        col = layout.column(align=True)
        col.scale_y = 0.8
        col.label(text=f"{len(data['drivers'])} native drivers", icon="DECORATE_DRIVER")
        if data["skipped"]:
            col.label(text=f"{len(data['skipped'])} outputs still live", icon="INFO")
        if tree.compile_dirty:
            col.alert = True
            col.label(text="Graph changed: recompile", icon="ERROR")
    else:
        op = row.operator(VPL_OT_CompileDrivers.bl_idname, icon="DECORATE_DRIVER")
        op.tree_name = tree.name


class VPL_PT_ViewportSliders(Panel):
    bl_label = "Parameter Linker"
    bl_idname = "VPL_PT_ViewportSliders"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Param Linker"

    def draw(self, context):
        layout = self.layout
        scene = context.scene

        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator("visual_parameter_linker.create_starter_rig", icon="NODETREE")
        row.operator("visual_parameter_linker.evaluate_now", text="", icon="FILE_REFRESH")

        trees = [ng for ng in bpy.data.node_groups if ng.bl_idname == TREE_IDNAME]
        if not trees:
            box = layout.box()
            box.label(text="No Parameter Linker graphs yet.", icon="INFO")
            return

        for ng in trees:
            box = layout.box()
            header = box.row(align=True)
            header.prop(ng, "is_enabled", text="")
            header.label(text=ng.name, icon="DRIVER")

            sliders = [n for n in ng.nodes if n.bl_idname == "VPL_ND_UserSlider"]
            if sliders:
                col = box.column(align=True)
                col.enabled = ng.is_enabled
                for s_node in sliders:
                    label = s_node.slider_name.strip() or s_node.name
                    if s_node.prop_key in scene:
                        col.prop(scene, _quote(s_node.prop_key), text=label, slider=True)
                    else:
                        col.label(text=f"{label}: waiting for first update")
            else:
                sub = box.row()
                sub.enabled = False
                sub.label(text="Add User Slider nodes in graph to control here.")

            draw_compile_controls(box, ng)


class VPL_PT_NodeEditor(Panel):
    bl_label = "Parameter Linker"
    bl_idname = "VPL_PT_NodeEditor"
    bl_space_type = "NODE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Parameter Linker"

    @classmethod
    def poll(cls, context):
        space = context.space_data
        return space and space.tree_type == TREE_IDNAME and space.node_tree is not None

    def draw(self, context):
        tree = context.space_data.node_tree
        self.layout.prop(tree, "is_enabled")
        draw_compile_controls(self.layout, tree)
        data = _load_record(tree)
        if data["skipped"]:
            box = self.layout.box()
            box.label(text="Kept live:")
            col = box.column(align=True)
            col.scale_y = 0.8
            for line in data["skipped"]:
                col.label(text=line)


# ---------------------------------------------------------------------------
# App Handlers & Registration
# ---------------------------------------------------------------------------

@persistent
def _on_frame_change(scene, depsgraph=None):
    evaluate_all_parameter_trees(scene, frame_changed=True)


def _is_own_echo(depsgraph):
    """True when this update only reports IDs our last evaluation wrote."""
    if not _self_written or depsgraph is None or not depsgraph.updates:
        return False
    for update in depsgraph.updates:
        id_data = getattr(update.id, "original", update.id)
        if id_data.as_pointer() not in _self_written:
            return False
    return True


@persistent
def _on_depsgraph_update(scene, depsgraph=None):
    if _is_own_echo(depsgraph):
        _self_written.clear()
        return
    evaluate_all_parameter_trees(scene)


@persistent
def _on_load_post(*_args):
    _self_written.clear()
    _spring_state.clear()
    _record_cache.clear()


CLASSES = (
    VPL_NT_ParameterTree,
    VPL_SOCK_Float,
    VPL_SOCK_Vector,
    VPL_ND_ObjectInput,
    VPL_ND_PropertyInput,
    VPL_ND_UserSlider,
    VPL_ND_TimeInput,
    VPL_ND_SeparateXYZ,
    VPL_ND_CombineXYZ,
    VPL_ND_Math,
    VPL_ND_RangeMap,
    VPL_ND_Distance,
    VPL_ND_SpringLag,
    VPL_ND_Compare,
    VPL_ND_Switch,
    VPL_ND_ObjectOutput,
    VPL_ND_PropertyOutput,
    VPL_MT_AddInput,
    VPL_MT_AddVector,
    VPL_MT_AddMath,
    VPL_MT_AddOutput,
    VPL_OT_CreateStarterRig,
    VPL_OT_EvaluateNow,
    VPL_OT_CompileDrivers,
    VPL_OT_RemoveDrivers,
    VPL_OT_SendToLinker,
    VPL_PT_ViewportSliders,
    VPL_PT_NodeEditor,
)

HANDLERS = (
    (bpy.app.handlers.frame_change_post, _on_frame_change),
    (bpy.app.handlers.depsgraph_update_post, _on_depsgraph_update),
    (bpy.app.handlers.load_post, _on_load_post),
)


_registering = {"active": False}


def register():
    _registering["active"] = True
    try:
        for cls in CLASSES:
            bpy.utils.register_class(cls)
    finally:
        _registering["active"] = False

    bpy.types.NODE_MT_add.append(draw_vpl_add_menu)
    bpy.types.UI_MT_button_context_menu.append(draw_send_to_menu)

    for handler_list, func in HANDLERS:
        if func not in handler_list:
            handler_list.append(func)


def unregister():
    for handler_list, func in HANDLERS:
        if func in handler_list:
            handler_list.remove(func)

    bpy.types.UI_MT_button_context_menu.remove(draw_send_to_menu)
    bpy.types.NODE_MT_add.remove(draw_vpl_add_menu)

    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    _self_written.clear()
    _spring_state.clear()
    _record_cache.clear()
