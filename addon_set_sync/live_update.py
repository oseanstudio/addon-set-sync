# SPDX-License-Identifier: GPL-3.0-or-later
"""Reload a synced Python add-on while keeping its Blender preferences."""
import importlib
import importlib.util
from pathlib import Path
import sys

import addon_utils
import bpy

from . import install

_failed_revisions = {}
_failed_unloads = {}


def forget_modules(module, source):
    # Blender's extension installer also clears the package and its descendants
    # before re-enabling. Removing the parent attribute prevents a stale import.
    previous = sys.modules.get(module)
    for name in tuple(sys.modules):
        if name == module or name.startswith(module + "."):
            sys.modules.pop(name, None)
    parent_name, _, name = module.rpartition(".")
    parent = sys.modules.get(parent_name)
    if parent is not None and previous is not None and vars(parent).get(name) is previous:
        delattr(parent, name)
    if source.path.is_file():
        # A single-file add-on can still have bytecode beside the replaced file.
        Path(importlib.util.cache_from_source(str(source.path))).unlink(missing_ok=True)
    importlib.invalidate_caches()


def enable(module, persistent):
    errors = []
    loaded = addon_utils.enable(module, default_set=False, persistent=persistent, handle_error=errors.append)
    if loaded is None or not getattr(loaded, "__addon_enabled__", False):
        raise RuntimeError(str(errors[-1]) if errors else "Blender did not enable the add-on")


def update(action, source, target, run, module, keep_enabled):
    """Replace a running add-on, returning whether it was reloaded or needs a restart."""
    revision = (module, action["item"]["digest"])
    for message in (_failed_revisions.get(revision), _failed_unloads.get(module)):
        if message:
            raise RuntimeError(message)

    loaded = sys.modules.get(module)
    active = getattr(loaded, "__addon_enabled__", False)
    persistent = getattr(loaded, "__addon_persistent__", False)
    previous_path = getattr(loaded, "__file__", None)
    expected_path = source.path if source.path.is_file() else source.path / "__init__.py"
    if loaded is not None and (not previous_path or not Path(previous_path).samefile(expected_path)):
        raise ValueError("A different copy of this add-on is loaded")

    native = unloaded = False

    def before_replace(has_native_files):
        nonlocal native, unloaded
        native = has_native_files
        if active and bpy.app.is_job_running("RENDER"):
            raise RuntimeError("Waiting for the render to finish before updating")
        if not active or native:
            return
        errors = []
        addon_utils.disable(module, default_set=False, refresh_handled=True, handle_error=errors.append)
        if errors:
            message = f"Could not unload the add-on. Restart Blender to try again. {errors[-1]}"
            _failed_unloads[module] = message
            raise RuntimeError(message)
        unloaded = True

    try:
        backup = install.swap(action, source, target, run, bpy.app.version, before_replace=before_replace)
    except Exception as error:
        if unloaded:
            try:
                enable(module, persistent)
            except Exception as recovery_error:
                message = f"Could not resume the add-on. Restart Blender. {recovery_error}"
                _failed_unloads[module] = message
                raise RuntimeError(message) from error
        raise

    if native:
        return False, bool(loaded and keep_enabled)

    try:
        forget_modules(module, source)
        if unloaded and keep_enabled:
            enable(module, persistent)
            return True, False
    except Exception as error:
        try:
            install.restore_backup(source, backup)
            forget_modules(module, source)
            if unloaded:
                enable(module, persistent)
        except Exception as recovery_error:
            message = f"Could not reload or restore the add-on. Restart Blender. {recovery_error}"
            _failed_unloads[module] = message
            raise RuntimeError(message) from error
        message = f"Could not reload the update. Kept the previous version. {error}"
        _failed_revisions[revision] = message
        raise RuntimeError(message) from error
    return False, False
