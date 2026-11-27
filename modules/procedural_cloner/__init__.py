# SPDX-License-Identifier: GPL-2.0-or-later
# Procedural Cloner & Effectors - Graph Team
#
# Every animatable setting lives on the Geometry Nodes modifier itself, so
# keyframes, drivers and renders all work natively. The add-on's own
# PropertyGroup only keeps the dropdowns (mode, falloff shape...) and
# bookkeeping that Geometry Nodes cannot express.

import math
import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, FloatProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup


NODE_GROUP_NAME = "ProceduralCloner_GN"
MODIFIER_NAME = "Procedural Cloner"

# Bump whenever the node tree changes. Older trees are upgraded in place
# (socket identifiers are kept, so users' values and keyframes survive).
TREE_VERSION = 4

ATTR_ROT = "cloner_rot"
ATTR_WEIGHT = "cloner_weight"
ATTR_INDEX = "cloner_index"
ATTR_DELAY_W = "cloner_delay_w"
ATTR_DELAY_V = "cloner_delay_v"


# ---------------------------------------------------------------------------
# Interface specification: (name, socket type, default, min, max, subtype)
# ---------------------------------------------------------------------------

_F = "NodeSocketFloat"
_I = "NodeSocketInt"
_B = "NodeSocketBool"
_V = "NodeSocketVector"
_O = "NodeSocketObject"
_IMG = "NodeSocketImage"

INPUT_SPECS = (
    # General
    ("Mode", _I, 0, 0, 4, "NONE"),
    ("Source Object", _O, None, None, None, "NONE"),
    ("Realize Instances", _B, False, None, None, "NONE"),
    # Linear
    ("Linear Count", _I, 5, 1, 10000, "NONE"),
    ("Linear Offset", _V, (2.0, 0.0, 0.0), None, None, "TRANSLATION"),
    ("Linear Step Rotation", _V, (0.0, 0.0, 0.0), None, None, "EULER"),
    # Grid
    ("Grid Count X", _I, 3, 1, 1000, "NONE"),
    ("Grid Count Y", _I, 3, 1, 1000, "NONE"),
    ("Grid Count Z", _I, 1, 1, 1000, "NONE"),
    ("Grid Spacing", _V, (2.0, 2.0, 2.0), None, None, "TRANSLATION"),
    ("Grid Center", _B, True, None, None, "NONE"),
    # Radial
    ("Radial Count", _I, 8, 3, 10000, "NONE"),
    ("Radial Radius", _F, 3.0, 0.0, None, "DISTANCE"),
    ("Radial Align", _B, True, None, None, "NONE"),
    # Spline
    ("Spline Object", _O, None, None, None, "NONE"),
    ("Spline Count Mode", _I, 0, 0, 1, "NONE"),
    ("Spline Count", _I, 10, 1, 10000, "NONE"),
    ("Spline Step", _F, 1.0, 0.01, None, "DISTANCE"),
    ("Spline Start", _F, 0.0, 0.0, 1.0, "FACTOR"),
    ("Spline End", _F, 1.0, 0.0, 1.0, "FACTOR"),
    ("Spline Offset", _F, 0.0, None, None, "NONE"),
    ("Spline Loop", _B, False, None, None, "NONE"),
    ("Spline Align", _B, True, None, None, "NONE"),
    ("Spline Bank", _F, 0.0, None, None, "ANGLE"),
    # Surface
    ("Surface Object", _O, None, None, None, "NONE"),
    ("Surface Mode", _I, 0, 0, 1, "NONE"),
    ("Surface Count", _I, 50, 1, 100000, "NONE"),
    ("Surface Seed", _I, 0, None, None, "NONE"),
    ("Surface Align", _B, True, None, None, "NONE"),
    # Falloff field
    ("Falloff Shape", _I, 0, 0, 2, "NONE"),
    ("Effector Object", _O, None, None, None, "NONE"),
    ("Falloff Radius", _F, 3.0, 0.001, None, "DISTANCE"),
    ("Falloff Softness", _F, 0.75, 0.0, 1.0, "FACTOR"),
    ("Falloff Invert", _B, False, None, None, "NONE"),
    ("Noise Scale", _F, 0.5, 0.0, None, "NONE"),
    ("Noise Speed", _F, 0.5, None, None, "NONE"),
    ("Noise Contrast", _F, 2.0, 0.0, None, "NONE"),
    ("Noise Seed", _I, 0, None, None, "NONE"),
    # Delay
    ("Delay Enable", _B, False, None, None, "NONE"),
    ("Delay Strength", _F, 0.8, 0.0, 0.99, "FACTOR"),
    ("Delay Spring", _F, 0.0, 0.0, 0.95, "FACTOR"),
    # Falloff (plain) effector
    ("Effector Enable", _B, True, None, None, "NONE"),
    ("Effector Strength", _F, 1.0, -10.0, 10.0, "NONE"),
    ("Effector Position", _V, (0.0, 0.0, 1.5), None, None, "TRANSLATION"),
    ("Effector Rotation", _V, (0.0, 0.0, 0.0), None, None, "EULER"),
    ("Effector Scale", _V, (0.0, 0.0, 0.0), None, None, "NONE"),
    # Step effector
    ("Step Enable", _B, False, None, None, "NONE"),
    ("Step Use Falloff", _B, False, None, None, "NONE"),
    ("Step Position", _V, (0.0, 0.0, 0.0), None, None, "TRANSLATION"),
    ("Step Rotation", _V, (0.0, 0.0, 0.0), None, None, "EULER"),
    ("Step Scale", _V, (0.0, 0.0, 0.0), None, None, "NONE"),
    # Random effector
    ("Random Enable", _B, False, None, None, "NONE"),
    ("Random Use Falloff", _B, False, None, None, "NONE"),
    ("Random Seed", _I, 0, None, None, "NONE"),
    ("Random Position", _V, (0.0, 0.0, 0.0), None, None, "TRANSLATION"),
    ("Random Rotation", _V, (0.0, 0.0, math.radians(45.0)), None, None, "EULER"),
    ("Random Scale", _V, (0.0, 0.0, 0.0), None, None, "NONE"),
    # Shader effector: a pattern or image drives the clones
    ("Shader Enable", _B, False, None, None, "NONE"),
    ("Shader Use Falloff", _B, False, None, None, "NONE"),
    ("Shader Pattern", _I, 0, 0, 3, "NONE"),
    ("Shader Image", _IMG, None, None, None, "NONE"),
    ("Shader Scale", _F, 0.5, 0.0, None, "NONE"),
    ("Shader Offset", _V, (0.0, 0.0, 0.0), None, None, "TRANSLATION"),
    ("Shader Contrast", _F, 1.0, 0.0, None, "NONE"),
    ("Shader Position", _V, (0.0, 0.0, 1.0), None, None, "TRANSLATION"),
    ("Shader Rotation", _V, (0.0, 0.0, 0.0), None, None, "EULER"),
    ("Shader Scale Amount", _V, (0.0, 0.0, 0.0), None, None, "NONE"),
    # Sound effector: a baked, keyframed level (see Bake Sound)
    ("Sound Enable", _B, False, None, None, "NONE"),
    ("Sound Use Falloff", _B, False, None, None, "NONE"),
    ("Sound Level", _F, 0.0, 0.0, None, "FACTOR"),
    ("Sound Mode", _I, 0, 0, 1, "NONE"),
    ("Sound Gain", _F, 1.0, 0.0, None, "NONE"),
    ("Sound Position", _V, (0.0, 0.0, 1.0), None, None, "TRANSLATION"),
    ("Sound Rotation", _V, (0.0, 0.0, 0.0), None, None, "EULER"),
    ("Sound Scale", _V, (0.5, 0.5, 0.5), None, None, "NONE"),
    # Time effector: offsets that grow with scene time
    ("Time Enable", _B, False, None, None, "NONE"),
    ("Time Use Falloff", _B, False, None, None, "NONE"),
    ("Time Speed", _F, 1.0, None, None, "NONE"),
    ("Time Position", _V, (0.0, 0.0, 0.0), None, None, "TRANSLATION"),
    ("Time Rotation", _V, (0.0, 0.0, math.radians(90.0)), None, None, "EULER"),
    ("Time Scale", _V, (0.0, 0.0, 0.0), None, None, "NONE"),
    # Target effector: clones turn one axis toward an object
    ("Target Enable", _B, False, None, None, "NONE"),
    ("Target Use Falloff", _B, False, None, None, "NONE"),
    ("Target Object", _O, None, None, None, "NONE"),
    ("Target Axis", _I, 0, 0, 2, "NONE"),
    ("Target Strength", _F, 1.0, 0.0, 1.0, "FACTOR"),
    # Push Apart effector: clones move apart until they stop overlapping
    ("Push Enable", _B, False, None, None, "NONE"),
    ("Push Use Falloff", _B, False, None, None, "NONE"),
    ("Push Radius", _F, 1.0, 0.0, None, "DISTANCE"),
    ("Push Iterations", _I, 6, 1, 100, "NONE"),
    ("Push Strength", _F, 1.0, 0.0, 1.0, "FACTOR"),
)


# ---------------------------------------------------------------------------
# Socket helpers
# ---------------------------------------------------------------------------

def _active_input(node, *names):
    for name in names:
        for sock in node.inputs:
            if sock.name == name and sock.enabled:
                return sock
    return node.inputs[names[0]]


def _active_output(node, *names):
    for name in names:
        for sock in node.outputs:
            if sock.name == name and sock.enabled:
                return sock
    for name in names:
        if name in node.outputs:
            return node.outputs[name]
    return node.outputs[names[0]]


def _sync_interface(nt):
    """Make the tree's interface match INPUT_SPECS without recreating sockets
    that already exist, so modifier values and keyframes keep working."""
    iface = nt.interface
    sockets = [it for it in iface.items_tree if it.item_type == "SOCKET"]

    if not any(s.in_out == "OUTPUT" and s.socket_type == "NodeSocketGeometry" for s in sockets):
        iface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")

    existing = {s.name: s for s in sockets if s.in_out == "INPUT"}
    wanted = {spec[0] for spec in INPUT_SPECS}

    for name, sock in list(existing.items()):
        if name not in wanted:
            iface.remove(sock)
            del existing[name]

    for name, stype, default, min_v, max_v, subtype in INPUT_SPECS:
        sock = existing.get(name)
        if sock is not None and sock.socket_type != stype:
            iface.remove(sock)
            sock = None
        if sock is None:
            sock = iface.new_socket(name=name, in_out="INPUT", socket_type=stype)
            if default is not None and hasattr(sock, "default_value"):
                sock.default_value = default
        if subtype != "NONE" and hasattr(sock, "subtype"):
            try:
                sock.subtype = subtype
            except (AttributeError, TypeError):
                pass
        if min_v is not None and hasattr(sock, "min_value"):
            sock.min_value = min_v
        if max_v is not None and hasattr(sock, "max_value"):
            sock.max_value = max_v


class _Builder:
    """Tiny helper to keep the node-building code readable."""

    def __init__(self, nt):
        self.nt = nt
        self.nodes = nt.nodes
        self.links = nt.links

    def node(self, idname, loc, **props):
        nd = self.nodes.new(idname)
        nd.location = loc
        for key, val in props.items():
            setattr(nd, key, val)
        return nd

    def feed(self, sock, val):
        if isinstance(val, bpy.types.NodeSocket):
            self.links.new(val, sock)
        elif val is not None:
            sock.default_value = val

    def math(self, op, a, b=None, loc=(0, 0), clamp=False):
        nd = self.node("ShaderNodeMath", loc, operation=op, use_clamp=clamp)
        self.feed(nd.inputs[0], a)
        if b is not None:
            self.feed(nd.inputs[1], b)
        return nd.outputs[0]

    def vmath(self, op, a, b=None, loc=(0, 0), scale=None):
        nd = self.node("ShaderNodeVectorMath", loc, operation=op)
        self.feed(nd.inputs[0], a)
        if b is not None:
            self.feed(nd.inputs[1], b)
        if scale is not None:
            self.feed(nd.inputs["Scale"], scale)
        if op in {"DOT_PRODUCT", "DISTANCE", "LENGTH"}:
            return nd.outputs["Value"]
        return nd.outputs["Vector"]

    def combine(self, x=None, y=None, z=None, loc=(0, 0)):
        nd = self.node("ShaderNodeCombineXYZ", loc)
        self.feed(nd.inputs["X"], x)
        self.feed(nd.inputs["Y"], y)
        self.feed(nd.inputs["Z"], z)
        return nd.outputs["Vector"]

    def separate(self, vec, loc=(0, 0)):
        nd = self.node("ShaderNodeSeparateXYZ", loc)
        self.feed(nd.inputs["Vector"], vec)
        return nd.outputs

    def switch(self, input_type, cond, false, true, loc=(0, 0)):
        nd = self.node("GeometryNodeSwitch", loc, input_type=input_type)
        self.feed(nd.inputs["Switch"], cond)
        self.feed(_active_input(nd, "False"), false)
        self.feed(_active_input(nd, "True"), true)
        return _active_output(nd, "Output")

    def index_switch(self, data_type, index, values, loc=(0, 0)):
        nd = self.node("GeometryNodeIndexSwitch", loc, data_type=data_type)
        while len(nd.index_switch_items) < len(values):
            nd.index_switch_items.new()
        self.feed(nd.inputs["Index"], index)
        for i, val in enumerate(values):
            self.feed(nd.inputs[i + 1], val)
        return nd.outputs[0]

    def compare(self, data_type, op, a, b, loc=(0, 0)):
        nd = self.node("FunctionNodeCompare", loc, data_type=data_type, operation=op)
        self.feed(_active_input(nd, "A"), a)
        self.feed(_active_input(nd, "B"), b)
        return nd.outputs["Result"]

    def boolean(self, op, a, b=None, loc=(0, 0)):
        nd = self.node("FunctionNodeBooleanMath", loc, operation=op)
        self.feed(nd.inputs[0], a)
        if b is not None:
            self.feed(nd.inputs[1], b)
        return nd.outputs[0]

    def map_range(self, value, f_min, f_max, t_min, t_max, loc=(0, 0)):
        nd = self.node("ShaderNodeMapRange", loc, data_type="FLOAT",
                       interpolation_type="SMOOTHSTEP", clamp=True)
        self.feed(_active_input(nd, "Value"), value)
        self.feed(_active_input(nd, "From Min"), f_min)
        self.feed(_active_input(nd, "From Max"), f_max)
        self.feed(_active_input(nd, "To Min"), t_min)
        self.feed(_active_input(nd, "To Max"), t_max)
        return _active_output(nd, "Result")

    def store(self, geo, name, data_type, domain, value, loc=(0, 0)):
        nd = self.node("GeometryNodeStoreNamedAttribute", loc, data_type=data_type, domain=domain)
        nd.inputs["Name"].default_value = name
        self.feed(nd.inputs["Geometry"], geo)
        self.feed(_active_input(nd, "Value"), value)
        return nd.outputs["Geometry"]

    def read(self, name, data_type, loc=(0, 0)):
        nd = self.node("GeometryNodeInputNamedAttribute", loc, data_type=data_type)
        nd.inputs["Name"].default_value = name
        return _active_output(nd, "Attribute")

    def object_info(self, obj_sock, loc=(0, 0)):
        nd = self.node("GeometryNodeObjectInfo", loc, transform_space="RELATIVE")
        self.feed(nd.inputs["Object"], obj_sock)
        return nd

    def align(self, rotation, axis, pivot, vector, loc=(0, 0)):
        nd = None
        # "Align Rotation to Vector" (4.2+); older builds name it Align Euler.
        for idname in ("FunctionNodeAlignRotationToVector", "FunctionNodeAlignEulerToVector"):
            try:
                nd = self.node(idname, loc)
                break
            except RuntimeError:
                continue
        nd.axis = axis
        nd.pivot_axis = pivot
        if rotation is not None:
            self.feed(nd.inputs["Rotation"], rotation)
        self.feed(nd.inputs["Vector"], vector)
        return nd.outputs["Rotation"]

    def index(self, loc=(0, 0)):
        return self.node("GeometryNodeInputIndex", loc).outputs["Index"]

    def position(self, loc=(0, 0)):
        return self.node("GeometryNodeInputPosition", loc).outputs["Position"]


# ---------------------------------------------------------------------------
# Geometry Nodes tree
# ---------------------------------------------------------------------------

def _build_nodes(nt):
    nt.nodes.clear()
    b = _Builder(nt)

    g_in = b.node("NodeGroupInput", (-2600, 0))
    g_out = b.node("NodeGroupOutput", (3400, 0))

    def I(name):
        return g_in.outputs[name]

    # -------------------------------------------------------------------
    # 1. LINEAR
    # -------------------------------------------------------------------
    y = 1600
    line = b.node("GeometryNodeMeshLine", (-2200, y), mode="OFFSET")
    b.feed(line.inputs["Count"], I("Linear Count"))
    b.feed(line.inputs["Offset"], I("Linear Offset"))
    lin_pts = b.node("GeometryNodeMeshToPoints", (-2000, y), mode="VERTICES")
    b.feed(lin_pts.inputs["Mesh"], line.outputs["Mesh"])
    lin_rot = b.vmath("SCALE", I("Linear Step Rotation"), loc=(-2000, y - 200), scale=b.index((-2200, y - 200)))
    lin_geo = b.store(lin_pts.outputs["Points"], ATTR_ROT, "FLOAT_VECTOR", "POINT", lin_rot, (-1800, y))

    # -------------------------------------------------------------------
    # 2. GRID (3-axis line instancing)
    # -------------------------------------------------------------------
    y = 1100
    spc = b.separate(I("Grid Spacing"), (-2400, y - 200))

    def axis_line(count_name, offset_vec, ly):
        nd = b.node("GeometryNodeMeshLine", (-2000, ly), mode="OFFSET")
        b.feed(nd.inputs["Count"], I(count_name))
        b.feed(nd.inputs["Offset"], offset_vec)
        return nd.outputs["Mesh"]

    line_x = axis_line("Grid Count X", b.combine(x=spc["X"], loc=(-2200, y)), y)
    line_y = axis_line("Grid Count Y", b.combine(y=spc["Y"], loc=(-2200, y - 150)), y - 150)
    line_z = axis_line("Grid Count Z", b.combine(z=spc["Z"], loc=(-2200, y - 300)), y - 300)

    inst_xy = b.node("GeometryNodeInstanceOnPoints", (-1800, y))
    b.feed(inst_xy.inputs["Points"], line_y)
    b.feed(inst_xy.inputs["Instance"], line_x)
    real_xy = b.node("GeometryNodeRealizeInstances", (-1650, y))
    b.feed(real_xy.inputs["Geometry"], inst_xy.outputs["Instances"])

    inst_xyz = b.node("GeometryNodeInstanceOnPoints", (-1500, y))
    b.feed(inst_xyz.inputs["Points"], line_z)
    b.feed(inst_xyz.inputs["Instance"], real_xy.outputs["Geometry"])
    real_xyz = b.node("GeometryNodeRealizeInstances", (-1350, y))
    b.feed(real_xyz.inputs["Geometry"], inst_xyz.outputs["Instances"])

    grid_pts = b.node("GeometryNodeMeshToPoints", (-1200, y), mode="VERTICES")
    b.feed(grid_pts.inputs["Mesh"], real_xyz.outputs["Geometry"])

    # Centering offset: -0.5 * (Count - 1) * Spacing
    counts = b.combine(I("Grid Count X"), I("Grid Count Y"), I("Grid Count Z"), (-1800, y - 450))
    span = b.vmath("MULTIPLY", b.vmath("SUBTRACT", counts, (1.0, 1.0, 1.0), (-1650, y - 450)),
                   I("Grid Spacing"), (-1500, y - 450))
    half = b.vmath("SCALE", span, loc=(-1350, y - 450), scale=-0.5)
    center = b.switch("VECTOR", I("Grid Center"), (0.0, 0.0, 0.0), half, (-1200, y - 450))
    grid_set = b.node("GeometryNodeSetPosition", (-1000, y))
    b.feed(grid_set.inputs["Geometry"], grid_pts.outputs["Points"])
    b.feed(grid_set.inputs["Offset"], center)
    grid_geo = grid_set.outputs["Geometry"]

    # -------------------------------------------------------------------
    # 3. RADIAL (upright, +X facing outward)
    # -------------------------------------------------------------------
    y = 400
    circle = b.node("GeometryNodeCurvePrimitiveCircle", (-2200, y), mode="RADIUS")
    b.feed(circle.inputs["Resolution"], I("Radial Count"))
    b.feed(circle.inputs["Radius"], I("Radial Radius"))
    rad_pts = b.node("GeometryNodeCurveToPoints", (-2000, y), mode="EVALUATED")
    b.feed(rad_pts.inputs["Curve"], circle.outputs["Curve"])
    rp = b.separate(b.position((-2200, y - 200)), (-2000, y - 200))
    angle = b.math("ARCTAN2", rp["Y"], rp["X"], (-1850, y - 200))
    rad_rot = b.switch("VECTOR", I("Radial Align"), (0.0, 0.0, 0.0),
                       b.combine(z=angle, loc=(-1700, y - 200)), (-1550, y - 200))
    rad_geo = b.store(rad_pts.outputs["Points"], ATTR_ROT, "FLOAT_VECTOR", "POINT", rad_rot, (-1400, y))

    # -------------------------------------------------------------------
    # 4. SPLINE (sample any curve by factor; animatable start/end/offset)
    # -------------------------------------------------------------------
    y = -300
    spl = b.object_info(I("Spline Object"), (-2400, y))
    curve_geo = spl.outputs["Geometry"]
    curve_len = b.node("GeometryNodeCurveLength", (-2200, y - 200))
    b.feed(curve_len.inputs["Curve"], curve_geo)

    spl_span = b.math("SUBTRACT", I("Spline End"), I("Spline Start"), (-2200, y - 350))
    by_step = b.math("ADD", b.math("FLOOR", b.math("DIVIDE", b.math("ABSOLUTE", b.math(
        "MULTIPLY", curve_len.outputs["Length"], spl_span, (-2050, y - 200)), loc=(-1900, y - 200)),
        I("Spline Step"), (-1750, y - 200)), loc=(-1600, y - 200)), 1.0, (-1450, y - 200))
    spl_count = b.math("MINIMUM", b.index_switch("FLOAT", I("Spline Count Mode"),
                                                 [I("Spline Count"), by_step], (-1300, y - 150)),
                       100000.0, (-1150, y - 150))

    spl_pts = b.node("GeometryNodePoints", (-1000, y))
    b.feed(spl_pts.inputs["Count"], spl_count)

    spl_idx = b.index((-1300, y - 450))
    denom = b.switch("FLOAT", I("Spline Loop"),
                     b.math("MAXIMUM", b.math("SUBTRACT", spl_count, 1.0, (-1150, y - 550)), 1.0, (-1000, y - 550)),
                     spl_count, (-850, y - 500))
    t = b.math("DIVIDE", spl_idx, denom, (-700, y - 450))
    f_raw = b.math("ADD", b.math("ADD", I("Spline Start"), b.math("MULTIPLY", spl_span, t, (-550, y - 450)),
                                 (-400, y - 450)), I("Spline Offset"), (-250, y - 450))
    f_wrap = b.node("ShaderNodeMath", (-100, y - 550), operation="WRAP")
    b.feed(f_wrap.inputs[0], f_raw)
    f_wrap.inputs[1].default_value = 1.0
    f_wrap.inputs[2].default_value = 0.0
    factor = b.switch("FLOAT", I("Spline Loop"), f_raw, f_wrap.outputs[0], (50, y - 450))

    sample = b.node("GeometryNodeSampleCurve", (200, y - 300), mode="FACTOR", use_all_curves=True)
    b.feed(_active_input(sample, "Curves", "Curve"), curve_geo)
    b.feed(_active_input(sample, "Factor"), factor)

    spl_set = b.node("GeometryNodeSetPosition", (400, y))
    b.feed(spl_set.inputs["Geometry"], spl_pts.outputs["Points"])
    b.feed(spl_set.inputs["Position"], sample.outputs["Position"])

    # Curve normals of a flat curve lie in its plane, so "up" is
    # normal x tangent (world Z for a curve drawn on the ground).
    up = b.vmath("CROSS_PRODUCT", sample.outputs["Normal"], sample.outputs["Tangent"], (400, y - 650))
    banked_up = b.node("ShaderNodeVectorRotate", (400, y - 500), rotation_type="AXIS_ANGLE")
    b.feed(banked_up.inputs["Vector"], up)
    b.feed(_active_input(banked_up, "Axis"), sample.outputs["Tangent"])
    b.feed(_active_input(banked_up, "Angle"), I("Spline Bank"))
    # +X follows the path, +Z points up (rolled by Banking around the path).
    rot_t = b.align(None, "X", "AUTO", sample.outputs["Tangent"], (600, y - 350))
    rot_n = b.align(rot_t, "Z", "X", banked_up.outputs["Vector"], (800, y - 350))
    spl_rot = b.switch("VECTOR", I("Spline Align"), (0.0, 0.0, 0.0), rot_n, (1000, y - 350))
    spl_stored = b.store(spl_set.outputs["Geometry"], ATTR_ROT, "FLOAT_VECTOR", "POINT", spl_rot, (1000, y))

    # Without Loop, clones pushed past either end by Offset disappear.
    outside = b.boolean("OR", b.compare("FLOAT", "LESS_THAN", f_raw, -1e-4, (1000, y - 650)),
                        b.compare("FLOAT", "GREATER_THAN", f_raw, 1.0 + 1e-4, (1000, y - 800)), (1150, y - 700))
    cull = b.boolean("AND", b.boolean("NOT", I("Spline Loop"), loc=(1150, y - 550)), outside, (1300, y - 600))
    spl_del = b.node("GeometryNodeDeleteGeometry", (1300, y), domain="POINT")
    b.feed(spl_del.inputs["Geometry"], spl_stored)
    b.feed(spl_del.inputs["Selection"], cull)
    spl_geo = spl_del.outputs["Geometry"]

    # -------------------------------------------------------------------
    # 5. SURFACE (faces scatter or vertices, aligned to normals)
    # -------------------------------------------------------------------
    y = -1300
    srf = b.object_info(I("Surface Object"), (-2400, y))
    srf_real = b.node("GeometryNodeRealizeInstances", (-2200, y))
    b.feed(srf_real.inputs["Geometry"], srf.outputs["Geometry"])
    srf_mesh = srf_real.outputs["Geometry"]

    area = b.node("GeometryNodeAttributeStatistic", (-2000, y - 200), data_type="FLOAT", domain="FACE")
    b.feed(area.inputs["Geometry"], srf_mesh)
    b.feed(_active_input(area, "Attribute"), b.node("GeometryNodeInputMeshFaceArea", (-2200, y - 300)).outputs["Area"])
    density = b.math("DIVIDE", I("Surface Count"),
                     b.math("MAXIMUM", _active_output(area, "Sum"), 1e-6, (-1850, y - 200)), (-1700, y - 200))
    dist = b.node("GeometryNodeDistributePointsOnFaces", (-1500, y), distribute_method="RANDOM")
    b.feed(dist.inputs["Mesh"], srf_mesh)
    b.feed(_active_input(dist, "Density"), density)
    b.feed(dist.inputs["Seed"], I("Surface Seed"))
    face_rot = b.switch("VECTOR", I("Surface Align"), (0.0, 0.0, 0.0), dist.outputs["Rotation"], (-1300, y - 200))
    face_geo = b.store(dist.outputs["Points"], ATTR_ROT, "FLOAT_VECTOR", "POINT", face_rot, (-1100, y))

    normal = b.node("GeometryNodeInputNormal", (-2000, y - 600)).outputs["Normal"]
    vert_rot = b.switch("VECTOR", I("Surface Align"), (0.0, 0.0, 0.0),
                        b.align(None, "Z", "AUTO", normal, (-1800, y - 600)), (-1600, y - 600))
    vert_mesh = b.store(srf_mesh, ATTR_ROT, "FLOAT_VECTOR", "POINT", vert_rot, (-1400, y - 500))
    vert_pts = b.node("GeometryNodeMeshToPoints", (-1200, y - 500), mode="VERTICES")
    b.feed(vert_pts.inputs["Mesh"], vert_mesh)

    srf_geo = b.index_switch("GEOMETRY", I("Surface Mode"), [face_geo, vert_pts.outputs["Points"]], (-900, y))

    # -------------------------------------------------------------------
    # 6. MODE SWITCH + INSTANCING + CLONE INDEX
    # -------------------------------------------------------------------
    points = b.index_switch("GEOMETRY", I("Mode"), [lin_geo, grid_geo, rad_geo, spl_geo, srf_geo], (1600, 400))

    src = b.object_info(I("Source Object"), (1600, 150))
    inst = b.node("GeometryNodeInstanceOnPoints", (1800, 300))
    b.feed(inst.inputs["Points"], points)
    b.feed(inst.inputs["Instance"], src.outputs["Geometry"])
    b.feed(inst.inputs["Rotation"], b.read(ATTR_ROT, "FLOAT_VECTOR", (1600, 0)))
    clones = inst.outputs["Instances"]

    size = b.node("GeometryNodeAttributeDomainSize", (1800, -100), component="INSTANCES")
    b.feed(size.inputs["Geometry"], clones)
    norm_idx = b.math("DIVIDE", b.index((1800, -250)),
                      b.math("MAXIMUM", b.math("SUBTRACT", _active_output(size, "Instance Count"), 1.0,
                                               (2000, -100)), 1.0, (2150, -100)), (2300, -150))
    clones = b.store(clones, ATTR_INDEX, "FLOAT", "INSTANCE", norm_idx, (2300, 300))

    # -------------------------------------------------------------------
    # 7. FALLOFF FIELD (Sphere / Plane / Noise) -> evaluated per position
    # -------------------------------------------------------------------
    y = -2400
    gz = b.object_info(I("Effector Object"), (-600, y))
    gz_scale = b.vmath("DOT_PRODUCT", b.vmath("ABSOLUTE", gz.outputs["Scale"], loc=(-400, y - 300)),
                       (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0), (-250, y - 300))
    # An empty gizmo slot reports zero scale; Sphere/Plane then do nothing.
    has_gizmo = b.compare("FLOAT", "GREATER_THAN", gz_scale, 1e-6, (-100, y - 300))

    radius = b.math("MULTIPLY", I("Falloff Radius"), gz_scale, (-100, y - 450))
    soft = b.math("MAXIMUM", I("Falloff Softness"), 0.001, (-250, y - 600))
    inner = b.math("MULTIPLY", radius, b.math("SUBTRACT", 1.0, soft, (-100, y - 600)), (50, y - 550))

    pos = b.position((-400, y))
    rel = b.vmath("SUBTRACT", pos, gz.outputs["Location"], (-250, y))

    w_sphere = b.map_range(b.vmath("LENGTH", rel, loc=(-100, y)), inner, radius, 1.0, 0.0, (200, y))

    plane_n = b.node("ShaderNodeVectorRotate", (-100, y - 150), rotation_type="EULER_XYZ")
    plane_n.inputs["Vector"].default_value = (0.0, 0.0, 1.0)
    b.feed(_active_input(plane_n, "Rotation"), gz.outputs["Rotation"])
    w_plane = b.map_range(b.vmath("DOT_PRODUCT", rel, plane_n.outputs["Vector"], (50, y - 150)),
                          inner, radius, 1.0, 0.0, (200, y - 150))

    scene_time = b.node("GeometryNodeInputSceneTime", (-400, y - 800))
    w_time = b.math("ADD", b.math("MULTIPLY", scene_time.outputs["Seconds"], I("Noise Speed"), (-250, y - 800)),
                    b.math("MULTIPLY", I("Noise Seed"), 7.31, (-250, y - 950)), (-100, y - 850))
    noise = b.node("ShaderNodeTexNoise", (50, y - 800), noise_dimensions="4D")
    b.feed(noise.inputs["Vector"], rel)
    b.feed(_active_input(noise, "W"), w_time)
    b.feed(_active_input(noise, "Scale"), I("Noise Scale"))
    noise_fac = _active_output(noise, "Factor", "Fac")
    w_noise = b.math("ADD", b.math("MULTIPLY", b.math("SUBTRACT", noise_fac, 0.5, (200, y - 800)),
                                   I("Noise Contrast"), (350, y - 800)), 0.5, (500, y - 800), clamp=True)

    w_shape = b.index_switch("FLOAT", I("Falloff Shape"), [w_sphere, w_plane, w_noise], (650, y - 200))
    w_inv = b.switch("FLOAT", I("Falloff Invert"), w_shape,
                     b.math("SUBTRACT", 1.0, w_shape, (800, y - 350)), (950, y - 200))
    is_noise = b.compare("INT", "EQUAL", I("Falloff Shape"), 2, (800, y - 500))
    gate = b.boolean("OR", has_gizmo, is_noise, (950, y - 450))
    w_field = b.math("MULTIPLY", w_inv, gate, (1100, y - 250))

    # -------------------------------------------------------------------
    # 8. DELAY (simulation zone: spring-damped weight per clone)
    # -------------------------------------------------------------------
    y = -1700
    base_pts = b.node("GeometryNodeInstancesToPoints", (1300, y))
    b.feed(base_pts.inputs["Instances"], clones)
    init = b.store(base_pts.outputs["Points"], ATTR_DELAY_W, "FLOAT", "POINT", w_field, (1450, y))
    init = b.store(init, ATTR_DELAY_V, "FLOAT", "POINT", 0.0, (1600, y))

    sim_in = b.node("GeometryNodeSimulationInput", (1750, y))
    sim_out = b.node("GeometryNodeSimulationOutput", (2600, y))
    sim_in.pair_with_output(sim_out)
    b.feed(sim_in.inputs["Geometry"], init)
    stepping = b.compare("FLOAT", "GREATER_THAN", sim_in.outputs["Delta Time"], 0.0, (1900, y - 400))

    w_old = b.read(ATTR_DELAY_W, "FLOAT", (1750, y - 200))
    v_old = b.read(ATTR_DELAY_V, "FLOAT", (1750, y - 300))
    stiffness = b.math("SUBTRACT", 1.0, I("Delay Strength"), (1900, y - 550))
    v_step = b.math("ADD", b.math("MULTIPLY", v_old, I("Delay Spring"), (1900, y - 250)),
                    b.math("MULTIPLY", b.math("SUBTRACT", w_field, w_old, (1900, y - 700)), stiffness, (2050, y - 600)),
                    (2200, y - 300))
    v_new = b.switch("FLOAT", stepping, v_old, v_step, (2300, y - 300))
    sim_geo = b.store(sim_in.outputs["Geometry"], ATTR_DELAY_V, "FLOAT", "POINT", v_new, (2300, y))
    # Read the just-stored velocity so position update uses the new value.
    w_new = b.math("ADD", w_old, b.math("MULTIPLY", b.read(ATTR_DELAY_V, "FLOAT", (2300, y - 500)), stepping,
                                        (2450, y - 450)), (2450, y - 300))
    sim_geo = b.store(sim_geo, ATTR_DELAY_W, "FLOAT", "POINT", w_new, (2450, y))
    b.feed(_active_input(sim_out, "Geometry"), sim_geo)

    sampled = b.node("GeometryNodeSampleIndex", (2750, y), data_type="FLOAT", domain="POINT")
    b.feed(sampled.inputs["Geometry"], _active_output(sim_out, "Geometry"))
    b.feed(_active_input(sampled, "Value"), b.read(ATTR_DELAY_W, "FLOAT", (2600, y - 200)))
    b.feed(sampled.inputs["Index"], b.index((2600, y - 300)))
    w_final = b.switch("FLOAT", I("Delay Enable"), w_field, _active_output(sampled, "Value"), (2900, y))

    # Exported to shaders (Attribute node, type Instancer) as cloner_weight.
    clones = b.store(clones, ATTR_WEIGHT, "FLOAT", "INSTANCE", w_final, (2450, 300))
    weight = b.read(ATTR_WEIGHT, "FLOAT", (2450, -300))

    # -------------------------------------------------------------------
    # 9. EFFECTORS: Falloff (plain) -> Step -> Random
    # -------------------------------------------------------------------
    x = 2600

    def transform(geo, w_pos, w_rot, w_scl, label_x):
        tr = b.node("GeometryNodeTranslateInstances", (label_x, 300))
        tr.inputs["Local Space"].default_value = False
        b.feed(tr.inputs["Instances"], geo)
        b.feed(tr.inputs["Translation"], w_pos)
        rt = b.node("GeometryNodeRotateInstances", (label_x + 150, 300))
        rt.inputs["Local Space"].default_value = True
        b.feed(rt.inputs["Instances"], tr.outputs["Instances"])
        b.feed(rt.inputs["Rotation"], w_rot)
        sc = b.node("GeometryNodeScaleInstances", (label_x + 300, 300))
        sc.inputs["Local Space"].default_value = True
        b.feed(sc.inputs["Instances"], rt.outputs["Instances"])
        b.feed(sc.inputs["Scale"], b.vmath("ADD", (1.0, 1.0, 1.0), w_scl, (label_x + 300, 100)))
        return sc.outputs["Instances"]

    # Falloff effector
    w_eff = b.switch("FLOAT", I("Effector Enable"), 0.0,
                     b.math("MULTIPLY", weight, I("Effector Strength"), (x, -150)), (x, 0))
    clones = transform(clones,
                       b.vmath("SCALE", I("Effector Position"), loc=(x, 150), scale=w_eff),
                       b.vmath("SCALE", I("Effector Rotation"), loc=(x + 150, 150), scale=w_eff),
                       b.vmath("SCALE", I("Effector Scale"), loc=(x + 300, 150), scale=w_eff), x)

    # Step effector: normalized clone index ramps 0 -> 1 along the clones
    x = 3000
    step_mask = b.switch("FLOAT", I("Step Use Falloff"), 1.0, weight, (x, -150))
    w_step = b.switch("FLOAT", I("Step Enable"), 0.0,
                      b.math("MULTIPLY", b.read(ATTR_INDEX, "FLOAT", (x, -300)), step_mask, (x + 150, -150)),
                      (x + 150, 0))
    clones = transform(clones,
                       b.vmath("SCALE", I("Step Position"), loc=(x, 150), scale=w_step),
                       b.vmath("SCALE", I("Step Rotation"), loc=(x + 150, 150), scale=w_step),
                       b.vmath("SCALE", I("Step Scale"), loc=(x + 300, 150), scale=w_step), x)

    # Random effector, one seed per channel so the three are independent
    x = 3400
    rnd_mask = b.switch("FLOAT", I("Random Use Falloff"), 1.0, weight, (x, -150))
    rnd_gate = b.switch("FLOAT", I("Random Enable"), 0.0, rnd_mask, (x, 0))

    def random_channel(seed_offset, amount, ly):
        rnd = b.node("FunctionNodeRandomValue", (x, ly), data_type="FLOAT_VECTOR")
        _active_input(rnd, "Min").default_value = (-1.0, -1.0, -1.0)
        _active_input(rnd, "Max").default_value = (1.0, 1.0, 1.0)
        b.feed(_active_input(rnd, "Seed"), b.math("ADD", I("Random Seed"), float(seed_offset), (x - 150, ly)))
        weighted = b.vmath("SCALE", _active_output(rnd, "Value"), loc=(x + 150, ly), scale=rnd_gate)
        return b.vmath("MULTIPLY", weighted, amount, (x + 300, ly))

    clones = transform(clones,
                       random_channel(0, I("Random Position"), -400),
                       random_channel(101, I("Random Rotation"), -600),
                       random_channel(202, I("Random Scale"), -800), x)

    clones = _build_extra_effectors(b, I, clones, weight, transform)

    # -------------------------------------------------------------------
    # 10. OPTIONAL REALIZE + OUTPUT
    # -------------------------------------------------------------------
    real = b.node("GeometryNodeRealizeInstances", (3800, 500))
    b.feed(real.inputs["Geometry"], clones)
    out = b.switch("GEOMETRY", I("Realize Instances"), clones, real.outputs["Geometry"], (3950, 300))
    b.feed(g_out.inputs["Geometry"], out)


def _build_extra_effectors(b, I, clones, weight, transform):
    """Shader, Sound, Time, Target and Push Apart effectors (in that order)."""

    def mask(enable, use_falloff, x):
        m = b.switch("FLOAT", I(use_falloff), 1.0, weight, (x, -1100))
        return b.switch("FLOAT", I(enable), 0.0, m, (x, -1000))

    def apply(geo, w, prefix, scale_name, x):
        return transform(geo,
                         b.vmath("SCALE", I(prefix + " Position"), loc=(x, -1200), scale=w),
                         b.vmath("SCALE", I(prefix + " Rotation"), loc=(x + 150, -1200), scale=w),
                         b.vmath("SCALE", I(scale_name), loc=(x + 300, -1200), scale=w), x)

    # -- Shader: Noise / Voronoi / Wave / Image sampled at each clone -------
    x = 3800
    coord = b.vmath("SCALE", b.vmath("ADD", b.position((x - 300, -1400)), I("Shader Offset"), (x - 150, -1400)),
                    loc=(x, -1400), scale=I("Shader Scale"))
    noise = b.node("ShaderNodeTexNoise", (x, -1600), noise_dimensions="3D")
    # Perlin noise is exactly 0.5 on whole-number coordinates, where evenly
    # spaced clones often sit, so the pattern is shifted off the lattice.
    b.feed(noise.inputs["Vector"], b.vmath("ADD", coord, (0.371, 0.613, 0.137), (x - 100, -1600)))
    noise.inputs["Scale"].default_value = 1.0
    voro = b.node("ShaderNodeTexVoronoi", (x, -1800))
    b.feed(voro.inputs["Vector"], coord)
    voro.inputs["Scale"].default_value = 1.0
    wave = b.node("ShaderNodeTexWave", (x, -2000))
    b.feed(wave.inputs["Vector"], coord)
    wave.inputs["Scale"].default_value = 1.0
    img = b.node("GeometryNodeImageTexture", (x, -2200))
    b.feed(img.inputs["Image"], I("Shader Image"))
    b.feed(img.inputs["Vector"], coord)
    img_v = b.vmath("DOT_PRODUCT", _active_output(img, "Color"), (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0), (x + 150, -2200))
    pattern = b.index_switch("FLOAT", I("Shader Pattern"), [
        _active_output(noise, "Factor", "Fac"),
        b.math("MINIMUM", _active_output(voro, "Distance"), 1.0, (x + 150, -1800)),
        _active_output(wave, "Factor", "Fac"),
        img_v,
    ], (x + 300, -1700))
    shaped = b.math("ADD", b.math("MULTIPLY", b.math("SUBTRACT", pattern, 0.5, (x + 450, -1700)),
                                  I("Shader Contrast"), (x + 600, -1700)), 0.5, (x + 750, -1700), clamp=True)
    w = b.math("MULTIPLY", shaped, mask("Shader Enable", "Shader Use Falloff", x), (x + 900, -1500))
    clones = apply(clones, w, "Shader", "Shader Scale Amount", x)

    # -- Sound: one level for all clones, or an equalizer along the index ---
    x = 4300
    level = b.math("MULTIPLY", I("Sound Level"), I("Sound Gain"), (x, -1400))
    idx = b.read(ATTR_INDEX, "FLOAT", (x, -1550))
    eq = b.map_range(idx, b.math("SUBTRACT", level, 0.15, (x + 150, -1550)), level, 1.0, 0.0, (x + 300, -1550))
    sound_w = b.index_switch("FLOAT", I("Sound Mode"), [level, eq], (x + 450, -1450))
    w = b.math("MULTIPLY", sound_w, mask("Sound Enable", "Sound Use Falloff", x), (x + 600, -1400))
    clones = apply(clones, w, "Sound", "Sound Scale", x)

    # -- Time: grows with scene time ----------------------------------------
    x = 4800
    seconds = b.node("GeometryNodeInputSceneTime", (x, -1400)).outputs["Seconds"]
    w = b.math("MULTIPLY", b.math("MULTIPLY", seconds, I("Time Speed"), (x + 150, -1400)),
               mask("Time Enable", "Time Use Falloff", x), (x + 300, -1400))
    clones = apply(clones, w, "Time", "Time Scale", x)

    # -- Target: turn one axis toward an object ------------------------------
    x = 5300
    tgt = b.object_info(I("Target Object"), (x, -1400))
    tgt_scale = b.vmath("DOT_PRODUCT", b.vmath("ABSOLUTE", tgt.outputs["Scale"], loc=(x, -1600)),
                        (1.0, 1.0, 1.0), (x + 150, -1600))
    has_tgt = b.compare("FLOAT", "GREATER_THAN", tgt_scale, 1e-6, (x + 300, -1600))
    factor = b.math("MULTIPLY", b.math("MULTIPLY", I("Target Strength"), has_tgt, (x + 450, -1600)),
                    mask("Target Enable", "Target Use Falloff", x), (x + 600, -1600))
    current = b.node("GeometryNodeInputInstanceRotation", (x, -1800)).outputs["Rotation"]
    direction = b.vmath("SUBTRACT", tgt.outputs["Location"], b.position((x, -2000)), (x + 150, -2000))
    aimed = []
    for i, axis in enumerate(("X", "Y", "Z")):
        nd = b.node("FunctionNodeAlignRotationToVector", (x + 300, -1800 - 150 * i), axis=axis, pivot_axis="AUTO")
        b.feed(nd.inputs["Rotation"], current)
        b.feed(nd.inputs["Factor"], factor)
        b.feed(nd.inputs["Vector"], direction)
        aimed.append(nd.outputs["Rotation"])
    aim = b.index_switch("ROTATION", I("Target Axis"), aimed, (x + 500, -1800))
    inv = b.node("FunctionNodeInvertRotation", (x + 500, -2000))
    b.feed(inv.inputs["Rotation"], current)
    # Local-space delta inverse(current) * aim, applied around each clone's own
    # origin (world-space Rotate Instances would also swing positions).
    delta = b.node("FunctionNodeRotateRotation", (x + 650, -1900), rotation_space="LOCAL")
    b.feed(delta.inputs["Rotation"], inv.outputs["Rotation"])
    b.feed(delta.inputs["Rotate By"], aim)
    rot = b.node("GeometryNodeRotateInstances", (x + 800, 300))
    rot.inputs["Local Space"].default_value = True
    b.feed(rot.inputs["Instances"], clones)
    b.feed(rot.inputs["Rotation"], delta.outputs["Rotation"])
    clones = rot.outputs["Instances"]

    # -- Push Apart: relax clone positions in a repeat zone ------------------
    x = 6000
    gate = mask("Push Enable", "Push Use Falloff", x)
    pts = b.node("GeometryNodeInstancesToPoints", (x, -1400))
    b.feed(pts.inputs["Instances"], clones)
    pts = b.store(pts.outputs["Points"], "cloner_push_mask", "FLOAT", "POINT", gate, (x + 150, -1400))
    rep_in = b.node("GeometryNodeRepeatInput", (x + 300, -1400))
    rep_out = b.node("GeometryNodeRepeatOutput", (x + 1100, -1400))
    rep_in.pair_with_output(rep_out)
    b.feed(rep_in.inputs["Iterations"], I("Push Iterations"))
    b.feed(_active_input(rep_in, "Geometry"), pts)
    cur = _active_output(rep_in, "Geometry")
    near = b.node("GeometryNodeIndexOfNearest", (x + 450, -1600))
    b.feed(near.inputs["Position"], b.position((x + 300, -1600)))
    near_pos = b.node("GeometryNodeSampleIndex", (x + 600, -1600), data_type="FLOAT_VECTOR", domain="POINT")
    b.feed(near_pos.inputs["Geometry"], cur)
    b.feed(_active_input(near_pos, "Value"), b.position((x + 450, -1800)))
    b.feed(near_pos.inputs["Index"], near.outputs["Index"])
    away = b.vmath("SUBTRACT", b.position((x + 600, -1900)), _active_output(near_pos, "Value"), (x + 750, -1700))
    overlap = b.math("MAXIMUM", b.math("SUBTRACT", I("Push Radius"), b.vmath("LENGTH", away, loc=(x + 750, -1900)),
                                       (x + 900, -1900)), 0.0, (x + 900, -2000))
    push = b.vmath("SCALE", b.vmath("NORMALIZE", away, loc=(x + 900, -1700)), loc=(x + 1000, -1700),
                   scale=b.math("MULTIPLY", b.math("MULTIPLY", overlap, 0.5, (x + 1000, -1900)),
                                b.read("cloner_push_mask", "FLOAT", (x + 900, -2100)), (x + 1000, -2000)))
    moved = b.node("GeometryNodeSetPosition", (x + 1000, -1400))
    b.feed(moved.inputs["Geometry"], cur)
    b.feed(moved.inputs["Offset"], push)
    b.feed(_active_input(rep_out, "Geometry"), moved.outputs["Geometry"])
    relaxed = b.node("GeometryNodeSampleIndex", (x + 1250, -1400), data_type="FLOAT_VECTOR", domain="POINT")
    b.feed(relaxed.inputs["Geometry"], _active_output(rep_out, "Geometry"))
    b.feed(_active_input(relaxed, "Value"), b.position((x + 1100, -1600)))
    b.feed(relaxed.inputs["Index"], b.index((x + 1100, -1700)))
    offset = b.vmath("SCALE", b.vmath("SUBTRACT", _active_output(relaxed, "Value"), b.position((x + 1250, -1600)),
                                      (x + 1400, -1500)), loc=(x + 1550, -1500), scale=I("Push Strength"))
    tr = b.node("GeometryNodeTranslateInstances", (x + 1700, 300))
    tr.inputs["Local Space"].default_value = False
    b.feed(tr.inputs["Instances"], clones)
    b.feed(tr.inputs["Translation"], offset)
    return tr.outputs["Instances"]


def get_or_create_cloner_node_group(force_rebuild=False):
    """Return the shared cloner tree, building or upgrading it if needed."""
    nt = bpy.data.node_groups.get(NODE_GROUP_NAME)
    if nt and not force_rebuild and nt.get("cloner_tree_version") == TREE_VERSION:
        return nt
    if nt is None:
        nt = bpy.data.node_groups.new(NODE_GROUP_NAME, "GeometryNodeTree")
    _sync_interface(nt)
    _build_nodes(nt)
    nt["cloner_tree_version"] = TREE_VERSION
    return nt


# ---------------------------------------------------------------------------
# Modifier input access (Blender 4.2 - 5.x)
# ---------------------------------------------------------------------------

def _ident(nt, name):
    if nt is None:
        return None
    for item in nt.interface.items_tree:
        if item.item_type == "SOCKET" and item.in_out == "INPUT" and item.name == name:
            return item.identifier
    return None


def _input_holder(mod, ident):
    """Return (struct, prop_name) to read/write/draw one modifier input."""
    props = getattr(mod, "properties", None)
    inputs = getattr(props, "inputs", None) if props is not None else None
    if inputs is not None and hasattr(inputs, ident):
        return getattr(inputs, ident), "value"  # Blender 5.x
    return mod, f'["{ident}"]'  # Blender 4.x ID properties


def get_input(mod, name, fallback=None):
    ident = _ident(mod.node_group, name)
    if not ident:
        return fallback
    holder, prop = _input_holder(mod, ident)
    if prop == "value":
        return holder.value
    return mod.get(ident, fallback)


def set_input(mod, name, val):
    ident = _ident(mod.node_group, name)
    if not ident:
        return False
    holder, prop = _input_holder(mod, ident)
    current = holder.value if prop == "value" else mod.get(ident)
    try:
        same = tuple(current) == tuple(val)
    except TypeError:
        same = current == val
    if same:
        return False
    if prop == "value":
        holder.value = val
    else:
        mod[ident] = val
    mod.id_data.update_tag()
    return True


def draw_input(layout, mod, name, text=None, **kwargs):
    ident = _ident(mod.node_group, name)
    if not ident:
        layout.label(text=f"Missing input: {name}", icon="ERROR")
        return
    holder, prop = _input_holder(mod, ident)
    layout.prop(holder, prop, text=name if text is None else text, **kwargs)


def get_cloner_modifier(obj):
    if obj is None or not obj.procedural_cloner.is_cloner:
        return None
    mod = obj.modifiers.get(MODIFIER_NAME)
    if mod is None or mod.type != "NODES" or mod.node_group is None:
        return None
    return mod


# ---------------------------------------------------------------------------
# Python-side sync (dropdowns + things Geometry Nodes cannot do)
# ---------------------------------------------------------------------------

ENUM_SOCKETS = {
    "mode": "Mode",
    "falloff_shape": "Falloff Shape",
    "spline_count_mode": "Spline Count Mode",
    "surface_mode": "Surface Mode",
    "shader_pattern": "Shader Pattern",
    "sound_mode": "Sound Mode",
    "target_axis": "Target Axis",
}


def _enum_index(cfg, prop):
    return cfg.bl_rna.properties[prop].enum_items[getattr(cfg, prop)].value


def write_enums(obj):
    mod = get_cloner_modifier(obj)
    if mod is None:
        return
    cfg = obj.procedural_cloner
    for prop, sock in ENUM_SOCKETS.items():
        set_input(mod, sock, _enum_index(cfg, prop))


def _set_hidden(ob, hidden):
    if ob is None:
        return
    if ob.hide_viewport != hidden:
        ob.hide_viewport = hidden
    if ob.hide_render != hidden:
        ob.hide_render = hidden


def sync_side_effects(obj):
    """Hide/unhide the source and keep the gizmo's drawn size = radius."""
    mod = get_cloner_modifier(obj)
    if mod is None:
        return
    cfg = obj.procedural_cloner

    source = get_input(mod, "Source Object")
    if source == obj:
        source = None
    previous = cfg.last_source
    if previous is not None and previous != source and previous != obj:
        _set_hidden(previous, False)
    if source is not None:
        _set_hidden(source, cfg.hide_source)
    if cfg.last_source != source:
        cfg.last_source = source

    gizmo = get_input(mod, "Effector Object")
    if gizmo is not None and gizmo.type == "EMPTY" and cfg.falloff_shape in {"SPHERE", "PLANE"}:
        radius = get_input(mod, "Falloff Radius", 1.0)
        if abs(gizmo.empty_display_size - radius) > 1e-6:
            gizmo.empty_display_size = radius


def _on_enum_update(self, context):
    obj = self.id_data
    write_enums(obj)
    sync_side_effects(obj)


def _on_hide_update(self, context):
    sync_side_effects(self.id_data)


def _all_cloners():
    return [o for o in bpy.data.objects if o.procedural_cloner.is_cloner]


_in_handler = False


@persistent
def _on_depsgraph_update(scene, depsgraph):
    global _in_handler
    if _in_handler:
        return
    _in_handler = True
    try:
        for upd in depsgraph.updates:
            idb = upd.id
            if isinstance(idb, bpy.types.Object):
                ob = idb.original
                if ob.procedural_cloner.is_cloner:
                    sync_side_effects(ob)
    except ReferenceError:
        pass
    finally:
        _in_handler = False


@persistent
def _on_load_post(*_args):
    _upgrade_file()


def _upgrade_file():
    nt = bpy.data.node_groups.get(NODE_GROUP_NAME)
    if nt is not None and nt.get("cloner_tree_version") != TREE_VERSION:
        get_or_create_cloner_node_group(force_rebuild=True)
        for obj in _all_cloners():
            write_enums(obj)
    return None


# ---------------------------------------------------------------------------
# Property Group (dropdowns + bookkeeping only)
# ---------------------------------------------------------------------------

class CLONER_PG_ObjectSettings(PropertyGroup):
    is_cloner: BoolProperty(default=False, options={"HIDDEN"})
    last_source: PointerProperty(type=bpy.types.Object, options={"HIDDEN"})

    mode: EnumProperty(
        name="Mode",
        items=[
            ("LINEAR", "Linear", "Clone along a step vector", "TRACKING_FORWARDS", 0),
            ("GRID", "Grid", "Clone in a 3D XYZ lattice", "MESH_GRID", 1),
            ("RADIAL", "Radial", "Clone around a circular ring", "MESH_CIRCLE", 2),
            ("SPLINE", "Spline", "Clone along a Curve object", "CURVE_BEZCURVE", 3),
            ("SURFACE", "Surface", "Scatter over a mesh's faces or vertices", "MESH_ICOSPHERE", 4),
        ],
        default="LINEAR",
        update=_on_enum_update,
    )
    falloff_shape: EnumProperty(
        name="Falloff Shape",
        items=[
            ("SPHERE", "Sphere", "Weight fades out from the gizmo's centre", "SPHERE", 0),
            ("PLANE", "Plane", "Weight fades along the gizmo's local Z arrow", "EMPTY_SINGLE_ARROW", 1),
            ("NOISE", "Noise", "Animated 3D noise field (gizmo optional, moves the pattern)", "FORCE_TURBULENCE", 2),
        ],
        default="SPHERE",
        update=_on_enum_update,
    )
    spline_count_mode: EnumProperty(
        name="Distribution",
        items=[
            ("COUNT", "Count", "Fixed number of clones along the curve", 0),
            ("STEP", "Step", "One clone every Step distance", 1),
        ],
        default="COUNT",
        update=_on_enum_update,
    )
    surface_mode: EnumProperty(
        name="Distribute On",
        items=[
            ("FACES", "Faces", "Random scatter across the faces", 0),
            ("VERTICES", "Vertices", "One clone per vertex", 1),
        ],
        default="FACES",
        update=_on_enum_update,
    )
    shader_pattern: EnumProperty(
        name="Pattern",
        items=[
            ("NOISE", "Noise", "Cloudy noise", "FORCE_TURBULENCE", 0),
            ("VORONOI", "Voronoi", "Cells", "MOD_PARTICLE_INSTANCE", 1),
            ("WAVE", "Wave", "Bands", "MOD_WAVE", 2),
            ("IMAGE", "Image", "An image, mapped by clone X/Y position", "IMAGE_DATA", 3),
        ],
        default="NOISE",
        update=_on_enum_update,
    )
    sound_mode: EnumProperty(
        name="Sound Mode",
        items=[
            ("ALL", "All Clones", "Every clone follows the sound level", 0),
            ("EQUALIZER", "Equalizer", "Clones switch on one after another as the level rises", 1),
        ],
        default="ALL",
        update=_on_enum_update,
    )
    target_axis: EnumProperty(
        name="Aim Axis",
        items=[("X", "X", "", 0), ("Y", "Y", "", 1), ("Z", "Z", "", 2)],
        default="X",
        update=_on_enum_update,
    )
    hide_source: BoolProperty(
        name="Hide Source Object",
        description="Hide the original source object in viewport and renders",
        default=True,
        update=_on_hide_update,
    )


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

def _find_active_cloner(context):
    obj = context.active_object
    if obj and obj.procedural_cloner.is_cloner:
        return obj
    return None


class CLONER_OT_CreateCloner(Operator):
    bl_idname = "procedural_cloner.create_cloner"
    bl_label = "Create Cloner"
    bl_description = (
        "Create a Procedural Cloner. The active object becomes the clone source; "
        "another selected Curve starts Spline mode, another selected Mesh starts Surface mode"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT"

    def execute(self, context):
        source = context.active_object
        if source and not source.select_get():
            source = None
        others = [o for o in context.selected_objects if o != source]
        if source and source.procedural_cloner.is_cloner:
            mod = get_cloner_modifier(source)
            source = get_input(mod, "Source Object") if mod else None

        spline_target = next((o for o in others if o.type == "CURVE"), None)
        surface_target = next((o for o in others if o.type == "MESH"), None)

        spawn = source.matrix_world.translation.copy() if source else context.scene.cursor.location.copy()

        mesh = bpy.data.meshes.new("ProceduralCloner_Mesh")
        cloner = bpy.data.objects.new("Procedural_Cloner", mesh)
        cloner.location = spawn
        context.collection.objects.link(cloner)

        nt = get_or_create_cloner_node_group()
        mod = cloner.modifiers.new(name=MODIFIER_NAME, type="NODES")
        mod.node_group = nt

        cfg = cloner.procedural_cloner
        cfg.is_cloner = True
        if source:
            set_input(mod, "Source Object", source)
        if spline_target:
            set_input(mod, "Spline Object", spline_target)
            cfg.mode = "SPLINE"
        elif surface_target:
            set_input(mod, "Surface Object", surface_target)
            cfg.mode = "SURFACE"
        write_enums(cloner)
        sync_side_effects(cloner)

        for o in context.selected_objects:
            o.select_set(False)
        cloner.select_set(True)
        context.view_layer.objects.active = cloner
        return {"FINISHED"}


class CLONER_OT_AddFalloffGizmo(Operator):
    bl_idname = "procedural_cloner.add_falloff_gizmo"
    bl_label = "Create Falloff Gizmo"
    bl_description = "Create an Empty matching the falloff shape and link it as the gizmo"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return get_cloner_modifier(_find_active_cloner(context)) is not None

    def execute(self, context):
        cloner = _find_active_cloner(context)
        mod = get_cloner_modifier(cloner)
        cfg = cloner.procedural_cloner

        gizmo = bpy.data.objects.new(f"{cloner.name}_Falloff", None)
        gizmo.empty_display_type = {"SPHERE": "SPHERE", "PLANE": "SINGLE_ARROW"}.get(cfg.falloff_shape, "PLAIN_AXES")
        gizmo.empty_display_size = get_input(mod, "Falloff Radius", 1.0)
        gizmo.location = cloner.matrix_world.translation.copy()
        context.collection.objects.link(gizmo)

        set_input(mod, "Effector Object", gizmo)
        set_input(mod, "Effector Enable", True)

        for o in context.selected_objects:
            o.select_set(False)
        gizmo.select_set(True)
        context.view_layer.objects.active = gizmo
        return {"FINISHED"}


class CLONER_OT_RebuildNodeTree(Operator):
    bl_idname = "procedural_cloner.rebuild_node_tree"
    bl_label = "Rebuild Node Tree"
    bl_description = "Regenerate the Geometry Nodes setup (values and keyframes are kept)"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _find_active_cloner(context) is not None

    def execute(self, context):
        nt = get_or_create_cloner_node_group(force_rebuild=True)
        for obj in _all_cloners():
            mod = obj.modifiers.get(MODIFIER_NAME)
            if mod is None:
                mod = obj.modifiers.new(name=MODIFIER_NAME, type="NODES")
            if mod.node_group != nt:
                mod.node_group = nt
            write_enums(obj)
            sync_side_effects(obj)
        self.report({"INFO"}, "Procedural Cloner node tree rebuilt")
        return {"FINISHED"}


class CLONER_OT_ConvertToObjects(Operator):
    bl_idname = "procedural_cloner.convert_to_objects"
    bl_label = "Make Editable (Apply)"
    bl_description = "Realize instances and apply the Cloner modifier into standard mesh geometry"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and get_cloner_modifier(_find_active_cloner(context)) is not None

    def execute(self, context):
        cloner = _find_active_cloner(context)
        mod = get_cloner_modifier(cloner)
        if get_input(mod, "Source Object") is None:
            self.report({"WARNING"}, "Cloner has no Source Object to apply")
            return {"CANCELLED"}
        set_input(mod, "Realize Instances", True)
        with context.temp_override(object=cloner, active_object=cloner):
            bpy.ops.object.modifier_apply(modifier=MODIFIER_NAME)
        cloner.procedural_cloner.is_cloner = False
        self.report({"INFO"}, f"Applied '{cloner.name}' to mesh")
        return {"FINISHED"}


class CLONER_OT_AddWeightMaterial(Operator):
    bl_idname = "procedural_cloner.add_weight_material"
    bl_label = "Create Weight Material"
    bl_description = (
        "Create a material that colours clones by cloner_weight or cloner_index "
        "through a Color Ramp, and assign it to the Source object"
    )
    bl_options = {"REGISTER", "UNDO"}

    attribute: EnumProperty(
        name="Drive By",
        items=[
            (ATTR_WEIGHT, "Falloff Weight", "Falloff weight per clone (0-1)"),
            (ATTR_INDEX, "Clone Index", "Normalized clone index (0-1)"),
        ],
        default=ATTR_WEIGHT,
    )

    @classmethod
    def poll(cls, context):
        mod = get_cloner_modifier(_find_active_cloner(context))
        return mod is not None and get_input(mod, "Source Object") is not None

    def execute(self, context):
        mod = get_cloner_modifier(_find_active_cloner(context))
        source = get_input(mod, "Source Object")
        if source.type not in {"MESH", "CURVE", "SURFACE", "META", "FONT"}:
            self.report({"WARNING"}, "Source object cannot hold materials")
            return {"CANCELLED"}

        label = "Weight" if self.attribute == ATTR_WEIGHT else "Index"
        mat = bpy.data.materials.new(f"Cloner {label} Shader")
        mat.use_nodes = True
        nodes = mat.node_tree.nodes
        links = mat.node_tree.links
        bsdf = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None)
        if bsdf is None:
            bsdf = nodes.new("ShaderNodeBsdfPrincipled")
            out = next(n for n in nodes if n.type == "OUTPUT_MATERIAL")
            links.new(bsdf.outputs[0], out.inputs["Surface"])

        # Instancer = live instances; Geometry = after Realize / Apply.
        a_inst = nodes.new("ShaderNodeAttribute")
        a_inst.attribute_type = "INSTANCER"
        a_inst.attribute_name = self.attribute
        a_inst.location = (-900, 150)
        a_geo = nodes.new("ShaderNodeAttribute")
        a_geo.attribute_type = "GEOMETRY"
        a_geo.attribute_name = self.attribute
        a_geo.location = (-900, -100)
        mx = nodes.new("ShaderNodeMath")
        mx.operation = "MAXIMUM"
        mx.location = (-650, 50)
        links.new(a_inst.outputs["Fac"], mx.inputs[0])
        links.new(a_geo.outputs["Fac"], mx.inputs[1])
        ramp = nodes.new("ShaderNodeValToRGB")
        ramp.location = (-450, 50)
        ramp.color_ramp.elements[0].color = (0.05, 0.1, 0.8, 1.0)
        ramp.color_ramp.elements[1].color = (1.0, 0.35, 0.05, 1.0)
        links.new(mx.outputs[0], ramp.inputs["Fac"])
        links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])

        if len(source.material_slots) == 0:
            source.data.materials.append(mat)
        else:
            source.material_slots[0].material = mat
        self.report({"INFO"}, f"Assigned '{mat.name}' to '{source.name}' (slot 1)")
        return {"FINISHED"}


def _input_fcurves(obj):
    """F-Curves of an object's action, for legacy and layered (4.4+) actions."""
    ad = obj.animation_data
    action = ad.action if ad else None
    if action is None:
        return None
    try:
        from bpy_extras import anim_utils
        bag = anim_utils.action_get_channelbag_for_slot(action, ad.action_slot)
        return bag.fcurves if bag is not None else None
    except (ImportError, AttributeError):
        return getattr(action, "fcurves", None)


def sound_envelope(path, fps, frame_count, band="ALL", smoothing=0.3):
    """Loudness per frame (0-1) of a sound file, using Blender's audio module."""
    import aud
    import numpy as np

    snd = aud.Sound(path)
    if band == "LOW":
        snd = snd.lowpass(200.0, 0.7)
    elif band == "MID":
        snd = snd.highpass(200.0, 0.7).lowpass(2500.0, 0.7)
    elif band == "HIGH":
        snd = snd.highpass(2500.0, 0.7)
    rate = snd.specs[0]
    data = np.asarray(snd.data(), dtype=np.float32)
    if data.ndim > 1:
        data = data.mean(axis=1)
    per = rate / fps
    env = np.zeros(frame_count, dtype=np.float32)
    for i in range(frame_count):
        a, b = int(i * per), int((i + 1) * per)
        chunk = data[a:b]
        if chunk.size:
            env[i] = float(np.sqrt(np.mean(chunk * chunk)))
    peak = float(env.max()) if env.size else 0.0
    if peak > 0:
        env /= peak
    smoothing = min(max(smoothing, 0.0), 0.95)
    for i in range(1, frame_count):  # Fast attack, slow release.
        if env[i] < env[i - 1]:
            env[i] = env[i - 1] * smoothing + env[i] * (1.0 - smoothing)
    return env


class CLONER_OT_BakeSound(Operator):
    bl_idname = "procedural_cloner.bake_sound"
    bl_label = "Bake Sound"
    bl_description = (
        "Read an audio file and key its loudness on every frame into Sound Level, "
        "so the Sound effector follows the music"
    )
    bl_options = {"REGISTER", "UNDO"}

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.wav;*.mp3;*.ogg;*.flac;*.aac;*.m4a", options={"HIDDEN"})
    band: EnumProperty(
        name="Frequencies",
        items=[
            ("ALL", "Full Range", "Overall loudness"),
            ("LOW", "Bass", "Below about 200 Hz (kicks, bass)"),
            ("MID", "Mids", "About 200-2500 Hz (vocals, snares)"),
            ("HIGH", "Highs", "Above about 2500 Hz (hats, cymbals)"),
        ],
        default="ALL",
    )
    smoothing: FloatProperty(
        name="Smoothing", description="How slowly the level falls after a hit", default=0.4, min=0.0, max=0.95,
    )
    add_strip: BoolProperty(
        name="Add to Timeline", description="Also add the sound to the Sequencer so it plays with the animation",
        default=True,
    )

    @classmethod
    def poll(cls, context):
        return get_cloner_modifier(_find_active_cloner(context)) is not None

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        path = bpy.path.abspath(self.filepath)
        cloner = _find_active_cloner(context)
        mod = get_cloner_modifier(cloner)
        scene = context.scene
        fps = scene.render.fps / scene.render.fps_base
        start, end = scene.frame_start, scene.frame_end
        try:
            env = sound_envelope(path, fps, end - start + 1, self.band, self.smoothing)
        except Exception as exc:  # aud raises plain Exceptions for unreadable files
            self.report({"ERROR"}, f"Could not read the sound: {exc}")
            return {"CANCELLED"}

        ident = _ident(mod.node_group, "Sound Level")
        holder, prop = _input_holder(mod, ident)
        data_path = (holder.path_from_id("value") if prop == "value" else f'modifiers["{mod.name}"]{prop}')
        fcurves = _input_fcurves(cloner)
        if fcurves is not None:
            for fc in [fc for fc in fcurves if fc.data_path == data_path]:
                fcurves.remove(fc)
        set_input(mod, "Sound Level", float(env[0]))
        cloner.keyframe_insert(data_path=data_path, frame=start)
        fcurves = _input_fcurves(cloner)
        fc = next((f for f in fcurves if f.data_path == data_path), None) if fcurves is not None else None
        if fc is None:
            self.report({"ERROR"}, "Could not create the Sound Level keyframes")
            return {"CANCELLED"}
        fc.keyframe_points.clear()
        fc.keyframe_points.add(len(env))
        co = []
        for i, v in enumerate(env):
            co += [start + i, float(v)]
        fc.keyframe_points.foreach_set("co", co)
        for kp in fc.keyframe_points:
            kp.interpolation = "LINEAR"
        fc.update()

        set_input(mod, "Sound Enable", True)
        if self.add_strip:
            se = scene.sequence_editor or scene.sequence_editor_create()
            # Blender 5 renamed sequences to strips; an empty collection is falsy.
            strips = se.strips if hasattr(se, "strips") else getattr(se, "sequences", None)
            name = bpy.path.basename(path)
            if strips is not None and not any(getattr(s, "sound", None) and
                                              bpy.path.abspath(s.sound.filepath) == path for s in strips):
                try:
                    strips.new_sound(name=name, filepath=path, channel=1, frame_start=start)
                except (RuntimeError, TypeError):
                    pass
        self.report({"INFO"}, f"Baked {len(env)} frames of sound into Sound Level")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# UI Panels
# ---------------------------------------------------------------------------

def _cloner_and_mod(context):
    obj = _find_active_cloner(context)
    return obj, get_cloner_modifier(obj)


class _ClonerSubPanel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Cloner"
    bl_parent_id = "CLONER_PT_MainPanel"

    @classmethod
    def poll(cls, context):
        return _cloner_and_mod(context)[1] is not None


class CLONER_PT_MainPanel(Panel):
    bl_label = "Procedural Cloner"
    bl_idname = "CLONER_PT_MainPanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Cloner"

    def draw(self, context):
        layout = self.layout
        cloner, mod = _cloner_and_mod(context)

        row = layout.row()
        row.scale_y = 1.3
        row.operator("procedural_cloner.create_cloner", text="Create Cloner from Selected", icon="ADD")

        if cloner is None:
            layout.box().label(text="Select a Cloner object to edit parameters.", icon="INFO")
            return
        if mod is None:
            box = layout.box()
            box.label(text="Cloner modifier is missing.", icon="ERROR")
            box.operator("procedural_cloner.rebuild_node_tree", text="Rebuild", icon="FILE_REFRESH")
            return

        cfg = cloner.procedural_cloner
        layout.separator()
        grid = layout.grid_flow(row_major=True, columns=3, even_columns=True, align=True)
        grid.prop(cfg, "mode", expand=True)

        box = layout.box()
        draw_input(box, mod, "Source Object", text="Source")
        if get_input(mod, "Source Object") is None:
            box.label(text="Pick a Source object to clone.", icon="ERROR")
        row = box.row(align=True)
        row.prop(cfg, "hide_source", text="Hide Source")
        draw_input(row, mod, "Realize Instances", text="Realize")

        dist = layout.box()
        col = dist.column(align=True)
        if cfg.mode == "LINEAR":
            dist.label(text="Linear Distribution", icon="TRACKING_FORWARDS")
            draw_input(dist, mod, "Linear Count", text="Count")
            draw_input(dist, mod, "Linear Offset", text="Step Offset")
            draw_input(dist, mod, "Linear Step Rotation", text="Step Rotation")
        elif cfg.mode == "GRID":
            dist.label(text="Grid Distribution", icon="MESH_GRID")
            col = dist.column(align=True)
            draw_input(col, mod, "Grid Count X", text="Count X")
            draw_input(col, mod, "Grid Count Y", text="Y")
            draw_input(col, mod, "Grid Count Z", text="Z")
            draw_input(dist, mod, "Grid Spacing", text="Spacing")
            draw_input(dist, mod, "Grid Center", text="Center Grid")
        elif cfg.mode == "RADIAL":
            dist.label(text="Radial Distribution", icon="MESH_CIRCLE")
            draw_input(dist, mod, "Radial Count", text="Count")
            draw_input(dist, mod, "Radial Radius", text="Radius")
            draw_input(dist, mod, "Radial Align", text="Face Outward")
        elif cfg.mode == "SPLINE":
            dist.label(text="Spline Distribution", icon="CURVE_BEZCURVE")
            draw_input(dist, mod, "Spline Object", text="Curve")
            if get_input(mod, "Spline Object") is None:
                dist.label(text="Pick a Curve object.", icon="ERROR")
            dist.row().prop(cfg, "spline_count_mode", expand=True)
            if cfg.spline_count_mode == "COUNT":
                draw_input(dist, mod, "Spline Count", text="Count")
            else:
                draw_input(dist, mod, "Spline Step", text="Step")
            col = dist.column(align=True)
            draw_input(col, mod, "Spline Start", text="Start")
            draw_input(col, mod, "Spline End", text="End")
            draw_input(col, mod, "Spline Offset", text="Offset")
            row = dist.row(align=True)
            draw_input(row, mod, "Spline Loop", text="Loop")
            draw_input(row, mod, "Spline Align", text="Align")
            draw_input(dist, mod, "Spline Bank", text="Banking")
        elif cfg.mode == "SURFACE":
            dist.label(text="Surface Distribution", icon="MESH_ICOSPHERE")
            draw_input(dist, mod, "Surface Object", text="Surface")
            if get_input(mod, "Surface Object") is None:
                dist.label(text="Pick a Mesh object.", icon="ERROR")
            dist.row().prop(cfg, "surface_mode", expand=True)
            if cfg.surface_mode == "FACES":
                draw_input(dist, mod, "Surface Count", text="Count")
                draw_input(dist, mod, "Surface Seed", text="Seed")
            draw_input(dist, mod, "Surface Align", text="Align to Normals")

        row = layout.row(align=True)
        row.operator("procedural_cloner.rebuild_node_tree", text="Rebuild", icon="FILE_REFRESH")
        row.operator("procedural_cloner.convert_to_objects", text="Apply to Mesh", icon="CHECKMARK")


class CLONER_PT_Falloff(_ClonerSubPanel, Panel):
    bl_label = "Falloff"
    bl_idname = "CLONER_PT_Falloff"

    def draw(self, context):
        layout = self.layout
        cloner, mod = _cloner_and_mod(context)
        cfg = cloner.procedural_cloner

        layout.row().prop(cfg, "falloff_shape", expand=True)

        row = layout.row(align=True)
        draw_input(row, mod, "Effector Object", text="Gizmo")
        row.operator("procedural_cloner.add_falloff_gizmo", text="", icon="EMPTY_AXIS")
        has_gizmo = get_input(mod, "Effector Object") is not None
        if not has_gizmo and cfg.falloff_shape != "NOISE":
            layout.label(text="Add a gizmo to activate the falloff.", icon="INFO")

        col = layout.column(align=True)
        if cfg.falloff_shape == "NOISE":
            draw_input(col, mod, "Noise Scale", text="Scale")
            draw_input(col, mod, "Noise Speed", text="Speed")
            draw_input(col, mod, "Noise Contrast", text="Contrast")
            draw_input(col, mod, "Noise Seed", text="Seed")
        else:
            draw_input(col, mod, "Falloff Radius", text="Radius" if cfg.falloff_shape == "SPHERE" else "Distance")
            draw_input(col, mod, "Falloff Softness", text="Softness")
        draw_input(layout, mod, "Falloff Invert", text="Invert")

        box = layout.box()
        row = box.row()
        draw_input(row, mod, "Delay Enable", text="Delay (Inertia)")
        if get_input(mod, "Delay Enable"):
            col = box.column(align=True)
            draw_input(col, mod, "Delay Strength", text="Strength")
            draw_input(col, mod, "Delay Spring", text="Spring")
            box.label(text="Play from the start frame to simulate.", icon="PLAY")


class CLONER_PT_FalloffEffector(_ClonerSubPanel, Panel):
    bl_label = "Falloff Effector"
    bl_idname = "CLONER_PT_FalloffEffector"

    def draw_header(self, context):
        draw_input(self.layout, _cloner_and_mod(context)[1], "Effector Enable", text="")

    def draw(self, context):
        layout = self.layout
        mod = _cloner_and_mod(context)[1]
        layout.enabled = bool(get_input(mod, "Effector Enable"))
        draw_input(layout, mod, "Effector Strength", text="Strength")
        draw_input(layout, mod, "Effector Position", text="Position")
        draw_input(layout, mod, "Effector Rotation", text="Rotation")
        draw_input(layout, mod, "Effector Scale", text="Scale")


class CLONER_PT_StepEffector(_ClonerSubPanel, Panel):
    bl_label = "Step Effector"
    bl_idname = "CLONER_PT_StepEffector"
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        draw_input(self.layout, _cloner_and_mod(context)[1], "Step Enable", text="")

    def draw(self, context):
        layout = self.layout
        mod = _cloner_and_mod(context)[1]
        layout.enabled = bool(get_input(mod, "Step Enable"))
        layout.label(text="First clone 0, last clone full")
        draw_input(layout, mod, "Step Use Falloff", text="Mask by Falloff")
        draw_input(layout, mod, "Step Position", text="Position")
        draw_input(layout, mod, "Step Rotation", text="Rotation")
        draw_input(layout, mod, "Step Scale", text="Scale")


class CLONER_PT_RandomEffector(_ClonerSubPanel, Panel):
    bl_label = "Random Effector"
    bl_idname = "CLONER_PT_RandomEffector"
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        draw_input(self.layout, _cloner_and_mod(context)[1], "Random Enable", text="")

    def draw(self, context):
        layout = self.layout
        mod = _cloner_and_mod(context)[1]
        layout.enabled = bool(get_input(mod, "Random Enable"))
        row = layout.row(align=True)
        draw_input(row, mod, "Random Seed", text="Seed")
        draw_input(row, mod, "Random Use Falloff", text="Use Falloff", toggle=True)
        draw_input(layout, mod, "Random Position", text="Position")
        draw_input(layout, mod, "Random Rotation", text="Rotation")
        draw_input(layout, mod, "Random Scale", text="Scale")


class _EffectorPanel(_ClonerSubPanel):
    bl_options = {"DEFAULT_CLOSED"}
    prefix = ""
    scale_name = ""

    def draw_header(self, context):
        draw_input(self.layout, _cloner_and_mod(context)[1], self.prefix + " Enable", text="")

    def draw_amounts(self, layout, mod):
        # Each vector in its own row, so X/Y/Z sit side by side in any container.
        draw_input(layout, mod, self.prefix + " Use Falloff", text="Mask by Falloff")
        draw_input(layout.row(), mod, self.prefix + " Position", text="Position")
        draw_input(layout.row(), mod, self.prefix + " Rotation", text="Rotation")
        draw_input(layout.row(), mod, self.scale_name, text="Scale")


class CLONER_PT_ShaderEffector(_EffectorPanel, Panel):
    bl_label = "Shader Effector"
    bl_idname = "CLONER_PT_ShaderEffector"
    prefix, scale_name = "Shader", "Shader Scale Amount"

    def draw(self, context):
        layout = self.layout
        cloner, mod = _cloner_and_mod(context)
        cfg = cloner.procedural_cloner
        layout.enabled = bool(get_input(mod, "Shader Enable"))
        layout.grid_flow(row_major=True, columns=2, even_columns=True, align=True).prop(
            cfg, "shader_pattern", expand=True)
        if cfg.shader_pattern == "IMAGE":
            draw_input(layout, mod, "Shader Image", text="Image")
        col = layout.column(align=True)
        draw_input(col, mod, "Shader Scale", text="Pattern Scale")
        draw_input(col, mod, "Shader Contrast", text="Contrast")
        draw_input(layout.row(), mod, "Shader Offset", text="Offset")
        self.draw_amounts(layout, mod)


class CLONER_PT_SoundEffector(_EffectorPanel, Panel):
    bl_label = "Sound Effector"
    bl_idname = "CLONER_PT_SoundEffector"
    prefix, scale_name = "Sound", "Sound Scale"

    def draw(self, context):
        layout = self.layout
        cloner, mod = _cloner_and_mod(context)
        cfg = cloner.procedural_cloner
        row = layout.row()
        row.scale_y = 1.2
        row.operator("procedural_cloner.bake_sound", icon="SOUND")
        col = layout.column()
        col.enabled = bool(get_input(mod, "Sound Enable"))
        col.row().prop(cfg, "sound_mode", expand=True)
        sub = col.column(align=True)
        draw_input(sub, mod, "Sound Level", text="Level")
        draw_input(sub, mod, "Sound Gain", text="Gain")
        self.draw_amounts(col, mod)


class CLONER_PT_TimeEffector(_EffectorPanel, Panel):
    bl_label = "Time Effector"
    bl_idname = "CLONER_PT_TimeEffector"
    prefix, scale_name = "Time", "Time Scale"

    def draw(self, context):
        layout = self.layout
        mod = _cloner_and_mod(context)[1]
        layout.enabled = bool(get_input(mod, "Time Enable"))
        layout.label(text="Amounts per second of animation.")
        draw_input(layout, mod, "Time Speed", text="Speed")
        self.draw_amounts(layout, mod)


class CLONER_PT_TargetEffector(_EffectorPanel, Panel):
    bl_label = "Target Effector"
    bl_idname = "CLONER_PT_TargetEffector"
    prefix = "Target"

    def draw(self, context):
        layout = self.layout
        cloner, mod = _cloner_and_mod(context)
        layout.enabled = bool(get_input(mod, "Target Enable"))
        draw_input(layout, mod, "Target Object", text="Target")
        layout.row().prop(cloner.procedural_cloner, "target_axis", expand=True)
        draw_input(layout, mod, "Target Strength", text="Strength")
        draw_input(layout, mod, "Target Use Falloff", text="Mask by Falloff")


class CLONER_PT_PushApartEffector(_EffectorPanel, Panel):
    bl_label = "Push Apart"
    bl_idname = "CLONER_PT_PushApartEffector"
    prefix = "Push"

    def draw(self, context):
        layout = self.layout
        mod = _cloner_and_mod(context)[1]
        layout.enabled = bool(get_input(mod, "Push Enable"))
        col = layout.column(align=True)
        draw_input(col, mod, "Push Radius", text="Radius")
        draw_input(col, mod, "Push Iterations", text="Iterations")
        draw_input(col, mod, "Push Strength", text="Strength")
        draw_input(layout, mod, "Push Use Falloff", text="Mask by Falloff")


class CLONER_PT_Shading(_ClonerSubPanel, Panel):
    bl_label = "Shading Attributes"
    bl_idname = "CLONER_PT_Shading"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.label(text=f"{ATTR_WEIGHT}: falloff weight 0-1")
        col.label(text=f"{ATTR_INDEX}: clone index 0-1")
        col.label(text="Attribute node, type Instancer", icon="NODE_MATERIAL")
        row = layout.row(align=True)
        row.operator("procedural_cloner.add_weight_material", text="Weight Material").attribute = ATTR_WEIGHT
        row.operator("procedural_cloner.add_weight_material", text="Index Material").attribute = ATTR_INDEX


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

CLASSES = (
    CLONER_PG_ObjectSettings,
    CLONER_OT_CreateCloner,
    CLONER_OT_AddFalloffGizmo,
    CLONER_OT_RebuildNodeTree,
    CLONER_OT_ConvertToObjects,
    CLONER_OT_AddWeightMaterial,
    CLONER_OT_BakeSound,
    CLONER_PT_MainPanel,
    CLONER_PT_Falloff,
    CLONER_PT_FalloffEffector,
    CLONER_PT_StepEffector,
    CLONER_PT_RandomEffector,
    CLONER_PT_ShaderEffector,
    CLONER_PT_SoundEffector,
    CLONER_PT_TimeEffector,
    CLONER_PT_TargetEffector,
    CLONER_PT_PushApartEffector,
    CLONER_PT_Shading,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Object.procedural_cloner = PointerProperty(type=CLONER_PG_ObjectSettings)
    bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph_update)
    bpy.app.handlers.load_post.append(_on_load_post)
    # Upgrade a file that is already open when the add-on is enabled/updated.
    bpy.app.timers.register(_upgrade_file, first_interval=0.1)


def unregister():
    for handlers, fn in ((bpy.app.handlers.depsgraph_update_post, _on_depsgraph_update),
                         (bpy.app.handlers.load_post, _on_load_post)):
        if fn in handlers:
            handlers.remove(fn)
    if bpy.app.timers.is_registered(_upgrade_file):
        bpy.app.timers.unregister(_upgrade_file)
    if hasattr(bpy.types.Object, "procedural_cloner"):
        del bpy.types.Object.procedural_cloner
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
