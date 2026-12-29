# SPDX-License-Identifier: GPL-3.0-or-later
"""Install stable Addon Set Sync releases when Blender is closed."""
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import zipfile

REPO = "oseanstudio/addon-set-sync"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES = f"https://github.com/{REPO}/releases/download/"
DESTINATIONS = {"api.github.com", "github.com", "release-assets.githubusercontent.com",
                "objects.githubusercontent.com"}
LIMIT = 16 * 1024 * 1024
INTERVAL = 6 * 60 * 60
RETRY = 15 * 60
PAUSED = "release-updates-paused"
PENDING = "release-update-pending"
STATUS = "release-update-status.json"
UPDATE_ZIP = "addon_set_sync.zip"
CREATE_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
UPDATE_ERRORS = (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, subprocess.SubprocessError)


def version(text):
    if not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", text):
        raise ValueError("Expected a release version like 1.2.3")
    return tuple(map(int, text.split(".")))


def installed_version(package):
    return version(tomllib.loads((package / "blender_manifest.toml").read_text("utf-8"))["version"])


def supported_install(package):
    return (package.name == "addon_set_sync" and package.parent.name == "user_default"
            and package.parent.parent.name == "extensions" and package.is_dir()
            and not package.is_symlink() and not (package / "data").exists())


def start(python, package, root, blender):
    if (root / PAUSED).exists() or not supported_install(package):
        return
    subprocess.Popen(
        [python, "-I", "-B", str(package / "updater.py"), str(package), str(root), blender],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
        creationflags=(getattr(subprocess, "DETACHED_PROCESS", 0) if os.name == "nt" else 0))


def pending(root):
    try:
        return time.time() - (root / PENDING).stat().st_mtime < 45
    except FileNotFoundError:
        return False


def write_status(root, state, **details):
    path = root / STATUS
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(dict(state=state, checked=time.time(), **details)), encoding="utf-8")
    temporary.replace(path)


def fetch(url, limit):
    request = Request(url, headers={"User-Agent": "Addon-Set-Sync-Updater",
                                   "Accept": "application/vnd.github+json" if url == LATEST else "application/octet-stream"})
    context = ssl.create_default_context()
    system_certs = Path("/etc/ssl/cert.pem")
    if sys.platform == "darwin" and system_certs.is_file():
        context.load_verify_locations(cafile=str(system_certs))
    with urlopen(request, timeout=20, context=context) as response:
        target = urlsplit(response.geturl())
        if target.scheme != "https" or target.hostname not in DESTINATIONS:
            raise ValueError("Unexpected GitHub download destination")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("GitHub response was too large")
    return data


def latest_release(current):
    record = json.loads(fetch(LATEST, 1024 * 1024))
    tag = record["tag_name"]
    if record.get("draft") or record.get("prerelease") or not tag.startswith("v"):
        return None
    release = version(tag[1:])
    if release <= current:
        return None
    filename = f"addon_set_sync-{tag[1:]}.zip"
    url = f"{RELEASES}{tag}/{filename}"
    for asset in record["assets"]:
        digest = asset.get("digest") or ""
        if (asset.get("name") == filename and asset.get("browser_download_url") == url
                and re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
                and 0 < asset.get("size", 0) <= LIMIT):
            return release, url, digest.split(":")[1]
    raise ValueError("GitHub release has no verified Addon Set Sync ZIP")


def download_release(url, digest, release, blender, folder=None):
    from io import BytesIO
    data = fetch(url, LIMIT)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("The download does not match the GitHub release checksum")
    with zipfile.ZipFile(BytesIO(data)) as archive:
        members = archive.infolist()
        names = {item.filename.casefold() for item in members}
        required = {"blender_manifest.toml", "__init__.py", "updater.py", "tailscale_sync.py"}
        if (len(members) != len(names) or not required <= names
                or sum(item.file_size for item in members) > 2 * LIMIT
                or any(not re.fullmatch(r"(?:[a-zA-Z_][a-zA-Z0-9_]*\.py|blender_manifest\.toml|README\.md|LICENSE)",
                                        item.filename) for item in members)):
            raise ValueError("Unexpected files in the release ZIP")
        manifest = tomllib.loads(archive.read("blender_manifest.toml").decode("utf-8"))
        if manifest["id"] != "addon_set_sync" or manifest["type"] != "add-on" or version(manifest["version"]) != release:
            raise ValueError("The Blender manifest does not match the release")
        if (blender < version(manifest["blender_version_min"])
                or (manifest.get("blender_version_max") and blender >= version(manifest["blender_version_max"]))):
            raise ValueError("The release does not support this Blender version")
        if folder is not None:
            for item in members:
                # Write regular files ourselves. The archive cannot supply paths or links.
                (folder / item.filename).write_bytes(archive.read(item))
    return data


def download_for_blender(package, stage, blender):
    try:
        update = latest_release(installed_version(package))
        if update is None:
            write_status(stage, "current")
            return
        release, url, digest = update
        data = download_release(url, digest, release, blender)
        (stage / UPDATE_ZIP).write_bytes(data)
        write_status(stage, "ready", version=".".join(map(str, release)))
    except UPDATE_ERRORS as error:
        write_status(stage, "retry", message=str(error)[:240])


def blender_running():
    command = ["tasklist.exe", "/FO", "CSV", "/NH"] if os.name == "nt" else ["/bin/ps", "-axo", "comm="]
    result = subprocess.check_output(command, text=True, errors="replace", timeout=10,
                                     creationflags=CREATE_HIDDEN)
    names = (row[0] for row in csv.reader(result.splitlines()) if row) if os.name == "nt" else result.splitlines()
    return any(Path(name.strip()).name.lower() in {"blender", "blender.exe", "blender-launcher.exe"}
               for name in names)


def replace_install(package, stage):
    # Stage and backup are on the same filesystem as the extension.
    backup = Path(tempfile.mkdtemp(dir=package.parent, prefix=".addon-set-sync-backup-")) / package.name
    package.rename(backup)
    try:
        stage.rename(package)
    except OSError:
        backup.rename(package)
        raise


def apply_when_closed(package, root, stage, release, acquire):
    marker = root / PENDING
    try:
        while not (root / PAUSED).exists():
            if not supported_install(package) or installed_version(package) >= release:
                break
            if not blender_running():
                marker.touch()
                lock = acquire(root / "sync.lock")
                if lock is not None:
                    with lock:
                        if not blender_running() and not (root / PAUSED).exists():
                            replace_install(package, stage)
                            return True
            else:
                marker.unlink(missing_ok=True)
            time.sleep(10)
    finally:
        marker.unlink(missing_ok=True)
    return False


def run(package, root, blender, acquire):
    lock = acquire(root / "release-updater.lock")
    if lock is None:
        return
    with lock:
        while not (root / PAUSED).exists() and supported_install(package):
            delay = INTERVAL
            try:
                update = latest_release(installed_version(package))
                if update:
                    release, url, digest = update
                    label = ".".join(map(str, release))
                    with tempfile.TemporaryDirectory(dir=package.parent, prefix=".addon-set-sync-update-") as tmp:
                        stage = Path(tmp) / "new"
                        stage.mkdir()
                        download_release(url, digest, release, blender, stage)
                        write_status(root, "ready", version=label)
                        if apply_when_closed(package, root, stage, release, acquire):
                            write_status(root, "installed", version=label)
                            return True
                elif not (root / STATUS).exists() or json.loads((root / STATUS).read_bytes()).get("state") != "installed":
                    write_status(root, "current")
            except UPDATE_ERRORS as error:
                write_status(root, "retry", message=str(error)[:240])
                delay = RETRY
            for _ in range(delay // 10):
                if (root / PAUSED).exists() or not supported_install(package):
                    return
                time.sleep(10)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    package, root, blender = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    if sys.argv[4:] == ["--download"]:
        download_for_blender(package, root, version(blender))
    else:
        from background import acquire

        if run(package, root, version(blender), acquire):
            start(sys.executable, package, root, blender)
