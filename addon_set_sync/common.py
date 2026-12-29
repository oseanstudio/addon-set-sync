# SPDX-License-Identifier: GPL-3.0-or-later
#
# Shared helpers for Addon Set Sync.  Written to be tolerant across
# Blender 4.2 - 5.x (the extensions API changed property names between
# versions, e.g. use_remote -> use_remote_url, package_id -> pkg_id).

import os

import addon_utils
import bpy

ADDON_ID = "addon_set_sync"
MANIFEST_NAME = "addonset.json"

OFFICIAL_REPO_MODULE = "blender_org"
OFFICIAL_REPO_URL = "https://extensions.blender.org/api/v1/extensions/"
OFFICIAL_REPO_NAME = "extensions.blender.org"

IGNORED_DIRS = {"__pycache__", ".git", ".svn", ".idea", ".vscode"}
IGNORED_FILES = {".DS_Store"}


# ---------------------------------------------------------------------------
# Self location helpers
# ---------------------------------------------------------------------------

def self_dir():
    """Directory of this addon/extension package."""
    return os.path.dirname(os.path.abspath(__file__))


def carried_manifest_path():
    """Path to addonset.json carried inside this package (export zips only)."""
    return os.path.join(self_dir(), "data", MANIFEST_NAME)


def is_self_module(module):
    """True if *module* refers to this addon (any install location)."""
    if module == ADDON_ID:
        return True
    parts = module.split(".")
    return len(parts) == 3 and parts[0] == "bl_ext" and parts[2] == ADDON_ID


# ---------------------------------------------------------------------------
# Repositories (Preferences > Extensions)
# ---------------------------------------------------------------------------

def repos(context=None):
    ctx = context or bpy.context
    return ctx.preferences.extensions.repos


def find_repo(context, module):
    for r in repos(context):
        if r.module == module:
            return r
    return None


def repo_index_by_module(context, module):
    for i, r in enumerate(repos(context)):
        if r.module == module:
            return i
    return -1


def repo_is_remote(repo):
    for attr in ("use_remote_url", "use_remote"):
        if hasattr(repo, attr):
            return bool(getattr(repo, attr))
    return bool(repo.remote_url)


def repo_directory(repo):
    """Effective on-disk directory of a repository."""
    d = getattr(repo, "directory", "")
    if d:
        return os.path.normpath(d)
    if getattr(repo, "use_custom_directory", False) and repo.custom_directory:
        return os.path.normpath(repo.custom_directory)
    base = bpy.utils.user_resource('EXTENSIONS') or os.path.expanduser("~")
    return os.path.normpath(os.path.join(base, repo.module))


def ensure_repo(context, module, name=None, remote_url=""):
    """Find or create a USER repository with *module* as its id.

    Returns the repo, or None if it could not be created.
    """
    repo = find_repo(context, module)
    if repo is not None:
        if remote_url and repo.remote_url != remote_url:
            try:
                repo.remote_url = remote_url
            except Exception:
                pass
        if remote_url and not repo_is_remote(repo):
            for attr in ("use_remote_url", "use_remote"):
                if hasattr(repo, attr):
                    try:
                        setattr(repo, attr, True)
                    except Exception:
                        pass
                    break
        return repo

    try:
        repo = repos(context).new(
            name=name or module, module=module, remote_url=remote_url)
    except TypeError:  # older signature
        try:
            repo = repos(context).new(name or module)
        except Exception:
            return None
        if remote_url:
            try:
                repo.remote_url = remote_url
            except Exception:
                pass
    except Exception:
        return None
    if repo is not None:
        repo.enabled = True
    return repo


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def user_legacy_addons_dir(create=True):
    """User scripts/addons directory (legacy add-on drop location)."""
    try:
        base = bpy.utils.user_resource('SCRIPTS') or ""
    except Exception:
        base = ""
    if not base:
        try:
            base = os.path.join(bpy.utils.resource_path('USER'), "scripts")
        except Exception:
            base = os.path.join(os.path.expanduser("~"), ".blender", "scripts")
    path = os.path.join(base, "addons")
    if create:
        os.makedirs(path, exist_ok=True)
    return path


def system_prefixes():
    """Path prefixes that contain Blender's own bundled files."""
    out = []
    for res_type in ('SYSTEM', 'LOCAL'):
        try:
            p = bpy.utils.resource_path(res_type)
        except Exception:
            p = None
        if p:
            out.append(os.path.normpath(p))
    return out


def is_under_system(path):
    if not path:
        return False
    np = os.path.normpath(os.path.abspath(path))
    for pre in system_prefixes():
        if np == pre or np.startswith(pre + os.sep):
            return True
    return False


# ---------------------------------------------------------------------------
# Online access gate (Blender 5.x privacy setting)
# ---------------------------------------------------------------------------

def has_online_gate():
    sysp = getattr(bpy.types, "PreferencesSystem", None)
    return sysp is not None and "use_online_access" in sysp.bl_rna.properties


def online_ok(context):
    sysp = getattr(context.preferences, "system", None)
    val = getattr(sysp, "use_online_access", None)
    return True if val is None else bool(val)


def set_online(context, value):
    sysp = getattr(context.preferences, "system", None)
    if sysp is not None and hasattr(sysp, "use_online_access"):
        sysp.use_online_access = bool(value)
        return True
    return False


# ---------------------------------------------------------------------------
# Version-proof operator call
# ---------------------------------------------------------------------------

def op_call(op, **kwargs):
    """Call *op* with only the keyword args its RNA properties define.

    Handles renames such as pkg_id (5.x) vs package_id (4.x).
    Returns the usual {'FINISHED'} / {'CANCELLED'} set.
    """
    try:
        valid = set(op.get_rna_type().properties.keys())
    except Exception:
        valid = set(kwargs)
    use = {k: v for k, v in kwargs.items() if k in valid}
    return op(**use)


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------

def read_package_meta(pkg_dir):
    """Parse blender_manifest.toml of an installed extension package."""
    import tomllib
    path = os.path.join(pkg_dir, "blender_manifest.toml")
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except Exception:
        return {}


def module_bl_info(module_name):
    """bl_info dict for an enabled module name, or {}."""
    for m in addon_utils.modules():
        if m.__name__ == module_name:
            try:
                return addon_utils.module_bl_info(m) or {}
            except Exception:
                return {}
    return {}


def set_status(text):
    try:
        ws = bpy.context.workspace
        if ws is not None:
            ws.status_text_set(text if text else None)
    except Exception:
        pass


def enabled_modules(context=None):
    ctx = context or bpy.context
    return {a.module for a in ctx.preferences.addons}


def parse_version_string(v):
    """'4.2.0' -> (4, 2, 0); tolerant of missing pieces."""
    if isinstance(v, (list, tuple)):
        return tuple(int(x) for x in v if isinstance(x, int))
    parts = []
    try:
        for chunk in str(v).split("."):
            digits = ""
            for ch in chunk:
                if ch.isdigit():
                    digits += ch
                else:
                    break
            parts.append(int(digits) if digits else 0)
    except Exception:
        return ()
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])
