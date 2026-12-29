# SPDX-License-Identifier: GPL-3.0-or-later
#
# Import / apply an addon set produced by exporter.py.
#
# Works through a queue of small steps so the UI stays responsive: one step
# per timer tick in the GUI, or all steps synchronously in background mode.

import json
import os
import shutil
import tempfile
import traceback
import zipfile

import addon_utils
import bpy

from . import common


class Report:
    def __init__(self):
        self.items = []  # (level, text) with level in {'OK','INFO','WARN','FAIL'}

    def ok(self, text):
        self.items.append(("OK", text))

    def info(self, text):
        self.items.append(("INFO", text))

    def warn(self, text):
        self.items.append(("WARN", text))

    def fail(self, text):
        self.items.append(("FAIL", text))

    @property
    def failures(self):
        return [t for lvl, t in self.items if lvl == "FAIL"]

    def text(self):
        return "\n".join("%s  %s" % (lvl, msg) for lvl, msg in self.items)


# ---------------------------------------------------------------------------
# Loading a set (from a zip file or from data carried by this package)
# ---------------------------------------------------------------------------

def _safe_dest(root, member):
    dest = os.path.abspath(os.path.join(root, member))
    if not dest.startswith(os.path.abspath(root) + os.sep):
        raise ValueError("unsafe path in archive: %s" % member)
    return dest


def load_set(zip_path):
    """Open an exported zip.  Returns (manifest, data_root, temp_dir).

    data_root is a directory containing bundled/... ; temp_dir must be deleted
    by the caller when finished (None for carried data, which is persistent).
    Raises ValueError if the file is not an addon set export.
    """
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        prefix = None
        for cand in ("data/", ""):
            if cand + common.MANIFEST_NAME in names:
                prefix = cand
                break
        if prefix is None:
            raise ValueError(
                "Not an Addon Set Sync export: %s not found in %s"
                % (common.MANIFEST_NAME, os.path.basename(zip_path)))
        manifest = json.loads(zf.read(prefix + common.MANIFEST_NAME).decode("utf-8"))
        if int(manifest.get("format", 0)) < 1:
            raise ValueError("Unsupported addon set format: %r" % manifest.get("format"))

        temp_dir = tempfile.mkdtemp(prefix="addon_set_sync_")
        members = [n for n in names
                   if n.startswith(prefix + "bundled/") and not n.endswith("/")]
        for member in members:
            rel = member[len(prefix):]  # 'bundled/...'
            dest = _safe_dest(temp_dir, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with zf.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    return manifest, temp_dir, temp_dir


def load_carried():
    """Manifest carried inside this package (an installed export zip).

    Returns (manifest, data_root) or (None, None).
    """
    path = common.carried_manifest_path()
    if not os.path.isfile(path):
        return None, None
    try:
        with open(path, encoding="utf-8") as fh:
            manifest = json.load(fh)
    except Exception:
        traceback.print_exc()
        return None, None
    return manifest, os.path.dirname(path)


def carried_count(path=None):
    manifest, _ = load_carried() if path is None else ({}, None)
    if path is None:
        return len(manifest.get("addons", [])) if manifest else 0
    try:
        with open(path, encoding="utf-8") as fh:
            return len(json.load(fh).get("addons", []))
    except Exception:
        return 0


def needs_online_access(manifest):
    return any(e.get("kind") == "remote" for e in manifest.get("addons", []))


def remote_count(manifest):
    return sum(1 for e in manifest.get("addons", []) if e.get("kind") == "remote")


# ---------------------------------------------------------------------------
# Step implementations
# ---------------------------------------------------------------------------

def _enabled():
    return common.enabled_modules(bpy.context)


def _step_version_notes(manifest, report):
    src = tuple(manifest.get("source_blender", ()))
    if src and src > bpy.app.version:
        report.warn(
            "Set was exported from Blender %s (this is %s); some add-ons may "
            "require a newer Blender"
            % (manifest.get("source_blender_version_string") or ".".join(map(str, src)),
               bpy.app.version_string))
    host = manifest.get("source_host")
    if host:
        report.info("Addon set from '%s' (%d add-ons)"
                    % (host, len(manifest.get("addons", []))))


def _step_ensure_repos(manifest, report):
    context = bpy.context
    needed = {}
    for e in manifest.get("addons", []):
        if e.get("kind") in {"remote", "local_ext"}:
            needed.setdefault(e["repo_module"], e)
    for module, e in needed.items():
        existing = common.find_repo(context, module)
        if existing is not None:
            report.info("Repository '%s' already present" % module)
            continue
        url = e.get("remote_url", "") if e.get("kind") == "remote" else ""
        if module == common.OFFICIAL_REPO_MODULE and not url:
            url = common.OFFICIAL_REPO_URL
        repo = common.ensure_repo(
            context, module, name=e.get("repo_name") or module, remote_url=url)
        if repo is None:
            report.fail("Could not create repository '%s'" % module)
        else:
            report.ok("Created repository '%s' (%s)"
                      % (module, "remote" if url else "local"))


def _step_extract(manifest, data_root, report):
    context = bpy.context
    for e in manifest.get("addons", []):
        kind = e.get("kind")
        if kind not in {"legacy", "local_ext"}:
            continue
        src = os.path.join(data_root, e.get("bundled", ""))
        if not os.path.exists(src):
            report.fail("%s: bundled files missing in the export" % e["module"])
            continue
        try:
            if kind == "legacy":
                dst_root = common.user_legacy_addons_dir()
            else:
                repo = common.find_repo(context, e["repo_module"])
                if repo is None:
                    report.fail("%s: repository '%s' unavailable"
                                % (e["module"], e["repo_module"]))
                    continue
                dst_root = common.repo_directory(repo)
                os.makedirs(dst_root, exist_ok=True)
            dst = os.path.join(dst_root, os.path.basename(e["bundled"].rstrip("/")))
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            elif os.path.isfile(dst):
                os.remove(dst)
            if os.path.isdir(src):
                shutil.copytree(src, dst,
                                ignore=shutil.ignore_patterns(
                                    "__pycache__", ".git", "*.pyc", ".DS_Store"))
            else:
                shutil.copy2(src, dst)
            report.ok("%s: installed %s files" % (e.get("name", e["module"]), kind))
        except Exception as ex:
            report.fail("%s: could not install (%s)" % (e["module"], ex))


def _step_refresh(report):
    # Make freshly copied files visible to the add-on / extension systems.
    try:
        common.op_call(bpy.ops.extensions.repo_refresh_all)
    except Exception:
        pass
    try:
        bpy.utils.refresh_script_paths()
    except Exception:
        pass
    try:
        addon_utils.refresh()
    except Exception:
        pass
    report.info("Scanned add-on repositories")


def _step_sync_repos(manifest, report):
    context = bpy.context
    synced = set()
    for e in manifest.get("addons", []):
        if e.get("kind") != "remote" or e["repo_module"] in synced:
            continue
        synced.add(e["repo_module"])
        if common.has_online_gate() and not common.online_ok(context):
            report.warn(
                "Online access is disabled (Preferences > System > Online "
                "Services); skipping repository sync for '%s'" % e["repo_module"])
            continue
        idx = common.repo_index_by_module(context, e["repo_module"])
        try:
            res = common.op_call(bpy.ops.extensions.repo_sync, repo_index=idx)
            if res == {'FINISHED'}:
                report.ok("Synced repository '%s'" % e["repo_module"])
            else:
                report.warn("Repository sync '%s' did not finish" % e["repo_module"])
        except Exception as ex:
            report.warn("Could not sync repository '%s' (%s)" % (e["repo_module"], ex))


def _step_install_remotes(manifest, report):
    context = bpy.context
    enabled = _enabled()
    for e in manifest.get("addons", []):
        if e.get("kind") != "remote":
            continue
        module, pkg_id = e["module"], e.get("package_id")
        repo = common.find_repo(context, e.get("repo_module", ""))
        if repo is None or not pkg_id:
            report.fail("%s: repository missing" % module)
            continue
        installed_dir = os.path.join(common.repo_directory(repo), pkg_id)
        if module in enabled and os.path.isdir(installed_dir):
            report.ok("%s: already installed and enabled" % e.get("name", module))
            continue
        if common.has_online_gate() and not common.online_ok(context):
            report.fail(
                "%s: not installed (online access is disabled in Preferences "
                "> System > Online Services)" % e.get("name", module))
            continue
        idx = common.repo_index_by_module(context, repo.module)
        try:
            res = common.op_call(
                bpy.ops.extensions.package_install,
                repo_index=idx, pkg_id=pkg_id, package_id=pkg_id,
                enable_on_install=True)
            if res == {'FINISHED'}:
                report.ok("%s: installed and enabled from '%s'"
                          % (e.get("name", module), repo.module))
            else:
                report.warn("%s: installer returned %s; will try to enable anyway"
                            % (module, sorted(res)))
        except Exception as ex:
            msg = str(ex)
            if "already" in msg.lower():
                report.info("%s: already present; enabling" % module)
            elif "online" in msg.lower():
                report.fail("%s: online access required (%s)" % (module, msg))
            else:
                report.fail("%s: %s" % (module, msg))


def _enable_one(module, name, report):
    try:
        already = module in _enabled()
        if not already:
            errs = []

            def _on_enable_error(*args):
                # Blender 4.2 calls (module, exception); 5.x calls (exception,).
                errs.append(args[-1] if args else Exception("unknown error"))

            addon_utils.enable(
                module, default_set=True, persistent=True,
                handle_error=_on_enable_error)
            if errs:
                raise errs[0]
            report.ok("%s: enabled" % (name or module))
        else:
            report.ok("%s: already enabled" % (name or module))
        return True
    except Exception as ex:
        # Fallback through the operator, then give up with details.
        try:
            if bpy.ops.preferences.addon_enable(module=module) == {'FINISHED'}:
                report.ok("%s: enabled (operator)" % (name or module))
                return True
        except Exception:
            pass
        report.fail("%s: could not be enabled (%s)" % (name or module, ex))
        return False


def _step_enable_all(manifest, report):
    for e in sorted(manifest.get("addons", []),
                    key=lambda x: (x.get("kind") != "builtin", x["module"])):
        _enable_one(e["module"], e.get("name"), report)


def _step_apply_prefs(manifest, report):
    snaps = manifest.get("preferences") or {}
    for module, props in snaps.items():
        try:
            ad = bpy.context.preferences.addons[module]
            prefs = ad.preferences
        except Exception:
            continue  # add-on not installed here
        if prefs is None:
            continue
        applied = []
        for key, val in props.items():
            try:
                if not hasattr(prefs, key):
                    continue
                current = getattr(prefs, key)
                if isinstance(current, set) and isinstance(val, (list, tuple)):
                    # enum-flag property: assignment needs a set
                    setattr(prefs, key, set(val))
                else:
                    setattr(prefs, key, val)
                applied.append(key)
            except Exception:
                pass
        if applied:
            report.info("%s: restored %d preference value(s)"
                        % (module, len(applied)))


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

class _Driver:
    """Runs apply steps via timer in the GUI, synchronously in background."""

    def __init__(self, title, report, cleanup_paths=()):
        self.title = title
        self.report = report
        self.steps = []  # (label, callable)
        self.cleanup_paths = cleanup_paths
        self._started = False

    def add(self, label, fn):
        self.steps.append((label, fn))

    def start(self):
        self._started = True
        if not self.steps:
            self._finish()
            return
        if bpy.app.background:
            while self.steps:
                label, fn = self.steps.pop(0)
                self._run(label, fn)
            self._finish()
        else:
            bpy.app.timers.register(self._tick, first_interval=0.05)

    def _tick(self):
        if not self.steps:
            self._finish()
            return None
        label, fn = self.steps.pop(0)
        common.set_status("%s: %s (%d left)"
                          % (self.title, label, len(self.steps)))
        self._run(label, fn)
        return 0.05

    def _run(self, label, fn):
        try:
            fn()
        except Exception as ex:
            self.report.fail("%s: unexpected error (%s: %s)"
                             % (label, type(ex).__name__, ex))
            traceback.print_exc()

    def _finish(self):
        common.set_status(None)
        # Remember the report in our preferences before saving them.
        try:
            prefs = bpy.context.preferences.addons[common.ADDON_ID].preferences
            prefs.last_report = self.report.text()[:32000]
        except Exception:
            prefs = None
        try:
            if bpy.ops.wm.save_userpref() == {'FINISHED'}:
                self.report.info("User preferences saved")
        except Exception as ex:
            self.report.warn("Could not save preferences (%s)" % ex)
        for path in self.cleanup_paths:
            shutil.rmtree(path, ignore_errors=True)

        title = self.title
        report = self.report
        if not bpy.app.background:
            def _draw(menu, _context):
                col = menu.layout.column(align=True)
                icons = {"OK": 'CHECKMARK', "INFO": 'INFO',
                         "WARN": 'ERROR', "FAIL": 'X'}
                for lvl, msg in report.items:
                    col.label(text=msg, icon=icons.get(lvl, 'INFO'))
            try:
                bpy.context.window_manager.popup_menu(
                    _draw, title="%s - %d done, %d failed"
                    % (title,
                       sum(1 for l, _ in report.items if l in {"OK", "INFO"}),
                       len(report.failures)))
            except Exception:
                pass
        print("\n".join("[%s] %s: %s" % (lvl, title, msg)
                        for lvl, msg in report.items))


def build_driver(manifest, data_root, cleanup_paths=()):
    report = Report()
    title = "Addon Set Sync"
    driver = _Driver(title, report, cleanup_paths=cleanup_paths)
    driver.add("checking versions", lambda: _step_version_notes(manifest, report))
    driver.add("preparing repositories", lambda: _step_ensure_repos(manifest, report))
    driver.add("installing bundled add-ons", lambda: _step_extract(manifest, data_root, report))
    driver.add("refreshing", lambda: _step_refresh(report))
    driver.add("syncing repositories", lambda: _step_sync_repos(manifest, report))
    driver.add("installing remote extensions", lambda: _step_install_remotes(manifest, report))
    driver.add("enabling add-ons", lambda: _step_enable_all(manifest, report))
    driver.add("restoring preferences", lambda: _step_apply_prefs(manifest, report))
    return driver


def launch_apply(manifest, data_root, cleanup_paths=()):
    driver = build_driver(manifest, data_root, cleanup_paths=cleanup_paths)
    driver.start()
    return driver
