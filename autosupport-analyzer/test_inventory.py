"""Run with: python -m unittest -v test_inventory. All writes use temporary dirs."""
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from inventory import Inventory, UNASSIGNED, build_chassis_reports, report_groups
from parser import chassis_id_from_text, node_identity, valid_chassis_id


def sample(chassis="00123456789", serial="SERIAL-1", hostname="node1", node_uuid="node-uuid-1", cluster_uuid="cluster-A"):
    return {
        "generatedAt": "2026-11-13 12:00:00", "chassisId": chassis,
        "cluster": {"name": "cluster1", "uuid": cluster_uuid, "management": {"nodes": []}},
        "nodes": [{"hostname": hostname, "serial": serial, "nodeUuid": node_uuid,
                   "chassisId": chassis, "clusterUuid": cluster_uuid, "ontap": "9.15.1",
                   "sysconfigA": f"Backplane Serial Number: {chassis}\n"}],
        "networkPorts": [{"node": hostname, "port": "e0a", "speed": "10000"}],
        "volumes": [{"vserver": "svm1", "volume": "vol1", "size": "1 TiB"}],
        "sysconfigA": [{"node": hostname, "output": f"Backplane Serial Number: {chassis}\n"}],
    }


def write_asup(folder, chassis, serial, name, cluster="uuid-cluster", node_uuid=None, partner=""):
    folder.mkdir(parents=True)
    node_uuid = node_uuid or "uuid-" + name
    folder.joinpath("system-info.xml").write_text(
        f'<T_SYSINFO cluster_uuid="{cluster}" node_uuid="{node_uuid}"><ROW>'
        f'<system-hostname>{name}</system-hostname><system-serial-number>{serial}</system-serial-number>'
        f'<ontap-version>9.15.1</ontap-version><backplane-serialno>{chassis}</backplane-serialno>'
        f'<partner-hostname>{partner}</partner-hostname></ROW></T_SYSINFO>')
    folder.joinpath("CLUSTER-INFO.xml").write_text(
        f'<CLUSTER_INFO><ROW><node>{name}</node><serialnumber>{serial}</serialnumber>'
        f'<node-uuid>{node_uuid}</node-uuid><cluster-uuid>{cluster}</cluster-uuid>'
        f'<cluster-name>cluster1</cluster-name></ROW></CLUSTER_INFO>')
    folder.joinpath("SYSCONFIG-A.txt").write_text(f"Backplane Serial Number: {chassis}\n")
    return folder


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="asup-test-")
        self.root = Path(self.temp.name)
        self.store = Inventory(self.root / "reports")
        self.store.ensure()
        self.site = self.store.save_site("고객사 A")["id"]

    def tearDown(self):
        self.temp.cleanup()

    def save(self, report=None, site=None):
        payloads, pruned = self.store.save_reports([report or sample()], site or self.site, ["sample.7z"])
        return self.store.report(payloads[0]["id"] + ".json"), pruned

    def test_sites_validation_rename_delete(self):
        for name in ("", " " * 3, None, "x" * 101):
            with self.assertRaises(ValueError):
                self.store.save_site(name)
        with self.assertRaises(ValueError):
            self.store.save_site("고객사 A")
        with self.assertRaises(ValueError):
            self.store.delete_site(UNASSIGNED)
        self.store.save_site("새 고객사", self.site)
        self.assertEqual(self.store.sites()[1]["name"], "새 고객사")
        self.store.delete_site(self.site)
        self.assertEqual(len(self.store.sites()), 1)

    def test_same_chassis_controller_replacement_and_rename(self):
        first, _ = self.save()
        second, _ = self.save(sample(serial="NEW-SERIAL"))
        self.assertEqual(first["deviceId"], second["deviceId"])
        self.assertEqual(len(second["nodes"]), 1)
        self.assertTrue(any(c["kind"] == "컨트롤러 교체 추정" for c in second["comparison"]["changes"]))
        renamed, _ = self.save(sample(serial="NEW-SERIAL", hostname="renamed"))
        self.assertEqual(first["deviceId"], renamed["deviceId"])
        self.assertEqual(len(renamed["nodes"]), 1)
        self.assertTrue(any("hostname" in c["item"] for c in renamed["comparison"]["changes"]))

    def test_same_hardware_rebuilt_cluster_keeps_device(self):
        first, _ = self.save()
        rebuilt, _ = self.save(sample(hostname="newnode", node_uuid="new-node-uuid", cluster_uuid="cluster-B"))
        self.assertEqual(first["deviceId"], rebuilt["deviceId"])
        self.assertEqual(len(rebuilt["nodes"]), 1)
        self.assertTrue(any(c["item"] == "Cluster UUID" for c in rebuilt["comparison"]["changes"]))

    def test_chassis_scoped_not_cluster_scoped(self):
        payloads, _ = self.store.save_reports([sample(chassis=f"CHASSIS-{i}", serial=f"SN-{i}", hostname=f"node{i}") for i in range(6)], self.site, [])
        self.assertEqual(len({p["deviceId"] for p in payloads}), 6)
        self.assertEqual(self.store.sites()[1]["devices"], 6)

    def test_site_isolation_even_for_same_chassis(self):
        first, _ = self.save()
        other_site = self.store.save_site("고객사 B")["id"]
        other, _ = self.save(site=other_site)
        self.assertNotEqual(first["deviceId"], other["deviceId"])
        self.assertEqual(len(self.store.reports(self.site)), 1)
        self.assertEqual(len(self.store.reports(other_site)), 1)

    def test_missing_identity_never_auto_merges(self):
        first, _ = self.save(sample(chassis=""))
        second, _ = self.save(sample(chassis=""))
        self.assertNotEqual(first["deviceId"], second["deviceId"])
        self.assertTrue(all(r["identityMissing"] for r in self.store.reports(self.site)))
        self.assertEqual(valid_chassis_id("000000000"), "")
        self.assertEqual(valid_chassis_id("unknown"), "")
        self.assertEqual(chassis_id_from_text("Backplane Serial Number: 00123456789\r\n"), "00123456789")

    def test_upload_unregistered_chassis_goes_to_unassigned(self):
        payloads, _ = self.store.save_reports([sample()], None, [])
        self.assertEqual(payloads[0]["siteId"], UNASSIGNED)
        self.assertEqual(payloads[0]["routing"]["reason"], "unregistered")
        self.assertEqual(len(self.store.reports(self.site)), 0)

    def test_upload_known_chassis_reuses_customer_device(self):
        existing, _ = self.save()
        payloads, _ = self.store.save_reports([sample(serial="NEW", hostname="renamed")], None, [])
        self.assertEqual(payloads[0]["siteId"], self.site)
        self.assertEqual(payloads[0]["deviceId"], existing["deviceId"])
        self.assertEqual(payloads[0]["routing"]["reason"], "matched")
        self.assertEqual(len(self.store.reports(self.site)), 2)

    def test_upload_mixed_customers_and_new_chassis_are_routed_separately(self):
        self.save()
        site_b = self.store.save_site("고객사 B")["id"]
        self.save(sample(chassis="CHASSIS-B"), site_b)
        payloads, _ = self.store.save_reports([sample(), sample(chassis="CHASSIS-B"), sample(chassis="NEW-CHASSIS")], None, [])
        self.assertEqual([p["siteId"] for p in payloads], [self.site, site_b, UNASSIGNED])

    def test_upload_prefers_registered_site_over_unassigned_copy(self):
        old, _ = self.save(site=UNASSIGNED)
        registered, _ = self.save()
        payloads, _ = self.store.save_reports([sample()], None, [])
        self.assertEqual(payloads[0]["deviceId"], registered["deviceId"])
        self.assertNotEqual(payloads[0]["deviceId"], old["deviceId"])
        self.assertEqual(len(self.store.reports(UNASSIGNED)), 1)

    def test_upload_ambiguous_sites_are_not_chosen_arbitrarily(self):
        self.save()
        site_b = self.store.save_site("고객사 B")["id"]
        self.save(site=site_b)
        payloads, _ = self.store.save_reports([sample()], None, [])
        self.assertEqual(payloads[0]["siteId"], UNASSIGNED)
        self.assertEqual(payloads[0]["routing"]["reason"], "ambiguous")
        self.assertIn("여러 사이트", payloads[0]["routing"]["warning"])
        self.assertEqual(len(self.store.reports(self.site)), 1)
        self.assertEqual(len(self.store.reports(site_b)), 1)

    def test_upload_tracks_device_move_and_replacement_alias(self):
        original, _ = self.save()
        replacement, _ = self.save(sample(chassis="REPLACEMENT"))
        self.store.link_devices(replacement["deviceId"], original["deviceId"])
        site_b = self.store.save_site("이동한 고객사")["id"]
        self.store.move_device(original["deviceId"], site_b)
        payloads, _ = self.store.save_reports([sample(chassis="REPLACEMENT")], None, [])
        self.assertEqual(payloads[0]["siteId"], site_b)
        self.assertEqual(payloads[0]["deviceId"], original["deviceId"])

    def test_upload_missing_id_isolated_in_unassigned(self):
        payloads, _ = self.store.save_reports([sample(chassis=""), sample(chassis="")], None, [])
        self.assertEqual({p["siteId"] for p in payloads}, {UNASSIGNED})
        self.assertEqual(len({p["deviceId"] for p in payloads}), 2)

    def test_partial_upload_keeps_missing_node_and_timestamp(self):
        both = sample()
        partner = sample(serial="SERIAL-2", hostname="node2", node_uuid="node-uuid-2")
        both["nodes"] += partner["nodes"]
        both["networkPorts"] += partner["networkPorts"]
        before, _ = self.save(both)
        update = sample(serial="REPLACED-1")
        after, _ = self.save(update)
        self.assertEqual(len(after["nodes"]), 2)
        carried = next(n for n in after["nodes"] if n["hostname"] == "node2")
        self.assertTrue(carried["carriedForward"])
        self.assertEqual(carried["lastSeenAt"], before["nodes"][1]["lastSeenAt"])
        self.assertEqual(after["nodes"][0]["serial"], "REPLACED-1")
        self.assertTrue(any(row["node"] == "node2" for row in after["networkPorts"]))
        self.assertFalse(any(c["kind"] == "제거" and "node2" in c["item"] for c in after["comparison"]["changes"]))

    def test_current_plus_ten_history_and_independent_devices(self):
        first, _ = self.save()
        other, _ = self.save(sample(chassis="OTHER-CHASSIS"))
        total_pruned = 0
        for i in range(14):
            _, pruned = self.save(sample(serial=f"SERIAL-{i}"))
            total_pruned += pruned
        reports = self.store.reports(self.site)
        self.assertEqual(sum(r["deviceId"] == first["deviceId"] for r in reports), 11)
        self.assertEqual(sum(r["deviceId"] == other["deviceId"] for r in reports), 1)
        self.assertEqual(total_pruned, 4)
        with self.assertRaises(ValueError):
            self.store.report(first["id"])

    def test_failed_batch_rolls_back_without_pruning(self):
        first, _ = self.save()
        original = self.store._insert
        calls = []
        def failing(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("simulated failure")
            return original(*args, **kwargs)
        with patch.object(self.store, "_insert", side_effect=failing):
            with self.assertRaises(RuntimeError):
                self.store.save_reports([sample(), sample(chassis="OTHER")], self.site, [])
        self.assertEqual(len(self.store.reports(self.site)), 1)
        self.assertEqual(self.store.report(first["id"])["nodes"][0]["serial"], "SERIAL-1")

    def test_concurrent_updates_keep_exact_limit(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda i: self.store.save_reports([sample(serial=f"SN-{i}")], self.site, []), range(16)))
        self.assertEqual(len(self.store.reports(self.site)), 11)
        self.assertEqual(len({r["deviceId"] for r in self.store.reports(self.site)}), 1)

    def test_move_entire_history_and_delete_nonempty_site(self):
        first, _ = self.save()
        self.save()
        with self.assertRaises(ValueError):
            self.store.delete_site(self.site)
        self.store.move_device(first["deviceId"], UNASSIGNED)
        self.assertEqual(len(self.store.reports(self.site)), 0)
        self.assertEqual(len(self.store.reports(UNASSIGNED)), 2)
        self.assertEqual(self.store.report(first["id"])["siteId"], UNASSIGNED)
        self.store.delete_site(self.site)

    def test_link_chassis_replacement_and_future_aliases(self):
        old, _ = self.save()
        new, _ = self.save(sample(chassis="NEW-CHASSIS"))
        self.store.link_devices(new["deviceId"], old["deviceId"])
        future, _ = self.save(sample(chassis="NEW-CHASSIS"))
        self.assertEqual(future["deviceId"], old["deviceId"])
        self.assertEqual(len(self.store.reports(self.site)), 3)
        self.assertEqual(set(future["chassisAliases"]), {"00123456789", "NEW-CHASSIS"})

    def test_cross_site_link_for_legacy_assignment_conflict(self):
        old, _ = self.save(site=UNASSIGNED)
        new, _ = self.save()
        with self.assertRaises(ValueError):
            self.store.move_device(old["deviceId"], self.site)
        self.store.link_devices(old["deviceId"], new["deviceId"])
        self.assertEqual(len(self.store.reports(UNASSIGNED)), 0)
        self.assertEqual(len(self.store.reports(self.site)), 2)
        self.assertEqual(self.store.report(old["id"])["siteId"], self.site)

    def test_delete_last_snapshot_removes_empty_device(self):
        current, _ = self.save()
        self.store.delete_report(current["id"] + ".json")
        self.assertEqual(self.store.sites()[1]["devices"], 0)
        self.store.delete_site(self.site)

    def test_legacy_migration_splits_preserves_original_and_is_idempotent(self):
        legacy_root = self.root / "legacy"
        legacy_root.mkdir()
        legacy = sample()
        legacy.pop("chassisId")
        legacy["nodes"] += sample("OTHER-CHASSIS", "SN-2", "node2")["nodes"]
        for node in legacy["nodes"]:
            node.pop("chassisId")
        legacy["savedAt"] = "2026-10-01 12:00:00"
        content = json.dumps(legacy)
        (legacy_root / "old.json").write_text(content)
        store = Inventory(legacy_root)
        store.ensure()
        self.assertEqual(len(store.reports(UNASSIGNED)), 2)
        self.assertEqual((legacy_root / "legacy-backup" / "old.json").read_text(), content)
        self.assertFalse((legacy_root / "old.json").exists())
        again = Inventory(legacy_root)
        self.assertEqual(len(again.reports(UNASSIGNED)), 2)

    def test_parser_splits_12_nodes_into_six_chassis(self):
        folders = [write_asup(self.root / f"node-{i}", f"CHASSIS-{i // 2}", f"SN-{i}", f"node{i}") for i in range(12)]
        reports = build_chassis_reports(folders)
        self.assertEqual(len(reports), 6)
        self.assertTrue(all(len(r["nodes"]) == 2 for r in reports))
        self.assertTrue(all(r["cluster"]["uuid"] == "uuid-cluster" for r in reports))
        self.assertTrue(all(len({n["chassisId"] for n in r["nodes"]}) == 1 for r in reports))

    def test_parser_xml_identity_and_raw_fallback(self):
        folder = write_asup(self.root / "node", "00012345678", "SN-1", "node1")
        self.assertEqual(node_identity(folder)["chassisId"], "00012345678")
        path = folder / "system-info.xml"
        path.write_text(path.read_text().replace("<backplane-serialno>00012345678</backplane-serialno>", ""))
        self.assertEqual(node_identity(folder)["chassisId"], "00012345678")

    def test_duplicate_node_or_mixed_cluster_batch_rejected(self):
        a = write_asup(self.root / "a", "CHASSIS-1", "SN-1", "node1")
        b = write_asup(self.root / "b", "CHASSIS-1", "SN-1", "node1")
        with self.assertRaises(ValueError):
            build_chassis_reports([a, b])
        c = write_asup(self.root / "c", "CHASSIS-1", "SN-2", "node2", cluster="different")
        with self.assertRaises(ValueError):
            build_chassis_reports([a, c])


class HttpTests(unittest.TestCase):
    def test_binary_multipart_preserves_archive_trailing_bytes(self):
        from server import parse_multipart
        data = b"7z-binary-data\r\n\r\n"
        body = b'--boundary\r\nContent-Disposition: form-data; name="files"; filename="x.7z"\r\n\r\n' + data + b'\r\n--boundary--\r\n'
        self.assertEqual(parse_multipart(body, "multipart/form-data; boundary=boundary"), [("x.7z", data)])

    def test_site_upload_history_move_and_export_routes(self):
        import server
        from http.server import ThreadingHTTPServer
        with tempfile.TemporaryDirectory(prefix="asup-http-") as directory:
            root = Path(directory)
            store = Inventory(root / "reports")
            with patch.multiple(server, inventory=store, REPORTS=store.root,
                                UPLOADS=root / "uploads", EXTRACTED=root / "work"):
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                base = f"http://127.0.0.1:{httpd.server_port}"
                cookie = {}
                def request(path, method="GET", data=None, content_type="application/json"):
                    body = json.dumps(data).encode() if isinstance(data, dict) else data
                    headers = {"Content-Type": content_type, **({"Cookie": cookie["value"]} if cookie else {})}
                    req = urllib.request.Request(base + path, body, headers, method=method)
                    with urllib.request.urlopen(req) as response:
                        if response.headers.get("Set-Cookie"):
                            cookie["value"] = response.headers["Set-Cookie"].split(";")[0]
                        return response.status, response.read()
                try:
                    request("/api/auth/login", "POST", {"username": "admin", "password": "1234qwer"})
                    _, body = request("/api/sites", "POST", {"name": "HTTP 고객사"})
                    site_id = json.loads(body)["id"]
                    folder = write_asup(root / "fixture", "HTTP-CHASSIS", "SN-1", "node1")
                    boundary = "ASUP-Test-Boundary-123"
                    parts = []
                    for path in folder.iterdir():
                        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="asup/{path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode() + path.read_bytes() + b"\r\n")
                    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
                    _, first = request("/api/upload", "POST", body, f"multipart/form-data; boundary={boundary}")
                    first = json.loads(first)
                    self.assertEqual(first["report"]["siteId"], UNASSIGNED)
                    request(f"/api/devices/{first['report']['deviceId']}/move", "POST", {"siteId": site_id})
                    # A stale caller-supplied site must not override chassis ownership.
                    _, payload = request("/api/upload?siteId=unassigned", "POST", body, f"multipart/form-data; boundary={boundary}")
                    payload = json.loads(payload)
                    self.assertEqual(len(payload["summaries"]), 1)
                    self.assertEqual(payload["report"]["chassisId"], "HTTP-CHASSIS")
                    self.assertEqual(payload["report"]["siteId"], site_id)
                    self.assertEqual(payload["report"]["deviceId"], first["report"]["deviceId"])
                    self.assertEqual(payload["summaries"][0]["siteName"], "HTTP 고객사")
                    self.assertEqual(list((root / "uploads").iterdir()), [])
                    _, rows = request(f"/api/reports?siteId={site_id}")
                    snapshot = json.loads(rows)[0]
                    _, opened = request("/api/reports/" + snapshot["file"])
                    opened = json.loads(opened)
                    self.assertEqual(opened["siteName"], "HTTP 고객사")
                    status, excel = request("/api/export/excel", "POST", opened)
                    self.assertEqual(status, 200)
                    self.assertTrue(excel.startswith(b"PK"))
                    request(f"/api/devices/{snapshot['deviceId']}/move", "POST", {"siteId": UNASSIGNED})
                    request("/api/reports/" + snapshot["file"], "DELETE")
                    request("/api/reports/" + first["summary"]["file"], "DELETE")
                    request("/api/sites/" + site_id, "DELETE")
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    thread.join()


class RealArchiveTests(unittest.TestCase):
    def test_existing_archives_identity_extraction(self):
        sources = list(Path(__file__).parent.joinpath("uploads").glob("*.7z"))
        if not sources:
            self.skipTest("No existing ASUP archives")
        with tempfile.TemporaryDirectory(prefix="asup-real-") as directory:
            folders = []
            for index, source in enumerate(sources):
                folder = Path(directory) / str(index)
                subprocess.run(["7z", "x", str(source), "-o" + str(folder), "-y",
                                "system-info.xml", "CLUSTER-INFO.xml", "SYSCONFIG-A.txt"],
                               capture_output=True, check=True)
                identity = node_identity(folder)
                self.assertTrue(identity["chassisId"], source.name)
                self.assertTrue(identity["nodeUuid"], source.name)
                self.assertTrue(identity["clusterUuid"], source.name)
                folders.append(folder)
            reports = build_chassis_reports(folders)
            self.assertEqual(len(reports), 3)
            self.assertTrue(all(len(report["nodes"]) == 2 for report in reports))
            print("Actual archives:", len(sources), "files ->", len(reports), "chassis with two nodes each")


if __name__ == "__main__":
    unittest.main()
