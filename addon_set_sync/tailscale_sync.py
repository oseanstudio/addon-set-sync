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
from bpy.props import BoolProperty, StringProperty
from bpy.types import Operator, PropertyGroup

from . import VERSION
from . import background, catalog, common, connections, devices, history, install, live_update, mydrive, peer, updater

_process = _run = None
_busy = False
_next = 0
_manual = None
_status = ""
_warnings = []
_last = ""
_pairing = _job = None
_incoming = {}
_due = {}
_departures = []
_restart_notices = {}
_activation_notices = {}
_clients = {}
_share_client = ""
_report_client = ""
_report_view = ""
_share_addons = {}
_foreground = _sync_lock = None
_release_check = None
_release_notice = None
_secret = re.compile(r"password|secret|token|auth|key|credential|login|cookie|session", re.I)


class ADDON_SET_SYNC_connection(PropertyGroup):
    ip: StringProperty()
    key: StringProperty(subtype='PASSWORD', options={'HIDDEN'})
    reverse: BoolProperty()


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


def set_addon_enabled(module, enabled):
    if (module in common.enabled_modules()) == enabled:
        return
    operator = bpy.ops.preferences.addon_enable if enabled else bpy.ops.preferences.addon_disable
    if 'FINISHED' not in operator(module=module) or (module in common.enabled_modules()) != enabled:
        raise ValueError(f"Blender could not {'enable' if enabled else 'disable'} this add-on")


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
    global _process, _run, _busy, _manual, _next
    global _pairing, _incoming, _job
    _pairing, _incoming, _job = None, {}, None
    _due.clear()
    _departures.clear()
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
    _run, _busy, _manual, _next = None, False, None, 0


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
                dial_clients=reverse_clients(p), upstreams=upstreams(p),
                auto=p.ts_auto, blender=list(bpy.app.version),
                enable_new=p.ts_auto_enable, match_state=p.ts_state,
                roots=[list(group) for group in roots], targets=targets,
                writable=writable,
                options=(options if options is not None else old.get("options", {}))
                if p.ts_state or p.ts_settings else {})
    data.update(enabled_filter(p))
    if data != old:
        catalog._write_index(path, data)


def start():
    if not bpy.app.background and not bpy.app.timers.is_registered(tick):
        devices.refresh()
        bpy.app.timers.register(tick, first_interval=1.0, persistent=True)


def upstreams(p):
    return connections.links({"upstreams": [dict(ip=row.ip, key=row.key, listen=row.reverse)
                                             for row in p.ts_hosts]})


def reverse_clients(p):
    return [row.ip for row in p.ts_reverse_clients]


def save_pair(p, ip, key, reverse):
    link = connections.link(ip, key, reverse)
    entry = next((row for row in p.ts_hosts if row.ip == link["ip"]), None)
    if entry is None:
        entry = p.ts_hosts.add()
    else:
        previous = connections.link(entry.ip, entry.key, entry.reverse)
        if previous["scope"] != link["scope"]:
            connections.replace_scope(config_dir(), previous["scope"], link["scope"])
    entry.ip, entry.key, entry.reverse = link["ip"], link["key"], link["listen"]
    p.ts_view_host = link["scope"]
    _due[link["scope"]] = 0
    return link


def migrate_connections(p):
    if p.ts_key:
        legacy = connections.links(dict(ip=p.ts_paired_ip or p.ts_ip, key=p.ts_key, listen=p.ts_listen))
        if legacy and not any(row.ip == legacy[0]["ip"] for row in p.ts_hosts):
            save_pair(p, legacy[0]["ip"], legacy[0]["key"], legacy[0]["listen"])
            p.ts_ip = ""
            p.ts_listen = False
        p.ts_key = p.ts_paired_ip = ""
    if not p.ts_connections_migrated:
        if p.ts_dial.strip() and p.ts_dial.strip() not in reverse_clients(p):
            p.ts_reverse_clients.add().ip = p.ts_dial.strip()
        p.ts_dial = ""
        p.ts_connections_migrated = True


def changed(prefs, context):
    global _status, _warnings, _last
    stop()
    migrate_connections(prefs)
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
    global _run, _process
    if not claim_background():
        raise OSError("Waiting for background sync to finish")
    executable = bundled_python()
    _run = Path(tempfile.mkdtemp(dir=config_dir(), prefix="session-"))
    _process = subprocess.Popen([str(executable), "-I", "-B", str(Path(peer.__file__)), str(_run)],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def request(p, hosts, host=None, *, kind="sync", approval=""):
    global _busy, _job
    routes = [entry["ip"] for entry in hosts if entry["listen"]]
    if kind == "leave":
        config = dict(host, leave=True, reverse_hosts=routes)
        catalog._write_index(_run / "request.json", config)
        _process.stdin.write(b"go\n")
        _process.stdin.flush()
        _job, _busy = (kind, host), True
        return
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
    _, writable = install_roots()
    config = dict(host=p.ts_host, host_key=p.ts_host_key, client=bool(host), pair=kind == "pair",
                  dial_clients=reverse_clients(p), reverse_hosts=routes, blender=list(bpy.app.version),
                  auto=p.ts_auto, manual=approval, run=str(_run), options=options, writable=writable,
                  sources={k: dict(vars(s), path=str(s.path)) for k, s in sources.items()})
    config.update(host or {})
    if host and kind == "sync":
        root = config_dir()
        config.update(connections.client_config(root, hosts, host, remove=p.ts_remove))
        config["report"] = history.report(root, host["scope"])
    config.update(enabled_filter(p))
    catalog._write_index(_run / "request.json", config)
    _process.stdin.write(b"go\n")
    _process.stdin.flush()
    _job, _busy = (kind, host), True


def show_received_popup(host, items):
    if bpy.app.background or not items:
        return
    context = bpy.context
    manager = context.window_manager
    if manager is None:
        return
    window = context.window or (manager.windows[0] if manager.windows else None)
    if window is None:
        return

    def draw(menu, _context):
        column = menu.layout.column(align=True)
        enabled = enabled_addon_keys()
        for key, label, name in items[:8]:
            row = column.row(align=True)
            row.label(text=f"{label} · {name}")
            active = key in enabled
            op = row.operator("addon_set_sync.peer", text="Disable" if active else "Enable")
            op.action = "disable_received" if active else "enable_received"
            op.token, op.scope = key, host["scope"]
        if len(items) > 8:
            column.label(text=f"{len(items) - 8} more · See Add-ons from Host")

    try:
        with context.temp_override(window=window):
            manager.popup_menu(draw, title=f"Add-ons received from {computer_name(host['ip'])}", icon='CHECKMARK')
    except (RuntimeError, ValueError, ReferenceError) as error:
        print(f"Addon Set Sync notification: {error}")


def activate_background_receipts(p):
    if not p.ts_client:
        return
    root = config_dir()
    path = root / connections.PENDING_ENABLE
    pending = connections.read(path)
    if not pending:
        return
    sources = mydrive.installed_sources(bpy.context)
    ignored = peer.ignored_addons(root)
    hosts = upstreams(p)
    owners = connections.ownership(root, hosts)
    store = catalog.Catalog(root, "enable")
    for key, entry in list(pending.items()):
        # Consume each request before loading code so a failed registration
        # cannot prevent Blender opening repeatedly.
        pending.pop(key)
        if pending:
            catalog._write_index(path, pending)
        else:
            path.unlink(missing_ok=True)
        source = sources.get(key)
        scope, digest = entry["scope"], entry["digest"]
        if not source or key in ignored or owners.get(key) != dict(scope=scope, digest=digest):
            continue
        host_state = {} if entry.get("enabled") is None else {"enabled": entry["enabled"]}
        if not connections.desired_enabled(host_state, p.ts_state, p.ts_auto_enable, new_install=True):
            continue
        try:
            current, _members = peer.finish(store._fingerprint(source))
            if current != digest:
                continue  # The user may have changed the package since the delivery.
            set_addon_enabled(module_for(source), True)
        except (OSError, RuntimeError, ValueError) as error:
            _activation_notices[key] = (scope, peer.addon_notice(key, source.name, str(error)))
    mydrive._redraw()


def apply(p, result, job):
    global _warnings, _status, _last, _pairing
    kind, host = job
    if kind == "leave":
        _last = result["status"]
        return
    if kind == "pair":
        _pairing = None
        if result.get("paired"):
            save_pair(p, host["ip"], result["paired"], host["listen"])
            if p.ts_ip == host["ip"]:
                p.ts_ip = ""
                p.ts_listen = False
            write_background(p)
            _last = "Paired. Save Blender Preferences to remember this Host."
        else:
            fallback = ("Click Pair with Host to request approval."
                        if host.get("preapproved_only") else "Pairing did not complete")
            _last = next(iter(result["warnings"]), fallback)
        return
    _warnings = result.get("host_warnings", result["warnings"] if host is None else [])
    _status = result["status"].split("  /  ")[0] if not host else ""
    if host is None:
        return
    hosts = upstreams(p)
    scope = host["scope"]
    if not p.ts_client or not any(row["scope"] == scope for row in hosts):
        return
    root = config_dir()
    warnings = result["warnings"]
    applied = history.changes()
    if not result["actions"]:
        if result.get("connected"):
            history.record(root, applied, background=False, scope=scope,
                           installed_sources=mydrive.installed_sources(bpy.context))
        connections.write_status(root, scope, result, applied)
        return
    sources = mydrive.installed_sources(bpy.context)
    path = root / (scope + ".json")
    managed = peer.read(path)
    ignored = peer.ignored_addons(root)
    owners = connections.ownership(root, hosts)
    reloaded = 0
    received = []
    for action in result["actions"]:
        key = action["key"]
        if key in ignored or owners.get(key, {}).get("scope", scope) != scope:
            continue
        source = sources.get(key)
        item = action.get("item")
        record = managed.get(key, {})
        try:
            if not item:
                if not (p.ts_remove and source and record.get("owned") and record["digest"] == action["current"]):
                    continue
                if not p.ts_auto and not action.get("approved"):
                    warnings.append(peer.addon_notice(key, source.name, "manual removal", key, "Approve removal"))
                    continue
                module = module_for(source)
                install.swap(action, source, root_for(source.kind, source), _run, bpy.app.version)
                applied["removed"].append(source.name)
                managed.pop(key)
                catalog._write_index(path, managed)
                connections.release_source(root, key, scope)
                _restart_notices.pop(key, None)
                _activation_notices.pop(key, None)
                if module in common.enabled_modules():
                    bpy.ops.preferences.addon_disable(module=module)
                continue
            module = module_for(source) if source else (
                "bl_ext.user_default." + item["id"] if item["kind"] == "extension" else item["id"])
            newly_installed = False
            if action["current"] != item["digest"]:
                if not action.get("download"):
                    continue
                target = root_for(item["kind"], source)
                if source:
                    keep_enabled = not p.ts_state or item.get("enabled", True)
                    loaded, needs_restart = live_update.update(action, source, target, _run, module, keep_enabled)
                    reloaded += loaded
                    if needs_restart:
                        _restart_notices[key] = (scope, peer.addon_notice(key, item["name"], "restart required"))
                    else:
                        _restart_notices.pop(key, None)
                else:
                    install.swap(action, source, target, _run, bpy.app.version)
                    newly_installed = True
                applied["updated" if source else "installed"].append(item["name"])
                received.append((key, "Installed" if newly_installed else "Updated", item["name"]))
                managed[key] = history.received_record(item, source, record)
                catalog._write_index(path, managed)
                bpy.utils.refresh_script_paths()
            elif not source:
                continue
            if owners.get(key) != dict(scope=scope, digest=item["digest"]):
                connections.select_source(root, key, scope, item["digest"])
            enabled = connections.desired_enabled(item, p.ts_state, p.ts_auto_enable, new_install=newly_installed)
            if enabled is not None:
                set_addon_enabled(module, enabled)
            if p.ts_settings and item.get("prefs"):
                settings(module, item["prefs"])
        except Exception as error:
            name = item["name"] if item else source.name if source else key[:8]
            warnings.append(peer.addon_notice(key, name, str(error)))
    if result.get("connected"):
        installed_sources = mydrive.installed_sources(bpy.context) if any(applied.values()) else sources
        history.record(root, applied, background=False, scope=scope,
                       installed_sources=installed_sources)
    connections.write_status(root, scope, result, applied)
    count = sum(map(len, applied.values()))
    if count:
        _last = f"{count} changes applied"
        if reloaded:
            _last += f" · {reloaded} reloaded"
        if p.ts_receive_popups:
            show_received_popup(host, received)


def poll_pair():
    global _incoming
    incoming = {}
    if _run:
        for path in _run.glob("pair-*.json"):
            entry = peer.read(path)
            if entry and not (_run / (entry["token"] + ".reply")).exists():
                incoming[entry["token"]] = entry["ip"]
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
    global _busy, _next, _status, _warnings, _job, _manual
    p = mydrive._prefs()
    if p:
        migrate_connections(p)
        refresh_clients(p)
        if not claim_background():
            _status = "Waiting for background sync to finish"
            return 1.0
        write_background(p)
    if not p or not (p.ts_host or p.ts_client or _departures):
        return None
    try:
        activate_background_receipts(p)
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
        hosts = upstreams(p) if p.ts_client else []
        if _busy:
            result = _run / "result.json"
            if not result.exists():
                return 0.5
            data = peer.read(result)
            result.unlink()
            _busy = False
            kind, host = _job
            if kind == "sync" and host:
                _due[host["scope"]] = time.monotonic() + 30
            _next = time.monotonic() + 30
            apply(p, data, _job)
            _job = None
            for archive in _run.glob("*.zip"):
                archive.unlink(missing_ok=True)
            mydrive._redraw()
        else:
            kind, target, approval = "sync", None, ""
            now = time.monotonic()
            if _departures:
                kind, target = "leave", _departures.pop(0)
            elif _pairing:
                kind, target = "pair", _pairing
            elif _manual:
                scope, approval = _manual
                _manual = None
                target = next((host for host in hosts if host["scope"] == scope), None)
            else:
                ready = [host for host in hosts if _due.get(host["scope"], 0) <= now]
                target = min(ready, key=lambda host: _due.get(host["scope"], 0), default=None)
            if not target and not (p.ts_host and now >= _next):
                return 1.0
            if not _process:
                launch()
            request(p, hosts, target, kind=kind, approval=approval)
            mydrive._redraw()
    except Exception as error:
        stop()
        _status, _warnings = "Retrying in 30 seconds", [str(error)]
        _next = time.monotonic() + 30
        _due.update({host["scope"]: _next for host in upstreams(p)})
        start()
        return None
    return 0.5 if _busy else 1.0


class ADDON_SET_SYNC_OT_peer(Operator):
    bl_idname = "addon_set_sync.peer"
    bl_label = "Check Now"
    action: StringProperty(options={'SKIP_SAVE'})
    token: StringProperty(options={'SKIP_SAVE'})
    scope: StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    def execute(self, context):
        global _manual, _next, _pairing, _last
        global _report_client, _report_view, _share_client
        prefs = mydrive._prefs()
        if prefs is None:
            return {'CANCELLED'}
        hosts = upstreams(prefs)
        host = next((entry for entry in hosts if entry["scope"] == self.scope), None)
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
        elif self.action == "view_host":
            if not host:
                return {'CANCELLED'}
            prefs.ts_view_host = host["scope"]
            prefs.ts_history_run = ""
            prefs.ts_show_received = True
        elif self.action == "check_host":
            if not host or not prefs.ts_client:
                return {'CANCELLED'}
            _due[host["scope"]] = 0
            start()
        elif self.action == "toggle_ignore":
            if not prefs.ts_client or not host or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            root = config_dir()
            ignored = peer.ignored_addons(root)
            if self.token in ignored:
                ignored.pop(self.token)
            else:
                path = root / (host["scope"] + ".json")
                offered = peer.read(root / f"offers-{path.stem}.json")
                name = offered.get(self.token)
                if not name:
                    received = history.received_addons(
                        peer.read(path), history.load(root, host["scope"]).get("inventory", {}), offered)
                    name = received.get(self.token, (None, None))[0]
                if not name:
                    name = next((notice.get("name") for notice in activity_warnings(host["scope"])
                                 if isinstance(notice, dict) and notice.get("key") == self.token), None)
                if not isinstance(name, str):
                    return {'CANCELLED'}
                ignored[self.token] = name
            catalog._write_index(root / "ignored-addons.json", ignored)
            _manual, _next = None, 0
            _due.clear()
            mydrive._redraw()
        elif self.action == "approve_change":
            if _busy or not prefs.ts_client or not host or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            ignored = peer.ignored_addons(config_dir())
            if not any(isinstance(notice, dict) and notice.get("approval") == self.token
                       and notice.get("key") not in ignored for notice in activity_warnings(host["scope"])):
                return {'CANCELLED'}
            _manual = host["scope"], self.token
            start()
        elif self.action == "use_source":
            if _busy or not prefs.ts_client or not host or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            root, scope = config_dir(), host["scope"]
            if self.token not in peer.read(root / f"offers-{scope}.json"):
                return {'CANCELLED'}
            current = connections.ownership(root, hosts).get(self.token)
            if current and current["scope"] == scope:
                return {'FINISHED'}
            connections.select_source(root, self.token, scope)
            _due[scope] = 0
            _last = "Source changed. A different installed copy will need your approval."
            start()
        elif self.action in {"enable_received", "disable_received"}:
            if not prefs.ts_client or not host or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            try:
                if not claim_background():
                    self.report({'WARNING'}, "Waiting for background sync to finish")
                    return {'CANCELLED'}
                source = mydrive.installed_sources(context).get(self.token)
                if not source:
                    raise ValueError("This add-on is no longer installed")
                set_addon_enabled(module_for(source), self.action == "enable_received")
                _activation_notices.pop(self.token, None)
            except (OSError, RuntimeError, ValueError) as error:
                self.report({'ERROR'}, str(error))
                return {'CANCELLED'}
            mydrive._redraw()
        elif self.action in {"approve", "decline"}:
            if not prefs.ts_host or not _run or not catalog.TOKEN.fullmatch(self.token):
                return {'CANCELLED'}
            poll_pair()
            if self.token not in _incoming:
                self.report({'WARNING'}, "Pairing request expired")
                return {'CANCELLED'}
            reply = _run / (self.token + ".reply")
            if reply.exists():
                return {'CANCELLED'}
            catalog._write_index(reply, {"approve": self.action == "approve"})
            self.report({'INFO'}, "Pairing approved" if self.action == "approve" else "Pairing declined")
        elif self.action in {"pair", "try_preapproval"}:
            if _pairing or not prefs.ts_client:
                return {'CANCELLED'}
            try:
                ip = peer.address(prefs.ts_ip.strip())
                if any(entry["ip"] == ip for entry in hosts):
                    raise ValueError("This Host is already paired")
            except ValueError as error:
                self.report({'WARNING'}, str(error))
                return {'CANCELLED'}
            _pairing = dict(ip=ip, listen=prefs.ts_listen, key="",
                            preapproved_only=self.action == "try_preapproval")
            _last = ""
            start()
        elif self.action == "repair_host":
            if _pairing or not prefs.ts_client or not host or not host["ip"]:
                return {'CANCELLED'}
            _pairing = dict(ip=host["ip"], listen=host["listen"], key="")
            _last = ""
            start()
        elif self.action == "cancel_pair":
            if _job and _job[0] == "pair":
                changed(prefs, context)
            else:
                _pairing = None
            _last = "Pairing cancelled"
        elif self.action == "manual_pair":
            if _pairing or not prefs.ts_client:
                return {'CANCELLED'}
            try:
                ip = prefs.ts_ip.strip()
                if any(entry["ip"] == ip for entry in hosts):
                    raise ValueError("This Host is already paired")
                save_pair(prefs, ip, prefs.ts_manual_key, prefs.ts_listen)
            except ValueError as error:
                self.report({'WARNING'}, str(error))
                return {'CANCELLED'}
            prefs.ts_ip = prefs.ts_manual_key = ""
            prefs.ts_listen = False
            write_background(prefs)
            _last = "Paired. Save Blender Preferences to remember this Host."
            start()
        elif self.action == "add_reverse_client":
            try:
                ip = peer.address(prefs.ts_dial.strip())
            except ValueError as error:
                self.report({'WARNING'}, str(error))
                return {'CANCELLED'}
            if not prefs.ts_host:
                return {'CANCELLED'}
            if ip not in reverse_clients(prefs):
                prefs.ts_reverse_clients.add().ip = ip
            prefs.ts_dial = ""
            changed(prefs, context)
        elif self.action == "remove_reverse_client":
            for index, entry in enumerate(prefs.ts_reverse_clients):
                if entry.ip == self.token:
                    prefs.ts_reverse_clients.remove(index)
                    changed(prefs, context)
                    break
        elif self.action == "toggle_reverse_host":
            if not host or not host["ip"]:
                return {'CANCELLED'}
            for entry in prefs.ts_hosts:
                if entry.ip == host["ip"]:
                    entry.reverse = not entry.reverse
                    changed(prefs, context)
                    break
        elif self.action == "copy_diagnostics":
            context.window_manager.clipboard = diagnostics(prefs, hosts)
            self.report({'INFO'}, "Sync diagnostics copied")
        elif self.action in {"invite_client", "cancel_invitation"}:
            if not prefs.ts_host or not prefs.ts_host_key:
                return {'CANCELLED'}
            try:
                ip = peer.address(self.token)
                if ip == devices._self_ip:
                    raise ValueError("Choose a different computer")
                pairs = registry(prefs)
                if self.action == "invite_client":
                    pairs.invite(ip)
                else:
                    pairs.cancel_invitation(ip)
            except (OSError, ValueError) as error:
                self.report({'WARNING'}, str(error))
                return {'CANCELLED'}
            mydrive._redraw()
        elif self.action == "copy":
            context.window_manager.clipboard = prefs.ts_host_key
            self.report({'INFO'}, "Host pairing key copied")
        elif self.action == "rotate":
            prefs.ts_host_key = secrets.token_hex(32)
            changed(prefs, context)
        elif self.action == "" and not _busy:
            _next = 0
            _due.clear()
            start()
        return {'FINISHED'}


class ADDON_SET_SYNC_OT_unpair(Operator):
    bl_idname = "addon_set_sync.unpair"
    bl_label = "Unpair Computer"
    bl_description = "Stop syncing with this computer and keep installed add-ons"
    ip: StringProperty(options={'SKIP_SAVE'})
    side: StringProperty(options={'SKIP_SAVE'})
    scope: StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        global _last
        p = mydrive._prefs()
        if p is None:
            return {'CANCELLED'}
        if self.side == "client" and p.ts_host_key and self.ip in registry(p).clients():
            registry(p).revoke(self.ip)
            for index, entry in enumerate(p.ts_reverse_clients):
                if entry.ip == self.ip:
                    p.ts_reverse_clients.remove(index)
                    break
            write_background(p)
            refresh_clients(p)
            self.report({'INFO'}, "Client access revoked")
        elif self.side == "host":
            host = next((entry for entry in upstreams(p) if entry["scope"] == self.scope), None)
            if not host:
                return {'CANCELLED'}
            for index, entry in enumerate(p.ts_hosts):
                if entry.ip == host["ip"]:
                    p.ts_hosts.remove(index)
                    break
            if p.ts_view_host == self.scope:
                p.ts_view_host = p.ts_history_run = ""
            write_background(p)
            _last = "Unpaired locally. Save Blender Preferences."
            if p.ts_client and getattr(bpy.app, "online_access", common.online_ok(context)):
                _departures.append(host)
                start()
            else:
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


classes = (ADDON_SET_SYNC_connection, ADDON_SET_SYNC_OT_peer, ADDON_SET_SYNC_OT_unpair,
           ADDON_SET_SYNC_OT_share_addons, ADDON_SET_SYNC_OT_check_updates, *devices.classes)


def connection_status(enabled, seen):
    if not enabled:
        return "Paused"
    if 0 < seen <= time.time() + 5 and 0 <= time.time() - seen <= 90:
        return "Connected"
    return "Disconnected"


def computer_name(ip):
    return devices._devices.get(ip, (ip or "Incoming Host",))[0]


def host_state(p, root, scope):
    last = last_sync(root, scope, history.load(root, scope))
    state = connections.status(root, scope)
    if not p.ts_client:
        return "Paused"
    if state and not state.get("connected"):
        if any(isinstance(item, str) and "Pairing key rejected" in item for item in state.get("warnings", [])):
            return "Pair again"
        return "Disconnected"
    if last is None:
        return "Waiting for first check"
    return connection_status(True, last)


def diagnostics(p, hosts):
    root = config_dir()
    lines = [f"Addon Set Sync {'.'.join(map(str, VERSION))}",
             f"Blender {bpy.app.version_string} · {peer.machine()}",
             f"Online access: {getattr(bpy.app, 'online_access', True)}",
             f"Host: {p.ts_host} · Client: {p.ts_client} · Auto-install: {p.ts_auto}",
             f"Only enabled shared: {p.ts_enabled_only} · Background sync: {p.ts_background}",
             f"Approved Clients: {len(_clients)} · Configured Hosts: {len(hosts)}"]
    for index, host in enumerate(hosts, 1):
        scope = host["scope"]
        status = connections.status(root, scope)
        state = host_state(p, root, scope)
        stamp = last_sync(root, scope, history.load(root, scope))
        notices = activity_warnings(scope)
        kinds = sorted({diagnostic_category(notice) for notice in notices})
        count = status.get("offered")
        lines.append(f"Host {index}: {state} · {'Reverse' if host['listen'] else 'Direct'}"
                     f" · Last sync {format_time(stamp) if stamp else 'none'}"
                     f" · Offered {count if isinstance(count, int) else 'unknown'}")
        if kinds:
            lines.append("  Notices: " + ", ".join(kinds))
    if _warnings:
        lines.append("Local notices: " + ", ".join(sorted({diagnostic_category(item) for item in _warnings})))
    return "\n".join(lines)


def diagnostic_category(notice):
    # Emit fixed categories only. Network errors and add-on exceptions may
    # contain paths, addresses, credentials, or other user-specific text.
    reason = notice.get("reason") if isinstance(notice, dict) else notice
    for token, category in (("Pairing key rejected", "Pairing rejected"), ("timed out", "Connection timed out"),
                            ("refused", "Connection refused"), ("Tailscale CLI", "Tailscale unavailable"),
                            ("Unsupported platform", "Unsupported platform"),
                            ("Native dependencies", "Native build required"),
                            ("Incompatible Blender version", "Incompatible Blender version")):
        if isinstance(reason, str) and token.casefold() in reason.casefold():
            return category
    if not isinstance(reason, str):
        return "See Sync activity"
    return {"manual install": "Approval needed", "local edits, review first": "Local edits",
            "manual removal": "Removal approval needed", "restart required": "Restart required",
            "synced from another Host": "Other Host supplies add-on"}.get(reason, "See Sync activity")


def draw_upstreams(box, p, root, hosts, selected):
    box.label(text=f"Receiving from Hosts ({len(hosts)})", icon='IMPORT')
    for host in hosts:
        scope, ip = host["scope"], host["ip"]
        state = host_state(p, root, scope)
        row = box.row(align=True)
        op = row.operator("addon_set_sync.peer", text=computer_name(ip), icon='NETWORK_DRIVE',
                          depress=bool(selected and selected["scope"] == scope))
        op.action, op.scope = "view_host", scope
        if state == "Connected":
            stamp = last_sync(root, scope, history.load(root, scope))
            row.label(text=time.strftime("Synced at %I:%M %p", time.localtime(stamp)))
        else:
            row.label(text=state)
        if p.ts_client:
            if state == "Pair again" and host["ip"]:
                op = row.operator("addon_set_sync.peer", text="Pair Again")
                op.action, op.scope = "repair_host", scope
            else:
                op = row.operator("addon_set_sync.peer", text="", icon='FILE_REFRESH')
                op.action, op.scope = "check_host", scope
        op = row.operator("addon_set_sync.unpair", text="Unpair")
        op.side, op.scope = "host", scope
    if p.ts_client:
        draw_devices(box, p)


def draw_clients(box, p):
    if not p.ts_host and not _clients:
        return
    header = box.row(align=True)
    header.label(text=f"Sharing with Clients ({len(_clients)})", icon='EXPORT')
    if p.ts_host:
        header.menu("ADDON_SET_SYNC_MT_invite_clients", text="Add Client", icon='ADD')
        box.label(text="Sharing enabled add-ons only" if p.ts_enabled_only else "Sharing all add-ons")
        if p.ts_host_key:
            for ip in sorted(registry(p).invitations(), key=lambda value: computer_name(value).casefold()):
                row = box.row(align=True)
                row.label(text=f"{computer_name(ip)} · Waiting for Client to select this Host", icon='TIME')
                op = row.operator("addon_set_sync.peer", text="Cancel")
                op.action, op.token = "cancel_invitation", ip
    for ip, seen in sorted(_clients.items(), key=lambda entry: computer_name(entry[0]).casefold()):
        name = computer_name(ip)
        row = box.row(align=True)
        row.label(text=name, icon='NETWORK_DRIVE')
        row.label(text=connection_status(p.ts_host, seen))
        if p.ts_host:
            selection = registry(p).selection(ip)
            row.label(text="All shared" if selection is None else f"{len(selection)} selected")
        op = row.operator("addon_set_sync.unpair", text="Unpair")
        op.side, op.ip = "client", ip
        if p.ts_host:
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
        if p.ts_host and _share_client == ip:
            if seen:
                box.label(text=f"Last Client contact  {format_time(seen)}", icon='TIME')
            draw_shared_addons(box, p, ip)
        if p.ts_host and _report_client == ip and _report_view in {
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


def activity_warnings(scope):
    root = config_dir()
    state = connections.status(root, scope)
    if not state:
        old = peer.read(root / "background-status.json")
        if old.get("scope") == scope:
            state = old
    ignored = peer.ignored_addons(root)
    notices = [notice for notice in state.get("warnings", []) if not isinstance(notice, dict)
               or (notice.get("reason") != "repository managed" and notice.get("key") not in ignored)]
    notices.extend(notice for owner, notice in _restart_notices.values() if owner == scope)
    notices.extend(notice for owner, notice in _activation_notices.values() if owner == scope)
    return notices


def draw_attention(box, hosts):
    entries = []
    if _warnings:
        entries.append(("This computer", "", _warnings))
    for host in hosts:
        scope = host["scope"]
        notices = [entry for entry in activity_warnings(scope)
                   if not isinstance(entry, dict) or entry.get("reason") != "synced from another Host"]
        if notices:
            entries.append((computer_name(host["ip"]), scope, notices))
    if not entries:
        return
    attention = box.box()
    attention.label(text="Needs Attention", icon='INFO')
    for name, scope, notices in entries:
        attention.label(text=name)
        draw_notices(attention, notices, scope)


def draw_notices(layout, warnings, scope):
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
            draw_notice_row(group, notice, scope)
    for notice in other:
        draw_notice_row(layout, notice, scope, error=True)


def draw_notice_row(layout, notice, scope, *, error=False):
    row = layout.row(align=True)
    name, reason = notice.get("name", ""), notice.get("reason", "")
    row.label(text=f"{name}: {reason}" if error and reason else name,
              icon='ERROR' if error else 'DOT')
    if scope and notice.get("approval"):
        draw_approval(row, notice, notice["verb"], scope)
    if scope and notice.get("key") and notice.get("reason") != "restart required":
        op = row.operator("addon_set_sync.peer", text="Ignore")
        op.action, op.token, op.scope = "toggle_ignore", notice["key"], scope


def draw_approval(row, notice, label, scope):
    actions = row.row(align=True)
    actions.enabled = not _busy
    op = actions.operator("addon_set_sync.peer", text=label)
    op.action, op.token, op.scope = "approve_change", notice["approval"], scope


def draw_host_addons(layout, p, path, inventory, host):
    managed = peer.read(path)
    scope = host["scope"]
    offers = peer.read(path.parent / f"offers-{scope}.json")
    ignored = peer.ignored_addons(path.parent)
    warnings = activity_warnings(scope)
    installed = set(inventory.get("keys", []))
    known = offers.keys() | managed.keys()
    skipped = {notice["key"] for notice in warnings if isinstance(notice, dict) and notice.get("key")
               and notice.get("reason") in {"Native dependencies need a local build", "Unsupported platform",
                                            "Incompatible Blender version"}}
    summary = f"{len(known & installed)} installed · {len(known & ignored.keys())} ignored · {len(skipped)} incompatible"
    panel = disclosure(layout, p, "ts_show_received", f"Add-ons from {computer_name(host['ip'])} ({summary})")
    if panel is None:
        return

    received = history.received_addons(managed, inventory, offers)
    other = {key: (name, {}) for key, name in offers.items() if key not in received}
    if not (received or other):
        panel.label(text="Add-ons will appear after the first check with your Host.")
        return

    panel.label(text="Uncheck an add-on to ignore it on this computer.")
    panel.prop(p, "ts_received_search", text="", icon='VIEWZOOM')
    query = p.ts_received_search.strip().casefold()
    states, _ = host_change_statuses(path.parent, scope, history.host_activity(path.parent, scope),
                                     inventory, ignored, warnings, enabled_addon_keys())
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
        for key, name, _record in rows:
            allowed = key not in ignored
            row = group.row(align=True)
            button = row.row()
            button.alignment = 'LEFT'
            op = button.operator("addon_set_sync.peer", text=name, emboss=False,
                                 icon='CHECKBOX_HLT' if allowed else 'CHECKBOX_DEHLT')
            op.action, op.token, op.scope = "toggle_ignore", key, scope
            draw_addon_status(row, key, states, scope)
    if not found:
        panel.label(text="No matching add-ons.")


def last_sync(root, scope, data):
    last = data.get("last_sync") if scope and data.get("scope") == scope else None
    if scope and not last:
        old = peer.read(root / "background-status.json")
        if old.get("connected") and old.get("scope") == scope:
            last = old.get("checked")
    return last


def draw_last_sync(box, root, scope, data):
    last = last_sync(root, scope, data)
    if last:
        box.label(text=f"Last sync  {format_time(last)}", icon='TIME')
    else:
        box.label(text="No completed sync yet", icon='TIME')


def draw_history(box, p, root, scope, data):
    activity = history.host_activity(root, scope)
    host_runs = activity.get("runs", [])
    applied_runs = data.get("runs", [])
    details = disclosure(box, p, "ts_show_history", "Sync activity")
    if details is None:
        draw_recent_activity(box, applied_runs, host_runs)
        return
    if not host_runs and applied_runs:
        draw_history_runs(details, applied_runs, p.ts_history_run)
        return
    warnings = activity_warnings(scope) if scope else []
    ignored = peer.ignored_addons(root) if p.ts_client else {}
    warnings = [notice for notice in warnings
                if not isinstance(notice, dict) or notice.get("key") not in ignored]
    rows = host_change_statuses(
        root, scope, activity, data.get("inventory", {}), ignored, warnings, enabled_addon_keys())
    draw_history_runs(details, host_runs, p.ts_history_run, host_statuses=rows, scope=scope)


APPLIED_CHANGES = (("installed", "Installed"), ("updated", "Updated"), ("removed", "Removed"))
HOST_CHANGES = (("installed", "Newly offered"), ("updated", "Changed on Host"), ("removed", "Removed on Host"))


def draw_recent_activity(layout, applied_runs, host_runs):
    # A completed install usually follows an offer for the same add-on.
    # Show the newer outcome once in the compact preview.
    timeline = [(run, APPLIED_CHANGES) for run in applied_runs]
    timeline.extend((run, HOST_CHANGES) for run in host_runs)
    recent = layout.column(align=True)
    seen = set()
    for run, change_types in sorted(timeline, key=lambda entry: entry[0]["completed"], reverse=True):
        for group, label in change_types:
            for name in run.get(group, ()):
                key = name.casefold()
                if key in seen:
                    continue
                recent.label(text=f"{label} · {name}", icon='DOT')
                seen.add(key)
                if len(seen) == 3:
                    return
    if not seen:
        recent.label(text="No recent changes", icon='INFO')


CHANGE_STATUS = {
    "manual install": "Ready to install",
    "local edits, review first": "Local changes need approval",
    "manual removal": "Removal needs approval",
    "locally changed, kept": "Local copy kept",
    "install in Blender": "Waiting for Blender",
    "restart required": "Restart required",
    "synced from another Host": "Synced from another Host",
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


def draw_host_change(column, run, group, index, name, statuses, scope):
    rows, names = statuses
    keys = run.get("keys", {}).get(group, [])
    matches = names.get(name.casefold(), ())
    key = keys[index] if index < len(keys) else next(iter(matches)) if len(matches) == 1 else None
    row = column.row(align=True)
    row.label(text=name, icon='DOT')
    draw_addon_status(row, key, rows, scope)


def draw_addon_status(row, key, rows, scope):
    text, icon, notice, can_enable = rows.get(key, ("Install status unavailable", 'INFO', None, False))
    status = row.row(align=True)
    status.alignment = 'RIGHT'
    status.label(text=text, icon=icon)
    if notice and notice.get("approval"):
        verb = notice["verb"]
        draw_approval(status, notice, "Install" if verb == "Approve install" else verb, scope)
    elif notice and notice.get("reason") == "synced from another Host":
        actions = status.row(align=True)
        actions.enabled = not _busy
        op = actions.operator("addon_set_sync.peer", text="Use This Host")
        op.action, op.token, op.scope = "use_source", key, scope
    if can_enable:
        actions = status.row(align=True)
        actions.enabled = not _busy and _status != "Waiting for background sync to finish"
        op = actions.operator("addon_set_sync.peer", text="Enable")
        op.action, op.token, op.scope = "enable_received", key, scope


def draw_history_runs(details, runs, selected, action="history_run", *, host_statuses=None, scope=""):
    host_changes = host_statuses is not None
    if not runs:
        details.label(text="Host changes will appear after the Host shares a new revision."
                      if host_changes else "Changes will appear after the next install or update.")
        return
    types = HOST_CHANGES if host_changes else APPLIED_CHANGES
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
                    draw_host_change(column, run, group, index, name, host_statuses, scope)
                else:
                    column.label(text=name, icon='DOT')


def draw_devices(box, p):
    if _pairing:
        row = box.row(align=True)
        name = computer_name(_pairing["ip"])
        message = f"Checking for preapproval on {name}" if _pairing.get("preapproved_only") else f"Waiting for approval on {name}"
        row.label(text=message, icon='TIME')
        row.operator("addon_set_sync.peer", text="Cancel").action = "cancel_pair"
        return
    devices.picker(box, p, "ts_ip", label="Add Host")
    if p.ts_ip.strip():
        box.operator("addon_set_sync.peer", text="Pair with Host").action = "pair"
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
        box.prop(p, "ts_auto_enable")
        box.prop(p, "ts_receive_popups")
    if p.ts_host or p.ts_client:
        options = box.column(align=True)
        options.use_property_decorate = False
        if p.ts_client:
            options.prop(p, "ts_remove")
            options.prop(p, "ts_state")
            options.prop(p, "ts_settings")
        elif p.ts_host:
            options.prop(p, "ts_state")
            options.prop(p, "ts_settings")
        draw_advanced(box, p)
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


def draw_advanced(box, p):
    advanced = disclosure(box, p, "ts_advanced", "Advanced connections")
    if advanced is None:
        return
    if p.ts_host:
        advanced.label(text="Clients this Host connects to")
        advanced.label(text="Use this list only when a Client can’t start the connection.")
        for ip in reverse_clients(p):
            row = advanced.row(align=True)
            row.label(text=computer_name(ip))
            op = row.operator("addon_set_sync.peer", text="Remove")
            op.action, op.token = "remove_reverse_client", ip
        devices.picker(advanced, p, "ts_dial", label="Choose Client")
        if p.ts_dial:
            advanced.operator("addon_set_sync.peer", text="Connect to Client").action = "add_reverse_client"
    if p.ts_client:
        advanced.prop(p, "ts_listen")
        advanced.label(text="For the next Host you add. Leave off if normal pairing works.")
        advanced.label(text="Use only if this Client can’t connect to the Host.")
        advanced.label(text="The Host must be able to connect to this Client.")
        if p.ts_listen:
            advanced.label(text="On the Host, choose this Client and click Connect to Client.")
        for host in upstreams(p):
            if not host["ip"]:
                continue
            row = advanced.row(align=True)
            row.label(text=computer_name(host["ip"]))
            direction = "Host starts the connection" if host["listen"] else "Client starts the connection"
            op = row.operator("addon_set_sync.peer", text=direction,
                              depress=host["listen"])
            op.action, op.scope = "toggle_reverse_host", host["scope"]
    advanced.prop(p, "ts_manual")
    if p.ts_manual and p.ts_host:
        row = advanced.row(align=True)
        row.alignment = 'LEFT'
        row.operator("addon_set_sync.peer", text="Copy Host Key").action = "copy"
        row.operator("addon_set_sync.peer", text="Rotate Key").action = "rotate"
    if p.ts_manual and p.ts_client:
        advanced.prop(p, "ts_manual_key")
        advanced.operator("addon_set_sync.peer", text="Pair with Key").action = "manual_pair"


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
    row.operator("addon_set_sync.peer", text="Copy Diagnostics", icon='COPYDOWN').action = "copy_diagnostics"
    roles = box.row(align=True)
    roles.label(text="This computer")
    roles.prop(p, "ts_host", text="Host", toggle=True)
    roles.prop(p, "ts_client", text="Client", toggle=True)
    if _status and (not p.ts_client or not _status.startswith("Host ")):
        box.label(text=_status, icon='INFO')
    if _last:
        box.label(text=_last, icon='INFO')
    root = config_dir()
    hosts = upstreams(p)
    selected = next((host for host in hosts if host["scope"] == p.ts_view_host), hosts[0] if hosts else None)
    if p.ts_client or hosts:
        draw_upstreams(box.box(), p, root, hosts, selected)
    if p.ts_host or _clients:
        sharing = box.box()
        draw_clients(sharing, p)
        for token, ip in _incoming.items():
            row = sharing.row(align=True)
            row.label(text=f"Approve pairing for {computer_name(ip)} ({ip})")
            for action in ("approve", "decline"):
                op = row.operator("addon_set_sync.peer", text=action.title())
                op.action, op.token = action, token
    if p.ts_host or p.ts_client:
        draw_attention(box, hosts if p.ts_client else [])
    if p.ts_client:
        scope = selected["scope"] if selected else ""
        data = history.load(root, scope) if scope else {}
        if selected:
            draw_history(box, p, root, scope, data)
        draw_last_sync(box, root, scope, data)
        if selected:
            draw_host_addons(box, p, root / (scope + ".json"), data.get("inventory", {}), selected)
    if p.ts_host or p.ts_client or can_update:
        settings_panel = disclosure(box, p, "ts_show_settings", "Sync options")
        if settings_panel is not None:
            draw_settings(settings_panel, p, can_update)
