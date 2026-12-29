# SPDX-License-Identifier: GPL-3.0-or-later

from dataclasses import dataclass
from datetime import datetime, timezone
import ast
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import tomllib
import zipfile


CHUNK = 1024 * 1024
CODE_EXTENSIONS = {
    ".py", ".toml", ".json", ".js", ".ts", ".html", ".css", ".glsl", ".osl", ".txt",
    ".md", ".yaml", ".yml", ".c", ".cpp", ".h", ".sh", ".bat", ".ps1", ".xml", ".ini",
}
PRIVATE_NAMES = {
    "__macosx", "__pycache__", "node_modules", "thumbs.db", "desktop.ini",
    "userpref.blend", "preferences.json", "credentials.json", "api_keys.json",
}
TOKEN = re.compile(r"[0-9a-f]{64}\Z")
# myDrive's Syncthing engine skips its temporary-file names during scans.
TEMP_PREFIX = ("~syncthing~" if os.name == "nt" else ".syncthing.") + "addon-catalog-"


@dataclass(frozen=True)
class Source:
    kind: str
    name: str
    id: str
    version: str
    path: Path

    @property
    def key(self):
        return _id(f"{self.kind}:{self.id}")


@dataclass(frozen=True)
class Entry:
    device: str
    name: str
    package_id: str
    version: str
    key: str
    digest: str
    archive: Path
    size: int
    previous: Path | None

    @property
    def identity(self):
        return self.archive.parent.parent.name + "/" + self.key

    @property
    def ready(self):
        try:
            return self.archive.stat().st_size == self.size and zipfile.is_zipfile(self.archive)
        except OSError:
            return False


def _id(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _filesystem_path(path):
    absolute = os.path.abspath(path)
    if os.name == "nt" and not absolute.startswith("\\\\?\\"):
        if absolute.startswith("\\\\"):
            absolute = "\\\\?\\UNC\\" + absolute[2:]
        else:
            absolute = "\\\\?\\" + absolute
    return Path(absolute)


def _regular(info):
    return not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _folder(path):
    info = path.lstat()
    return _regular(info) and stat.S_ISDIR(info.st_mode)


def _ignored(name):
    value = name.casefold()
    return (value.startswith(".") or value in PRIVATE_NAMES
            or value.endswith((".pyc", ".pyo", ".tmp", ".part", ".log", ".blend1", ".pem", ".key", "~"))
            or ".sync-conflict-" in value)


def _legacy_metadata(path):
    try:
        tree = ast.parse(path.read_bytes(), filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return None
    for node in tree.body:
        names = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(name, ast.Name) and name.id == "bl_info" for name in names):
            try:
                value = ast.literal_eval(node.value)
            except (TypeError, ValueError):
                return {}
            return value if isinstance(value, dict) else {}
    return None


def discover(legacy_roots, extension_roots):
    sources = {}
    for root in dict.fromkeys(map(_filesystem_path, extension_roots)):
        if not root.is_dir():
            continue
        for folder in sorted(root.iterdir()):
            try:
                if _ignored(folder.name) or not _folder(folder):
                    continue
                manifest = tomllib.loads((folder / "blender_manifest.toml").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            identifier = manifest.get("id")
            if manifest.get("type") != "add-on" or not isinstance(identifier, str) or identifier == "addon_set_sync":
                continue
            source = Source("extension", str(manifest.get("name") or identifier), identifier,
                            str(manifest.get("version") or ""), folder)
            sources.setdefault(source.key, source)
    for root in dict.fromkeys(map(_filesystem_path, legacy_roots)):
        if not root.is_dir():
            continue
        for path in sorted(root.iterdir()):
            if _ignored(path.name) or path.stem == "addon_set_sync":
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if not _regular(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                entry, identifier = path / "__init__.py", path.name
            elif stat.S_ISREG(info.st_mode) and path.suffix == ".py":
                entry, identifier = path, path.stem
            else:
                continue
            meta = _legacy_metadata(entry)
            if meta is None:
                continue
            version = meta.get("version", "")
            if isinstance(version, (list, tuple)):
                version = ".".join(map(str, version))
            source = Source("legacy", str(meta.get("name") or identifier), identifier,
                            str(version), path)
            sources.setdefault(source.key, source)
    return sources


def _walk_error(error):
    raise error


def files(source):
    if source.path.is_file():
        yield source.path.name, source.path
        return
    prefix = Path(source.path.name) if source.kind == "legacy" else Path()
    for root, dirs, names in os.walk(source.path, onerror=_walk_error):
        root = Path(root)
        dirs[:] = sorted(name for name in dirs
                         if not _ignored(name) and _folder(root / name))
        for name in sorted(names):
            path = root / name
            if not _ignored(name):
                info = path.lstat()
                if _regular(info) and stat.S_ISREG(info.st_mode):
                    yield (prefix / path.relative_to(source.path)).as_posix(), path


def _stamp(info):
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)


class Catalog:
    def __init__(self, folder, device):
        self.root = _filesystem_path(folder)
        if not self.root.is_dir():
            raise OSError("The myDrive catalog folder is unavailable")
        self.devices = self.root / "publishers"
        self.device_name = device
        self.device = _id(device.casefold())
        self._cache = {}

    def _fingerprint(self, source):
        digest = hashlib.sha256()
        members = []
        for name, path in files(source):
            stamp = _stamp(path.stat())
            cached = self._cache.get(path)
            if cached is not None and cached[0] == stamp:
                file_digest = cached[1]
            else:
                value = hashlib.sha256()
                with path.open("rb") as data:
                    for chunk in iter(lambda: data.read(CHUNK), b""):
                        value.update(chunk)
                        yield
                if _stamp(path.stat()) != stamp:
                    raise OSError(f"{path.name} changed while publishing")
                file_digest = value.digest()
                self._cache[path] = stamp, file_digest
            digest.update(name.encode("utf-8") + b"\0" + file_digest)
            members.append((name, path, stamp))
            yield
        if not members:
            raise ValueError("No files in add-on")
        return digest.hexdigest(), members

    @staticmethod
    def _write_zip(target, members):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                    dir=target.parent, prefix=TEMP_PREFIX, suffix=".tmp", delete=False) as output:
                temporary = Path(output.name)
            with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                for name, path, stamp in members:
                    with path.open("rb") as original, archive.open(name, "w", force_zip64=True) as entry:
                        for chunk in iter(lambda: original.read(CHUNK), b""):
                            entry.write(chunk)
                            yield
                    if _stamp(path.stat()) != stamp:
                        raise OSError(f"{path.name} changed while publishing")
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _publish(self, source, digest, members):
        folder = self.devices / self.device / source.key
        folder.mkdir(parents=True, exist_ok=True)
        index = folder / "latest.json"
        previous = _read_index(index)
        archive = folder / (digest + ".zip")
        if not archive.is_file():
            yield from self._write_zip(archive, members)
        if previous.get("digest") == digest and previous.get("size") == archive.stat().st_size:
            return False
        last = previous.get("digest")
        if last == digest:
            last = previous.get("previous")
        _write_index(index, {
            "device": self.device_name, "name": source.name,
            "id": source.id, "version": source.version, "digest": digest,
            "size": archive.stat().st_size, "previous": last,
            "updated": datetime.now(timezone.utc).isoformat(),
        })
        return True

    def sync(self, sources, *, publish, receive):
        entries = self.entries() if receive else []
        local = {}
        issues = []
        published = 0
        incoming = {entry.key for entry in entries}
        for key, source in sources.items():
            if not (publish or key in incoming):
                continue
            try:
                digest, members = yield from self._fingerprint(source)
                local[key] = digest
                if publish and (yield from self._publish(source, digest, members)):
                    published += 1
            except (OSError, ValueError) as error:
                issues.append(f"{source.name}: {error}")
            yield
        return entries, local, published, issues

    def entries(self):
        entries = []
        for filename in self.devices.glob("*/*/latest.json"):
            device, key = filename.parent.parent.name, filename.parent.name
            if device == self.device or not TOKEN.fullmatch(device) or not TOKEN.fullmatch(key):
                continue
            meta = _read_index(filename)
            digest, old = meta.get("digest"), meta.get("previous")
            if not isinstance(digest, str) or not TOKEN.fullmatch(digest):
                continue
            if (type(meta.get("size")) is not int or meta["size"] <= 0
                    or not all(isinstance(meta.get(k), str)
                               for k in ("device", "name", "id", "version"))):
                continue
            previous = (filename.parent / (old + ".zip")
                        if isinstance(old, str) and TOKEN.fullmatch(old) else None)
            entries.append(Entry(
                meta["device"], meta["name"], meta["id"], meta["version"], key, digest,
                filename.parent / (digest + ".zip"), meta["size"], previous))
        return sorted(entries, key=lambda item: (item.name.casefold(), item.device.casefold()))


def _read_index(path):
    try:
        with path.open("rb") as stream:
            data = json.loads(stream.read(65536))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_index(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=TEMP_PREFIX, suffix=".tmp", mode="w",
                encoding="utf-8", delete=False) as output:
            temporary = Path(output.name)
            json.dump(data, output, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _code_text(content):
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _read_code_from_zip(path):
    text = {}
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if Path(info.filename).suffix.lower() in CODE_EXTENSIONS and info.file_size <= 2 * CHUNK:
                value = _code_text(archive.read(info))
                if value is not None:
                    text[info.filename] = value
    return text


def review(entry, installed=None):
    current = _read_code_from_zip(entry.archive)
    before = {}
    baseline = "New add-on"
    if installed is not None:
        for name, path in files(installed):
            if path.suffix.lower() in CODE_EXTENSIONS and path.stat().st_size <= 2 * CHUNK:
                value = _code_text(path.read_bytes())
                if value is not None:
                    before[name] = value
        baseline = "Compared with your installed copy"
    elif entry.previous is not None and entry.previous.is_file():
        before = _read_code_from_zip(entry.previous)
        baseline = "Compared with the previous published revision"
    changed = sorted(k for k in before.keys() | current.keys() if before.get(k) != current.get(k))
    lines = []
    for name in changed:
        diff = difflib.unified_diff(
            before.get(name, "").splitlines(keepends=True),
            current.get(name, "").splitlines(keepends=True),
            "a/" + name if name in before else "/dev/null",
            "b/" + name if name in current else "/dev/null",
        )
        for line in diff:
            lines.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    patch = "".join(lines)
    return baseline, changed, patch, {name: current[name] for name in changed if name in current}
