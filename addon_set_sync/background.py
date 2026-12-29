# SPDX-License-Identifier: GPL-3.0-or-later
"""File sync for a Blender profile while its preferences add-on is closed."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import catalog, connections, history, install, peer, updater
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import catalog
    import connections
    import history
    import install
    import peer
    import updater


def acquire(path):
    handle = path.open("ab")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def foreground(root):
    handle = acquire(root / "foreground.lock")
    if handle is None:
        return True
    handle.close()
    return False


def run_host_cycle(worker, config, hosts, host, run):
    sources = catalog.discover(*config["roots"])
    root = worker.store.root
    scope = host["scope"] if host else ""
    ledger = root / (scope + ".json")
    managed = peer.read(ledger) if host else {}
    enable_path = root / connections.PENDING_ENABLE
    previous_pending = connections.read(enable_path) if host else {}
    pending = dict(previous_pending)
    config = dict(config, **(host or {}))
    config.update(run=str(run), client=bool(host), manual="",
                  reverse_hosts=[row["ip"] for row in hosts if row["listen"]],
                  sources={k: dict(vars(s), path=str(s.path)) for k, s in sources.items()})
    if host:
        # The background service keeps the previous behavior of applying only
        # files. Blender handles removals, enabled states, and settings.
        config.update(connections.client_config(root, hosts, host))
    result = worker.cycle(config)
    applied = history.changes()
    for action in result["actions"]:
        item = action.get("item")
        if not item or foreground(worker.store.root):
            continue
        key = action["key"]
        if key in peer.ignored_addons(worker.store.root):
            continue
        source = sources.get(key)
        record = managed.get(key, {})
        if not action.get("download"):
            if source and action["current"] == item["digest"]:
                owner = config["owners"].get(key)
                if owner != dict(scope=scope, digest=item["digest"]):
                    connections.select_source(root, key, scope, item["digest"])
            continue
        target = source.path.parent if source else config["targets"].get(item["kind"])
        if not target or catalog._filesystem_path(target) not in {
                catalog._filesystem_path(root) for root in config["writable"]}:
            result["warnings"].append(peer.addon_notice(key, item["name"], "install in Blender"))
            continue
        try:
            install.swap(action, source, target, run, config["blender"])
            applied["updated" if source else "installed"].append(item["name"])
            managed[key] = history.received_record(item, source, record)
            catalog._write_index(ledger, managed)
            connections.select_source(root, key, scope, item["digest"])
            if not source or pending.get(key, {}).get("scope") == scope:
                match_state = config.get("match_state", False)
                if connections.desired_enabled(item, match_state, config.get("enable_new", True), new_install=True):
                    pending[key] = dict(scope=scope, digest=item["digest"],
                                        enabled=item.get("enabled") if match_state else None)
                else:
                    pending.pop(key, None)
        except (OSError, ValueError) as error:
            result["warnings"].append(peer.addon_notice(key, item["name"], str(error)))
    connected = result.get("connected", False)
    if pending != previous_pending:
        catalog._write_index(enable_path, pending)
    if connected:
        installed_sources = catalog.discover(*config["roots"]) if any(applied.values()) else sources
        history.record(root, applied, background=True, scope=scope,
                       installed_sources=installed_sources)
        if not foreground(root):
            worker.send_report(config, history.report(root, scope), worker.listener if host["listen"] else None)
    if scope:
        connections.write_status(root, scope, result, applied)
    return dict(status=result["status"], connected=connected, scope=scope, checked=time.time(),
                installed=len(applied["installed"]), updated=len(applied["updated"]),
                warnings=result.get("host_warnings", []) + result["warnings"])


def run_cycle(worker, config, run):
    hosts = connections.links(config) if config["client"] else []
    status = dict(status="", connected=False, checked=time.time(), warnings=[])
    for host in hosts or ([None] if config["host"] else []):
        if foreground(worker.store.root) or updater.pending(worker.store.root):
            break
        try:
            status = run_host_cycle(worker, config, hosts, host, run)
        except (OSError, ValueError) as error:
            if not host:
                raise
            result = dict(connected=False, warnings=[str(error)])
            connections.write_status(worker.store.root, host["scope"], result, history.changes())
        finally:
            for archive in run.glob("*.zip"):
                archive.unlink(missing_ok=True)
    return status


def main(root):
    if foreground(root) or updater.pending(root):
        return
    lock = acquire(root / "sync.lock")
    if lock is None:
        return
    try:
        path = root / "background.json"
        config = peer.read(path)
        if not config.get("enabled") or not (config["host"] or config["client"]):
            return
        try:
            blender = ".".join(map(str, config["blender"][:3]))
            updater.start(sys.executable, Path(__file__).resolve().parent, root, blender)
        except OSError:
            pass
        loaded = path.stat().st_mtime_ns
        with tempfile.TemporaryDirectory(dir=root, prefix="background-") as tmp:
            run = Path(tmp)
            worker = peer.Worker(root)
            while not foreground(root) and path.exists() and path.stat().st_mtime_ns == loaded:
                try:
                    status = run_cycle(worker, config, run)
                except Exception as error:
                    status = dict(status="", connected=False, warnings=[str(error)], checked=time.time())
                catalog._write_index(root / "background-status.json", status)
                for archive in run.glob("*.zip"):
                    archive.unlink(missing_ok=True)
                for _ in range(30):
                    if (foreground(root) or updater.pending(root) or not path.exists()
                            or path.stat().st_mtime_ns != loaded):
                        return
                    time.sleep(1)
    finally:
        lock.close()


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if len(sys.argv) > 2:
        main(root)
    else:
        supervisor = acquire(root / "service.lock")
        if supervisor:
            with supervisor:
                while True:
                    if not foreground(root):
                        subprocess.run([sys.executable, "-I", "-B", __file__, str(root), "--worker"],
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    time.sleep(3)
