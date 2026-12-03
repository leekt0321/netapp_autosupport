import json
import tempfile
import unittest
from pathlib import Path

from inventory import Inventory, UNASSIGNED, build_chassis_reports
from parser import parse_snmp_node, snmp_boolean
from repair_ntp import collect_evidence
from test_inventory import write_asup


def write_snmp(folder, enabled="off", init="1", community=True, hosts=True):
    folder.joinpath("OPTIONS.txt").write_text(f"snmp.enable                  {enabled}\n")
    communities = "<list><li>FAKE-COMMUNITY-SECRET</li></list>" if community else ""
    targets = "<list><li>192.0.2.10</li><li>192.0.2.11</li></list>" if hosts else ""
    folder.joinpath("snmp-config.xml").write_text(
        f"<SNMP><ROW><init>{init}</init><authtrap>0</authtrap>"
        f"<community>{communities}</community><traphost>{targets}</traphost></ROW></SNMP>")
    folder.joinpath("X-HEADER-DATA.TXT").write_text("X-Netapp-asup-generated-on: Fri Nov 13 13:00:00 +0900 2026\n")


class SnmpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="snmp-test-")
        self.root = Path(self.temp.name)
        self.folder = write_asup(self.root / "node1", "CHASSIS-SNMP", "SN-1", "node1")

    def tearDown(self):
        self.temp.cleanup()

    def parse(self):
        return parse_snmp_node(self.folder, "node1")

    def test_agent_off_overrides_configured_communities_and_traps(self):
        write_snmp(self.folder)
        data = self.parse()
        self.assertFalse(data["serviceEnabled"])
        self.assertTrue(data["trapsEnabled"])
        self.assertEqual(data["usageStatus"], "disabled")
        self.assertEqual(data["trapStatus"], "disabled")
        self.assertEqual(data["communityCount"], 1)
        self.assertEqual(len(data["trapHosts"]), 2)

    def test_enabled_configuration_is_not_verified_traffic(self):
        write_snmp(self.folder, enabled="on")
        data = self.parse()
        self.assertTrue(data["serviceEnabled"])
        self.assertEqual(data["usageStatus"], "enabled-unverified")
        self.assertEqual(data["trapStatus"], "configured-unverified")
        self.assertFalse(data["activityVerified"])

    def test_community_values_never_persist_or_export_in_json(self):
        write_snmp(self.folder, enabled="on")
        store = Inventory(self.root / "reports")
        payloads, _ = store.save_reports(build_chassis_reports([self.folder]), UNASSIGNED, ["example.7z"])
        text = json.dumps(store.report(payloads[0]["id"]))
        self.assertNotIn("FAKE-COMMUNITY-SECRET", text)
        self.assertEqual(payloads[0]["snmp"]["nodes"][0]["communityCount"], 1)

    def test_init_is_not_an_agent_enable_flag(self):
        write_snmp(self.folder)
        self.folder.joinpath("OPTIONS.txt").unlink()
        data = self.parse()
        self.assertIsNone(data["serviceEnabled"])
        self.assertEqual(data["usageStatus"], "unknown")
        self.assertTrue(data["trapsEnabled"])

    def test_missing_files_are_unknown(self):
        data = self.parse()
        self.assertIsNone(data["serviceEnabled"])
        self.assertIsNone(data["communityCount"])
        self.assertEqual(data["usageStatus"], "unknown")

    def test_no_community_does_not_prove_snmp_disabled(self):
        write_snmp(self.folder, enabled="on", community=False, hosts=False)
        data = self.parse()
        self.assertEqual(data["communityCount"], 0)
        self.assertEqual(data["usageStatus"], "enabled-unverified")
        self.assertEqual(data["trapStatus"], "no-destination")

    def test_traps_can_be_disabled_separately(self):
        write_snmp(self.folder, enabled="on", init="0")
        data = self.parse()
        self.assertTrue(data["serviceEnabled"])
        self.assertFalse(data["trapsEnabled"])
        self.assertEqual(data["trapStatus"], "disabled")

    def test_conflicting_agent_values_require_confirmation(self):
        write_snmp(self.folder)
        self.folder.joinpath("OPTIONS.txt").write_text("snmp.enable on\nsnmp.enable off\n")
        self.assertEqual(self.parse()["usageStatus"], "conflict")
        self.assertIsNone(self.parse()["serviceEnabled"])

    def test_numeric_and_boolean_flags(self):
        self.assertFalse(snmp_boolean(0))
        self.assertFalse(snmp_boolean(False))
        self.assertTrue(snmp_boolean(1))
        self.assertIsNone(snmp_boolean("error"))

    def test_partial_upload_preserves_missing_nodes_snmp_evidence(self):
        write_snmp(self.folder)
        partner = write_asup(self.root / "node2", "CHASSIS-SNMP", "SN-2", "node2")
        write_snmp(partner, enabled="on")
        store = Inventory(self.root / "reports")
        store.save_reports(build_chassis_reports([self.folder, partner]), UNASSIGNED, ["both.7z"])
        payloads, _ = store.save_reports(build_chassis_reports([self.folder]), UNASSIGNED, ["partial.7z"])
        old = next(node for node in payloads[0]["snmp"]["nodes"] if node["node"] == "node2")
        self.assertTrue(old["carriedForward"])
        self.assertEqual(old["usageStatus"], "enabled-unverified")
        self.assertEqual(payloads[0]["snmp"]["enabledNodes"], 1)
        self.assertEqual(payloads[0]["snmp"]["disabledNodes"], 1)

    def test_exact_source_repair_keeps_ids_and_ntp_unchanged(self):
        write_snmp(self.folder)
        report = build_chassis_reports([self.folder])[0]
        report["nodes"][0].pop("snmp")
        store = Inventory(self.root / "reports")
        payloads, _ = store.save_reports([report], UNASSIGNED, ["exact.7z"])
        original = payloads[0]
        node = original["nodes"][0]
        evidence = [{"archiveName": "exact.7z", "chassisId": "CHASSIS-SNMP", "hostname": "node1",
                     "serial": "SN-1", "sysconfigA": node["sysconfigA"], "snmp": self.parse()}]
        self.assertEqual(store.repair_snmp(evidence)["snapshots"], 1)
        result = store.repair_snmp(evidence, apply=True)
        self.assertEqual(result["nodes"], 1)
        self.assertTrue(Path(result["backup"]).exists())
        repaired = store.report(original["id"])
        self.assertEqual(repaired["ntp"], original["ntp"])
        self.assertEqual(repaired["savedAt"], original["savedAt"])
        self.assertEqual(repaired["deviceId"], original["deviceId"])
        self.assertEqual(repaired["snmp"]["nodes"][0]["usageStatus"], "disabled")
        self.assertEqual(store.repair_snmp(evidence)["snapshots"], 0)

    def test_real_archive_flags_and_destination_counts(self):
        archives = sorted(Path(__file__).parent.joinpath("uploads").glob("*.7z"))
        if len(archives) != 6:
            self.skipTest("Original six ASUP examples unavailable")
        evidence = collect_evidence(archives, "snmp")
        self.assertEqual(len(evidence), 6)
        self.assertTrue(all(item["snmp"]["usageStatus"] == "disabled" for item in evidence))
        for item in evidence:
            if item["hostname"].startswith("PC1HDD001"):
                self.assertEqual(item["snmp"]["communityCount"], 1)
                self.assertEqual(len(item["snmp"]["trapHosts"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
