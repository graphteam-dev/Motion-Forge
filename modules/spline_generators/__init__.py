# SPDX-License-Identifier: GPL-2.0-or-later

import math
import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
)
from bpy.types import Operator, Panel, PropertyGroup


GN_MODIFIER_NAME = "Parametric Spline Generator"
BEVEL_MODIFIER_NAME = "Parametric Bevel"


# ---------------------------------------------------------------------------
# Geometry Nodes Socket Helpers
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


def _set_fill_mode(node, mode="NGONS"):
    """Fill Curve mode is a property up to 4.x and a menu socket in 5.x."""
    if hasattr(node, "mode"):
        node.mode = mode
    elif "Mode" in node.inputs:
        node.inputs["Mode"].default_value = "N-gons" if mode == "NGONS" else "Triangles"


def _set_modifier_input(mod, ident, value):
    """Write a Geometry Nodes modifier input on Blender 4.2 - 5.x."""
    props = getattr(mod, "properties", None)
    inputs = getattr(props, "inputs", None) if props is not None else None
    if inputs is not None and hasattr(inputs, ident):
        item = getattr(inputs, ident)
        if item.value != value:
            item.value = value
        return
    try:
        if ident in mod and mod[ident] != value:
            mod[ident] = value
    except TypeError:
        pass


def _link_boolean(links, node, mesh_a, mesh_b):
    """Mesh Boolean: Difference has Mesh 1 / Mesh 2; Union and Intersect take
    every mesh in one multi-input socket (named "Mesh" from 5.0)."""
    enabled = [s for s in node.inputs if s.enabled and s.type == "GEOMETRY"]
    if node.operation == "DIFFERENCE" and len(enabled) >= 2:
        links.new(mesh_a, enabled[0])
        links.new(mesh_b, enabled[1])
    else:
        multi = enabled[-1]
        links.new(mesh_a, multi)
        links.new(mesh_b, multi)


def _add_socket(nt, name, socket_type, default=None, min_val=None, max_val=None, subtype="NONE"):
    sock = nt.interface.new_socket(name=name, in_out="INPUT", socket_type=socket_type)
    if subtype != "NONE" and hasattr(sock, "subtype"):
        sock.subtype = subtype
    if default is not None and hasattr(sock, "default_value"):
        sock.default_value = default
    if min_val is not None and hasattr(sock, "min_value"):
        sock.min_value = min_val
    if max_val is not None and hasattr(sock, "max_value"):
        sock.max_value = max_val
    return sock


# ---------------------------------------------------------------------------
# Node Tree Builders (Lathe, Sweep, Extrude + 2D Boolean)
# ---------------------------------------------------------------------------

def _build_lathe_tree(nt, cfg):
    """Build a Geometry Nodes Parametric Lathe (Revolve + Screw) network."""
    nt.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")

    s_profile = _add_socket(nt, "Profile Curve", "NodeSocketObject")
    s_u_res = _add_socket(nt, "Profile Resolution", "NodeSocketInt", default=32, min_val=2, max_val=512)
    s_close_u = _add_socket(nt, "Close Profile", "NodeSocketBool", default=False)
    s_segments = _add_socket(nt, "Segments", "NodeSocketInt", default=32, min_val=3, max_val=512)
    s_start_ang = _add_socket(nt, "Start Angle", "NodeSocketFloat", default=0.0, subtype="ANGLE")
    s_end_ang = _add_socket(nt, "End Angle", "NodeSocketFloat", default=math.radians(360.0), subtype="ANGLE")
    s_screw = _add_socket(nt, "Screw Offset", "NodeSocketFloat", default=0.0, subtype="DISTANCE")
    s_axis = _add_socket(nt, "Axis", "NodeSocketInt", default=2, min_val=0, max_val=2)
    s_flip = _add_socket(nt, "Flip Normals", "NodeSocketBool", default=False)
    s_smooth = _add_socket(nt, "Shade Smooth", "NodeSocketBool", default=True)

    nodes = nt.nodes
    links = nt.links

    g_in = nodes.new("NodeGroupInput")
    g_in.location = (-1600, 0)

    g_out = nodes.new("NodeGroupOutput")
    g_out.location = (1900, 0)

    # Sample Profile Curve
    prof_info = nodes.new("GeometryNodeObjectInfo")
    prof_info.location = (-1350, 200)
    prof_info.transform_space = "RELATIVE"
    links.new(g_in.outputs[s_profile.name], prof_info.inputs["Object"])

    c2p = nodes.new("GeometryNodeCurveToPoints")
    c2p.location = (-1120, 200)
    c2p.mode = "COUNT"
    links.new(prof_info.outputs["Geometry"], c2p.inputs["Curve"])
    links.new(g_in.outputs[s_u_res.name], c2p.inputs["Count"])

    # Grid Topology: U = Profile Resolution (+1 if closed), V = Segments + 1
    u_plus_1 = nodes.new("ShaderNodeMath")
    u_plus_1.location = (-1120, -40)
    u_plus_1.operation = "ADD"
    links.new(g_in.outputs[s_u_res.name], u_plus_1.inputs[0])
    u_plus_1.inputs[1].default_value = 1.0

    sw_cols = nodes.new("GeometryNodeSwitch")
    sw_cols.location = (-920, -40)
    sw_cols.input_type = "INT"
    links.new(g_in.outputs[s_close_u.name], sw_cols.inputs["Switch"])
    links.new(g_in.outputs[s_u_res.name], sw_cols.inputs["False"])
    links.new(u_plus_1.outputs["Value"], sw_cols.inputs["True"])

    v_plus_1 = nodes.new("ShaderNodeMath")
    v_plus_1.location = (-920, -220)
    v_plus_1.operation = "ADD"
    links.new(g_in.outputs[s_segments.name], v_plus_1.inputs[0])
    v_plus_1.inputs[1].default_value = 1.0

    grid = nodes.new("GeometryNodeMeshGrid")
    grid.location = (-680, -100)
    links.new(sw_cols.outputs["Output"], grid.inputs["Vertices X"])
    links.new(v_plus_1.outputs["Value"], grid.inputs["Vertices Y"])

    # Compute U index (x % U) and normalized V factor (y / Segments)
    idx_node = nodes.new("GeometryNodeInputIndex")
    idx_node.location = (-1120, -460)

    mod_x = nodes.new("ShaderNodeMath")
    mod_x.location = (-920, -400)
    mod_x.operation = "MODULO"
    links.new(idx_node.outputs["Index"], mod_x.inputs[0])
    links.new(sw_cols.outputs["Output"], mod_x.inputs[1])

    u_idx = nodes.new("ShaderNodeMath")
    u_idx.location = (-720, -400)
    u_idx.operation = "MODULO"
    links.new(mod_x.outputs["Value"], u_idx.inputs[0])
    links.new(g_in.outputs[s_u_res.name], u_idx.inputs[1])

    div_y = nodes.new("ShaderNodeMath")
    div_y.location = (-920, -580)
    div_y.operation = "DIVIDE"
    links.new(idx_node.outputs["Index"], div_y.inputs[0])
    links.new(sw_cols.outputs["Output"], div_y.inputs[1])

    v_row = nodes.new("ShaderNodeMath")
    v_row.location = (-720, -580)
    v_row.operation = "FLOOR"
    links.new(div_y.outputs["Value"], v_row.inputs[0])

    v_fac = nodes.new("ShaderNodeMath")
    v_fac.location = (-520, -580)
    v_fac.operation = "DIVIDE"
    links.new(v_row.outputs["Value"], v_fac.inputs[0])
    links.new(g_in.outputs[s_segments.name], v_fac.inputs[1])

    # Sample base profile point position
    pt_pos = nodes.new("GeometryNodeInputPosition")
    pt_pos.location = (-720, 260)

    sample_prof = nodes.new("GeometryNodeSampleIndex")
    sample_prof.location = (-480, 180)
    sample_prof.data_type = "FLOAT_VECTOR"
    sample_prof.domain = "POINT"
    links.new(c2p.outputs["Points"], sample_prof.inputs["Geometry"])
    links.new(pt_pos.outputs["Position"], _active_input(sample_prof, "Value"))
    links.new(u_idx.outputs["Value"], sample_prof.inputs["Index"])

    # Compute rotation angle = Start + t * (End - Start)
    ang_span = nodes.new("ShaderNodeMath")
    ang_span.location = (-520, -340)
    ang_span.operation = "SUBTRACT"
    links.new(g_in.outputs[s_end_ang.name], ang_span.inputs[0])
    links.new(g_in.outputs[s_start_ang.name], ang_span.inputs[1])

    ang_delta = nodes.new("ShaderNodeMath")
    ang_delta.location = (-320, -340)
    ang_delta.operation = "MULTIPLY"
    links.new(v_fac.outputs["Value"], ang_delta.inputs[0])
    links.new(ang_span.outputs["Value"], ang_delta.inputs[1])

    ang_curr = nodes.new("ShaderNodeMath")
    ang_curr.location = (-120, -340)
    ang_curr.operation = "ADD"
    links.new(g_in.outputs[s_start_ang.name], ang_curr.inputs[0])
    links.new(ang_delta.outputs["Value"], ang_curr.inputs[1])

    # Select Axis Vector (0=X, 1=Y, 2=Z)
    cmp_x = nodes.new("FunctionNodeCompare")
    cmp_x.location = (-520, -820)
    cmp_x.data_type = "INT"
    cmp_x.operation = "EQUAL"
    links.new(g_in.outputs[s_axis.name], _active_input(cmp_x, "A"))
    _active_input(cmp_x, "B").default_value = 0

    cmp_y = nodes.new("FunctionNodeCompare")
    cmp_y.location = (-520, -980)
    cmp_y.data_type = "INT"
    cmp_y.operation = "EQUAL"
    links.new(g_in.outputs[s_axis.name], _active_input(cmp_y, "A"))
    _active_input(cmp_y, "B").default_value = 1

    sw_axis_yz = nodes.new("GeometryNodeSwitch")
    sw_axis_yz.location = (-320, -940)
    sw_axis_yz.input_type = "VECTOR"
    links.new(cmp_y.outputs["Result"], sw_axis_yz.inputs["Switch"])
    sw_axis_yz.inputs["False"].default_value = (0.0, 0.0, 1.0)
    sw_axis_yz.inputs["True"].default_value = (0.0, 1.0, 0.0)

    sw_axis_xyz = nodes.new("GeometryNodeSwitch")
    sw_axis_xyz.location = (-120, -860)
    sw_axis_xyz.input_type = "VECTOR"
    links.new(cmp_x.outputs["Result"], sw_axis_xyz.inputs["Switch"])
    links.new(sw_axis_yz.outputs["Output"], sw_axis_xyz.inputs["False"])
    sw_axis_xyz.inputs["True"].default_value = (1.0, 0.0, 0.0)

    # Rotate sampled point around chosen axis + apply helical screw offset
    vec_rot = nodes.new("ShaderNodeVectorRotate")
    vec_rot.location = (120, 40)
    vec_rot.rotation_type = "AXIS_ANGLE"
    links.new(_active_output(sample_prof, "Value"), vec_rot.inputs["Vector"])
    links.new(sw_axis_xyz.outputs["Output"], vec_rot.inputs["Axis"])
    links.new(ang_curr.outputs["Value"], vec_rot.inputs["Angle"])

    screw_dist = nodes.new("ShaderNodeMath")
    screw_dist.location = (-120, -580)
    screw_dist.operation = "MULTIPLY"
    links.new(v_fac.outputs["Value"], screw_dist.inputs[0])
    links.new(g_in.outputs[s_screw.name], screw_dist.inputs[1])

    screw_vec = nodes.new("ShaderNodeVectorMath")
    screw_vec.location = (120, -460)
    screw_vec.operation = "SCALE"
    links.new(sw_axis_xyz.outputs["Output"], screw_vec.inputs[0])
    links.new(screw_dist.outputs["Value"], screw_vec.inputs["Scale"])

    final_pos = nodes.new("ShaderNodeVectorMath")
    final_pos.location = (360, -80)
    final_pos.operation = "ADD"
    links.new(vec_rot.outputs["Vector"], final_pos.inputs[0])
    links.new(screw_vec.outputs["Vector"], final_pos.inputs[1])

    set_pos = nodes.new("GeometryNodeSetPosition")
    set_pos.location = (580, 0)
    links.new(grid.outputs["Mesh"], set_pos.inputs["Geometry"])
    links.new(final_pos.outputs["Vector"], set_pos.inputs["Position"])

    # Weld 360-degree seam and center poles
    merge_poles = nodes.new("GeometryNodeMergeByDistance")
    merge_poles.location = (800, 0)
    merge_poles.inputs["Distance"].default_value = 0.0001
    links.new(set_pos.outputs["Geometry"], merge_poles.inputs["Geometry"])

    # Flip Normals & Shade Smooth
    flip_faces = nodes.new("GeometryNodeFlipFaces")
    flip_faces.location = (1020, -140)
    links.new(merge_poles.outputs["Geometry"], flip_faces.inputs["Mesh"])

    sw_flip = nodes.new("GeometryNodeSwitch")
    sw_flip.location = (1240, 0)
    sw_flip.input_type = "GEOMETRY"
    links.new(g_in.outputs[s_flip.name], sw_flip.inputs["Switch"])
    links.new(merge_poles.outputs["Geometry"], sw_flip.inputs["False"])
    links.new(flip_faces.outputs["Mesh"], sw_flip.inputs["True"])

    shade_smooth = nodes.new("GeometryNodeSetShadeSmooth")
    shade_smooth.location = (1480, 0)
    shade_smooth.domain = "FACE"
    links.new(sw_flip.outputs["Output"], shade_smooth.inputs["Geometry"])
    links.new(g_in.outputs[s_smooth.name], shade_smooth.inputs["Shade Smooth"])

    links.new(shade_smooth.outputs["Geometry"], g_out.inputs["Geometry"])


def _build_sweep_tree(nt, cfg):
    """Build a Geometry Nodes Profile Sweep with Growth, Taper, Twist, and Caps."""
    nt.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")

    s_spine = _add_socket(nt, "Spine Curve", "NodeSocketObject")
    s_use_custom = _add_socket(nt, "Use Custom Profile", "NodeSocketBool", default=False)
    s_profile = _add_socket(nt, "Profile Curve", "NodeSocketObject")
    s_radius = _add_socket(nt, "Default Radius", "NodeSocketFloat", default=0.15, min_val=0.0001, subtype="DISTANCE")
    s_prof_res = _add_socket(nt, "Default Sides", "NodeSocketInt", default=16, min_val=3, max_val=256)
    s_start_grow = _add_socket(nt, "Start Growth", "NodeSocketFloat", default=0.0, min_val=0.0, max_val=1.0, subtype="FACTOR")
    s_end_grow = _add_socket(nt, "End Growth", "NodeSocketFloat", default=1.0, min_val=0.0, max_val=1.0, subtype="FACTOR")
    s_start_scl = _add_socket(nt, "Start Scale", "NodeSocketFloat", default=1.0, min_val=0.0, max_val=20.0)
    s_end_scl = _add_socket(nt, "End Scale", "NodeSocketFloat", default=1.0, min_val=0.0, max_val=20.0)
    s_twist = _add_socket(nt, "Twist Angle", "NodeSocketFloat", default=0.0, subtype="ANGLE")
    s_fill_caps = _add_socket(nt, "Fill Caps", "NodeSocketBool", default=True)
    s_flip = _add_socket(nt, "Flip Normals", "NodeSocketBool", default=False)
    s_smooth = _add_socket(nt, "Shade Smooth", "NodeSocketBool", default=True)

    nodes = nt.nodes
    links = nt.links

    g_in = nodes.new("NodeGroupInput")
    g_in.location = (-1600, 0)

    g_out = nodes.new("NodeGroupOutput")
    g_out.location = (1700, 0)

    # Spine Curve + Trim Growth
    spine_info = nodes.new("GeometryNodeObjectInfo")
    spine_info.location = (-1320, 260)
    spine_info.transform_space = "RELATIVE"
    links.new(g_in.outputs[s_spine.name], spine_info.inputs["Object"])

    trim_curve = nodes.new("GeometryNodeTrimCurve")
    trim_curve.location = (-1080, 260)
    trim_curve.mode = "FACTOR"
    links.new(spine_info.outputs["Geometry"], trim_curve.inputs["Curve"])
    links.new(g_in.outputs[s_start_grow.name], _active_input(trim_curve, "Start"))
    links.new(g_in.outputs[s_end_grow.name], _active_input(trim_curve, "End"))

    # Taper & Twist along Spline Parameter
    spline_param = nodes.new("GeometryNodeSplineParameter")
    spline_param.location = (-1080, 20)

    map_taper = nodes.new("ShaderNodeMapRange")
    map_taper.location = (-840, 20)
    map_taper.data_type = "FLOAT"
    map_taper.clamp = True
    links.new(spline_param.outputs["Factor"], map_taper.inputs["Value"])
    map_taper.inputs["From Min"].default_value = 0.0
    map_taper.inputs["From Max"].default_value = 1.0
    links.new(g_in.outputs[s_start_scl.name], map_taper.inputs["To Min"])
    links.new(g_in.outputs[s_end_scl.name], map_taper.inputs["To Max"])

    mul_twist = nodes.new("ShaderNodeMath")
    mul_twist.location = (-840, -220)
    mul_twist.operation = "MULTIPLY"
    links.new(spline_param.outputs["Factor"], mul_twist.inputs[0])
    links.new(g_in.outputs[s_twist.name], mul_twist.inputs[1])

    set_radius = nodes.new("GeometryNodeSetCurveRadius")
    set_radius.location = (-560, 260)
    links.new(trim_curve.outputs["Curve"], set_radius.inputs["Curve"])
    links.new(map_taper.outputs["Result"], set_radius.inputs["Radius"])

    set_tilt = nodes.new("GeometryNodeSetCurveTilt")
    set_tilt.location = (-320, 260)
    links.new(set_radius.outputs["Curve"], set_tilt.inputs["Curve"])
    links.new(mul_twist.outputs["Value"], set_tilt.inputs["Tilt"])

    # Profile Selection: Built-in Circle vs Custom Curve Object
    def_circle = nodes.new("GeometryNodeCurvePrimitiveCircle")
    def_circle.location = (-840, -440)
    def_circle.mode = "RADIUS"
    links.new(g_in.outputs[s_prof_res.name], def_circle.inputs["Resolution"])
    links.new(g_in.outputs[s_radius.name], def_circle.inputs["Radius"])

    prof_info = nodes.new("GeometryNodeObjectInfo")
    prof_info.location = (-840, -640)
    prof_info.transform_space = "ORIGINAL"
    links.new(g_in.outputs[s_profile.name], prof_info.inputs["Object"])

    sw_profile = nodes.new("GeometryNodeSwitch")
    sw_profile.location = (-560, -500)
    sw_profile.input_type = "GEOMETRY"
    links.new(g_in.outputs[s_use_custom.name], sw_profile.inputs["Switch"])
    links.new(def_circle.outputs["Curve"], sw_profile.inputs["False"])
    links.new(prof_info.outputs["Geometry"], sw_profile.inputs["True"])

    # Curve to Mesh (connect taper field to Scale socket as well for Blender 4.5+)
    c2m = nodes.new("GeometryNodeCurveToMesh")
    c2m.location = (80, 180)
    links.new(set_tilt.outputs["Curve"], c2m.inputs["Curve"])
    links.new(sw_profile.outputs["Output"], c2m.inputs["Profile Curve"])
    if "Scale" in c2m.inputs:
        links.new(map_taper.outputs["Result"], c2m.inputs["Scale"])
    links.new(g_in.outputs[s_fill_caps.name], c2m.inputs["Fill Caps"])

    # Flip Normals & Shade Smooth
    flip_faces = nodes.new("GeometryNodeFlipFaces")
    flip_faces.location = (380, 40)
    links.new(c2m.outputs["Mesh"], flip_faces.inputs["Mesh"])

    sw_flip = nodes.new("GeometryNodeSwitch")
    sw_flip.location = (640, 180)
    sw_flip.input_type = "GEOMETRY"
    links.new(g_in.outputs[s_flip.name], sw_flip.inputs["Switch"])
    links.new(c2m.outputs["Mesh"], sw_flip.inputs["False"])
    links.new(flip_faces.outputs["Mesh"], sw_flip.inputs["True"])

    shade_smooth = nodes.new("GeometryNodeSetShadeSmooth")
    shade_smooth.location = (920, 180)
    shade_smooth.domain = "FACE"
    links.new(sw_flip.outputs["Output"], shade_smooth.inputs["Geometry"])
    links.new(g_in.outputs[s_smooth.name], shade_smooth.inputs["Shade Smooth"])

    links.new(shade_smooth.outputs["Geometry"], g_out.inputs["Geometry"])


def _make_2d_prism_subnet(nodes, links, curve_socket, loc_x, loc_y):
    """Helper subgraph turning a 2D curve into a watertight 2-unit tall Z prism for 2D booleans."""
    fill = nodes.new("GeometryNodeFillCurve")
    fill.location = (loc_x, loc_y)
    _set_fill_mode(fill)
    links.new(curve_socket, fill.inputs["Curve"])

    extrude_top = nodes.new("GeometryNodeExtrudeMesh")
    extrude_top.location = (loc_x + 200, loc_y)
    extrude_top.mode = "FACES"
    extrude_top.inputs["Offset Scale"].default_value = 2.0
    extrude_top.inputs["Individual"].default_value = False
    links.new(fill.outputs["Mesh"], extrude_top.inputs["Mesh"])

    flip_bot = nodes.new("GeometryNodeFlipFaces")
    flip_bot.location = (loc_x + 200, loc_y - 180)
    links.new(fill.outputs["Mesh"], flip_bot.inputs["Mesh"])

    join_solid = nodes.new("GeometryNodeJoinGeometry")
    join_solid.location = (loc_x + 400, loc_y)
    links.new(extrude_top.outputs["Mesh"], join_solid.inputs["Geometry"])
    links.new(flip_bot.outputs["Mesh"], join_solid.inputs["Geometry"])

    weld = nodes.new("GeometryNodeMergeByDistance")
    weld.location = (loc_x + 580, loc_y)
    weld.inputs["Distance"].default_value = 0.0001
    links.new(join_solid.outputs["Geometry"], weld.inputs["Geometry"])

    center_z = nodes.new("GeometryNodeSetPosition")
    center_z.location = (loc_x + 760, loc_y)
    center_z.inputs["Offset"].default_value = (0.0, 0.0, -1.0)
    links.new(weld.outputs["Geometry"], center_z.inputs["Geometry"])

    return center_z.outputs["Geometry"]


def _prism(nodes, links, curve_geo, depth, z_start, x, y):
    """Fill a curve and extrude it straight up into a closed, outward-facing solid.

    Fill faces are first turned to face +Z, so the curve's winding direction
    doesn't matter, then extruded along +Z (not along normals)."""
    fill = nodes.new("GeometryNodeFillCurve")
    fill.location = (x, y)
    _set_fill_mode(fill)
    links.new(curve_geo, fill.inputs["Curve"])

    normal = nodes.new("GeometryNodeInputNormal")
    normal.location = (x, y - 160)
    sep = nodes.new("ShaderNodeSeparateXYZ")
    sep.location = (x + 160, y - 160)
    links.new(normal.outputs["Normal"], sep.inputs["Vector"])
    down = nodes.new("FunctionNodeCompare")
    down.location = (x + 320, y - 160)
    down.data_type = "FLOAT"
    down.operation = "LESS_THAN"
    links.new(sep.outputs["Z"], _active_input(down, "A"))
    _active_input(down, "B").default_value = 0.0
    up = nodes.new("GeometryNodeFlipFaces")
    up.location = (x + 320, y)
    links.new(fill.outputs["Mesh"], up.inputs["Mesh"])
    links.new(down.outputs["Result"], up.inputs["Selection"])

    lift = nodes.new("GeometryNodeTransform")
    lift.location = (x + 480, y)
    links.new(up.outputs["Mesh"], lift.inputs["Geometry"])
    lift_vec = nodes.new("ShaderNodeCombineXYZ")
    lift_vec.location = (x + 480, y - 200)
    links.new(z_start, lift_vec.inputs["Z"])
    links.new(lift_vec.outputs["Vector"], lift.inputs["Translation"])

    offset = nodes.new("ShaderNodeCombineXYZ")
    offset.location = (x + 640, y - 200)
    links.new(depth, offset.inputs["Z"])
    ext = nodes.new("GeometryNodeExtrudeMesh")
    ext.location = (x + 640, y)
    ext.mode = "FACES"
    links.new(lift.outputs["Geometry"], ext.inputs["Mesh"])
    links.new(offset.outputs["Vector"], ext.inputs["Offset"])
    ext.inputs["Offset Scale"].default_value = 1.0
    ext.inputs["Individual"].default_value = False

    bottom = nodes.new("GeometryNodeFlipFaces")
    bottom.location = (x + 640, y + 200)
    links.new(lift.outputs["Geometry"], bottom.inputs["Mesh"])
    join = nodes.new("GeometryNodeJoinGeometry")
    join.location = (x + 800, y)
    links.new(ext.outputs["Mesh"], join.inputs["Geometry"])
    links.new(bottom.outputs["Mesh"], join.inputs["Geometry"])
    weld = nodes.new("GeometryNodeMergeByDistance")
    weld.location = (x + 960, y)
    weld.inputs["Distance"].default_value = 0.00001
    links.new(join.outputs["Geometry"], weld.inputs["Geometry"])
    return weld.outputs["Geometry"]


def _build_extrude_tree(nt, cfg):
    """Solid extrude of a curve, with an optional Subtract / Union / Intersect cutter.

    The boolean runs on the two extruded prisms. For Subtract and Intersect the
    cutter prism is a little taller than the base so no faces are coplanar."""
    nt.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")

    s_base = _add_socket(nt, "Base Curve", "NodeSocketObject")
    s_bool_mode = _add_socket(nt, "Boolean Mode", "NodeSocketInt", default=0, min_val=0, max_val=3)
    s_cutter = _add_socket(nt, "Boolean Cutter Curve", "NodeSocketObject")
    s_depth = _add_socket(nt, "Extrude Depth", "NodeSocketFloat", default=0.5, min_val=0.0, subtype="DISTANCE")
    s_flip = _add_socket(nt, "Flip Normals", "NodeSocketBool", default=False)
    s_smooth = _add_socket(nt, "Shade Smooth", "NodeSocketBool", default=False)

    nodes = nt.nodes
    links = nt.links
    g_in = nodes.new("NodeGroupInput")
    g_in.location = (-1800, 0)
    g_out = nodes.new("NodeGroupOutput")
    g_out.location = (2400, 0)
    depth = g_in.outputs[s_depth.name]

    def info(sock, y):
        n = nodes.new("GeometryNodeObjectInfo")
        n.location = (-1600, y)
        n.transform_space = "RELATIVE"
        links.new(g_in.outputs[sock.name], n.inputs["Object"])
        return n.outputs["Geometry"]

    def value(v, y):
        n = nodes.new("ShaderNodeValue")
        n.location = (-1600, y)
        n.outputs[0].default_value = v
        return n.outputs[0]

    def math(op, a, b, y):
        n = nodes.new("ShaderNodeMath")
        n.location = (-1400, y)
        n.operation = op
        links.new(a, n.inputs[0])
        if isinstance(b, (int, float)):
            n.inputs[1].default_value = b
        else:
            links.new(b, n.inputs[1])
        return n.outputs[0]

    base_geo = info(s_base, 400)
    cut_geo = info(s_cutter, -400)
    zero = value(0.0, 200)
    margin = math("MAXIMUM", math("MULTIPLY", depth, 0.25, -600), 0.001, -700)
    tall_start = math("MULTIPLY", margin, -1.0, -800)
    tall_depth = math("ADD", depth, math("MULTIPLY", margin, 2.0, -900), -1000)

    base_solid = _prism(nodes, links, base_geo, depth, zero, -1200, 400)
    cut_same = _prism(nodes, links, cut_geo, depth, zero, -1200, -400)
    cut_tall = _prism(nodes, links, cut_geo, tall_depth, tall_start, -1200, -1000)

    results = {}
    for y, (op, cutter) in zip((300, 0, -300), (("INTERSECT", cut_tall), ("UNION", cut_same),
                                                 ("DIFFERENCE", cut_tall))):
        bn = nodes.new("GeometryNodeMeshBoolean")
        bn.location = (200, y)
        bn.operation = op
        # Exact handles the shared top/bottom faces of a Union; newer default
        # solvers drop the cutter there.
        if hasattr(bn, "solver"):
            bn.solver = "EXACT"
        _link_boolean(links, bn, base_solid, cutter)
        results[op] = bn.outputs["Mesh"]

    sw = nodes.new("GeometryNodeIndexSwitch")
    sw.location = (500, 0)
    sw.data_type = "GEOMETRY"
    while len(sw.index_switch_items) < 4:
        sw.index_switch_items.new()
    links.new(g_in.outputs[s_bool_mode.name], sw.inputs["Index"])
    # BOOL_TO_INT: 0 none, 1 intersect, 2 union, 3 difference
    for i, geo in enumerate((base_solid, results["INTERSECT"], results["UNION"], results["DIFFERENCE"])):
        links.new(geo, sw.inputs[i + 1])

    flip_out = nodes.new("GeometryNodeFlipFaces")
    flip_out.location = (800, -150)
    links.new(sw.outputs[0], flip_out.inputs["Mesh"])
    sw_flip = nodes.new("GeometryNodeSwitch")
    sw_flip.location = (1000, 0)
    sw_flip.input_type = "GEOMETRY"
    links.new(g_in.outputs[s_flip.name], sw_flip.inputs["Switch"])
    links.new(sw.outputs[0], sw_flip.inputs["False"])
    links.new(flip_out.outputs["Mesh"], sw_flip.inputs["True"])

    shade = nodes.new("GeometryNodeSetShadeSmooth")
    shade.location = (1200, 0)
    shade.domain = "FACE"
    links.new(sw_flip.outputs["Output"], shade.inputs["Geometry"])
    links.new(g_in.outputs[s_smooth.name], shade.inputs["Shade Smooth"])
    links.new(shade.outputs["Geometry"], g_out.inputs["Geometry"])


# ---------------------------------------------------------------------------
# Rebuild & Parameter Sync
# ---------------------------------------------------------------------------

AXIS_TO_INT = {"X": 0, "Y": 1, "Z": 2}
BOOL_TO_INT = {"NONE": 0, "INTERSECT": 1, "UNION": 2, "DIFFERENCE": 3}


def rebuild_spline_generator(obj):
    if not obj or not hasattr(obj, "spline_generator"):
        return
    cfg = obj.spline_generator
    if not cfg.is_generator:
        return

    mod = obj.modifiers.get(GN_MODIFIER_NAME)
    if not mod or mod.type != "NODES":
        mod = obj.modifiers.new(name=GN_MODIFIER_NAME, type="NODES")

    nt = mod.node_group
    if nt is None:
        nt = bpy.data.node_groups.new(f"{obj.name}_GN", "GeometryNodeTree")
        mod.node_group = nt
    else:
        nt.nodes.clear()
        nt.interface.clear()

    if cfg.gen_type == "LATHE":
        _build_lathe_tree(nt, cfg)
    elif cfg.gen_type == "SWEEP":
        _build_sweep_tree(nt, cfg)
    else:
        _build_extrude_tree(nt, cfg)

    sync_spline_generator(obj)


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


def sync_spline_generator(obj):
    if not obj or not hasattr(obj, "spline_generator"):
        return
    cfg = obj.spline_generator
    if not cfg.is_generator:
        return

    mod = obj.modifiers.get(GN_MODIFIER_NAME)
    if not mod or mod.type != "NODES" or not mod.node_group:
        return

    nt = mod.node_group
    socket_map = {
        item.name: item.identifier
        for item in nt.interface.items_tree
        if item.item_type == "SOCKET" and item.in_out == "INPUT"
    }

    if cfg.gen_type == "LATHE":
        values = {
            "Profile Curve": cfg.profile_curve,
            "Profile Resolution": cfg.lathe_profile_res,
            "Close Profile": cfg.lathe_close_profile,
            "Segments": cfg.lathe_segments,
            "Start Angle": cfg.lathe_start_angle,
            "End Angle": cfg.lathe_end_angle,
            "Screw Offset": cfg.lathe_screw_offset,
            "Axis": AXIS_TO_INT.get(cfg.lathe_axis, 2),
            "Flip Normals": cfg.flip_normals,
            "Shade Smooth": cfg.shade_smooth,
        }
    elif cfg.gen_type == "SWEEP":
        values = {
            "Spine Curve": cfg.spine_curve,
            "Use Custom Profile": cfg.sweep_use_custom_profile,
            "Profile Curve": cfg.profile_curve,
            "Default Radius": cfg.sweep_default_radius,
            "Default Sides": cfg.sweep_default_sides,
            "Start Growth": cfg.sweep_start_growth,
            "End Growth": cfg.sweep_end_growth,
            "Start Scale": cfg.sweep_start_scale,
            "End Scale": cfg.sweep_end_scale,
            "Twist Angle": cfg.sweep_twist_angle,
            "Fill Caps": cfg.sweep_fill_caps,
            "Flip Normals": cfg.flip_normals,
            "Shade Smooth": cfg.shade_smooth,
        }
    else:
        values = {
            "Base Curve": cfg.profile_curve,
            "Boolean Mode": BOOL_TO_INT.get(cfg.extrude_bool_mode, 0),
            "Boolean Cutter Curve": cfg.cutter_curve,
            "Extrude Depth": cfg.extrude_depth,
            "Flip Normals": cfg.flip_normals,
            "Shade Smooth": cfg.shade_smooth,
        }

    for sock_name, val in values.items():
        ident = socket_map.get(sock_name)
        if ident:
            _set_modifier_input(mod, ident, val)
    animatable = {
        "Profile Resolution": "lathe_profile_res", "Close Profile": "lathe_close_profile",
        "Segments": "lathe_segments", "Start Angle": "lathe_start_angle", "End Angle": "lathe_end_angle",
        "Screw Offset": "lathe_screw_offset", "Use Custom Profile": "sweep_use_custom_profile",
        "Default Radius": "sweep_default_radius", "Default Sides": "sweep_default_sides",
        "Start Growth": "sweep_start_growth", "End Growth": "sweep_end_growth",
        "Start Scale": "sweep_start_scale", "End Scale": "sweep_end_scale",
        "Twist Angle": "sweep_twist_angle", "Fill Caps": "sweep_fill_caps",
        "Extrude Depth": "extrude_depth", "Flip Normals": "flip_normals", "Shade Smooth": "shade_smooth",
    }
    drive_modifier_inputs(obj, mod, [(name, f"spline_generator.{attr}", 0)
                                     for name, attr in animatable.items() if name in values])

    # Manage Bevel Modifier for Extrude Mode
    bevel_mod = obj.modifiers.get(BEVEL_MODIFIER_NAME)
    if cfg.gen_type == "EXTRUDE" and cfg.extrude_bevel_width > 0.00001:
        if not bevel_mod or bevel_mod.type != "BEVEL":
            bevel_mod = obj.modifiers.new(name=BEVEL_MODIFIER_NAME, type="BEVEL")
        bevel_mod.width = cfg.extrude_bevel_width
        bevel_mod.segments = cfg.extrude_bevel_segments
        bevel_mod.limit_method = "ANGLE"
        bevel_mod.angle_limit = math.radians(30.0)
        bevel_mod.harden_normals = False
    elif bevel_mod:
        obj.modifiers.remove(bevel_mod)

    # Toggle source curve visibility
    for curve_ref in (cfg.profile_curve, cfg.spine_curve, cfg.cutter_curve):
        if curve_ref and curve_ref != obj:
            curve_ref.hide_viewport = cfg.hide_source_curves
            curve_ref.hide_render = cfg.hide_source_curves

    obj.update_tag()


def on_gen_type_changed(self, context):
    rebuild_spline_generator(self.id_data)


def on_gen_param_changed(self, context):
    sync_spline_generator(self.id_data)


# ---------------------------------------------------------------------------
# Property Group
# ---------------------------------------------------------------------------

class SPLINEGEN_PG_ObjectSettings(PropertyGroup):
    is_generator: BoolProperty(default=False, options={"HIDDEN"})

    gen_type: EnumProperty(
        name="Generator Type",
        items=[
            ("LATHE", "Lathe", "Revolve a profile curve around an axis", "MOD_SCREW", 0),
            ("SWEEP", "Sweep", "Sweep a profile along a spine path with growth", "MOD_CURVE", 1),
            ("EXTRUDE", "Extrude", "2D Spline Booleans and beveled extrusion", "MOD_SOLIDIFY", 2),
        ],
        default="LATHE",
        update=on_gen_type_changed,
    )

    profile_curve: PointerProperty(
        name="Profile / Base Curve",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == "CURVE",
        update=on_gen_param_changed,
    )
    spine_curve: PointerProperty(
        name="Spine Path Curve",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == "CURVE",
        update=on_gen_param_changed,
    )
    cutter_curve: PointerProperty(
        name="Boolean Cutter Curve",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == "CURVE",
        update=on_gen_param_changed,
    )

    # Lathe Parameters
    lathe_axis: EnumProperty(
        name="Axis",
        items=[("X", "X", ""), ("Y", "Y", ""), ("Z", "Z", "")],
        default="Z",
        update=on_gen_param_changed,
    )
    lathe_segments: IntProperty(
        name="Segments",
        default=32,
        min=3,
        max=512,
        update=on_gen_param_changed,
    )
    lathe_profile_res: IntProperty(
        name="Profile Points",
        default=32,
        min=2,
        max=512,
        update=on_gen_param_changed,
    )
    lathe_close_profile: BoolProperty(
        name="Close Profile Loop",
        default=False,
        update=on_gen_param_changed,
    )
    lathe_start_angle: FloatProperty(
        name="Start Angle",
        subtype="ANGLE",
        default=0.0,
        update=on_gen_param_changed,
    )
    lathe_end_angle: FloatProperty(
        name="End Angle",
        subtype="ANGLE",
        default=math.radians(360.0),
        update=on_gen_param_changed,
    )
    lathe_screw_offset: FloatProperty(
        name="Screw Offset",
        subtype="DISTANCE",
        default=0.0,
        update=on_gen_param_changed,
    )

    # Sweep Parameters
    sweep_use_custom_profile: BoolProperty(
        name="Custom Profile Curve",
        description="Use a custom Curve object instead of a built-in circular cross-section",
        default=False,
        update=on_gen_param_changed,
    )
    sweep_default_radius: FloatProperty(
        name="Radius",
        subtype="DISTANCE",
        default=0.15,
        min=0.0001,
        update=on_gen_param_changed,
    )
    sweep_default_sides: IntProperty(
        name="Sides",
        default=16,
        min=3,
        max=256,
        update=on_gen_param_changed,
    )
    sweep_start_growth: FloatProperty(
        name="Start Growth",
        subtype="FACTOR",
        default=0.0,
        min=0.0,
        max=1.0,
        update=on_gen_param_changed,
    )
    sweep_end_growth: FloatProperty(
        name="End Growth",
        subtype="FACTOR",
        default=1.0,
        min=0.0,
        max=1.0,
        update=on_gen_param_changed,
    )
    sweep_start_scale: FloatProperty(
        name="Start Scale",
        default=1.0,
        min=0.0,
        max=20.0,
        update=on_gen_param_changed,
    )
    sweep_end_scale: FloatProperty(
        name="End Scale",
        default=1.0,
        min=0.0,
        max=20.0,
        update=on_gen_param_changed,
    )
    sweep_twist_angle: FloatProperty(
        name="Banking Twist",
        subtype="ANGLE",
        default=0.0,
        update=on_gen_param_changed,
    )
    sweep_fill_caps: BoolProperty(
        name="Fill Caps",
        default=True,
        update=on_gen_param_changed,
    )

    # Extrude & 2D Boolean Parameters
    extrude_bool_mode: EnumProperty(
        name="2D Boolean",
        items=[
            ("NONE", "None", "Extrude Base Curve without boolean"),
            ("DIFFERENCE", "Subtract", "Subtract Cutter Curve from Base Curve"),
            ("UNION", "Union", "Combine Base Curve and Cutter Curve"),
            ("INTERSECT", "Intersect", "Keep overlapping area of both curves"),
        ],
        default="NONE",
        update=on_gen_param_changed,
    )
    extrude_depth: FloatProperty(
        name="Extrude Depth",
        subtype="DISTANCE",
        default=0.5,
        min=0.0,
        update=on_gen_param_changed,
    )
    extrude_bevel_width: FloatProperty(
        name="Bevel Width",
        subtype="DISTANCE",
        default=0.02,
        min=0.0,
        update=on_gen_param_changed,
    )
    extrude_bevel_segments: IntProperty(
        name="Bevel Segments",
        default=3,
        min=1,
        max=16,
        update=on_gen_param_changed,
    )

    # Shared Output Controls
    flip_normals: BoolProperty(
        name="Flip Normals",
        default=False,
        update=on_gen_param_changed,
    )
    shade_smooth: BoolProperty(
        name="Shade Smooth",
        default=True,
        update=on_gen_param_changed,
    )
    hide_source_curves: BoolProperty(
        name="Hide Source Curves",
        default=False,
        update=on_gen_param_changed,
    )


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

def _find_active_generator(context):
    obj = context.active_object
    if obj and obj.spline_generator.is_generator:
        return obj
    return None


class SPLINEGEN_OT_CreateGenerator(Operator):
    bl_idname = "spline_generators.create_generator"
    bl_label = "Create Spline Generator"
    bl_description = "Create a Parametric Spline Generator from selected Curve object(s)"
    bl_options = {"REGISTER", "UNDO"}

    mode: EnumProperty(
        items=[
            ("LATHE", "Lathe", ""),
            ("SWEEP", "Sweep", ""),
            ("EXTRUDE", "Extrude", ""),
        ],
        default="LATHE",
    )

    def execute(self, context):
        curves = [obj for obj in context.selected_objects if obj.type == "CURVE"]
        active_curve = context.active_object if (context.active_object and context.active_object.type == "CURVE") else None

        # Ensure active curve is listed last when two curves are selected
        if active_curve and active_curve in curves and len(curves) > 1:
            curves.remove(active_curve)
            curves.append(active_curve)

        spawn_loc = curves[0].location.copy() if curves else context.scene.cursor.location.copy()
        name_map = {"LATHE": "Parametric_Lathe", "SWEEP": "Parametric_Sweep", "EXTRUDE": "Parametric_Extrude"}

        mesh = bpy.data.meshes.new(f"{name_map[self.mode]}_Mesh")
        gen_obj = bpy.data.objects.new(name_map[self.mode], mesh)
        gen_obj.location = spawn_loc
        context.collection.objects.link(gen_obj)

        cfg = gen_obj.spline_generator
        cfg.is_generator = True
        cfg.gen_type = self.mode

        if self.mode == "LATHE":
            if curves:
                cfg.profile_curve = curves[0]
                if curves[0].data.splines:
                    cfg.lathe_close_profile = curves[0].data.splines[0].use_cyclic_u

        elif self.mode == "SWEEP":
            if len(curves) >= 2:
                cfg.profile_curve = curves[0]
                cfg.spine_curve = curves[1]
                cfg.sweep_use_custom_profile = True
            elif len(curves) == 1:
                cfg.spine_curve = curves[0]
                cfg.sweep_use_custom_profile = False

        elif self.mode == "EXTRUDE":
            if len(curves) >= 2:
                cfg.profile_curve = curves[0]
                cfg.cutter_curve = curves[1]
                cfg.extrude_bool_mode = "DIFFERENCE"
            elif len(curves) == 1:
                cfg.profile_curve = curves[0]
                cfg.extrude_bool_mode = "NONE"

        rebuild_spline_generator(gen_obj)

        bpy.ops.object.select_all(action="DESELECT")
        gen_obj.select_set(True)
        context.view_layer.objects.active = gen_obj
        return {"FINISHED"}


class SPLINEGEN_OT_SwapCurves(Operator):
    bl_idname = "spline_generators.swap_curves"
    bl_label = "Swap Input Curves"
    bl_description = "Swap the two assigned Curve inputs"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = _find_active_generator(context)
        return obj is not None and obj.spline_generator.gen_type in {"SWEEP", "EXTRUDE"}

    def execute(self, context):
        obj = _find_active_generator(context)
        cfg = obj.spline_generator
        if cfg.gen_type == "SWEEP":
            cfg.profile_curve, cfg.spine_curve = cfg.spine_curve, cfg.profile_curve
        else:
            cfg.profile_curve, cfg.cutter_curve = cfg.cutter_curve, cfg.profile_curve
        sync_spline_generator(obj)
        return {"FINISHED"}


class SPLINEGEN_OT_ConvertToMesh(Operator):
    bl_idname = "spline_generators.convert_to_mesh"
    bl_label = "Convert to Mesh (Apply)"
    bl_description = "Apply all generator modifiers into standard editable mesh geometry"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _find_active_generator(context) is not None

    def execute(self, context):
        obj = _find_active_generator(context)
        cfg = obj.spline_generator
        for mod_name in (GN_MODIFIER_NAME, BEVEL_MODIFIER_NAME):
            if mod_name in obj.modifiers:
                bpy.ops.object.modifier_apply(modifier=mod_name)
        cfg.is_generator = False
        self.report({"INFO"}, f"Converted '{obj.name}' to mesh")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# UI Panel
# ---------------------------------------------------------------------------

class SPLINEGEN_PT_MainPanel(Panel):
    bl_label = "Spline Generators"
    bl_idname = "SPLINEGEN_PT_MainPanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Splines"

    def draw(self, context):
        layout = self.layout
        gen_obj = _find_active_generator(context)

        # Quick Creation Row
        box = layout.box()
        box.label(text="Create from Selected Curve(s)", icon="CURVE_BEZCURVE")
        row = box.row(align=True)
        row.scale_y = 1.25
        op_l = row.operator("spline_generators.create_generator", text="Lathe", icon="MOD_SCREW")
        op_l.mode = "LATHE"
        op_s = row.operator("spline_generators.create_generator", text="Sweep", icon="MOD_CURVE")
        op_s.mode = "SWEEP"
        op_e = row.operator("spline_generators.create_generator", text="Extrude", icon="MOD_SOLIDIFY")
        op_e.mode = "EXTRUDE"

        if not gen_obj:
            layout.label(text="Select a Generator object to edit.", icon="INFO")
            return

        cfg = gen_obj.spline_generator

        layout.separator()
        layout.label(text="Selected generator", icon="RESTRICT_SELECT_OFF")
        layout.prop(cfg, "gen_type", expand=True)

        # Mode-Specific Controls
        if cfg.gen_type == "LATHE":
            box = layout.box()
            box.prop(cfg, "profile_curve", text="Profile")
            row = box.row(align=True)
            row.label(text="Axis:")
            row.prop(cfg, "lathe_axis", expand=True)

            col = box.column(align=True)
            col.prop(cfg, "lathe_segments")
            col.prop(cfg, "lathe_profile_res")
            col.prop(cfg, "lathe_close_profile")

            col = box.column(align=True)
            col.prop(cfg, "lathe_start_angle")
            col.prop(cfg, "lathe_end_angle")
            col.prop(cfg, "lathe_screw_offset")

        elif cfg.gen_type == "SWEEP":
            box = layout.box()
            box.prop(cfg, "spine_curve", text="Spine")
            box.prop(cfg, "sweep_use_custom_profile")
            if cfg.sweep_use_custom_profile:
                row = box.row(align=True)
                row.prop(cfg, "profile_curve", text="Profile")
                row.operator("spline_generators.swap_curves", text="", icon="ARROW_LEFTRIGHT")
            else:
                row = box.row(align=True)
                row.prop(cfg, "sweep_default_radius")
                row.prop(cfg, "sweep_default_sides")

            col = box.column(align=True)
            col.prop(cfg, "sweep_start_growth")
            col.prop(cfg, "sweep_end_growth")

            col = box.column(align=True)
            col.prop(cfg, "sweep_start_scale")
            col.prop(cfg, "sweep_end_scale")

            box.prop(cfg, "sweep_twist_angle")
            box.prop(cfg, "sweep_fill_caps")

        elif cfg.gen_type == "EXTRUDE":
            box = layout.box()
            box.prop(cfg, "profile_curve", text="Base")
            box.prop(cfg, "extrude_bool_mode", text="2D Bool")
            if cfg.extrude_bool_mode != "NONE":
                row = box.row(align=True)
                row.prop(cfg, "cutter_curve", text="Cutter")
                row.operator("spline_generators.swap_curves", text="", icon="ARROW_LEFTRIGHT")

            col = box.column(align=True)
            col.prop(cfg, "extrude_depth")
            col.prop(cfg, "extrude_bevel_width")
            if cfg.extrude_bevel_width > 0.00001:
                col.prop(cfg, "extrude_bevel_segments")

        # Shared Topology & Visibility Footer
        foot = layout.box()
        row = foot.row(align=True)
        row.prop(cfg, "shade_smooth", toggle=True)
        row.prop(cfg, "flip_normals", toggle=True)
        foot.prop(cfg, "hide_source_curves")

        row = layout.row()
        row.scale_y = 1.2
        row.operator("spline_generators.convert_to_mesh", text="Convert to Mesh", icon="CHECKMARK")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

CLASSES = (
    SPLINEGEN_PG_ObjectSettings,
    SPLINEGEN_OT_CreateGenerator,
    SPLINEGEN_OT_SwapCurves,
    SPLINEGEN_OT_ConvertToMesh,
    SPLINEGEN_PT_MainPanel,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.Object.spline_generator = PointerProperty(type=SPLINEGEN_PG_ObjectSettings)


def unregister():
    if hasattr(bpy.types.Object, "spline_generator"):
        del bpy.types.Object.spline_generator

    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
