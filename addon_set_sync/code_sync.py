# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unicodedata
from dataclasses import dataclass


CHUNK_SIZE = 1024 * 1024
IGNORED_NAMES = {"__pycache__", "node_modules", "thumbs.db", "desktop.ini"}
IGNORED_SUFFIXES = (".pyc", ".pyo", ".part", ".tmp", ".swp", "~")


@dataclass(frozen=True)
class FileVersion:
    relative: Path
    digest: str


@dataclass(frozen=True)
class SyncResult:
    copied: int
    removed: int
    issues: list[str]


def _path_key(path):
    return unicodedata.normalize("NFC", path.as_posix()).casefold()


def _is_link(info):
    return (stat.S_ISLNK(info.st_mode) or
            bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _hash_file(path, before):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            digest.update(chunk)
            yield
    if _signature(path.lstat()) != _signature(before):
        raise OSError(f"File changed during sync: {path.name}")
    return digest.hexdigest()


def _raise_walk_error(error):
    raise error


def _ignore(name):
    name = name.casefold()
    return (name.startswith(".") or name in IGNORED_NAMES or
            name.endswith(IGNORED_SUFFIXES) or ".sync-conflict-" in name)


class FolderPair:
    def __init__(self, local, shared, state_dir):
        self.local = Path(local).resolve(strict=True)
        self.shared = Path(shared).resolve(strict=True)
        local_key = _path_key(self.local).rstrip("/")
        shared_key = _path_key(self.shared).rstrip("/")
        if (local_key == shared_key or local_key.startswith(shared_key + "/")
                or shared_key.startswith(local_key + "/")):
            raise ValueError("Choose two separate folders outside each other")
        for root in (self.local, self.shared):
            self._check_root(root)
        pair_id = hashlib.sha256(
            json.dumps(sorted([local_key, shared_key])).encode()).hexdigest()
        self._state_file = Path(state_dir) / (pair_id + ".json")
        self.recovery_folder = self._state_file.parent / "recovery" / pair_id
        try:
            self._baseline = json.loads(self._state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._baseline = {}
        self._cache = {}

    @staticmethod
    def _check_root(root):
        info = root.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Sync folder is unavailable: {root}")

    def _scan(self, root, cache, skip_carried_data):
        files = {}
        collisions = set()
        for parent, dirs, names in os.walk(root, onerror=_raise_walk_error):
            parent = Path(parent)
            self._check_root(parent)
            dirs[:] = [
                name for name in dirs if not _ignore(name)
                and not (skip_carried_data and parent == root and name == "data")
                and not _is_link((parent / name).lstat())
            ]
            for name in names:
                if _ignore(name):
                    continue
                path = parent / name
                info = path.lstat()
                if _is_link(info) or not stat.S_ISREG(info.st_mode):
                    continue
                relative = path.relative_to(root)
                key = _path_key(relative)
                if key in files:
                    collisions.add(key)
                    continue
                signature = _signature(info)
                cached = self._cache.get(path)
                if cached is not None and cached[0] == signature:
                    digest = cached[1]
                else:
                    digest = yield from _hash_file(path, info)
                cache[path] = (signature, digest)
                files[key] = FileVersion(relative, digest)
                yield
        return files, collisions

    def _file_path(self, root, relative, *, create_parents=False):
        self._check_root(root)
        parent = root
        for part in relative.parts[:-1]:
            parent /= part
            if create_parents:
                parent.mkdir(exist_ok=True)
            self._check_root(parent)
        return parent / relative.name

    def _copy(self, source_root, version, target_root, previous):
        source = self._file_path(source_root, version.relative)
        source_info = source.lstat()
        if _is_link(source_info) or not stat.S_ISREG(source_info.st_mode):
            raise OSError("Source changed during sync")
        target = self._file_path(target_root, version.relative, create_parents=True)
        try:
            before = target.lstat()
        except FileNotFoundError:
            before = None
        if before is None:
            if previous is not None:
                raise OSError("Destination was removed during sync")
        else:
            if previous is None or _is_link(before) or not stat.S_ISREG(before.st_mode):
                raise OSError("Destination changed during sync")
            current = yield from _hash_file(target, before)
            if current != previous.digest:
                raise OSError("Destination changed during sync")

        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".addon-sync-",
                                             delete=False) as output:
                temp = Path(output.name)
                digest = hashlib.sha256()
                with source.open("rb") as input_file:
                    for chunk in iter(lambda: input_file.read(CHUNK_SIZE), b""):
                        output.write(chunk)
                        digest.update(chunk)
                        yield
            if (digest.hexdigest() != version.digest or
                    _signature(source.lstat()) != _signature(source_info)):
                raise OSError("Source changed during sync")
            shutil.copymode(source, temp)
            self._file_path(target_root, version.relative)
            if before is None:
                if os.path.lexists(target):
                    raise OSError("Destination was created during sync")
            elif _signature(target.lstat()) != _signature(before):
                raise OSError("Destination changed during sync")
            os.replace(temp, target)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def _save_baseline(self, baseline):
        if self._baseline == baseline:
            return
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self._state_file.parent,
                    delete=False) as output:
                temporary = Path(output.name)
                json.dump(baseline, output)
            os.replace(temporary, self._state_file)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self._baseline = baseline

    def _archive_removal(self, existing_root, removed_root, version):
        existing = self._file_path(existing_root, version.relative)
        before = existing.lstat()
        self._check_root(removed_root)
        missing = removed_root / version.relative
        if os.path.lexists(missing):
            raise OSError("File reappeared during sync")
        self.recovery_folder.mkdir(parents=True, exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="removed-", dir=self.recovery_folder))
        yield from self._copy(existing_root, version, backup, None)
        self._check_root(removed_root)
        self._file_path(existing_root, version.relative)
        if os.path.lexists(missing) or _signature(existing.lstat()) != _signature(before):
            raise OSError("File changed during sync")
        existing.unlink()

    def sync(self):
        """Yield between files and chunks so Blender can continue drawing."""
        for root in (self.local, self.shared):
            self._check_root(root)
        carried = any((root / "data" / "addonset.json").is_file()
                      for root in (self.local, self.shared))
        cache = {}
        local, local_collisions = yield from self._scan(self.local, cache, carried)
        shared, shared_collisions = yield from self._scan(self.shared, cache, carried)
        self._cache = cache
        collisions = local_collisions | shared_collisions
        baseline = {}
        issues = []
        copied = 0
        removed = 0
        for key in sorted(local.keys() | shared.keys()):
            left, right = local.get(key), shared.get(key)
            old = self._baseline.get(key)
            name = (left or right).relative.as_posix()
            if old is not None:
                baseline[key] = old
            if (key in collisions or
                    (left and right and left.relative.as_posix() != right.relative.as_posix())):
                issues.append(f"Path spelling conflict: {name}")
            elif left and right and left.digest == right.digest:
                baseline[key] = left.digest
            elif (left is None or right is None) and old is not None:
                version = left or right
                if version.digest != old:
                    issues.append(f"Removed on one side and edited on the other: {name}")
                else:
                    existing_root, removed_root = (
                        (self.local, self.shared) if left else (self.shared, self.local))
                    try:
                        yield from self._archive_removal(existing_root, removed_root, version)
                    except OSError as error:
                        issues.append(f"{name}: {error.strerror or str(error)}")
                    else:
                        baseline.pop(key)
                        removed += 1
            elif left and right and old not in (left.digest, right.digest):
                issues.append(f"Both copies changed: {name}")
            else:
                if right is None or (right.digest == old and left is not None):
                    source, version, target, previous = self.local, left, self.shared, right
                else:
                    source, version, target, previous = self.shared, right, self.local, left
                try:
                    yield from self._copy(source, version, target, previous)
                except OSError as error:
                    issues.append(f"{name}: {error.strerror or str(error)}")
                else:
                    baseline[key] = version.digest
                    copied += 1
            yield
        self._save_baseline(baseline)
        return SyncResult(copied, removed, issues)
