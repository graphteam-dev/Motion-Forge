# SPDX-License-Identifier: GPL-2.0-or-later
"""Motion Forge: Graph Team's motion design toolkit for Blender.

Each tool lives in its own folder under ``modules/`` and keeps its own
``register()`` / ``unregister()``. This file only loads the modules the user
has switched on in Preferences, and keeps a broken module from stopping
the others from loading.
"""

import importlib
import os
import sys
import traceback

import bpy
import bpy.utils.previews
from bpy.props import BoolProperty, EnumProperty, StringProperty

ADDON_VERSION = (1, 0, 0)

# (key, label, description, icon). The order sets the panel order in the sidebar.
MODULES = (
    ("procedural_cloner", "Procedural Cloner",
     "Clone on lines, grids, rings, splines and surfaces with effectors", "MOD_ARRAY"),
    ("procedural_fracture", "Voronoi Fracture",
     "Shatter meshes into Voronoi chunks with a falloff gizmo and rigid body bake", "MOD_EXPLODE"),
    ("parametric_loft", "Parametric Loft",
     "Live lofted surfaces from curves, with twist and end caps", "SURFACE_NSURFACE"),
    ("spline_generators", "Spline Generators",
     "Live Lathe, Profile Sweep and Extrude with 2D curve booleans", "CURVE_BEZCURVE"),
    ("motion_camera_rig", "Camera Rig",
     "Dolly, crane and orbit camera rig with target tracking, focus and shake", "CAMERA_DATA"),
    ("studio_light_rig", "Studio Lights",
     "Softbox, ring, strip and gobo lights with aim targets and light linking", "LIGHT_AREA"),
    ("visual_parameter_linker", "Parameter Linker",
     "Node rigs for sliders and transforms that compile to drivers", "NODETREE"),
    ("object_tags", "Object Tags",
     "Protection, visibility, look-at, light linking and other object tags", "BOOKMARKS"),
    ("take_system", "Take Manager",
     "Scene variations, property overrides and batch rendering", "RENDER_ANIMATION"),
    ("ae_3d_bridge", "AE 3D Bridge",
     "Send cameras, lights, nulls, solids and clones to After Effects", "EXPORT"),
)
_INFO = {key: (label, desc) for key, label, desc, _icon in MODULES}

_loaded = {}   # key -> imported module that is currently registered
_errors = {}   # key -> last error text


def _prefs():
    addon = bpy.context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def _module_name(key):
    return f"{__package__}.modules.{key}"


def _panel_classes(module_name):
    """Every 3D Viewport sidebar panel defined in a module or its submodules."""
    seen = set()
    for name, mod in list(sys.modules.items()):
        if mod is None or not (name == module_name or name.startswith(module_name + ".")):
            continue
        for value in vars(mod).values():
            if (isinstance(value, type) and issubclass(value, bpy.types.Panel)
                    and value not in seen
                    and getattr(value, "bl_space_type", "") == "VIEW_3D"
                    and getattr(value, "bl_region_type", "") == "UI"
                    and hasattr(value, "bl_category")):
                seen.add(value)
                yield value


def _apply_tab(module_name, prefs):
    single = prefs is None or prefs.tab_mode == "SINGLE"
    tab = (prefs.tab_name.strip() if prefs else "") or "Motion Forge"
    for cls in _panel_classes(module_name):
        if "_mf_own_category" not in cls.__dict__:
            cls._mf_own_category = cls.bl_category
        cls.bl_category = tab if single else cls._mf_own_category


def _enable(key):
    if key in _loaded:
        return
    name = _module_name(key)
    try:
        module = importlib.import_module(name)
        _apply_tab(name, _prefs())
        module.register()
    except Exception:
        _errors[key] = traceback.format_exc(limit=3)
        print(f"Motion Forge: could not load {key}\n{_errors[key]}")
        mod = sys.modules.get(name)
        if mod is not None:
            try:
                mod.unregister()
            except Exception:
                pass
        return
    _errors.pop(key, None)
    _loaded[key] = module


def _disable(key):
    module = _loaded.pop(key, None)
    if module is None:
        return
    try:
        module.unregister()
    except Exception:
        _errors[key] = traceback.format_exc(limit=3)
        print(f"Motion Forge: error while unloading {key}\n{_errors[key]}")


def _toggle_update(key):
    def update(self, _context):
        if getattr(self, f"use_{key}"):
            _enable(key)
        else:
            _disable(key)
    return update


def _tab_update(self, _context):
    """Panels pick up a new tab only when they are registered again."""
    _register_welcome(re_register=True)
    for key, *_ in MODULES:
        if key in _loaded:
            _disable(key)
            _enable(key)


class MOTIONFORGE_AP_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    tab_mode: EnumProperty(
        name="Sidebar Tabs",
        items=(
            ("SINGLE", "One Tab", "Show every tool in one sidebar tab"),
            ("SEPARATE", "Tab per Tool", "Give each tool its own sidebar tab"),
        ),
        default="SINGLE",
        update=_tab_update,
    )
    tab_name: StringProperty(
        name="Tab Name", default="Motion Forge", update=_tab_update,
    )

    # One switch per entry in MODULES (written out so Blender sees plain annotations).
    use_procedural_cloner: BoolProperty(
        name=_INFO["procedural_cloner"][0], description=_INFO["procedural_cloner"][1], default=True,
        update=_toggle_update("procedural_cloner"))
    use_procedural_fracture: BoolProperty(
        name=_INFO["procedural_fracture"][0], description=_INFO["procedural_fracture"][1], default=True,
        update=_toggle_update("procedural_fracture"))
    use_parametric_loft: BoolProperty(
        name=_INFO["parametric_loft"][0], description=_INFO["parametric_loft"][1], default=True,
        update=_toggle_update("parametric_loft"))
    use_spline_generators: BoolProperty(
        name=_INFO["spline_generators"][0], description=_INFO["spline_generators"][1], default=True,
        update=_toggle_update("spline_generators"))
    use_motion_camera_rig: BoolProperty(
        name=_INFO["motion_camera_rig"][0], description=_INFO["motion_camera_rig"][1], default=True,
        update=_toggle_update("motion_camera_rig"))
    use_studio_light_rig: BoolProperty(
        name=_INFO["studio_light_rig"][0], description=_INFO["studio_light_rig"][1], default=True,
        update=_toggle_update("studio_light_rig"))
    use_visual_parameter_linker: BoolProperty(
        name=_INFO["visual_parameter_linker"][0], description=_INFO["visual_parameter_linker"][1], default=True,
        update=_toggle_update("visual_parameter_linker"))
    use_object_tags: BoolProperty(
        name=_INFO["object_tags"][0], description=_INFO["object_tags"][1], default=True,
        update=_toggle_update("object_tags"))
    use_take_system: BoolProperty(
        name=_INFO["take_system"][0], description=_INFO["take_system"][1], default=True,
        update=_toggle_update("take_system"))
    use_ae_3d_bridge: BoolProperty(
        name=_INFO["ae_3d_bridge"][0], description=_INFO["ae_3d_bridge"][1], default=True,
        update=_toggle_update("ae_3d_bridge"))

    def draw(self, _context):
        layout = self.layout

        box = layout.box()
        box.label(text="Tools", icon="TOOL_SETTINGS")
        for key, label, desc, icon in MODULES:
            row = box.row(align=True)
            row.prop(self, f"use_{key}", text=label, icon=icon)
            sub = row.row()
            sub.alignment = "RIGHT"
            if key in _errors:
                sub.alert = True
                sub.label(text="Failed to load", icon="ERROR")
            elif key in _loaded:
                sub.label(text="Loaded", icon="CHECKMARK")
            else:
                sub.label(text="Off")
            if key in _errors:
                col = box.column(align=True)
                col.alert = True
                for line in _errors[key].strip().splitlines()[-3:]:
                    col.label(text=line.strip())

        box = layout.box()
        box.label(text="Sidebar (N panel)", icon="MENU_PANEL")
        box.row().prop(self, "tab_mode", expand=True)
        row = box.row()
        row.enabled = self.tab_mode == "SINGLE"
        row.prop(self, "tab_name")


# ---------------------------------------------------------------------------
# Welcome panel, pie menu and shortcut
# ---------------------------------------------------------------------------

_icons = None


def logo_icon():
    """Icon id of the Motion Forge logo (0 when previews are unavailable)."""
    if _icons is None or "logo" not in _icons:
        return 0
    return _icons["logo"].icon_id


def _has(category, name):
    group = getattr(bpy.ops, category, None)
    try:
        getattr(group, name).get_rna_type()
        return True
    except (AttributeError, KeyError):
        return False


class MOTIONFORGE_PT_Welcome(bpy.types.Panel):
    bl_label = "Motion Forge"
    bl_idname = "MOTIONFORGE_PT_welcome"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Motion Forge"
    bl_options = {"HIDE_HEADER"}

    def draw(self, context):
        layout = self.layout
        row = layout.row(align=True)
        icon = logo_icon()
        if icon:
            row.template_icon(icon_value=icon, scale=1.6)
        col = row.column(align=True)
        col.label(text="Motion Forge")
        col.label(text=f"{len(_loaded)} of {len(MODULES)} tools on  \u00b7  v{'.'.join(map(str, ADDON_VERSION))}")
        row = layout.row(align=True)
        row.menu("MOTIONFORGE_MT_starters", text="Starter Scenes", icon="FILE_NEW")
        row.operator("motion_forge.open_preferences", text="", icon="PREFERENCES")
        if _errors:
            box = layout.box()
            box.alert = True
            box.label(text=f"{len(_errors)} tool(s) failed to load", icon="ERROR")
        layout.label(text="Pie menu: Shift+Alt+M", icon="EVENT_M")


class MOTIONFORGE_OT_OpenPreferences(bpy.types.Operator):
    bl_idname = "motion_forge.open_preferences"
    bl_label = "Motion Forge Preferences"
    bl_description = "Turn tools on or off and choose how the sidebar tabs are arranged"

    def execute(self, context):
        try:
            bpy.ops.preferences.addon_show(module=__package__)
        except RuntimeError:
            bpy.ops.screen.userpref_show()
        return {"FINISHED"}


class MOTIONFORGE_MT_SplineMenu(bpy.types.Menu):
    bl_label = "Spline Generator"
    bl_idname = "MOTIONFORGE_MT_spline_menu"

    def draw(self, _context):
        layout = self.layout
        for mode, icon in (("LATHE", "MOD_SCREW"), ("SWEEP", "CURVE_PATH"), ("EXTRUDE", "MOD_SOLIDIFY")):
            layout.operator("spline_generators.create_generator", text=mode.title(), icon=icon).mode = mode


class MOTIONFORGE_MT_LightMenu(bpy.types.Menu):
    bl_label = "Studio Light"
    bl_idname = "MOTIONFORGE_MT_light_menu"

    def draw(self, _context):
        layout = self.layout
        for preset, label, icon in (("SOFTBOX", "Softbox", "LIGHT_AREA"), ("RING_LIGHT", "Ring Light", "MESH_CIRCLE"),
                                    ("STRIP_RIM", "Rim Strip", "IPO_LINEAR"), ("GOBO_BLINDS", "Gobo", "LIGHT_SPOT")):
            layout.operator("studio_light_rig.spawn_light", text=label, icon=icon).preset = preset


class MOTIONFORGE_MT_Pie(bpy.types.Menu):
    bl_label = "Motion Forge"
    bl_idname = "MOTIONFORGE_MT_pie"

    def draw(self, _context):
        pie = self.layout.menu_pie()
        # Pie order: West, East, South, North, North-West, North-East, South-West, South-East
        slots = (
            ("procedural_cloner", "create_cloner", "Cloner", "MOD_ARRAY", None),
            ("procedural_fracture", "shatter_mesh", "Fracture", "MOD_EXPLODE", None),
            ("take_system", "add_take", "Add Take", "RENDER_ANIMATION", None),
            ("parametric_loft", "create_loft", "Loft", "SURFACE_NSURFACE", None),
            ("motion_camera_rig", "create_rig", "Camera Rig", "CAMERA_DATA", None),
            ("studio_light_rig", "spawn_light", "Studio Light", "LIGHT_AREA", "MOTIONFORGE_MT_light_menu"),
            ("spline_generators", "create_generator", "Spline Generator", "CURVE_BEZCURVE",
             "MOTIONFORGE_MT_spline_menu"),
            ("ae_3d_bridge", "export_jsx", "Export to After Effects", "EXPORT", None),
        )
        for category, name, label, icon, submenu in slots:
            if not _has(category, name):
                pie.separator()
            elif submenu:
                pie.menu(submenu, text=label, icon=icon)
            else:
                pie.operator(f"{category}.{name}", text=label, icon=icon)


_keymaps = []


def _register_welcome(re_register=False):
    prefs = _prefs()
    single = prefs is None or prefs.tab_mode == "SINGLE"
    tab = ((prefs.tab_name.strip() if prefs else "") or "Motion Forge") if single else "Motion Forge"
    if re_register and MOTIONFORGE_PT_Welcome.is_registered:
        bpy.utils.unregister_class(MOTIONFORGE_PT_Welcome)
    MOTIONFORGE_PT_Welcome.bl_category = tab
    if not MOTIONFORGE_PT_Welcome.is_registered:
        bpy.utils.register_class(MOTIONFORGE_PT_Welcome)


_UI_CLASSES = (
    MOTIONFORGE_OT_OpenPreferences,
    MOTIONFORGE_MT_SplineMenu,
    MOTIONFORGE_MT_LightMenu,
    MOTIONFORGE_MT_Pie,
)


def register():
    global _icons
    from . import starters
    bpy.utils.register_class(MOTIONFORGE_AP_Preferences)
    try:
        _icons = bpy.utils.previews.new()
        _icons.load("logo", os.path.join(os.path.dirname(__file__), "icons", "motion_forge_icon.png"), "IMAGE")
        _icons["logo"].icon_size[:]  # load now, so the first draw already shows the logo
    except Exception:  # icons are cosmetic; never block loading
        _icons = None
    for cls in _UI_CLASSES + starters.CLASSES:
        bpy.utils.register_class(cls)
    _register_welcome()

    prefs = _prefs()
    for key, *_ in MODULES:
        if prefs is None or getattr(prefs, f"use_{key}"):
            _enable(key)

    kc = bpy.context.window_manager.keyconfigs.addon
    if kc is not None:
        km = kc.keymaps.new(name="Object Mode", space_type="EMPTY")
        kmi = km.keymap_items.new("wm.call_menu_pie", "M", "PRESS", shift=True, alt=True)
        kmi.properties.name = MOTIONFORGE_MT_Pie.bl_idname
        _keymaps.append((km, kmi))


def unregister():
    global _icons
    from . import starters
    for km, kmi in _keymaps:
        try:
            km.keymap_items.remove(kmi)
        except (ReferenceError, RuntimeError):
            pass
    _keymaps.clear()
    for key, *_ in reversed(MODULES):
        _disable(key)
    _errors.clear()
    if MOTIONFORGE_PT_Welcome.is_registered:
        bpy.utils.unregister_class(MOTIONFORGE_PT_Welcome)
    for cls in reversed(_UI_CLASSES + starters.CLASSES):
        if cls.is_registered:
            bpy.utils.unregister_class(cls)
    if _icons is not None:
        bpy.utils.previews.remove(_icons)
        _icons = None
    bpy.utils.unregister_class(MOTIONFORGE_AP_Preferences)
