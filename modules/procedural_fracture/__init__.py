# SPDX-License-Identifier: GPL-2.0-or-later
import math
import random
import bpy
import bmesh
from bpy.props import (
    BoolProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
)
from bpy.types import Operator, Panel, PropertyGroup
from mathutils import Vector


NODE_GROUP_NAME = "ProceduralFracture_GN"
MODIFIER_NAME = "Fracture Falloff"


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


def _set_modifier_input(mod, ident, value):
    """Write a Geometry Nodes modifier input on Blender 4.2 - 5.x."""
    props = getattr(mod, "properties", None)
    inputs = getattr(props, "inputs", None) if props is not None else None
    if inputs is not None and hasattr(inputs, ident):
        item = getattr(inputs, ident)
        try:
            same = tuple(item.value) == tuple(value)
        except TypeError:
            same = item.value == value
        if not same:
            item.value = value
        return
    try:
        if ident in mod:
            mod[ident] = value
    except TypeError:
        pass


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
# Geometry Nodes Falloff Activator Builder
# ---------------------------------------------------------------------------

TREE_VERSION = 2


def get_or_create_fracture_node_group(force_rebuild=False):
    """Build or retrieve the chunk falloff effector tree.

    Works on the shattered mesh directly: every chunk is a mesh island, its
    centre is the mean of its vertices, and the chunk is pushed, tumbled and
    shrunk around that centre by its distance to the gizmo."""
    nt = bpy.data.node_groups.get(NODE_GROUP_NAME)
    if nt and not force_rebuild and nt.get("fracture_tree_version") == TREE_VERSION:
        return nt

    if nt is None:
        nt = bpy.data.node_groups.new(NODE_GROUP_NAME, "GeometryNodeTree")
    else:
        nt.nodes.clear()
        nt.interface.clear()

    nt.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    nt.interface.new_socket(name="Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    _add_socket(nt, "Enable Falloff", "NodeSocketBool", default=True)
    _add_socket(nt, "Falloff Gizmo", "NodeSocketObject")
    _add_socket(nt, "Falloff Radius", "NodeSocketFloat", default=2.5, min_val=0.001, subtype="DISTANCE")
    _add_socket(nt, "Falloff Softness", "NodeSocketFloat", default=0.65, min_val=0.0, max_val=1.0, subtype="FACTOR")
    _add_socket(nt, "Invert Falloff", "NodeSocketBool", default=False)
    _add_socket(nt, "Radial Push", "NodeSocketFloat", default=1.5, subtype="DISTANCE")
    _add_socket(nt, "Directional Offset", "NodeSocketVector", default=(0.0, 0.0, 0.5), subtype="TRANSLATION")
    _add_socket(nt, "Tumble Rotation", "NodeSocketVector",
                default=(math.radians(90.0), math.radians(75.0), math.radians(110.0)), subtype="EULER")
    _add_socket(nt, "Shrink Scale", "NodeSocketFloat", default=0.0, min_val=-1.0, max_val=2.0)
    _add_socket(nt, "Tumble Seed", "NodeSocketInt", default=1)
    _add_socket(nt, "Realize Chunks", "NodeSocketBool", default=False)  # kept for old files

    nodes, links = nt.nodes, nt.links
    count = [0]

    def node(idname, **props):
        n = nodes.new(idname)
        count[0] += 1
        n.location = ((count[0] % 12) * 200 - 1200, -(count[0] // 12) * 260)
        for k, v in props.items():
            setattr(n, k, v)
        return n

    def feed(sock, val):
        if isinstance(val, bpy.types.NodeSocket):
            links.new(val, sock)
        else:
            sock.default_value = val

    def math_(op, a, b=None):
        n = node("ShaderNodeMath", operation=op)
        feed(n.inputs[0], a)
        if b is not None:
            feed(n.inputs[1], b)
        return n.outputs[0]

    def vmath(op, a, b=None, scale=None):
        n = node("ShaderNodeVectorMath", operation=op)
        feed(n.inputs[0], a)
        if b is not None:
            feed(n.inputs[1], b)
        if scale is not None:
            feed(n.inputs["Scale"], scale)
        return n.outputs["Value"] if op in {"LENGTH", "DISTANCE", "DOT_PRODUCT"} else n.outputs["Vector"]

    g_in = node("NodeGroupInput")
    g_out = node("NodeGroupOutput")
    I = g_in.outputs

    island = node("GeometryNodeInputMeshIsland").outputs["Island Index"]
    pos = node("GeometryNodeInputPosition").outputs["Position"]

    def island_total(data_type, value):
        acc = node("GeometryNodeAccumulateField", data_type=data_type, domain="POINT")
        feed(_active_input(acc, "Value"), value)
        feed(acc.inputs[1], island)  # "Group ID" / "Group Index"
        return _active_output(acc, "Total")

    centre = vmath("DIVIDE", island_total("FLOAT_VECTOR", pos),
                   node("ShaderNodeCombineXYZ").outputs[0])
    n_pts = island_total("FLOAT", 1.0)
    comb = centre.node.inputs[1].links[0].from_node
    for axis in ("X", "Y", "Z"):
        links.new(n_pts, comb.inputs[axis])

    gizmo = node("GeometryNodeObjectInfo", transform_space="RELATIVE")
    feed(gizmo.inputs["Object"], I["Falloff Gizmo"])
    has_gizmo = node("FunctionNodeCompare", data_type="FLOAT", operation="GREATER_THAN")
    feed(_active_input(has_gizmo, "A"), vmath("LENGTH", gizmo.outputs["Scale"]))
    feed(_active_input(has_gizmo, "B"), 1e-6)

    dist = vmath("DISTANCE", centre, gizmo.outputs["Location"])
    inner = math_("MULTIPLY", I["Falloff Radius"], math_("SUBTRACT", 1.0, I["Falloff Softness"]))
    ramp = node("ShaderNodeMapRange", data_type="FLOAT", interpolation_type="SMOOTHSTEP", clamp=True)
    feed(_active_input(ramp, "Value"), dist)
    feed(_active_input(ramp, "From Min"), inner)
    feed(_active_input(ramp, "From Max"), I["Falloff Radius"])
    feed(_active_input(ramp, "To Min"), 1.0)
    feed(_active_input(ramp, "To Max"), 0.0)
    w = _active_output(ramp, "Result")
    inv = node("GeometryNodeSwitch", input_type="FLOAT")
    feed(inv.inputs["Switch"], I["Invert Falloff"])
    feed(_active_input(inv, "False"), w)
    feed(_active_input(inv, "True"), math_("SUBTRACT", 1.0, w))
    w = math_("MULTIPLY", math_("MULTIPLY", _active_output(inv, "Output"), has_gizmo.outputs["Result"]),
              I["Enable Falloff"])

    rnd = node("FunctionNodeRandomValue", data_type="FLOAT_VECTOR")
    _active_input(rnd, "Min").default_value = (-1.0, -1.0, -1.0)
    _active_input(rnd, "Max").default_value = (1.0, 1.0, 1.0)
    feed(_active_input(rnd, "ID"), island)
    feed(_active_input(rnd, "Seed"), I["Tumble Seed"])
    tumble = vmath("SCALE", vmath("MULTIPLY", _active_output(rnd, "Value"), I["Tumble Rotation"]), scale=w)

    local = vmath("SUBTRACT", pos, centre)
    shrink = math_("MAXIMUM", math_("SUBTRACT", 1.0, math_("MULTIPLY", I["Shrink Scale"], w)), 0.0)
    rot = node("ShaderNodeVectorRotate", rotation_type="EULER_XYZ")
    feed(rot.inputs["Vector"], vmath("SCALE", local, scale=shrink))
    feed(_active_input(rot, "Rotation"), tumble)
    away = vmath("NORMALIZE", vmath("SUBTRACT", centre, gizmo.outputs["Location"]))
    move = vmath("ADD", vmath("SCALE", away, scale=math_("MULTIPLY", I["Radial Push"], w)),
                 vmath("SCALE", I["Directional Offset"], scale=w))
    new_pos = vmath("ADD", vmath("ADD", centre, rot.outputs["Vector"]), move)

    setp = node("GeometryNodeSetPosition")
    feed(setp.inputs["Geometry"], I["Geometry"])
    feed(setp.inputs["Position"], new_pos)
    links.new(setp.outputs["Geometry"], g_out.inputs["Geometry"])
    nt["fracture_tree_version"] = TREE_VERSION
    return nt


# ---------------------------------------------------------------------------
# Exact 3D Voronoi BMesh Shatter Engine
# ---------------------------------------------------------------------------

def generate_voronoi_shards_mesh(source_obj, piece_count: int, seed: int, cell_gap: float, impact_pt_local=None,
                                 interior_index=1):
    """Generate watertight 3D Voronoi polyhedra for source_obj; new inside faces get interior_index."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = source_obj.evaluated_get(depsgraph)
    base_mesh = bpy.data.meshes.new_from_object(eval_obj)

    if len(base_mesh.vertices) == 0:
        bpy.data.meshes.remove(base_mesh)
        return None

    coords = [v.co for v in base_mesh.vertices]
    min_co = Vector((min(c.x for c in coords), min(c.y for c in coords), min(c.z for c in coords)))
    max_co = Vector((max(c.x for c in coords), max(c.y for c in coords), max(c.z for c in coords)))
    span = max_co - min_co
    pad = span * 0.05 + Vector((0.01, 0.01, 0.01))
    b_min = min_co - pad
    b_max = max_co + pad

    rng = random.Random(seed)
    sites = []
    for _ in range(max(2, piece_count)):
        if impact_pt_local is not None and rng.random() < 0.65:
            # Cluster 65% of Voronoi sites near the impact point
            spread = span.length * 0.25
            pt = Vector((
                max(b_min.x, min(b_max.x, impact_pt_local.x + rng.gauss(0.0, spread))),
                max(b_min.y, min(b_max.y, impact_pt_local.y + rng.gauss(0.0, spread))),
                max(b_min.z, min(b_max.z, impact_pt_local.z + rng.gauss(0.0, spread))),
            ))
        else:
            pt = Vector((
                rng.uniform(b_min.x, b_max.x),
                rng.uniform(b_min.y, b_max.y),
                rng.uniform(b_min.z, b_max.z),
            ))
        sites.append(pt)

    combined_bm = bmesh.new()

    for i, site_i in enumerate(sites):
        cell_bm = bmesh.new()
        cell_bm.from_mesh(base_mesh)

        # Sort neighbor sites by distance so nearest planes slice first
        neighbors = sorted(
            (sites[j] for j in range(len(sites)) if j != i),
            key=lambda s: (s - site_i).length_squared,
        )

        # Limit to 24 nearest Voronoi neighbors for fast, exact convex cell clipping
        for site_j in neighbors[:24]:
            delta = site_j - site_i
            dist = delta.length
            if dist < 1e-6:
                continue
            normal = delta / dist
            midpoint = (site_i + site_j) * 0.5 - normal * (cell_gap * 0.5)

            geom_all = list(cell_bm.verts) + list(cell_bm.edges) + list(cell_bm.faces)
            if not geom_all:
                break

            res = bmesh.ops.bisect_plane(
                cell_bm,
                geom=geom_all,
                plane_co=midpoint,
                plane_no=normal,
                clear_outer=True,
                clear_inner=False,
            )

            cut_edges = [g for g in res["geom_cut"] if isinstance(g, bmesh.types.BMEdge)]
            if cut_edges:
                cap_res = bmesh.ops.edgeloop_fill(cell_bm, edges=cut_edges)
                for f in cap_res.get("faces", []):
                    f.material_index = interior_index

        if len(cell_bm.faces) > 0:
            bmesh.ops.recalc_face_normals(cell_bm, faces=cell_bm.faces)
            temp_mesh = bpy.data.meshes.new("_tmp_shard")
            cell_bm.to_mesh(temp_mesh)
            combined_bm.from_mesh(temp_mesh)
            bpy.data.meshes.remove(temp_mesh)

        cell_bm.free()

    bpy.data.meshes.remove(base_mesh)

    out_mesh = bpy.data.meshes.new(f"{source_obj.name}_FracturedMesh")
    combined_bm.to_mesh(out_mesh)
    combined_bm.free()
    return out_mesh


# ---------------------------------------------------------------------------
# Property Sync Helper
# ---------------------------------------------------------------------------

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


def sync_fracture_modifier(obj):
    if not obj or not hasattr(obj, "procedural_fracture"):
        return
    cfg = obj.procedural_fracture
    if not cfg.is_fractured:
        return

    mod = obj.modifiers.get(MODIFIER_NAME)
    if not mod or mod.type != "NODES":
        return

    nt = get_or_create_fracture_node_group(force_rebuild=False)
    if mod.node_group != nt:
        mod.node_group = nt

    socket_map = {
        item.name: item.identifier
        for item in nt.interface.items_tree
        if item.item_type == "SOCKET" and item.in_out == "INPUT"
    }

    values = {
        "Enable Falloff": cfg.enable_falloff,
        "Falloff Gizmo": cfg.falloff_gizmo,
        "Falloff Radius": cfg.falloff_radius,
        "Falloff Softness": cfg.falloff_softness,
        "Invert Falloff": cfg.invert_falloff,
        "Radial Push": cfg.radial_push,
        "Directional Offset": tuple(cfg.directional_offset),
        "Tumble Rotation": tuple(cfg.tumble_rotation),
        "Shrink Scale": cfg.shrink_scale,
        "Tumble Seed": cfg.tumble_seed,
        "Realize Chunks": cfg.realize_chunks,
    }

    for sock_name, val in values.items():
        ident = socket_map.get(sock_name)
        if ident:
            _set_modifier_input(mod, ident, val)

    drive_modifier_inputs(obj, mod, [
        ("Enable Falloff", "procedural_fracture.enable_falloff", 0),
        ("Falloff Radius", "procedural_fracture.falloff_radius", 0),
        ("Falloff Softness", "procedural_fracture.falloff_softness", 0),
        ("Invert Falloff", "procedural_fracture.invert_falloff", 0),
        ("Radial Push", "procedural_fracture.radial_push", 0),
        ("Directional Offset", "procedural_fracture.directional_offset", 3),
        ("Tumble Rotation", "procedural_fracture.tumble_rotation", 3),
        ("Shrink Scale", "procedural_fracture.shrink_scale", 0),
        ("Tumble Seed", "procedural_fracture.tumble_seed", 0),
    ])

    if cfg.falloff_gizmo and cfg.falloff_gizmo.type == "EMPTY":
        cfg.falloff_gizmo.empty_display_size = cfg.falloff_radius

    obj.update_tag()


def on_fracture_prop_updated(self, context):
    sync_fracture_modifier(self.id_data)


# ---------------------------------------------------------------------------
# Property Group
# ---------------------------------------------------------------------------

class FRACTURE_PG_ObjectSettings(PropertyGroup):
    is_fractured: BoolProperty(default=False, options={"HIDDEN"})
    source_object: PointerProperty(name="Source Mesh", type=bpy.types.Object)

    # Shatter Settings
    piece_count: IntProperty(
        name="Piece Count",
        default=24,
        min=2,
        max=250,
    )
    shatter_seed: IntProperty(
        name="Voronoi Seed",
        default=1,
    )
    cell_gap: FloatProperty(
        name="Cell Gap",
        subtype="DISTANCE",
        default=0.002,
        min=0.0,
        max=1.0,
    )
    use_impact_focus: BoolProperty(
        name="Cluster Near Impact Object",
        default=False,
    )
    impact_object: PointerProperty(
        name="Impact Point",
        type=bpy.types.Object,
    )

    # Falloff Effector Settings
    enable_falloff: BoolProperty(
        name="Enable Falloff Effector",
        default=True,
        update=on_fracture_prop_updated,
    )
    falloff_gizmo: PointerProperty(
        name="Falloff Gizmo",
        type=bpy.types.Object,
        update=on_fracture_prop_updated,
    )
    falloff_radius: FloatProperty(
        name="Falloff Radius",
        subtype="DISTANCE",
        default=2.5,
        min=0.001,
        update=on_fracture_prop_updated,
    )
    falloff_softness: FloatProperty(
        name="Falloff Softness",
        subtype="FACTOR",
        default=0.65,
        min=0.0,
        max=1.0,
        update=on_fracture_prop_updated,
    )
    invert_falloff: BoolProperty(
        name="Invert Falloff",
        default=False,
        update=on_fracture_prop_updated,
    )
    radial_push: FloatProperty(
        name="Radial Push",
        subtype="DISTANCE",
        default=1.5,
        update=on_fracture_prop_updated,
    )
    directional_offset: FloatVectorProperty(
        name="Directional Offset",
        subtype="TRANSLATION",
        default=(0.0, 0.0, 0.5),
        update=on_fracture_prop_updated,
    )
    tumble_rotation: FloatVectorProperty(
        name="Tumble Rotation",
        subtype="EULER",
        default=(math.radians(90.0), math.radians(75.0), math.radians(110.0)),
        update=on_fracture_prop_updated,
    )
    shrink_scale: FloatProperty(
        name="Scale Delta",
        description="Set to -1.0 to shrink chunks to zero inside the falloff",
        default=0.0,
        min=-1.0,
        max=2.0,
        update=on_fracture_prop_updated,
    )
    tumble_seed: IntProperty(
        name="Tumble Seed",
        default=1,
        update=on_fracture_prop_updated,
    )
    realize_chunks: BoolProperty(
        name="Realize Chunks",
        default=False,
        update=on_fracture_prop_updated,
    )


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

def _find_active_fractured(context):
    obj = context.active_object
    if obj and obj.procedural_fracture.is_fractured:
        return obj
    return None


class FRACTURE_OT_ShatterMesh(Operator):
    bl_idname = "procedural_fracture.shatter_mesh"
    bl_label = "Fracture Selected Mesh"
    bl_description = "Generate 3D Voronoi shards with an interior material slot and live Falloff Effector"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "MESH"

    def execute(self, context):
        active = context.active_object
        if active.procedural_fracture.is_fractured and active.procedural_fracture.source_object:
            source = active.procedural_fracture.source_object
            target_obj = active
            cfg_src = active.procedural_fracture
        else:
            source = active
            target_obj = None
            cfg_src = active.procedural_fracture

        impact_local = None
        if cfg_src.use_impact_focus and cfg_src.impact_object:
            impact_local = source.matrix_world.inverted() @ cfg_src.impact_object.matrix_world.translation

        # The inside faces get their own slot after all of the mesh's own materials.
        interior_index = max(1, len(source.data.materials))
        shards_mesh = generate_voronoi_shards_mesh(
            source,
            piece_count=cfg_src.piece_count,
            seed=cfg_src.shatter_seed,
            cell_gap=cfg_src.cell_gap,
            impact_pt_local=impact_local,
            interior_index=interior_index,
        )
        if not shards_mesh:
            self.report({"ERROR"}, "Could not generate Voronoi shards from empty mesh")
            return {"CANCELLED"}

        # Copy exterior materials and add Interior material slot
        for mat in source.data.materials:
            shards_mesh.materials.append(mat)
        if len(shards_mesh.materials) == 0:
            ext_mat = bpy.data.materials.new(name="Fracture_Exterior")
            shards_mesh.materials.append(ext_mat)
        if len(shards_mesh.materials) <= interior_index:
            int_mat = bpy.data.materials.get("Fracture_Interior")
            if int_mat is None:
                int_mat = bpy.data.materials.new(name="Fracture_Interior")
                int_mat.use_nodes = True
                bsdf = int_mat.node_tree.nodes.get("Principled BSDF")
                if bsdf:
                    bsdf.inputs["Base Color"].default_value = (0.75, 0.25, 0.15, 1.0)
            shards_mesh.materials.append(int_mat)

        if target_obj is None:
            target_obj = bpy.data.objects.new(f"{source.name}_Fractured", shards_mesh)
            target_obj.matrix_world = source.matrix_world.copy()
            context.collection.objects.link(target_obj)

            dst_cfg = target_obj.procedural_fracture
            dst_cfg.is_fractured = True
            dst_cfg.source_object = source
            dst_cfg.piece_count = cfg_src.piece_count
            dst_cfg.shatter_seed = cfg_src.shatter_seed
            dst_cfg.cell_gap = cfg_src.cell_gap
            dst_cfg.use_impact_focus = cfg_src.use_impact_focus
            dst_cfg.impact_object = cfg_src.impact_object

            source.hide_viewport = True
            source.hide_render = True
        else:
            old_mesh = target_obj.data
            target_obj.data = shards_mesh
            bpy.data.meshes.remove(old_mesh)

        nt = get_or_create_fracture_node_group(force_rebuild=False)
        mod = target_obj.modifiers.get(MODIFIER_NAME)
        if not mod or mod.type != "NODES":
            mod = target_obj.modifiers.new(name=MODIFIER_NAME, type="NODES")
        mod.node_group = nt

        sync_fracture_modifier(target_obj)

        bpy.ops.object.select_all(action="DESELECT")
        target_obj.select_set(True)
        context.view_layer.objects.active = target_obj
        self.report({"INFO"}, f"Generated {cfg_src.piece_count} Voronoi shards")
        return {"FINISHED"}


class FRACTURE_OT_AddFalloffGizmo(Operator):
    bl_idname = "procedural_fracture.add_falloff_gizmo"
    bl_label = "Create Falloff Gizmo"
    bl_description = "Spawn a Sphere Empty and attach it as the Spherical Falloff activator"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _find_active_fractured(context) is not None

    def execute(self, context):
        obj = _find_active_fractured(context)
        cfg = obj.procedural_fracture

        gizmo = bpy.data.objects.new(f"{obj.name}_FalloffGizmo", None)
        gizmo.empty_display_type = "SPHERE"
        gizmo.empty_display_size = cfg.falloff_radius
        gizmo.location = obj.matrix_world.translation.copy()
        context.collection.objects.link(gizmo)

        cfg.falloff_gizmo = gizmo
        cfg.enable_falloff = True
        sync_fracture_modifier(obj)

        bpy.ops.object.select_all(action="DESELECT")
        gizmo.select_set(True)
        context.view_layer.objects.active = gizmo
        return {"FINISHED"}


class FRACTURE_OT_BakeRigidBodies(Operator):
    bl_idname = "procedural_fracture.bake_rigid_bodies"
    bl_label = "Bake to Rigid Bodies"
    bl_description = "Apply current falloff state and separate shards into individual Rigid Body physics objects"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _find_active_fractured(context) is not None

    def execute(self, context):
        obj = _find_active_fractured(context)
        cfg = obj.procedural_fracture
        cfg.realize_chunks = True
        sync_fracture_modifier(obj)

        if MODIFIER_NAME in obj.modifiers:
            bpy.ops.object.modifier_apply(modifier=MODIFIER_NAME)
        cfg.is_fractured = False

        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        context.view_layer.objects.active = obj

        bpy.ops.mesh.separate(type="LOOSE")
        pieces = list(context.selected_objects)

        bpy.ops.object.origin_set(type="ORIGIN_GEOMETRY", center="MEDIAN")
        for piece in pieces:
            context.view_layer.objects.active = piece
            bpy.ops.rigidbody.object_add(type="ACTIVE")
            if piece.rigid_body:
                piece.rigid_body.collision_shape = "CONVEX_HULL"

        self.report({"INFO"}, f"Converted {len(pieces)} shards into Rigid Body objects")
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# UI Panels
# ---------------------------------------------------------------------------

class FRACTURE_PT_MainPanel(Panel):
    bl_label = "Voronoi Fracture"
    bl_idname = "FRACTURE_PT_MainPanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Fracture"

    def draw(self, context):
        layout = self.layout
        obj = context.active_object

        if not obj or obj.type != "MESH":
            box = layout.box()
            box.label(text="Select a Mesh object to fracture.", icon="INFO")
            return

        cfg = obj.procedural_fracture

        box = layout.box()
        box.label(text="Voronoi Cell Shatter", icon="MOD_EXPLODE")
        col = box.column(align=True)
        col.prop(cfg, "piece_count")
        col.prop(cfg, "shatter_seed")
        col.prop(cfg, "cell_gap")

        box.prop(cfg, "use_impact_focus")
        if cfg.use_impact_focus:
            box.prop(cfg, "impact_object", text="Impact")

        row = box.row()
        row.scale_y = 1.3
        btn_text = "Re-Fracture Mesh" if cfg.is_fractured else "Fracture Selected Mesh"
        row.operator("procedural_fracture.shatter_mesh", text=btn_text, icon="MOD_BUILD")


class FRACTURE_PT_FalloffEffector(Panel):
    bl_label = "Falloff Destruction Effector"
    bl_idname = "FRACTURE_PT_FalloffEffector"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Fracture"
    bl_parent_id = "FRACTURE_PT_MainPanel"

    @classmethod
    def poll(cls, context):
        return _find_active_fractured(context) is not None

    def draw_header(self, context):
        cfg = _find_active_fractured(context).procedural_fracture
        self.layout.prop(cfg, "enable_falloff", text="")

    def draw(self, context):
        layout = self.layout
        cfg = _find_active_fractured(context).procedural_fracture
        layout.enabled = cfg.enable_falloff

        row = layout.row(align=True)
        row.prop(cfg, "falloff_gizmo", text="Gizmo")
        row.operator("procedural_fracture.add_falloff_gizmo", text="", icon="SPHERE")

        col = layout.column(align=True)
        col.prop(cfg, "falloff_radius")
        col.prop(cfg, "falloff_softness")
        col.prop(cfg, "invert_falloff", toggle=True)

        layout.separator()
        layout.prop(cfg, "radial_push")
        layout.row().prop(cfg, "directional_offset", text="Offset")
        layout.row().prop(cfg, "tumble_rotation", text="Tumble")
        col = layout.column(align=True)
        col.prop(cfg, "shrink_scale", text="Shrink")
        col.prop(cfg, "tumble_seed", text="Tumble Seed")

        layout.separator()
        row = layout.row()
        row.scale_y = 1.25
        row.operator("procedural_fracture.bake_rigid_bodies", icon="RIGID_BODY")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

CLASSES = (
    FRACTURE_PG_ObjectSettings,
    FRACTURE_OT_ShatterMesh,
    FRACTURE_OT_AddFalloffGizmo,
    FRACTURE_OT_BakeRigidBodies,
    FRACTURE_PT_MainPanel,
    FRACTURE_PT_FalloffEffector,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.Object.procedural_fracture = PointerProperty(type=FRACTURE_PG_ObjectSettings)


def unregister():
    if hasattr(bpy.types.Object, "procedural_fracture"):
        del bpy.types.Object.procedural_fracture

    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
