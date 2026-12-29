# SPDX-License-Identifier: GPL-3.0-or-later
"""Isolated helper. No Blender API calls or network threads inside Blender."""
import hashlib
import hmac
import http.client
import http.server
import ipaddress
import json
import os
from pathlib import Path
import platform
import secrets
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib

if __package__:
    from . import catalog
    from . import history
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import catalog
    import history

PORT = 48762
NETWORK = ipaddress.ip_network("100.64.0.0/10")
LIMIT = 2 * 1024**3


def address(value):
    if ipaddress.ip_address(value) not in NETWORK:
        raise ValueError("Use a Tailscale IPv4 address")
    return value


def cli_path():
    paths = [shutil.which("tailscale"), r"C:\Program Files\Tailscale\tailscale.exe",
             "/Applications/Tailscale.app/Contents/MacOS/Tailscale", "/opt/homebrew/bin/tailscale"]
    cli = next((p for p in paths if p and Path(p).is_file()), None)
    if not cli:
        raise ValueError("Tailscale CLI not found")
    return cli


def cli_options():
    options = dict(stderr=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if sys.platform == "darwin":
        # The macOS app doubles as the CLI. Blender can launch without a shell.
        options["env"] = dict(os.environ, TAILSCALE_BE_CLI="1")
    return options


def local_ip():
    output = subprocess.check_output([cli_path(), "ip", "-4"], timeout=6, text=True, **cli_options())
    return address(output.splitlines()[0].strip())


def sign(key, *parts):
    if not catalog.TOKEN.fullmatch(key):
        raise ValueError("Copy the 64-character pairing key from the Host")
    return hmac.new(bytes.fromhex(key), "\n".join(parts).encode(), "sha256").hexdigest()


class Pairings:
    """Per-Host grants. Activity writes can never overwrite a revocation."""
    def __init__(self, root, key):
        self.folder = root / "paired" / catalog._id(key)
        self.key = key

    def grant(self, ip):
        path = self.folder / (address(ip) + ".json")
        if not path.exists():
            return None  # Older versions had no list.
        return read(path)["epoch"]

    def set_grant(self, ip, epoch):
        self.folder.mkdir(parents=True, exist_ok=True)
        catalog._write_index(self.folder / (address(ip) + ".json"), {"epoch": epoch})

    def keys(self, ip):
        epoch = self.grant(ip)
        if epoch is None:
            return (sign(self.key, "device", ip), self.key)
        if not epoch:
            return ()
        return (sign(self.key, "device", ip, epoch),)

    def approve(self, ip):
        self.set_grant(ip, secrets.token_hex(32))
        self.cancel_invitation(ip)
        self.report_path(ip).unlink(missing_ok=True)
        self.touch(ip)
        return self.keys(ip)[0]

    def revoke(self, ip):
        self.cancel_invitation(ip)
        self.set_grant(ip, "")

    def invitation_path(self, ip):
        return self.folder / (address(ip) + ".invite")

    def invite(self, ip):
        path = self.invitation_path(ip)
        if self.grant(ip) or ip in self.clients():
            raise ValueError("This Client is already paired")
        self.folder.mkdir(parents=True, exist_ok=True)
        path.touch()

    def invitations(self):
        return {path.stem for path in self.folder.glob("*.invite")}

    def cancel_invitation(self, ip):
        self.invitation_path(ip).unlink(missing_ok=True)

    def accept_invitation(self, ip):
        try:
            self.invitation_path(ip).unlink()
        except FileNotFoundError:
            return None
        return self.approve(ip)

    def touch(self, ip):
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / (address(ip) + ".seen")).touch()

    def clients(self):
        result = {}
        for path in self.folder.glob("*.seen"):
            ip = path.stem
            if self.grant(ip) != "":
                result[ip] = path.stat().st_mtime
        return result

    def selection(self, ip):
        path = self.folder / (address(ip) + ".selection")
        keys = read(path).get("addons")
        return None if keys is None else set(keys)

    def set_selection(self, ip, keys):
        self.folder.mkdir(parents=True, exist_ok=True)
        catalog._write_index(self.folder / (address(ip) + ".selection"),
                             {"addons": None if keys is None else sorted(keys)})

    def report_path(self, ip):
        return self.folder / (address(ip) + ".report")

    def report(self, ip):
        try:
            return read(self.report_path(ip))
        except FileNotFoundError:
            return {}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_pair_key(self, key):
        payload = key.encode("ascii")
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def pair(self, ip, preapproved_only=False):
        folder = self.server.pair_folder
        with self.server.pair_lock:
            if not folder or ip in self.server.pending_clients:
                return self.send_error(409)
            key = self.server.pairings.accept_invitation(ip)
            if not key:
                if preapproved_only:
                    return self.send_error(404)
                if len(self.server.pending_clients) >= 8:
                    return self.send_error(409)
                self.server.pending_clients.add(ip)
        if key:
            return self.send_pair_key(key)
        token = secrets.token_hex(32)
        pending = folder / ("pair-" + token + ".json")
        decision = folder / (token + ".reply")
        try:
            catalog._write_index(pending, dict(ip=ip, token=token))
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if decision.exists():
                    if not read(decision).get("approve"):
                        return self.send_error(403)
                    return self.send_pair_key(self.server.pairings.approve(ip))
                if not folder.exists():
                    return
                with self.server.pair_lock:
                    key = self.server.pairings.accept_invitation(ip)
                if key:
                    return self.send_pair_key(key)
                if select.select([self.connection], [], [], 0.25)[0]:
                    return  # The requesting Client disconnected or cancelled.
            self.send_error(408)
        finally:
            try:
                pending.unlink(missing_ok=True)
                decision.unlink(missing_ok=True)
            finally:
                with self.server.pair_lock:
                    self.server.pending_clients.discard(ip)

    def do_POST(self):
        if self.path not in {"/unpair", "/report"}:
            return self.send_error(404)
        self.authorized("post")

    def do_GET(self):
        ip = address(self.client_address[0])
        if self.path == "/pair":
            return self.pair(ip)
        if self.path == "/pair-preapproved":
            return self.pair(ip, preapproved_only=True)
        if self.path != "/index" and self.path not in self.server.snapshot[1]:
            return self.send_error(404)
        self.authorized("get")

    def authorized(self, method):
        ip = address(self.client_address[0])
        nonce = self.headers.get("Nonce", "")
        proof = self.headers.get("Proof", "")
        if not catalog.TOKEN.fullmatch(nonce) or not catalog.TOKEN.fullmatch(proof):
            return self.send_error(403)
        registry = self.server.pairings
        if self.path == "/report":
            return self.receive_report(registry, ip, nonce, proof)
        for key in registry.keys(ip):
            if hmac.compare_digest(sign(key, method, nonce, self.path), proof):
                break
        else:
            return self.send_error(403)
        if method == "post":
            registry.revoke(ip)
            self.send_response(204)
            self.end_headers()
            return
        registry.touch(ip)
        snapshot, archives = self.server.snapshot
        selected = registry.selection(ip)
        if self.path == "/index":
            items = snapshot["items"]
            removed = snapshot["removed"]
            if selected is not None:
                items = {addon: item for addon, item in items.items() if addon in selected}
                removed = [addon for addon in removed if addon in selected]
            payload = json.dumps(dict(items=items, removed=removed)).encode()
            self.send_response(200)
            self.send_header("Proof", sign(key, "index", nonce,
                                         hashlib.sha256(payload).hexdigest()))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path in archives:
            matching = {addon for addon, item in snapshot["items"].items()
                        if self.path == "/" + item["digest"]}
            if selected is not None and matching.isdisjoint(selected):
                return self.send_error(404)
            with archives[self.path].open("rb") as stream:
                self.send_response(200)
                self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                self.end_headers()
                while chunk := stream.read(catalog.CHUNK):
                    selected = registry.selection(ip)
                    if (key not in registry.keys(ip)
                            or (selected is not None and matching.isdisjoint(selected))):
                        return
                    self.wfile.write(chunk)
        else:
            self.send_error(404)

    def receive_report(self, registry, ip, nonce, proof):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= history.REPORT_LIMIT:
                return self.send_error(400)
            payload = self.rfile.read(length)
            digest = hashlib.sha256(payload).hexdigest()
            if len(payload) != length or not any(
                    hmac.compare_digest(sign(key, "post", nonce, "/report", digest), proof)
                    for key in registry.keys(ip)):
                return self.send_error(403)
            report = history.validate_report(json.loads(payload))
        except (ValueError, OverflowError):
            return self.send_error(400)
        with self.server.report_lock:
            path = registry.report_path(ip)
            if report["last_sync"] >= registry.report(ip).get("last_sync", 0):
                catalog._write_index(path, report)
        registry.touch(ip)
        self.send_response(204)
        self.end_headers()


class Server(http.server.ThreadingHTTPServer):
    def verify_request(self, request, client):
        request.settimeout(30)
        return ipaddress.ip_address(client[0]) in NETWORK


def serve(ip, key, pair_folder, root):
    sign(key, "check")
    server = Server((address(ip), PORT), Handler)
    server.pairings = Pairings(root, key)
    server.pair_folder = pair_folder
    server.pair_lock = threading.Lock()
    server.pending_clients = set()
    server.report_lock = threading.Lock()
    server.snapshot = dict(items={}, removed=[]), {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def dial_client(server, ip, stop):
    # The Host still answers read-only requests. Only the TCP initiator changes.
    while not stop.is_set():
        try:
            with socket.create_connection((ip, PORT + 1), timeout=8) as conn:
                conn.settimeout(90)
                Handler(conn, conn.getpeername(), server)
        except OSError:
            stop.wait(3)


class ReverseConnections:
    """Keep reverse connections from other known Hosts for their own turn."""
    def __init__(self, ip):
        self.listener = socket.create_server((address(ip), PORT + 1), backlog=16)
        self.allowed = set()
        self.pending = {}

    def configure(self, allowed):
        self.allowed = set(allowed)
        for ip in self.pending.keys() - self.allowed:
            self.pending.pop(ip).close()

    def accept(self, expected):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            conn = self.pending.pop(expected, None)
            if conn is None:
                self.listener.settimeout(max(0.01, deadline - time.monotonic()))
                conn, remote = self.listener.accept()
                ip = remote[0]
                if expected and ip != expected:
                    if ip in self.allowed:
                        if ip in self.pending:
                            self.pending[ip].close()
                        self.pending[ip] = conn
                    else:
                        conn.close()
                    continue
            if not select.select([conn], [], [], 0)[0]:
                return conn
            conn.close()
        raise ConnectionError("Waiting for a reverse connection from this Host")


def fetch(ip, key, route="/index", target=None, size=None, listener=None, report=None):
    pairing = route in {"/pair", "/pair-preapproved"}
    if pairing:
        address(ip)  # Never pair with an unspecified incoming Host.
    # An incoming connection may be from a shared node absent from the local peer list.
    # Authenticate its index with the pairing key even when the address is unknown.
    if listener:
        sock = listener.accept(ip)
        try:
            remote = address(sock.getpeername()[0])
            if ip and remote != address(ip):
                raise ValueError("Unexpected Host address")
        except Exception:
            sock.close()
            raise
        ip = remote
    conn = http.client.HTTPConnection(address(ip), PORT, timeout=20)
    nonce = secrets.token_hex(32)
    try:
        if listener:
            conn.sock = sock
            conn.sock.settimeout(30)
        if pairing:
            conn.timeout = 130 if route == "/pair" else 6
            if listener:
                conn.sock.settimeout(conn.timeout)
            conn.request("GET", route)
            response = conn.getresponse()
            if route == "/pair-preapproved" and response.status == 404:
                return None
            if response.status != 200:
                raise ValueError({403: "Pairing declined or Host needs an update",
                                  408: "Pairing expired", 409: "Host is handling another request"}
                                 .get(response.status, "Pairing unavailable"))
            paired = response.read(65).decode("ascii")
            if not catalog.TOKEN.fullmatch(paired):
                raise ValueError("Invalid pairing response")
            return paired
        if route == "/report":
            payload = json.dumps(report, ensure_ascii=False).encode()
            digest = hashlib.sha256(payload).hexdigest()
            conn.request("POST", route, body=payload,
                         headers={"Nonce": nonce, "Proof": sign(key, "post", nonce, route, digest)})
            return conn.getresponse().status == 204
        if route == "/unpair":
            conn.request("POST", route, headers={"Nonce": nonce, "Proof": sign(key, "post", nonce, route)})
            if conn.getresponse().status != 204:
                raise ValueError("Host did not confirm removal")
            return
        conn.request("GET", route, headers={"Nonce": nonce, "Proof": sign(key, "get", nonce, route)})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("Pairing key rejected" if response.status == 403 else "Host changed, retrying")
        if target is None:
            raw = response.read(8 * 1024**2)
            proof = sign(key, "index", nonce, hashlib.sha256(raw).hexdigest())
            if not hmac.compare_digest(proof, response.getheader("Proof", "")):
                raise ValueError("Host verification failed")
            return json.loads(raw)
        if not 0 < size <= LIMIT or response.length != size:
            raise ValueError("Unexpected package size")
        with target.open("wb") as out:
            while size:
                chunk = response.read(min(size, catalog.CHUNK))
                if not chunk:
                    raise ValueError("Interrupted download")
                out.write(chunk)
                size -= len(chunk)
    finally:
        conn.close()


def finish(iterator):
    while True:
        try:
            next(iterator)
        except StopIteration as done:
            return done.value


def machine():
    arch = platform.machine().lower()
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux") + "-" + (
        "arm64" if arch in ("arm64", "aarch64") else "x64")


def version(value):
    return tuple(int(n) for n in value.split(".")[:3]) if value else ()


def has_native_files(members):
    return any(name.lower().endswith((".so", ".dll", ".dylib", ".pyd", ".exe"))
               or (name.endswith(".whl") and not name.endswith("-none-any.whl"))
               for name, _, _ in members)


def metadata(source, members):
    if source.kind == "extension":
        meta = tomllib.loads((source.path / "blender_manifest.toml").read_text("utf8"))
        minimum, maximum = meta.get("blender_version_min"), meta.get("blender_version_max")
        platforms = meta.get("platforms", [])
    else:
        meta = catalog._legacy_metadata(source.path if source.path.is_file() else source.path / "__init__.py")
        minimum = ".".join(map(str, meta.get("blender", ())))
        maximum, platforms = "", []
    return dict(min=minimum, max=maximum, platforms=platforms, native=has_native_files(members),
                platform=machine(), python=list(sys.version_info[:2]))


def compatible(item, blender):
    if item["platforms"] and machine() not in item["platforms"]:
        return "Unsupported platform"
    if item["native"] and (machine() != item["platform"] or list(sys.version_info[:2]) != item["python"]):
        return "Native dependencies need a local build"
    if tuple(blender) < version(item["min"]) or (item["max"] and tuple(blender) >= version(item["max"])):
        return "Incompatible Blender version"
    return ""


def read(path):
    return json.loads(path.read_bytes()) if path.exists() else {}


def enabled_keys(sources, modules, repositories):
    names_by_root = {catalog._filesystem_path(path): name
                     for name, path in repositories.items()}
    enabled = set(modules)
    return {key for key, source in sources.items()
            if (source.id if source.kind == "legacy" else
                f"bl_ext.{names_by_root.get(source.path.parent)}.{source.id}") in enabled}


def publish(store, sources, options, warnings, allowed=None):
    history = store.root / "history.json"
    known = read(history)
    items, archives = {}, {}
    for key, source in sources.items():
        if allowed is not None and key not in allowed:
            continue
        try:
            if not source.id.isidentifier() or source.id.casefold() == "addon_set_sync":
                continue
            digest, members = finish(store._fingerprint(source))
            info = metadata(source, members)
            finish(store._publish(source, digest, members))
            archive = store.devices / store.device / key / (digest + ".zip")
            archives["/" + digest] = archive
            items[key] = dict(info, id=source.id, name=source.name, kind=source.kind,
                              version=source.version, single=source.path.is_file(),
                              digest=digest, size=archive.stat().st_size, **options.get(key, {}))
            known[key] = str(source.path)
        except Exception as error:
            warnings.append(f"{source.name}: {error}")
    # Never infer removal from an unreadable package or missing repository.
    removed = []
    for key, path in known.items():
        if key not in sources and Path(path).parent.is_dir():
            try:
                Path(path).lstat()
            except FileNotFoundError:
                removed.append(key)
            except OSError:
                pass
    if known != read(history):
        catalog._write_index(history, known)
    return dict(items=items, removed=removed), archives


def ignored_addons(root):
    return read(root / "ignored-addons.json")


def addon_notice(key, name, reason, approval="", verb=""):
    return dict(key=key, name=name, reason=reason, approval=approval, verb=verb)


def receive(store, sources, config, remote, warnings, listener=None):
    actions = []
    ignored = ignored_addons(store.root)
    offered = {}
    writable = {catalog._filesystem_path(path) for path in config.get("writable", [])}
    scope = catalog._id(config["ip"] + ":" + config["key"])
    activity = history.host_activity(store.root, scope)
    seen = activity.get("packages", {})
    packages = dict(seen)
    changed = history.changes()
    for key, item in remote["items"].items():
        try:
            ident, kind, digest = item["id"], item["kind"], item["digest"]
            if (not ident.isidentifier() or ident.casefold() == "addon_set_sync"
                    or kind not in ("legacy", "extension") or key != catalog._id(kind + ":" + ident)
                    or not catalog.TOKEN.fullmatch(digest)):
                raise ValueError("Invalid package identity")
            name = item.get("name") or ident
            name = name[:160] if isinstance(name, str) else ident
            source = sources.get(key)
            protected = source and source.kind == "extension" and source.path.parent not in writable
            past = seen.get(key, {})
            new_revision = past.get("digest") != digest
            entry = dict(digest=digest, name=name, relevant=not protected and key not in ignored,
                         review=bool(not new_revision and past.get("review")))
            packages[key] = entry
            if protected:
                continue
            offered[key] = name
            if key in ignored:
                continue
            if activity and new_revision:
                changed["updated" if past else "installed"].append((key, name))
            owner = config.get("owners", {}).get(key)
            if owner and owner["scope"] != scope:
                warnings.append(addon_notice(key, name, "synced from another Host"))
                continue
            reason = compatible(item, config["blender"])
            if reason:
                warnings.append(addon_notice(key, offered[key], reason))
                continue
            current = finish(store._fingerprint(source))[0] if source else ""
            action = dict(key=key, item=item, current=current, approved=config["manual"] == digest)
            if current != digest:
                received = config["previous"].get(key)
                unchanged = not current or received == current
                if not unchanged:
                    # A local file change alone isn't an update from the Host.
                    entry["review"] = bool(entry["review"] or (owner and not owner["digest"])
                                           or (activity and new_revision)
                                           or (received and received != digest))
                    if not entry["review"] and not action["approved"]:
                        continue
                if action["approved"] or (config["auto"] and unchanged):
                    target = Path(config["run"]) / (digest + ".zip")
                    fetch(config["ip"], config["key"], "/" + digest, target, item["size"], listener)
                    action["download"] = True
                else:
                    reason = "local edits, review first" if not unchanged else "manual install"
                    verb = "Approve update" if source else "Approve install"
                    warnings.append(addon_notice(key, offered[key], reason, digest, verb))
            else:
                entry["review"] = False
            actions.append(action)
        except Exception as error:
            warnings.append(addon_notice(key, item.get("name") or key[:8], str(error)))
    offers = store.root / f"offers-{scope}.json"
    if not offers.exists() or offered != read(offers):
        catalog._write_index(offers, offered)
    for key in remote["removed"]:
        if key in remote["items"]:
            continue
        past = packages.pop(key, None)
        if past and past.get("relevant") and key not in ignored:
            changed["removed"].append((key, past["name"]))
        if key in ignored:
            continue
        owner = config.get("owners", {}).get(key)
        if (key in sources and key in config["managed"]
                and (not owner or owner["scope"] == scope)
                and key not in config.get("alternate_offers", ())):
            source = sources[key]
            if source.kind == "extension" and source.path.parent not in writable:
                continue
            current = finish(store._fingerprint(source))[0]
            if current == config["managed"][key]:
                actions.append(dict(key=key, current=current, remove=True, approved=config["manual"] == key))
            else:
                warnings.append(addon_notice(key, source.name, "locally changed, kept"))
    history.record_host_activity(store.root, scope, activity, packages, changed)
    return actions


class Worker:
    def __init__(self, root):
        self.store = catalog.Catalog(root, "tailscale")
        self.server = None
        self.listener = None
        self.dials = {}

    def reverse(self, config, ip):
        if not config.get("listen"):
            return None
        if self.listener is None:
            self.listener = ReverseConnections(ip)
        self.listener.configure(set(config.get("reverse_hosts", ())) | {config["ip"]})
        return self.listener

    def send_report(self, config, report, listener):
        if report:
            try:
                fetch(config["ip"], config["key"], "/report", listener=listener, report=report)
            except (OSError, ValueError, http.client.HTTPException):
                pass  # The next successful cycle will send the latest retained history.

    def cycle(self, config):
        warnings, status, actions = [], [], []
        connected, offered = False, None
        host_warnings = []
        sources = {key: catalog.Source(**dict(data, path=Path(data["path"])))
                   for key, data in config["sources"].items()}
        ip = address(config["local_ip"]) if config.get("local_ip") else local_ip()
        if config["host"]:
            try:
                if self.server is None or self.server.server_address[0] != ip:
                    if self.server:
                        self.server.shutdown()
                        self.server.server_close()
                    self.server = serve(ip, config["host_key"], Path(config["run"]), self.store.root)
                modules = config.get("enabled_modules")
                allowed = (None if modules is None else
                           enabled_keys(sources, modules, config["module_repos"]))
                self.server.snapshot = publish(self.store, sources, config["options"], host_warnings, allowed)
                destinations = {address(dest) for dest in config.get("dial_clients", [config.get("dial")]) if dest}
                for dest in self.dials.keys() - destinations:
                    self.dials.pop(dest).set()
                for dest in destinations - self.dials.keys():
                    if dest == ip:
                        host_warnings.append("Select a different computer for the reverse connection")
                        continue
                    stop = threading.Event()
                    self.dials[dest] = stop
                    threading.Thread(target=dial_client, args=(self.server, dest, stop), daemon=True).start()
                status.append(f"Host {ip} · {len(self.server.snapshot[1])} shared")
            except Exception as error:
                host_warnings.append(f"Host: {error}")
        if config["client"]:
            try:
                if ip == config["ip"]:
                    raise ValueError("Select another computer")
                listener = self.reverse(config, ip)
                if config.get("pair"):
                    route = "/pair-preapproved" if config.get("preapproved_only") else "/pair"
                    paired = fetch(config["ip"], "", route, listener=listener)
                    return dict(status="Paired with " + config["ip"], paired=paired, warnings=warnings,
                                host_warnings=host_warnings, actions=[])
                if not config["key"]:
                    return dict(status="  /  ".join(status), warnings=warnings, host_warnings=host_warnings, actions=[])
                remote = fetch(config["ip"], config["key"], listener=listener)
                connected = True
                offered = len(remote["items"])
                self.send_report(config, config.get("report"), listener)
                actions = receive(self.store, sources, config, remote, warnings, listener)
                status.append(f"Client · {len(remote['items'])} on Host")
            except Exception as error:
                warnings.append(f"Pairing: {error}" if config.get("pair") else f"Client: {error} · retrying")
        return dict(status="  /  ".join(status), warnings=warnings, actions=actions,
                    host_warnings=host_warnings, connected=connected, offered=offered)

    def leave(self, config):
        try:
            listener = self.reverse(config, (config.get("local_ip") or local_ip())) if config["listen"] else None
            fetch(config["ip"], config["key"], "/unpair", listener=listener)
            message = "Unpaired from Host"
        except Exception:
            message = "Unpaired locally. Remove this Client on the Host if still listed."
        return dict(status=message, warnings=[], actions=[], left=True)


if __name__ == "__main__":
    root = Path(sys.argv[1])
    worker = Worker(root.parent)
    for line in sys.stdin.buffer:
        try:
            config = read(root / "request.json")
            (root / "request.json").unlink()
            result = worker.leave(config) if config.get("leave") else worker.cycle(config)
        except Exception as error:
            result = dict(status="Retrying in 30 seconds", warnings=[str(error)], actions=[])
        catalog._write_index(root / "result.json", result)

