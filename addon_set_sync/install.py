# SPDX-License-Identifier: GPL-3.0-or-later
"""Validate in a private staging directory before swapping anything on disk."""
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import zipfile

if __package__:
    from . import catalog, peer
else:
    import catalog
    import peer


def unpack(archive, folder, item):
    ident = item["id"]
    if not ident.isidentifier() or ident.casefold() == "addon_set_sync":
        raise ValueError("Invalid add-on ID")
    package = folder / (ident + (".py" if item["single"] else ""))
    extension = item["kind"] == "extension"
    root = package if extension else folder
    seen, total = set(), 0
    with zipfile.ZipFile(archive) as z:
        for member in z.infolist():
            parts = member.filename.split("/")
            total += member.file_size
            if (total > peer.LIMIT or len(seen) >= 100000 or member.filename.casefold() in seen
                    or stat.S_ISLNK(member.external_attr >> 16)
                    or any(not p or p.endswith((" ", ".")) or catalog._ignored(p)
                           or re.search(r'[\\:<>"|?*\x00-\x1f]', p)
                           or re.fullmatch(r'(?i)(com[0-9]|lpt[0-9]|aux|nul|con|prn)(\..*)?', p)
                           for p in parts)
                    or (not extension and parts[0] != package.name)):
                raise ValueError("Unsafe or oversized package")
            seen.add(member.filename.casefold())
            dest = root.joinpath(*parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(member) as src, dest.open("xb") as out:
                while chunk := src.read(catalog.CHUNK):
                    out.write(chunk)
    found = catalog.discover([], [folder]) if extension else catalog.discover([folder], [])
    key = catalog._id(item["kind"] + ":" + ident)
    if key not in found or (not item["single"] and not (package / "__init__.py").is_file()):
        raise ValueError("Incomplete or mismatched package")
    source = found[key]
    digest, members = peer.finish(catalog.Catalog(folder, "verify")._fingerprint(source))
    if digest != item["digest"]:
        raise ValueError("Package failed integrity check")
    return package, peer.metadata(source, members)


def swap(action, source, root, run, blender, *, before_replace=None):
    root = catalog._filesystem_path(root)
    root.mkdir(parents=True, exist_ok=True)
    if not catalog._folder(root):
        raise ValueError("Linked install directory")
    item = action.get("item")
    old_members = []
    if source:
        old = source.path
        if old.parent.resolve() != root.resolve() or not catalog._regular(old.lstat()) or old.is_symlink():
            raise ValueError("Custom or linked installation, kept")
        digest, old_members = peer.finish(catalog.Catalog(root, "check")._fingerprint(source))
        if digest != action["current"]:
            raise ValueError("Local files changed, retrying")
    elif action["current"] or not item:
        raise ValueError("Local installation changed")
    with tempfile.TemporaryDirectory(dir=root, prefix=".addon-stage-") as tmp:
        if item:
            package, meta = unpack(run / (item["digest"] + ".zip"), Path(tmp), item)
            reason = peer.compatible(meta, blender)
            if reason:
                raise ValueError(reason)
            dest = root / package.name
            if source and old.name != dest.name:
                raise ValueError("Package layout changed, kept")
            if not source and (os.path.lexists(dest) or os.path.lexists(root / item["id"])
                               or os.path.lexists(root / (item["id"] + ".py"))):
                raise ValueError("Destination already in use")
        if before_replace is not None:
            before_replace(meta["native"] or peer.has_native_files(old_members))
        backup = None
        if source:
            recovery = root / ".addon-set-sync-backups"
            recovery.mkdir(exist_ok=True)
            if not catalog._folder(recovery):
                raise ValueError("Linked recovery directory")
            backup = recovery / str(time.time_ns()) / old.name
            backup.parent.mkdir()
            os.replace(old, backup)
        try:
            if item:
                os.replace(package, dest)
        except Exception:
            if backup:
                os.replace(backup, old)
            raise
        return backup


def restore_backup(source, backup):
    """Restore an earlier install without discarding the current files until it succeeds."""
    current = source.path
    failed_update = backup.parent / "failed-update"
    failed_update.mkdir()
    replacement = failed_update / current.name
    os.replace(current, replacement)
    try:
        os.replace(backup, current)
    except OSError:
        os.replace(replacement, current)
        raise

