# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-Host state shared by Blender and the background sync service."""
import ipaddress
import json
import time

if __package__:
    from . import catalog
else:
    import catalog


PENDING_ENABLE = "pending-enable.json"


def desired_enabled(item, match_host, enable_new, *, new_install):
    if match_host and "enabled" in item:
        return item["enabled"]
    return True if new_install and enable_new else None


def link(ip, key, reverse=False):
    ip, key = ip.strip(), key.strip()
    if ip:
        if ipaddress.ip_address(ip) not in ipaddress.ip_network("100.64.0.0/10"):
            raise ValueError("Use a Tailscale IPv4 address")
    elif not reverse:
        raise ValueError("Choose a Host computer")
    if not catalog.TOKEN.fullmatch(key):
        raise ValueError("Enter the 64-character pairing key from the Host")
    return dict(ip=ip, key=key, listen=bool(reverse), scope=catalog._id(ip + ":" + key))


def read(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def links(config):
    rows = config.get("upstreams")
    if rows is None:
        rows = [config] if config.get("key") else []
    result = []
    for row in rows:
        try:
            record = link(row["ip"], row["key"], row.get("listen", False))
        except (KeyError, AttributeError, ValueError):
            continue
        if not any(existing["ip"] == record["ip"] for existing in result):
            result.append(record)
    return result


def ownership(root, hosts):
    scopes = {host["scope"] for host in hosts}
    stored = read(root / "sources.json")
    selected = {key: entry for key, entry in stored.items() if entry["scope"] in scopes}
    # Before multi-host sync, a receipt was the only record of the source.
    for host in hosts:
        scope = host["scope"]
        for key, item in read(root / (scope + ".json")).items():
            if key not in stored and item.get("digest"):
                selected.setdefault(key, dict(scope=scope, digest=item["digest"]))
    return selected


def other_offers(root, hosts, scope):
    return set().union(*(read(root / f"offers-{host['scope']}.json").keys()
                         for host in hosts if host["scope"] != scope))


def select_source(root, key, scope, digest=""):
    path = root / "sources.json"
    sources = read(path)
    value = dict(scope=scope, digest=digest)
    if sources.get(key) != value:
        sources[key] = value
        catalog._write_index(path, sources)


def client_config(root, hosts, host, *, remove=False):
    scope = host["scope"]
    receipts = read(root / (scope + ".json"))
    sources = ownership(root, hosts)
    previous = {key: entry["digest"] for key, entry in sources.items()
                if entry["scope"] == scope and entry["digest"]}
    others = [row for row in hosts if row["scope"] != scope]
    can_remove = remove and all((root / f"offers-{row['scope']}.json").exists() for row in others)
    return dict(previous=previous, owners=sources,
                alternate_offers=sorted(other_offers(root, hosts, scope)) if remove else [],
                managed={key: entry["digest"] for key, entry in receipts.items()
                         if can_remove and entry.get("owned") and key in previous})


def release_source(root, key, scope):
    path = root / "sources.json"
    sources = read(path)
    if sources.get(key, {}).get("scope") == scope:
        del sources[key]
        catalog._write_index(path, sources)


def replace_scope(root, old, new):
    receipts = read(root / (old + ".json"))
    target = root / (new + ".json")
    if receipts and not target.exists():
        catalog._write_index(target, receipts)
    path = root / "sources.json"
    sources = read(path)
    moved = False
    for entry in sources.values():
        if entry["scope"] == old:
            entry["scope"] = new
            moved = True
    if moved:
        catalog._write_index(path, sources)


def status(root, scope):
    return read(root / f"client-status-{scope}.json")


def write_status(root, scope, result, changes):
    catalog._write_index(root / f"client-status-{scope}.json",
                         dict(checked=time.time(), connected=result.get("connected", False),
                              offered=result.get("offered"), warnings=result.get("warnings", []),
                              installed=len(changes["installed"]), updated=len(changes["updated"])))
