# SPDX-License-Identifier: GPL-2.0-or-later
"""Built-in and user presets (settings + falloff curves) stored as JSON."""

import json
import math
import os
import re

import bpy

from . import nodes, props

BUILTIN = {
    "Default": {},
    "Smooth Vessel": {
        "u_resolution": 48, "v_subdivisions": 2, "cap_start": True, "cap_end": False,
        "cap_style": "RINGS", "cap_rings": 3, "cap_rounding": 0.0, "thickness": 0.02,
    },
    "Rounded Column": {
        "u_resolution": 48, "v_subdivisions": 2, "cap_style": "RINGS", "cap_rings": 4,
        "cap_rounding": 0.1,
    },
    "Twisted Column": {
        "u_resolution": 64, "v_subdivisions": 3, "twist_angle": math.pi, "cap_style": "NGON",
        "shade_smooth": True,
    },
    "Ribbon": {
        "close_u": False, "cap_start": False, "cap_end": False, "thickness": 0.01,
        "match_starts": False,
    },
}


def _defaults():
    rna = props.LOFT_PG_ObjectSettings.bl_rna.properties
    return {key: rna[key].default for key in props.PRESET_KEYS}


def user_dir():
    try:
        path = bpy.utils.extension_path_user(__package__.rsplit(".modules.", 1)[0], path="loft_presets", create=True)
    except (ValueError, TypeError, AttributeError):
        path = bpy.utils.user_resource("SCRIPTS", path=os.path.join("presets", "parametric_loft"), create=True)
    return path


def _safe_name(name):
    return re.sub(r"[^\w\- ]+", "_", name).strip() or "Preset"


def user_presets():
    folder = user_dir()
    try:
        files = sorted(f for f in os.listdir(folder) if f.lower().endswith(".json"))
    except OSError:
        return []
    return [os.path.splitext(f)[0] for f in files]


def save(loft_obj, name):
    cfg = loft_obj.parametric_loft
    data = {"settings": {key: getattr(cfg, key) for key in props.PRESET_KEYS}, "curves": {}}
    for cname in nodes.CURVE_NODES:
        node = nodes.get_curve_node(loft_obj, cname)
        if node is not None:
            data["curves"][cname] = nodes.save_curve(node)
    path = os.path.join(user_dir(), _safe_name(name) + ".json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    return path


def delete(name):
    path = os.path.join(user_dir(), _safe_name(name) + ".json")
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False


def load(loft_obj, key):
    """key is 'B:<name>' for built-in or 'U:<name>' for a user preset."""
    kind, _, name = key.partition(":")
    settings = _defaults()
    curves = {}
    if kind == "B":
        settings.update(BUILTIN.get(name, {}))
    else:
        path = os.path.join(user_dir(), _safe_name(name) + ".json")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        settings.update({k: v for k, v in data.get("settings", {}).items() if k in props.PRESET_KEYS})
        curves = data.get("curves", {})

    cfg = loft_obj.parametric_loft
    props.suspend["rebuild"] = True
    try:
        for k, v in settings.items():
            setattr(cfg, k, v)
    finally:
        props.suspend["rebuild"] = False
    nodes.rebuild_loft_node_tree(loft_obj)

    for cname in nodes.CURVE_NODES:
        node = nodes.get_curve_node(loft_obj, cname)
        if node is None:
            continue
        saved = curves.get(cname)
        if saved:
            pts = [(tuple(p[0]), p[1]) for p in saved["points"]]
            nodes.apply_curve(node, pts, tuple(saved["clip"]))
        else:
            nodes.apply_curve(node, *nodes.CURVE_DEFAULTS[cname])
    loft_obj.update_tag()
