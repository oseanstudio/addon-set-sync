# SPDX-License-Identifier: GPL-3.0-or-later
#
# Addon Set Sync - carry your enabled add-ons/extensions to another computer.
#
# On the source machine:  Preferences > Add-ons > Addon Set Sync > Export.
# The .zip it writes is itself an installable extension that contains this
# tool plus your whole enabled add-on set.  On the target machine just drag
# it into Blender's Preferences (or "Install from Disk"); after installing,
# the set applies itself automatically (or use the "Apply" button).

bl_info = {
    "name": "Addon Set Sync",
    "author": "Asset Library XOX",
    "version": (1, 2, 4),
    "blender": (4, 2, 0),
    "location": "Preferences > Add-ons > Addon Set Sync",
    "description": "Export enabled add-ons/extensions to a portable installer "
                   "and restore them on another computer in one click",
    "category": "System",
}
VERSION = bl_info["version"]

import os
import traceback
from datetime import date

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, StringProperty
from bpy.types import AddonPreferences, Operator

from . import common, exporter, importer, tailscale_sync




def _prefs():
    try:
        return bpy.context.preferences.addons[__package__].preferences
    except Exception:
        return None


def _downloads_folder():
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                folder, _ = winreg.QueryValueEx(
                    key, "{374DE290-123F-4565-9164-39C4925E467B}")
            if isinstance(folder, str) and folder:
                return os.path.expandvars(folder)
        except OSError:
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


def _absolute_path(path):
    return os.path.abspath(bpy.path.abspath(
        os.path.expanduser(os.path.expandvars(path))))


def _export_folder(prefs):
    folder = prefs.export_directory if prefs is not None else ""
    return _absolute_path(folder if folder.strip() else _downloads_folder())


def _default_export_path(prefs):
    return os.path.join(_export_folder(prefs),
                        "blender_addon_set_%s.zip" % date.today().isoformat())


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

class ADDON_SET_SYNC_OT_browse_export_folder(Operator):
    """Choose a folder for exports"""
    bl_idname = "addon_set_sync.browse_export_folder"
    bl_label = "Choose Folder"
    bl_options = {'INTERNAL'}

    directory: StringProperty(subtype='DIR_PATH', options={'SKIP_SAVE'})
    filter_folder: BoolProperty(default=True, options={'HIDDEN'})
    def invoke(self, context, _event):
        prefs = _prefs()
        folder = prefs.export_directory if prefs is not None else ""
        self.directory = os.path.join(
            _absolute_path(folder if folder.strip() else _downloads_folder()), "")
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, _context):
        prefs = _prefs()
        if prefs is None or not self.directory:
            return {'CANCELLED'}
        folder = _absolute_path(self.directory)
        if not os.path.isdir(folder):
            self.report({'ERROR'}, "Choose an existing folder")
            return {'CANCELLED'}
        prefs.export_directory = folder
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_export_set(Operator):
    """Save every enabled add-on and extension into a portable .zip that can be installed on another computer. Official extensions are re-downloaded there; anything not available on a repository is bundled inside the file"""
    bl_idname = "addon_set_sync.export_set"
    bl_label = "Export Enabled Add-ons"
    bl_options = {'REGISTER'}

    filename_ext = ".zip"
    filepath: StringProperty(subtype='FILE_PATH')

    filter_glob: StringProperty(default="*.zip", options={'HIDDEN'})
    check_existing: BoolProperty(default=True, options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, _event):
        if not self.filepath:
            self.filepath = _default_export_path(_prefs())
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        prefs = _prefs()
        if self.filepath:
            self.filepath = _absolute_path(self.filepath)
        else:
            self.filepath = _default_export_path(prefs)
        if not self.filepath.lower().endswith(".zip"):
            self.filepath += ".zip"
        include_prefs = prefs.include_prefs if prefs is not None else True
        try:
            summary = exporter.export_zip(context, self.filepath,
                                          include_prefs=include_prefs)
        except Exception as ex:
            traceback.print_exc()
            self.report({'ERROR'}, "Export failed: %s" % ex)
            return {'CANCELLED'}

        if prefs is not None:
            prefs.export_directory = os.path.dirname(summary["path"])
        counts = summary["counts"]
        parts = []
        label_map = [
            ("remote", "from repositories"),
            ("local_ext", "bundled disk extensions"),
            ("legacy", "bundled add-ons"),
            ("builtin", "bundled with Blender"),
            ("builtin_ext", "bundled with Blender"),
        ]
        for key, label in label_map:
            if counts.get(key):
                parts.append("%d %s" % (counts[key], label))
        for w in summary["warnings"]:
            self.report({'WARNING'}, w)
        self.report(
            {'INFO'},
            "Exported %s (%.1f MB) -> %s"
            % (", ".join(parts) or "no add-ons",
               summary["size_mb"], summary["path"]))
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_import_set(Operator):
    """Install and enable an add-on set previously exported with Addon Set Sync"""
    bl_idname = "addon_set_sync.import_set"
    bl_label = "Import / Apply Addon Set"
    bl_options = {'REGISTER'}

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.zip", options={'HIDDEN'})

    confirm_online: BoolProperty(default=False)

    def invoke(self, context, _event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def draw(self, _context):
        self.layout.label(
            text="Some add-ons in this set come from online repositories")
        self.layout.label(
            text="(e.g. extensions.blender.org) and must be downloaded.")
        self.layout.label(text="Enable online access to continue?")

    def execute(self, context):
        try:
            manifest, data_root, temp_dir = importer.load_set(self.filepath)
        except Exception as ex:
            self.report({'ERROR'}, str(ex))
            return {'CANCELLED'}

        if (importer.needs_online_access(manifest)
                and common.has_online_gate()
                and not common.online_ok(context)):
            if not self.confirm_online:
                self.confirm_online = True
                return context.window_manager.invoke_props_dialog(self, width=420)
            common.set_online(context, True)
            self.report({'INFO'}, "Online access enabled")

        importer.launch_apply(manifest, data_root, cleanup_paths=(temp_dir,))
        self.report({'INFO'},
                    "Applying %d add-ons..." % len(manifest.get("addons", [])))
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_apply_carried(Operator):
    """Apply the add-on set carried by this installed copy of Addon Set Sync"""
    bl_idname = "addon_set_sync.apply_carried"
    bl_label = "Apply Addon Set Now"
    bl_options = {'REGISTER'}

    confirm_online: BoolProperty(default=False)

    @classmethod
    def poll(cls, _context):
        return os.path.isfile(common.carried_manifest_path())

    def draw(self, _context):
        self.layout.label(
            text="Some add-ons in this set come from online repositories")
        self.layout.label(
            text="(e.g. extensions.blender.org) and must be downloaded.")
        self.layout.label(text="Enable online access to continue?")

    def execute(self, context):
        manifest, data_root = importer.load_carried()
        if manifest is None:
            self.report({'ERROR'}, "No addon set carried by this installation")
            return {'CANCELLED'}
        if (importer.needs_online_access(manifest)
                and common.has_online_gate()
                and not common.online_ok(context)):
            if not self.confirm_online:
                self.confirm_online = True
                return context.window_manager.invoke_props_dialog(self, width=420)
            common.set_online(context, True)
            self.report({'INFO'}, "Online access enabled")
        importer.launch_apply(manifest, data_root)
        self.report({'INFO'},
                    "Applying %d add-ons..." % len(manifest.get("addons", [])))
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_copy_list(Operator):
    """Copy a text list of all enabled add-ons and where each comes from"""
    bl_idname = "addon_set_sync.copy_list"
    bl_label = "Copy Enabled Add-on List"
    bl_options = {'REGISTER'}

    def execute(self, context):
        try:
            text = exporter.summarize_enabled(context)
        except Exception as ex:
            traceback.print_exc()
            self.report({'ERROR'}, "Failed: %s" % ex)
            return {'CANCELLED'}
        context.window_manager.clipboard = text
        self.report({'INFO'}, "Copied %d lines to clipboard" % len(text.splitlines()))
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Preferences UI
# ---------------------------------------------------------------------------

class ADDON_SET_SYNC_addon_preferences(AddonPreferences):
    bl_idname = __package__

    export_directory: StringProperty(
        name="Export Folder",
        description="Folder for new addon set exports",
        default=_downloads_folder())
    include_prefs: BoolProperty(
        name="Include add-on preferences",
        description="Also save simple settings (numbers, strings, toggles) of "
                    "each exported add-on and restore them on the other "
                    "computer. May include API keys stored in preferences",
        default=True)
    auto_apply_on_install: BoolProperty(
        name="Auto-apply the set after installing an export",
        description="When an exported file is installed on a computer, "
                    "automatically install/enable everything in the set",
        default=True)
    ts_host: BoolProperty(name="Host", default=False, update=tailscale_sync.changed)
    ts_enabled_only: BoolProperty(name="Only sync enabled add-ons", default=False,
                                  description="Share only add-ons enabled on this Host, within each Client's selection",
                                  update=tailscale_sync.changed)
    ts_client: BoolProperty(name="Client", default=False, update=tailscale_sync.changed)
    ts_background: BoolProperty(name="Sync while Blender is closed", default=True,
                                update=tailscale_sync.changed)
    ts_host_key: StringProperty(name="Host key", subtype='PASSWORD')
    ts_ip: StringProperty(name="Host Tailscale IPv4")
    ts_key: StringProperty(name="Legacy Pairing Key", subtype='PASSWORD', options={'HIDDEN'})
    ts_paired_ip: StringProperty(options={'HIDDEN'})
    ts_hosts: CollectionProperty(type=tailscale_sync.ADDON_SET_SYNC_connection, options={'HIDDEN'})
    ts_reverse_clients: CollectionProperty(type=tailscale_sync.ADDON_SET_SYNC_connection, options={'HIDDEN'})
    ts_connections_migrated: BoolProperty(options={'HIDDEN'})
    ts_view_host: StringProperty(options={'SKIP_SAVE'})
    ts_advanced: BoolProperty(options={'SKIP_SAVE'})
    ts_manual_key: StringProperty(name="Host pairing key", subtype='PASSWORD', options={'SKIP_SAVE'})
    ts_manual: BoolProperty(
        name="Pair using a key instead",
        description="Copy the pairing key from the Host and paste it on the Client instead of requesting approval",
        default=False)
    ts_dial: StringProperty(name="Connect to Client IP", description="Optional Tailscale IPv4 for a Client that cannot reach this Host")
    ts_listen: BoolProperty(
        name="Have the Host start the connection",
        description="Applies to the next Host you add. Use when this Client can’t start the connection but the Host can. Add-ons still sync from Host to Client",
        default=False)
    ts_auto: BoolProperty(name="Auto-install new add-ons and updates", default=True, update=tailscale_sync.changed)
    ts_auto_enable: BoolProperty(
        name="Enable newly installed add-ons",
        description="Turn on new add-ons received from a paired Host. Updates keep your enabled state unless you match the Host",
        default=True)
    ts_receive_popups: BoolProperty(
        name="Show a popup when add-ons arrive",
        description="Show what finished installing or updating from a Host while Blender is open",
        default=True)
    ts_remove: BoolProperty(
        name="Remove synced add-ons when the Host removes them",
        description="Only removes unchanged copies that Addon Set Sync installed on this computer",
        default=False, update=tailscale_sync.changed)
    ts_state: BoolProperty(
        name="Match which add-ons are turned on or off",
        description="Share your on/off choices as a Host and follow your Host's choices as a Client",
        default=False, update=tailscale_sync.changed)
    ts_settings: BoolProperty(
        name="Sync add-on settings",
        description="Sync supported settings for enabled add-ons, such as numbers and checkboxes",
        default=False, update=tailscale_sync.changed)
    ts_show_history: BoolProperty(options={'SKIP_SAVE'})
    ts_show_settings: BoolProperty(options={'SKIP_SAVE'})
    auto_update_release: BoolProperty(
        name="Update Addon Set Sync from GitHub",
        description="Automatically install published releases when Blender is closed",
        default=True, update=tailscale_sync.configure_release_updates)
    ts_show_received: BoolProperty(options={'SKIP_SAVE'})
    ts_received_search: StringProperty(name="Search add-ons", options={'SKIP_SAVE'})
    prefs_page: EnumProperty(
        items=(
            ('COMPUTERS', "Computers", "Pair computers and sync add-ons over Tailscale"),
            ('BACKUP', "Import / Export", "Save or restore a portable add-on set"),
        ),
        default='COMPUTERS', options={'SKIP_SAVE'})
    ts_history_run: StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    ts_report_run: StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    ts_inventory_search: StringProperty(name="Search add-ons", options={'SKIP_SAVE'})
    last_report: StringProperty(default="")

    def draw(self, context):
        self.layout.row(align=True).prop(self, "prefs_page", expand=True)
        if self.prefs_page == 'COMPUTERS':
            tailscale_sync.draw(self.layout, self)
        else:
            self.draw_import_export(self.layout)

    def draw_import_export(self, layout):
        box = layout.box()
        row = box.row(align=True)
        row.operator(ADDON_SET_SYNC_OT_export_set.bl_idname,
                     text="Export Enabled Add-ons...", icon='EXPORT')
        row.operator(ADDON_SET_SYNC_OT_copy_list.bl_idname,
                     text="", icon='COPYDOWN')
        destination = box.row(align=True)
        destination.prop(self, "export_directory")
        destination.operator(ADDON_SET_SYNC_OT_browse_export_folder.bl_idname,
                             text="Browse…", icon='FILE_FOLDER')
        box.operator(ADDON_SET_SYNC_OT_import_set.bl_idname,
                     text="Import / Apply Addon Set...", icon='IMPORT')

        carried = common.carried_manifest_path()
        if os.path.isfile(carried):
            count = importer.carried_count(carried)
            box2 = layout.box()
            box2.label(text="This install carries an add-on set (%d add-ons)"
                       % count, icon='PACKAGE')
            box2.operator(ADDON_SET_SYNC_OT_apply_carried.bl_idname,
                          text="Apply Addon Set Now", icon='CHECKMARK')

        col = layout.column(align=True)
        col.prop(self, "auto_apply_on_install")
        col.prop(self, "include_prefs")

        if self.last_report:
            box3 = layout.box()
            box3.label(text="Last report", icon='TEXT')
            lines = self.last_report.splitlines()
            for line in lines[:50]:
                box3.label(text=line)
            if len(lines) > 50:
                box3.label(text="... %d more" % (len(lines) - 50))

classes = (
    ADDON_SET_SYNC_OT_browse_export_folder,
    ADDON_SET_SYNC_OT_export_set,
    ADDON_SET_SYNC_OT_import_set,
    ADDON_SET_SYNC_OT_apply_carried,
    ADDON_SET_SYNC_OT_copy_list,
    *tailscale_sync.classes,
    ADDON_SET_SYNC_addon_preferences,
)


def _auto_apply_tick():
    """One-shot timer right after registration: if this package carries an
    addon set (i.e. it was installed from an export zip), apply it."""
    try:
        if bpy.app.background:
            return None
        if not os.path.isfile(common.carried_manifest_path()):
            return None
        prefs = _prefs()
        if prefs is not None and not prefs.auto_apply_on_install:
            return None
        if bpy.ops.addon_set_sync.apply_carried.poll():
            bpy.ops.addon_set_sync.apply_carried('EXEC_DEFAULT')
    except Exception:
        traceback.print_exc()
    return None


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    try:
        bpy.app.timers.register(_auto_apply_tick, first_interval=1.0)
    except Exception:
        pass
    if not bpy.app.background:
        tailscale_sync.start()
        bpy.app.timers.register(_start_release_updates, first_interval=2.0)


def _start_release_updates():
    prefs = _prefs()
    if prefs is not None:
        tailscale_sync.configure_release_updates(prefs, bpy.context)
    return None


def unregister():
    tailscale_sync.devices.stop()
    tailscale_sync.stop()
    tailscale_sync.stop_release_check()
    tailscale_sync.release_background()
    try:
        if bpy.app.timers.is_registered(_auto_apply_tick):
            bpy.app.timers.unregister(_auto_apply_tick)
        if bpy.app.timers.is_registered(_start_release_updates):
            bpy.app.timers.unregister(_start_release_updates)
    except Exception:
        pass
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
