# SPDX-License-Identifier: GPL-3.0-or-later
"""Local record of successful syncs and changes applied on this computer."""
import json
import math
import time

if __package__:
    from . import catalog
else:
    import catalog


def changes():
    return {"installed": [], "updated": [], "removed": []}


def received_record(item, source, previous):
    return dict(digest=item["digest"], owned=not source or previous.get("owned", False),
                name=item.get("name", item["id"]), version=item.get("version", ""), received=time.time())


def received_addons(records, inventory, offers):
    installed = dict(zip(inventory.get("keys", []), inventory.get("entries", [])))
    rows = {}
    for key, record in records.items():
        if not isinstance(record, dict) or not record.get("digest"):
            continue
        name = record.get("name") or installed.get(key, ("", ""))[0] or offers.get(key) or key[:8]
        rows[key] = (name, record)
    return rows


def load(root, scope=None):
    if scope:
        try:
            return json.loads((root / f"sync-history-{scope}.json").read_bytes())
        except (OSError, ValueError):
            pass
    try:
        data = json.loads((root / "sync-history.json").read_bytes())
        if not scope or data.get("scope") == scope:
            return data
    except (OSError, ValueError):
        pass
    return {}


def host_activity_path(root, scope):
    return root / f"host-activity-{scope}.json"


def host_activity(root, scope):
    try:
        return json.loads(host_activity_path(root, scope).read_bytes())
    except (OSError, ValueError):
        return {}


def record_host_activity(root, scope, before, packages, changed):
    runs = before.get("runs", [])
    if any(changed.values()):
        names = {group: [name for _, name in entries] for group, entries in changed.items()}
        keys = {group: [key for key, _ in entries] for group, entries in changed.items()}
        runs = [dict(names, keys=keys, completed=time.time()), *runs[:14]]
    data = {"packages": packages, "runs": runs}
    if data != before:
        catalog._write_index(host_activity_path(root, scope), data)


REPORT_LIMIT = 256 * 1024
INVENTORY_LIMIT = 1000


def inventory(sources):
    entries = [(key, [source.name[:160], source.version[:40]])
               for key, source in sources.items()]
    entries.sort(key=lambda pair: pair[1][0].casefold())
    # Leave room for history in the same report.
    budget = REPORT_LIMIT // 2
    listed = []
    keys = []
    for key, entry in entries[:INVENTORY_LIMIT]:
        budget -= len(json.dumps(entry, ensure_ascii=False).encode()) + len(key) + 6
        if budget < 0:
            break
        listed.append(entry)
        keys.append(key)
    return {"entries": listed, "total": len(entries), "keys": keys}


def inventory_differences(host_addons, client_inventory):
    keys = client_inventory.get("keys")
    if keys is None or len(keys) != client_inventory["total"]:
        return None
    host_keys = set(host_addons)
    client_keys = set(keys)
    return host_keys - client_keys, client_keys - host_keys


def report(root, scope):
    data = load(root, scope)
    if data.get("scope") != scope:
        return None
    runs = [{key: value for key, value in run.items() if key != "scope"}
            for run in data.get("runs", []) if run.get("scope") == scope]
    receipt = {"last_sync": data["last_sync"], "runs": runs}
    if "inventory" in data:
        receipt["inventory"] = data["inventory"]
    for run in runs:
        for group in changes():
            run[group] = [name[:160] for name in run[group][:500]]
    while len(json.dumps(receipt, ensure_ascii=False).encode()) > REPORT_LIMIT:
        runs.pop()
    return receipt


def validate_report(data):
    def timestamp(value):
        return type(value) in (int, float) and math.isfinite(value) and 0 < value < 2**35

    if (not isinstance(data, dict) or not timestamp(data.get("last_sync"))
            or not isinstance(data.get("runs"), list) or len(data["runs"]) > 15):
        raise ValueError("Invalid sync report")
    runs = []
    for run in data["runs"]:
        if not isinstance(run, dict) or not timestamp(run.get("completed")):
            raise ValueError("Invalid sync run")
        entry = {"completed": run["completed"]}
        for group in changes():
            names = run.get(group)
            if (not isinstance(names, list) or len(names) > 500
                    or any(not isinstance(name, str) or len(name) > 160 for name in names)):
                raise ValueError("Invalid add-on names")
            entry[group] = [" ".join(name.split()) for name in names]
        runs.append(entry)
    result = {"last_sync": data["last_sync"], "runs": runs}
    if "inventory" in data:
        inventory = data["inventory"]
        if not isinstance(inventory, dict):
            raise ValueError("Invalid installed add-on list")
        entries, total = inventory.get("entries"), inventory.get("total")
        if (not isinstance(entries, list) or type(total) is not int
                or not len(entries) <= min(total, INVENTORY_LIMIT)):
            raise ValueError("Invalid installed add-on count")
        for entry in entries:
            if (not isinstance(entry, list) or len(entry) != 2
                    or any(not isinstance(value, str) for value in entry)
                    or len(entry[0]) > 160 or len(entry[1]) > 40):
                raise ValueError("Invalid installed add-on")
        result["inventory"] = {"entries": [[" ".join(value.split()) for value in entry]
                                           for entry in entries], "total": total}
        if "keys" in inventory:
            keys = inventory["keys"]
            if (not isinstance(keys, list) or len(keys) != len(entries)
                    or any(not isinstance(key, str) or not catalog.TOKEN.fullmatch(key) for key in keys)
                    or len(set(keys)) != len(keys)):
                raise ValueError("Invalid installed add-on IDs")
            result["inventory"]["keys"] = keys
    return result


def record(root, applied, *, background, scope=None, installed_sources=None):
    path = root / "sync-history.json"
    data = load(root)
    recent = data.get("runs", [])
    completed = time.time()
    if any(applied.values()):
        recent = [dict(applied, completed=completed, background=background, scope=scope), *recent[:14]]
    record = {"last_sync": completed, "runs": recent, "scope": scope}
    if installed_sources is not None:
        record["inventory"] = inventory(installed_sources)
    if scope:
        existing = load(root, scope).get("runs", [])
        scoped = [dict(applied, completed=completed, background=background, scope=scope),
                  *existing[:14]] if any(applied.values()) else existing
        catalog._write_index(root / f"sync-history-{scope}.json", dict(record, runs=scoped))
    catalog._write_index(path, record)
