# SPDX-License-Identifier: GPL-3.0-or-later
"""Read the local Tailscale peer list without blocking Blender or probing peers."""
import json
from pathlib import Path
import subprocess
import tempfile
import time

import bpy
from bpy.props import BoolProperty, StringProperty

from . import common, mydrive, peer

_devices = {}
_self_ip = ""
_message = ""
_process = _output = None
_deadline = 0


def computers(status, aliases=None):
    result = {}
    own = status.get("Self") or {}
    for device in (status.get("Peer") or {}).values():
        system = device.get("OS") or ""
        if system.lower() in {"android", "ios", "ipados", "tvos"}:
            continue
        for ip in device.get("TailscaleIPs") or []:
            try:
                peer.address(ip)
            except ValueError:
                continue
            if ip in (own.get("TailscaleIPs") or []):
                continue
            name = (device.get("DNSName") or "").split(".")[0] or device.get("HostName") or ip
            if name == "device-of-shared-to-user":
                name = (aliases or {}).get(ip) or f"Shared device {ip}"
                system = "Shared"
            state = "Active" if device.get("Active") else "Online" if device.get("Online") else "Offline"
            result[ip] = (name, system, state)
            break
    return dict(sorted(result.items(), key=lambda pair: (pair[1][2] == "Offline", pair[1][0].casefold())))


def close_scan():
    global _process, _output
    if _process and _process.poll() is None:
        _process.kill()
        _process.wait()
    if _output:
        _output.close()
    _process = _output = None


def stop():
    global _devices, _message
    if bpy.app.timers.is_registered(scan):
        bpy.app.timers.unregister(scan)
    close_scan()
    _devices, _message = {}, ""


def refresh():
    if _process:
        return
    if bpy.app.timers.is_registered(scan):
        bpy.app.timers.unregister(scan)
    bpy.app.timers.register(scan, first_interval=0.05, persistent=True)


def scan():
    global _process, _output, _deadline, _devices, _message, _self_ip
    prefs = mydrive._prefs()
    if not prefs or not (prefs.ts_client or prefs.ts_host):
        close_scan()
        return None
    if not getattr(bpy.app, "online_access", common.online_ok(bpy.context)):
        close_scan()
        _devices, _message = {}, "Allow Online Access to find computers"
        return 3.0
    try:
        if _process is None:
            _output = tempfile.TemporaryFile()
            _process = subprocess.Popen([peer.cli_path(), "status", "--json"],
                                        stdout=_output, **peer.cli_options())
            _deadline = time.monotonic() + 8
            _message = "Finding computers..."
            mydrive._redraw()
            return 0.2
        if _process.poll() is None:
            if time.monotonic() < _deadline:
                return 0.2
            raise ValueError("Tailscale did not respond")
        if _process.returncode:
            raise ValueError("Check that Tailscale is connected")
        _output.seek(0)
        path = Path(bpy.utils.user_resource("CONFIG")) / "addon_set_sync_names.json"
        aliases = json.loads(path.read_bytes()) if path.is_file() else {}
        status = json.load(_output)
        _devices = computers(status, aliases)
        own = status.get("Self") or {}
        _self_ip = ""
        for ip in own.get("TailscaleIPs", []):
            try:
                _self_ip = peer.address(ip)
            except ValueError:
                continue
            break
        _message = "" if _devices else "No other computers found"
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        _devices, _message = {}, f"Discovery unavailable: {exc}"
    close_scan()
    mydrive._redraw()
    return 30.0


class ADDON_SET_SYNC_OT_computer(bpy.types.Operator):
    bl_idname = "addon_set_sync.computer"
    bl_label = "Choose Tailscale Computer"
    target: StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    ip: StringProperty(name="Tailscale IPv4", options={'SKIP_SAVE'})
    manual: BoolProperty(options={'SKIP_SAVE', 'HIDDEN'})

    def invoke(self, context, event):
        if self.manual:
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)

    def execute(self, context):
        if self.target == "refresh":
            refresh()
            return {'FINISHED'}
        if self.target not in {"ts_ip", "ts_dial", "invite_client"}:
            return {'CANCELLED'}
        ip = self.ip.strip()
        try:
            if ip:
                peer.address(ip)
        except ValueError:
            self.report({'ERROR'}, "Enter a Tailscale IPv4 address")
            return {'CANCELLED'}
        if self.target == "invite_client":
            return bpy.ops.addon_set_sync.peer(action="invite_client", token=ip)
        prefs = mydrive._prefs()
        if prefs is None:
            return {'CANCELLED'}
        setattr(prefs, self.target, ip)
        if self.target == "ts_ip" and ip and prefs.ts_client:
            bpy.ops.addon_set_sync.peer(action="try_preapproval")
        return {'FINISHED'}


def choices(layout, field):
    prefs = mydrive._prefs()
    if prefs is None:
        return
    current = getattr(prefs, field, "")
    if field == "invite_client":
        from . import tailscale_sync

        pairs = tailscale_sync.registry(prefs)
        existing = pairs.invitations() | pairs.clients().keys()
    else:
        existing = {entry.ip for entry in (prefs.ts_hosts if field == "ts_ip" else prefs.ts_reverse_clients)}
    layout.operator_context = 'INVOKE_DEFAULT'
    def option(label, ip, manual=False):
        op = layout.operator("addon_set_sync.computer", text=label,
                             icon='CHECKMARK' if not manual and ip == current else 'NONE')
        op.target, op.ip, op.manual = field, ip, manual
    if field != "invite_client":
        option("None", "")
        layout.separator()
    for ip, (name, system, state) in _devices.items():
        if ip in existing:
            continue
        option(f"{name}  ·  {system}  ·  {state}  ·  {ip}", ip)
    layout.separator()
    option("Enter IP manually...", current, True)
    if field == "invite_client":
        op = layout.operator("addon_set_sync.computer", text="Refresh computer list", icon='FILE_REFRESH')
        op.target = "refresh"


class ADDON_SET_SYNC_MT_hosts(bpy.types.Menu):
    bl_label = "Host Computer"

    def draw(self, context):
        choices(self.layout, "ts_ip")


class ADDON_SET_SYNC_MT_clients(bpy.types.Menu):
    bl_label = "Client Computer"

    def draw(self, context):
        choices(self.layout, "ts_dial")


class ADDON_SET_SYNC_MT_invite_clients(bpy.types.Menu):
    bl_label = "Preapprove a Client"

    def draw(self, context):
        choices(self.layout, "invite_client")


def draw_status(box):
    if _message:
        box.label(text=_message)


def picker(box, prefs, field, label=None):
    host = field == "ts_ip"
    row = box.row(align=True)
    row.alignment = 'LEFT'
    row.label(text=label or ("Host computer" if host else "Connect to Client (optional)"))
    ip = getattr(prefs, field)
    label = ip or ("Choose computer..." if host else "None")
    if ip in _devices:
        name, _, state = _devices[ip]
        label = f"{name} ({state})"
    row.menu("ADDON_SET_SYNC_MT_hosts" if host else "ADDON_SET_SYNC_MT_clients", text=label)
    row.operator("addon_set_sync.computer", text="", icon='FILE_REFRESH').target = "refresh"


classes = (ADDON_SET_SYNC_OT_computer, ADDON_SET_SYNC_MT_hosts, ADDON_SET_SYNC_MT_clients,
           ADDON_SET_SYNC_MT_invite_clients)

