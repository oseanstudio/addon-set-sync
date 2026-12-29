# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

import bpy
from bpy.props import StringProperty
from bpy.types import Operator

from . import VERSION
from . import background, catalog, common, devices, history, install, live_update, mydrive, peer, updater

_process = _run = None
_busy = False
_next = 0
_manual = ""
_status = ""
_warnings = []
_last = ""
_pairing = _saving = False
_incoming = {}
_host_seen = _started = 0
_clients = {}
_share_client = ""
_report_client = ""
_report_view = ""
_share_addons = {}
_leaving = False
_foreground = _sync_lock = None
_release_check = None
_release_notice = None
_secret = re.compile(r"password|secret|token|auth|key|credential|login|cookie|session", re.I)


def config_dir():
    return Path(bpy.utils.user_resource("CONFIG", path="addon_set_sync_peer", create=True))


def root_for(kind, source=None):
    if kind == "legacy":
        return Path(common.user_legacy_addons_dir())
    repo = common.find_repo(bpy.context, module_for(source).split(".")[1] if source else "user_default")
    if not repo or getattr(repo, "source", "USER") == "SYSTEM" or common.repo_is_remote(repo):
        raise ValueError("Add-on is managed by its Blender repository")
    return Path(common.repo_directory(repo))


def module_for(source):
    if source.kind == "legacy":
        return source.id
    for repo in common.repos():
        if catalog._filesystem_path(common.repo_directory(repo)) == source.path.parent:
            return f"bl_ext.{repo.module}.{source.id}"
    raise ValueError("Unknown extension repository")


def enabled_filter(prefs):
    if prefs.ts_host and prefs.ts_enabled_only:
        return dict(enabled_modules=sorted(common.enabled_modules()),
                    module_repos={repo.module: common.repo_directory(repo) for repo in common.repos()})
    return dict(enabled_modules=None)


def enabled_addon_keys():
    keys = set()
    for module in common.enabled_modules():
        if module.startswith("bl_ext."):
            kind, ident = "extension", module.rsplit(".", 1)[-1]
        else:
            kind, ident = "legacy", module
        keys.add(catalog._id(f"{kind}:{ident}"))
    return keys


def settings(module, incoming=None):
    addon = bpy.context.preferences.addons.get(module)
    prefs = addon.preferences if addon else None
    result = {}
    if prefs:
        for prop in prefs.bl_rna.properties:
            name = prop.identifier
            if (prop.type not in {"BOOLEAN", "INT", "FLOAT", "ENUM"} or prop.is_readonly
                    or prop.is_skip_save or _secret.search(name)):
                continue
            value = getattr(prefs, name, None)
            if type(value) in (bool, int, float, str):
                result[name] = value
                if incoming is not None and name in incoming and incoming[name] != value:
                    setattr(prefs, name, incoming[name])
    return result


def stop():
    global _host_seen, _started, _leaving
    _host_seen = _started = 0
    _leaving = False
    global _process, _run, _busy, _manual, _next
    global _pairing, _incoming
    _pairing, _incoming = False, {}
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
    if _process:
        _process.stdin.close()
        if _process.poll() is None:
            _process.terminate()
        _process.wait(timeout=3)
        _process = None
    if _run:
        shutil.rmtree(_run, ignore_errors=True)
    _run, _busy, _manual, _next = None, False, "", 0


def release_background():
    global _foreground, _sync_lock
    for handle in (_sync_lock, _foreground):
        if handle:
            handle.close()
    _sync_lock = _foreground = None


def claim_background():
    global _foreground, _sync_lock
    root = config_dir()
    if not (root / "background.json").is_file():
        return True
    if _foreground is None:
        _foreground = background.acquire(root / "foreground.lock")
    if _foreground and _sync_lock is None:
        _sync_lock = background.acquire(root / "sync.lock")
    return _sync_lock is not None


def install_roots():
    targets = {"legacy": common.user_legacy_addons_dir(create=False)}
    try:
        targets["extension"] = str(root_for("extension"))
    except ValueError:
        pass
    writable = list(targets.values())
    writable.extend(common.repo_directory(repo) for repo in common.repos()
                    if not common.repo_is_remote(repo) and getattr(repo, "source", "USER") != "SYSTEM")
    return targets, writable


def write_background(p, options=None, *, setup=False):
    path = config_dir() / "background.json"
    if not setup and not path.exists():
        return
    old = peer.read(path)
    roots = mydrive.installed_roots(bpy.context)
    targets, writable = install_roots()
    local_address = peer.local_ip() if setup else old.get("local_ip")
    data = dict(enabled=p.ts_background and getattr(bpy.app, "online_access", common.online_ok(bpy.context)),
                host=p.ts_host, client=p.ts_client, host_key=p.ts_host_key,
                local_ip=local_address,
                dial=p.ts_dial.strip(), listen=p.ts_listen, ip=p.ts_ip.strip(),
                key=p.ts_key.strip(), auto=p.ts_auto, blender=list(bpy.app.version),
                roots=[list(group) for group in roots], targets=targets,
                writable=writable, ledger=str(ledger(p)),
                options=(options if options is not None else old.get("options", {}))
                if p.ts_state or p.ts_settings else {})
    data.update(enabled_filter(p))
    if data != old:
        catalog._write_index(path, data)


def start():
    if not bpy.app.background and not bpy.app.timers.is_registered(tick):
        devices.refresh()
        bpy.app.timers.register(tick, first_interval=1.0, persistent=True)


def key_changed(prefs, context):
    if not _saving:
        prefs.ts_paired_ip = ""
        changed(prefs, context)


def save_pair(prefs, key):
    global _saving
    _saving = True
    try:
        prefs.ts_key = key
        prefs.ts_paired_ip = prefs.ts_ip.strip() if key else ""
    finally:
        _saving = False


def changed(prefs, context):
    global _status, _warnings, _last
    stop()
    if prefs.ts_paired_ip and prefs.ts_ip.strip() != prefs.ts_paired_ip:
        save_pair(prefs, "")
    _status, _warnings, _last = "", [], ""
    if prefs.ts_host and not prefs.ts_host_key:
        prefs.ts_host_key = secrets.token_hex(32)
    write_background(prefs)
    start()


def bundled_python():
    bindir = Path(sys.prefix) / "bin"
    executable = bindir / ("python.exe" if os.name == "nt" else "python%d.%d" % sys.version_info[:2])
    if not executable.is_file():
        executable = Path(sys.executable)
    if not executable.name.lower().startswith("python"):
        raise ValueError("Bundled Python not found")
    return executable


def configure_release_updates(p, _context):
    package = Path(common.self_dir())
    if not updater.supported_install(package):
        return
    root = config_dir()
    paused = root / updater.PAUSED
    if not p.auto_update_release or not getattr(bpy.app, "online_access", True):
        paused.touch()
        return
    paused.unlink(missing_ok=True)
    try:
        blender = ".".join(map(str, bpy.app.version[:3]))
        updater.start(str(bundled_python()), package, root, blender)
    except (OSError, ValueError) as error:
        print(f"Addon Set Sync update service: {error}")


def stop_release_check():
    global _release_check
    if _release_check is None:
        return
    if bpy.app.timers.is_registered(finish_release_check):
        bpy.app.timers.unregister(finish_release_check)
    process, stage = _release_check
    _release_check = None
    try:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        pass
    finally:
        stage.cleanup()


def finish_release_check():
    global _release_check, _release_notice
    process, stage = _release_check
    if process.poll() is None:
        return 0.3
    # The extension installer unregisters this add-on. Keep the completed job
    # local so unregister does not remove the ZIP while Blender is installing it.
    _release_check = None
    try:
        folder = Path(stage.name)
        status = catalog._read_index(folder / updater.STATUS)
        if process.returncode or status.get("state") not in {"current", "ready"}:
            raise ValueError(status.get("message") or "The update helper did not return a result")
        if status["state"] == "ready":
            package = Path(common.self_dir())
            version = updater.version(status["version"])
            repo_name = package.parent.name
            repo = common.find_repo(bpy.context, repo_name)
            if repo is None or Path(common.repo_directory(repo)).resolve() != package.parent.resolve():
                raise ValueError("The add-on's extension repository is unavailable")
            if version > updater.installed_version(package):
                result = bpy.ops.extensions.package_install_files(
                    'EXEC_DEFAULT', filepath=str(folder / updater.UPDATE_ZIP),
                    repo=repo_name, enable_on_install=True)
                loaded = sys.modules.get(__package__)
                if ('FINISHED' not in result or not getattr(loaded, "__addon_enabled__", False)
                        or getattr(loaded, "VERSION", VERSION) < version):
                    raise ValueError("Blender could not install and reload the update")
                loaded.tailscale_sync._release_notice = (f"Updated to Addon Set Sync {status['version']}", 'CHECKMARK')
        _release_notice = ("Addon Set Sync is up to date", 'CHECKMARK')
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Addon Set Sync update check: {error}")
        _release_notice = ("Update could not be completed. See Blender's console for details.", 'ERROR')
    finally:
        stage.cleanup()
        mydrive._redraw()
    return None


class ADDON_SET_SYNC_OT_check_updates(Operator):
    bl_idname = "addon_set_sync.check_updates"
    bl_label = "Check for Updates"
    bl_description = "Check GitHub and install an available Addon Set Sync update now"

    def execute(self, context):
        global _release_check, _release_notice
        if _release_check is not None:
            return {'FINISHED'}
        if not getattr(bpy.app, "online_access", common.online_ok(context)):
            self.report({'WARNING'}, "Allow Online Access in Blender to check for updates")
            return {'CANCELLED'}
        package = Path(common.self_dir())
        if not updater.supported_install(package):
            self.report({'WARNING'}, "Install Addon Set Sync in the User Default repository")
            return {'CANCELLED'}
        stage = None
        try:
            stage = tempfile.TemporaryDirectory(prefix="addon-set-sync-release-", ignore_cleanup_errors=True)
            blender = ".".join(map(str, bpy.app.version[:3]))
            process = subprocess.Popen(
                [str(bundled_python()), "-I", "-B", str(package / "updater.py"),
                 str(package), stage.name, blender, "--download"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=updater.CREATE_HIDDEN)
        except (OSError, ValueError) as error:
            if stage is not None:
                stage.cleanup()
            self.report({'ERROR'}, f"Could not start update check: {error}")
            return {'CANCELLED'}
        _release_check = process, stage
        _release_notice = None
        bpy.app.timers.register(finish_release_check, first_interval=0.2, persistent=True)
        mydrive._redraw()
        return {'FINISHED'}


def launch():
    global _run, _process, _started
    if not claim_background():
        raise OSError("Waiting for background sync to finish")
    _started = time.time()
    executable = bundled_python()
    _run = Path(tempfile.mkdtemp(dir=config_dir(), prefix="session-"))
    _process = subprocess.Popen([str(executable), "-I", "-B", str(Path(peer.__file__)), str(_run)],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def ledger(p):
    return config_dir() / (catalog._id(p.ts_ip.strip() + ":" + p.ts_key.strip()) + ".json")


def request(p):
    global _busy, _manual
    sources = mydrive.installed_sources(bpy.context)
    if (_share_client or _report_view == "client_missing") and p.ts_host:
        cache_share_addons(sources)
    options = {}
    enabled = common.enabled_modules()
    for key, source in sources.items():
        if p.ts_host and (p.ts_state or p.ts_settings):
            module = module_for(source)
            values = options[key] = {}
            if p.ts_state:
                values["enabled"] = module in enabled
            if p.ts_settings:
                values["prefs"] = settings(module)
    write_background(p, options)
    scope = ledger(p)
    managed = peer.read(scope) if p.ts_client else {}
    _, writable = install_roots()
    config = dict(host=p.ts_host, host_key=p.ts_host_key, client=p.ts_client, pair=_pairing,
                  dial=p.ts_dial.strip(), listen=p.ts_listen, ip=p.ts_ip.strip(), key=p.ts_key.strip(), blender=list(bpy.app.version),
                  auto=p.ts_auto, manual=_manual, run=str(_run), options=options, writable=writable,
                  previous={k: v["digest"] for k, v in managed.items()},
                  managed={k: v["digest"] for k, v in managed.items() if p.ts_remove and v["owned"]},
                  sources={k: dict(vars(s), path=str(s.path)) for k, s in sources.items()})
    if p.ts_client:
        config["report"] = history.report(config_dir(), scope.stem)
    config.update(enabled_filter(p))
    catalog._write_index(_run / "request.json", config)
    _process.stdin.write(b"go\n")
    _process.stdin.flush()
    _manual, _busy = "", True


def apply(p, result):
    global _host_seen, _leaving
    if result.get("left"):
        _leaving = False
    if result.get("connected") or result.get("paired"):
        _host_seen = time.time()
    elif p.ts_client and not result.get("left"):
        _host_seen = 0
    global _warnings, _status, _last
    global _pairing
    _pairing = False
    if result.get("paired"):
        save_pair(p, result["paired"])
        write_background(p)
        _last = "Paired. Save Blender Preferences to remember this Host."
    _warnings, _status = result["warnings"], result["status"]
    applied = history.changes()
    if not result["actions"]:
        if result.get("connected"):
            history.record(config_dir(), applied, background=False, scope=ledger(p).stem,
                           installed_sources=mydrive.installed_sources(bpy.context))
        return
    sources = mydrive.installed_sources(bpy.context)
    path = ledger(p)
    managed = peer.read(path)
    ignored = peer.ignored_addons(config_dir())
    reloaded = 0
    restart = []
    for action in result["actions"]:
        key = action["key"]
        if key in ignored:
            continue
        source = sources.get(key)
        item = action.get("item")
        record = managed.get(key, {})
        try:
            if not item:
                if not (p.ts_remove and source and record.get("owned") and record["digest"] == action["current"]):
                    continue
                if not p.ts_auto and not action.get("approved"):
                    _warnings.append(peer.addon_notice(key, source.name, "manual removal", key, "Approve removal"))
                    continue
                module = module_for(source)
                install.swap(action, source, root_for(source.kind, source), _run, bpy.app.version)
                applied["removed"].append(source.name)
                managed.pop(key)
                catalog._write_index(path, managed)
                if module in common.enabled_modules():
                    bpy.ops.preferences.addon_disable(module=module)
                continue
            module = module_for(source) if source else (
                "bl_ext.user_default." + item["id"] if item["kind"] == "extension" else item["id"])
            if action["current"] != item["digest"]:
                if not action.get("download"):
                    continue
                target = root_for(item["kind"], source)
                if source:
                    keep_enabled = not p.ts_state or item.get("enabled", True)
                    loaded, needs_restart = live_update.update(action, source, target, _run, module, keep_enabled)
                    reloaded += loaded
                    if needs_restart:
                        restart.append(item["name"])
                else:
                    install.swap(action, source, target, _run, bpy.app.version)
                applied["updated" if source else "installed"].append(item["name"])
                managed[key] = history.received_record(item, source, record)
                catalog._write_index(path, managed)
                bpy.utils.refresh_script_paths()
            elif not source:
                continue
            if p.ts_state and "enabled" in item and (module in common.enabled_modules()) != item["enabled"]:
                op = bpy.ops.preferences.addon_enable if item["enabled"] else bpy.ops.preferences.addon_disable
                if 'FINISHED' not in op(module=module):
                    raise ValueError("Could not change enabled state, restart Blender")
            if p.ts_settings and item.get("prefs"):
                settings(module, item["prefs"])
        except Exception as error:
            name = item["name"] if item else source.name if source else key[:8]
            _warnings.append(peer.addon_notice(key, name, str(error)))
    if result.get("connected"):
        installed_sources = mydrive.installed_sources(bpy.context) if any(applied.values()) else sources
        history.record(config_dir(), applied, background=False, scope=path.stem,
                       installed_sources=installed_sources)
    count = sum(map(len, applied.values()))
    if count:
        _last = f"{count} changes applied"
        if reloaded:
            _last += f" · {reloaded} reloaded"
        if restart:
            _last += f" · Restart Blender to load {', '.join(restart)}"


def poll_pair():
    global _incoming
    try:
        incoming = peer.read(_run / "pair.json")
    except FileNotFoundError:
        incoming = {}
    if incoming != _incoming:
        _incoming = incoming
        mydrive._redraw()


def registry(p):
    return peer.Pairings(config_dir(), p.ts_host_key)


def refresh_clients(p):
    global _clients
    clients = registry(p).clients() if p.ts_host_key else {}
    if clients != _clients:
        _clients = clients
        mydrive._redraw()


def tick():
    global _busy, _next, _status, _warnings
    p = mydrive._prefs()
    if p:
        refresh_clients(p)
        if not claim_background():
            _status = "Waiting for background sync to finish"
            return 1.0
        write_background(p)
    if not p or not (p.ts_host or p.ts_client):
        return None
    if p.ts_client and not p.ts_host and not (p.ts_ip.strip() or p.ts_listen):
        _status = "Choose a Host computer"
        return 1.0
    try:
        if not getattr(bpy.app, "online_access", common.online_ok(bpy.context)):
            if _process:
                stop()
                start()
                return None
            _status = "Allow Online Access in Blender to sync"
            return 2.0
        if _process and _process.poll() is not None:
            raise ValueError("Sync helper stopped")
        if p.ts_host and _run:
            poll_pair()
        if not p.ts_host and not p.ts_key and not _pairing and not _busy:
            return 1.0
        if _busy:
            result = _run / "result.json"
            if not result.exists():
                return 0.5
            data = peer.read(result)
            result.unlink()
            _busy = False
            apply(p, data)
            for archive in _run.glob("*.zip"):
                archive.unlink(missing_ok=True)
            _next = 0 if data.get("paired") or data.get("left") else time.monotonic() + 30
            mydrive._redraw()
        elif time.monotonic() >= _next:
            if not _process:
                launch()
            request(p)
            mydrive._redraw()
    except Exception as error:
        stop()
        _status, _warnings = "Retrying in 30 seconds", [str(error)]
        _next = time.monotonic() + 30
        start()
        return None
    return 0.5 if _busy else 1.0


class ADDON_SET_SYNC_OT_peer(Operator):
    bl_idname = "addon_set_sync.peer"
    bl_label = "Check Now"
    action: StringProperty(options={'SKIP_SAVE'})
    token: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        global _manual, _next, _pairing, _warnings, _last
        global _report_client, _report_view, _share_client
        prefs = mydrive._prefs()
        if self.action in {"client_history", "client_inventory", "client_missing"} and self.token in _clients:
            view = (self.token, self.action)
            _share_client = ""
            _report_client, _report_view = (self.token, "client_details") if view == (_report_client, _report_view) else view
            prefs.ts_report_run = ""
            prefs.ts_inventory_search = ""
            if _report_view == "client_missing":
                cache_share_addons(mydrive.installed_sources(context))
        elif self.action == "client_details" and self.token in _clients:
            expanded = self.token in {_report_client, _share_client}
            _share_client = ""
            _report_client, _report_view = ("", "") if expanded else (self.token, "client_details")
        elif self.action in {"history_run", "report_run"}:
            field = "ts_report_run" if self.action == "report_run" else "ts_history_run"
            setattr(prefs, field, "" if self.token == getattr(prefs, field) else self.token)
        elif self.action == "toggle_ignore":
            if not prefs.ts_client or not prefs.ts_key or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            root = config_dir()
            ignored = peer.ignored_addons(root)
            if self.token in ignored:
                ignored.pop(self.token)
            else:
                path = ledger(prefs)
                offered = peer.read(root / f"offers-{path.stem}.json")
                name = offered.get(self.token)
                if not name:
                    received = history.received_addons(
                        peer.read(path), history.load(root).get("inventory", {}), offered)
                    name = received.get(self.token, (None, None))[0]
                if not name:
                    name = next((notice.get("name") for notice in activity_warnings(prefs)
                                 if isinstance(notice, dict) and notice.get("key") == self.token), None)
                if not isinstance(name, str):
                    return {'CANCELLED'}
                ignored[self.token] = name
            catalog._write_index(root / "ignored-addons.json", ignored)
            _manual, _next = "", 0
            mydrive._redraw()
        elif self.action == "approve_change":
            if _busy or not prefs.ts_client or not prefs.ts_key or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            ignored = peer.ignored_addons(config_dir())
            if not any(isinstance(notice, dict) and notice.get("approval") == self.token
                       and notice.get("key") not in ignored for notice in activity_warnings(prefs)):
                return {'CANCELLED'}
            _manual, _next = self.token, 0
            start()
        elif self.action == "enable_received":
            if _busy or not prefs.ts_client or not prefs.ts_key or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            if self.token in enabled_addon_keys():
                return {'FINISHED'}
            try:
                if not claim_background():
                    self.report({'WARNING'}, "Waiting for background sync to finish")
                    return {'CANCELLED'}
                source = mydrive.installed_sources(context).get(self.token)
                if not source:
                    raise ValueError("This add-on is no longer installed")
                if 'FINISHED' not in bpy.ops.preferences.addon_enable(module=module_for(source)):
                    raise ValueError("Blender could not enable this add-on")
            except (OSError, RuntimeError, ValueError) as error:
                self.report({'ERROR'}, str(error))
                return {'CANCELLED'}
            mydrive._redraw()
        elif self.action in {"approve", "decline"}:
            if not prefs.ts_host or not _run or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            poll_pair()
            if _incoming.get("token") != self.token:
                self.report({'WARNING'}, "Pairing request expired")
                return {'CANCELLED'}
            reply = _run / (self.token + ".reply")
            if reply.exists():
                return {'CANCELLED'}
            catalog._write_index(reply, {"approve": self.action == "approve"})
            self.report({'INFO'}, "Pairing approved" if self.action == "approve" else "Pairing declined")
        elif self.action == "pair":
            if _busy or not prefs.ts_client or not prefs.ts_ip.strip():
                return {'CANCELLED'}
            _pairing, _next, _warnings, _last = True, 0, [], ""
            start()
        elif self.action == "cancel_pair":
            changed(prefs, context)
        elif self.action == "forget":
            save_pair(prefs, "")
            changed(prefs, context)
        elif self.action == "copy":
            context.window_manager.clipboard = prefs.ts_host_key
            self.report({'INFO'}, "Host pairing key copied")
        elif self.action == "rotate":
            prefs.ts_host_key = secrets.token_hex(32)
            changed(prefs, context)
        elif not _busy:
            _manual, _next = self.action, 0
            start()
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_unpair(Operator):
    bl_idname = "addon_set_sync.unpair"
    bl_label = "Unpair Computer"
    bl_description = "Stop syncing with this computer and keep installed add-ons"
    ip: StringProperty(options={'SKIP_SAVE'})
    side: StringProperty(options={'SKIP_SAVE'})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        global _busy, _leaving, _host_seen, _status, _last, _warnings
        p = mydrive._prefs()
        if self.side == "client" and p.ts_host_key and self.ip in registry(p).clients():
            registry(p).revoke(self.ip)
            if p.ts_dial.strip() == self.ip:
                p.ts_dial = ""
            refresh_clients(p)
            self.report({'INFO'}, "Client access revoked")
        elif self.side == "host" and p.ts_key and self.ip == p.ts_ip.strip():
            # Clear locally even if the Host is offline. Never apply an in-flight result.
            if _busy or _pairing:
                stop()
                start()
            notify = (p.ts_client and (self.ip or p.ts_listen)
                      and getattr(bpy.app, "online_access", common.online_ok(context)))
            config = dict(leave=True, ip=self.ip, key=p.ts_key.strip(), listen=p.ts_listen)
            save_pair(p, "")
            write_background(p)
            _host_seen, _warnings = 0, []
            _last = "Unpaired locally. Save Blender Preferences."
            _status = ""
            if notify:
                try:
                    if not _process:
                        launch()
                    catalog._write_index(_run / "request.json", config)
                    _process.stdin.write(b"go\n")
                    _process.stdin.flush()
                    _busy = _leaving = True
                    start()
                except OSError:
                    stop()
                    start()
                    notify = False
            if not notify:
                self.report({'INFO'}, "Unpaired locally. Remove this Client on the Host if still listed.")
        else:
            return {'CANCELLED'}
        return {'FINISHED'}


def cache_share_addons(sources):
    global _share_addons
    _share_addons = {key: source.name for key, source in sources.items()
                     if source.id.isidentifier() and source.id.casefold() != "addon_set_sync"}


class ADDON_SET_SYNC_OT_share_addons(Operator):
    bl_idname = "addon_set_sync.share_addons"
    bl_label = "Choose Add-ons to Sync"
    ip: StringProperty(options={'SKIP_SAVE'})
    action: StringProperty(options={'SKIP_SAVE'})
    addon: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        global _share_client, _report_client, _report_view
        prefs = mydrive._prefs()
        pairs = registry(prefs)
        if self.ip not in pairs.clients():
            return {'CANCELLED'}
        if self.action == "open":
            _share_client = "" if _share_client == self.ip else self.ip
            _report_client, _report_view = self.ip, "client_details"
            if _share_client:
                cache_share_addons(mydrive.installed_sources(context))
        elif self.action == "all":
            pairs.set_selection(self.ip, None)
        elif self.action == "none":
            pairs.set_selection(self.ip, set())
        elif self.action == "toggle" and self.addon in _share_addons:
            selected = pairs.selection(self.ip)
            if selected is None:
                selected = set(_share_addons)
            selected.symmetric_difference_update({self.addon})
            pairs.set_selection(self.ip, selected)
        else:
            return {'CANCELLED'}
        mydrive._redraw()
        return {'FINISHED'}


classes = (ADDON_SET_SYNC_OT_peer, ADDON_SET_SYNC_OT_unpair,
           ADDON_SET_SYNC_OT_share_addons, ADDON_SET_SYNC_OT_check_updates, *devices.classes)


def connection_status(enabled, seen):
    if not enabled:
        return "Paused"
    if 0 < seen <= time.time() + 5 and 0 <= time.time() - seen <= 90:
        return "Connected"
    return "Disconnected"


def client_last_seen(p):
    """Return a recent authenticated upstream contact from either Blender or its service."""
    now = time.time()
    if 0 < _host_seen <= now + 5 and 0 <= now - _host_seen <= 90:
        return _host_seen
    scope = ledger(p).stem if p.ts_key else ""
    if scope:
        old = history.load(config_dir())
        stamp = old.get("last_sync", 0) if old.get("scope") == scope else 0
        if type(stamp) in (int, float) and 0 < stamp <= now + 5 and now - stamp <= 90:
            return stamp
    try:
        config = peer.read(config_dir() / "background.json")
        status = peer.read(config_dir() / "background-status.json")
        stamp = status.get("checked", 0)
        if (config.get("enabled") and config.get("client")
                and config.get("ip", "").strip() == p.ts_ip.strip()
                and status.get("scope") == scope
                and status.get("connected") and type(stamp) in (int, float)
                and 0 < stamp <= now + 5 and now - stamp <= 90):
            return stamp
    except (OSError, ValueError, TypeError):
        pass
    return 0


def draw_pairings(box, p):
    if not (p.ts_host or p.ts_client):
        return
    entries = []
    if p.ts_key:
        entries.append(("host", p.ts_ip.strip(), p.ts_client, client_last_seen(p)))
    entries.extend(("client", ip, p.ts_host, seen) for ip, seen in sorted(_clients.items()))
    if not entries:
        box.label(text="No paired computers yet", icon='INFO')
        return
    box.label(text="Paired computers")
    for side, ip, enabled, seen in entries:
        name = devices._devices.get(ip, ("",))[0]
        label = f"{name} ({ip})" if name else ip or "Incoming Host"
        row = box.row(align=True)
        row.label(text=f"{side.title()}: {label}", icon='NETWORK_DRIVE')
        row.label(text=connection_status(enabled, seen))
        op = row.operator("addon_set_sync.unpair", text="Unpair")
        op.side, op.ip = side, ip
        if side == "client":
            expanded = ip in {_report_client, _share_client}
            row = box.row(align=True)
            row.alignment = 'LEFT'
            op = row.operator("addon_set_sync.peer", text="Manage Client",
                              icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT')
            op.action, op.token = "client_details", ip
            if expanded:
                actions = box.row(align=True)
                for action, text, icon in (("open", "Add-ons", 'CHECKBOX_HLT'),
                                           ("client_history", "History", 'TIME'),
                                           ("client_inventory", "Installed", 'PACKAGE'),
                                           ("client_missing", "Compare", 'SORTSIZE')):
                    op = actions.operator("addon_set_sync.share_addons" if action == "open"
                                          else "addon_set_sync.peer", text=text, icon=icon)
                    if action == "open":
                        op.ip, op.action = ip, action
                    else:
                        op.action, op.token = action, ip
        if side == "client" and _share_client == ip:
            if seen:
                box.label(text=f"Last Client contact  {format_time(seen)}", icon='TIME')
            draw_shared_addons(box, p, ip)
        if side == "client" and _report_client == ip and _report_view in {
                "client_history", "client_inventory", "client_missing"}:
            report = registry(p).report(ip) or {}
            details = box.box()
            if _report_view == "client_inventory":
                draw_client_inventory(details, p, report)
            elif _report_view == "client_missing":
                draw_missing_addons(details, p, report, name or "Client")
            elif report:
                details.label(text=f"Last sync  {format_time(report['last_sync'])}", icon='TIME')
                draw_history_runs(details, report.get("runs", []), p.ts_report_run, action="report_run")
            else:
                details.label(text="Waiting for a sync report from this Client.")


def draw_client_inventory(layout, prefs, report):
    inventory = report.get("inventory")
    if inventory is None:
        layout.label(text="Waiting for the Client to report its installed add-ons.")
        return
    layout.label(text=f"Installed add-ons ({inventory['total']})")
    layout.label(text=f"Reported  {format_time(report['last_sync'])}", icon='TIME')
    entries = inventory["entries"]
    if not inventory["total"]:
        return
    layout.prop(prefs, "ts_inventory_search", text="", icon='VIEWZOOM')
    query = prefs.ts_inventory_search.strip().casefold()
    matches = [entry for entry in entries if query in entry[0].casefold()]
    if not matches:
        layout.label(text="No matching add-ons")
    for name, version in matches:
        layout.label(text=f"{name}  ·  {version}" if version else name)
    if len(entries) < inventory["total"]:
        layout.label(text=f"{len(entries)} add-ons included in this report")


def draw_missing_addons(layout, prefs, report, client_name):
    inventory = report.get("inventory", {})
    if "keys" not in inventory:
        layout.label(text="Waiting for an add-on ID report from this Client.")
        return
    differences = history.inventory_differences(_share_addons, inventory)
    if differences is None:
        layout.label(text="A complete Client inventory is needed to compare add-ons.")
        return
    host_only, client_only = differences
    layout.label(text=f"{client_name} reported  {format_time(report['last_sync'])}", icon='TIME')
    if host_only or client_only:
        layout.prop(prefs, "ts_inventory_search", text="", icon='VIEWZOOM')
    query = prefs.ts_inventory_search.strip().casefold()
    host_names = sorted((_share_addons[key] for key in host_only), key=str.casefold)
    client_names = [name for key, (name, _) in zip(inventory["keys"], inventory["entries"])
                    if key in client_only]
    for label, names in (("Only on this Host", host_names), (f"Only on {client_name}", client_names)):
        group = layout.column(align=True)
        group.label(text=f"{label} ({len(names)})")
        matches = [name for name in names if query in name.casefold()]
        for name in matches:
            group.label(text=name)
        if names and not matches:
            group.label(text="No matching add-ons")


def draw_shared_addons(panel, prefs, ip):
    layout = panel.box()
    selected = registry(prefs).selection(ip)
    row = layout.row(align=True)
    if selected is None:
        row.label(text="All enabled add-ons" if prefs.ts_enabled_only else "All add-ons")
    else:
        row.label(text=f"{len(selected.intersection(_share_addons))} of {len(_share_addons)} selected")
    op = row.operator("addon_set_sync.share_addons", text="Sync All")
    op.ip, op.action = ip, "all"
    op = row.operator("addon_set_sync.share_addons", text="Sync None")
    op.ip, op.action = ip, "none"
    if not _share_addons:
        layout.label(text="No add-ons available to sync")
    for key, name in sorted(_share_addons.items(), key=lambda item: item[1].casefold()):
        checked = selected is None or key in selected
        op = layout.operator("addon_set_sync.share_addons", text=name, depress=checked,
                             icon='CHECKBOX_HLT' if checked else 'CHECKBOX_DEHLT')
        op.ip, op.action, op.addon = ip, "toggle", key


def disclosure(layout, p, field, label):
    expanded = getattr(p, field)
    row = layout.row(align=True)
    row.alignment = 'LEFT'
    row.prop(p, field, text=label, emboss=False,
             icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT')
    return layout.box() if expanded else None


def format_time(stamp):
    return time.strftime("%b %d, %Y at %I:%M %p", time.localtime(stamp))


NOTICE_GROUPS = {
    "Native dependencies need a local build": (
        "Needs a build for this computer", "Sync kept your copy. The Host's compiled files can't run here."),
    "Unsupported platform": (
        "Unavailable for this operating system", "Sync skipped these packages and kept any installed copies."),
    "local edits, review first": (
        "Update needs your approval", "Your installed files differ. Sync kept them until you approve a replacement."),
    "manual install": (
        "Ready for your approval", "Approve the changes you want from your Host."),
    "manual removal": (
        "Removal needs your approval", "The Host removed these add-ons. Your copies are still installed."),
    "locally changed, kept": (
        "Removal skipped", "Sync kept these add-ons because their local files have changed."),
    "install in Blender": (
        "Open Blender to install", "The background service couldn't install these add-ons."),
}


def activity_warnings(p):
    warnings = _warnings
    if p.ts_client and p.ts_key and _status == "Waiting for background sync to finish":
        status = peer.read(config_dir() / "background-status.json")
        if status.get("scope") == ledger(p).stem:
            warnings = status.get("warnings", warnings)
    # Older background runs can still contain the repository information notice.
    return [notice for notice in warnings if not isinstance(notice, dict)
            or notice.get("reason") != "repository managed"]


def draw_notices(layout, warnings):
    groups = {}
    other = []
    for warning in warnings:
        if isinstance(warning, dict):
            notice = warning
        else:
            name, _, reason = warning.rpartition(": ")
            notice = dict(name=name, reason=reason)
        reason = notice.get("reason")
        if reason in NOTICE_GROUPS:
            groups.setdefault(reason, []).append(notice)
        else:
            other.append(notice if isinstance(warning, dict) else dict(name=warning))
    for reason, notices in groups.items():
        title, explanation = NOTICE_GROUPS[reason]
        group = layout.column(align=True)
        group.label(text=title, icon='INFO')
        group.label(text=explanation)
        for notice in notices:
            draw_notice_row(group, notice)
    for notice in other:
        draw_notice_row(layout, notice, error=True)


def draw_notice_row(layout, notice, *, error=False):
    row = layout.row(align=True)
    name, reason = notice.get("name", ""), notice.get("reason", "")
    row.label(text=f"{name}: {reason}" if error and reason else name,
              icon='ERROR' if error else 'DOT')
    if notice.get("approval"):
        draw_approval(row, notice, notice["verb"])
    if notice.get("key"):
        op = row.operator("addon_set_sync.peer", text="Ignore")
        op.action, op.token = "toggle_ignore", notice["key"]


def draw_approval(row, notice, label):
    actions = row.row(align=True)
    actions.enabled = not _busy
    op = actions.operator("addon_set_sync.peer", text=label)
    op.action, op.token = "approve_change", notice["approval"]


def draw_host_addons(layout, p, path, inventory):
    managed = peer.read(path)
    ignored = peer.ignored_addons(path.parent)
    host = devices._devices.get(p.ts_ip.strip(), ("Host",))[0] or "Host"
    summary = f"{len(managed)} received"
    if ignored:
        summary += f", {len(ignored)} ignored"
    panel = disclosure(layout, p, "ts_show_received", f"Add-ons from {host} ({summary})")
    if panel is None:
        return

    offers = peer.read(path.parent / f"offers-{path.stem}.json")
    received = history.received_addons(managed, inventory, offers)
    other = {key: (name, {}) for key, name in {**ignored, **offers}.items()
             if key not in received}
    if not (received or other):
        panel.label(text="Add-ons will appear after the first check with your Host.")
        return

    panel.label(text="Uncheck an add-on to ignore future syncs.")
    panel.prop(p, "ts_received_search", text="", icon='VIEWZOOM')
    query = p.ts_received_search.strip().casefold()
    found = False
    for title, entries in (("Received from Host", received), ("Other add-ons", other)):
        rows = [(key, name, record) for key, (name, record) in entries.items()
                if query in name.casefold()]
        if not rows:
            continue
        found = True
        rows.sort(key=lambda entry: entry[1].casefold())
        group = panel.column(align=True)
        group.label(text=f"{title} ({len(rows)})")
        for key, name, record in rows:
            allowed = key not in ignored
            row = group.split(factor=0.74, align=True)
            button = row.row()
            button.alignment = 'LEFT'
            op = button.operator("addon_set_sync.peer", text=name, emboss=False,
                                 icon='CHECKBOX_HLT' if allowed else 'CHECKBOX_DEHLT')
            op.action, op.token = "toggle_ignore", key
            row.label(text="Sync allowed" if allowed else "Ignored")
            if record.get("received"):
                version = record.get("version")
                stamp = format_time(record["received"])
                group.label(text=f"{version}  ?  {stamp}" if version else stamp)
    if not found:
        panel.label(text="No matching add-ons.")


def draw_last_sync(box, root, scope, data):
    last = data.get("last_sync") if scope and data.get("scope") == scope else None
    if scope and not last:
        old = peer.read(root / "background-status.json")
        if old.get("connected") and old.get("scope") == scope:
            last = old.get("checked")
    if last:
        box.label(text=f"Last sync  {format_time(last)}", icon='TIME')
    else:
        box.label(text="No completed sync yet", icon='TIME')


def draw_history(box, p, root, scope, data):
    warnings = activity_warnings(p)
    ignored = peer.ignored_addons(root) if p.ts_client else {}
    warnings = [notice for notice in warnings
                if not isinstance(notice, dict) or notice.get("key") not in ignored]
    title = f"Sync activity ({len(warnings)} notices)" if warnings else "Sync activity"
    details = disclosure(box, p, "ts_show_history", title)
    if details is None:
        return
    draw_notices(details, warnings)
    if scope:
        activity = history.host_activity(root, scope)
        rows = host_change_statuses(
            root, scope, activity, data.get("inventory", {}), ignored, warnings, enabled_addon_keys())
        draw_history_runs(details, activity.get("runs", []), p.ts_history_run, host_statuses=rows)


CHANGE_STATUS = {
    "manual install": "Ready to install",
    "local edits, review first": "Local changes need approval",
    "manual removal": "Removal needs approval",
    "locally changed, kept": "Local copy kept",
    "install in Blender": "Waiting for Blender",
}


def host_change_statuses(root, scope, activity, inventory, ignored, warnings, enabled):
    offers = peer.read(root / f"offers-{scope}.json")
    managed = peer.read(root / f"{scope}.json")
    packages = activity.get("packages", {})
    installed = dict(zip(inventory.get("keys", []), inventory.get("entries", [])))
    inventory_complete = len(installed) == inventory.get("total")
    notices = {notice["key"]: notice for notice in warnings
               if isinstance(notice, dict) and notice.get("key")}
    names = {}
    # Old history entries contain only display names. Resolve them only when
    # the name identifies one add-on across the available records.
    for source in (offers, ignored, {key: entry[0] for key, entry in installed.items()},
                   {key: entry.get("name") for key, entry in packages.items()},
                   {key: entry.get("name") for key, entry in managed.items()}):
        for key, name in source.items():
            if name:
                names.setdefault(name.casefold(), set()).add(key)

    rows = {}
    recorded = {key for run in activity.get("runs", []) for keys in run.get("keys", {}).values() for key in keys}
    known = offers.keys() | ignored.keys() | installed.keys() | packages.keys() | managed.keys() | notices.keys()
    for key in known | recorded:
        notice = notices.get(key)
        if key in ignored:
            text = "Ignored"
            if key in installed:
                text = "Enabled, sync ignored" if key in enabled else "Installed, sync ignored"
            icon, notice = 'PAUSE', None
        elif notice:
            reason = notice["reason"]
            if notice.get("verb") == "Approve update" and reason == "manual install":
                text = "Ready to update"
            else:
                text = CHANGE_STATUS.get(reason, reason)
            icon = 'INFO' if notice.get("approval") else 'ERROR'
        elif key in installed:
            version = installed[key][1]
            if key in enabled:
                text = "Enabled"
            else:
                text = "Installed" if key in managed else "Already installed"
            if version:
                text += f" {version}"
            icon = 'CHECKMARK'
        elif not inventory_complete:
            text, icon = "Install status unavailable", 'QUESTION'
        elif key not in offers:
            text, icon = "No longer offered", 'INFO'
        else:
            text, icon = "Not installed", 'INFO'
        rows[key] = (text, icon, notice, key in installed and key not in enabled)
    return rows, names


def draw_host_change(column, run, group, index, name, statuses):
    rows, names = statuses
    keys = run.get("keys", {}).get(group, [])
    matches = names.get(name.casefold(), ())
    key = keys[index] if index < len(keys) else next(iter(matches)) if len(matches) == 1 else None
    text, icon, notice, can_enable = rows.get(key, ("Install status unavailable", 'INFO', None, False))
    row = column.row(align=True)
    row.label(text=name, icon='DOT')
    status = row.row(align=True)
    status.alignment = 'RIGHT'
    status.label(text=text, icon=icon)
    if notice and notice.get("approval"):
        verb = notice["verb"]
        draw_approval(status, notice, "Install" if verb == "Approve install" else verb)
    if can_enable:
        actions = status.row(align=True)
        actions.enabled = not _busy and _status != "Waiting for background sync to finish"
        op = actions.operator("addon_set_sync.peer", text="Enable")
        op.action, op.token = "enable_received", key


def draw_history_runs(details, runs, selected, action="history_run", *, host_statuses=None):
    host_changes = host_statuses is not None
    if not runs:
        details.label(text="Host changes will appear after the Host shares a new revision."
                      if host_changes else "Changes will appear after the next install or update.")
        return
    types = (("installed", "Newly offered"), ("updated", "Changed on Host"), ("removed", "Removed on Host")
             ) if host_changes else (("installed", "Installed"), ("updated", "Updated"), ("removed", "Removed"))
    for run in sorted(runs, key=lambda item: item["completed"], reverse=True):
        stamp = run["completed"]
        key = str(stamp)
        expanded = selected == key
        groups = [(group, label, run[group]) for group, label in types if run.get(group)]
        summary = "  ·  ".join(f"{len(names)} {label.lower()}" for _, label, names in groups)
        text = f"{format_time(stamp)}  ·  {summary}" if summary else format_time(stamp)
        row = details.row(align=True)
        row.alignment = 'LEFT'
        op = row.operator("addon_set_sync.peer", text=text, emboss=False,
                          icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT')
        op.action, op.token = action, key
        if not expanded:
            continue
        column = details.box().column(align=True)
        for group, label, names in groups:
            column.label(text="First-time installs" if label == "Installed" else label)
            for index, name in enumerate(names):
                if host_changes:
                    draw_host_change(column, run, group, index, name, host_statuses)
                else:
                    column.label(text=name, icon='DOT')


def draw_devices(box, p):
    if p.ts_client:
        if not p.ts_key:
            devices.picker(box, p, "ts_ip")
            if _pairing:
                box.operator("addon_set_sync.peer", text="Cancel").action = "cancel_pair"
            else:
                row = box.row()
                row.enabled = bool(p.ts_ip.strip()) and not _busy
                row.operator("addon_set_sync.peer", text="Pair with Host" if p.ts_ip.strip() else "Choose Host").action = "pair"
            devices.draw_status(box)


def draw_release_check(layout, p):
    row = layout.row(align=True)
    row.alignment = 'LEFT'
    row.enabled = _release_check is None
    row.operator(ADDON_SET_SYNC_OT_check_updates.bl_idname, icon='FILE_REFRESH')
    if _release_check is not None:
        layout.label(text="Checking GitHub for updates...", icon='TIME')
    elif _release_notice is not None:
        message, icon = _release_notice
        notice_layout = row if icon == 'CHECKMARK' else layout
        notice_layout.label(text=message, icon=icon)
    elif p.auto_update_release:
        status = catalog._read_index(config_dir() / updater.STATUS)
        if status.get("state") == "ready":
            try:
                ready_version = updater.version(status["version"])
            except (KeyError, TypeError, ValueError):
                ready_version = ()
            if ready_version > VERSION:
                layout.label(text=f"Update {status['version']} ready. Close Blender to install.", icon='INFO')


def draw_settings(box, p, can_update):
    if can_update:
        box.prop(p, "auto_update_release")
    if (config_dir() / "background.json").is_file():
        box.prop(p, "ts_background", text="Sync while Blender is closed")
    if p.ts_host:
        box.prop(p, "ts_enabled_only", text="Share only enabled add-ons")
    if p.ts_client:
        box.prop(p, "ts_auto", text="Install updates automatically")
    if p.ts_host or p.ts_client:
        advanced = box.column(align=True)
        advanced.use_property_decorate = False
        if p.ts_host:
            devices.picker(advanced, p, "ts_dial")
        if p.ts_client:
            advanced.prop(p, "ts_remove")
            advanced.prop(p, "ts_state")
            advanced.prop(p, "ts_settings")
            advanced.prop(p, "ts_listen", text="Accept connection from Host")
        elif p.ts_host:
            advanced.prop(p, "ts_state")
            advanced.prop(p, "ts_settings")
        advanced.prop(p, "ts_manual")
        if p.ts_manual and p.ts_host:
            row = advanced.row(align=True)
            row.alignment = 'LEFT'
            row.operator("addon_set_sync.peer", text="Copy Host Key").action = "copy"
            row.operator("addon_set_sync.peer", text="Rotate Key").action = "rotate"
        if p.ts_manual and p.ts_client:
            advanced.prop(p, "ts_key")
        if p.ts_client:
            folders = []
            for kind, label in (("legacy", "Open add-on backups"),
                                ("extension", "Open extension backups")):
                try:
                    root = Path(common.user_legacy_addons_dir(False)) if kind == "legacy" else root_for(kind)
                    folder = root / ".addon-set-sync-backups"
                    if folder.is_dir():
                        folders.append((label, folder))
                except (ValueError, OSError):
                    pass
            if folders:
                box.separator()
                box.label(text="Previous versions saved by sync")
                for label, folder in folders:
                    row = box.row(align=True)
                    row.alignment = 'LEFT'
                    row.operator("wm.path_open", text=label, icon='FILE_FOLDER').filepath = str(folder)


def draw(layout, p):
    can_update = updater.supported_install(Path(common.self_dir()))
    if can_update:
        draw_release_check(layout, p)
    box = layout.box()
    row = box.row(align=True)
    row.label(text="Computer Sync", icon='FILE_REFRESH')
    if p.ts_host or p.ts_client:
        action = row.row(align=True)
        action.enabled = not _busy
        action.operator("addon_set_sync.peer", text="Checking..." if _busy else "Check Now").action = ""
    roles = box.row(align=True)
    roles.label(text="This computer")
    roles.prop(p, "ts_host", text="Host", toggle=True)
    roles.prop(p, "ts_client", text="Client", toggle=True)
    draw_devices(box, p)
    if p.ts_host and _incoming:
        ip = _incoming["ip"]
        name = devices._devices.get(ip, ("Tailscale computer",))[0]
        row = box.row(align=True)
        row.label(text=f"Pairing request from {name} ({ip})")
        for action in ("approve", "decline"):
            op = row.operator("addon_set_sync.peer", text=action.title())
            op.action, op.token = action, _incoming["token"]
    if _pairing:
        box.label(text="Approve pairing on the Host within two minutes.")
    if _status and not p.ts_client:
        box.label(text=_status, icon='INFO')
    if _last:
        box.label(text=_last, icon='INFO')
    draw_pairings(box, p)
    root = config_dir()
    if p.ts_client or _warnings or (root / "sync-history.json").exists():
        path = ledger(p) if p.ts_client and p.ts_key else None
        scope = path.stem if path else ""
        data = history.load(root)
        if p.ts_client:
            draw_last_sync(box, root, scope, data)
            if path:
                draw_host_addons(box, p, path, data.get("inventory", {}))
        draw_history(box, p, root, scope, data)
    if p.ts_host or p.ts_client or can_update:
        settings_panel = disclosure(box, p, "ts_show_settings", "Sync options")
        if settings_panel is not None:
            draw_settings(settings_panel, p, can_update)
