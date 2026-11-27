# SPDX-License-Identifier: GPL-2.0-or-later
"""Viewport overlay: profile numbers and start-direction arrows.

The node tree writes "_loft_marker" on the output mesh: +n on profile n's
start vertex and -n on the next vertex. After each depsgraph update the
markers of the active loft are read once and cached; drawing only uses the
cache.
"""

import blf
import bpy
import gpu
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Vector

from . import nodes

_cache = {"name": None, "items": []}  # items: (number, start, direction)
_handles = []

COLOR_LINE = (1.0, 0.62, 0.12, 1.0)
COLOR_TEXT = (1.0, 0.85, 0.55, 1.0)


def _active_loft(context):
    obj = context.active_object
    if obj is None or not obj.parametric_loft.is_loft or not obj.parametric_loft.show_overlay:
        return None
    return obj


def update_cache(scene, depsgraph):
    context = bpy.context
    loft = _active_loft(context) if hasattr(context, "active_object") else None
    if loft is None:
        _cache["name"], _cache["items"] = None, []
        return
    ev = loft.evaluated_get(depsgraph)
    try:
        me = ev.to_mesh()
    except RuntimeError:
        return
    items = []
    try:
        attr = me.attributes.get(nodes.MARKER_ATTR)
        if attr is not None and attr.domain == "POINT" and len(me.vertices):
            values = [0] * len(me.vertices)
            attr.data.foreach_get("value", values)
            starts, nexts = {}, {}
            for i, v in enumerate(values):
                if v > 0:
                    starts.setdefault(v, i)
                elif v < 0:
                    nexts.setdefault(-v, i)
            mw = loft.matrix_world
            for n, i in sorted(starts.items()):
                p = mw @ me.vertices[i].co
                j = nexts.get(n)
                d = (mw @ me.vertices[j].co - p) if j is not None else Vector()
                items.append((n, p, d))
    finally:
        ev.to_mesh_clear()
    _cache["name"], _cache["items"] = loft.name, items


def _draw_lines():
    context = bpy.context
    loft = _active_loft(context)
    if loft is None or _cache["name"] != loft.name or not _cache["items"]:
        return
    coords = []
    for _n, p, d in _cache["items"]:
        if d.length < 1e-9:
            continue
        length = max(d.length * 3.0, 0.05)
        tip = p + d.normalized() * length
        side = d.cross(Vector((0, 0, 1)))
        if side.length < 1e-6:
            side = d.cross(Vector((1, 0, 0)))
        side = side.normalized() * length * 0.25
        back = tip - d.normalized() * length * 0.35
        coords += [p, tip, tip, back + side, tip, back - side]
    if not coords:
        return
    try:
        shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
    except (ValueError, SystemError):
        return
    region = context.region
    shader.uniform_float("viewportSize", (region.width, region.height))
    shader.uniform_float("lineWidth", 2.0)
    shader.uniform_float("color", COLOR_LINE)
    batch = batch_for_shader(shader, "LINES", {"pos": [tuple(c) for c in coords]})
    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("NONE")
    batch.draw(shader)
    gpu.state.blend_set("NONE")


def _draw_text():
    context = bpy.context
    loft = _active_loft(context)
    if loft is None or _cache["name"] != loft.name:
        return
    region, rv3d = context.region, context.region_data
    if rv3d is None:
        return
    font = 0
    blf.size(font, 15)
    blf.color(font, *COLOR_TEXT)
    blf.enable(font, blf.SHADOW)
    blf.shadow(font, 3, 0.0, 0.0, 0.0, 0.85)
    for n, p, _d in _cache["items"]:
        xy = view3d_utils.location_3d_to_region_2d(region, rv3d, p)
        if xy is None:
            continue
        blf.position(font, xy.x + 8, xy.y + 6, 0)
        blf.draw(font, str(n))
    blf.disable(font, blf.SHADOW)


def register():
    if bpy.app.background:
        return
    _handles.append((bpy.types.SpaceView3D.draw_handler_add(_draw_lines, (), "WINDOW", "POST_VIEW"), "POST_VIEW"))
    _handles.append((bpy.types.SpaceView3D.draw_handler_add(_draw_text, (), "WINDOW", "POST_PIXEL"), "POST_PIXEL"))


def unregister():
    for handle, _kind in _handles:
        bpy.types.SpaceView3D.draw_handler_remove(handle, "WINDOW")
    _handles.clear()
    _cache["name"], _cache["items"] = None, []
