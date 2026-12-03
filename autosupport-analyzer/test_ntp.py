import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from inventory import Inventory, UNASSIGNED, build_chassis_reports
from parser import parse_ntp_node, summarize_ntp_nodes
from repair_ntp import collect_evidence
from test_inventory import sample, write_asup


def write_ntp(folder, selected="10.0.0.10", reach="377", leap="00", stratum=3):
    folder.joinpath("var-etc-ntp-conf.txt").write_text(
        "# External Time Servers\nserver 10.0.0.10 version 3\nserver 10.0.0.11\n"
        "# Internal Cluster Time Servers\npeer 169.254.0.2\n# server ignored.example\n")
    folder.joinpath("ntpdc_peer.txt").write_text(
        "     remote           local      st poll reach  delay   offset    disp\n"
        "=======================================================================\n"
        f"{'*' if selected == '10.0.0.10' else '='}10.0.0.10 10.0.0.1 2 1024 {reach} 0.001 -0.0002 0.003\n"
        f"=10.0.0.11 10.0.0.1 16 1024 0 0.000 +0.000 3.99217\n"
        f"{'*' if selected == '169.254.0.2' else '='}169.254.0.2 169.254.0.1 3 64 377 0.0001 +0.0001 0.001\n")
    folder.joinpath("ntpdc_sysinfo.txt").write_text(
        f"system peer: {selected}\nsystem peer mode: client\nleap indicator: {leap}\nstratum: {stratum}\n"
        + ("reference time: (no time)\n" if selected == "0.0.0.0" else "reference time: some valid time\n"))
    folder.joinpath("X-HEADER-DATA.TXT").write_text("X-Netapp-asup-generated-on: Fri Nov 13 13:00:00 +0900 2026\n")
    folder.joinpath("timezone.xml").write_text("<ROOT><ROW><timezone>Asia/Seoul</timezone></ROW></ROOT>")


class NtpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ntp-test-")
        self.root = Path(self.temp.name)
        self.folder = write_asup(self.root / "asup", "CHASSIS-NTP", "SN-1", "node1")

    def tearDown(self):
        self.temp.cleanup()

    def parse(self):
        return parse_ntp_node(self.folder, "node1")

    def test_text_configuration_and_selected_external_source(self):
        write_ntp(self.folder)
        result = self.parse()
        self.assertEqual(result["configuredServers"], ["10.0.0.10", "10.0.0.11"])
        self.assertEqual(result["configuredPeers"], ["169.254.0.2"])
        self.assertEqual(result["syncStatus"], "synchronized")
        self.assertEqual(result["externalStatus"], "selected")
        self.assertEqual(result["selectedSource"], "10.0.0.10")
        self.assertEqual(result["timezone"], "Asia/Seoul")
        self.assertEqual(result["collectedAt"], "2026-11-13T13:00:00+09:00")
        self.assertEqual(result["peers"][0]["recentResponses"], 8)
        self.assertTrue(result["peers"][0]["lastPollResponded"])

    def test_internal_source_does_not_imply_external_sync(self):
        write_ntp(self.folder, selected="169.254.0.2", reach="0")
        result = self.parse()
        self.assertEqual(result["syncStatus"], "synchronized")
        self.assertEqual(result["externalStatus"], "no-response")
        self.assertEqual(result["selectedSource"], "169.254.0.2")

    def test_orphan_no_source_not_healthy_despite_leap_zero(self):
        write_ntp(self.folder, selected="0.0.0.0", reach="0", stratum=12)
        result = self.parse()
        self.assertEqual(result["syncStatus"], "no-source")
        self.assertEqual(result["selectedSource"], "")
        self.assertEqual(result["externalStatus"], "no-response")

    def test_leap_alarm_and_invalid_stratum_override_selected_marker(self):
        for leap, stratum in [("11", 3), ("00", 16)]:
            with self.subTest(leap=leap, stratum=stratum):
                write_ntp(self.folder, leap=leap, stratum=stratum)
                result = self.parse()
                self.assertEqual(result["syncStatus"], "unsynchronized")
                self.assertNotEqual(result["externalStatus"], "selected")

    def test_missing_data_is_unknown_not_disabled_or_unconfigured(self):
        result = self.parse()
        self.assertEqual(result["syncStatus"], "unknown")
        self.assertEqual(result["externalStatus"], "unknown")

    def test_config_only_does_not_prove_use(self):
        self.folder.joinpath("var-etc-ntp-conf.txt").write_text("server ntp.example.com\npool 0.pool.ntp.org\n")
        result = self.parse()
        self.assertEqual(result["configuredServers"], ["ntp.example.com", "0.pool.ntp.org"])
        self.assertEqual(result["syncStatus"], "unknown")
        self.assertEqual(result["externalStatus"], "unknown")

    def test_peer_log_alone_can_identify_selected_source(self):
        write_ntp(self.folder)
        self.folder.joinpath("ntpdc_sysinfo.txt").unlink()
        self.assertEqual(self.parse()["syncStatus"], "synchronized")

    def test_nonzero_reach_is_not_always_last_poll_success(self):
        write_ntp(self.folder, reach="376")
        peer = self.parse()["peers"][0]
        self.assertEqual(peer["recentResponses"], 7)
        self.assertTrue(peer["responding"])
        self.assertFalse(peer["lastPollResponded"])

    def test_xml_compatibility(self):
        self.folder.joinpath("ntp-server.xml").write_text("<ROOT><ROW><server>ntp.example.com</server></ROW></ROOT>")
        self.folder.joinpath("timezone.xml").write_text("<ROOT><ROW><timezone>UTC</timezone></ROW></ROOT>")
        result = self.parse()
        self.assertEqual(result["configuredServers"], ["ntp.example.com"])
        self.assertEqual(result["timezone"], "UTC")
        self.assertEqual(result["syncStatus"], "unknown")

    def test_malformed_peer_rows_are_ignored(self):
        write_ntp(self.folder)
        with self.folder.joinpath("ntpdc_peer.txt").open("a") as output:
            output.write("garbage\n*x y a b c d e f\n*x y 2 64 999 0 0 0\n*x y 2 64 377 nan 0 0\n")
        self.assertEqual(len(self.parse()["peers"]), 3)

    def test_conflicting_sources_require_confirmation(self):
        write_ntp(self.folder)
        path = self.folder / "ntpdc_sysinfo.txt"
        path.write_text(path.read_text().replace("system peer: 10.0.0.10", "system peer: 169.254.0.2"))
        self.assertEqual(self.parse()["syncStatus"], "conflict")

    def test_partial_node_update_keeps_old_ntp_evidence(self):
        write_ntp(self.folder)
        partner = write_asup(self.root / "partner", "CHASSIS-NTP", "SN-2", "node2")
        write_ntp(partner, selected="169.254.0.2", reach="0")
        store = Inventory(self.root / "reports")
        first, _ = store.save_reports(build_chassis_reports([self.folder, partner]), UNASSIGNED, ["asup.7z"])
        old = first[0]["ntp"]["nodes"][1]
        updated, _ = store.save_reports(build_chassis_reports([self.folder]), UNASSIGNED, ["new.7z"])
        kept = next(node for node in updated[0]["ntp"]["nodes"] if node["node"] == "node2")
        self.assertTrue(kept["carriedForward"])
        self.assertEqual(kept["lastSeenAt"], old["lastSeenAt"])
        self.assertEqual(kept["externalStatus"], "no-response")

    def test_repair_exact_archive_only_preserves_history_ownership_and_backup(self):
        write_ntp(self.folder)
        store = Inventory(self.root / "reports")
        report = sample("CHASSIS-NTP", "SN-1", "node1")
        report["nodes"][0]["sysconfigA"] = "Backplane Serial Number: CHASSIS-NTP"
        initial, _ = store.save_reports([report], UNASSIGNED, ["exact.7z"])
        newer, _ = store.save_reports([report], UNASSIGNED, ["different-date.7z"])
        evidence = [{"archiveName": "exact.7z", "chassisId": "CHASSIS-NTP", "hostname": "node1", "serial": "SN-1",
                     "sysconfigA": report["nodes"][0]["sysconfigA"], "ntp": self.parse()}]
        self.assertEqual(store.repair_ntp(evidence)["snapshots"], 1)
        self.assertEqual(store.report(initial[0]["id"])["ntp"]["servers"], "-")
        result = store.repair_ntp(evidence, apply=True)
        self.assertEqual(result["snapshots"], 1)
        self.assertTrue(Path(result["backup"]).exists())
        repaired = store.report(initial[0]["id"])
        self.assertEqual(repaired["savedAt"], initial[0]["savedAt"])
        self.assertEqual(repaired["deviceId"], initial[0]["deviceId"])
        self.assertEqual(repaired["ntp"]["servers"], "10.0.0.10, 10.0.0.11")
        self.assertEqual(store.report(newer[0]["id"])["ntp"]["servers"], "-")
        self.assertEqual(len(store.reports()), 2)
        self.assertEqual(store.repair_ntp(evidence)["snapshots"], 0)
        bad = copy.deepcopy(evidence)
        bad[0]["sysconfigA"] = "different collection"
        self.assertEqual(store.repair_ntp(bad)["snapshots"], 0)

    def test_actual_archives_match_expected_selected_sources(self):
        root = Path(__file__).parent
        archives = sorted(root.joinpath("uploads").glob("*.7z"))
        if len(archives) != 6:
            self.skipTest("Original six ASUP examples unavailable")
        records = collect_evidence(archives)
        self.assertEqual(len(records), 6)
        for record in records:
            ntp = record["ntp"]
            self.assertTrue(ntp["configuredServers"])
            self.assertTrue(ntp["collectedAt"])
            if record["hostname"].startswith("A400"):
                self.assertEqual(ntp["selectedSource"], "192.168.41.101")
                self.assertEqual(ntp["externalStatus"], "selected")
            if record["hostname"] == "drnas-02":
                self.assertEqual(ntp["syncStatus"], "no-source")
                self.assertEqual(ntp["externalStatus"], "no-response")


if __name__ == "__main__":
    unittest.main(verbosity=2)
