# SPDX-License-Identifier: GPL-2.0-or-later
"""Builds the per-loft Geometry Nodes tree.

Overview of the generated surface (per spline "strand"):

1. Profiles. Each profile curve is sampled into U points with Sample Curve.
   Before that, every profile is analysed on an even sample: its centre,
   size, winding direction and start point. With Auto Direction a profile
   wound the other way from the one before it is reversed; with Match Start
   Points the start is moved to the point that lines up with the previous
   profile's start. Adaptive U spreads the U samples by curvature, using one
   shared spacing for all profiles so corresponding points stay matched.
2. Rails. Points with the same U index become a "rail" curve through all
   profiles, plus one rail through the profile centres (the spine). The V
   mode picks Catmull-Rom (through every profile), Linear or B-Spline.
3. Shape. Every rail point is turned into coordinates in the spine's local
   frame, optionally morphed from the first to the last profile, twisted,
   tapered, and placed back on the spine or on the rail guide's frame.
4. Grid. A rows x cols grid is placed onto the rail points. Extra rows form
   Fan / Quad Ring caps (with optional rounding); N-gon and Triangle caps are
   filled separately. UVs are written per face corner (sides 0-1, caps as
   their own islands), then Merge by Distance welds seams and poles.

All strands are joined, then flipped, thickened, given materials and shaded.
"""

import math

import bpy

MODIFIER_NAME = "Parametric Loft"
TAPER_NODE = "Loft Taper Curve"
TWIST_NODE = "Loft Twist Curve"
BLEND_NODE = "Loft Morph Curve"
CURVE_NODES = (TAPER_NODE, TWIST_NODE, BLEND_NODE)
UV_NAME = "UVMap"
MARKER_ATTR = "_loft_marker"

# Default falloffs: taper flat at 1 (range 0..2), twist and morph straight ramps.
CURVE_DEFAULTS = {
    TAPER_NODE: ([((0.0, 1.0), "AUTO"), ((1.0, 1.0), "AUTO")], (True, 0.0, 0.0, 1.0, 2.0)),
    TWIST_NODE: ([((0.0, 0.0), "AUTO"), ((1.0, 1.0), "AUTO")], (True, 0.0, 0.0, 1.0, 1.0)),
    BLEND_NODE: ([((0.0, 0.0), "AUTO"), ((1.0, 1.0), "AUTO")], (True, 0.0, 0.0, 1.0, 1.0)),
}

# (name, socket type, default, min, max, subtype, settings attribute)
SOCKETS = (
    ("U Resolution", "NodeSocketInt", 32, 3, 512, "NONE", "u_resolution"),
    ("V Subdivisions", "NodeSocketInt", 1, 0, 6, "NONE", "v_subdivisions"),
    ("Close Profile (U)", "NodeSocketBool", True, None, None, "NONE", "close_u"),
    ("Close Loft (V)", "NodeSocketBool", False, None, None, "NONE", "close_v"),
    ("Cap Start", "NodeSocketBool", True, None, None, "NONE", "cap_start"),
    ("Cap End", "NodeSocketBool", True, None, None, "NONE", "cap_end"),
    ("Cap Rings", "NodeSocketInt", 3, 1, 32, "NONE", "cap_rings"),
    ("Cap Rounding", "NodeSocketFloat", 0.0, 0.0, 1000.0, "DISTANCE", "cap_rounding"),
    ("Twist Angle", "NodeSocketFloat", 0.0, None, None, "ANGLE", "twist_angle"),
    ("Morph First to Last", "NodeSocketBool", False, None, None, "NONE", "morph"),
    ("Auto Direction", "NodeSocketBool", True, None, None, "NONE", "auto_direction"),
    ("Match Start Points", "NodeSocketBool", True, None, None, "NONE", "match_starts"),
    ("Adaptive U", "NodeSocketFloat", 0.0, 0.0, 1.0, "FACTOR", "adaptive_u"),
    ("Path Segments", "NodeSocketInt", 64, 1, 2048, "NONE", "path_segments"),
    ("Thickness", "NodeSocketFloat", 0.0, -1000.0, 1000.0, "DISTANCE", "thickness"),
    ("Pack UVs", "NodeSocketBool", False, None, None, "NONE", "uv_pack"),
    ("Flip Normals", "NodeSocketBool", False, None, None, "NONE", "flip_normals"),
    ("Shade Smooth", "NodeSocketBool", True, None, None, "NONE", "shade_smooth"),
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _active_input(node, name):
    for sock in node.inputs:
        if sock.name == name and sock.enabled:
            return sock
    return node.inputs[name]


def _active_output(node, name):
    for sock in node.outputs:
        if sock.name == name and sock.enabled:
            return sock
    return node.outputs[name]


class _Builder:
    """Keeps node creation and linking readable. Nodes are laid out in a grid."""

    def __init__(self, nt):
        self.nodes = nt.nodes
        self.links = nt.links
        self._count = 0

    def feed(self, sock, value):
        if isinstance(value, bpy.types.NodeSocket):
            self.links.new(value, sock)
        elif value is not None:
            sock.default_value = value

    def node(self, idname, **props):
        n = self.nodes.new(idname)
        self._count += 1
        n.location = ((self._count % 40) * 220, -(self._count // 40) * 320)
        for key, val in props.items():
            setattr(n, key, val)
        return n

    def math(self, op, a, b=None):
        n = self.node("ShaderNodeMath", operation=op)
        self.feed(n.inputs[0], a)
        if b is not None:
            self.feed(n.inputs[1], b)
        return n.outputs[0]

    def vmath(self, op, a, b=None, out="Vector"):
        n = self.node("ShaderNodeVectorMath", operation=op)
        self.feed(n.inputs[0], a)
        if b is not None:
            self.feed(n.inputs["Scale"] if op == "SCALE" else n.inputs[1], b)
        return n.outputs[out]

    def boolean(self, op, a, b=None):
        n = self.node("FunctionNodeBooleanMath", operation=op)
        self.feed(n.inputs[0], a)
        if b is not None:
            self.feed(n.inputs[1], b)
        return n.outputs[0]

    def compare(self, data_type, op, a, b):
        n = self.node("FunctionNodeCompare", data_type=data_type, operation=op)
        self.feed(_active_input(n, "A"), a)
        self.feed(_active_input(n, "B"), b)
        return n.outputs["Result"]

    def switch(self, input_type, cond, if_false, if_true):
        n = self.node("GeometryNodeSwitch", input_type=input_type)
        self.feed(n.inputs["Switch"], cond)
        self.feed(n.inputs["False"], if_false)
        self.feed(n.inputs["True"], if_true)
        return n.outputs["Output"]

    def position(self):
        return self.node("GeometryNodeInputPosition").outputs["Position"]

    def index(self):
        return self.node("GeometryNodeInputIndex").outputs["Index"]

    def combine(self, x=0.0, y=0.0, z=0.0):
        n = self.node("ShaderNodeCombineXYZ")
        self.feed(n.inputs["X"], x)
        self.feed(n.inputs["Y"], y)
        self.feed(n.inputs["Z"], z)
        return n.outputs["Vector"]

    def separate(self, vec):
        n = self.node("ShaderNodeSeparateXYZ")
        self.feed(n.inputs["Vector"], vec)
        return n.outputs

    def sample(self, data_type, geometry, value, index):
        n = self.node("GeometryNodeSampleIndex", data_type=data_type, domain="POINT")
        self.feed(n.inputs["Geometry"], geometry)
        self.feed(_active_input(n, "Value"), value)
        self.feed(n.inputs["Index"], index)
        return _active_output(n, "Value")

    def store(self, data_type, geometry, name, value, domain="POINT", selection=None):
        n = self.node("GeometryNodeStoreNamedAttribute", data_type=data_type, domain=domain)
        self.feed(n.inputs["Geometry"], geometry)
        n.inputs["Name"].default_value = name
        self.feed(_active_input(n, "Value"), value)
        if selection is not None:
            self.feed(n.inputs["Selection"], selection)
        return n.outputs["Geometry"]

    def named(self, data_type, name):
        n = self.node("GeometryNodeInputNamedAttribute", data_type=data_type)
        n.inputs["Name"].default_value = name
        return _active_output(n, "Attribute")

    def remove_attrs(self, geometry, *names):
        for name in names:
            n = self.node("GeometryNodeRemoveAttribute")
            self.feed(n.inputs["Geometry"], geometry)
            n.inputs["Name"].default_value = name
            geometry = n.outputs["Geometry"]
        return geometry

    def single(self, data_type, geometry, field, stat="Mean"):
        """Reduce a field over a point geometry to one value."""
        n = self.node("GeometryNodeAttributeStatistic", data_type=data_type, domain="POINT")
        self.feed(n.inputs["Geometry"], geometry)
        self.feed(_active_input(n, "Attribute"), field)
        return _active_output(n, stat)

    def points(self, count, position=None):
        n = self.node("GeometryNodePoints")
        self.feed(n.inputs["Count"], count)
        if position is not None:
            self.feed(n.inputs["Position"], position)
        return n.outputs["Points"]

    def sample_curve(self, curves, factor=None, length=None, value=None, curve_index=0):
        mode = "LENGTH" if length is not None else "FACTOR"
        n = self.node("GeometryNodeSampleCurve", mode=mode, data_type="FLOAT")
        if hasattr(n, "use_all_curves"):
            n.use_all_curves = False
        self.feed(n.inputs["Curves"], curves)
        if length is not None:
            self.feed(n.inputs["Length"], length)
        else:
            self.feed(n.inputs["Factor"], factor)
        if value is not None:
            self.feed(_active_input(n, "Value"), value)
        self.feed(n.inputs["Curve Index"], curve_index)
        return n

    def join(self, *geometries):
        n = self.node("GeometryNodeJoinGeometry")
        for geo in geometries:
            self.links.new(geo, n.inputs["Geometry"])
        return n.outputs["Geometry"]

    def merge(self, geometry, distance=0.0001):
        n = self.node("GeometryNodeMergeByDistance")
        self.feed(n.inputs["Geometry"], geometry)
        n.inputs["Distance"].default_value = distance
        return n.outputs["Geometry"]

    def flip(self, mesh, selection=None):
        n = self.node("GeometryNodeFlipFaces")
        self.feed(n.inputs["Mesh"], mesh)
        if selection is not None:
            self.feed(n.inputs["Selection"], selection)
        return n.outputs["Mesh"]

    def float_curve(self, name, saved):
        n = self.node("ShaderNodeFloatCurve")
        n.name = n.label = name
        if saved:
            apply_curve(n, saved["points"], saved["clip"])
        else:
            apply_curve(n, *CURVE_DEFAULTS[name])
        return n


# ---------------------------------------------------------------------------
# Falloff curve helpers (also used by presets and the panel)
# ---------------------------------------------------------------------------

def get_curve_node(loft_obj, name):
    mod = loft_obj.modifiers.get(MODIFIER_NAME) if loft_obj else None
    if not mod or mod.type != "NODES" or not mod.node_group:
        return None
    node = mod.node_group.nodes.get(name)
    return node if node and node.bl_idname == "ShaderNodeFloatCurve" else None


def save_curve(node):
    mapping = node.mapping
    return {
        "points": [(tuple(p.location), p.handle_type) for p in mapping.curves[0].points],
        "clip": (mapping.use_clip, mapping.clip_min_x, mapping.clip_min_y,
                 mapping.clip_max_x, mapping.clip_max_y),
    }


def apply_curve(node, points, clip):
    mapping = node.mapping
    (mapping.use_clip, mapping.clip_min_x, mapping.clip_min_y,
     mapping.clip_max_x, mapping.clip_max_y) = clip
    curve = mapping.curves[0]
    while len(curve.points) > 2:
        curve.points.remove(curve.points[-1])
    for i, (loc, handle) in enumerate(points):
        p = curve.points[i] if i < 2 else curve.points.new(loc[0], loc[1])
        p.location = loc
        p.handle_type = handle
    if hasattr(mapping, "reset_view"):
        mapping.reset_view()
    mapping.update()


def reset_falloff_curve(loft_obj, name):
    node = get_curve_node(loft_obj, name)
    if node is None:
        return False
    apply_curve(node, *CURVE_DEFAULTS[name])
    node.id_data.update_tag()
    loft_obj.update_tag()
    return True


# ---------------------------------------------------------------------------
# Modifier input sync (Blender 4.2 - 5.x)
# ---------------------------------------------------------------------------

def refresh_modifier(mod, nt):
    mod.node_group = None
    mod.node_group = nt


def set_modifier_input(mod, ident, value):
    props = getattr(mod, "properties", None)
    inputs = getattr(props, "inputs", None) if props is not None else None
    if inputs is not None:
        item = getattr(inputs, ident, None)
        if item is not None:
            if item.value != value:
                item.value = value
            return
    try:
        if ident in mod and mod[ident] != value:
            mod[ident] = value
    except TypeError:
        pass


def drive_modifier_inputs(obj, mod, pairs):
    """Drive modifier inputs from the object's own settings, so keyframed
    settings animate in playback and renders (the panel's update callbacks
    only run when a value is edited by hand).

    pairs: (socket name, settings path relative to the object, vector size or 0).
    """
    nt = mod.node_group
    if nt is None:
        return
    idents = {it.name: it.identifier for it in nt.interface.items_tree
              if it.item_type == "SOCKET" and it.in_out == "INPUT"}
    props = getattr(mod, "properties", None)
    inputs = getattr(props, "inputs", None) if props is not None else None
    prefix = f'modifiers["{mod.name}"]'
    ad = obj.animation_data or obj.animation_data_create()
    # Drop drivers left pointing at the sockets of a rebuilt tree.
    for fc in list(ad.drivers):
        if fc.data_path.startswith(prefix):
            try:
                obj.path_resolve(fc.data_path)
            except ValueError:
                ad.drivers.remove(fc)
    have = {(fc.data_path, fc.array_index) for fc in ad.drivers}
    for name, path, size in pairs:
        ident = idents.get(name)
        if ident is None:
            continue
        if inputs is not None and hasattr(inputs, ident):
            dp = f"{prefix}.properties.inputs.{ident}.value"
        else:
            dp = f'{prefix}["{ident}"]'
        for i in range(max(size, 1)):
            if (dp, i if size else 0) in have:
                continue
            try:
                fc = obj.driver_add(dp, i) if size else obj.driver_add(dp)
            except (TypeError, ValueError, RuntimeError):
                break
            drv = fc.driver
            drv.type = "AVERAGE"
            var = drv.variables.new()
            var.type = "SINGLE_PROP"
            var.targets[0].id = obj
            var.targets[0].data_path = f"{path}[{i}]" if size else path


def sync_modifier_inputs(loft_obj):
    """Copy the panel settings onto the Geometry Nodes modifier inputs."""
    if not loft_obj or not hasattr(loft_obj, "parametric_loft"):
        return
    cfg = loft_obj.parametric_loft
    if not cfg.is_loft:
        return
    mod = loft_obj.modifiers.get(MODIFIER_NAME)
    if not mod or mod.type != "NODES" or not mod.node_group:
        return

    socket_map = {
        item.name: item.identifier
        for item in mod.node_group.interface.items_tree
        if item.item_type == "SOCKET" and item.in_out == "INPUT"
    }
    for name, _t, _d, _mn, _mx, _st, attr in SOCKETS:
        ident = socket_map.get(name)
        if ident:
            set_modifier_input(mod, ident, getattr(cfg, attr))
    drive_modifier_inputs(loft_obj, mod, [(name, f"parametric_loft.{attr}", 0)
                                          for name, _t, _d, _mn, _mx, _st, attr in SOCKETS])

    sources = [item.curve for item in cfg.profiles if item.curve]
    if cfg.guide_curve:
        sources.append(cfg.guide_curve)
    for curve in sources:
        if curve != loft_obj:
            curve.hide_viewport = cfg.hide_curves
            curve.hide_render = cfg.hide_curves
    loft_obj.update_tag()


def topology_signature(cfg):
    """Things that need a rebuild when they change outside the add-on's panel."""
    parts = []
    for item in cfg.profiles:
        c = item.curve
        parts.append(f"{c.name}:{len(c.data.splines)}" if c and c.type == "CURVE" else "-")
    g = cfg.guide_curve
    parts.append(f"g:{g.name}" if g else "g:-")
    return "|".join(parts)


# ---------------------------------------------------------------------------
# Tree
# ---------------------------------------------------------------------------

class _Plan:
    """Python-side choices baked into the tree at build time."""

    def __init__(self, cfg):
        self.items = [
            (item.curve, item.reverse, item.start_offset)
            for item in cfg.profiles
            if item.curve is not None and item.curve.type == "CURVE"
        ]
        guide = cfg.guide_curve
        self.guide = guide if (guide and guide.type == "CURVE" and guide.data.splines) else None
        self.sweep = len(self.items) == 1 and self.guide is not None
        self.ok = len(self.items) >= 2 or self.sweep
        counts = [len(c.data.splines) for c, _r, _o in self.items]
        self.strands = min(counts) if counts else 0
        self.cap_style = cfg.cap_style
        self.v_mode = cfg.v_mode
        self.side_material = cfg.side_material
        self.cap_material = cfg.cap_material
        self.n_profiles = 2 if self.sweep else len(self.items)


def rebuild_loft_node_tree(loft_obj):
    """Build or update the Geometry Nodes tree for a Parametric Loft object."""
    if not loft_obj or not hasattr(loft_obj, "parametric_loft"):
        return
    cfg = loft_obj.parametric_loft
    if not cfg.is_loft:
        return

    mod = loft_obj.modifiers.get(MODIFIER_NAME)
    if not mod or mod.type != "NODES":
        mod = loft_obj.modifiers.new(name=MODIFIER_NAME, type="NODES")

    nt = mod.node_group
    if nt is not None and nt.users > 1:
        # Shared with a duplicated loft object: give this loft its own copy.
        nt = nt.copy()
        mod.node_group = nt

    saved = {}
    if nt is not None:
        for name in CURVE_NODES:
            node = nt.nodes.get(name)
            if node is not None and node.bl_idname == "ShaderNodeFloatCurve":
                saved[name] = save_curve(node)
        nt.nodes.clear()
        nt.interface.clear()
    else:
        nt = bpy.data.node_groups.new(f"{loft_obj.name}_GN", "GeometryNodeTree")
        mod.node_group = nt

    nt.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    for name, stype, default, mn, mx, subtype, _attr in SOCKETS:
        sock = nt.interface.new_socket(name=name, in_out="INPUT", socket_type=stype)
        if subtype != "NONE" and hasattr(sock, "subtype"):
            sock.subtype = subtype
        if hasattr(sock, "default_value"):
            sock.default_value = default
        if mn is not None and hasattr(sock, "min_value"):
            sock.min_value = mn
        if mx is not None and hasattr(sock, "max_value"):
            sock.max_value = mx

    b = _Builder(nt)
    g_in = b.node("NodeGroupInput")
    g_out = b.node("NodeGroupOutput")
    S = {name: g_in.outputs[name] for name, *_ in SOCKETS}
    curves = {name: b.float_curve(name, saved.get(name)) for name in CURVE_NODES}

    plan = _Plan(cfg)
    cfg.topo_sig = topology_signature(cfg)

    if not plan.ok or plan.strands == 0:
        refresh_modifier(mod, nt)
        sync_modifier_inputs(loft_obj)
        return

    strands = [_build_strand(b, S, curves, plan, k) for k in range(plan.strands)]
    geo = strands[0] if len(strands) == 1 else b.join(*strands)

    geo = b.switch("GEOMETRY", S["Flip Normals"], geo, b.flip(geo))
    geo = _thickness(b, S, geo)

    capf = b.named("BOOLEAN", "_loft_capf")
    if plan.side_material is not None or plan.cap_material is not None:
        sm = b.node("GeometryNodeSetMaterial")
        b.feed(sm.inputs["Geometry"], geo)
        b.feed(sm.inputs["Selection"], b.boolean("NOT", capf))
        sm.inputs["Material"].default_value = plan.side_material
        geo = sm.outputs["Geometry"]
        if plan.cap_material is not None:
            cm = b.node("GeometryNodeSetMaterial")
            b.feed(cm.inputs["Geometry"], geo)
            b.feed(cm.inputs["Selection"], capf)
            cm.inputs["Material"].default_value = plan.cap_material
            geo = cm.outputs["Geometry"]

    # Flat caps and rims shade flat; rounded ring caps stay smooth.
    if plan.cap_style == "RINGS":
        round_smooth = b.compare("FLOAT", "GREATER_THAN", S["Cap Rounding"], 0.0)
    else:
        round_smooth = False
    smooth_sel = b.boolean("AND", S["Shade Smooth"],
                           b.boolean("OR", b.boolean("NOT", capf), round_smooth))
    shade = b.node("GeometryNodeSetShadeSmooth", domain="FACE")
    b.feed(shade.inputs["Geometry"], geo)
    b.feed(shade.inputs["Shade Smooth"], smooth_sel)
    geo = b.remove_attrs(shade.outputs["Geometry"], "_loft_capf")
    b.links.new(geo, g_out.inputs["Geometry"])

    refresh_modifier(mod, nt)
    sync_modifier_inputs(loft_obj)


def _thickness(b, S, geo):
    th = S["Thickness"]
    ext = b.node("GeometryNodeExtrudeMesh", mode="FACES")
    b.feed(ext.inputs["Mesh"], geo)
    b.feed(ext.inputs["Offset Scale"], th)
    ext.inputs["Individual"].default_value = False
    extruded = b.store("BOOLEAN", ext.outputs["Mesh"], "_loft_capf", True,
                       domain="FACE", selection=ext.outputs["Side"])
    outward = b.join(b.flip(geo), extruded)
    inward = b.join(geo, b.flip(extruded))
    shell = b.switch("GEOMETRY", b.compare("FLOAT", "LESS_THAN", th, 0.0), outward, inward)
    shell = b.merge(shell, 0.00001)
    has = b.compare("FLOAT", "NOT_EQUAL", th, 0.0)
    return b.switch("GEOMETRY", has, geo, shell)


# ---------------------------------------------------------------------------
# One strand (one spline index across all profiles)
# ---------------------------------------------------------------------------

def _build_strand(b, S, curves, plan, k):
    U = S["U Resolution"]
    close_u = S["Close Profile (U)"]
    close_v = S["Close Loft (V)"]
    den = b.switch("INT", close_u, b.math("SUBTRACT", U, 1), U)

    # -- 1a. Analyse each profile on an even sample ---------------------------
    profs = []
    prev = None
    for i, (obj, manual_rev, manual_off) in enumerate(plan.items):
        info = b.node("GeometryNodeObjectInfo", transform_space="RELATIVE")
        info.inputs["Object"].default_value = obj
        geo = info.outputs["Geometry"]

        f_even = b.math("DIVIDE", b.index(), den)
        raw = b.points(U, b.sample_curve(geo, factor=f_even, curve_index=k).outputs["Position"])

        c = b.single("FLOAT_VECTOR", raw, b.position())
        radius = b.single("FLOAT", raw, b.vmath("LENGTH", b.vmath("SUBTRACT", b.position(), c), out="Value"))
        nxt = b.sample("FLOAT_VECTOR", raw, b.position(), b.math("MODULO", b.math("ADD", b.index(), 1), U))
        cross = b.vmath("CROSS_PRODUCT", b.vmath("SUBTRACT", b.position(), c), b.vmath("SUBTRACT", nxt, c))
        newell = b.single("FLOAT_VECTOR", raw, cross, stat="Sum")
        first = b.sample("FLOAT_VECTOR", raw, b.position(), 0)
        last = b.sample("FLOAT_VECTOR", raw, b.position(), b.math("SUBTRACT", U, 1))
        n_raw = b.switch("VECTOR", close_u, b.vmath("SUBTRACT", last, first), newell)
        n_man = b.vmath("SCALE", n_raw, -1.0) if manual_rev else n_raw
        offset = b.math("DIVIDE", float(manual_off), U)

        if prev is None:
            rev = bool(manual_rev)
            n_eff = n_man
            sigma = offset
        else:
            facing_away = b.compare("FLOAT", "LESS_THAN",
                                    b.vmath("DOT_PRODUCT", n_man, prev["n"], out="Value"), 0.0)
            auto = b.boolean("AND", S["Auto Direction"], facing_away)
            rev = b.boolean("NOT", auto) if manual_rev else auto
            n_eff = b.switch("VECTOR", auto, n_man, b.vmath("SCALE", n_man, -1.0))

            d = b.vmath("NORMALIZE", b.vmath("SUBTRACT", prev["start"], prev["c"]))
            query = b.vmath("ADD", c, b.vmath("SCALE", d, radius))
            near = b.node("GeometryNodeSampleNearest", domain="POINT")
            b.feed(near.inputs["Geometry"], raw)
            b.feed(near.inputs["Sample Position"], query)
            j_star = b.single("FLOAT", raw, near.outputs["Index"])
            matched = b.switch("FLOAT", S["Match Start Points"], 0.0, b.math("DIVIDE", j_star, U))
            sigma = b.math("ADD", matched, offset)

        g = _make_param_map(b, close_u, sigma, rev)
        start = b.sample_curve(geo, factor=g(0.0), curve_index=k).outputs["Position"]
        prof = {"geo": geo, "g": g, "c": c, "r": radius, "n": n_eff, "start": start}
        profs.append(prof)
        prev = prof

    # -- 1b. Shared U spacing (even or adaptive) -----------------------------
    f_even = b.math("DIVIDE", b.index(), den)
    F = _adaptive_factors(b, S, profs, U, den, k, f_even)

    # -- 1c. Final samples, tagged for the rails ------------------------------
    parts = []
    for i, p in enumerate(profs):
        pts = b.points(U, b.sample_curve(p["geo"], factor=p["g"](F), curve_index=k).outputs["Position"])
        parts.append(_tag(b, pts, b.index(), i))
        parts.append(_tag(b, b.points(1, p["c"]), U, i))
    if plan.sweep:
        # One profile + guide: a copy one profile-size along its normal gives
        # the spine a direction; the guide mapping then sweeps it.
        p = profs[0]
        shift = b.vmath("SCALE", b.vmath("NORMALIZE", p["n"]), b.math("MAXIMUM", p["r"], 0.001))
        for part, u_val in ((parts[0], b.index()), (parts[1], U)):
            moved = b.node("GeometryNodeSetPosition")
            b.feed(moved.inputs["Geometry"], part)
            b.feed(moved.inputs["Offset"], shift)
            parts.append(_tag(b, moved.outputs["Geometry"], u_val, 1))
    joined = b.join(*parts)

    # -- 2. Rails ------------------------------------------------------------
    p2c = b.node("GeometryNodePointsToCurves")
    b.feed(p2c.inputs["Points"], joined)
    b.feed(p2c.inputs["Curve Group ID"], b.named("INT", "_loft_u"))
    b.feed(p2c.inputs["Weight"], b.named("INT", "_loft_v"))
    # Points to Curves does not promise any curve order: sort by U index so
    # rail k holds column k and the spine (U) is last.
    sort = b.node("GeometryNodeSortElements", domain="CURVE")
    b.feed(sort.inputs["Geometry"], p2c.outputs["Curves"])
    b.feed(sort.inputs["Sort Weight"], b.named("FLOAT", "_loft_u"))
    rails = sort.outputs["Geometry"]

    res = b.math("POWER", 2.0, S["V Subdivisions"])
    if plan.guide is not None:
        spans = max(1, plan.n_profiles - 1)
        res = b.math("MAXIMUM", res, b.math("CEIL", b.math("DIVIDE", S["Path Segments"], float(spans))))

    cyc = b.node("GeometryNodeSetSplineCyclic")
    b.feed(cyc.inputs["Geometry"], rails)
    b.feed(cyc.inputs["Cyclic"], close_v)
    rails = cyc.outputs["Geometry"]

    if plan.v_mode == "LINEAR":
        sub = b.node("GeometryNodeSubdivideCurve")
        b.feed(sub.inputs["Curve"], rails)
        b.feed(sub.inputs["Cuts"], b.math("SUBTRACT", res, 1))
        rails = sub.outputs["Curve"]
    else:
        st = b.node("GeometryNodeCurveSplineType",
                    spline_type="NURBS" if plan.v_mode == "BSPLINE" else "CATMULL_ROM")
        b.feed(st.inputs["Curve"], rails)
        rails = st.outputs["Curve"]
        if plan.v_mode == "BSPLINE":
            rails = b.store("INT8", rails, "knots_mode", 1, domain="CURVE")
            rails = b.store("INT8", rails, "nurbs_order", min(4, plan.n_profiles), domain="CURVE")
        sr = b.node("GeometryNodeSetSplineResolution")
        b.feed(sr.inputs["Geometry"], rails)
        b.feed(sr.inputs["Resolution"], res)
        rails = sr.outputs["Geometry"]

    rails = b.store("FLOAT", rails, "_loft_t", b.node("GeometryNodeSplineParameter").outputs["Factor"])
    c2p = b.node("GeometryNodeCurveToPoints", mode="EVALUATED")
    b.feed(c2p.inputs["Curve"], rails)
    rail_pts = c2p.outputs["Points"]
    tangent, normal = c2p.outputs["Tangent"], c2p.outputs["Normal"]

    dsize = b.node("GeometryNodeAttributeDomainSize", component="POINTCLOUD")
    b.feed(dsize.inputs["Geometry"], rail_pts)
    M = b.math("DIVIDE", dsize.outputs["Point Count"], b.math("ADD", U, 1))

    # -- 3. Shape in the spine frame ------------------------------------------
    loft_pts = _shape(b, S, curves, plan, rail_pts, tangent, normal, U, M)

    # -- 4. Grid, caps, UVs ----------------------------------------------------
    # The grid's faces point inward when the first profile winds the same way
    # the loft travels; flip them so closed lofts face out (positive volume).
    n0 = profs[0]["n"]
    travel = n0 if plan.sweep else b.vmath("SUBTRACT", profs[-1]["c"], profs[0]["c"])
    inward = b.boolean("AND", close_u, b.compare(
        "FLOAT", "GREATER_THAN", b.vmath("DOT_PRODUCT", n0, travel, out="Value"), 0.0))
    return _grid(b, S, plan, loft_pts, U, M, res, inward)


def _tag(b, geo, u_value, v_value):
    geo = b.store("INT", geo, "_loft_u", u_value)
    return b.store("INT", geo, "_loft_v", v_value)


def _make_param_map(b, close_u, sigma, rev):
    """Return f -> curve factor, applying the start shift and direction."""
    def g(f):
        sign = b.switch("FLOAT", rev, 1.0, -1.0)
        closed = b.math("FLOORED_MODULO", b.math("ADD", sigma, b.math("MULTIPLY", f, sign)), 1.0)
        opened = b.switch("FLOAT", rev, f, b.math("SUBTRACT", 1.0, f))
        return b.switch("FLOAT", close_u, opened, closed)
    return g


def _adaptive_factors(b, S, profs, U, den, k, f_even):
    """Shared sample factors: even, or spread by the profiles' curvature."""
    a = S["Adaptive U"]
    kp = b.math("MULTIPLY", U, 8)
    fk = b.math("DIVIDE", b.index(), kp)
    fk1 = b.math("DIVIDE", b.math("ADD", b.index(), 1), kp)
    fk0 = b.math("DIVIDE", b.math("SUBTRACT", b.index(), 1), kp)
    fk2 = b.math("DIVIDE", b.math("ADD", b.index(), 2), kp)
    # Bending is measured from chords between sample positions. Sample Curve
    # interpolates tangents along each segment, which smears a sharp corner
    # over the whole edge, so tangents would make every segment look the same.
    turn = None
    for p in profs:
        def pos(f):
            return b.sample_curve(p["geo"], factor=p["g"](f), curve_index=k).outputs["Position"]
        p0, p1, p2, p3 = pos(fk0), pos(fk), pos(fk1), pos(fk2)

        def bend(a_, b_, c_):
            r0 = b.vmath("SUBTRACT", b_, a_)
            r1 = b.vmath("SUBTRACT", c_, b_)
            d0 = b.vmath("NORMALIZE", r0)
            d1 = b.vmath("NORMALIZE", r1)
            dot = b.math("MINIMUM", b.math("MAXIMUM", b.vmath("DOT_PRODUCT", d0, d1, out="Value"), -1.0), 1.0)
            # Open profiles clamp past their ends, giving a zero chord: no bend.
            short = b.compare("FLOAT", "LESS_THAN", b.math("MINIMUM",
                              b.vmath("LENGTH", r0, out="Value"), b.vmath("LENGTH", r1, out="Value")), 1e-7)
            return b.switch("FLOAT", short, b.math("ARCCOSINE", dot), 0.0)
        # Half the bend at each end of segment fk..fk1.
        ang = b.math("MULTIPLY", b.math("ADD", bend(p0, p1, p2), bend(p1, p2, p3)), 0.5)
        turn = ang if turn is None else b.math("ADD", turn, ang)

    cloud = b.points(b.math("ADD", kp, 1))
    mean_turn = b.single("FLOAT", cloud, turn)
    # Capped so a sharp corner can't pull almost every sample into itself.
    rel = b.math("MINIMUM", b.math("DIVIDE", turn, b.math("ADD", mean_turn, 1e-6)), 6.0)
    w = b.math("ADD", 1.0, b.math("MULTIPLY", b.math("MULTIPLY", a, 4.0), rel))
    w = b.switch("FLOAT", b.compare("FLOAT", "LESS_THAN", b.index(), kp), 0.0, w)
    acc = b.node("GeometryNodeAccumulateField", data_type="FLOAT", domain="POINT")
    b.feed(_active_input(acc, "Value"), w)
    trailing = _active_output(acc, "Trailing")
    total = b.single("FLOAT", cloud, w, stat="Sum")

    helper = b.node("GeometryNodeSetPosition")
    b.feed(helper.inputs["Geometry"], cloud)
    b.feed(helper.inputs["Position"], b.combine(trailing))
    hgeo = b.store("FLOAT", helper.outputs["Geometry"], "_loft_f", fk)
    hc = b.node("GeometryNodePointsToCurves")
    b.feed(hc.inputs["Points"], hgeo)
    b.feed(hc.inputs["Weight"], b.index())

    target = b.math("MULTIPLY", f_even, total)
    hs = b.sample_curve(hc.outputs["Curves"], length=target, value=b.named("FLOAT", "_loft_f"))
    adaptive = _active_output(hs, "Value")
    return b.switch("FLOAT", b.compare("FLOAT", "GREATER_THAN", a, 0.0), f_even, adaptive)


def _frame_local(b, geo, tangent, normal, p_idx, s_idx):
    d = b.vmath("SUBTRACT", b.sample("FLOAT_VECTOR", geo, b.position(), p_idx),
                b.sample("FLOAT_VECTOR", geo, b.position(), s_idx))
    t = b.sample("FLOAT_VECTOR", geo, tangent, s_idx)
    n = b.sample("FLOAT_VECTOR", geo, normal, s_idx)
    bn = b.vmath("CROSS_PRODUCT", t, n)
    return b.combine(b.vmath("DOT_PRODUCT", d, t, out="Value"),
                     b.vmath("DOT_PRODUCT", d, n, out="Value"),
                     b.vmath("DOT_PRODUCT", d, bn, out="Value"))


def _shape(b, S, curves, plan, rail_pts, tangent, normal, U, M):
    ridx = b.index()
    row = b.math("MODULO", ridx, M)
    rail = b.math("FLOOR", b.math("DIVIDE", ridx, M))
    spine_row = b.math("ADD", b.math("MULTIPLY", U, M), row)

    p_s = b.sample("FLOAT_VECTOR", rail_pts, b.position(), spine_row)
    t_s = b.sample("FLOAT_VECTOR", rail_pts, tangent, spine_row)
    n_s = b.sample("FLOAT_VECTOR", rail_pts, normal, spine_row)
    b_s = b.vmath("CROSS_PRODUCT", t_s, n_s)
    f_s = b.sample("FLOAT", rail_pts, b.named("FLOAT", "_loft_t"), spine_row)

    local = _frame_local(b, rail_pts, tangent, normal, ridx, spine_row)

    # Morph: blend the first and last profile's shapes along the spine.
    last_row = b.math("SUBTRACT", M, 1)
    spine0 = b.math("MULTIPLY", U, M)
    loc0 = _frame_local(b, rail_pts, tangent, normal, b.math("MULTIPLY", rail, M), spine0)
    loc1 = _frame_local(b, rail_pts, tangent, normal,
                        b.math("ADD", b.math("MULTIPLY", rail, M), last_row),
                        b.math("ADD", spine0, last_row))
    blend = curves[BLEND_NODE]
    b.feed(blend.inputs["Value"], f_s)
    morphed = b.vmath("ADD", loc0, b.vmath("SCALE", b.vmath("SUBTRACT", loc1, loc0), blend.outputs["Value"]))
    local = b.switch("VECTOR", S["Morph First to Last"], local, morphed)

    twist = curves[TWIST_NODE]
    b.feed(twist.inputs["Value"], f_s)
    rot = b.node("ShaderNodeVectorRotate", rotation_type="AXIS_ANGLE")
    b.feed(rot.inputs["Vector"], local)
    rot.inputs["Center"].default_value = (0.0, 0.0, 0.0)
    rot.inputs["Axis"].default_value = (1.0, 0.0, 0.0)
    b.feed(rot.inputs["Angle"], b.math("MULTIPLY", S["Twist Angle"], twist.outputs["Value"]))
    taper = curves[TAPER_NODE]
    b.feed(taper.inputs["Value"], f_s)
    local = b.vmath("SCALE", rot.outputs["Vector"], taper.outputs["Value"])

    lx, ly, lz = (b.separate(local)[a] for a in ("X", "Y", "Z"))

    if plan.guide is not None:
        g_info = b.node("GeometryNodeObjectInfo", transform_space="RELATIVE")
        g_info.inputs["Object"].default_value = plan.guide
        gs = b.sample_curve(g_info.outputs["Geometry"], factor=f_s,
                            value=b.node("GeometryNodeInputRadius").outputs["Radius"])
        origin, ft, fn = gs.outputs["Position"], gs.outputs["Tangent"], gs.outputs["Normal"]
        fb = b.vmath("CROSS_PRODUCT", ft, fn)
        scale = _active_output(gs, "Value")
    else:
        origin, ft, fn, fb, scale = p_s, t_s, n_s, b_s, 1.0

    rebuilt = b.vmath("ADD",
                      b.vmath("ADD", b.vmath("SCALE", ft, lx), b.vmath("SCALE", fn, ly)),
                      b.vmath("SCALE", fb, lz))
    new_pos = b.vmath("ADD", origin, b.vmath("SCALE", rebuilt, scale))

    setp = b.node("GeometryNodeSetPosition")
    b.feed(setp.inputs["Geometry"], rail_pts)
    b.feed(setp.inputs["Position"], new_pos)
    # Cross-section coordinates, used for planar cap UVs and filled caps.
    return b.store("FLOAT_VECTOR", setp.outputs["Geometry"], "_loft_lc", b.combine(ly, lz))


def _cap_uv(b, S, lc, is_end, rmax):
    """Cap UV islands: beside the 0-1 side island, or packed inside it."""
    pack = S["Pack UVs"]
    cx = b.switch("FLOAT", pack, 1.3, 0.85)
    cy = b.switch("FLOAT", is_end, 0.25, 0.75)
    r = b.switch("FLOAT", pack, 0.24, 0.13)
    xy = b.separate(lc)
    sign = b.switch("FLOAT", is_end, -1.0, 1.0)
    scale = b.math("DIVIDE", r, rmax)
    u = b.math("ADD", cx, b.math("MULTIPLY", b.math("MULTIPLY", xy["X"], sign), scale))
    v = b.math("ADD", cy, b.math("MULTIPLY", xy["Y"], scale))
    return b.combine(u, v)


def _grid(b, S, plan, loft_pts, U, M, res, inward=False):
    close_u = S["Close Profile (U)"]
    close_v = S["Close Loft (V)"]
    ring_caps = plan.cap_style in ("FAN", "RINGS")
    k_rings = S["Cap Rings"] if plan.cap_style == "RINGS" else 0

    can_cap = b.boolean("AND", close_u, b.boolean("NOT", close_v))
    start_on = b.boolean("AND", S["Cap Start"], can_cap)
    end_on = b.boolean("AND", S["Cap End"], can_cap)
    levels = b.math("ADD", k_rings, 1)
    if ring_caps:
        start_rows = b.switch("INT", start_on, 0, levels)
        end_rows = b.switch("INT", end_on, 0, levels)
    else:
        start_rows = end_rows = 0
    dup = b.switch("INT", close_v, 0, 1)
    rows = b.math("ADD", M, b.math("ADD", b.math("ADD", start_rows, end_rows), dup))
    cols = b.switch("INT", close_u, U, b.math("ADD", U, 1))

    grid = b.node("GeometryNodeMeshGrid")
    b.feed(grid.inputs["Vertices X"], rows)   # grid index = x * VerticesY + y
    b.feed(grid.inputs["Vertices Y"], cols)

    vi = b.index()
    col = b.math("MODULO", vi, cols)
    row = b.math("FLOOR", b.math("DIVIDE", vi, cols))
    rr = b.math("SUBTRACT", row, start_rows)
    last = b.math("SUBTRACT", M, 1)

    if ring_caps:
        is_s = b.compare("FLOAT", "LESS_THAN", row, start_rows)
        is_e = b.boolean("AND", end_on, b.compare("FLOAT", "GREATER_EQUAL", rr, M))
    else:
        is_s = is_e = False
    is_cap = b.boolean("OR", is_s, is_e)
    rail_row = b.switch("FLOAT", is_s, b.switch("FLOAT", is_e, b.math("FLOORED_MODULO", rr, M), last), 0.0)
    u_i = b.math("MODULO", col, U)
    src = b.math("ADD", b.math("MULTIPLY", u_i, M), rail_row)
    spine0 = b.math("MULTIPLY", U, M)
    sp_src = b.math("ADD", spine0, rail_row)

    p = b.sample("FLOAT_VECTOR", loft_pts, b.position(), src)
    cc = b.sample("FLOAT_VECTOR", loft_pts, b.position(), sp_src)
    lc = b.sample("FLOAT_VECTOR", loft_pts, b.named("FLOAT_VECTOR", "_loft_lc"), src)

    def spine_pt(r):
        return b.sample("FLOAT_VECTOR", loft_pts, b.position(), b.math("ADD", spine0, r))

    t_start = b.vmath("NORMALIZE", b.vmath("SUBTRACT", spine_pt(0), spine_pt(1)))
    t_end = b.vmath("NORMALIZE", b.vmath("SUBTRACT", spine_pt(last), spine_pt(b.math("SUBTRACT", M, 2))))

    if ring_caps:
        j = b.switch("FLOAT", is_s, b.switch("FLOAT", is_e, 0.0, b.math("ADD", b.math("SUBTRACT", rr, M), 1)),
                     b.math("SUBTRACT", start_rows, row))
        is_pole = b.compare("FLOAT", "GREATER_EQUAL", j, levels)
        rho_flat = b.math("SUBTRACT", 1.0, b.math("DIVIDE", j, levels))
        if plan.cap_style == "RINGS":
            rb = S["Cap Rounding"]
            use_round = b.compare("FLOAT", "GREATER_THAN", rb, 0.0)
            theta = b.math("MULTIPLY", math.pi / 2,
                           b.math("DIVIDE", b.math("MINIMUM", j, k_rings), b.math("MAXIMUM", k_rings, 1)))
            inset = b.math("MULTIPLY", rb, b.math("SUBTRACT", 1.0, b.math("COSINE", theta)))
            axial_r = b.math("MULTIPLY", rb, b.math("SINE", theta))
            rp = b.math("MAXIMUM", b.vmath("LENGTH", b.vmath("SUBTRACT", p, cc), out="Value"), 1e-6)
            rho_round = b.math("MAXIMUM", 0.0, b.math("SUBTRACT", 1.0, b.math("DIVIDE", inset, rp)))
            rho = b.switch("FLOAT", use_round, rho_flat, rho_round)
            axial = b.switch("FLOAT", use_round, 0.0, b.switch("FLOAT", is_pole, axial_r, rb))
        else:
            rho, axial = rho_flat, 0.0
        rho = b.switch("FLOAT", is_pole, rho, 0.0)
        t_out = b.switch("VECTOR", is_s, t_end, t_start)
        cap_pos = b.vmath("ADD", b.vmath("ADD", cc, b.vmath("SCALE", b.vmath("SUBTRACT", p, cc), rho)),
                          b.vmath("SCALE", t_out, axial))
        position = b.switch("VECTOR", is_cap, p, cap_pos)
        rho_uv = b.switch("FLOAT", is_cap, 1.0, rho)
    else:
        position = p
        rho_uv = 1.0

    # UVs: sides U around (0-1, or 0-0.7 packed), V along the rail.
    rmax = b.math("MAXIMUM", b.single("FLOAT", loft_pts, b.vmath(
        "LENGTH", b.named("FLOAT_VECTOR", "_loft_lc"), out="Value"), stat="Max"), 1e-6)
    u_side = b.math("MULTIPLY", b.math("DIVIDE", col, b.math("SUBTRACT", cols, 1)),
                    b.switch("FLOAT", S["Pack UVs"], 1.0, 0.7))
    v_side = b.sample("FLOAT", loft_pts, b.named("FLOAT", "_loft_t"), src)
    v_side = b.switch("FLOAT", b.compare("FLOAT", "GREATER_EQUAL", rr, M), v_side, 1.0)
    is_end_half = b.compare("FLOAT", "GREATER_THAN", rail_row, b.math("DIVIDE", last, 2))
    uv_cap = _cap_uv(b, S, b.vmath("SCALE", lc, rho_uv), is_end_half, rmax)

    # Profile markers for the viewport overlay: +n on a profile's start
    # vertex, -n on the next one (shows the direction).
    on_profile = b.boolean("AND", b.boolean("NOT", is_cap), b.compare("FLOAT", "EQUAL",
                           b.math("FLOORED_MODULO", rr, res), 0.0))
    prof_no = b.math("ADD", b.math("FLOOR", b.math("DIVIDE", rr, res)), 1)
    real = 1 if plan.sweep else plan.n_profiles
    on_profile = b.boolean("AND", on_profile, b.compare("FLOAT", "LESS_EQUAL", prof_no, float(real)))
    on_profile = b.boolean("AND", on_profile, b.compare("FLOAT", "LESS_THAN", rr, M))
    # Uses u_i, not col: on a closed profile the last column duplicates
    # column 0 and is welded to it, which averages the two markers, so both
    # copies must carry the same value.
    sign = b.switch("FLOAT", b.compare("FLOAT", "EQUAL", u_i, 0.0),
                    b.switch("FLOAT", b.compare("FLOAT", "EQUAL", u_i, 1.0), 0.0, -1.0), 1.0)
    marker = b.math("MULTIPLY", b.math("MULTIPLY", prof_no, sign), b.switch("FLOAT", on_profile, 0.0, 1.0))

    setp = b.node("GeometryNodeSetPosition")
    b.feed(setp.inputs["Geometry"], grid.outputs["Mesh"])
    b.feed(setp.inputs["Position"], position)
    geo = setp.outputs["Geometry"]
    geo = b.store("FLOAT_VECTOR", geo, "_uv_side", b.combine(u_side, v_side))
    geo = b.store("FLOAT_VECTOR", geo, "_uv_cap", uv_cap)
    geo = b.store("INT", geo, MARKER_ATTR, marker)
    geo = b.flip(geo, inward)

    face_row = b.math("FLOOR", b.math("DIVIDE", b.index(), b.math("SUBTRACT", cols, 1)))
    capf = b.boolean("OR", b.compare("FLOAT", "LESS_THAN", face_row, start_rows),
                     b.compare("FLOAT", "GREATER_EQUAL", face_row,
                               b.math("SUBTRACT", b.math("SUBTRACT", rows, 1), end_rows)))
    if ring_caps:
        geo = b.store("BOOLEAN", geo, "_loft_capf", capf, domain="FACE")
    else:
        geo = b.store("BOOLEAN", geo, "_loft_capf", False, domain="FACE")
        caps = []
        for is_end_cap, on, r_idx, t_out in ((False, start_on, 0.0, t_start), (True, end_on, last, t_end)):
            cap = _fill_cap(b, S, plan, loft_pts, U, M, r_idx, t_out, is_end_cap, rmax)
            caps.append(b.switch("GEOMETRY", on, None, cap))
        geo = b.join(geo, *caps)

    # Per-corner UVs keep both sides of every seam after welding.
    uv = b.switch("VECTOR", b.named("BOOLEAN", "_loft_capf"),
                  b.named("FLOAT_VECTOR", "_uv_side"), b.named("FLOAT_VECTOR", "_uv_cap"))
    geo = b.store("FLOAT2", geo, UV_NAME, uv, domain="CORNER")
    geo = b.remove_attrs(geo, "_uv_side", "_uv_cap")
    return b.merge(geo)


def _fill_cap(b, S, plan, loft_pts, U, M, r_idx, t_out, is_end, rmax):
    """N-gon or triangulated cap filled from the end ring's cross-section."""
    ring_idx = b.math("ADD", b.math("MULTIPLY", b.index(), M), r_idx)
    flat = b.points(U, b.sample("FLOAT_VECTOR", loft_pts, b.named("FLOAT_VECTOR", "_loft_lc"), ring_idx))
    p2c = b.node("GeometryNodePointsToCurves")
    b.feed(p2c.inputs["Points"], flat)
    b.feed(p2c.inputs["Weight"], b.index())
    cyc = b.node("GeometryNodeSetSplineCyclic")
    b.feed(cyc.inputs["Geometry"], p2c.outputs["Curves"])
    cyc.inputs["Cyclic"].default_value = True
    fill = b.node("GeometryNodeFillCurve")
    mode = "NGONS" if plan.cap_style == "NGON" else "TRIANGLES"
    if hasattr(fill, "mode"):
        fill.mode = mode
    elif "Mode" in fill.inputs:
        fill.inputs["Mode"].default_value = "N-gons" if mode == "NGONS" else "Triangles"
    b.feed(fill.inputs["Curve"], cyc.outputs["Geometry"])
    mesh = fill.outputs["Mesh"]

    mesh = b.store("FLOAT_VECTOR", mesh, "_uv_cap", _cap_uv(b, S, b.position(), is_end, rmax))
    mesh = b.store("FLOAT_VECTOR", mesh, "_uv_side", (0.0, 0.0, 0.0))
    near = b.node("GeometryNodeSampleNearest", domain="POINT")
    b.feed(near.inputs["Geometry"], flat)
    j = near.outputs["Index"]
    setp = b.node("GeometryNodeSetPosition")
    b.feed(setp.inputs["Geometry"], mesh)
    b.feed(setp.inputs["Position"], b.sample("FLOAT_VECTOR", loft_pts, b.position(),
                                             b.math("ADD", b.math("MULTIPLY", j, M), r_idx)))
    mesh = setp.outputs["Geometry"]
    normal = b.node("GeometryNodeInputNormal").outputs["Normal"]
    wrong = b.compare("FLOAT", "LESS_THAN", b.vmath("DOT_PRODUCT", normal, t_out, out="Value"), 0.0)
    mesh = b.flip(mesh, wrong)
    # The cap's rim is welded onto the end ring, which averages the overlay
    # markers, so the rim carries the same markers as the ring it joins.
    prof_no = float(plan.n_profiles) if is_end else 1.0
    if plan.sweep and is_end:
        prof_no = 0.0
    rim_sign = b.switch("FLOAT", b.compare("FLOAT", "EQUAL", j, 0.0),
                        b.switch("FLOAT", b.compare("FLOAT", "EQUAL", j, 1.0), 0.0, -1.0), 1.0)
    mesh = b.store("INT", mesh, MARKER_ATTR, b.math("MULTIPLY", rim_sign, prof_no))
    return b.store("BOOLEAN", mesh, "_loft_capf", True, domain="FACE")
