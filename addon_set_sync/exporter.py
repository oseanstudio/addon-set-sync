# SPDX-License-Identifier: GPL-3.0-or-later
#
# Export the set of enabled add-ons/extensions into a portable installer zip.
#
# The output zip is itself a valid Blender extension: this tool's own package
# files live at the zip root, and the collected data under data/:
#   data/addonset.json                  - the manifest
#   data/bundled/legacy/<name>/...      - legacy add-ons copied from scripts/addons
#   data/bundled/extensions/<repo>/<pkg>/... - extensions installed from disk
#
# Classification of every enabled module:
#   remote      installed from an online repository (e.g. extensions.blender.org)
#               -> recorded as "install from repository" (nothing bundled)
#   local_ext   extension installed from disk -> bundled
#   legacy      classic add-on in scripts/addons -> bundled
#   builtin     ships with Blender -> enable-only (nothing bundled)

import json
import os
import socket
import zipfile
from datetime import datetime

import addon_utils
import bpy

from . import common

# Add-ons that are part of Blender's extension infrastructure itself.
SKIP_MODULES = {"bl_pkg"}

FORMAT_VERSION = 1


def _iter_package_files(base, exclude_top_dirs=()):
    """Yield (abs_path, arc_rel_path) for files under *base*, skipping junk."""
    for root, dirs, files in os.walk(base):
        rel_root = os.path.relpath(root, base)
        top = "" if rel_root == "." else rel_root.split(os.sep)[0]
        dirs[:] = sorted(
            d for d in dirs
            if d not in common.IGNORED_DIRS and not d.startswith(".")
        )
        if rel_root == ".":
            dirs[:] = [d for d in dirs if d not in exclude_top_dirs]
        for f in sorted(files):
            if f in common.IGNORED_FILES or f.endswith(".pyc"):
                continue
            full = os.path.join(root, f)
            arc = os.path.relpath(full, base).replace(os.sep, "/")
            if rel_root == "." and f.startswith("."):
                continue
            yield full, arc


def _module_map():
    return {m.__name__: m for m in addon_utils.modules()}


def _entry_display_name(entry, repo_dir=None, mods=None):
    """Best-effort human readable name for a manifest entry."""
    pkg_id = entry.get("package_id")
    if pkg_id and repo_dir:
        meta = common.read_package_meta(os.path.join(repo_dir, pkg_id))
        name = meta.get("name")
        if name:
            entry["version"] = str(meta.get("version", ""))
            entry["blender_min"] = str(meta.get("blender_version_min", ""))
            return name
    info = common.module_bl_info(entry["module"])
    if info.get("name"):
        entry["version"] = ".".join(str(v) for v in info.get("version", ()) if isinstance(v, int))
        return info["name"]
    return pkg_id or entry["module"]


def collect(context, include_prefs):
    """Build manifest entries for every enabled add-on.

    Returns (entries, warnings, bundle_sources) where bundle_sources is a list
    of (abs_source_path, arc_path_inside_data_dir).
    """
    mods = _module_map()
    entries = []
    warnings = []
    bundles = []

    for module in sorted(common.enabled_modules(context)):
        if module in SKIP_MODULES:
            continue
        if common.is_self_module(module):
            continue

        entry = {"module": module, "kind": None, "name": module}

        if module.startswith("bl_ext."):
            parts = module.split(".")
            if len(parts) < 3:
                warnings.append("Skipped %r (malformed extension module name)" % module)
                continue
            repo_module, pkg_id = parts[1], ".".join(parts[2:])
            repo = common.find_repo(context, repo_module)
            if repo is None:
                warnings.append(
                    "Skipped %r (repository %r not found; it may have been removed)"
                    % (module, repo_module))
                continue
            entry.update({
                "package_id": pkg_id,
                "repo_module": repo_module,
                "repo_name": repo.name,
                "official": repo_module == common.OFFICIAL_REPO_MODULE,
            })
            repo_dir = common.repo_directory(repo)
            if getattr(repo, "source", "USER") == "SYSTEM":
                entry["kind"] = "builtin_ext"
            elif common.repo_is_remote(repo):
                entry["kind"] = "remote"
                entry["remote_url"] = repo.remote_url
            else:
                src = os.path.join(repo_dir, pkg_id)
                if not os.path.isdir(src):
                    warnings.append(
                        "Skipped %r (package folder not found: %s)" % (module, src))
                    continue
                entry["kind"] = "local_ext"
                arc_base = "bundled/extensions/%s/%s" % (repo_module, pkg_id)
                entry["bundled"] = arc_base
                bundles.append((src, arc_base))
            entry["name"] = _entry_display_name(entry, repo_dir=repo_dir)
        else:
            mod = mods.get(module)
            mod_file = getattr(mod, "__file__", "") if mod else ""
            if mod is None or not mod_file:
                # Listed as enabled but not installed anymore (stale entry).
                info = common.module_bl_info(module)
                if info:
                    entry["kind"] = "builtin"  # not scannable: assume bundled with Blender
                    entry["name"] = info.get("name") or module
                else:
                    warnings.append(
                        "Skipped %r (module not found; stale preference entry)" % module)
                    continue
            elif common.is_under_system(mod_file):
                entry["kind"] = "builtin"
                entry["name"] = _entry_display_name(entry)
            else:
                entry["kind"] = "legacy"
                entry["name"] = _entry_display_name(entry)
                if os.path.basename(mod_file) == "__init__.py":
                    src = os.path.dirname(mod_file)  # package-style add-on
                else:
                    src = mod_file  # single .py file add-on
                arc_base = "bundled/legacy/" + os.path.basename(os.path.abspath(src))
                entry["bundled"] = arc_base
                bundles.append((src, arc_base))

        entries.append(entry)

    prefs = snapshot_prefs(context, [e["module"] for e in entries]) if include_prefs else {}
    return entries, warnings, bundles, prefs


def _json_safe(val):
    """Convert RNA property values to JSON-serializable ones.

    Handles mathutils Color/Vector/Euler (returned by color and array
    properties) by turning them into plain lists.  Returns None for
    anything that cannot be represented safely.
    """
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, (list, tuple)):
        return [_json_safe(v) for v in val]
    if hasattr(val, "__iter__"):  # mathutils Color / Vector / Euler, arrays
        try:
            return [_json_safe(v) for v in val]
        except Exception:
            return None
    return None


def snapshot_prefs(context, modules):
    """Serialize simple AddonPreferences values for *modules*."""
    out = {}
    for module in modules:
        try:
            ad = context.preferences.addons[module]
            prefs = ad.preferences
        except Exception:
            continue
        if prefs is None:
            continue
        data = {}
        try:
            props = prefs.bl_rna.properties
        except Exception:
            continue
        for p in props:
            ident = p.identifier
            if ident in {"rna_type", "bl_idname"}:
                continue
            try:
                if getattr(p, "is_skip_save", False):
                    continue
                ptype = p.type
                if ptype not in {"STRING", "BOOLEAN", "INT", "FLOAT", "ENUM"}:
                    continue
                is_flag = ptype == "ENUM" and getattr(p, "is_enum_flag", False)
                val = getattr(prefs, ident)
            except Exception:
                continue
            if is_flag:
                try:
                    val = sorted(val)
                except Exception:
                    continue
            else:
                val = _json_safe(val)
            if val is None:
                continue
            data[ident] = val
        if data:
            out[module] = data
    return out


def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(
            "%s = %s" % (_toml_value(key), _toml_value(value))
            for key, value in v.items()) + " }"
    return '"%s"' % str(v).replace('\\', '\\\\').replace('"', '\\"')


def bumped_manifest_toml(pkg_dir):
    """Rebuild blender_manifest.toml with a date-based version so reinstalling
    an export on a machine that already has the tool upgrades cleanly."""
    meta = dict(common.read_package_meta(pkg_dir))
    now = datetime.now()
    meta["version"] = "%d.%d.%d" % (now.year, now.month, now.day)
    order = [
        "schema_version", "id", "version", "name", "tagline", "maintainer",
        "type", "blender_version_min", "license", "copyright", "permissions",
        "website", "tags", "platforms",
    ]
    lines = []
    for key in order + [k for k in meta if k not in order]:
        if key in meta:
            lines.append("%s = %s" % (key, _toml_value(meta[key])))
    return "\n".join(lines) + "\n"


def export_zip(context, out_path, include_prefs=True):
    """Write the portable installer zip.  Returns a summary dict."""
    entries, warnings, bundles, prefs = collect(context, include_prefs)

    pkg_dir = common.self_dir()
    manifest = {
        "format": FORMAT_VERSION,
        "created": datetime.now().isoformat(timespec="seconds"),
        "source_host": socket.gethostname(),
        "source_blender": list(bpy.app.version),
        "source_blender_version_string": bpy.app.version_string,
        "addons": entries,
    }
    if prefs:
        manifest["preferences"] = prefs

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    tmp_path = out_path + ".part"

    with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # 1. This tool's own package at the zip root (makes the zip a valid
        #    extension that can be installed with "Install from Disk").
        for full, arc in _iter_package_files(pkg_dir, exclude_top_dirs={"data"}):
            if arc == "blender_manifest.toml":
                continue  # written below with a bumped version
            if arc == "catalog_setup.json":
                continue  # machine-specific catalog settings
            zf.write(full, arc)
        zf.writestr("blender_manifest.toml", bumped_manifest_toml(pkg_dir))

        # 2. The manifest.
        zf.writestr("data/" + common.MANIFEST_NAME,
                    json.dumps(manifest, indent=1, ensure_ascii=False))

        # 3. Bundled add-on files.
        for src, arc_base in bundles:
            if os.path.isfile(src):
                zf.write(src, "data/" + arc_base)
            else:
                for full, rel in _iter_package_files(src):
                    zf.write(full, "data/%s/%s" % (arc_base, rel))

    os.replace(tmp_path, out_path)

    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    counts = {}
    for e in entries:
        counts[e["kind"]] = counts.get(e["kind"], 0) + 1
    return {
        "path": out_path,
        "size_mb": size_mb,
        "counts": counts,
        "entries": entries,
        "warnings": warnings,
        "prefs_included": bool(prefs),
    }


def summarize_enabled(context):
    """Plain-text list of enabled add-ons with their source (for clipboard)."""
    entries, warnings, _bundles, _prefs = collect(context, include_prefs=False)
    kind_label = {
        "remote": "official/remote extension",
        "local_ext": "extension (installed from disk)",
        "legacy": "add-on (scripts/addons)",
        "builtin": "bundled with Blender",
        "builtin_ext": "bundled with Blender",
    }
    lines = [
        "Enabled add-ons - %s - Blender %s - %s" % (
            socket.gethostname(), bpy.app.version_string,
            datetime.now().strftime("%Y-%m-%d %H:%M")),
        "",
    ]
    for e in entries:
        lines.append("- %s  [%s]  (%s)" % (
            e.get("name", e["module"]), kind_label.get(e["kind"], e["kind"]), e["module"]))
    if warnings:
        lines.append("")
        lines.extend("- warning: " + w for w in warnings)
    return "\n".join(lines)
