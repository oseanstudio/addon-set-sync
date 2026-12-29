# SPDX-License-Identifier: GPL-3.0-or-later

from pathlib import Path
import socket
import tempfile
from time import perf_counter
from zipfile import BadZipFile

import addon_utils
import bpy
from bpy.props import StringProperty
from bpy.types import Operator

from . import catalog, common


ROLES = (
    ('OFF', "Off", "Pause the myDrive catalog"),
    ('SEND', "Send Only", "Publish installed add-ons for the other computer"),
    ('RECEIVE', "Receive Only", "Check the catalog without publishing local add-ons"),
    ('BOTH', "Send & Receive", "Publish local add-ons and receive the other catalog"),
)


def defaults():
    config = bpy.utils.user_resource('CONFIG', path="addon_set_sync_catalog.json")
    root = Path(common.self_dir())
    data = catalog._read_index(Path(config)) if config else {}
    data = data or catalog._read_index(root / "catalog_setup.json")
    mode = data.get("mode")
    folder = data.get("folder")
    return (mode if mode in {role[0] for role in ROLES} else 'OFF',
            folder if isinstance(folder, str) else "")


def device_name():
    version = ".".join(map(str, bpy.app.version[:2]))
    return f"{socket.gethostname()} (Blender {version})"


def installed_roots(context):
    legacy = [path for path in addon_utils.paths() if not common.is_under_system(path)]
    extensions = [common.repo_directory(repo) for repo in common.repos(context)
                  if getattr(repo, "source", "USER") != "SYSTEM"]
    return legacy, [path for path in extensions if path]


def installed_sources(context):
    return catalog.discover(*installed_roots(context))


_store = None
_job = None
_rows = {}
_sources = {}
_status = ""
_warnings = []


def _prefs():
    try:
        return bpy.context.preferences.addons[__package__].preferences
    except (AttributeError, KeyError):
        return None


def stop():
    global _store, _job
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    if _job is not None:
        _job.close()
    _store = _job = None


def settings_changed(_self, _context):
    global _rows, _sources, _status, _warnings
    stop()
    _rows, _sources, _status, _warnings = {}, {}, "", []
    ensure_timer()


def ensure_timer():
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=0.0, persistent=True)


def _redraw():
    wm = bpy.context.window_manager
    if wm is not None:
        for window in wm.windows:
            if window.screen is not None:
                for area in window.screen.areas:
                    if area.type == 'PREFERENCES':
                        area.tag_redraw()


def _tick():
    global _store, _job, _sources, _rows, _status, _warnings
    prefs = _prefs()
    if prefs is None or prefs.catalog_role == 'OFF' or not prefs.catalog_folder.strip():
        return None
    publish = prefs.catalog_role in {'SEND', 'BOTH'}
    receive = prefs.catalog_role in {'RECEIVE', 'BOTH'}
    try:
        if _job is None:
            if _store is None:
                folder = bpy.path.abspath(prefs.catalog_folder)
                _store = catalog.Catalog(Path(folder).expanduser(), device_name())
            _sources = installed_sources(bpy.context)
            _status = "Checking the catalog…"
            _redraw()
            _job = _store.sync(_sources, publish=publish, receive=receive)
        deadline = perf_counter() + 0.012
        while perf_counter() < deadline:
            next(_job)
        return 0.05
    except StopIteration as done:
        entries, local, published, _warnings = done.value
        rows = {}
        for entry in entries:
            if not entry.ready:
                state = "Waiting for myDrive"
            elif entry.key not in _sources:
                state = "New revision available" if entry.previous else "Available"
            elif entry.key not in local:
                state = "Installed copy could not be checked"
            elif entry.digest != local[entry.key]:
                state = "Update available"
            else:
                state = "Up to date"
            rows[entry.identity] = entry, state
        _rows = rows
        updates = sum(state in {"Update available", "New revision available"}
                      for _, state in _rows.values())
        _status = f"{len(_rows)} shared add-ons · {updates} updates available" if receive else "Catalog is current"
        if published:
            _status += f" · Published {published}"
    except OSError as error:
        _status = "Waiting for myDrive"
        _warnings = [str(error)]
    _job = None
    _redraw()
    return 30.0


def draw(layout, prefs):
    box = layout.box()
    box.label(text="myDrive Add-on Catalog", icon='FILE_REFRESH')
    box.prop(prefs, "catalog_role", text="Mode")
    row = box.row(align=True)
    row.prop(prefs, "catalog_folder")
    row.operator("addon_set_sync.browse_export_folder", text="Browse…",
                 icon='FILE_FOLDER').target = 'catalog_folder'
    if prefs.catalog_role == 'OFF':
        return
    actions = box.row(align=True)
    actions.enabled = bool(prefs.catalog_folder.strip())
    actions.operator("addon_set_sync.refresh_catalog", icon='FILE_REFRESH')
    if _status:
        box.label(text=_status, icon='ERROR' if _warnings else 'INFO')
    for issue in _warnings[:3]:
        box.label(text=issue)
    if prefs.catalog_role == 'SEND' or not _rows:
        return
    box.prop(prefs, "catalog_search", text="Search")
    query = prefs.catalog_search.casefold()
    for key, (entry, status) in _rows.items():
        if query not in f"{entry.name} {entry.device} {status}".casefold():
            continue
        item = box.box()
        item.label(text=f"{entry.name} · {entry.version}" if entry.version else entry.name)
        item.label(text=f"{status} · {entry.device}")
        if status == "Waiting for myDrive":
            continue
        row = item.row(align=True)
        row.operator("addon_set_sync.install_catalog_item", text="Install…",
                     icon='IMPORT').item = key
        row.operator("addon_set_sync.view_catalog_update", text="View Code",
                     icon='TEXT').item = key
        row.operator("addon_set_sync.copy_catalog_update", text="Copy Diff",
                     icon='COPYDOWN').item = key
        row.operator("addon_set_sync.copy_catalog_code", text="Copy Code",
                     icon='COPYDOWN').item = key


class ADDON_SET_SYNC_OT_refresh_catalog(Operator):
    bl_idname = "addon_set_sync.refresh_catalog"
    bl_label = "Refresh Catalog"
    bl_options = {'INTERNAL'}

    def execute(self, _context):
        if bpy.app.timers.is_registered(_tick):
            bpy.app.timers.unregister(_tick)
        ensure_timer()
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_install_catalog_item(Operator):
    """Open Blender's installer with the selected package"""
    bl_idname = "addon_set_sync.install_catalog_item"
    bl_label = "Install from Catalog"
    bl_options = {'INTERNAL'}

    item: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, _context):
        entry = _ready(self, self.item)
        if entry is None:
            return {'CANCELLED'}
        bpy.ops.extensions.package_install_files(
            'INVOKE_DEFAULT', filepath=str(entry.archive), enable_on_install=False, overwrite=False)
        return {'FINISHED'}


def _ready(operator, key):
    row = _rows.get(key)
    if row is not None and row[0].ready:
        return row[0]
    operator.report({'ERROR'}, "The package is not available yet")
    return None


def _review(operator, key):
    entry = _ready(operator, key)
    if entry is None:
        return None
    try:
        baseline, changed, patch, code = catalog.review(entry, _sources.get(entry.key))
    except (OSError, ValueError, BadZipFile) as error:
        operator.report({'ERROR'}, f"Could not read the update: {error}")
        return None
    return entry, baseline, changed, patch, code


class ADDON_SET_SYNC_OT_view_catalog_update(Operator):
    """Open a text file showing the changed code"""
    bl_idname = "addon_set_sync.view_catalog_update"
    bl_label = "View Update Code"
    bl_options = {'INTERNAL'}

    item: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, _context):
        result = _review(self, self.item)
        if result is None:
            return {'CANCELLED'}
        entry, baseline, changed, patch, _code = result
        try:
            with tempfile.NamedTemporaryFile(
                    mode="w", prefix="blender-addon-update-", suffix=".txt",
                    encoding="utf-8", delete=False) as output:
                output.write(f"{entry.name}\n{baseline}\n{len(changed)} changed text file(s)\n\n")
                output.write(patch or "No supported text changes. Binary assets may have changed.\n")
            bpy.ops.wm.path_open(filepath=output.name)
        except (OSError, RuntimeError) as error:
            self.report({'ERROR'}, f"Could not open the update: {error}")
            return {'CANCELLED'}
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_copy_catalog_update(Operator):
    """Copy the unified diff for the code changes"""
    bl_idname = "addon_set_sync.copy_catalog_update"
    bl_label = "Copy Update Diff"
    bl_options = {'INTERNAL'}

    item: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        result = _review(self, self.item)
        if result is None:
            return {'CANCELLED'}
        _entry, _baseline, changed, patch, _code = result
        if not patch:
            self.report({'INFO'}, "No text changes to copy")
            return {'CANCELLED'}
        context.window_manager.clipboard = patch
        self.report({'INFO'}, f"Copied changes in {len(changed)} file(s)")
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_copy_catalog_code(Operator):
    """Copy updated text files with their paths"""
    bl_idname = "addon_set_sync.copy_catalog_code"
    bl_label = "Copy Changed Files"
    bl_options = {'INTERNAL'}

    item: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        result = _review(self, self.item)
        if result is None:
            return {'CANCELLED'}
        _entry, _baseline, _changed, _patch, code = result
        if not code:
            self.report({'INFO'}, "No new text to copy")
            return {'CANCELLED'}
        if len(code) == 1:
            context.window_manager.clipboard = next(iter(code.values()))
        else:
            context.window_manager.clipboard = "\n\n".join(
                f"--- {path} ---\n{content}" for path, content in code.items())
        self.report({'INFO'}, f"Copied {len(code)} updated file(s)")
        return {'FINISHED'}


classes = (
    ADDON_SET_SYNC_OT_refresh_catalog,
    ADDON_SET_SYNC_OT_install_catalog_item,
    ADDON_SET_SYNC_OT_view_catalog_update,
    ADDON_SET_SYNC_OT_copy_catalog_update,
    ADDON_SET_SYNC_OT_copy_catalog_code,
)
