"""Exercise multi-host sync over isolated loopback connections."""
from contextlib import ExitStack
import http.client
from io import BytesIO
import ipaddress
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon_set_sync"))
import background
import catalog
import connections
import history
import peer


def write_addon(folder, ident, version):
    (folder / (ident + ".py")).write_text(
        f'bl_info = {{"name": "{ident}", "version": {version}, "blender": (4, 2, 0)}}\n',
        encoding="utf-8")


class MultiHostTest(unittest.TestCase):
    def test_existing_profile_config_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = dict(ip="100.80.70.4", key="d" * 64, listen=True)
            [host] = connections.links(old)
            scope = host["scope"]
            self.assertTrue(host["listen"])
            catalog._write_index(root / (scope + ".json"), {"a": {"digest": "b", "owned": True}})
            catalog._write_index(root / "sync-history.json", {"scope": scope, "last_sync": 123})
            self.assertEqual(connections.ownership(root, [host])["a"]["scope"], scope)
            self.assertEqual(history.load(root, scope)["last_sync"], 123)

    def test_new_add_on_enabled_state(self):
        self.assertTrue(connections.desired_enabled({}, False, True, new_install=True))
        self.assertIsNone(connections.desired_enabled({}, False, True, new_install=False))
        self.assertIsNone(connections.desired_enabled({}, False, False, new_install=True))
        self.assertFalse(connections.desired_enabled({"enabled": False}, True, True, new_install=True))
        self.assertTrue(connections.desired_enabled({"enabled": True}, True, False, new_install=False))

    def test_two_clients_can_wait_for_host_approval_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            pairing = peer.Pairings(folder, "f" * 64)
            server = SimpleNamespace(pair_folder=folder, pair_lock=threading.Lock(),
                                     pending_clients=set(), pairings=pairing)
            clients = ["100.70.0.3", "100.70.0.4"]
            handlers = {ip: SimpleNamespace(server=server, wfile=BytesIO(), connection=object(),
                                            send_response=lambda status: None, send_error=lambda status: None,
                                            send_header=lambda *args: None, end_headers=lambda: None)
                        for ip in clients}
            for handler in handlers.values():
                handler.send_pair_key = lambda key, h=handler: peer.Handler.send_pair_key(h, key)

            def idle(_r, _w, _x, timeout):
                time.sleep(min(0.02, timeout))
                return [], [], []

            with patch.object(peer.select, "select", side_effect=idle):
                workers = [threading.Thread(target=peer.Handler.pair, args=(handlers[ip], ip), daemon=True)
                           for ip in clients]
                for worker in workers:
                    worker.start()
                deadline = time.monotonic() + 4
                while len(list(folder.glob("pair-*.json"))) < 2 and time.monotonic() < deadline:
                    time.sleep(.02)
                requests = [peer.read(path) for path in folder.glob("pair-*.json")]
                self.assertEqual({entry["ip"] for entry in requests}, set(clients))
                for entry in requests:
                    catalog._write_index(folder / (entry["token"] + ".reply"), {"approve": True})
                for worker in workers:
                    worker.join(4)
                    self.assertFalse(worker.is_alive())
            self.assertEqual(set(pairing.clients()), set(clients))
            self.assertNotEqual(*(handler.wfile.getvalue() for handler in handlers.values()))
            pairing.set_selection(clients[0], {"only-a"})
            self.assertIsNone(pairing.selection(clients[1]))
            pairing.revoke(clients[0])
            self.assertEqual(set(pairing.clients()), {clients[1]})

    def test_invitation_is_bound_to_one_client_and_can_be_cancelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            pairing = peer.Pairings(Path(tmp), "f" * 64)
            selected, other = "100.70.0.3", "100.70.0.4"
            pairing.invite(selected)
            pairing.invite(other)
            self.assertEqual(set(pairing.clients()), set())
            self.assertIsNone(pairing.accept_invitation("100.70.0.5"))
            pairing.cancel_invitation(other)
            self.assertIsNone(pairing.accept_invitation(other))
            key = pairing.accept_invitation(selected)
            self.assertIn(key, pairing.keys(selected))
            self.assertIsNone(pairing.accept_invitation(selected))
            self.assertEqual(set(pairing.clients()), {selected})
            self.assertFalse(pairing.invitations())

    def test_two_host_transfer_and_offline_isolation(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            root = Path(tmp)
            original_http = http.client.HTTPConnection
            endpoints = {}
            patch_options = dict(PORT=0, NETWORK=ipaddress.ip_network("127.0.0.0/8"))
            cleanup.enter_context(patch.multiple(peer, **patch_options))
            original_address = peer.address

            def address(value):
                if value in ("100.70.0.1", "100.70.0.2"):
                    return value
                return original_address(value)

            def redirect(host, port, **kw):
                self.assertIn(host, endpoints)
                return original_http("127.0.0.1", endpoints[host], **kw)

            cleanup.enter_context(patch.object(peer, "address", side_effect=address))
            cleanup.enter_context(patch.object(peer.http.client, "HTTPConnection", side_effect=redirect))
            hosts, servers, publishers = [], [], []

            def publish(i):
                store, source = publishers[i]
                warnings = []
                servers[i].snapshot = peer.publish(store, catalog.discover([source], []), {}, warnings)
                self.assertEqual(warnings, [])

            for i in range(2):
                address_id = f"100.70.0.{i + 1}"
                host_root = root / f"host-{i}"
                host_root.mkdir()
                source = host_root / "addons"
                source.mkdir()
                write_addon(source, f"only_{i}", (1, 0, 0))
                write_addon(source, "shared_addon", (i + 1, 0, 0))
                session = host_root / "session"
                session.mkdir()
                server = peer.serve("127.0.0.1", str(i + 1) * 64, session, host_root)
                stopped = threading.Event()

                def stop(server=server, stopped=stopped):
                    if not stopped.is_set():
                        server.shutdown()
                        server.server_close()
                        stopped.set()

                cleanup.callback(stop)
                endpoints[address_id] = server.server_port
                servers.append(server)
                publishers.append((catalog.Catalog(host_root, "test"), source))
                publish(i)

                def approve(session=session):
                    deadline = time.monotonic() + 4
                    while time.monotonic() < deadline:
                        for pending in session.glob("pair-*.json"):
                            token = peer.read(pending)["token"]
                            catalog._write_index(session / (token + ".reply"), {"approve": True})
                            return
                        time.sleep(.02)

                if i == 0:
                    approver = threading.Thread(target=approve, daemon=True)
                    approver.start()
                    key = peer.fetch(address_id, "", "/pair")
                    approver.join(4)
                else:
                    self.assertIsNone(peer.fetch(address_id, "", "/pair-preapproved"))
                    server.pairings.invite("127.0.0.1")
                    self.assertFalse(server.pairings.clients())
                    self.assertFalse(list(session.glob("pair-*.json")))
                    key = peer.fetch(address_id, "", "/pair-preapproved")
                    self.assertIn("127.0.0.1", server.pairings.clients())
                    self.assertIsNone(peer.fetch(address_id, "", "/pair-preapproved"))
                hosts.append(connections.link(address_id, key))

            profile = root / "client"
            profile.mkdir()
            addons, run = (profile / "addons"), (profile / "run")
            addons.mkdir()
            run.mkdir()
            config = dict(host=False, client=True, upstreams=hosts, local_ip="127.0.0.1",
                          roots=[[str(addons)], []], targets={"legacy": str(addons)},
                          writable=[str(addons)], auto=True, blender=[5, 3, 1])
            worker = peer.Worker(profile)
            background.run_cycle(worker, config, run)
            sources = catalog.discover([addons], [])
            a, b = [host["scope"] for host in hosts]
            overlap = catalog._id("legacy:shared_addon")
            pending = connections.read(profile / connections.PENDING_ENABLE)
            self.assertEqual(len(pending), 3)
            self.assertEqual(pending[overlap]["scope"], a)
            b_only = catalog._id("legacy:only_1")
            self.assertEqual(pending[b_only]["scope"], b)
            del pending[b_only]  # Blender has already handled this package.
            catalog._write_index(profile / connections.PENDING_ENABLE, pending)
            self.assertEqual(sources[overlap].version, "1.0.0")
            self.assertEqual(len(sources), 3)
            self.assertEqual(connections.ownership(profile, hosts)[overlap]["scope"], a)
            self.assertTrue(connections.status(profile, a)["connected"])
            self.assertTrue(connections.status(profile, b)["connected"])
            self.assertEqual(history.load(profile, a)["runs"][0]["installed"], ["only_0", "shared_addon"])
            self.assertEqual(history.load(profile, b)["runs"][0]["installed"], ["only_1"])
            self.assertIn("synced from another Host", [n["reason"] for n in connections.status(profile, b)["warnings"]])
            removal = connections.client_config(profile, hosts, hosts[0], remove=True)
            self.assertIn(overlap, removal["managed"])
            self.assertIn(overlap, removal["alternate_offers"])
            actions = peer.receive(worker.store, sources, dict(hosts[0], **removal),
                                   {"items": {}, "removed": [overlap]}, [])
            self.assertEqual(actions, [])

            # Unregister one test endpoint while leaving its pairing in place.
            servers[0].shutdown()
            servers[0].server_close()
            # Calling shutdown again after its serving thread finished is safe.
            write_addon(publishers[1][1], "only_1", (1, 1, 0))
            publish(1)
            background.run_cycle(worker, config, run)
            self.assertFalse(connections.status(profile, a)["connected"])
            self.assertTrue(connections.status(profile, b)["connected"])
            self.assertEqual(catalog.discover([addons], [])[overlap].version, "1.0.0")
            self.assertEqual(history.load(profile, b)["runs"][0]["updated"], ["only_1"])
            self.assertNotIn(b_only, connections.read(profile / connections.PENDING_ENABLE))
            self.assertEqual(servers[1].pairings.report("127.0.0.1")["runs"][0]["updated"], ["only_1"])

            # Choosing another source never makes a differing local copy auto-replace.
            connections.select_source(profile, overlap, b)
            background.run_cycle(worker, config, run)
            difference = next(n for n in connections.status(profile, b)["warnings"] if n.get("key") == overlap)
            self.assertEqual(difference["verb"], "Approve update")
            self.assertEqual(catalog.discover([addons], [])[overlap].version, "1.0.0")
            peer.fetch(hosts[1]["ip"], hosts[1]["key"], "/unpair")
            self.assertNotIn("127.0.0.1", servers[1].pairings.clients())
            self.assertIn("127.0.0.1", servers[0].pairings.clients())

    def test_reverse_connections_keep_hosts_separate(self):
        class Socket:
            def __init__(self, ip):
                self.ip, self.closed = ip, False

            def close(self):
                self.closed = True

        a, b, outsider = map(Socket, ("100.70.0.1", "100.70.0.2", "100.70.0.3"))
        arrived = iter([(conn, (conn.ip, 1234)) for conn in (outsider, b, a)])
        server = SimpleNamespace(accept=lambda: next(arrived), settimeout=lambda seconds: None)
        with patch.object(peer.socket, "create_server", return_value=server), \
                patch.object(peer.select, "select", return_value=([], [], [])):
            listener = peer.ReverseConnections(a.ip)
            listener.configure({a.ip, b.ip})
            self.assertIs(listener.accept(a.ip), a)
            self.assertTrue(outsider.closed)
            self.assertIs(listener.accept(b.ip), b)
            self.assertFalse(b.closed)


if __name__ == "__main__":
    unittest.main()
